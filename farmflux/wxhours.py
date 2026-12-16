"""Step 2b of a run: the weather maps for every hour of the flight window.

    python -m farmflux.wxhours 2026121412 out/2026121412

The day figures show three times side by side. This step draws one figure for every hour from
10 am to 4 pm local, so the page can step or play through the window:

* wx_d{day}_h{HH}       low cloud and precipitation, cloud ceiling, boundary layer height and wind
* refs_d{day}_h{HH}     the ensemble's chance of precipitation and of low ceilings in that hour
* compare_d1_h{HH}      the same field from each model, with the ensemble view

It adds them to brief.json with a block ``wxhours`` that lists the frames and the numbers over
each target box for the table under the map. It reads only what the pipeline already downloaded.
"""
from __future__ import annotations

import json
import os
import re
import sys
import warnings
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import numpy as np

from . import maps as M
from . import products as P
from . import stats
from . import style as S
from .config import BRIEF_DOMAINS, DOMAINS, FLIGHT_WINDOW, UTC, fmt_local, window_times
from .cube import Run

warnings.filterwarnings("ignore")

GROUP = "Maps by hour"
OURS = re.compile(r"^((wx|refs|compare)_d\d+_h\d\d|wx_d\d+)$")
BOX_KEYS = ("rain_share", "lcc", "ceil3", "ceil5", "ws", "wd", "gust", "hpbl", "t2m")
PROBS = (("p_rain", "refs_eas", "p_rain1h"), ("p_ceil3k", "refs", "p_ceil3k"), ("p_ceil6k", "refs", "p_ceil6k"))


@lru_cache(maxsize=None)
def _run(key: str, cycle: datetime, dom_key: str, tag: str = "") -> Run | None:
    try:
        return Run(key, cycle, DOMAINS[dom_key], tag)
    except FileNotFoundError:
        return None


# ------------------------------------------------------------------ figures
def frame_wx(run: Run, t: datetime, out: Path) -> Path:
    """One model at one hour: cloud and precipitation, ceiling, boundary layer and wind."""
    dom = run.dom
    L = M.Layout(dom, 3, key_h=1.12, bar_y=0.66)
    sub = f"{fmt_local(dom, t)} · {run.label}"
    M.base(L.axes[0], dom)
    M.tag(L.axes[0], "Low cloud and precipitation", sub if P.draw_clouds(L.axes[0], run, t) else "no data")
    M.base(L.axes[1], dom)
    M.tag(L.axes[1], "Cloud ceiling", sub if P.draw_ceiling(L.axes[1], run, t) else "no data")
    M.base(L.axes[2], dom)
    lab = P.draw_pbl(L.axes[2], run, t)
    M.tag(L.axes[2], "Boundary layer and wind", sub if lab else "no data")
    # each key sits under its own panel: colour bars on the upper line, the rest on the lower one
    L.bar(0.012, 0.115, S.CLOUD_CMAP, S.CLOUD_NORM, "Low cloud cover (%)", ticks=[10, 30, 50, 70, 90])
    L.bar(0.15, 0.172, S.REFL_CMAP, S.REFL_NORM, "Simulated radar reflectivity (dBZ)", ticks=S.REFL_LEVELS, extend="max")
    L.key(0.012, 0.31, [("hatch", None, "Mid or high cloud, no low cloud")])
    L.bar(0.349, 0.2, S.CEIL_CMAP, S.CEIL_NORM, "Cloud ceiling above ground (ft)", ticks=S.CEIL_LEVELS,
          ticklabels=["0", "1,000", "3,000", "5,000", "10,000"])
    L.key(0.349, 0.31, [("box", S.LAND, "no ceiling below 10,000 ft")])
    L.bar(0.685, 0.3, S.PBL_CMAP, S.PBL_NORM, "Boundary layer height (m above ground)", ticks=S.PBL_LEVELS, extend="max")
    L.key(0.685, 0.31, [("text", None, f"Barbs: {lab or 'wind'} in knots (half barb 5 kt, full barb 10 kt)")])
    return M.save(L.fig, out)


def frame_refs(refs: Run, eas: Run | None, t: datetime, out: Path) -> Path:
    """The ensemble's chances in one hour (the day figure shows the peak over the whole window)."""
    dom = refs.dom
    L = M.Layout(dom, 3)
    specs = [(eas, "p_rain1h", "Measurable precipitation", "chance of 0.01 in or more in the hour"),
             (refs, "p_ceil3k", "Ceiling below 3,000 ft", "chance at this hour"),
             (refs, "p_ceil6k", "Ceiling below 6,000 ft", "chance at this hour")]
    for ax, (run, name, head, sub) in zip(L.axes, specs):
        M.base(ax, dom)
        p = run.raw(name, t) if run is not None else None
        if p is not None:
            M.fill(ax, run, p, S.PROB_CMAP, S.PROB_NORM, mask_below=5)
        M.tag(ax, head, sub if p is not None else "no data")
    L.bar(0.012, 0.42, S.PROB_CMAP, S.PROB_NORM, f"REFS ensemble chance, {fmt_local(dom, t)} (%)",
          ticks=[5, 10, 20, 30, 40, 50, 60, 70, 80, 90])
    return M.save(L.fig, out)


# ------------------------------------------------------------------ numbers
def box_numbers(run: Run, dom, t: datetime) -> dict:
    """Per target box at one hour: what the table under the map shows."""
    out = {}
    for tg in dom.targets:
        h = stats.hourly(run, stats.box_mask(run, tg.box), t)
        if h:
            out[tg.key] = {k: round(float(h[k]), 1) for k in BOX_KEYS if h.get(k) is not None and h[k] == h[k]}
    return out


def prob_numbers(runs: dict, dom, t: datetime) -> dict:
    """Per target box at one hour: mean chance over the box, in percent."""
    out = {}
    for tg in dom.targets:
        row = {}
        for name, key, field in PROBS:
            run = runs.get(key)
            p = run.raw(field, t) if run is not None else None
            if p is not None:
                v = float(np.nanmean(p[stats.box_mask(run, tg.box)]))
                if v == v:
                    row[name] = round(v, 1)
        if row:
            out[tg.key] = row
    return out


# ------------------------------------------------------------------- build
def _frame(job) -> str:
    """Draw one figure in a worker process, from files the pipeline left on disk."""
    kind, dom_key, cycle, t, out, spec = job
    S.setup()
    get = lambda key, tag="": _run(key, cycle, dom_key, tag)
    if kind == "wx":
        return str(frame_wx(get(*spec), t, Path(out)))
    if kind == "refs":
        return str(frame_refs(get("refs"), get("refs_eas"), t, Path(out)))
    return str(P.compare([get(*s) for s in spec], get("refs"), get("refs_eas"), cycle, 1, Path(out), t=t)[0])


def _pool(fn, jobs: list, workers: int | None = None) -> list:
    workers = workers or max(1, min(4, os.cpu_count() or 1))
    if workers == 1 or len(jobs) < 3:
        return [fn(j) for j in jobs]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(fn, jobs))


def _mid(frames: list) -> int:
    mid = (FLIGHT_WINDOW[0] + FLIGHT_WINDOW[1]) // 2
    return min(range(len(frames)), key=lambda k: abs(frames[k]["h"] - mid))


def build(cycle: datetime, out: Path, days=(1, 2, 3)) -> dict:
    S.setup()
    brief_file = out / "brief.json"
    brief = json.loads(brief_file.read_text())
    block, jobs = {"domains": {}}, []
    hours = list(range(FLIGHT_WINDOW[0], FLIGHT_WINDOW[1] + 1))
    for dom in BRIEF_DOMAINS:
        info = brief["domains"][dom.key]
        info["figures"] = [f for f in info["figures"] if not OURS.match(f["id"])]
        for old in (out / dom.key).glob("*_d*_h[0-9][0-9].png"):
            if OURS.match(old.stem):
                old.unlink()
        get = lambda key, tag="", dom=dom: _run(key, cycle, dom.key, tag)
        hrrr, rrfs, refs, eas, hcast = get("hrrr"), get("rrfs"), get("refs"), get("refs_eas"), get("hrrrcast", "_m00")
        rec = {"wx": {}, "refs": {}, "compare": {}}

        def add(fid, title, source, note):
            info["figures"].append({"id": fid, "group": GROUP, "title": title, "source": source, "note": note,
                                    "file": f"{dom.key}/{fid}.png"})
            return str(out / dom.key / f"{fid}.png")

        for day in days:
            if day > len(info["days"]):
                continue
            label = info["days"][day - 1]["label"]
            times = window_times(cycle, dom, day)
            # the model of the day's three-time figure: HRRR on Day 1 when it reaches 4 pm, RRFS otherwise
            run = hrrr if (day == 1 and hrrr is not None and hrrr.has(times[-1])) else rrfs
            frames = []
            for h, t in zip(hours, times):
                if run is None or not run.has(t):
                    continue
                clock = fmt_local(dom, t, with_day=False)
                fid = f"wx_d{day}_h{h:02d}"
                path = add(fid, f"Cloud, ceiling and wind, {label}, {clock}", run.init_label(),
                           "One model at one hour. The table gives means over each target box.")
                jobs.append(("wx", dom.key, cycle, t, path, (run.key, run.tag)))
                frames.append({"h": h, "clock": clock, "time": fmt_local(dom, t), "fig": fid, "boxes": box_numbers(run, dom, t)})
            if frames:
                m = _mid(frames)
                rec["wx"][str(day)] = {"model": run.label, "hours": frames, "mid": m}
                # the day's own entry is the middle hour, so the page and the deck can ask for "wx_d1"
                info["figures"].append({"id": f"wx_d{day}", "group": GROUP, "source": run.init_label(),
                                        "title": f"Cloud, ceiling and wind hour by hour, {label}",
                                        "note": "One model at one hour.", "file": f"{dom.key}/{frames[m]['fig']}.png"})

            frames = []
            for h, t in zip(hours, times):
                if refs is None or not refs.has(t):
                    continue
                clock = fmt_local(dom, t, with_day=False)
                fid = f"refs_d{day}_h{h:02d}"
                path = add(fid, f"Ensemble chances in the hour, {label}, {clock}", refs.init_label(),
                           "Chance in this one hour. The figure below it gives the peak over the whole window.")
                jobs.append(("refs", dom.key, cycle, t, path, None))
                frames.append({"h": h, "clock": clock, "time": fmt_local(dom, t), "fig": fid,
                               "boxes": prob_numbers({"refs": refs, "refs_eas": eas}, dom, t)})
            if frames:
                rec["refs"][str(day)] = {"hours": frames, "mid": _mid(frames)}

            if day == 1:
                runs = [r for r in (hrrr, rrfs, hcast) if r is not None and r.has(times[len(times) // 2])]
                frames = []
                for h, t in zip(hours, times):
                    if len(runs) < 2 or sum(r.has(t) for r in runs) < 2:
                        continue
                    clock = fmt_local(dom, t, with_day=False)
                    fid = f"compare_d1_h{h:02d}"
                    path = add(fid, f"Do the models agree? {label}, {clock}",
                               ", ".join(r.label for r in runs) + (", REFS" if refs is not None else ""),
                               "Same field from each model at the same time, plus the ensemble view.")
                    jobs.append(("compare", dom.key, cycle, t, path, tuple((r.key, r.tag) for r in runs)))
                    frames.append({"h": h, "clock": clock, "time": fmt_local(dom, t), "fig": fid})
                if frames:
                    rec["compare"]["1"] = {"hours": frames, "mid": _mid(frames)}
        block["domains"][dom.key] = rec
    _pool(_frame, jobs)
    brief["wxhours"] = block
    brief_file.write_text(json.dumps(brief, indent=1))
    n = {k: sum(len(d["hours"]) for r in block["domains"].values() for d in r[k].values()) for k in ("wx", "refs", "compare")}
    print(f"wxhours: {len(jobs)} hourly maps drawn (weather {n['wx']}, ensemble {n['refs']}, model agreement {n['compare']})", flush=True)
    return block


if __name__ == "__main__":
    build(datetime.strptime(sys.argv[1], "%Y%m%d%H").replace(tzinfo=UTC), Path(sys.argv[2]))
