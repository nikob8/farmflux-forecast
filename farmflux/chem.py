"""Chemistry outlook: nitrogen species, smoke, dust, particles and fires.

    python -m farmflux.chem 2026121412 out/2026121412

Adds a "Chemistry" group of figures and a ``chem`` block to ``brief.json``.

Sources:
* NASA GEOS-CF (0.25 degree, one 5-day forecast a day): ammonia, nitrogen oxides, their
  tropospheric columns and the emissions the model uses. Read as small subsets from the
  NCCS OPeNDAP server, with no key.
* NOAA RRFS and HRRR (3 km): near-surface smoke, dust and fine particles, and the fire
  radiative power the model burns with. Same AWS buckets as the weather fields.
"""
from __future__ import annotations

import json
import re
import sys
from functools import lru_cache
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from . import fetch, maps as M, style as S
from .config import BRIEF_DOMAINS, FLIGHT_WINDOW, UTC, Domain, day_date, fmt_local, local_to_utc
from .icing import Grid, _box, _crop, _grid

GDS = "https://opendap.nccs.nasa.gov/dods/gmao/geos-cf/v2/fcst/{coll}.latest"
COLLS = {
    "chm": ("chm_tavg_1hr_glo_L1440x721_slv", ("nh3", "no", "no2", "hno3", "pm25_rh35", "pm25nh4_rh35", "pm25nit_rh35")),
    "xgc": ("xgc_tavg_1hr_glo_L1440x721_slv", ("tropcol_nh3", "tropcol_no2")),
    "ems": ("ems_tavg_1hr_glo_L1440x721_slv", ("emis_nh3_agr", "emis_no_soil")),
}
BOX = (-127.0, -84.0, 26.0, 51.0)            # west, east, south, north: both regions in one request
CF_DIR = fetch.DATA / "geoscf"
AER_DIR = fetch.DATA / "aerosol"

RRFS_2D = ("https://noaa-rrfs-ops-pds.s3.amazonaws.com/rrfs.{c:%Y%m%d}/{c:%H}/"
           "rrfs.t{c:%H}z.2dfld.3km.f{fh:03d}.conus.grib2")
HRRR_SFC = "https://noaa-hrrr-bdp-pds.s3.amazonaws.com/hrrr.{c:%Y%m%d}/conus/hrrr.t{c:%H}z.wrfsfcf{fh:02d}.grib2"
RRFS_AER = {
    "smoke": [":MASSDEN:8 m above ground:", "aerosol=Particulate organic matter dry"],
    "dust": [":MASSDEN:8 m above ground:", "aerosol=Dust dry:aerosol_size <2.5e-06"],
    "dust_coarse": [":MASSDEN:8 m above ground:", "aerosol=Dust dry:aerosol_size >=2.5e-06,<1e-05"],
    "pm25": [":MASSDEN:8 m above ground:", "aerosol=Total aerosol:aerosol_size <2.5e-06"],
    "smoke_col": [":COLMD:entire atmosphere", "aerosol=Particulate organic matter dry"],
    "frp": [":FRADPOW:"],
}
HRRR_AER = {"smoke": [":MASSDEN:8 m above ground:"], "smoke_col": [":COLMD:entire atmosphere"]}

# One hue per kind of thing, light to dark. Ammonia green, nitrogen oxides orange-brown,
# smoke grey-brown, dust sand, particles purple.
NH3_LEVELS = [0.5, 1, 2, 3, 4, 6, 8, 12, 16]                      # ppb
NH3_CMAP, NH3_NORM = S.stepped(["#eef5dc", "#b9d88b", "#5fa650", "#237039", "#0d3b22"], NH3_LEVELS)
NOX_LEVELS = [0.25, 0.5, 1, 2, 3, 5, 8, 12, 20]                   # ppb
NOX_CMAP, NOX_NORM = S.stepped(["#fbeee0", "#f2c18c", "#e0823c", "#a8451d", "#5c1c10"], NOX_LEVELS)
NH3C_LEVELS = [1, 2, 3, 4, 6, 8, 10, 14]                          # 1e15 molecules per cm2
NH3C_CMAP, NH3C_NORM = S.stepped(["#eef5dc", "#b9d88b", "#5fa650", "#237039", "#0d3b22"], NH3C_LEVELS)
NO2C_LEVELS = [0.5, 1, 1.5, 2, 3, 4, 6, 10]
NO2C_CMAP, NO2C_NORM = S.stepped(["#fbeee0", "#f2c18c", "#e0823c", "#a8451d", "#5c1c10"], NO2C_LEVELS)
ENH3_LEVELS = [2, 5, 10, 20, 30, 50, 80, 120]                     # ng per m2 per s
ENH3_CMAP, ENH3_NORM = S.stepped(["#eef5dc", "#b9d88b", "#5fa650", "#237039", "#0d3b22"], ENH3_LEVELS)
ENO_LEVELS = [0.5, 1, 2, 3, 5, 8, 12, 20]
ENO_CMAP, ENO_NORM = S.stepped(["#fbeee0", "#f2c18c", "#e0823c", "#a8451d", "#5c1c10"], ENO_LEVELS)
SMOKE_LEVELS = [1, 2, 5, 10, 20, 35, 55, 100, 150]                # micrograms per m3
SMOKE_CMAP, SMOKE_NORM = S.stepped(["#efece8", "#cdbfae", "#9c7f66", "#6a4a36", "#3a2319"], SMOKE_LEVELS)
DUST_CMAP, DUST_NORM = S.stepped(["#f6efd9", "#e6cf8e", "#c9a044", "#94691c", "#5a3c0c"], SMOKE_LEVELS)
PM_LEVELS = [2, 5, 9, 12, 20, 35, 55, 100, 150]
PM_CMAP, PM_NORM = S.stepped(["#f1ecf7", "#c9b6e3", "#9272c6", "#5c3c97", "#311b5e"], PM_LEVELS)
FIRE = "#e0312a"


# ------------------------------------------------------------ GEOS-CF access
def _dap_arrays(payload: bytes) -> dict:
    """Arrays from a DAP2 binary answer: {name: ndarray}. Handles plain arrays inside structures."""
    cut = payload.index(b"Data:\n")
    dds, raw = payload[:cut].decode("latin-1"), payload[cut + 6:]
    out, pos = {}, 0
    for kind, name, dims in re.findall(r"(Float32|Float64)\s+(\w+)((?:\[[^\]]+\])+);", dds):
        shape = [int(n) for n in re.findall(r"=\s*(\d+)\]", dims)]
        n = int.from_bytes(raw[pos:pos + 4], "big")
        size = 4 if kind == "Float32" else 8
        a = np.frombuffer(raw[pos + 8:pos + 8 + n * size], ">f4" if size == 4 else ">f8").reshape(shape)
        pos += 8 + n * size
        out.setdefault(name, a.astype("f8"))
    return out


@lru_cache(maxsize=None)
def cf_axis(coll: str) -> tuple[datetime, int]:
    """(valid time of the first step, number of hourly steps) of the newest forecast."""
    das = fetch.http_get(GDS.format(coll=coll) + ".das", tries=3, timeout=60).decode("latin-1")
    block = das[das.index("time {"):]
    t0 = datetime.strptime(re.search(r'grads_min "([^"]+)"', block).group(1), "%H:%Mz%d%b%Y").replace(tzinfo=UTC)
    return t0, int(re.search(r'grads_size "(\d+)"', block).group(1))


@lru_cache(maxsize=None)
def _cf_dims(coll: str) -> dict:
    dds = fetch.http_get(GDS.format(coll=coll) + ".dds", tries=3, timeout=60).decode("latin-1")
    return {m.group(1): m.group(2).count("[") for m in re.finditer(r"Float32 (\w+)((?:\[[^\]]+\])+);", dds)}


def cf_fetch(key: str, valid: datetime, t0: datetime, nt: int) -> dict | None:
    """One hourly mean of one collection over the lower 48 box. Cached on disk."""
    coll, names = COLLS[key]
    idx = int(round((valid - t0).total_seconds() / 3600))
    if not 0 <= idx < nt:
        return None
    cache = CF_DIR / f"{t0:%Y%m%d%H%M}" / f"{key}{len(names)}_{valid:%Y%m%d%H%M}.npz"
    if cache.exists():
        return dict(np.load(cache))
    w, e, s, n = BOX
    x0, x1 = int(round((w + 180) / 0.25)), int(round((e + 180) / 0.25))
    y0, y1 = int(round((s + 90) / 0.25)), int(round((n + 90) / 0.25))
    dims = _cf_dims(coll)
    parts = []
    for v in names:
        if v not in dims:
            continue
        lev = "[0:0]" if dims[v] == 4 else ""
        parts.append(f"{v}.{v}[{idx}:{idx}]{lev}[{y0}:{y1}][{x0}:{x1}]")
    url = GDS.format(coll=coll) + ".dods?" + ",".join(parts).replace("[", "%5B").replace("]", "%5D")
    arr = _dap_arrays(fetch.http_get(url, tries=3, timeout=180))
    out = {v: np.where(np.abs(a) > 1e14, np.nan, a).reshape(y1 - y0 + 1, x1 - x0 + 1).astype("f4")
           for v, a in arr.items() if v in names}
    out["lat"] = (np.arange(y0, y1 + 1) * 0.25 - 90).astype("f4")
    out["lon"] = (np.arange(x0, x1 + 1) * 0.25 - 180).astype("f4")
    cache.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(cache, **out)
    return out


def cf_grid(dom: Domain, d: dict) -> tuple[Grid, tuple]:
    """A map grid for the part of a GEOS-CF subset that covers ``dom``."""
    w, e, s, n = dom.extent
    j = np.where((d["lat"] >= s - 0.5) & (d["lat"] <= n + 0.5))[0]
    i = np.where((d["lon"] >= w - 0.5) & (d["lon"] <= e + 0.5))[0]
    lon, lat = np.meshgrid(d["lon"][i], d["lat"][j])
    return Grid(f"geoscf{len(i)}x{len(j)}", dom, lon, lat, (j[0], j[-1] + 1, i[0], i[-1] + 1)), (j, i)


def cf_fields(valid: datetime, t0: datetime, nt: int) -> dict | None:
    """Everything this module draws from GEOS-CF for one hour, in plotting units."""
    # One request after another on one kept-alive connection. NASA's server stopped answering a build
    # machine that opened a new connection for each of some fifty requests.
    got = {k: cf_fetch(k, valid, t0, nt) for k in COLLS}
    if got["chm"] is None:
        return None
    c, x, m = got["chm"], got["xgc"] or {}, got["ems"] or {}
    out = {"lat": c["lat"], "lon": c["lon"], "nh3": c["nh3"] * 1e9, "nox": (c["no"] + c["no2"]) * 1e9}
    if "hno3" in c:
        out["hno3"] = c["hno3"] * 1e9
    if "pm25_rh35" in c:                                   # already in micrograms per m3
        out["pm25"] = c["pm25_rh35"]
    if "pm25nh4_rh35" in c and "pm25nit_rh35" in c:
        out["pm_an"] = c["pm25nh4_rh35"] + c["pm25nit_rh35"]
    if "tropcol_nh3" in x:
        out["nh3_col"], out["no2_col"] = x["tropcol_nh3"], x["tropcol_no2"]
    if "emis_nh3_agr" in m:
        out["e_nh3"], out["e_no"] = m["emis_nh3_agr"] * 1e12, m["emis_no_soil"] * 1e12     # kg to ng
    return out


# ------------------------------------------------- smoke, dust, particles, fire
def aerosol(model: str, cycle: datetime, fh: int, grids: dict[str, Grid]) -> dict | None:
    """Near-surface smoke, dust and particles (micrograms per m3) and fire power (MW), per domain."""
    cache = {k: AER_DIR / f"{model}_{cycle:%Y%m%d%H}_f{fh:03d}_{k}.npz" for k in grids}
    if all(f.exists() for f in cache.values()):
        return {k: dict(np.load(f)) for k, f in cache.items()}
    url = (RRFS_2D if model == "rrfs" else HRRR_SFC).format(c=cycle, fh=fh)
    pats = RRFS_AER if model == "rrfs" else HRRR_AER
    try:
        rng = fetch._ranges_ncep(fetch.http_get(url + ".idx").decode(), pats, fh)
    except FileNotFoundError:
        return None
    if "smoke" not in rng:
        return None
    full = {k: fetch.decode(b) for k, b in fetch.fetch_messages(url, rng).items()}
    for k in ("smoke", "dust", "dust_coarse", "pm25"):
        if k in full:
            full[k] = full[k] * 1e9                       # kg to micrograms
    if "smoke_col" in full:
        full["smoke_col"] = full["smoke_col"] * 1e6       # kg to milligrams per m2
    AER_DIR.mkdir(parents=True, exist_ok=True)
    out = {}
    for k, grid in grids.items():
        out[k] = {name: _crop(a, grid).astype("f4") for name, a in full.items()}
        np.savez_compressed(cache[k], **out[k])
    return out


def _fires(ax, grid: Grid, frp):
    """Mark model fires of 5 MW or more."""
    if frp is None:
        return 0
    hot = np.nan_to_num(frp) >= 5.0
    if hot.any():
        ax.scatter(grid.lon[hot], grid.lat[hot], s=26, marker="^", c=FIRE, edgecolors="white", linewidths=0.5,
                   transform=M.PC, zorder=9)
    return int(hot.sum())


# ------------------------------------------------------------------- figures
def nitrogen_figure(dom: Domain, f: dict, valid: datetime, out: Path):
    grid, (j, i) = cf_grid(dom, f)
    cut = lambda a: a[np.ix_(j, i)]
    L = M.Layout(dom, 4, key_h=1.06, bar_y=0.5)
    specs = [("nh3", "Ammonia near the surface", NH3_CMAP, NH3_NORM, NH3_LEVELS, "NH3, ppb"),
             ("nox", "NO + NO2 near the surface", NOX_CMAP, NOX_NORM, NOX_LEVELS, "NOx, ppb"),
             ("nh3_col", "Ammonia column", NH3C_CMAP, NH3C_NORM, NH3C_LEVELS, "NH3 column, 10¹⁵ per cm²"),
             ("no2_col", "NO2 column", NO2C_CMAP, NO2C_NORM, NO2C_LEVELS, "NO2 column, 10¹⁵ per cm²")]
    for k, (ax, (name, head, cmap, norm, levels, unit)) in enumerate(zip(L.axes, specs)):
        M.base(ax, dom, labels=(k == 0), lw=0.8)
        if name in f:
            M.fill(ax, grid, cut(f[name]), cmap, norm, mask_below=levels[0])
        M.tag(ax, head, None if name in f else "no data")
        x = 0.012 + k * 0.2495
        tk = levels[::2] if len(levels) > 8 else levels
        L.bar(x, 0.2, cmap, norm, unit, ticks=tk, ticklabels=[f"{v:g}" for v in tk])
    L.note(f"GEOS-CF mean for {fmt_local(dom, valid - timedelta(minutes=30))} to "
           f"{fmt_local(dom, valid + timedelta(minutes=30), with_day=False)}, lowest model layer. Columns are for the "
           "troposphere, as a satellite would see them.")
    return M.save(L.fig, out)


def emission_figure(dom: Domain, f: dict, valid: datetime, out: Path):
    grid, (j, i) = cf_grid(dom, f)
    cut = lambda a: a[np.ix_(j, i)]
    L = M.Layout(dom, 2, width=8.4, key_h=1.06, bar_y=0.5)
    specs = [("e_nh3", "Farm ammonia emission", ENH3_CMAP, ENH3_NORM, ENH3_LEVELS, "NH3 from agriculture, ng per m² per s"),
             ("e_no", "Soil NO emission", ENO_CMAP, ENO_NORM, ENO_LEVELS, "NO from soils, ng per m² per s")]
    for k, (ax, (name, head, cmap, norm, levels, unit)) in enumerate(zip(L.axes, specs)):
        M.base(ax, dom, labels=(k == 0), lw=0.8)
        if name in f:
            M.fill(ax, grid, cut(f[name]), cmap, norm, mask_below=levels[0])
        M.tag(ax, head, None if name in f else "no data")
        L.bar(0.012 + k * 0.5, 0.42, cmap, norm, unit, ticks=levels, ticklabels=[f"{v:g}" for v in levels])
    L.note(f"What GEOS-CF emits, {fmt_local(dom, valid - timedelta(minutes=30))} to "
           f"{fmt_local(dom, valid + timedelta(minutes=30), with_day=False)}. An inventory with a seasonal cycle, not a measurement.")
    return M.save(L.fig, out)


def particle_figure(grid: Grid, rr: dict, hr: dict | None, f: dict | None, valid: datetime, out: Path) -> tuple[Path, int]:
    """Smoke from both 3 km models, dust from RRFS, and all fine particles from GEOS-CF."""
    dom = grid.dom
    L = M.Layout(dom, 4, key_h=1.06, bar_y=0.5)
    rr = dict(rr)
    if "dust" in rr:
        rr["dust_all"] = rr["dust"] + rr.get("dust_coarse", 0.0)
    cf = None
    if f is not None and "pm25" in f:
        cgrid, (j, i) = cf_grid(dom, f)
        cf = (cgrid, f["pm25"][np.ix_(j, i)])
    panels = [("Smoke near the surface, HRRR", grid, None if hr is None else hr.get("smoke"), SMOKE_CMAP, SMOKE_NORM, SMOKE_LEVELS),
              ("Smoke near the surface, RRFS", grid, rr.get("smoke"), SMOKE_CMAP, SMOKE_NORM, SMOKE_LEVELS),
              ("Dust near the surface, RRFS", grid, rr.get("dust_all"), DUST_CMAP, DUST_NORM, SMOKE_LEVELS),
              ("All fine particles (PM2.5), GEOS-CF", cf[0] if cf else grid, cf[1] if cf else None, PM_CMAP, PM_NORM, PM_LEVELS)]
    fires = 0
    for k, (ax, (head, g, data, cmap, norm, levels)) in enumerate(zip(L.axes, panels)):
        M.base(ax, dom, labels=(k == 0), lw=0.8)
        if data is not None:
            M.fill(ax, g, data, cmap, norm, mask_below=levels[0])
        if k == 1:
            fires = _fires(ax, grid, rr.get("frp"))
        M.tag(ax, head, None if data is not None else "not available at this hour")
    L.bar(0.012, 0.3, SMOKE_CMAP, SMOKE_NORM, "Smoke, µg/m³", ticks=SMOKE_LEVELS)
    L.bar(0.345, 0.3, DUST_CMAP, DUST_NORM, "Dust up to 10 µm, µg/m³", ticks=SMOKE_LEVELS)
    L.bar(0.678, 0.3, PM_CMAP, PM_NORM, "PM2.5 from all sources, µg/m³", ticks=PM_LEVELS)
    ax_k = L.fig.add_axes(L._rect(0.012, 0.03, 0.05, 0.16))
    ax_k.set_axis_off()
    ax_k.set_xlim(0, 1)
    ax_k.set_ylim(0, 1)
    ax_k.scatter([0.3], [0.5], s=26, marker="^", c=FIRE, edgecolors="white", linewidths=0.5)
    n = "no grid cells" if fires == 0 else ("1 grid cell" if fires == 1 else f"{fires} grid cells")
    L.note(f"Fires the RRFS is burning at 5 MW or more ({n} on this map). Valid {fmt_local(dom, valid)}; "
           "the GEOS-CF panel is the mean of the following hour.", x=0.012 + 0.024)
    return M.save(L.fig, out), fires


# ------------------------------------------------------------------ numbers
def cf_numbers(dom: Domain, f: dict) -> dict:
    grid, (j, i) = cf_grid(dom, f)
    out = {}
    for t in dom.targets:
        m = _box(grid, t)
        row = {}
        for k in ("nh3", "nox", "hno3", "nh3_col", "no2_col", "e_nh3", "e_no", "pm25", "pm_an"):
            if k in f and m.any():
                a = f[k][np.ix_(j, i)][m]
                row[k] = float(np.nanmean(a))
                row[k + "_max"] = float(np.nanmax(a))
        out[t.key] = row
    return out


def aer_numbers(grid: Grid, a: dict) -> dict:
    out = {}
    for t in grid.dom.targets:
        m = _box(grid, t)
        row = {}
        for k in ("smoke", "pm25"):
            if k in a:
                row[k], row[k + "_max"] = float(np.nanmean(a[k][m])), float(np.nanmax(a[k][m]))
        if "dust" in a:
            d = a["dust"] + a.get("dust_coarse", 0.0)
            row["dust"], row["dust_max"] = float(np.nanmean(d[m])), float(np.nanmax(d[m]))
        if "frp" in a:
            row["fires"] = int((np.nan_to_num(a["frp"][m]) >= 5.0).sum())
        out[t.key] = row
    return out


# ---------------------------------------------------------------------- main
def build(cycle: datetime, out: Path, days=(1, 2, 3, 4)) -> dict:
    S.setup()
    brief_file = out / "brief.json"
    brief = json.loads(brief_file.read_text())
    grids = {d.key: _grid(d) for d in BRIEF_DOMAINS}
    block = {"domains": {d.key: {"days": {}} for d in BRIEF_DOMAINS}, "geoscf": None}
    for dom in BRIEF_DOMAINS:
        info = brief["domains"][dom.key]
        info["figures"] = [f for f in info["figures"] if not f["id"].startswith(("nitrogen_", "emission_", "particles_"))]

    try:
        t0, nt = cf_axis(COLLS["chm"][0])
        block["geoscf"] = {"first": t0.strftime("%Y-%m-%dT%H:%MZ"), "hours": nt,
                           "run": (t0 - timedelta(minutes=30)).strftime("%HZ %-d %b")}
    except Exception as e:  # noqa: BLE001
        print(f"chem: GEOS-CF not reachable ({type(e).__name__}: {e})")
        t0, nt = None, 0

    mid = (FLIGHT_WINDOW[0] + FLIGHT_WINDOW[1]) // 2
    for day in days:
        for dom in BRIEF_DOMAINS:
            info = brief["domains"][dom.key]
            if day > len(info["days"]):
                continue
            label = info["days"][day - 1]["label"]
            hour = local_to_utc(dom, day_date(cycle, dom, day), mid)
            rec = block["domains"][dom.key]["days"].setdefault(str(day), {"label": label})
            new, f = [], None
            # nitrogen from GEOS-CF: the hourly mean that starts at the middle of the window
            if t0 is not None:
                valid = hour + timedelta(minutes=30)
                try:
                    f = cf_fields(valid, t0, nt)
                except Exception as e:  # noqa: BLE001
                    print(f"chem day {day} {dom.key}: GEOS-CF failed ({type(e).__name__}: {e})")
                    f = None
                if f:
                    src = f"NASA GEOS-CF, {block['geoscf']['run']} forecast, 0.25 degree"
                    p = nitrogen_figure(dom, f, valid, out / dom.key / f"nitrogen_d{day}.png")
                    new.append({"id": f"nitrogen_d{day}", "group": "Chemistry", "title": f"Nitrogen species, {label}",
                                "source": src, "note": "Higher values are what the flights are looking for.",
                                "file": f"{dom.key}/{p.name}"})
                    if "e_nh3" in f:
                        p = emission_figure(dom, f, valid, out / dom.key / f"emission_d{day}.png")
                        new.append({"id": f"emission_d{day}", "group": "Chemistry", "title": f"Nitrogen emissions in the model, {label}",
                                    "source": src, "note": "Emissions as the model applies them, not measurements.",
                                    "file": f"{dom.key}/{p.name}"})
                    rec["nitrogen"] = cf_numbers(dom, f)
                    rec["nitrogen_time"] = fmt_local(dom, hour)
            # smoke, dust and particles from RRFS (and HRRR while it lasts)
            if day <= 3:
                fh = int(round((hour - cycle).total_seconds() / 3600))
                rr = hr = None
                try:
                    rr = aerosol("rrfs", cycle, fh, grids) if 1 <= fh <= 84 else None
                    hr = aerosol("hrrr", cycle, fh, grids) if 1 <= fh <= 48 else None
                except Exception as e:  # noqa: BLE001
                    print(f"chem day {day}: smoke fields failed ({type(e).__name__}: {e})")
                if rr:
                    p, fires = particle_figure(grids[dom.key], rr[dom.key], hr[dom.key] if hr else None, f, hour,
                                               out / dom.key / f"particles_d{day}.png")
                    new.append({"id": f"particles_d{day}", "group": "Chemistry", "title": f"Smoke, dust and fine particles, {label}",
                                "source": f"RRFS and HRRR-Smoke, {cycle:%HZ %-d %b} runs, 8 m above ground"
                                          + (f"; GEOS-CF, {block['geoscf']['run']} run" if f else ""),
                                "note": "Smoke and dust change what the instruments see and how far the crew can see.",
                                "file": f"{dom.key}/{p.name}"})
                    rec["aerosol"] = aer_numbers(grids[dom.key], rr[dom.key])
                    rec["fires_on_map"] = fires
            info["figures"] += new
        print(f"chem day {day}: done", flush=True)
    brief["chem"] = block
    brief_file.write_text(json.dumps(brief, indent=1))
    return block


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    build(datetime.strptime(argv[0], "%Y%m%d%H").replace(tzinfo=UTC), Path(argv[1]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
