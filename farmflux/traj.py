"""Forecast air paths from model winds: where the air over a target comes from, and where it goes.

    python -m farmflux.traj 2026121412 out/2026121412

This is not HYSPLIT or STILT. Each path follows one horizontal wind field of a weather model
(the boundary-layer mean wind where the model publishes one, the 80 m wind otherwise). There is
no vertical motion, no mixing and no dispersion, so a path is a first look at the transport
direction and distance, not a footprint.

Two kinds of figure a day: paths from the centre of each target box with every wind source side
by side (how much the models differ), and paths from a grid of points across each whole box with
one wind source (how the origin and the outflow differ across the box). The grid is drawn once
for every hour of the flight window, so the page can step through the day.

Method: winds are interpolated linearly in space and time (hourly fields for the 3 km models,
6-hourly for GFS) and integrated with a two-stage (Heun) step of 5 minutes. A path ends where
it leaves the stored map area.
"""
from __future__ import annotations

import json
import os
import sys
from bisect import bisect_right
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pyproj
from matplotlib import patheffects
from scipy.ndimage import map_coordinates

from . import fetch, maps as M, style as S
from .config import BRIEF_DOMAINS, DOMAINS, FLIGHT_WINDOW, UTC, Domain, day_date, fmt_local, local_to_utc
from .cube import LCC_GRIDS, Run

R_EARTH = 6371229.0
HRRR_PROJ = pyproj.Proj(proj="lcc", lat_1=38.5, lat_2=38.5, lat_0=38.5, lon_0=-97.5, R=R_EARTH)
LEVELS = {"pbl": ("upbl", "vpbl", "boundary-layer mean wind"), "80": ("u80", "v80", "80 m wind")}
BACK_HOURS, FWD_HOURS, DT_MIN, DOT_HOURS = 12, 8, 5, 3
COMPASS = ("N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW")
COMPASS8 = COMPASS[::2]

# (id, model, level, line width, dash pattern); colour comes from the model
SERIES = [("rrfs_pbl", "rrfs", "pbl", 2.1, "-"),
          ("rrfs_80", "rrfs", "80", 1.1, (0, (1.2, 1.6))),
          ("hrrr_80", "hrrr", "80", 1.6, (0, (4.5, 2.2))),
          ("gfs_pbl", "gfs", "pbl", 1.6, (0, (4.5, 2.2)))]
_HALO = [patheffects.withStroke(linewidth=3.2, foreground="white")]

# the grid of start points across a box: about one point every GRID_KM, between GRID_MIN and GRID_MAX a side
GRID_KM, GRID_MIN, GRID_MAX = 60.0, 3, 6
# Three colours tell the bundles of neighbouring boxes apart (they pass the colour checks as a set on the
# map's land colour). A colour is not the identity of a box: boxes far apart share one.
BUNDLE_COLORS = ("#257de0", "#f47230", "#00b894")
BUNDLE_OF = {"ND": 0, "NE": 1, "KS": 2, "TX": 0, "IL": 0, "AR": 1, "SAC": 0, "SJV": 1, "IMP": 2}


class Winds:
    """One wind level of one model run as a function of place and time."""

    def __init__(self, run: Run, level: str):
        self.run, self.level = run, level
        self.un, self.vn, self.level_name = LEVELS[level]
        lon, lat = run.lon.astype("f8"), run.lat.astype("f8")
        self.proj = HRRR_PROJ if run.key in LCC_GRIDS else None
        x, y = self.proj(lon, lat) if self.proj else (lon, lat)
        self.ny, self.nx = x.shape
        self.x0, self.y0 = float(x[0, 0]), float(y[0, 0])
        self.dx = float(x[0, -1] - x[0, 0]) / (self.nx - 1)
        self.dy = float(y[-1, 0] - y[0, 0]) / (self.ny - 1)
        # the stored crop must be a regular grid in these coordinates, or the indexing below is wrong
        off = max(abs(x[-1, -1] - (self.x0 + self.dx * (self.nx - 1))), abs(y[-1, -1] - (self.y0 + self.dy * (self.ny - 1))))
        if off > 0.02 * abs(self.dx):
            raise ValueError(f"{run.key} grid is not regular in its own projection (off by {off:.3g})")
        self.hours = [fh for fh in range(0, 385)
                      if fetch.hour_file(run.model, run.cycle, fh, run.dom, run.tag).exists()]
        self._uv: dict[int, tuple | None] = {}

    @property
    def label(self) -> str:
        return f"{self.run.label}, {self.level_name}"

    def covers(self, t0: datetime, t1: datetime) -> bool:
        a, b = sorted(((t0 - self.run.cycle).total_seconds() / 3600, (t1 - self.run.cycle).total_seconds() / 3600))
        if not self.hours or a < self.hours[0] or b > self.hours[-1]:
            return False
        return self._load(self.hours[max(bisect_right(self.hours, a) - 1, 0)]) is not None

    def _load(self, fh: int):
        """Earth-relative (u, v) of one forecast hour, or None. Reads only the two wind arrays."""
        if fh not in self._uv:
            f = fetch.hour_file(self.run.model, self.run.cycle, fh, self.run.dom, self.run.tag)
            with np.load(f) as z:
                uv = (z[self.un].astype("f4"), z[self.vn].astype("f4")) if self.un in z.files and self.vn in z.files else None
            if uv is not None and self.run._rot is not None:      # grid-relative to earth-relative
                c, s = self.run._rot
                uv = (c * uv[0] + s * uv[1], -s * uv[0] + c * uv[1])
            if uv is not None:
                uv = tuple(np.nan_to_num(np.asarray(a, "f4")) for a in uv)
            self._uv[fh] = uv
        return self._uv[fh]

    def forget(self):
        self._uv.clear()

    def at(self, lon, lat, t: datetime):
        """(u, v) in m/s at points and a time; NaN outside the stored area or time range."""
        lon, lat = np.asarray(lon, "f8"), np.asarray(lat, "f8")
        nan = np.full(lon.shape, np.nan)
        fhx = (t - self.run.cycle).total_seconds() / 3600
        if not self.hours or fhx < self.hours[0] or fhx > self.hours[-1]:
            return nan, nan
        k = min(max(bisect_right(self.hours, fhx), 1), len(self.hours) - 1)
        lo, hi = self.hours[k - 1], self.hours[k]
        a, b = self._load(lo), self._load(hi)
        if a is None or b is None:
            return nan, nan
        w = (fhx - lo) / (hi - lo)
        ok = np.isfinite(lon) & np.isfinite(lat)
        px, py = self.proj(np.where(ok, lon, 0.0), np.where(ok, lat, 0.0)) if self.proj else (lon, lat)
        i, j = (np.asarray(px) - self.x0) / self.dx, (np.asarray(py) - self.y0) / self.dy
        ok &= (i >= 0) & (i <= self.nx - 1) & (j >= 0) & (j <= self.ny - 1)
        co = [np.where(ok, j, 0.0), np.where(ok, i, 0.0)]
        out = []
        for c in (0, 1):
            v = (1 - w) * map_coordinates(a[c], co, order=1, mode="nearest") + w * map_coordinates(b[c], co, order=1, mode="nearest")
            out.append(np.where(ok, v, np.nan))
        return out[0], out[1]


def _move(lon, lat, u, v, dt):
    lat2 = lat + np.rad2deg(v * dt / R_EARTH)
    lon2 = lon + np.rad2deg(u * dt / (R_EARTH * np.cos(np.deg2rad(lat))))
    return lon2, lat2


def integrate(w: Winds, lon0, lat0, t0: datetime, hours: float, dt_min: int = DT_MIN):
    """Paths from the given points, forward for positive ``hours`` and backward for negative.

    Returns (lon, lat) shaped (steps + 1, points). A path is NaN from the step where it leaves the data."""
    n = int(round(abs(hours) * 60 / dt_min))
    dt = 60.0 * dt_min * (1 if hours >= 0 else -1)
    lon = np.full((n + 1, len(lon0)), np.nan)
    lat = np.full((n + 1, len(lon0)), np.nan)
    lon[0], lat[0] = lon0, lat0
    t = t0
    for k in range(n):
        u1, v1 = w.at(lon[k], lat[k], t)
        lo_p, la_p = _move(lon[k], lat[k], u1, v1, dt)
        t = t + timedelta(seconds=dt)
        u2, v2 = w.at(lo_p, la_p, t)
        lon[k + 1], lat[k + 1] = _move(lon[k], lat[k], 0.5 * (u1 + u2), 0.5 * (v1 + v2), dt)
    return lon, lat


def _dist_km(lon1, lat1, lon2, lat2):
    p1, p2, dl = np.deg2rad(lat1), np.deg2rad(lat2), np.deg2rad(lon2 - lon1)
    a = np.sin((p2 - p1) / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 2 * R_EARTH / 1000 * np.arcsin(np.sqrt(a))


def _bearing(lon1, lat1, lon2, lat2):
    p1, p2, dl = np.deg2rad(lat1), np.deg2rad(lat2), np.deg2rad(lon2 - lon1)
    b = np.arctan2(np.sin(dl) * np.cos(p2), np.cos(p1) * np.sin(p2) - np.sin(p1) * np.cos(p2) * np.cos(dl))
    return float(np.rad2deg(b) % 360)


def describe(lon, lat, hours: float, dt_min: int = DT_MIN) -> dict:
    """Numbers for one path: straight-line distance, direction of the far end as seen from the
    target, hours covered, and whether it left the stored map."""
    good = np.where(np.isfinite(lon))[0]
    k = int(good[-1])
    done = k * dt_min / 60
    seg = _dist_km(lon[:k], lat[:k], lon[1:k + 1], lat[1:k + 1]) if k else np.zeros(0)
    km = float(_dist_km(lon[0], lat[0], lon[k], lat[k]))
    return {"km": round(km), "path_km": round(float(seg.sum())), "hours": round(done, 1),
            "dir": COMPASS[int((_bearing(lon[0], lat[0], lon[k], lat[k]) + 11.25) // 22.5) % 16] if km >= 15 else "calm",
            "speed_ms": round(float(seg.sum()) * 1000 / (done * 3600), 1) if done else None,
            "end": [round(float(lon[k]), 2), round(float(lat[k]), 2)], "left_map": bool(done < abs(hours) - 1e-6)}


def box_grid(box) -> tuple:
    """Start points spread evenly over a box (west, east, south, north): the cell centres of an
    nx by ny grid, so every point stands for the same share of the box. Returns (lon, lat, nx, ny)."""
    w, e, s, n = box
    wide = (e - w) * 111.2 * np.cos(np.deg2rad((s + n) / 2))
    high = (n - s) * 111.2
    nx = int(np.clip(round(wide / GRID_KM), GRID_MIN, GRID_MAX))
    ny = int(np.clip(round(high / GRID_KM), GRID_MIN, GRID_MAX))
    lon, lat = np.meshgrid(w + (np.arange(nx) + 0.5) * (e - w) / nx, s + (np.arange(ny) + 0.5) * (n - s) / ny)
    return lon.ravel(), lat.ravel(), nx, ny


def bundle(lon, lat, hours: float, box, dt_min: int = DT_MIN) -> dict:
    """Numbers for all the paths of one box. ``lon`` and ``lat`` are shaped (steps + 1, points).

    Distances and directions are those of the far end of each path as seen from its own start
    point. ``sectors`` counts the paths by the eight compass directions of their far ends, most
    common first, because one box can hold two flows (a wind shift across it); paths that moved
    less than 15 km count as ``calm``. ``inside`` counts the paths whose far end still lies in
    the box: for arriving air that is air which was already over the box at the start, for
    leaving air it is air that has not left."""
    recs = [describe(lon[:, p], lat[:, p], hours, dt_min) for p in range(lon.shape[1])]
    km = np.array([r["km"] for r in recs], float)
    last = [int(np.where(np.isfinite(lon[:, p]))[0][-1]) for p in range(lon.shape[1])]
    ends = np.array([[lon[k, p], lat[k, p]] for p, k in enumerate(last)], float)     # not rounded
    w, e, s, n = box
    count: dict[str, int] = {}
    for p in np.where(km >= 15)[0]:
        d = COMPASS8[int((_bearing(lon[0, p], lat[0, p], ends[p, 0], ends[p, 1]) + 22.5) // 45) % 8]
        count[d] = count.get(d, 0) + 1
    sectors = sorted(count.items(), key=lambda kv: (-kv[1], COMPASS8.index(kv[0])))
    return {"n": len(recs), "km_min": int(km.min()), "km_med": int(round(float(np.median(km)))), "km_max": int(km.max()),
            "sectors": [[d, c] for d, c in sectors], "calm": int((km < 15).sum()),
            "inside": int(((ends[:, 0] >= w) & (ends[:, 0] <= e) & (ends[:, 1] >= s) & (ends[:, 1] <= n)).sum()),
            "left_map": int(sum(r["left_map"] for r in recs))}


# -------------------------------------------------------------------- figure
def _draw(ax, lon, lat, color, lw, ls, arrow: bool, zorder=10):
    step = int(DOT_HOURS * 60 / DT_MIN)
    for p in range(lon.shape[1]):
        x, y = lon[:, p], lat[:, p]
        ok = np.isfinite(x)
        if ok.sum() < 2:
            continue
        ax.plot(x[ok], y[ok], transform=M.PC, color=color, lw=lw, ls=ls, zorder=zorder, path_effects=_HALO,
                solid_capstyle="round", dash_capstyle="round")
        dots = [k for k in range(step, len(x), step) if ok[k]]
        ax.scatter(x[dots], y[dots], s=(1.6 + lw * 2.0) ** 2, c=color, edgecolors="white", linewidths=0.5,
                   transform=M.PC, zorder=zorder + 1)
        if arrow:
            k = int(np.where(ok)[0][-1])
            j = max(k - 6, 0)
            ax.annotate("", xy=(x[k], y[k]), xytext=(x[j], y[j]), xycoords=M.PC._as_mpl_transform(ax),
                        textcoords=M.PC._as_mpl_transform(ax), zorder=zorder + 2,
                        annotation_clip=True,
                        arrowprops=dict(arrowstyle="-|>", color=color, lw=0, mutation_scale=7 + 2 * lw, shrinkA=0, shrinkB=0))


def figure(dom: Domain, sets: list, arrive: datetime, release: datetime, out: Path) -> Path:
    """``sets``: (series id, label, colour, width, dashes, back (lon, lat), forward (lon, lat))."""
    L = M.Layout(dom, 2, width=8.4, key_h=0.7)
    heads = [("Where the air over each target comes from", f"{BACK_HOURS} hours back from {fmt_local(dom, arrive)}"),
             ("Where air leaving each target goes", f"{FWD_HOURS} hours on from {fmt_local(dom, release)}")]
    for k, ax in enumerate(L.axes):
        M.base(ax, dom, labels=(k == 0), lw=0.8)
        for sid, label, color, lw, ls, back, fwd in sets:
            lon, lat = back if k == 0 else fwd
            _draw(ax, lon, lat, color, lw, ls, arrow=(k == 1))
        for t in dom.targets:                                   # the release point
            ax.plot(*t.center, marker="o", ms=5.5, mfc="white", mec=S.INK, mew=1.3, transform=M.PC, zorder=14)
        M.tag(ax, heads[k][0], heads[k][1])
    kx = L.fig.add_axes(L._rect(0.012, 0.976, 0.28, 0.36))
    kx.set_axis_off()
    kx.set_xlim(0, 0.976 * L.width)
    kx.set_ylim(0, 0.36)
    xx = 0.0
    for sid, label, color, lw, ls, back, fwd in sets:
        kx.plot([xx, xx + 0.42], [0.18, 0.18], color=color, lw=lw, ls=ls, solid_capstyle="round", dash_capstyle="round")
        kx.text(xx + 0.5, 0.18, label, fontsize=8.5, va="center", color=S.INK)
        xx += 0.5 + 0.06 * len(label) + 0.3
    L.note(f"A dot every {DOT_HOURS} hours. Paths start at the centre of each box and follow one wind level, with no vertical "
           "motion or spreading. Not HYSPLIT.", y_in=0.06)
    return M.save(L.fig, out)


def _draw_bundle(ax, lon, lat, color, arrow: bool, zorder=10):
    """Thin paths of one box, a small dot every DOT_HOURS, and an arrowhead (leaving) or an end dot (arriving)."""
    step = int(DOT_HOURS * 60 / DT_MIN)
    tr = M.PC._as_mpl_transform(ax)
    for p in range(lon.shape[1]):
        x, y = lon[:, p], lat[:, p]
        ok = np.isfinite(x)
        if ok.sum() < 2:
            continue
        ax.plot(x[ok], y[ok], transform=M.PC, color=color, lw=1.05, alpha=0.9, zorder=zorder, solid_capstyle="round")
        k = int(np.where(ok)[0][-1])
        dots = [i for i in range(step, k, step) if ok[i]]
        ax.scatter(x[dots], y[dots], s=5.5, c=color, edgecolors="white", linewidths=0.3, transform=M.PC, zorder=zorder + 1)
        if arrow:
            j = max(k - 6, 0)
            ax.annotate("", xy=(x[k], y[k]), xytext=(x[j], y[j]), xycoords=tr, textcoords=tr, zorder=zorder + 2,
                        annotation_clip=True,
                        arrowprops=dict(arrowstyle="-|>", color=color, lw=0, mutation_scale=7.5, shrinkA=0, shrinkB=0))
        else:
            ax.scatter([x[k]], [y[k]], s=13, c=color, edgecolors="white", linewidths=0.5, transform=M.PC, zorder=zorder + 2)
    ax.scatter(lon[0], lat[0], s=7, c="white", edgecolors=S.INK, linewidths=0.6, transform=M.PC, zorder=zorder + 3)


def grid_figure(dom: Domain, label: str, bundles: dict, arrive: datetime, release: datetime, out: Path) -> Path:
    """``bundles``: target key -> (back (lon, lat), forward (lon, lat)), all from one wind source ``label``."""
    L = M.Layout(dom, 2, width=8.4, key_h=0.7)
    heads = [("Where the air across each box comes from", f"{BACK_HOURS} hours back from {fmt_local(dom, arrive)}"),
             ("Where the air in each box goes", f"{FWD_HOURS} hours on from {fmt_local(dom, release)}")]
    for k, ax in enumerate(L.axes):
        M.base(ax, dom, labels=False, lw=0.8)
        for t in dom.targets:
            if t.key in bundles:
                lon, lat = bundles[t.key][k]
                _draw_bundle(ax, lon, lat, BUNDLE_COLORS[BUNDLE_OF.get(t.key, 0)], arrow=(k == 1))
            # the name sits above the box and on top of the paths, which would cover a label inside it
            ax.annotate(t.key, (t.box[0], t.box[3]), xycoords=M.PC._as_mpl_transform(ax), xytext=(0, 2.5),
                        textcoords="offset points", ha="left", va="bottom", fontsize=8.5, fontweight="bold",
                        color=S.INK, zorder=20, path_effects=_HALO)
        M.tag(ax, heads[k][0], heads[k][1])
    kx = L.fig.add_axes(L._rect(0.012, 0.976, 0.28, 0.36))
    kx.set_axis_off()
    kx.set_xlim(0, 0.976 * L.width)
    kx.set_ylim(0, 0.36)
    kx.scatter([0.07], [0.18], s=16, c="white", edgecolors=S.INK, linewidths=0.8)
    kx.text(0.2, 0.18, "start points, spread evenly over each box", fontsize=8.5, va="center", color=S.INK)
    x0 = 3.25
    for i, c in enumerate(BUNDLE_COLORS):
        kx.plot([x0 + i * 0.2, x0 + i * 0.2 + 0.15], [0.18, 0.18], color=c, lw=1.8, solid_capstyle="round")
    kx.text(x0 + 0.72, 0.18, f"paths, all from the {label}", fontsize=8.5, va="center", color=S.INK)
    L.note(f"A dot every {DOT_HOURS} hours. A colour only tells neighbouring boxes apart. One wind level, no vertical motion "
           "or spreading. Not HYSPLIT.", y_in=0.06)
    return M.save(L.fig, out)


def _render(job) -> str:
    """Draw one grid frame in a worker process. ``job``: (domain key, wind label, bundles, time, path)."""
    key, label, bundles, when, out = job
    S.setup()
    return str(grid_figure(DOMAINS[key], label, bundles, when, when, Path(out)))


def render_frames(jobs: list, workers: int | None = None) -> None:
    """Draw the grid frames, several at a time: there are seven a day for every region."""
    workers = workers or max(1, min(4, os.cpu_count() or 1))
    if workers == 1 or len(jobs) < 3:
        for j in jobs:
            _render(j)
        return
    with ProcessPoolExecutor(max_workers=workers) as pool:
        list(pool.map(_render, jobs))


# ---------------------------------------------------------------------- main
def build(cycle: datetime, out: Path, days=(1, 2, 3, 4, 5)) -> dict:
    S.setup()
    brief_file = out / "brief.json"
    brief = json.loads(brief_file.read_text())
    man = json.loads((fetch.DATA / f"manifest_{cycle:%Y%m%d%H}.json").read_text()) if (
        fetch.DATA / f"manifest_{cycle:%Y%m%d%H}.json").exists() else {"models": {}}
    block = {"back_hours": BACK_HOURS, "fwd_hours": FWD_HOURS, "domains": {}}
    hours = list(range(FLIGHT_WINDOW[0], FLIGHT_WINDOW[1] + 1))          # local hours of the flight window
    jobs = []
    for dom in BRIEF_DOMAINS:
        info = brief["domains"][dom.key]
        info["figures"] = [f for f in info["figures"] if not f["id"].startswith(("traj_", "trajgrid_"))]
        for old in (out / dom.key).glob("trajgrid_d*.png"):
            old.unlink()
        grids = {t.key: box_grid(t.box) for t in dom.targets}
        winds = {}
        for sid, model, level, lw, ls in SERIES:
            c = man.get("models", {}).get(model, {}).get("cycle")
            mc = datetime.strptime(c, "%Y-%m-%d %HZ").replace(tzinfo=UTC) if c else cycle
            try:
                winds[sid] = Winds(Run(model, mc, dom), level)
            except (FileNotFoundError, ValueError) as e:
                print(f"traj {dom.key}: {sid} not used ({e})")
        lon0 = np.array([t.center[0] for t in dom.targets])
        lat0 = np.array([t.center[1] for t in dom.targets])
        recs = {}
        for day in days:
            if day > len(info["days"]):
                continue
            label = info["days"][day - 1]["label"]
            date = day_date(cycle, dom, day)
            times = [local_to_utc(dom, date, h) for h in hours]
            arrive = local_to_utc(dom, date, (FLIGHT_WINDOW[0] + FLIGHT_WINDOW[1]) // 2)
            release = local_to_utc(dom, date, FLIGHT_WINDOW[0])
            use = [s for s in SERIES if s[0] in winds
                   and winds[s[0]].covers(arrive - timedelta(hours=BACK_HOURS), release + timedelta(hours=FWD_HOURS))]
            if any(s[1] == "hrrr" for s in use):                # keep to the 3 km models while both are there
                use = [s for s in use if s[1] != "gfs"]
            if not use:
                continue
            sets, rec = [], {"label": label, "arrive": fmt_local(dom, arrive), "release": fmt_local(dom, release),
                             "series": [], "targets": {t.key: {"back": {}, "fwd": {}} for t in dom.targets}}
            for sid, model, level, lw, ls in use:
                w = winds[sid]
                back = integrate(w, lon0, lat0, arrive, -BACK_HOURS)
                fwd = integrate(w, lon0, lat0, release, FWD_HOURS)
                w.forget()
                sets.append((sid, w.label, S.SERIES[model], lw, ls, back, fwd))
                rec["series"].append({"id": sid, "label": w.label, "run": w.run.init_label()})
                for p, t in enumerate(dom.targets):
                    rec["targets"][t.key]["back"][sid] = describe(back[0][:, p], back[1][:, p], -BACK_HOURS)
                    rec["targets"][t.key]["fwd"][sid] = describe(fwd[0][:, p], fwd[1][:, p], FWD_HOURS)
            p = figure(dom, sets, arrive, release, out / dom.key / f"traj_d{day}.png")
            info["figures"].append({
                "id": f"traj_d{day}", "group": "Chemistry", "title": f"Air paths to and from the targets, {label}",
                "source": "Computed here from " + " and ".join(sorted({winds[s[0]].run.init_label() for s in use})) + " winds",
                "note": "A first look at transport, not a HYSPLIT or STILT run.", "file": f"{dom.key}/{p.name}"})
            # the grid over each whole box, once for every hour of the flight window, with the first wind
            # source that covers all of those hours (failing that, the one of the centre paths and the hours it covers)
            first, last = times[0] - timedelta(hours=BACK_HOURS), times[-1] + timedelta(hours=FWD_HOURS)
            sid = next((s[0] for s in SERIES if s[0] in winds and winds[s[0]].covers(first, last)), use[0][0])
            w = winds[sid]
            glon = np.concatenate([grids[t.key][0] for t in dom.targets])
            glat = np.concatenate([grids[t.key][1] for t in dom.targets])
            cut = np.cumsum([0] + [len(grids[t.key][0]) for t in dom.targets])
            rec["grid"] = {"series": {"id": sid, "label": w.label, "run": w.run.init_label()}, "hours": []}
            for hour, when in zip(hours, times):
                if not w.covers(when - timedelta(hours=BACK_HOURS), when + timedelta(hours=FWD_HOURS)):
                    continue
                back = integrate(w, glon, glat, when, -BACK_HOURS)
                fwd = integrate(w, glon, glat, when, FWD_HOURS)
                bundles, numbers = {}, {}
                for n, t in enumerate(dom.targets):
                    a, b = cut[n], cut[n + 1]
                    bundles[t.key] = ((back[0][:, a:b], back[1][:, a:b]), (fwd[0][:, a:b], fwd[1][:, a:b]))
                    numbers[t.key] = {"nx": grids[t.key][2], "ny": grids[t.key][3],
                                      "back": bundle(back[0][:, a:b], back[1][:, a:b], -BACK_HOURS, t.box),
                                      "fwd": bundle(fwd[0][:, a:b], fwd[1][:, a:b], FWD_HOURS, t.box)}
                fid = f"trajgrid_d{day}_h{hour:02d}"
                jobs.append((dom.key, w.label, bundles, when, str(out / dom.key / f"{fid}.png")))
                clock = fmt_local(dom, when, with_day=False)
                info["figures"].append({
                    "id": fid, "group": "Air paths by hour", "title": f"Air paths across each whole box, {label}, {clock}",
                    "source": f"Computed here from {w.run.init_label()} winds ({w.level_name})",
                    "note": "A first look at transport, not a HYSPLIT or STILT run.", "file": f"{dom.key}/{fid}.png"})
                rec["grid"]["hours"].append({"h": hour, "clock": clock, "time": fmt_local(dom, when), "fig": fid, "targets": numbers})
            w.forget()
            if rec["grid"]["hours"]:
                # the hour nearest the middle of the window stands for the day (the decks use it)
                mid = min(range(len(rec["grid"]["hours"])), key=lambda k: abs(rec["grid"]["hours"][k]["h"] - hours[len(hours) // 2]))
                m = rec["grid"]["hours"][mid]
                rec["grid"].update(mid=mid, time=m["time"], targets=m["targets"])
                info["figures"].append({
                    "id": f"trajgrid_d{day}", "group": "Chemistry", "title": f"Air paths across each whole box, {label}",
                    "source": f"Computed here from {w.run.init_label()} winds ({w.level_name})",
                    "note": "A first look at transport, not a HYSPLIT or STILT run.", "file": f"{dom.key}/{m['fig']}.png"})
            else:
                del rec["grid"]
            recs[str(day)] = rec
        block["domains"][dom.key] = {"days": recs}
        print(f"traj {dom.key}: days {', '.join(recs) or 'none'}", flush=True)
    render_frames(jobs)
    print(f"traj: {len(jobs)} hourly grid maps drawn", flush=True)
    brief["traj"] = block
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
