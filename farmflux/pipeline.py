"""Step 1 of a run: pull every model field the briefing needs.

    python -m farmflux.pipeline 2026121412

Writes data/manifest_<cycle>.json with the cycle actually used for each model,
so later steps (and the slides) can say exactly which runs they show.
"""
from __future__ import annotations

import json
import sys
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

    # Global models every 6 h out to a week
    hrs6 = list(range(6, 169, 6))
    note("gfs", cycle, hrs6, fetch.fetch_model("gfs", cycle, hrs6, GLOBAL_DOMS, workers=workers))

    # ECMWF's 12Z run reaches the open-data bucket near 19:45 UTC, after an afternoon briefing is built.
    # Use the newest run that reaches a week ahead (the 06Z and 18Z runs stop at 144 hours).
    for key in ("ifs", "aifs"):
        ec = fetch.latest_cycle(key, cycle, need_fh=168, back=4)
        if ec is None:
            man["models"][key] = {"cycle": None}
            print(f"[{key}] no run found on the server")
            continue
        shift = fh_of(ec, cycle)
        hrs = [h + shift for h in hrs6 if h + shift <= 240]
        note(key, ec, hrs, fetch.fetch_model(key, ec, hrs, GLOBAL_DOMS, workers=workers))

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
