"""Numbers behind the briefing: hourly statistics for each flight area and the
draft stoplight table built from them."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from .config import N_DAYS, TH, UTC, Area, Domain, WindRule, day_date, fh_of, local_to_utc, panel_times, window_times
from .cube import Run, area_mask

G, Y, R = 0, 1, 2
NAMES = {G: "green", Y: "yellow", R: "red"}


def _dir(u, v):
    return float((270.0 - np.rad2deg(np.arctan2(v, u))) % 360.0)


def turning(dirs) -> float:
    """Largest angle between any two wind directions (degrees)."""
    d = np.deg2rad(np.asarray([x for x in dirs if x is not None and not np.isnan(x)]))
    if d.size < 2:
        return 0.0
    diff = np.abs(d[:, None] - d[None, :])
    diff = np.minimum(diff, 2 * np.pi - diff)
    return float(np.rad2deg(diff.max()))


# ------------------------------------------------------------ hourly numbers
def hourly(run: Run, mask: np.ndarray, t: datetime) -> dict | None:
    if not run.has(t):
        return None
    g = lambda n: run.get(n, t)
    m = lambda a: float(np.nanmean(a[mask])) if a is not None else np.nan
    out = {"time": t}
    pr, refc = g("apcp1h"), g("refc")
    if pr is not None or refc is not None:
        wet = np.zeros(mask.shape, bool)
        if pr is not None:
            wet |= pr >= TH.wet_mm
        if refc is not None:
            wet |= refc >= TH.refl_dbz
        out["rain_share"] = 100.0 * float(wet[mask].mean())
        out["rain_mm"] = m(pr)
    for n in ("tcc", "lcc", "mcc", "hcc"):
        out[n] = m(g(n))
    c = g("ceil_ft")
    if c is not None:
        cm = c[mask]
        out["ceil3"] = 100.0 * float(np.nanmean(np.where(np.isnan(cm), False, cm < TH.ceil_low_ft)))
        out["ceil5"] = 100.0 * float(np.nanmean(np.where(np.isnan(cm), False, cm < TH.ceil_mid_ft)))
    cb, lcc = g("cbase_m"), g("lcc")
    if cb is not None and lcc is not None:
        sel = mask & (lcc >= 10) & ~np.isnan(cb) & (cb < 4000)
        out["cbase"] = float(np.nanmedian(cb[sel])) if sel.sum() > 20 else np.nan
    u, v, lab = run.wind(t)
    if u is not None:
        out["ws"] = float(np.nanmean(np.hypot(u[mask], v[mask])))
        um, vm = float(np.nanmean(u[mask])), float(np.nanmean(v[mask]))
        out["wd"] = _dir(um, vm)
        out["wvec"] = float(np.hypot(um, vm))
        out["wlevel"] = lab
    u10, v10, _ = run.wind(t, "10")
    if u10 is not None:
        out["ws10"] = float(np.nanmean(np.hypot(u10[mask], v10[mask])))
        out["wd10"] = _dir(float(np.nanmean(u10[mask])), float(np.nanmean(v10[mask])))
    gu = g("gust")
    if gu is not None:
        out["gust"] = float(np.nanpercentile(gu[mask], 90))
    out["hpbl"] = m(g("hpbl"))
    out["t2m"] = m(g("t2m_c"))
    out["tsoil"] = m(g("tsoil_c"))
    out["soilw"] = m(g("soilw"))
    return out


def series(run: Run, area: Area, times) -> pd.DataFrame:
    mask = area_mask(run, area)
    rows = [h for h in (hourly(run, mask, t) for t in times) if h]
    return pd.DataFrame(rows).set_index("time") if rows else pd.DataFrame()


# -------------------------------------------------------------- day numbers
def window_start(cycle: datetime, dom, day: int, coarse: bool = False) -> datetime:
    """The start of the first hour the P column counts. Fine models count hourly totals valid at
    10:00 to 16:00 local, so that is 9:00 local. Global models count 12Z to 00Z, so that is 12Z."""
    if coarse:
        d = day_date(cycle, dom, day)
        return datetime(d.year, d.month, d.day, 12, tzinfo=UTC)
    return window_times(cycle, dom, day)[0] - timedelta(hours=1)


def soil_time(cycle: datetime, dom, day: int, coarse: bool = False) -> datetime:
    """The time the soil rule and the soil figure look at on one day: 1 pm local, the middle panel hour.
    Global models have a step every 6 hours only, so for them it is 18Z (noon CST, 10 am PST)."""
    if coarse:
        d = day_date(cycle, dom, day)
        return datetime(d.year, d.month, d.day, 18, tzinfo=UTC)
    return panel_times(cycle, dom, day)[1]


def lookback(cycle: datetime, dom, day: int, coarse: bool = False) -> dict:
    """The precipitation the soil rule counts for one day, split at the model run:
    {"start", "run", "end", "obs_hours", "fcst_hours", "fcst_from"}.

    Measured: from ``start`` to the run. ``start`` is s_precip_lookback_h hours before the soil time of
    Day 1 and is the same for every day, so every day shows the same measured precipitation.
    Forecast: from the run (the last measured hour) to the soil time of that day, however long that is.
    So Day 1 covers s_precip_lookback_h hours in all and each later day 24 hours more."""
    start = min(cycle, soil_time(cycle, dom, 1) - timedelta(hours=TH.s_precip_lookback_h))
    end = soil_time(cycle, dom, day, coarse)
    return {"start": start, "run": cycle, "end": end, "obs_hours": max(0, fh_of(start, cycle)),
            "fcst_hours": max(0, fh_of(cycle, end)), "fcst_from": cycle}


def day_numbers(run: Run, area: Area, cycle: datetime, day: int, coarse: bool = False,
                rule: WindRule | None = None) -> dict | None:
    dom = run.dom
    mask = area_mask(run, area)
    t0 = window_start(cycle, dom, day, coarse)
    if coarse:   # global models: 18Z and 00Z snapshots, precipitation from 12Z to 00Z
        times = [t0 + timedelta(hours=6), t0 + timedelta(hours=12)]
    else:
        times = window_times(cycle, dom, day)
    hrs = [h for h in (hourly(run, mask, t) for t in times) if h]
    if len(hrs) < (2 if coarse else 5):
        return None
    df = pd.DataFrame(hrs)
    out = {"model": run.key, "n_hours": len(hrs)}
    acc = run.accum(t0, times[-1])
    if acc is not None:
        wet = acc >= TH.wet_mm
        if not coarse:
            for t in times:
                rf = run.get("refc", t)
                if rf is not None:
                    wet |= rf >= TH.refl_dbz
        out["wet_share"] = 100.0 * float(wet[mask].mean())
        out["rain_mm"] = float(np.nanmean(acc[mask]))
        out["rain_max"] = float(np.nanmax(acc[mask]))
    for k in ("lcc", "mcc", "hcc", "tcc", "ceil3", "ceil5", "hpbl", "tsoil", "soilw", "cbase"):
        if k in df and df[k].notna().any():
            out[k] = float(df[k].mean())
    if "ws" in df:
        out["ws"] = float(df["ws"].mean())
        out["ws_min"], out["ws_max"] = float(df["ws"].min()), float(df["ws"].max())
        out["wd"] = _dir(-np.sum(np.sin(np.deg2rad(df["wd"])) * df["wvec"]),
                         -np.sum(np.cos(np.deg2rad(df["wd"])) * df["wvec"]))
        out["turn"] = turning(df["wd"][df["wvec"] >= 1.0].tolist())
        out["wlevel"] = df["wlevel"].iloc[0]
        if rule is not None:         # how far the wind is from the best direction, hour by hour, then the mean
            out["off"] = float(np.mean([rule.off(x) for x in df["wd"]]))
    if "gust" in df:
        out["gust"] = float(df["gust"].max())
    if "t2m" in df:
        out["tmax"] = float(df["t2m"].max())
    if "tsoil" in df and df["tsoil"].notna().any():
        out["tsoil_max"] = float(df["tsoil"].max())
        # coldest box-mean soil temperature in the hours before the window (the night before)
        before = []
        for h in range(1, TH.s_thaw_lookback_h + 1):
            a = run.get("tsoil_c", times[0] - timedelta(hours=h))
            if a is not None and np.isfinite(a[mask]).any():
                before.append(float(np.nanmean(a[mask])))
        if before:
            out["tsoil_before"] = min(before)
    # forecast precipitation from the start of the cycle's run (the last measured hour) to the soil time of the day
    # (a run older than the cycle, such as ECMWF before its 12Z run is out, is read from the cycle time on as well)
    lb = lookback(cycle, dom, day, coarse)
    prior = run.accum(lb["fcst_from"], lb["end"]) if lb["fcst_hours"] > 0 and run.fh(lb["fcst_from"]) >= 0 else None
    if prior is not None:
        out["rain_prior"] = float(np.nanmean(prior[mask]))
        out["prior_hours"] = lb["fcst_hours"]
    return out


# ------------------------------------------------------------- classification
def cat_p(share: float) -> int:
    return G if share < TH.p_green_max else (R if share >= TH.p_red_min else Y)


def cat_c(n: dict, coarse: bool) -> int | None:
    if coarse or "ceil3" not in n:
        if "lcc" not in n:
            return None
        return G if n["lcc"] < TH.c_coarse_green else (R if n["lcc"] >= TH.c_coarse_red else Y)
    if n["ceil3"] >= TH.c_red_share:
        return R
    if n.get("lcc", 0) < TH.c_green_lowcloud or n["ceil5"] < TH.c_green_share:
        return G
    return Y


def cat_w(n: dict, rule: WindRule | None) -> int | None:
    """Wind direction against the flux lines of the area (``WindRule``). Speed carries no judgement unless a
    safety limit is set in config.py. None (no color) for an area without a direction."""
    if "ws" not in n:
        return None
    if (TH.w_speed_limit is not None and n.get("ws_max", n["ws"]) > TH.w_speed_limit) \
            or (TH.w_gust_limit is not None and n.get("gust", 0.0) > TH.w_gust_limit):
        return R
    if rule is None or "off" not in n:
        return None
    cat = G if n["off"] <= rule.good_within else (R if n["off"] > rule.poor_beyond else Y)
    return max(cat, Y) if n["ws"] < TH.w_light else cat      # hardly any wind: its direction means little


def t_label(tmax: float) -> str:
    for hi, lab in TH.t_bins:
        if tmax < hi:
            return lab
    return "hot"


def s_label(n: dict) -> str | None:
    """Soil state in one word. Temperature decides first, then moisture."""
    if "soilw" not in n:
        return None
    warmest = n.get("tsoil_max", n.get("tsoil", 5.0))
    if warmest <= TH.s_thaw_c:
        return "frozen"
    if n.get("tsoil_before", 5.0) <= TH.s_frozen_c:
        return "thawing"
    base = "dry" if n["soilw"] < TH.s_dry else ("wet" if n["soilw"] >= TH.s_wet else "moist")
    # precipitation before the window: observed before the model run, plus forecast from the run to the window
    if n.get("rain_obs", 0.0) + n.get("rain_prior", 0.0) >= TH.recent_rain_mm:
        return "recent precip"
    return base


S_CAT = {"frozen": R, "dry": Y, "thawing": G, "moist": G, "wet": G, "recent precip": G}


def cat_s(label: str | None) -> int | None:
    """Favorable when the soil is thawing or moist, so likely to emit more nitrogen species."""
    return S_CAT.get(label) if label else None


def is_cumulus(n: dict, p_cat: int) -> bool:
    if p_cat != G or "lcc" not in n or "cbase" not in n or "hpbl" not in n or np.isnan(n.get("cbase", np.nan)):
        return False
    ratio = n["cbase"] / max(n["hpbl"], 1.0)
    return (TH.cu_cover[0] <= n["lcc"] <= TH.cu_cover[1] and TH.cu_base_ratio[0] <= ratio <= TH.cu_base_ratio[1]
            and n.get("mcc", 0) < 40 and n.get("ceil3", 0) < 30)


def _mean(items, key):
    v = [x[key] for x in items if key in x and x[key] is not None and not np.isnan(x[key])]
    return float(np.mean(v)) if v else None


def _vote(cats):
    cats = [c for c in cats if c is not None]
    if not cats:
        return None, False
    final = int(np.median(cats) + 0.5) if len(cats) % 2 == 0 else int(np.median(cats))
    split = (max(cats) - min(cats) >= 2) or (len(cats) >= 2 and sum(c == final for c in cats) / len(cats) < 0.6) \
        or (len(cats) == 2 and cats[0] != cats[1])
    return final, split


def spc_category(spc: dict | None, area: Area, day: int) -> str | None:
    """Highest SPC convective outlook category touching the flight area."""
    if not spc or day not in spc:
        return None
    from shapely.geometry import box as sbox, shape

    w, e, s, n = area.box
    b = sbox(w, s, e, n)
    best, order = None, ["TSTM", "MRGL", "SLGT", "ENH", "MDT", "HIGH"]
    for feat in spc[day].get("features", []):
        lab = feat["properties"].get("LABEL")
        if lab in order and feat.get("geometry"):
            try:
                if shape(feat["geometry"]).intersects(b):
                    if best is None or order.index(lab) > order.index(best):
                        best = lab
            except Exception:
                pass
    return best


def build_cell(models: list[dict], coarse: bool, refs: dict | None, spc: str | None, obs: dict | None = None,
               rule: WindRule | None = None) -> dict:
    """Combine one or more models into one table cell per column. ``obs`` is the observed
    precipitation over the box before the model run (``mrms.numbers``), when there is one."""
    cell = {"models": [m["model"] for m in models], "coarse": coarse, "numbers": models}
    # P
    shares = [m["wet_share"] for m in models if "wet_share" in m]
    p_cats = [cat_p(s) for s in shares]
    p, p_split = _vote(p_cats)
    share = float(np.mean(shares)) if shares else None
    if refs and refs.get("p_rain") is not None and p is not None:
        pr = cat_p(refs["p_rain"])
        p_split = p_split or abs(pr - p) >= 2
        p = max(p, pr) if pr - p == 1 else p
    if spc and p is not None:
        p = max(p, R if spc in ("SLGT", "ENH", "MDT", "HIGH") else Y)
    cell["P"] = {"cat": p, "split": p_split, "share": share,
                 "rain_mm": _mean(models, "rain_mm"), "refs": (refs or {}).get("p_rain"), "spc": spc}
    # C
    c_cats = [cat_c(m, coarse) for m in models]
    c, c_split = _vote(c_cats)
    cu = (not coarse) and all(is_cumulus(m, p if p is not None else G) for m in models) and c != R
    cell["C"] = {"cat": c, "split": c_split, "cu": bool(cu), "lcc": _mean(models, "lcc"),
                 "ceil3": _mean(models, "ceil3"), "ceil5": _mean(models, "ceil5"),
                 "cbase": _mean(models, "cbase"), "refs": (refs or {}).get("p_ceil3k")}
    # W
    w_cats = [cat_w(m, rule) for m in models]
    w, w_split = _vote(w_cats)
    cell["W"] = {"cat": w, "split": w_split, "ws": _mean(models, "ws"), "turn": _mean(models, "turn"),
                 "gust": _mean(models, "gust"), "off": _mean(models, "off"),
                 "wd": next((m["wd"] for m in models if "wd" in m), None),
                 "level": next((m.get("wlevel") for m in models if m.get("wlevel")), None)}
    # T is neutral: a number, no status colour.
    tmax = _mean(models, "tmax")
    cell["T"] = {"label": t_label(tmax) if tmax is not None else None, "tmax": tmax,
                 "tsoil": _mean(models, "tsoil")}
    # S: favorable when the soil is thawing or moist (a first guess, see config.py)
    soil = [m for m in models if "soilw" in m]
    merged = {k: _mean(soil, k) for k in ("soilw", "tsoil", "tsoil_max", "tsoil_before", "rain_prior")} if soil else {}
    merged = {k: v for k, v in merged.items() if v is not None}
    if merged and obs and obs.get("mm") is not None:
        merged["rain_obs"] = obs["mm"]              # what fell in the hours before the model run (MRMS)
    s_lab = s_label(merged) if merged else None
    cell["S"] = {"label": s_lab, "cat": cat_s(s_lab), **merged,
                 "prior_hours": next((m.get("prior_hours") for m in soil if m.get("prior_hours")), None)}
    if "rain_obs" in merged:
        cell["S"].update(obs_hours=obs.get("hours"), obs_max=obs.get("max"), obs_share=obs.get("share"),
                         rain_before=merged["rain_obs"] + merged.get("rain_prior", 0.0))
    cell["hpbl"] = _mean(models, "hpbl")
    return cell


def refs_numbers(prob: Run | None, eas: Run | None, area: Area, cycle, day) -> dict | None:
    if prob is None:
        return None
    times = window_times(cycle, prob.dom, day)
    mask = area_mask(prob, area)
    pc, pr = [], []
    for t in times:
        a = prob.raw("p_ceil3k", t)
        if a is not None:
            pc.append(float(np.nanmean(a[mask])))
        b = eas.raw("p_rain1h", t) if eas is not None else None
        if b is not None:
            pr.append(float(np.nanmean(b[mask])))
    if not pc and not pr:
        return None
    return {"p_ceil3k": float(np.mean(pc)) if pc else None, "p_rain": float(np.max(pr)) if pr else None}


def headline(dom: Domain, cells: dict, day: int) -> str:
    good, watch, poor = [], [], []
    for t in dom.areas:
        c = cells.get((t.key, day))
        if not c:
            continue
        cats = [c[k]["cat"] for k in "PCW" if c[k]["cat"] is not None]
        if not cats:
            continue
        (poor if max(cats) == R else watch if max(cats) == Y else good).append(t.key)
    parts = []
    if good:
        parts.append("Favorable: " + ", ".join(good))
    if watch:
        parts.append("Marginal: " + ", ".join(watch))
    if poor:
        parts.append("Unfavorable: " + ", ".join(poor))
    return ". ".join(parts) + "." if parts else "No data."


def jsonable(o):
    if isinstance(o, dict):
        return {str(k): jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [jsonable(v) for v in o]
    if isinstance(o, (np.floating, float)):
        return None if np.isnan(o) else round(float(o), 2)
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.bool_,)):
        return bool(o)
    if isinstance(o, datetime):
        return o.isoformat()
    return o
