"""Step 1 of a run: pull every model field the briefing needs.

    python -m farmflux.pipeline 2026121412

Writes data/manifest_<cycle>.json with the cycle actually used for each model,
so later steps (and the slides) can say exactly which runs they show.
"""
from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta

from . import fetch
from .config import BRIEF_DOMAINS, DOMAINS, UTC, fh_of, window_times

DOMS = ("midwest", "california")
GLOBAL_DOMS = ("midwest", "california", "conus")
HRRRCAST_MEMBERS = [f"m{i:02d}" for i in range(9)]


def window_hours(cycle, days, max_fh, pad_end=0):
    hrs = set()
    for dom in BRIEF_DOMAINS:
        for day in days:
            for t in window_times(cycle, dom, day):
                hrs.add(fh_of(cycle, t))
    return sorted(h for h in hrs if 0 < h <= max_fh)


def second_pass(key: str, cyc: datetime, hours, dom_keys, status: list[str], budget: float = 240, pause: float = 15) -> list[str]:
    """Ask again, slowly, for the hours a throttled source refused: one reader, a pause after each refusal.

    The ECMWF bucket answers bursts with HTTP 503 but usually serves the same file a little later.
    Returns the status lines with the recovered hours marked ok. Stops after ``budget`` seconds.
    """
    model = fetch.MODELS[key]
    doms = [DOMAINS[k] for k in dom_keys]
    if not all(fetch.grid_file(model, d).exists() for d in doms):
        return status            # the source never answered, so there is nothing to build on

    def missing():
        return [h for h in hours if not all(fetch.hour_file(model, cyc, h, d).exists() for d in doms)]

    todo = missing()
    if not todo:
        return status
    print(f"[{key}] second pass for {len(todo)} refused hours")
    t0 = time.time()
    while todo and time.time() - t0 < budget:      # go round again while time is left
        for h in todo:
            if time.time() - t0 > budget:
                break
            fetch._throttled.clear()
            try:
                fetch.process_hour(key, cyc, h, dom_keys)
            except Exception:  # noqa: BLE001  still refused: wait before the next try
                time.sleep(pause)
        todo = missing()
    left = set(missing())
    print(f"[{key}] still missing after the second pass: {sorted(left) or 'none'}")
    return [f"{key} f{h:03d} " + ("ERROR still refused after a second pass" if h in left else "ok") for h in hours]


def wait_for_run(key: str, cycle: datetime, last_fh: int, first_fh: int,
                 most_min: float = 40, every_s: float = 60) -> bool:
    """Give a run that is still arriving time to finish.

    True when the file for ``last_fh`` is on the server, at once or after waiting. A run whose file
    for ``first_fh`` is not there has not started to arrive, so there is nothing to wait for: False
    at once. False also when ``most_min`` minutes pass, and the download then reports what is missing.
    """
    model = fetch.MODELS[key]
    if fetch.exists(model.idx_url(cycle, last_fh)):
        return True
    if not fetch.exists(model.idx_url(cycle, first_fh)):
        return False
    print(f"[{key}] the {cycle:%HZ} run is still arriving, waiting up to {most_min:g} minutes for hour {last_fh}", flush=True)
    start = time.monotonic()
    while time.monotonic() - start < most_min * 60:
        time.sleep(every_s)
        if fetch.exists(model.idx_url(cycle, last_fh)):
            print(f"[{key}] hour {last_fh} arrived after {(time.monotonic() - start) / 60:.0f} minutes", flush=True)
            return True
    print(f"[{key}] hour {last_fh} did not arrive in {most_min:g} minutes, going on without it", flush=True)
    return False


def fetch_all(cycle: datetime, workers: int = 4) -> dict:
    man = {"cycle": cycle.strftime("%Y-%m-%d %HZ"), "models": {}}

    def note(key, cyc, hours, status):
        bad = [s for s in status if "ERROR" in s or "MISSING" in s]
        man["models"][key] = {
            # no cycle when nothing arrived, so pages do not list a run they have no data from
            "cycle": cyc.strftime("%Y-%m-%d %HZ") if cyc and len(bad) < len(status) else None,
            "wanted": cyc.strftime("%Y-%m-%d %HZ") if cyc else None,
            "hours": [min(hours), max(hours)] if hours else None,
            "ok": len(status) - len(bad), "failed": len(bad),
        }

    # 3 km deterministic models, hourly
    for key, last in (("rrfs", 84), ("hrrr", 48)):
        hrs = list(range(1, last + 1))
        note(key, cycle, hrs, fetch.fetch_model(key, cycle, hrs, DOMS, workers=workers))

    # REFS ensemble probabilities for the Day 1 and Day 2 flight windows
    hrs = window_hours(cycle, (1, 2), 60)
    for key in ("refs", "refs_eas"):
        note(key, cycle, hrs, fetch.fetch_model(key, cycle, hrs, DOMS, workers=workers))

    # HRRR-Cast (AI): ensemble mean plus members for Day 1
    hrs = window_hours(cycle, (1,), 48)
    st = fetch.fetch_model("hrrrcast", cycle, hrs, DOMS, workers=workers, tag="_avg", member="avg")
    for m in HRRRCAST_MEMBERS:
        st += fetch.fetch_model("hrrrcast", cycle, hrs, DOMS, names=("refc", "lcc", "apcp1h"),
                                workers=workers, tag=f"_{m}", member=m, verbose=False)
    note("hrrrcast", cycle, hrs, st)

    # Global models every 6 h out to a week. The 12Z GFS finishes arriving near 16:20 UTC: a build
    # started while it is still arriving waits for it (the whole run takes about 45 minutes to arrive),
    # instead of drawing a week with holes in it.
    hrs6 = list(range(6, 169, 6))
    wait_for_run("gfs", cycle, last_fh=hrs6[-1], first_fh=hrs6[0])
    note("gfs", cycle, hrs6, fetch.fetch_model("gfs", cycle, hrs6, GLOBAL_DOMS, workers=workers))

    # ECMWF's 12Z run reaches the open-data bucket near 19:45 UTC, after an afternoon briefing is built.
    # Use the newest run that reaches a week ahead (the 06Z and 18Z runs stop at 144 hours).
    # Both come from one bucket that throttles on busy afternoons. Each model gets a few minutes; when
    # the bucket refused most of the first one, the second gets half, so a bad hour costs minutes, not half an hour.
    hard = False
    for key in ("ifs", "aifs"):
        ec = fetch.latest_cycle(key, cycle, need_fh=168, back=4)
        if ec is None:
            man["models"][key] = {"cycle": None}
            print(f"[{key}] no run found on the server")
            continue
        shift = fh_of(ec, cycle)
        hrs = [h + shift for h in hrs6 if h + shift <= 240]
        st = fetch.fetch_model(key, ec, hrs, GLOBAL_DOMS, workers=workers, budget=120 if hard else 240)
        st = second_pass(key, ec, hrs, GLOBAL_DOMS, st, budget=60 if hard else 150)
        note(key, ec, hrs, st)
        hard = hard or sum("ERROR" in x or "MISSING" in x for x in st) > len(st) / 2

    # NOAA's AI global model can lag on AWS: use the newest cycle that is complete
    ai_cycle = fetch.latest_cycle("aigfs", cycle, need_fh=168)
    if ai_cycle is not None:
        shift = fh_of(ai_cycle, cycle)
        hrs = [h + shift for h in hrs6 if h + shift <= 384]
        note("aigfs", ai_cycle, hrs, fetch.fetch_model("aigfs", ai_cycle, hrs, GLOBAL_DOMS, workers=workers))
    else:
        man["models"]["aigfs"] = {"cycle": None}

    out = fetch.DATA / f"manifest_{cycle.strftime('%Y%m%d%H')}.json"
    out.write_text(json.dumps(man, indent=1))
    return man


if __name__ == "__main__":
    c = datetime.strptime(sys.argv[1], "%Y%m%d%H").replace(tzinfo=UTC)
    print(json.dumps(fetch_all(c), indent=1))
