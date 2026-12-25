"""Step 2 of a run: figures, the draft table and one JSON file that describes them.

    python -m farmflux.build 2026121412 out/2026121412

The deck builder and the website builder both read ``brief.json`` from the
output folder, so slides and site always show the same thing.
"""
from __future__ import annotations

import json
import sys
import time
import warnings
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from . import fetch, flightplan, maps, mrms, products, stats, style
from .config import BRIEF_DOMAINS, CONUS, FLIGHT_WINDOW, N_DAYS, PANEL_HOURS, TH, UTC, Domain, day_date, \
    fmt_local, panel_times, window_times
from .cube import Run

warnings.filterwarnings("ignore")

EXTERNAL = {
    "wpc": "https://www.wpc.ncep.noaa.gov/NationalForecastChart/staticmaps/noaad{n}.png",
    "spc": "https://www.spc.noaa.gov/partners/outlooks/national/swody{n}.png",
    "spc_json": "https://www.spc.noaa.gov/products/outlook/day{n}otlk_cat.nolyr.geojson",
}


def _try_run(key, cycle, dom, tag=""):
    try:
        r = Run(key, cycle, dom, tag)
    except FileNotFoundError:
        return None
    return r


def _manifest(cycle):
    f = fetch.DATA / f"manifest_{cycle:%Y%m%d%H}.json"
    return json.loads(f.read_text()) if f.exists() else {"models": {}}


def _model_cycle(man, key):
    """The run the download step used for a model that can lag behind the briefing cycle."""
    c = (man.get("models", {}).get(key) or {}).get("cycle")
    return datetime.strptime(c, "%Y-%m-%d %HZ").replace(tzinfo=UTC) if c else None


def _lagging(man, dom):
    """ECMWF IFS, ECMWF AIFS and NOAA AIGFS runs, each from the cycle the manifest names."""
    out = []
    for key in ("ifs", "aifs", "aigfs"):
        c = _model_cycle(man, key)
        out.append(_try_run(key, c, dom) if c else None)
    return out


# ------------------------------------------------------------ NOAA outlooks
_pause = time.sleep


def whole_picture(raw: bytes) -> bool:
    """True when the bytes decode as a complete image. NOAA rewrites its charts in place, so a
    download can catch one half written; such a file would stop the deck and the site step."""
    import io

    from PIL import Image

    try:
        Image.open(io.BytesIO(raw)).load()
        return True
    except Exception:  # noqa: BLE001
        return False


def picture(url: str, tries: int = 3, wait: float = 20.0) -> bytes | None:
    """One NOAA chart, checked to be a whole picture. Asks again after a short wait when it is not."""
    for k in range(tries):
        raw = fetch.http_get(url, tries=2)
        if whole_picture(raw):
            return raw
        print(f"noaa: {url.rsplit('/', 1)[-1]} arrived incomplete ({len(raw)} bytes)"
              + (f", asking again in {wait:.0f} s" if k + 1 < tries else ", left out"))
        if k + 1 < tries:
            _pause(wait)
    return None


def fetch_external(cycle, out: Path) -> dict:
    """WPC forecast charts and SPC outlooks, matched to briefing days by their valid dates."""
    ext = {"images": [], "spc": {}}
    (out / "noaa").mkdir(parents=True, exist_ok=True)
    spc_by_day = {}
    for n in (1, 2, 3):
        try:
            j = json.loads(fetch.http_get(EXTERNAL["spc_json"].format(n=n), tries=2))
        except Exception:
            continue
        feats = j.get("features", [])
        if not feats:
            continue
        p = feats[0]["properties"]
        v0 = datetime.strptime(p["VALID"], "%Y%m%d%H%M").replace(tzinfo=UTC)
        v1 = datetime.strptime(p["EXPIRE"], "%Y%m%d%H%M").replace(tzinfo=UTC)
        for day in range(1, N_DAYS + 1):
            mid = window_times(cycle, BRIEF_DOMAINS[0], day)[3]
            if v0 <= mid < v1:
                spc_by_day[day] = j
                try:
                    img = picture(EXTERNAL["spc"].format(n=n))
                    if img is None:
                        continue
                    f = out / "noaa" / f"spc_day{day}.png"
                    f.write_bytes(img)
                    ext["images"].append({"kind": "spc", "day": day, "file": f"noaa/{f.name}",
                                          "valid": f"{v0:%HZ %-d %b} to {v1:%HZ %-d %b}"})
                except Exception:
                    pass
    ext["spc"] = spc_by_day
    # WPC charts carry their valid date in the picture only, so match by publication order
    for n in (1, 2, 3):
        try:
            img = picture(EXTERNAL["wpc"].format(n=n))
            if img is None:
                continue
            f = out / "noaa" / f"wpc_chart{n}.png"
            f.write_bytes(img)
            ext["images"].append({"kind": "wpc", "n": n, "file": f"noaa/{f.name}"})
        except Exception:
            pass
    return ext


# ------------------------------------------------------------------- domain
def build_domain(dom: Domain, cycle, out: Path, man: dict, ext: dict, rules: dict) -> dict:
    d_out = out / dom.key
    d_out.mkdir(parents=True, exist_ok=True)
    hrrr, rrfs = _try_run("hrrr", cycle, dom), _try_run("rrfs", cycle, dom)
    refs, eas = _try_run("refs", cycle, dom), _try_run("refs_eas", cycle, dom)
    hcast = _try_run("hrrrcast", cycle, dom, "_m00")
    gfs = _try_run("gfs", cycle, dom)
    ifs, aifs, aigfs = _lagging(man, dom)

    info = {"key": dom.key, "name": dom.name, "tz": dom.tz,
            "areas": [{"key": t.key, "name": t.name, "note": t.note, "priority": t.priority, "box": t.box,
                       "circle": t.circle, "wind": asdict(rules[t.key]) if t.key in rules else None}
                        for t in dom.areas],
            "airports": [list(a) for a in dom.airports], "area_map": maps.area_map(dom, d_out / "area_map.png"),
            "days": [], "figures": [], "table": {}}

    # ---- what fell before the model run (the models only know the precipitation after their start).
    # The soil rule adds the precipitation measured before the run (MRMS, the same period for every
    # day) and everything forecast from the run to 1 pm on the day (stats.lookback).
    seen: dict = {}

    def observed(day: int, coarse: bool = False):
        """(the analysis of the measured period or None, its box numbers, its hours)"""
        hours = stats.lookback(cycle, dom, day, coarse)["obs_hours"]
        if hours not in seen:
            try:
                d = mrms.total(cycle, hours) if hours > 0 else None
            except Exception as e:  # noqa: BLE001
                print(f"mrms: observed precipitation left out ({type(e).__name__}: {e})")
                d = None
            seen[hours] = (d, mrms.numbers(dom, d))
        return (*seen[hours], hours)

    info["observed_precip"] = {"lookback_h": TH.s_precip_lookback_h, "source": "NOAA MRMS multi-sensor analysis",
                               "run_label": fmt_local(dom, cycle), "days": {}}

    # ---- draft table
    cells = {}
    for t in dom.areas:
        info["table"][t.key] = {}
        for day in range(1, N_DAYS + 1):
            models, coarse = [], False
            win = window_times(cycle, dom, day)
            fine = [r for r in (hrrr, rrfs) if r is not None and r.has(win[-1]) and r.has(win[0])]
            if fine:
                models = [stats.day_numbers(r, t, cycle, day, rule=rules.get(t.key)) for r in fine]
            else:
                coarse = True
                for r in (gfs, ifs, aifs, aigfs):
                    if r is None:
                        continue
                    n = stats.day_numbers(r, t, cycle, day, coarse=True, rule=rules.get(t.key))
                    if n and r.key == "aigfs":       # 10 m wind only: keep it out of the wind vote
                        for k in ("ws", "ws_min", "ws_max", "turn", "wd", "off", "wlevel"):
                            n.pop(k, None)
                    models.append(n)
            models = [m for m in models if m]
            if not models:
                continue
            rn = stats.refs_numbers(refs, eas, t, cycle, day) if (refs is not None and not coarse) else None
            spc = stats.spc_category(ext.get("spc"), t, day)
            obs, obs_num, obs_hours = observed(day, coarse)
            cell = stats.build_cell(models, coarse, rn, spc, obs_num.get(t.key), rules.get(t.key))
            lb = stats.lookback(cycle, dom, day, coarse)
            rec = {"hours": obs_hours, "fcst_hours": lb["fcst_hours"], "from_label": fmt_local(dom, lb["start"]),
                   "to_label": fmt_local(dom, lb["end"]), "fcst_from_label": fmt_local(dom, lb["fcst_from"])}
            if obs_hours > 0 and obs is None:
                rec["missing"] = True
            elif obs_hours > 0:
                rec.update(kind=obs["kind"], pieces=obs["pieces"], boxes=obs_num)
            info["observed_precip"]["days"][str(day)] = rec
            cells[(t.key, day)] = cell
            info["table"][t.key][str(day)] = cell
    for day in range(1, N_DAYS + 1):
        d = day_date(cycle, dom, day)
        info["days"].append({"day": day, "date": d.isoformat(), "label": f"{d.strftime('%a')} {d.day} {d.strftime('%b')}",
                             "headline": stats.headline(dom, cells, day)})

    # ---- figures
    def add(fid, group, title, source, path, note=""):
        if path is None:
            return
        info["figures"].append({"id": fid, "group": group, "title": title, "source": source, "note": note,
                                "file": f"{dom.key}/{Path(path).name}"})

    hrs = ", ".join(fmt_local(dom, t, with_day=False).replace(" " + t.astimezone(dom.zone).tzname(), "")
                    for t in panel_times(cycle, dom, 1))
    tzn = panel_times(cycle, dom, 1)[0].astimezone(dom.zone).tzname()
    day_run = {}
    for day in (1, 2, 3):
        last = panel_times(cycle, dom, day)[-1]
        day_run[day] = hrrr if (day == 1 and hrrr is not None and hrrr.has(last)) else rrfs
    comp_run = {d: (rrfs if rrfs is not None and rrfs.has(window_times(cycle, dom, d)[-1]) else day_run[d])
                for d in (1, 2, 3)}
    avail = [d for d in (1, 2, 3) if comp_run[d] is not None and comp_run[d].has(window_times(cycle, dom, d)[-1])]

    if avail:
        add("flyable", "Overview", "Dry hours without a low ceiling", "RRFS",
            products.flyable(comp_run, cycle, d_out / "flyable.png", days=avail),
            "Hours of the flight window with no precipitation and no ceiling below 5,000 ft. Wind is not counted here.")
    for day in (1, 2, 3):
        run = day_run[day]
        if run is None or not run.has(panel_times(cycle, dom, day)[-1]):
            continue
        g = f"Day {day}"
        dl = info["days"][day - 1]["label"]
        add(f"clouds_d{day}", g, f"Low cloud and precipitation, {dl}", run.init_label(),
            products.clouds(run, cycle, day, d_out / f"clouds_d{day}.png"), f"{hrs} {tzn}")
        add(f"ceiling_d{day}", g, f"Cloud ceiling, {dl}", run.init_label(),
            products.ceiling(run, cycle, day, d_out / f"ceiling_d{day}.png"), f"{hrs} {tzn}")
        add(f"pbl_d{day}", g, f"Boundary layer height and wind, {dl}", run.init_label(),
            products.pblwind(run, cycle, day, d_out / f"pbl_d{day}.png"), f"{hrs} {tzn}")
        if refs is not None and eas is not None and refs.has(window_times(cycle, dom, day)[3]):
            add(f"refs_d{day}", g, f"Ensemble chance of precipitation and low ceilings, {dl}", refs.init_label(),
                products.refs_probs(refs, eas, cycle, day, d_out / f"refs_d{day}.png"),
                "Peak chance at any hour of the flight window.")
        if day == 1:
            runs = [r for r in (hrrr, rrfs, hcast) if r is not None and r.has(panel_times(cycle, dom, 1)[1])]
            if len(runs) >= 2:
                p, t = products.compare(runs, refs, eas, cycle, 1, d_out / "compare_d1.png")
                add("compare_d1", g, f"Do the models agree? {dl}, {fmt_local(dom, t, with_day=False)}",
                    ", ".join(r.label for r in runs) + (", REFS" if refs is not None else ""), p,
                    "Same field from each model at the same time, plus the ensemble view.")
    if avail:
        add("steady", "Winds", "How steady is the wind through the flight window?", "RRFS",
            products.steady(comp_run, cycle, d_out / "steady.png", days=avail),
            "Dark bands are where the wind turns during the window, usually a front or trough passing.")
    for day in (1, 2, 3):
        if rrfs is not None and rrfs.has(panel_times(cycle, dom, day)[1]):
            label = info["days"][day - 1]["label"]
            obs, _, obs_hours = observed(day)
            lb = stats.lookback(cycle, dom, day)
            L, run_at, end_at = TH.s_precip_lookback_h, fmt_local(dom, cycle), fmt_local(dom, lb["end"])
            measured = (f"Third map: the precipitation measured before the model run started, from {fmt_local(dom, lb['start'])} "
                        f"to {run_at} ({obs_hours} hours, NOAA radar and gauge analysis). It is the same on every day and begins "
                        f"{L} hours before 1 pm on Day 1. " if obs is not None else
                        f"Third map: the precipitation of the {obs_hours} hours before the model run started ({run_at}) would be shown "
                        f"here, but the radar and gauge analysis could not be read for this build. " if obs_hours > 0 else
                        f"Third map: empty, because the period starts at the model run ({run_at}). ")
            add(f"soil_d{day}", "Soil", f"The soil on {label} at 1 pm and the precipitation before it",
                rrfs.init_label() + (f" · measured precipitation: NOAA MRMS ({obs['kind']})" if obs is not None else ""),
                products.soil(rrfs, cycle, day, d_out / f"soil_d{day}.png", obs),
                measured + f"Fourth map: everything the model forecasts from the start of the model run to {end_at} ({lb['fcst_hours']} hours). "
                "The soil rule adds the two. Amounts are rain plus the water in snow.")

    # ---- area time series
    times = [cycle + timedelta(hours=h) for h in range(1, 85)]
    for t in dom.areas:
        ser = {}
        for r in (rrfs, hrrr):
            if r is not None:
                ser[r.key] = stats.series(r, t, times)
        p = products.meteogram(t, dom, cycle, ser, d_out / f"meteogram_{t.key}.png", rule=rules.get(t.key))
        add(f"meteogram_{t.key}", "Flights", f"{t.name}: three-day time series", "RRFS and HRRR", p, t.note)
        if "rrfs" in ser and not ser["rrfs"].empty:
            df = ser["rrfs"].drop(columns=["wlevel"], errors="ignore").round(2)
            df.index = [i.strftime("%Y-%m-%dT%H:%MZ") for i in df.index]
            (d_out / f"series_{t.key}.csv").write_text(df.to_csv())
    return info


def build(cycle: datetime, out: Path) -> dict:
    style.setup()
    out.mkdir(parents=True, exist_ok=True)
    man = _manifest(cycle)
    ext = fetch_external(cycle, out)
    brief = {
        "cycle": cycle.strftime("%Y-%m-%dT%H:%MZ"),
        "cycle_label": f"{cycle:%HZ %a} {cycle.day} {cycle:%b %Y}",
        "generated": datetime.now(UTC).strftime("%Y-%m-%dT%H:%MZ"),
        "flight_window": list(FLIGHT_WINDOW), "panel_hours": list(PANEL_HOURS),
        "thresholds": {k: getattr(TH, k) for k in TH.__dataclass_fields__},
        "models": man.get("models", {}),
        "external": ext["images"],
        "domains": {},
    }
    rules = flightplan.wind_rules()
    print("wind directions:", ", ".join(f"{k} {r.best[0]:.0f}/{r.best[-1]:.0f}" for k, r in rules.items()) or "none set")
    for dom in BRIEF_DOMAINS:
        brief["domains"][dom.key] = build_domain(dom, cycle, out, man, ext, rules)
        print("built", dom.key, len(brief["domains"][dom.key]["figures"]), "figures", flush=True)

    # extended outlook: physics and AI global models side by side
    runs = [r for r in (_try_run("gfs", cycle, CONUS), *_lagging(man, CONUS)) if r is not None]
    if runs:
        (out / "extended").mkdir(exist_ok=True)
        p = products.extended(runs, cycle, out / "extended" / "global_d456.png", brief_dom=BRIEF_DOMAINS[0])
        brief["extended"] = {"file": "extended/global_d456.png",
                             "title": "Days 4 to 6: physics models and AI models side by side",
                             "source": ", ".join(r.init_label() for r in runs)}
    (out / "brief.json").write_text(json.dumps(stats.jsonable(brief), indent=1))
    return brief


if __name__ == "__main__":
    c = datetime.strptime(sys.argv[1], "%Y%m%d%H").replace(tzinfo=UTC)
    o = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("out") / sys.argv[1]
    b = build(c, o)
    print("done:", o)
