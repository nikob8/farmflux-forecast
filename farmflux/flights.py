"""Fly the flight plans through the forecast.

    python -m farmflux.flights 2026121412 out/2026121412

Every plan in ``flightplans/`` (see flightplan.py) is flown through the RRFS forecast on Days 1 to 3 for several
take-off times. At each half minute the model is read where the aircraft would be at that time: hourly 3 km fields,
interpolated in time and in height, nearest grid point across. The page shows the values along the flight, the air
above and below it, and the wind against every flux line.

Files, all under ``out/<cycle>/flights/``:
  <plan>.json            the path (time, place, height, legs, waypoints) and one line of results per run
  <plan>_d1_h10.json     the forecast along that path for one day and one take-off hour
  <plan>_map.png         the base map; its edges are in <plan>.json, so the page can draw on it

This is a forecast along a preliminary plan. It does not replace a flight weather briefing.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import warnings
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from . import fetch, flightplan
from .config import DOMAINS, UTC, WindRule, day_date, fmt_local, local_to_utc
from .cube import FT, Run

warnings.filterwarnings("ignore")

TAKEOFFS = (9, 10, 11, 12)        # local hours
STEP = 0.5                        # minutes between samples along the flight
RRFS_PRS = ("https://noaa-rrfs-ops-pds.s3.amazonaws.com/rrfs.{c:%Y%m%d}/{c:%H}/"
            "rrfs.t{c:%H}z.prslev.3km.f{fh:03d}.conus.grib2")
LAST_FH = 84
PRESSURE = (1000, 975, 950, 925, 900, 875, 850, 825, 800, 775, 750, 700, 650, 600)      # hPa, to about 14,000 ft
VARS = {"z": "HGT", "t": "TMP", "rh": "RH", "u": "UGRD", "v": "VGRD", "qc": "CLMR", "qi": "ICMR"}
NEAR_GROUND = 100.0               # m: pressure levels closer to the ground than this are left out
TOP_FT = 11000.0                  # top of the height panel, feet above ground
ROWS = 44                         # rows of the height panel, closer together near the ground (square-root spacing)
CLOUD = 1.0e-5                    # kg/kg of cloud water and ice that counts as being in cloud
STORE = fetch.DATA / "flights"


def heights_ft() -> np.ndarray:
    """Feet above ground of the rows of the height panel."""
    return TOP_FT * (np.arange(ROWS) / (ROWS - 1)) ** 2


# ---------------------------------------------------------------- model columns
def _points(plans) -> dict:
    """Per plan: the sample times (minutes) of its science part and where the aircraft is."""
    out = {}
    for p in plans:
        a, b = p.work
        t = np.arange(math.ceil(a / STEP), math.floor(b / STEP) + 1) * STEP
        lon, lat, trk = p.position(t)
        out[p.key] = {"t": t, "lon": lon, "lat": lat, "trk": trk}
    return out


def _nearest(run: Run, lon, lat) -> np.ndarray:
    """Flat index of the nearest grid point for each place."""
    from scipy.spatial import cKDTree

    c = math.cos(math.radians(float(np.mean(lat))))
    tree = cKDTree(np.c_[run.lon.ravel() * c, run.lat.ravel()])
    return tree.query(np.c_[np.asarray(lon) * c, np.asarray(lat)])[1]


def _hour_file(cycle: datetime, fh: int, tag: str) -> Path:
    return STORE / f"{cycle:%Y%m%d%H}" / f"f{fh:03d}_{tag}.npz"


def _fetch_hour(job) -> str:
    """Read the model columns under every plan of one region for one forecast hour."""
    cycle, fh, dom_key, tag, cells = job
    f = _hour_file(cycle, fh, tag)
    if f.exists():
        return f"f{fh:03d} cached"
    run = Run("rrfs", cycle, DOMAINS[dom_key])
    win = np.load(fetch.grid_file(run.model, run.dom))["win"]
    j0, j1, i0, i1 = (int(x) for x in win)
    want = {f"{k}_{p}": [f":{v}:{p} mb:"] for k, v in VARS.items() for p in PRESSURE}
    url = RRFS_PRS.format(c=cycle, fh=fh)
    try:
        rng = fetch._ranges_ncep(fetch.http_get(url + ".idx").decode(), want, fh)
        msgs = fetch.fetch_messages(url, rng)
        got = {}
        for name in list(msgs):
            got[name] = fetch.decode(msgs.pop(name))[j0:j1, i0:i1].ravel()[cells].astype("f4")
        blank = np.full(len(cells), np.nan, "f4")
        out = {k: np.stack([got.get(f"{k}_{p}", blank) for p in PRESSURE]) for k in VARS}
        valid = cycle + timedelta(hours=fh)
        for k in ("u10", "v10", "u80", "v80", "t2m", "d2m", "hpbl", "apcp1h", "refc"):
            a = run.raw(k, valid)
            out["s_" + k] = blank if a is None else a.ravel()[cells].astype("f4")
        c = run.get("ceil_ft", valid)
        out["s_ceil"] = blank if c is None else c.ravel()[cells].astype("f4")
        # the model's winds follow its own grid: turn them to true east and north
        cs, sn = (x.ravel()[cells] for x in run._rot)
        for a, b in (("u", "v"), ("s_u10", "s_v10"), ("s_u80", "s_v80")):
            out[a], out[b] = cs * out[a] + sn * out[b], -sn * out[a] + cs * out[b]
        out["orog"] = run.orog.ravel()[cells].astype("f4")
    except Exception as e:  # noqa: BLE001
        return f"f{fh:03d} ERROR {type(e).__name__}: {e}"
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp.npz")
    np.savez_compressed(tmp, **out)
    os.replace(tmp, f)
    return f"f{fh:03d} ok"


def rel_humidity(t_c, td_c):
    es = lambda x: np.exp(17.625 * x / (243.04 + x))
    return np.clip(100.0 * es(td_c) / es(t_c), 0, 100)


def column(d: dict, k: int, at_m: np.ndarray) -> dict:
    """One model column read at heights above ground (m): wind, temperature, humidity, cloud, potential temperature.

    The lowest levels are the 10 m and 80 m winds and the 2 m temperature and humidity; pressure levels follow
    from ``NEAR_GROUND`` up. Heights below the lowest level take its value."""
    agl = d["z"][:, k] - d["orog"][k]
    up = np.isfinite(agl) & (agl > NEAR_GROUND)
    o = np.argsort(agl[up])
    lev = agl[up][o]
    pick = lambda name: d[name][:, k][up][o]
    press = np.array(PRESSURE, "f8")[up][o]
    zw = np.r_[10.0, 80.0, lev]
    u = np.interp(at_m, zw, np.r_[d["s_u10"][k], d["s_u80"][k], pick("u")])
    v = np.interp(at_m, zw, np.r_[d["s_v10"][k], d["s_v80"][k], pick("v")])
    t2, zt = d["s_t2m"][k] - 273.15, np.r_[2.0, lev]
    t = np.interp(at_m, zt, np.r_[t2, pick("t") - 273.15])
    rh = np.interp(at_m, zt, np.r_[rel_humidity(t2, d["s_d2m"][k] - 273.15), np.clip(pick("rh"), 0, 100)])
    q = np.interp(at_m, zt, np.r_[0.0, np.nan_to_num(pick("qc")) + np.nan_to_num(pick("qi"))])
    # surface pressure from the lowest level above ground, then pressure falls off evenly in log with height
    p0 = press[0] * math.exp(lev[0] / (29.27 * (t2 + 273.15)))
    p = np.exp(np.interp(at_m, np.r_[0.0, lev], np.log(np.r_[p0, press])))
    theta = (t + 273.15) * (1000.0 / p) ** 0.2857
    return {"u": u, "v": v, "t": t, "rh": rh, "q": q, "th": theta}


# ------------------------------------------------------------------- one flight
def _blend(hours: dict, when: np.ndarray, get) -> np.ndarray:
    """Values at fractional forecast hours ``when`` from the two hours around each; ``get(fh)`` -> (..., n)."""
    lo = np.floor(when).astype(int)
    out = None
    for fh in sorted(set(lo)):
        m = lo == fh
        w = when[m] - fh
        a = get(fh) if fh in hours else None
        b = get(fh + 1) if fh + 1 in hours else None
        if a is None and b is None:
            continue
        a, b = (b if a is None else a), (a if b is None else b)
        v = a[..., m] * (1 - w) + b[..., m] * w
        if out is None:
            out = np.full(v.shape[:-1] + when.shape, np.nan)
        out[..., m] = v
    return out


def smooth(a: np.ndarray, half: int = 3) -> np.ndarray:
    """Running mean over 2 x ``half`` + 1 samples (3.5 minutes, about 12 nautical miles). The model's boundary-layer
    top jumps from one 3 km cell to the next, which says little about the depth the aircraft would find."""
    ok = np.isfinite(a)
    k = np.ones(2 * half + 1)
    n = np.convolve(ok, k, "same")
    return np.where(n > 0, np.convolve(np.where(ok, a, 0.0), k, "same") / np.maximum(n, 1), np.nan)


def compass_dir(u, v):
    return np.degrees(np.arctan2(-u, -v)) % 360.0


def leg_results(plan, pts: dict, s: dict, rule: WindRule | None) -> list[dict]:
    """What the forecast says about every leg of the science part."""
    good, poor = (rule.good_within, rule.poor_beyond) if rule else (30.0, 60.0)
    which = plan.leg_index(pts["t"])
    out = []
    for i, l in enumerate(plan.legs):
        m = which == i
        if not m.any():
            continue
        r = {"i": i}
        if np.isfinite(s["u"][m]).any():
            u, v = np.nanmean(s["u"][m]), np.nanmean(s["v"][m])
            r["ws"], r["wd"] = round(float(np.nanmean(np.hypot(s["u"][m], s["v"][m]))), 1), round(float(compass_dir(u, v)))
            r["pbl"] = round(float(np.nanmean(s["pbl"][m])))
            r["rel"] = round(float(np.nanmean(s["agl"][m] / np.maximum(s["pbl"][m], 50.0)) * 100))
            r["temp"] = round(float(np.nanmean(s["temp"][m])), 1)
            r["cloud"] = round(float(100 * np.nanmean(s["cloud"][m] >= CLOUD)))
            r["rain"] = round(float(np.nanmax(s["rain"][m])), 2)
            if l.flux:
                line = flightplan.bearing(plan.waypoints[l.a], plan.waypoints[l.b])
                # 90 = straight across the line. The mean of the angles met on the way, not the angle of the mean
                # wind: where the wind swings from side to side, the mean wind can point along a line it always crosses
                across = float(np.nanmean(np.abs((compass_dir(s["u"][m], s["v"][m]) - line + 90.0) % 180.0 - 90.0)))
                r["angle"] = round(across)
                cat = 0 if 90 - across <= good else (2 if 90 - across > poor else 1)
                r["cat"] = max(cat, 1) if r["ws"] < 2.0 else cat
        out.append(r)
    return out


def _surface_gas(pts: dict, valid: list[datetime]) -> dict:
    """GEOS-CF surface ammonia and nitrogen oxides (ppb) under the aircraft, from the hours the chemistry step
    left on disk. Empty when there are none."""
    from . import chem

    try:
        t0, nt = chem.cf_axis(chem.COLLS["chm"][0])
    except Exception:  # noqa: BLE001
        return {}
    out = {k: np.full(len(valid), np.nan) for k in ("nh3", "nox")}
    mean_at = [v.replace(minute=0, second=0, microsecond=0) + timedelta(minutes=30) for v in valid]     # hourly means
    for h in sorted(set(mean_at)):
        for near in (h, h + timedelta(hours=1), h - timedelta(hours=1)):
            f = chem.cf_fields(near, t0, nt, cached_only=True)
            if f:
                break
        if not f:
            continue
        m = np.array([x == h for x in mean_at])
        j = np.clip(np.round((pts["lat"][m] - f["lat"][0]) / 0.25).astype(int), 0, len(f["lat"]) - 1)
        i = np.clip(np.round((pts["lon"][m] - f["lon"][0]) / 0.25).astype(int), 0, len(f["lon"]) - 1)
        for k in out:
            if k in f:
                out[k][m] = f[k][j, i]
    return {k: v for k, v in out.items() if np.isfinite(v).any()}


def _list(a, nd=0, scale=1.0):
    return [None if not np.isfinite(x) else (int(round(x * scale)) if nd == 0 else round(float(x) * scale, nd)) for x in a]


def fly(plan, pts: dict, path: dict, hours: dict, cycle: datetime, takeoff: datetime, rule, run_file: Path) -> dict:
    """One plan, one take-off. Writes the run's file and returns its summary."""
    when = (takeoff - cycle).total_seconds() / 3600 + pts["t"] / 60
    at = path["at"]                              # per forecast hour: values at the aircraft and in the columns
    s = {"agl": path["agl"]}
    for k in ("u", "v", "temp", "rh", "cloud", "pbl", "rain", "ceil"):
        s[k] = _blend(hours, when, lambda fh, k=k: at[fh]["line"][k])
    if s["u"] is None or not np.isfinite(s["u"]).any():
        return {}
    s["pbl"] = smooth(s["pbl"])
    legs = leg_results(plan, pts, s, rule)
    valid = [takeoff + timedelta(minutes=float(m)) for m in pts["t"]]
    try:
        gas = _surface_gas(pts, valid)
    except Exception as e:  # noqa: BLE001
        print(f"flights: GEOS-CF left out ({type(e).__name__}: {e})")
        gas = {}
    every = slice(None, None, 2)                 # the height panel has one column a minute
    cur = {k: _blend(hours, when[every], lambda fh, k=k: at[fh]["wall"][k][:, every]) for k in ("u", "v", "rh", "th", "q")}
    q = np.nan_to_num(cur["q"])
    rec = {
        "ws": _list(np.hypot(s["u"], s["v"]), 1), "wd": _list(compass_dir(s["u"], s["v"])), "temp": _list(s["temp"], 1),
        "rh": _list(s["rh"]), "cloud": [int(x >= CLOUD) for x in np.nan_to_num(s["cloud"])], "pbl": _list(s["pbl"]),
        "ceil": _list(s["ceil"]), "rain": _list(s["rain"], 2), **{k: _list(v, 2) for k, v in gas.items()},
        "wall": {"n": int(cur["rh"].shape[1]), "rows": ROWS, "rh": _list(cur["rh"].ravel()),
                 "ws": _list(np.hypot(cur["u"], cur["v"]).ravel(), 1), "th": _list(cur["th"].ravel(), 1),
                 "cloud": "".join("1" if x >= CLOUD else "0" for x in q.ravel())},
        "legs": legs,
    }
    run_file.write_text(json.dumps(rec, separators=(",", ":")))
    flux = [l for l in legs if "cat" in l]
    uv = [(l["ws"], math.radians(l["wd"])) for l in flux]
    out = {"cats": [sum(l["cat"] == c for l in flux) for c in (0, 1, 2)], "file": f"flights/{run_file.name}"}
    if uv:
        x, y = sum(w * math.sin(d) for w, d in uv), sum(w * math.cos(d) for w, d in uv)
        out.update(ws=round(sum(w for w, _ in uv) / len(uv), 1), wd=round(math.degrees(math.atan2(x, y)) % 360),
                   pbl=round(float(np.mean([l["pbl"] for l in flux]))), rain=max(l["rain"] for l in legs if "rain" in l),
                   cloud=round(float(100 * np.mean([l["cloud"] for l in flux]))))
    return out


# --------------------------------------------------------------------- base map
def base_map(plan, dom, out: Path) -> dict:
    """Terrain, borders and towns under the science part of the plan. Longitude and latitude are evenly spaced
    on the picture, so the page can place anything on it from the returned edges."""
    import cartopy.crs as ccrs
    import cartopy.io.shapereader as shp
    import matplotlib.pyplot as plt

    from . import maps as M, style as S

    a, b = plan.work
    names = {w for l in plan.legs if l.code != "PD" and l.t0 >= a - 1 and l.t1 <= b + 1 and l.t0 > 3 for w in (l.a, l.b)}
    names |= {w for l in plan.flux for w in (l.a, l.b)}
    names.discard(plan.legs[0].a)
    x, y = [plan.waypoints[n][0] for n in names], [plan.waypoints[n][1] for n in names]
    c = math.cos(math.radians((min(y) + max(y)) / 2))
    cx, cy = (min(x) + max(x)) / 2, (min(y) + max(y)) / 2
    half_y = max((max(y) - min(y)) / 2 * 1.22, (max(x) - min(x)) / 2 * 1.22 * c * 0.95, 0.25)
    half_x = max((max(x) - min(x)) / 2 * 1.22, half_y / c * 0.86)
    w, e, s, n = cx - half_x, cx + half_x, cy - half_y, cy + half_y
    wide = 8.0
    fig = plt.figure(figsize=(wide, wide * (n - s) / ((e - w) * c)))
    ax = fig.add_axes([0, 0, 1, 1], projection=ccrs.PlateCarree())
    ax.set_extent((w, e, s, n), crs=ccrs.PlateCarree())
    ax.set_aspect("auto")
    ax.set_facecolor("#ffffff")
    try:
        run = Run("rrfs", datetime(2000, 1, 1, tzinfo=UTC), dom)          # only its grid and terrain are used
        cmap, norm = S.stepped(["#f4f2ea", "#e6e0cf", "#d3c9b0", "#bdb092", "#a39474"], [0, 60, 150, 300, 600, 1000, 1500, 2200])
        ax.pcolormesh(run.lon, run.lat, run.orog, cmap=cmap, norm=norm, shading="nearest", zorder=0, rasterized=True)
    except FileNotFoundError:
        pass
    f = M._features()
    for name in ("ocean", "lakes"):
        ax.add_feature(f[name], zorder=1)
    ax.add_feature(f["states"], linewidth=0.9, zorder=2)
    ax.add_feature(f["countries"], linewidth=1.2, zorder=2)
    try:
        shown = []
        towns = list(shp.Reader(shp.natural_earth("10m", "cultural", "populated_places")).records())
        for r in sorted(towns, key=lambda r: -(r.attributes.get("POP_MAX") or 0)):
            lo, la = r.geometry.x, r.geometry.y
            if not (w + 0.03 * (e - w) < lo < e - 0.16 * (e - w) and s + 0.03 * (n - s) < la < n - 0.03 * (n - s)):
                continue
            if any(abs(lo - p) < 0.17 * (e - w) and abs(la - q) < 0.055 * (n - s) for p, q in shown) or len(shown) > 7:
                continue
            shown.append((lo, la))
            ax.plot(lo, la, marker="s", ms=3.2, color="#7b8490", zorder=3)
            ax.text(lo, la, "  " + r.attributes["NAME"], fontsize=10, color="#6a7380", va="center", zorder=3, clip_on=True)
    except Exception as e:  # noqa: BLE001
        print(f"flights: town names left out ({type(e).__name__})")
    ax.axis("off")
    fig.savefig(out, dpi=130)
    plt.close(fig)
    return {"file": f"flights/{out.name}", "edges": [round(v, 5) for v in (w, e, s, n)], "ratio": round((n - s) / ((e - w) * c), 4)}


# ------------------------------------------------------------------------ build
def leg_kind(l) -> str:
    if l.flux:
        return "flux line"
    if l.code == "MIN":
        return "low approach"
    if l.a == l.b:
        up = l.level1[0] > l.level0[0]
        return ("spiral up" if up else "spiral down") if abs(l.level1[0] - l.level0[0]) > 1500 else "at one place"
    if l.code == "PD" or l.level0[1] == "sea" or l.level1[1] == "sea":
        return "transit"
    return "climb" if l.level1[0] > l.level0[0] + 1500 else "descent" if l.level1[0] < l.level0[0] - 1500 else "between lines"


def build(cycle: datetime, out: Path, days=(1, 2, 3)) -> dict | None:
    from . import style as S

    S.setup()
    brief_file = out / "brief.json"
    brief = json.loads(brief_file.read_text())
    folder = out / "flights"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*"):
        old.unlink()
    plans = []
    for p in flightplan.load_all():
        dom, area = p.region()
        if dom is None or dom.key not in brief["domains"]:
            print(f"flights: {p.name} v{p.version} lies outside every forecast region, left out")
            continue
        plans.append((p, dom, area))
    block = {"plans": [], "takeoffs": list(TAKEOFFS), "top_ft": TOP_FT, "model": f"RRFS {cycle:%HZ %a %-d %b}"}
    rules = flightplan.wind_rules([p for p, _, _ in plans])
    for dom in {d.key: d for _, d, _ in plans}.values():
        mine = [(p, a) for p, d, a in plans if d.key == dom.key]
        try:
            run = Run("rrfs", cycle, dom)
        except FileNotFoundError:
            print(f"flights: no RRFS fields for {dom.name}")
            continue
        pts = _points([p for p, _ in mine])
        sizes = [len(pts[p.key]["t"]) for p, _ in mine]
        cells = _nearest(run, np.concatenate([pts[p.key]["lon"] for p, _ in mine]), np.concatenate([pts[p.key]["lat"] for p, _ in mine]))
        tag = dom.key + "_" + hashlib.sha1(cells.tobytes()).hexdigest()[:8]
        start = {(day, h): local_to_utc(dom, day_date(cycle, dom, day), h) for day in days for h in TAKEOFFS}
        fhs = set()
        for t in start.values():
            for p, _ in mine:
                a = (t - cycle).total_seconds() / 3600 + pts[p.key]["t"][0] / 60
                b = (t - cycle).total_seconds() / 3600 + pts[p.key]["t"][-1] / 60
                fhs |= set(range(math.floor(a), math.ceil(b) + 1))
        fhs = sorted(h for h in fhs if 1 <= h <= LAST_FH)
        with ProcessPoolExecutor(max_workers=min(3, os.cpu_count() or 1)) as pool:
            said = list(pool.map(_fetch_hour, [(cycle, fh, dom.key, tag, cells) for fh in fhs]))
        bad = [x for x in said if "ERROR" in x]
        print(f"flights: {dom.name}, model columns for {len(fhs) - len(bad)} of {len(fhs)} hours", *bad[:4], sep="\n   ", flush=True)
        hours = {fh: dict(np.load(_hour_file(cycle, fh, tag))) for fh in fhs if _hour_file(cycle, fh, tag).exists()}
        if not hours:
            continue
        first = 0
        for (p, area), n in zip(mine, sizes):
            sel, q = slice(first, first + n), pts[p.key]
            first += n
            ground = next(iter(hours.values()))["orog"][sel] * FT
            # the height of the aircraft does not depend on the forecast: fly the whole plan once and cut the science part
            full = np.arange(0, p.minutes + 0.05, 0.1)
            lon, lat, _ = p.position(full)
            all_ground = run.orog.ravel()[_nearest(run, lon, lat)] * FT
            alt = np.interp(q["t"], full, p.altitude(full, all_ground))
            agl = np.maximum(alt - ground, 0.0)
            wall_m, at = heights_ft() / FT, {}
            for fh, d in hours.items():
                d = {k: v[..., sel] for k, v in d.items()}
                line, wall = [], []
                for k in range(n):
                    c = column(d, k, np.r_[agl[k] / FT, wall_m])
                    line.append([c[x][0] for x in ("u", "v", "t", "rh", "q")])
                    wall.append([c[x][1:] for x in ("u", "v", "rh", "th", "q")])
                line, wall = np.array(line).T, np.array(wall).transpose(1, 2, 0)
                at[fh] = {"line": dict(zip(("u", "v", "temp", "rh", "cloud"), line)),
                          "wall": dict(zip(("u", "v", "rh", "th", "q"), wall))}
                at[fh]["line"].update(pbl=d["s_hpbl"] * FT, rain=d["s_apcp1h"], ceil=d["s_ceil"])
            rule = rules.get(area.key) if area else None
            runs = {}
            for (day, h), t in start.items():
                r = fly(p, q, {"agl": agl, "at": at}, hours, cycle, t, rule, folder / f"{p.key}_d{day}_h{h:02d}.json")
                if r:
                    runs[f"{day}_{h}"] = {**r, "takeoff": fmt_local(dom, t)}
            if not runs:
                continue
            legs = [{"a": l.a, "b": l.b, "t0": round(l.t0, 2), "t1": round(l.t1, 2), "move": round(l.move, 2), "flux": l.flux,
                     "kind": leg_kind(l), "alt": l.level1[0], "ref": l.level1[1], "from_alt": l.level0[0], "note": l.note,
                     "course": round(flightplan.bearing(p.waypoints[l.a], p.waypoints[l.b])) if l.a != l.b else None}
                    for l in p.legs]
            used = {x for l in p.legs for x in (l.a, l.b)}
            info = {"t": _list(q["t"], 1), "lon": _list(q["lon"], 4), "lat": _list(q["lat"], 4), "course": _list(q["trk"]),
                    "agl": _list(agl), "leg": [int(i) for i in p.leg_index(q["t"])], "legs": legs,
                    "waypoints": {k: [round(v[0], 4), round(v[1], 4)] for k, v in p.waypoints.items() if k in used},
                    "rows_ft": _list(heights_ft()), "map": base_map(p, dom, folder / f"{p.key}_map.png")}
            (folder / f"{p.key}.json").write_text(json.dumps(info, separators=(",", ":")))
            block["plans"].append({
                "key": p.key, "name": p.name, "version": p.version, "source": p.file, "domain": dom.key,
                "area": area.key if area else None, "flux_legs": len(p.flux), "minutes": round(p.minutes),
                "best_wind": list(rule.best) if rule else None, "limits": [rule.good_within, rule.poor_beyond] if rule else None,
                "flux_knots": round(p.flux_knots) if p.flux else None, "remarks": p.remarks,
                "guesses": p.guesses, "file": f"flights/{p.key}.json", "runs": runs})
            print(f"flights: {p.name} v{p.version}, {len(runs)} runs, flux legs favorable/marginal/unfavorable at 10 am: "
                  + ", ".join(f"Day {d} {'/'.join(map(str, runs[f'{d}_10']['cats']))}" for d in days if f"{d}_10" in runs), flush=True)
    brief["flights"] = block if block["plans"] else None
    brief_file.write_text(json.dumps(brief, indent=1))
    return block


if __name__ == "__main__":
    build(datetime.strptime(sys.argv[1], "%Y%m%d%H").replace(tzinfo=UTC), Path(sys.argv[2]))
