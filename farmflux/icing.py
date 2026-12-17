"""Icing by altitude layer.

    python -m farmflux.icing 2026121412 out/2026121412                    # flight-day part as of now
    python -m farmflux.icing 2026121412 out/2026121412 --at 202612142000  # as of a past time (UTC)

Two sources, kept apart on purpose:

* Flight day: NOAA's operational in-flight icing forecast (IFI), 3 km, every 500 ft, a new run
  each hour out to 18 hours. It gives the chance of icing, its severity and the potential for
  large droplets. NOAA keeps about two days of it.
* Briefing days 1 to 3: supercooled liquid water worked out here from RRFS cloud water, rain
  water and temperature on pressure levels. It shows where icing is possible. It is not an
  official icing product and has no severity.
"""
from __future__ import annotations

import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from . import fetch, maps as M, style as S
from .config import BRIEF_DOMAINS, DOMAINS, FLIGHT_WINDOW, UTC, Domain, day_date, fmt_local, local_to_utc
from .sources import MODELS

NOMADS_IFI = ("https://nomads.ncep.noaa.gov/pub/data/nccf/com/dafs/prod/dafs.{c:%Y%m%d}/"
              "dafs.t{c:%H}z.ifi.3km.conus.f{fh:03d}.grib2")
RRFS_PRS = ("https://noaa-rrfs-ops-pds.s3.amazonaws.com/rrfs.{c:%Y%m%d}/{c:%H}/"
            "rrfs.t{c:%H}z.prslev.3km.f{fh:03d}.conus.grib2")
ICE_DIR = fetch.DATA / "icing"
FT = 0.3048

# Altitude layers above sea level, with the pressure levels that sit in them in a standard atmosphere.
LAYERS = (
    ("Below 4,000 ft", 0, 4000, (1000, 975, 950, 925, 900, 875)),
    ("4,000 to 8,000 ft", 4000, 8000, (850, 825, 800, 775, 750)),
    ("8,000 to 14,000 ft", 8000, 14000, (725, 700, 675, 650, 625, 600)),
    ("14,000 to 22,000 ft", 14000, 22000, (575, 550, 525, 500, 475, 450, 425)),
)
SEVERITY = {0: "none", 1: "trace", 2: "light", 3: "moderate", 4: "severe"}      # WMO GRIB2 code table 4.228

SLW_LEVELS = [0.01, 0.05, 0.1, 0.2, 0.3, 0.5]          # g per cubic metre
SLW_CMAP, SLW_NORM = S.stepped(["#e4f1f4", "#8fcbd6", "#2f93ae", "#0f5b7d", "#0b2f52"], SLW_LEVELS)
GROUND = "#d9d5cc"


@dataclass
class Grid:
    """Just enough of a model run for the map functions: a name, a domain and its coordinates."""
    key: str
    dom: Domain
    lon: np.ndarray
    lat: np.ndarray
    win: tuple


def _grid(dom: Domain) -> Grid:
    for m in ("rrfs", "hrrr"):          # both share the 3 km grid that IFI uses too
        f = fetch.grid_file(MODELS[m], dom)
        if f.exists():
            g = np.load(f)
            return Grid("grid3km", dom, g["lon"], g["lat"], tuple(int(v) for v in g["win"]))
    raise FileNotFoundError("no 3 km grid cached: run the pipeline step first")


def _crop(a, grid: Grid):
    j0, j1, i0, i1 = grid.win
    return a[j0:j1, i0:i1]


# ------------------------------------------------------------- official IFI
def ifi_file(cycle: datetime, fh: int) -> Path | None:
    f = ICE_DIR / f"ifi_{cycle:%Y%m%d%H}_f{fh:03d}.grib2"
    if f.exists():
        return f
    ICE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        data = fetch.http_get(NOMADS_IFI.format(c=cycle, fh=fh), tries=3, timeout=180)
    except Exception:
        return None
    tmp = f.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.rename(f)
    return f


def ifi_pick(at: datetime, valid: datetime) -> tuple[datetime, int, Path] | None:
    """Newest hourly run at or before ``at`` that has a file for ``valid``."""
    c = at.replace(minute=0, second=0, microsecond=0)
    for _ in range(4):
        fh = int(round((valid - c).total_seconds() / 3600))
        if 1 <= fh <= 18:
            f = ifi_file(c, fh)
            if f:
                return c, fh, f
        c -= timedelta(hours=1)
    return None


def ifi_layers(path: Path, grids: dict[str, Grid]) -> dict:
    """Per domain: for each layer the highest chance (%), severity (0 to 4) and large-droplet potential."""
    import eccodes as ec

    out = {k: {"prob": [None] * len(LAYERS), "sev": [None] * len(LAYERS), "sld": [None] * len(LAYERS)} for k in grids}
    names = {(19, 233): "prob", (19, 37): "sev", (19, 217): "sld"}
    with open(path, "rb") as f:
        while True:
            g = ec.codes_grib_new_from_file(f)
            if g is None:
                break
            try:
                kind = names.get((ec.codes_get(g, "parameterCategory"), ec.codes_get(g, "parameterNumber")))
                ft = ec.codes_get(g, "level") / FT
                li = next((i for i, (_, lo, hi, _) in enumerate(LAYERS) if lo < ft <= hi + 1), None)
                if kind is None or li is None:
                    continue
                ec.codes_set(g, "missingValue", 9.999e20)
                v = ec.codes_get_values(g).astype("f4").reshape(ec.codes_get(g, "Ny"), ec.codes_get(g, "Nx"))
                v[v > 9.0e20] = np.nan
                if kind == "sld":
                    v[v < 0] = np.nan            # -0.1 marks "unknown"
                if kind == "prob":
                    v = v * 100.0
                for k, grid in grids.items():
                    a = _crop(v, grid)
                    cur = out[k][kind][li]
                    out[k][kind][li] = a.copy() if cur is None else np.fmax(cur, a)
            finally:
                ec.codes_release(g)
    return out


# ------------------------------------------------------ RRFS supercooled water
def rrfs_layers(cycle: datetime, fh: int, grids: dict[str, Grid]) -> dict | None:
    """Per domain: highest supercooled liquid water (g/m3) in each layer, NaN where the layer is underground."""
    cache = {k: ICE_DIR / f"rrfs_{cycle:%Y%m%d%H}_f{fh:03d}_{k}.npz" for k in grids}
    if all(f.exists() for f in cache.values()):
        return {k: list(np.load(f)["slw"]) for k, f in cache.items()}
    levels = [p for lay in LAYERS for p in lay[3]]
    pats = {"psfc": [":PRES:30-0 mb above ground:"]}      # mean of the lowest 30 mb: surface is about 15 mb more
    for p in levels:
        for v in ("TMP", "CLMR", "RWMR"):
            pats[f"{v}{p}"] = [f":{v}:{p} mb:"]
    url = RRFS_PRS.format(c=cycle, fh=fh)
    try:
        rng = fetch._ranges_ncep(fetch.http_get(url + ".idx").decode(), pats, fh)
    except FileNotFoundError:
        return None
    msgs = fetch.fetch_messages(url, rng)
    if "psfc" not in msgs:
        return None
    psfc = fetch.decode(msgs["psfc"]) / 100.0 + 15.0
    full = []
    for _, _, _, plevs in LAYERS:
        best = None
        for p in plevs:
            if f"TMP{p}" not in msgs or f"CLMR{p}" not in msgs:
                continue
            t = fetch.decode(msgs[f"TMP{p}"])
            q = fetch.decode(msgs[f"CLMR{p}"]) + (fetch.decode(msgs[f"RWMR{p}"]) if f"RWMR{p}" in msgs else 0.0)
            slw = np.where((t <= 273.15) & (t >= 253.15), q * (p * 100.0) / (287.05 * t) * 1000.0, 0.0)
            slw = np.where(psfc >= p, slw, np.nan).astype("f4")
            best = slw if best is None else np.fmax(best, slw)
        full.append(best)
    if any(a is None for a in full):
        return None
    ICE_DIR.mkdir(parents=True, exist_ok=True)
    out = {}
    for k, grid in grids.items():
        out[k] = [_crop(a, grid) for a in full]
        np.savez_compressed(cache[k], slw=np.array(out[k]))
    return out


# ------------------------------------------------------------------- figures
def _ground(ax, grid: Grid, field):
    """Grey where the ground is higher than the whole layer."""
    x, y = M.xy(grid)
    under = np.ma.masked_where(np.isfinite(field), np.ones_like(field))
    ax.pcolormesh(x, y, under, cmap=S.ListedColormap([GROUND]), shading="nearest", rasterized=True, zorder=2,
                  linewidth=0)


def ifi_figure(grid: Grid, lay: dict, valid: datetime, cycle: datetime, out: Path):
    dom = grid.dom
    L = M.Layout(dom, len(LAYERS))
    for i, (ax, (name, *_)) in enumerate(zip(L.axes, LAYERS)):
        M.base(ax, dom, labels=(i == 0), lw=0.8)
        p, sv = lay["prob"][i], lay["sev"][i]
        if p is not None:
            _ground(ax, grid, p)
            M.fill(ax, grid, p, S.PROB_CMAP, S.PROB_NORM, mask_below=5)
            if sv is not None and np.nanmax(sv) >= 3:
                M.hatch(ax, grid, np.nan_to_num(sv) >= 3)
        M.tag(ax, name)
    L.bar(0.012, 0.4, S.PROB_CMAP, S.PROB_NORM,
          f"Highest chance of icing in the layer (%), {fmt_local(dom, valid)}", ticks=[5, 10, 20, 30, 40, 50, 60, 70, 80, 90])
    L.key(0.45, 0.54, [("hatch", None, "moderate or severe icing"), ("box", GROUND, "ground above the layer")])
    return M.save(L.fig, out)


def rrfs_figure(grid: Grid, slw: list, valid: datetime, out: Path):
    dom = grid.dom
    L = M.Layout(dom, len(LAYERS))
    for i, (ax, (name, *_)) in enumerate(zip(L.axes, LAYERS)):
        M.base(ax, dom, labels=(i == 0), lw=0.8)
        _ground(ax, grid, slw[i])
        M.fill(ax, grid, slw[i], SLW_CMAP, SLW_NORM, mask_below=SLW_LEVELS[0])
        M.tag(ax, name)
    L.bar(0.012, 0.4, SLW_CMAP, SLW_NORM,
          f"Supercooled liquid water between 0 and -20 °C (g/m³), {fmt_local(dom, valid)}", ticks=SLW_LEVELS)
    L.key(0.45, 0.54, [("box", GROUND, "ground above the layer"),
                       ("text", None, "Icing is possible where water is shown. Not an official icing forecast.")])
    return M.save(L.fig, out)


def _box(grid: Grid, target):
    w, e, s, n = target.box
    return (grid.lon >= w) & (grid.lon <= e) & (grid.lat >= s) & (grid.lat <= n)


def ifi_numbers(grid: Grid, lay: dict) -> dict:
    out = {}
    for t in grid.dom.targets:
        m = _box(grid, t)
        rows = []
        for i, (name, *_) in enumerate(LAYERS):
            p, sv = lay["prob"][i], lay["sev"][i]
            if p is None or not np.isfinite(p[m]).any():
                rows.append({"layer": name, "prob": None, "severity": None, "share": None})
                continue
            worst = int(np.nanmax(sv[m])) if sv is not None and np.isfinite(sv[m]).any() else 0
            rows.append({"layer": name, "prob": float(np.nanmax(p[m])), "severity": SEVERITY.get(worst, str(worst)),
                         "share": float(100.0 * np.nanmean(np.nan_to_num(p[m]) >= 30))})
        out[t.key] = rows
    return out


def rrfs_numbers(grid: Grid, slw: list) -> dict:
    out = {}
    for t in grid.dom.targets:
        m = _box(grid, t)
        rows = []
        for i, (name, *_) in enumerate(LAYERS):
            a = slw[i][m]
            if not np.isfinite(a).any():
                rows.append({"layer": name, "slw_max": None, "share": None})
            else:
                rows.append({"layer": name, "slw_max": float(np.nanmax(a)),
                             "share": float(100.0 * np.nanmean(np.nan_to_num(a) >= SLW_LEVELS[1]))})
        out[t.key] = rows
    return out


# ---------------------------------------------------------------------- main
def _pool(fn, jobs: list, workers: int | None = None) -> list:
    workers = workers or max(1, min(4, os.cpu_count() or 1))
    if workers == 1 or len(jobs) < 3:
        return [fn(j) for j in jobs]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(fn, jobs))


def _prefetch(job) -> tuple:
    """Download and reduce one forecast hour in a worker process: (hour, None) or (hour, what went wrong)."""
    cycle, fh = job
    try:
        ok = rrfs_layers(cycle, fh, {d.key: _grid(d) for d in BRIEF_DOMAINS})
    except Exception as e:  # noqa: BLE001
        return fh, f"{type(e).__name__}: {e}"[:160]
    return fh, None if ok else "not on the server"


def _frame(job) -> str:
    """Draw one hourly map in a worker process, from the reduced files on disk."""
    key, cycle, fh, valid, out = job
    S.setup()
    lay = rrfs_layers(cycle, fh, {d.key: _grid(d) for d in BRIEF_DOMAINS})
    return str(rrfs_figure(_grid(DOMAINS[key]), lay[key], valid, Path(out)))


def _flight_day_valids(dom: Domain, at: datetime) -> list[datetime]:
    """Times to ask the official forecast for, best first: the middle of the next flight window the
    hourly forecast can reach (today's if it is at least an hour away, else tomorrow's if it is within
    17 hours), then the earlier hours of that window, then the next full hour.

    The later choices are fallbacks. A window 16 to 18 hours away sits at the very end of the newest
    run, and NOAA publishes a run 55 to 85 minutes after its time, the longest hours last. Until then
    no run on the server reaches the middle of the window (seen in a build at 02:05 UTC for the
    Midwest's 19 UTC: the 01 UTC run's hour 18 arrived at 02:26), but the run before reaches an
    hour earlier."""
    nxt = (at + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    if at.minute or at.second:
        nxt += timedelta(hours=1)
    today = at.astimezone(dom.zone).date()
    mid_h = (FLIGHT_WINDOW[0] + FLIGHT_WINDOW[1]) // 2
    for day in (today, today + timedelta(days=1)):
        mid = local_to_utc(dom, day, mid_h)
        if nxt <= mid <= at + timedelta(hours=17):
            earlier = [mid - timedelta(hours=k) for k in range(1, mid_h - FLIGHT_WINDOW[0] + 1)]
            out = [mid] + [v for v in earlier if v >= nxt]
            return out if nxt in out else out + [nxt]
    return [nxt]


def _flight_day_valid(dom: Domain, at: datetime) -> datetime:
    """The first choice of ``_flight_day_valids``."""
    return _flight_day_valids(dom, at)[0]


def ifi_first(at: datetime, valids: list[datetime], pick=None) -> tuple[datetime, tuple] | None:
    """The first of ``valids`` that has an official file: (valid time, (run, hours ahead, file))."""
    for valid in valids:
        got = (pick or ifi_pick)(at, valid)
        if got:
            return valid, got
    return None


def build(cycle: datetime, out: Path, at: datetime | None = None, days=(1, 2, 3)) -> dict:
    S.setup()
    at = at or datetime.now(UTC)
    brief_file = out / "brief.json"
    brief = json.loads(brief_file.read_text())
    grids = {d.key: _grid(d) for d in BRIEF_DOMAINS}
    block = {"layers": [l[0] for l in LAYERS], "domains": {d.key: {"days": {}} for d in BRIEF_DOMAINS}}
    for dom in BRIEF_DOMAINS:
        info = brief["domains"][dom.key]
        info["figures"] = [f for f in info["figures"] if not f["id"].startswith("icing")]

    # ---- flight day: official forecast
    ifi_cache: dict = {}
    for dom in BRIEF_DOMAINS:
        valids = _flight_day_valids(dom, at)
        found = ifi_first(at, valids)
        if not found:
            print(f"icing {dom.key}: no official icing file for " + " or ".join(f"{v:%HZ %d %b}" for v in valids))
            continue
        valid, (c, fh, path) = found
        if valid != valids[0]:
            print(f"icing {dom.key}: no official file yet for {valids[0]:%HZ %d %b}, so {valid:%HZ %d %b} is shown")
        if path not in ifi_cache:
            ifi_cache[path] = ifi_layers(path, grids)
        lay = ifi_cache[path][dom.key]
        p = ifi_figure(grids[dom.key], lay, valid, c, out / dom.key / "icing_now.png")
        info = brief["domains"][dom.key]
        fig = {"id": "icing_now", "group": "Now", "title": f"Icing by altitude, {fmt_local(dom, valid)}",
               "source": f"NOAA in-flight icing forecast, {c:%HZ %-d %b} run, {fh}\u00a0h ahead",
               "note": "Official forecast, new every hour, out to 18 hours. Altitudes are above sea level.",
               "file": f"{dom.key}/{p.name}"}
        k = max([i for i, f in enumerate(info["figures"]) if f.get("group") == "Now"], default=-1)
        info["figures"].insert(k + 1, fig)
        block["domains"][dom.key]["now"] = {"valid": valid.strftime("%Y-%m-%dT%H:%MZ"), "label": fmt_local(dom, valid),
                                            "run": c.strftime("%Y-%m-%dT%H:%MZ"), "targets": ifi_numbers(grids[dom.key], lay)}
        print(f"icing {dom.key}: official forecast from {c:%HZ} valid {valid:%HZ %d %b}", flush=True)

    # ---- briefing days: RRFS supercooled water for every hour of the flight window
    hours = list(range(FLIGHT_WINDOW[0], FLIGHT_WINDOW[1] + 1))
    mid_h = (FLIGHT_WINDOW[0] + FLIGHT_WINDOW[1]) // 2
    want = {}
    for day in days:
        for dom in BRIEF_DOMAINS:
            d = day_date(cycle, dom, day)
            rows = [(h, local_to_utc(dom, d, h)) for h in hours]
            want[(day, dom.key)] = [(h, v, int(round((v - cycle).total_seconds() / 3600))) for h, v in rows]
    fhs = sorted({fh for rows in want.values() for h, _, fh in rows if 1 <= fh <= 84},
                 key=lambda fh: (not any(fh == f and h == mid_h for rows in want.values() for h, _, f in rows), fh))
    got = dict(_pool(_prefetch, [(cycle, fh) for fh in fhs], workers=3))       # the 1 pm hours first
    bad = sorted(fh for fh, err in got.items() if err)
    if bad:
        print(f"icing: no RRFS pressure-level data for hours {bad} ({got[bad[0]]})", flush=True)
    jobs = []
    for day in days:
        for dom in BRIEF_DOMAINS:
            info = brief["domains"][dom.key]
            if day > len(info["days"]):
                continue
            label = info["days"][day - 1]["label"]
            source = f"RRFS {cycle:%HZ %-d %b} run, cloud and rain water below freezing"
            note = "Worked out from RRFS, not an official icing forecast. Altitudes are above sea level."
            frames = []
            for h, valid, fh in want[(day, dom.key)]:
                if not 1 <= fh <= 84 or got.get(fh):
                    continue
                lay = rrfs_layers(cycle, fh, grids)                              # from the files the workers left
                if not lay:
                    continue
                fid = f"icing_d{day}_h{h:02d}"
                clock = fmt_local(dom, valid, with_day=False)
                jobs.append((dom.key, cycle, fh, valid, str(out / dom.key / f"{fid}.png")))
                info["figures"].append({"id": fid, "group": "Maps by hour", "source": source, "note": note,
                                        "title": f"Where icing is possible by altitude, {label}, {clock}",
                                        "file": f"{dom.key}/{fid}.png"})
                frames.append({"h": h, "clock": clock, "time": fmt_local(dom, valid), "fig": fid,
                               "valid": valid.strftime("%Y-%m-%dT%H:%MZ"), "targets": rrfs_numbers(grids[dom.key], lay[dom.key])})
            if not frames:
                print(f"icing day {day} {dom.key}: no RRFS pressure-level data")
                continue
            m = min(range(len(frames)), key=lambda k: abs(frames[k]["h"] - mid_h))
            mid = frames[m]
            # the day's own figure is the hour nearest the middle of the window, as before
            fig = {"id": f"icing_d{day}", "group": f"Day {day}", "title": f"Where icing is possible by altitude, {label}",
                   "source": source, "note": note, "file": f"{dom.key}/{mid['fig']}.png"}
            k = max([i for i, f in enumerate(info["figures"]) if f.get("group") == f"Day {day}"], default=len(info["figures"]) - 1)
            info["figures"].insert(k + 1, fig)
            block["domains"][dom.key]["days"][str(day)] = {"valid": mid["valid"], "label": mid["time"], "targets": mid["targets"],
                                                           "hours": frames, "mid": m}
        print(f"icing day {day}: done", flush=True)
    _pool(_frame, jobs)
    print(f"icing: {len(jobs)} hourly maps drawn", flush=True)
    brief["icing"] = block
    brief_file.write_text(json.dumps(brief, indent=1))
    return block


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    cycle = datetime.strptime(argv[0], "%Y%m%d%H").replace(tzinfo=UTC)
    at = None
    if "--at" in argv:
        at = datetime.strptime(argv[argv.index("--at") + 1], "%Y%m%d%H%M").replace(tzinfo=UTC)
    build(cycle, Path(argv[1]), at)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
