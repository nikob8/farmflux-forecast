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
import time
import sys
import os
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from functools import lru_cache
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from . import cams, camsemis, fetch, maps as M, style as S
from .config import BRIEF_DOMAINS, DOMAINS, FLIGHT_WINDOW, UTC, Domain, day_date, fmt_local, local_to_utc
from .icing import Grid, _box, _crop, _grid

GDS = "https://opendap.nccs.nasa.gov/dods/gmao/geos-cf/v2/fcst/{coll}.latest"
COLLS = {
    "chm": ("chm_tavg_1hr_glo_L1440x721_slv", ("nh3", "no", "no2", "hno3", "pm25_rh35", "pm25nh4_rh35", "pm25nit_rh35")),
    "xgc": ("xgc_tavg_1hr_glo_L1440x721_slv", ("tropcol_nh3", "tropcol_no2")),
    "ems": ("ems_tavg_1hr_glo_L1440x721_slv", ("emis_nh3_agr", "emis_no_soil")),
    "met": ("met_tavg_1hr_glo_L1440x721_slv", ("zpbl",)),      # the model's own mixing layer height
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
    cut = payload.find(b"Data:\n")
    if cut < 0:                                     # the server answered with a message instead of data
        said = " ".join(re.sub(r"<[^>]+>", " ", payload[:600].decode("latin-1", "replace")).split())
        raise ValueError(f"the server sent no data: {said[:160]!r}")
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


def _cf_cache(key: str, t0: datetime, idx: int) -> Path:
    valid = t0 + timedelta(hours=idx)
    return CF_DIR / f"{t0:%Y%m%d%H%M}" / f"{key}{len(COLLS[key][1])}_{valid:%Y%m%d%H%M}.npz"


def _cf_index(valid: datetime, t0: datetime) -> int:
    return int(round((valid - t0).total_seconds() / 3600))


def _cf_request(key: str, a: int, b: int) -> dict:
    """Hourly steps a..b of one collection over the lower 48 box: {name: (steps, lat, lon)}, with lat and lon."""
    coll, names = COLLS[key]
    w, e, s, n = BOX
    x0, x1 = int(round((w + 180) / 0.25)), int(round((e + 180) / 0.25))
    y0, y1 = int(round((s + 90) / 0.25)), int(round((n + 90) / 0.25))
    dims = _cf_dims(coll)
    parts = []
    for v in names:
        if v not in dims:
            continue
        lev = "[0:0]" if dims[v] == 4 else ""
        parts.append(f"{v}.{v}[{a}:{b}]{lev}[{y0}:{y1}][{x0}:{x1}]")
    url = GDS.format(coll=coll) + ".dods?" + ",".join(parts).replace("[", "%5B").replace("]", "%5D")
    arr = _dap_arrays(fetch.http_get(url, tries=3, timeout=120))
    out = {v: np.where(np.abs(x) > 1e14, np.nan, x).reshape(b - a + 1, y1 - y0 + 1, x1 - x0 + 1).astype("f4")
           for v, x in arr.items() if v in names}
    out["lat"] = (np.arange(y0, y1 + 1) * 0.25 - 90).astype("f4")
    out["lon"] = (np.arange(x0, x1 + 1) * 0.25 - 180).astype("f4")
    return out


def _cf_save(key: str, t0: datetime, idx: int, got: dict, k: int) -> dict:
    one = {name: (v[k] if v.ndim == 3 else v) for name, v in got.items()}
    cache = _cf_cache(key, t0, idx)
    cache.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(cache, **one)
    return one


def cf_fetch(key: str, valid: datetime, t0: datetime, nt: int, cached_only: bool = False) -> dict | None:
    """One hourly mean of one collection over the lower 48 box. Cached on disk.
    With ``cached_only`` nothing is downloaded: an hour that is not on disk gives None."""
    idx = _cf_index(valid, t0)
    if not 0 <= idx < nt:
        return None
    cache = _cf_cache(key, t0, idx)
    if cache.exists():
        return dict(np.load(cache))
    if cached_only:
        return None
    return _cf_save(key, t0, idx, _cf_request(key, idx, idx), 0)


CF_WAITS = (30, 90, 180)        # seconds between tries when a collection stops answering
_sleep = time.sleep


def cf_prefetch(want: dict, t0: datetime, nt: int, most: int = 4) -> dict:
    """Download many hours ahead of use. ``want`` maps a collection key to the valid times needed.

    NASA's server takes a few seconds for every hour of every collection, however the hours are asked
    for, and drops an answer that takes longer than about a minute. So the hours go out in short runs
    of neighbouring hours (at most ``most``), one collection per thread, each thread on one connection.
    A collection that fails is asked again for its missing hours after 30, 90 and 180 s, then it
    stops there: the hours it did not get are simply not on disk.
    Returns {key: (hours now on disk, hours wanted)}."""
    def one(key: str) -> tuple:
        idx = sorted({k for k in (_cf_index(v, t0) for v in want[key]) if 0 <= k < nt})

        def runs_left() -> list[list[int]]:
            runs: list[list[int]] = []
            for k in idx:
                if _cf_cache(key, t0, k).exists():
                    continue
                if runs and k == runs[-1][1] + 1 and k - runs[-1][0] < most:
                    runs[-1][1] = k
                else:
                    runs.append([k, k])
            return runs

        for tries in range(len(CF_WAITS) + 1):
            try:
                for a, b in runs_left():
                    try:
                        got = _cf_request(key, a, b)
                    except FileNotFoundError:
                        raise
                    except Exception:  # noqa: BLE001  a run that took too long: once more, an hour at a time
                        if a == b:
                            raise
                        for k in range(a, b + 1):
                            _cf_save(key, t0, k, _cf_request(key, k, k), 0)
                        continue
                    for k in range(a, b + 1):
                        _cf_save(key, t0, k, got, k - a)
                break
            except Exception as e:  # noqa: BLE001
                why = f"{type(e).__name__}: {str(e)[:200]}"
                if isinstance(e, FileNotFoundError) or tries == len(CF_WAITS):
                    print(f"chem: GEOS-CF {key} stopped answering ({why})", flush=True)
                    break
                # the server shuts a machine out for a few minutes now and then, and the files of a
                # new run arrive one collection at a time: ask again for what is still missing
                print(f"chem: GEOS-CF {key} did not answer ({why}); asking again in {CF_WAITS[tries]:g} s", flush=True)
                _sleep(CF_WAITS[tries])
                fetch._down.clear()
                fetch._throttled.clear()
        return key, (sum(_cf_cache(key, t0, k).exists() for k in idx), len(idx))

    keys = [k for k in want if want[k]]
    if not keys:
        return {}
    with ThreadPoolExecutor(len(keys)) as ex:
        return dict(ex.map(one, keys))


def cf_grid(dom: Domain, d: dict) -> tuple[Grid, tuple]:
    """A map grid for the part of a GEOS-CF subset that covers ``dom``."""
    w, e, s, n = dom.extent
    j = np.where((d["lat"] >= s - 0.5) & (d["lat"] <= n + 0.5))[0]
    i = np.where((d["lon"] >= w - 0.5) & (d["lon"] <= e + 0.5))[0]
    lon, lat = np.meshgrid(d["lon"][i], d["lat"][j])
    return Grid(f"geoscf{len(i)}x{len(j)}", dom, lon, lat, (j[0], j[-1] + 1, i[0], i[-1] + 1)), (j, i)


def cf_fields(valid: datetime, t0: datetime, nt: int, cached_only: bool = False) -> dict | None:
    """What the hourly maps draw from GEOS-CF for one hour, in plotting units."""
    got = {k: cf_fetch(k, valid, t0, nt, cached_only) for k in ("chm", "xgc")}
    if got["chm"] is None:
        return None
    c, x = got["chm"], got["xgc"] or {}
    out = {"lat": c["lat"], "lon": c["lon"], "nh3": c["nh3"] * 1e9, "nox": (c["no"] + c["no2"]) * 1e9}
    if "hno3" in c:
        out["hno3"] = c["hno3"] * 1e9
    if "pm25_rh35" in c:                                   # already in micrograms per m3
        out["pm25"] = c["pm25_rh35"]
    if "pm25nh4_rh35" in c and "pm25nit_rh35" in c:
        out["pm_an"] = c["pm25nh4_rh35"] + c["pm25nit_rh35"]
    if "tropcol_nh3" in x:
        out["nh3_col"], out["no2_col"] = x["tropcol_nh3"], x["tropcol_no2"]
    # Mixing layer height, for the tables only. Near-surface values rise when it is shallow (morning,
    # and from mid afternoon in winter) with no more gas in the column, so the table shows it beside them.
    m = cf_fetch("met", valid, t0, nt, cached_only=True)
    if m and "zpbl" in m and m["zpbl"].shape == c["nh3"].shape:
        out["pbl"] = m["zpbl"]
    return out


EMIS_EVERY = 3                # hours between the samples of a day's emissions
EMIS_MIN = 6                  # of the 8 samples in a day, how many must be there


def emission_times(dom: Domain, date, t0: datetime, nt: int) -> list[datetime]:
    """The hourly means that stand for one local day: every third hour, on the same clock hours
    (UTC) for every region and day, so neighbouring days and regions share their downloads."""
    out = []
    for h in range(24):
        v = local_to_utc(dom, date, h) + timedelta(minutes=30)
        if v.hour % EMIS_EVERY == 0 and 0 <= _cf_index(v, t0) < nt:
            out.append(t0 + timedelta(hours=_cf_index(v, t0)))
    return out


def cf_day_emissions(dom: Domain, date, t0: datetime, nt: int, cached_only: bool = False) -> dict | None:
    """What GEOS-CF emits, averaged over one local day, in ng per m2 per s:
    {"lat", "lon", "e_nh3", "e_no", "hours"}. The mean of eight hourly means three hours apart, which
    follows the daily cycle closely. None when fewer than EMIS_MIN of them are in the forecast."""
    parts = [cf_fetch("ems", v, t0, nt, cached_only) for v in emission_times(dom, date, t0, nt)]
    parts = [p for p in parts if p and "emis_nh3_agr" in p and "emis_no_soil" in p]
    if len(parts) < EMIS_MIN:
        return None
    return {"lat": parts[0]["lat"], "lon": parts[0]["lon"], "hours": len(parts),
            "e_nh3": np.mean([p["emis_nh3_agr"] for p in parts], axis=0) * 1e12,          # kg to ng
            "e_no": np.mean([p["emis_no_soil"] for p in parts], axis=0) * 1e12}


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


EMIS = [("e_nh3", "nh3_agr", "farm ammonia", "NH3 from agriculture, ng per m² per s"),
        ("e_no", "no_soil", "soil NO", "NO from soils, ng per m² per s")]


def emission_figure(dom: Domain, day_mean: dict | None, inv: dict | None, label: str, month: str, out: Path):
    """Four maps in a row: farm ammonia in GEOS-CF and in the CAMS inventory, then soil NO in both.
    Each pair shares one colour scale. GEOS-CF is its mean over the day, the inventory its mean over the month.
    The inventory is the published one, which is not exactly what ECMWF's forecast applies (see camsemis.py)."""
    scales = {"e_nh3": (ENH3_CMAP, ENH3_NORM, ENH3_LEVELS), "e_no": (ENO_CMAP, ENO_NORM, ENO_LEVELS)}
    L = M.Layout(dom, 4, key_h=1.06, bar_y=0.5)
    for c, (name, tag, word, unit) in enumerate(EMIS):
        cmap, norm, levels = scales[name]
        ax = L.axes[c * 2]
        M.base(ax, dom, labels=(c == 0), lw=0.8)
        have = day_mean is not None and name in day_mean
        if have:
            grid, (j, i) = cf_grid(dom, day_mean)
            M.fill(ax, grid, day_mean[name][np.ix_(j, i)], cmap, norm, mask_below=levels[0])
        M.tag(ax, f"GEOS-CF · {word}", f"mean of {label}" if have else "no data")
        ax = L.axes[c * 2 + 1]
        M.base(ax, dom, labels=False, lw=0.8)
        have = inv is not None and tag in inv
        if have:
            grid, (j, i) = cams._grid(dom, inv[tag], "camsemis")
            M.fill(ax, grid, inv[tag]["v"][np.ix_(j, i)], cmap, norm, mask_below=levels[0])
        M.tag(ax, f"CAMS inventory · {word}", f"mean of {month}" if have else "no data")
        L.bar(0.012 + c * 0.499, 0.3, cmap, norm, unit, ticks=levels, ticklabels=[f"{v:g}" for v in levels])
    L.note("Emissions as inputs, not measurements. GEOS-CF (NASA): what the model emits, mean over the local day. "
           "CAMS: the published monthly inventories, a stand-in for what ECMWF's forecast applies.")
    return M.save(L.fig, out)


def emis_numbers(dom: Domain, day_mean: dict | None, inv: dict | None) -> dict:
    """Box means in ng per m2 per s: GEOS-CF over the day (``_day``) and the CAMS inventory over the month (``_cams``)."""
    out = {t.key: {} for t in dom.targets}
    if day_mean is not None:
        grid, (j, i) = cf_grid(dom, day_mean)
        for t in dom.targets:
            m = _box(grid, t)
            if m.any():
                for name, *_ in EMIS:
                    out[t.key][name + "_day"] = float(np.nanmean(day_mean[name][np.ix_(j, i)][m]))
    for name, tag, *_ in EMIS:
        if inv is None or tag not in inv:
            continue
        grid, (j, i) = cams._grid(dom, inv[tag], "camsemis")
        a = inv[tag]["v"][np.ix_(j, i)]
        for t in dom.targets:
            m = _box(grid, t)
            if not m.any():                                  # a box smaller than the grid takes its nearest point
                w, e, s, n = t.box
                d2 = (grid.lon - (w + e) / 2) ** 2 + (grid.lat - (s + n) / 2) ** 2
                m = d2 == d2.min()
            if np.isfinite(a[m]).any():
                out[t.key][name + "_cams"] = float(np.nanmean(a[m]))
    return out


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
        for k in ("nh3", "nox", "hno3", "nh3_col", "no2_col", "pm25", "pm_an", "pbl"):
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
HOURLY = ("nitrogen", "particles")            # the products drawn for every hour of the flight window
TITLES = {"nitrogen": "Nitrogen species", "particles": "Smoke, dust and fine particles"}
NOTES = {"nitrogen": "Higher values are what the flights are looking for.",
         "particles": "Smoke and dust change what the instruments see and how far the crew can see."}
_GRIDS: dict = {}


def _grids() -> dict:
    if not _GRIDS:
        _GRIDS.update({d.key: _grid(d) for d in BRIEF_DOMAINS})
    return _GRIDS


def _aer_job(job) -> tuple:
    """Download and cache the smoke fields of one model hour in a worker process."""
    model, cycle, fh = job
    try:
        return model, fh, aerosol(model, cycle, fh, _grids()) is not None, ""
    except Exception as e:  # noqa: BLE001
        return model, fh, False, f"{type(e).__name__}: {e}"


def _frame(job) -> str:
    """Draw one hourly map in a worker process. Every field it needs is already cached on disk."""
    kind, key, hour, t0, nt, cycle, fh, hrrr, out = job
    S.setup()
    dom = DOMAINS[key]
    f = cf_fields(hour + timedelta(minutes=30), t0, nt, cached_only=True) if t0 is not None else None
    if kind == "nitrogen":
        return str(nitrogen_figure(dom, f, hour + timedelta(minutes=30), Path(out)))
    grids = _grids()
    rr = aerosol("rrfs", cycle, fh, grids)
    hr = aerosol("hrrr", cycle, fh, grids) if hrrr else None
    return str(particle_figure(grids[key], rr[key], hr[key] if hr else None, f, hour, Path(out))[0])


def _pool(fn, jobs: list, workers: int | None = None) -> list:
    workers = workers or max(1, min(4, os.cpu_count() or 1))
    if workers == 1 or len(jobs) < 3:
        return [fn(j) for j in jobs]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(fn, jobs))


def build(cycle: datetime, out: Path, days=(1, 2, 3, 4)) -> dict:
    S.setup()
    brief_file = out / "brief.json"
    brief = json.loads(brief_file.read_text())
    grids = _grids()
    block = {"domains": {d.key: {"days": {}} for d in BRIEF_DOMAINS}, "geoscf": None, "camsemis": None}
    for dom in BRIEF_DOMAINS:
        info = brief["domains"][dom.key]
        info["figures"] = [f for f in info["figures"] if not f["id"].startswith(("nitrogen_", "emission_", "particles_"))]
        for kind in HOURLY:                       # the day's own map is now the middle hour's file
            for old in (out / dom.key).glob(f"{kind}_d*.png"):
                old.unlink()

    try:
        t0, nt = cf_axis(COLLS["chm"][0])
        block["geoscf"] = {"first": t0.strftime("%Y-%m-%dT%H:%MZ"), "hours": nt,
                           "run": (t0 - timedelta(minutes=30)).strftime("%HZ %-d %b")}
    except Exception as e:  # noqa: BLE001
        print(f"chem: GEOS-CF not reachable ({type(e).__name__}: {e})")
        t0, nt = None, 0

    hours = list(range(FLIGHT_WINDOW[0], FLIGHT_WINDOW[1] + 1))          # local hours of the flight window
    mid = (FLIGHT_WINDOW[0] + FLIGHT_WINDOW[1]) // 2
    plan = [(day, dom) for day in days for dom in BRIEF_DOMAINS if day <= len(brief["domains"][dom.key]["days"])]
    when = {(day, dom.key, h): local_to_utc(dom, day_date(cycle, dom, day), h) for day, dom in plan for h in hours}

    # Everything the maps need from GEOS-CF is downloaded first, the three collections side by side.
    # After this nothing below asks NASA's server again: an hour that did not arrive is left out.
    if t0 is not None:
        frames_at = [t + timedelta(minutes=30) for t in when.values()]
        emis_at = [v for day, dom in plan for v in emission_times(dom, day_date(cycle, dom, day), t0, nt)]
        got = cf_prefetch({"chm": frames_at, "xgc": frames_at, "met": frames_at, "ems": emis_at}, t0, nt)
        print("chem: GEOS-CF hours on disk: " + ", ".join(f"{k} {a} of {b}" for k, (a, b) in got.items()), flush=True)
    fhs = sorted({int(round((t - cycle).total_seconds() / 3600)) for (day, _, _), t in when.items() if day <= 3})
    aer_jobs = [("rrfs", cycle, fh) for fh in fhs if 1 <= fh <= 84] + [("hrrr", cycle, fh) for fh in fhs if 1 <= fh <= 48]
    have = {(m, fh): ok for m, fh, ok, err in _pool(_aer_job, aer_jobs)
            if not (err and print(f"chem: {m} smoke at hour {fh} failed ({err})"))}
    print(f"chem: smoke fields for {sum(have.values())} of {len(aer_jobs)} model hours", flush=True)

    inventories: dict = {}
    jobs = []
    for day, dom in plan:
        info = brief["domains"][dom.key]
        label = info["days"][day - 1]["label"]
        date = day_date(cycle, dom, day)
        rec = block["domains"][dom.key]["days"].setdefault(str(day), {"label": label})
        new, frames = [], []
        src_cf = f"NASA GEOS-CF, {block['geoscf']['run']} forecast, 0.25 degree" if t0 is not None else ""
        for h in hours:
            hour = when[(day, dom.key, h)]
            clock = fmt_local(dom, hour, with_day=False)
            fr = {"h": h, "clock": clock, "time": fmt_local(dom, hour), "figs": {}}
            f = None
            if t0 is not None:                          # the hourly mean that starts at this hour
                f = cf_fields(hour + timedelta(minutes=30), t0, nt, cached_only=True)
            if f:
                fid = f"nitrogen_d{day}_h{h:02d}"
                jobs.append(("nitrogen", dom.key, hour, t0, nt, cycle, 0, False, str(out / dom.key / f"{fid}.png")))
                new.append({"id": fid, "group": "Chemistry by hour", "title": f"{TITLES['nitrogen']}, {label}, {clock}",
                            "source": src_cf, "note": NOTES["nitrogen"], "file": f"{dom.key}/{fid}.png"})
                fr["figs"]["nitrogen"] = fid
                fr["nitrogen"] = cf_numbers(dom, f)
            # smoke, dust and particles from RRFS (and HRRR while it lasts)
            fh = int(round((hour - cycle).total_seconds() / 3600))
            if day <= 3 and have.get(("rrfs", fh)):
                rr = aerosol("rrfs", cycle, fh, grids)
                hrrr = bool(have.get(("hrrr", fh)))
                fid = f"particles_d{day}_h{h:02d}"
                jobs.append(("particles", dom.key, hour, t0 if f else None, nt, cycle, fh, hrrr, str(out / dom.key / f"{fid}.png")))
                new.append({"id": fid, "group": "Chemistry by hour", "title": f"{TITLES['particles']}, {label}, {clock}",
                            "source": f"RRFS and HRRR-Smoke, {cycle:%HZ %-d %b} runs, 8 m above ground"
                                      + (f"; GEOS-CF, {block['geoscf']['run']} run" if f else ""),
                            "note": NOTES["particles"], "file": f"{dom.key}/{fid}.png"})
                fr["figs"]["particles"] = fid
                fr["aerosol"] = aer_numbers(grids[dom.key], rr[dom.key])
                fr["fires_on_map"] = int((np.nan_to_num(rr[dom.key]["frp"]) >= 5.0).sum()) if "frp" in rr[dom.key] else 0
            if fr["figs"]:
                frames.append(fr)
        # The middle of the window stands for the day wherever one map is wanted: the decks and the day buttons.
        if frames:
            m = min(range(len(frames)), key=lambda k: abs(frames[k]["h"] - mid))
            for kind in HOURLY:
                k = m if kind in frames[m]["figs"] else next((i for i, fr in enumerate(frames) if kind in fr["figs"]), None)
                if k is None:
                    continue
                one = next(x for x in new if x["id"] == frames[k]["figs"][kind])
                new.append({**one, "id": f"{kind}_d{day}", "group": "Chemistry", "title": f"{TITLES[kind]}, {label}"})
            rec["hours"], rec["mid"] = frames, m
            if "nitrogen" in frames[m]:
                rec["nitrogen"], rec["nitrogen_time"] = frames[m]["nitrogen"], frames[m]["time"]
            if "aerosol" in frames[m]:
                rec["aerosol"], rec["fires_on_map"] = frames[m]["aerosol"], frames[m]["fires_on_map"]
        # emissions: GEOS-CF over the local day beside the monthly inventory behind CAMS
        ym = (date.year, date.month)
        if ym not in inventories:
            inventories[ym] = camsemis.load(*ym)
            if inventories[ym] and block["camsemis"] is None:
                block["camsemis"] = {**inventories[ym]["meta"], "label": date.strftime("%B %Y"), "month_name": date.strftime("%B")}
        inv, day_mean = inventories[ym], None
        if t0 is not None:
            day_mean = cf_day_emissions(dom, date, t0, nt, cached_only=True)
        if day_mean is not None or inv is not None:
            p = emission_figure(dom, day_mean, inv, label, date.strftime("%B"), out / dom.key / f"emission_d{day}.png")
            both = day_mean is not None and inv is not None
            new.append({"id": f"emission_d{day}", "group": "Chemistry",
                        "title": f"Nitrogen emissions{': GEOS-CF and the CAMS inventory' if both else ' in the model'}, {label}",
                        "source": "; ".join(x for x in (src_cf if day_mean is not None else "",
                                                        "CAMS global emission inventories (ECMWF, Copernicus)" if inv else "") if x),
                        "note": "Emissions that go into the models, not measurements.", "file": f"{dom.key}/{p.name}"})
            rec["emission"] = emis_numbers(dom, day_mean, inv)
            rec["emission_hours"] = day_mean["hours"] if day_mean is not None else None
        info["figures"] += new
        print(f"chem day {day} {dom.key}: {len(frames)} hours", flush=True)
    _pool(_frame, jobs)
    print(f"chem: {len(jobs)} hourly maps drawn", flush=True)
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
