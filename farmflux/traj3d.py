"""Air paths with height: where the air over a target comes from and goes, and how high it travels.

    python -m farmflux.traj3d 2026121512 out/2026121512

This is not HYSPLIT or STILT. Each path follows the GFS wind in three dimensions: the horizontal
wind and the model's own vertical motion (omega, in Pa/s) on 17 pressure levels from 1000 to
300 hPa, every 3 hours at 0.25 degree. A path starts at a chosen height above the ground over
the centre of a target box, in the middle of the flight window, and is followed 12 hours back
and 8 hours on. There is no mixing and no spreading: in a daytime boundary layer real air is
stirred through the whole layer, so a single path stands for the mean flow at its height only.

Method. The position is (longitude, latitude, pressure), so the vertical step is simply
dp/dt = omega. Winds are linear in time between the 3-hourly fields, bilinear in the horizontal
and linear in log pressure between levels, and the step is the same two-stage (Heun) 5 minutes
as the flat paths. Pressure levels that lie under the ground are never used: between the
surface and the first level above it, a path blends that level with the 10 m wind, and with the
pressure change an air parcel would feel sliding along the ground at the 10 m wind (so low air
follows the terrain up and down). A path is kept at least 1 hPa (about 8 m) above the ground and
ends where it leaves the stored area, the stored hours, or rises above 300 hPa.

Heights are metres above the ground under the path, from the model's geopotential heights.
"""
from __future__ import annotations

import json
import os
import sys
import time
from bisect import bisect_right
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
from scipy.ndimage import map_coordinates

from . import fetch
from .config import BRIEF_DOMAINS, FLIGHT_WINDOW, UTC, Domain, day_date, fmt_local, local_to_utc
from .sources import MODELS

LEVELS_HPA = (1000, 975, 950, 925, 900, 850, 800, 750, 700, 650, 600, 550, 500, 450, 400, 350, 300)
AREA = (-140.0, -68.0, 16.0, 60.0)      # west, east, south, north of the stored crop: room for 12 hours of travel
STEP_H = 3                              # hours between the wind fields used
START_M = (100, 500, 1500)              # start heights, metres above the ground
BACK_HOURS, FWD_HOURS, DT_MIN, DOT_HOURS = 12, 8, 5, 3
P_MIN = 100.0                           # Pa a path is kept above the ground (about 8 m)
GAP = 200.0                             # Pa: a level this close to the surface counts as under it
R_EARTH = 6371229.0
HEIGHT_COLORS = ("#257de0", "#f47230", "#00b894")      # one per start height, low to high
PBL_FILL = "#e4e8ee"


# ---------------------------------------------------------------------- download
def patterns() -> dict:
    p = {}
    for lev in LEVELS_HPA:
        p[f"u{lev}"] = [f":UGRD:{lev} mb:"]
        p[f"v{lev}"] = [f":VGRD:{lev} mb:"]
        p[f"w{lev}"] = [f":VVEL:{lev} mb:"]
        p[f"z{lev}"] = [f":HGT:{lev} mb:"]
    p.update(ps=[":PRES:surface:"], ter=[":HGT:surface:"], u10=[":UGRD:10 m above ground:"],
             v10=[":VGRD:10 m above ground:"], hpbl=[":HPBL:surface:"])
    return p


def hour_path(cycle: datetime, fh: int) -> Path:
    return fetch.DATA / "gfs3d" / f"{cycle:%Y%m%d%H}" / f"f{fh:03d}.npz"


def crop(lat1d, lon1d, area=AREA):
    """Row and column slices of the global grid for ``area``, and whether the rows must be flipped."""
    j = np.where((lat1d >= area[2] - 1e-6) & (lat1d <= area[3] + 1e-6))[0]
    i = np.where((lon1d >= area[0] - 1e-6) & (lon1d <= area[1] + 1e-6))[0]
    if not len(j) or not len(i) or np.any(np.diff(j) != 1) or np.any(np.diff(i) != 1):
        raise ValueError("the stored area is not one block of this grid")
    return slice(j[0], j[-1] + 1), slice(i[0], i[-1] + 1), bool(lat1d[j[0]] > lat1d[j[-1]])


def fetch_hour(cycle: datetime, fh: int) -> str:
    """Download one forecast hour of GFS pressure-level winds, cut it to AREA and save it."""
    f = hour_path(cycle, fh)
    if f.exists():
        return f"gfs3d f{fh:03d} cached"
    model = MODELS["gfs"]
    pats = patterns()
    try:
        rng = fetch.message_ranges(model, cycle, fh, pats)
    except FileNotFoundError:
        return f"gfs3d f{fh:03d} MISSING"
    need = [k for k in pats if k not in rng and k != "hpbl"]
    if need:
        return f"gfs3d f{fh:03d} ERROR not in the file: {','.join(need[:6])}"
    msgs = fetch.fetch_messages(model.url(cycle, fh), rng, threads=8)
    _, lat, lon = fetch.decode(msgs["ps"], want_latlon=True)
    lat1d, lon1d = lat[:, 0].astype("f8"), lon[0, :].astype("f8")
    js, is_, flip = crop(lat1d, lon1d)

    def cut(name):
        a = fetch.decode(msgs[name])[js, is_]
        return a[::-1] if flip else a

    out = {"lat": lat1d[js][::-1] if flip else lat1d[js], "lon": lon1d[is_], "levels": np.array(LEVELS_HPA, "f4")}
    for k in "uvwz":
        out[k] = np.stack([cut(f"{k}{lev}") for lev in LEVELS_HPA]).astype("f4")
    for k in ("ps", "ter", "u10", "v10"):
        out[k] = cut(k).astype("f4")
    out["hpbl"] = cut("hpbl").astype("f4") if "hpbl" in msgs else np.full(out["ps"].shape, np.nan, "f4")
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.parent / (f.stem + ".tmp.npz")
    np.savez_compressed(tmp, **out)
    os.replace(tmp, f)
    return f"gfs3d f{fh:03d} ok"


def fetch_hours(cycle: datetime, hours, workers: int = 4) -> list[int]:
    """Download the given forecast hours, several at a time. Returns the hours that are on disk afterwards."""
    hours = sorted(set(hours))
    t0 = time.time()
    notes = []
    with ProcessPoolExecutor(workers) as ex:
        futs = {ex.submit(fetch_hour, cycle, fh): fh for fh in hours}
        for f in as_completed(futs):
            try:
                notes.append(f.result())
            except Exception as e:  # noqa: BLE001  one bad hour should not stop the rest
                notes.append(f"gfs3d f{futs[f]:03d} ERROR {type(e).__name__}: {e}")
    bad = sorted(s for s in notes if "ERROR" in s or "MISSING" in s)
    print(f"[gfs3d] {len(hours)} hours in {time.time() - t0:.0f}s; issues: {len(bad)}", flush=True)
    for s in bad[:8]:
        print("   ", s)
    return [fh for fh in hours if hour_path(cycle, fh).exists()]


def read_hour(cycle: datetime, fh: int) -> dict:
    with np.load(hour_path(cycle, fh)) as z:
        return {k: z[k] for k in z.files}


# ---------------------------------------------------------------------- winds
class Fields:
    """The winds of one forecast hour on a regular latitude-longitude grid, levels from high pressure to low."""

    def __init__(self, d: dict):
        self.lat, self.lon = np.asarray(d["lat"], "f8"), np.asarray(d["lon"], "f8")
        self.dlat = (self.lat[-1] - self.lat[0]) / (len(self.lat) - 1)
        self.dlon = (self.lon[-1] - self.lon[0]) / (len(self.lon) - 1)
        self.P = np.asarray(d["levels"], "f8") * 100.0
        if self.dlat <= 0 or self.dlon <= 0 or np.any(np.diff(self.P) >= 0):
            raise ValueError("fields must run south to north, west to east and from high pressure to low")
        self.lnP = np.log(self.P)
        self.idx = np.arange(len(self.P), dtype="f8")
        self.u, self.v, self.w, self.z = (np.nan_to_num(np.asarray(d[k], "f4")) for k in "uvwz")
        self.ps, self.ter, self.u10, self.v10 = (np.nan_to_num(np.asarray(d[k], "f4")) for k in ("ps", "ter", "u10", "v10"))
        self.hpbl = np.asarray(d["hpbl"], "f4") if "hpbl" in d else np.full(self.ps.shape, np.nan, "f4")
        # what "staying on the ground" means in pressure: the change of surface pressure following the 10 m wind
        phi = np.deg2rad(self.lat)
        dps_dphi, dps_dlam = np.gradient(self.ps.astype("f8"), phi, np.deg2rad(self.lon))
        self.ws = (self.u10 * dps_dlam / (R_EARTH * np.cos(phi)[:, None]) + self.v10 * dps_dphi / R_EARTH).astype("f4")

    def sample(self, lon, lat, p) -> dict:
        """u, v (m/s), w (Pa/s), z (m above sea level) and more at points; NaN outside the grid or above the top."""
        lon, lat, p = (np.asarray(a, "f8") for a in (lon, lat, p))
        j, i = (lat - self.lat[0]) / self.dlat, (lon - self.lon[0]) / self.dlon
        ok = np.isfinite(j) & np.isfinite(i) & np.isfinite(p)
        ok &= (j >= 0) & (j <= len(self.lat) - 1) & (i >= 0) & (i <= len(self.lon) - 1)
        co = [np.where(ok, j, 0.0), np.where(ok, i, 0.0)]

        def flat(a):
            return map_coordinates(a, co, order=1, mode="nearest")

        ps, ter = flat(self.ps).astype("f8"), flat(self.ter).astype("f8")
        p = np.minimum(np.where(ok, p, ps - P_MIN), ps - P_MIN)       # never under the ground
        ok &= p >= self.P[-1]                                         # and not above the stored top
        p = np.maximum(p, self.P[-1])
        lnp, lnps = np.log(p), np.log(ps)
        # the first level that is clear of the ground under each point, and where the point sits relative to it
        k0 = np.minimum(np.searchsorted(-self.P, -(ps - GAP), side="right"), len(self.P) - 1)
        low = p > self.P[k0]
        s = np.where(low, (lnps - lnp) / (lnps - self.lnP[k0]), 1.0)
        level = np.where(low, k0, np.interp(-lnp, -self.lnP, self.idx))
        co3 = [level, co[0], co[1]]
        out = {}
        for name, surface in (("u", self.u10), ("v", self.v10), ("w", self.ws), ("z", self.ter)):
            a = map_coordinates(getattr(self, name), co3, order=1, mode="nearest")
            out[name] = np.where(ok, np.where(low, (1 - s) * flat(surface) + s * a, a), np.nan)
        out.update(p=np.where(ok, p, np.nan), ps=np.where(ok, ps, np.nan), ter=np.where(ok, ter, np.nan),
                   hpbl=np.where(ok, flat(self.hpbl), np.nan))
        return out


class Winds3D:
    """One model run as a function of place, pressure and time."""

    def __init__(self, cycle: datetime, hours, load=None, label: str = "GFS"):
        self.cycle, self.hours, self.label = cycle, sorted(hours), label
        self._read = load or (lambda fh: read_hour(cycle, fh))
        self._cache: dict[int, Fields] = {}

    def fields(self, fh: int) -> Fields:
        if fh not in self._cache:
            if len(self._cache) >= 6:                       # paths move through time, so old hours can go
                self._cache.pop(next(iter(self._cache)))
            self._cache[fh] = Fields(self._read(fh))
        return self._cache[fh]

    def covers(self, t0: datetime, t1: datetime) -> bool:
        a, b = sorted(((t0 - self.cycle).total_seconds() / 3600, (t1 - self.cycle).total_seconds() / 3600))
        if not self.hours or a < self.hours[0] or b > self.hours[-1]:
            return False
        inside = [h for h in self.hours if a - STEP_H < h < b + STEP_H]
        return all(y - x <= STEP_H for x, y in zip(inside, inside[1:]))

    def at(self, lon, lat, p, t: datetime) -> dict:
        fhx = (t - self.cycle).total_seconds() / 3600
        shape = np.shape(lon)
        if not self.hours or fhx < self.hours[0] - 1e-9 or fhx > self.hours[-1] + 1e-9:
            return {k: np.full(shape, np.nan) for k in ("u", "v", "w", "z", "p", "ps", "ter", "hpbl")}
        k = min(max(bisect_right(self.hours, fhx), 1), len(self.hours) - 1) if len(self.hours) > 1 else 0
        if k == 0:
            return self.fields(self.hours[0]).sample(lon, lat, p)
        lo, hi = self.hours[k - 1], self.hours[k]
        if hi - lo > STEP_H:                                # a missing hour: do not bridge it
            return {k2: np.full(shape, np.nan) for k2 in ("u", "v", "w", "z", "p", "ps", "ter", "hpbl")}
        wt = (fhx - lo) / (hi - lo)
        a, b = self.fields(lo).sample(lon, lat, p), self.fields(hi).sample(lon, lat, p)
        return {name: (1 - wt) * a[name] + wt * b[name] for name in a}


def _move(lon, lat, u, v, dt):
    lat2 = lat + np.rad2deg(v * dt / R_EARTH)
    lon2 = lon + np.rad2deg(u * dt / (R_EARTH * np.cos(np.deg2rad(lat))))
    return lon2, lat2


def integrate3d(w: Winds3D, lon0, lat0, p0, t0: datetime, hours: float, dt_min: int = DT_MIN) -> dict:
    """Paths from the given points, forward for positive ``hours`` and backward for negative.

    Returns arrays shaped (steps + 1, points): lon, lat, p (Pa), agl (m above the ground under the
    path), msl (m above sea level), ter (ground height) and hpbl (the model's boundary-layer depth
    there). A path is NaN from the step where it leaves the data."""
    n = int(round(abs(hours) * 60 / dt_min))
    dt = 60.0 * dt_min * (1 if hours >= 0 else -1)
    names = ("lon", "lat", "p", "agl", "msl", "ter", "hpbl")
    o = {k: np.full((n + 1, len(lon0)), np.nan) for k in names}
    o["lon"][0], o["lat"][0], o["p"][0] = lon0, lat0, p0
    t = t0

    def note(k, a):
        o["p"][k] = a["p"]
        o["msl"][k], o["ter"][k], o["hpbl"][k] = a["z"], a["ter"], a["hpbl"]
        o["agl"][k] = a["z"] - a["ter"]

    for k in range(n):
        a = w.at(o["lon"][k], o["lat"][k], o["p"][k], t)
        note(k, a)
        lo_p, la_p = _move(o["lon"][k], o["lat"][k], a["u"], a["v"], dt)
        t = t + timedelta(seconds=dt)
        b = w.at(lo_p, la_p, o["p"][k] + a["w"] * dt, t)
        o["lon"][k + 1], o["lat"][k + 1] = _move(o["lon"][k], o["lat"][k], 0.5 * (a["u"] + b["u"]), 0.5 * (a["v"] + b["v"]), dt)
        o["p"][k + 1] = o["p"][k] + 0.5 * (a["w"] + b["w"]) * dt
    note(n, w.at(o["lon"][n], o["lat"][n], o["p"][n], t))
    gone = ~np.isfinite(o["agl"])
    for k in names:
        o[k][gone] = np.nan
    return o


def start_pressure(w: Winds3D, lon, lat, t: datetime, height_m) -> np.ndarray:
    """The pressure (Pa) that is ``height_m`` above the ground at each point and time."""
    lon, lat = np.asarray(lon, "f8"), np.asarray(lat, "f8")
    h = np.broadcast_to(np.asarray(height_m, "f8"), lon.shape)
    ps = w.at(lon, lat, np.full(lon.shape, 9.0e4), t)["ps"]
    hi, lo = ps - P_MIN, np.full(lon.shape, 3.0e4)          # pressure bounds: near the ground, near the top
    for _ in range(40):
        mid = 0.5 * (hi + lo)
        a = w.at(lon, lat, mid, t)
        above = (a["z"] - a["ter"]) > h                     # too high: move down, to a higher pressure
        lo = np.where(above, mid, lo)
        hi = np.where(above, hi, mid)
    return 0.5 * (hi + lo)


# ---------------------------------------------------------------------- numbers
COMPASS8 = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


def _dist_km(lon1, lat1, lon2, lat2):
    p1, p2 = np.deg2rad(lat1), np.deg2rad(lat2)
    a = np.sin((p2 - p1) / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(np.deg2rad(lon2 - lon1) / 2) ** 2
    return float(2 * R_EARTH * np.arcsin(np.sqrt(a)) / 1000)


def _bearing(lon1, lat1, lon2, lat2):
    p1, p2, dl = np.deg2rad(lat1), np.deg2rad(lat2), np.deg2rad(lon2 - lon1)
    return float(np.rad2deg(np.arctan2(np.sin(dl) * np.cos(p2), np.cos(p1) * np.sin(p2) - np.sin(p1) * np.cos(p2) * np.cos(dl))) % 360)


def describe(o: dict, col: int, hours: float, dt_min: int = DT_MIN) -> dict:
    """Numbers for one path: its far end, its lowest and highest point, and its time in the boundary layer."""
    lon, lat, agl, pbl = (o[k][:, col] for k in ("lon", "lat", "agl", "hpbl"))
    ok = np.isfinite(lon) & np.isfinite(agl)
    if ok.sum() < 2:
        return {"ok": False}
    k = int(np.where(ok)[0][-1])
    km = _dist_km(lon[0], lat[0], lon[k], lat[k])
    out = {"ok": True, "hours": round(k * dt_min / 60, 1), "complete": bool(k == len(lon) - 1), "km": round(km),
           "start_m": int(round(agl[0] / 10) * 10), "end_m": int(round(agl[k] / 10) * 10),
           "low_m": int(round(np.nanmin(agl[: k + 1]) / 10) * 10), "high_m": int(round(np.nanmax(agl[: k + 1]) / 10) * 10)}
    if km >= 15:
        out["dir"] = COMPASS8[int(((_bearing(lon[0], lat[0], lon[k], lat[k]) + 22.5) % 360) // 45)]
    both = ok & np.isfinite(pbl)
    if both.sum() >= 2:
        out["in_pbl"] = int(round(100 * float(np.mean(agl[both] <= pbl[both]))))
    return out


# ---------------------------------------------------------------------- figure
def _map_paths(ax, o: dict, cols, color, arrow: bool, M, S, halo):
    step = int(DOT_HOURS * 60 / DT_MIN)
    tr = M.PC._as_mpl_transform(ax)
    for c in cols:
        x, y = o["lon"][:, c], o["lat"][:, c]
        ok = np.isfinite(x)
        if ok.sum() < 2:
            continue
        ax.plot(x[ok], y[ok], transform=M.PC, color=color, lw=1.7, zorder=10, path_effects=halo, solid_capstyle="round")
        k = int(np.where(ok)[0][-1])
        dots = [i for i in range(step, k, step) if ok[i]]
        ax.scatter(x[dots], y[dots], s=13, c=color, edgecolors="white", linewidths=0.5, transform=M.PC, zorder=11)
        if arrow:
            j = max(k - 6, 0)
            ax.annotate("", xy=(x[k], y[k]), xytext=(x[j], y[j]), xycoords=tr, textcoords=tr, zorder=12, annotation_clip=True,
                        arrowprops=dict(arrowstyle="-|>", color=color, lw=0, mutation_scale=10, shrinkA=0, shrinkB=0))
        else:
            ax.scatter([x[k]], [y[k]], s=20, c=color, edgecolors="white", linewidths=0.6, transform=M.PC, zorder=12)


def figure(dom: Domain, label: str, back: dict, fwd: dict, when: datetime, out: Path) -> Path:
    """Two maps on top (arriving, leaving) and under them one height-against-time panel for each target.

    ``back`` and ``fwd`` hold one path per target and start height, target by target: column
    ``n * len(START_M) + h`` is target ``n`` at start height ``h``."""
    from matplotlib import patheffects
    from matplotlib.patches import Rectangle

    from . import maps as M, style as S

    halo = [patheffects.withStroke(linewidth=3.0, foreground="white")]
    nt, nh = len(dom.targets), len(START_M)
    per_row = 3
    rows = (nt + per_row - 1) // per_row
    ph, pgap, top, base = 1.42, 0.34, 0.34, 1.0             # inches: panel height, gap between rows, room above and below
    strip = base + rows * ph + (rows - 1) * pgap + top
    L = M.Layout(dom, 2, width=8.4, key_h=strip)
    heads = [("Where the air over each target comes from", f"{BACK_HOURS} hours back from {fmt_local(dom, when)}"),
             ("Where that air goes", f"{FWD_HOURS} hours on from {fmt_local(dom, when)}")]
    for k, ax in enumerate(L.axes):
        M.base(ax, dom, labels=False, lw=0.8)
        o = back if k == 0 else fwd
        for h in range(nh):
            _map_paths(ax, o, [n * nh + h for n in range(nt)], HEIGHT_COLORS[h], k == 1, M, S, halo)
        for t in dom.targets:
            ax.plot(*t.center, marker="o", ms=5.5, mfc="white", mec=S.INK, mew=1.3, transform=M.PC, zorder=14)
            # the name sits above the box and on top of the paths, which would cover a label inside it
            ax.annotate(t.key, (t.box[0], t.box[3]), xycoords=M.PC._as_mpl_transform(ax), xytext=(0, 2.5),
                        textcoords="offset points", ha="left", va="bottom", fontsize=8.5, fontweight="bold",
                        color=S.INK, zorder=20, path_effects=halo)
        M.tag(ax, heads[k][0], heads[k][1])

    # height against time, one panel a target, all on the same axes
    tb = -np.arange(back["agl"].shape[0]) * DT_MIN / 60.0
    tf = np.arange(fwd["agl"].shape[0]) * DT_MIN / 60.0
    peak = np.nanmax([np.nanmax(back["agl"]) if np.isfinite(back["agl"]).any() else 0,
                      np.nanmax(fwd["agl"]) if np.isfinite(fwd["agl"]).any() else 0, max(START_M)])
    ymax = max(2000.0, 500.0 * np.ceil((peak * 1.08) / 500.0))
    left, right, gap = 0.062, 0.94, 0.022
    pw = (right - left - gap * (per_row - 1)) / per_row
    ticks = [-12, -6, 0, 6]
    for n, t in enumerate(dom.targets):
        r, c = divmod(n, per_row)
        y_in = base + (rows - 1 - r) * (ph + pgap)
        ax = L.fig.add_axes(L._rect(left + c * (pw + gap), pw, y_in, ph))
        low = n * nh                                         # the lowest path: the boundary layer is drawn under it
        for o, tt in ((back, tb), (fwd, tf)):
            pbl = o["hpbl"][:, low]
            okp = np.isfinite(pbl)
            if okp.sum() > 1:
                ax.fill_between(tt[okp], 0, pbl[okp], color=PBL_FILL, lw=0, zorder=1)
        ax.axvline(0, color=S.BORDER, lw=0.8, zorder=2)
        for h in range(nh):
            for o, tt in ((back, tb), (fwd, tf)):
                z = o["agl"][:, low + h]
                ok = np.isfinite(z)
                ax.plot(tt[ok], z[ok], color=HEIGHT_COLORS[h], lw=1.7, zorder=4 + h, solid_capstyle="round",
                        path_effects=[patheffects.withStroke(linewidth=2.8, foreground="white")])
            z0 = back["agl"][0, low + h]
            if np.isfinite(z0):
                ax.plot([0], [z0], marker="o", ms=4.2, mfc="white", mec=S.INK, mew=1.0, zorder=9)
        ax.set_xlim(-BACK_HOURS, FWD_HOURS)
        ax.set_ylim(0, ymax)
        ax.set_xticks(ticks)
        ax.set_xticklabels([fmt_local(dom, when + timedelta(hours=x), with_day=False).replace(dom_tz_name(dom, when), "").strip()
                            for x in ticks] if r == rows - 1 or n + per_row >= nt else [])
        ax.set_yticks(np.arange(0, ymax + 1, 1000 if ymax <= 5000 else 2000))
        if c != 0:
            ax.set_yticklabels([])
        ax.tick_params(labelsize=7.5, length=2.5, color=S.RULE, pad=2)
        ax.grid(True, axis="y", color=S.RULE, lw=0.6)
        ax.grid(False, axis="x")
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        for side in ("left", "bottom"):
            ax.spines[side].set_color(S.BORDER)
            ax.spines[side].set_linewidth(0.7)
        ax.text(0.015, 0.97, f"{t.key}", transform=ax.transAxes, fontsize=8.5, fontweight="bold", color=S.INK, va="top", zorder=12,
                path_effects=[patheffects.withStroke(linewidth=2.4, foreground="white")])
        ax.text(0.015 + 0.028 * (len(t.key) + 1.2), 0.965, t.name, transform=ax.transAxes, fontsize=7.8, color=S.INK2, va="top",
                zorder=12, path_effects=[patheffects.withStroke(linewidth=2.4, foreground="white")])
        if c == 0:
            ax.set_ylabel("m above ground", fontsize=7.8, color=S.INK2, labelpad=3)
        if c == per_row - 1 or n == nt - 1:
            sec = ax.secondary_yaxis("right", functions=(lambda m: m / 304.8, lambda k: k * 304.8))
            sec.set_yticks(np.arange(0, ymax / 304.8 + 0.1, 3 if ymax <= 5000 else 6))
            sec.tick_params(labelsize=7.5, length=2.5, color=S.RULE, pad=2)
            sec.spines["right"].set_visible(False)
            sec.set_ylabel("thousand ft", fontsize=7.8, color=S.INK2, labelpad=3)

    kx = L.fig.add_axes(L._rect(0.012, 0.976, 0.3, 0.36))
    kx.set_axis_off()
    wide = 0.976 * L.width
    kx.set_xlim(0, wide)                                     # inches
    kx.set_ylim(0, 0.36)
    renderer = L.fig.canvas.get_renderer()

    def words(x, text):
        t = kx.text(x, 0.18, text, fontsize=8.5, va="center", color=S.INK)
        return t, x + t.get_window_extent(renderer).width / L.fig.dpi

    _, xx = words(0.0, "start height above ground")
    xx += 0.22
    for h, m in enumerate(START_M):
        kx.plot([xx, xx + 0.3], [0.18, 0.18], color=HEIGHT_COLORS[h], lw=2.0, solid_capstyle="round")
        _, xx = words(xx + 0.37, f"{m:,} m")
        xx += 0.24
    kx.add_patch(Rectangle((xx + 0.04, 0.11), 0.28, 0.14, fc=PBL_FILL, ec="#aab2bd", lw=0.5))
    t, end = words(xx + 0.4, f"model boundary layer under the {START_M[0]} m path")
    if end > wide:                                           # too long for this figure: say less here, the note says the rest
        t.set_text("model boundary layer")
    L.note(f"{label} winds and vertical motion on pressure levels, every {STEP_H} hours. A dot every {DOT_HOURS} hours on the "
           "maps. No mixing or spreading. Not HYSPLIT.", y_in=0.06)
    return M.save(L.fig, out)


def dom_tz_name(dom: Domain, when: datetime) -> str:
    """The time-zone letters that ``fmt_local`` writes after a clock time, such as CST."""
    from zoneinfo import ZoneInfo

    return when.astimezone(ZoneInfo(dom.tz)).strftime("%Z")


# ---------------------------------------------------------------------- main
def wanted_hours(cycle: datetime, gfs_cycle: datetime, days) -> list[int]:
    """The GFS forecast hours that hold every path of every region and day."""
    need = set()
    mid = (FLIGHT_WINDOW[0] + FLIGHT_WINDOW[1]) // 2
    for dom in BRIEF_DOMAINS:
        for day in days:
            when = local_to_utc(dom, day_date(cycle, dom, day), mid)
            a = (when - timedelta(hours=BACK_HOURS) - gfs_cycle).total_seconds() / 3600
            b = (when + timedelta(hours=FWD_HOURS) - gfs_cycle).total_seconds() / 3600
            lo, hi = int(np.floor(a / STEP_H) * STEP_H), int(np.ceil(b / STEP_H) * STEP_H)
            need.update(h for h in range(max(lo, 0), hi + 1, STEP_H))
    return sorted(need)


def build(cycle: datetime, out: Path, days=(1, 2, 3, 4, 5)) -> dict | None:
    from . import style as S

    S.setup()
    brief_file = out / "brief.json"
    brief = json.loads(brief_file.read_text())
    mf = fetch.DATA / f"manifest_{cycle:%Y%m%d%H}.json"
    man = json.loads(mf.read_text()) if mf.exists() else {"models": {}}
    c = man.get("models", {}).get("gfs", {}).get("cycle")
    gfs_cycle = datetime.strptime(c, "%Y-%m-%d %HZ").replace(tzinfo=UTC) if c else cycle
    for dom in BRIEF_DOMAINS:
        info = brief["domains"][dom.key]
        info["figures"] = [f for f in info["figures"] if not f["id"].startswith("traj3d_")]
    brief.pop("traj3d", None)
    have = fetch_hours(gfs_cycle, wanted_hours(cycle, gfs_cycle, days))
    if len(have) < 2:
        print("traj3d: no GFS pressure-level winds, so the paths with height are left out")
        brief_file.write_text(json.dumps(brief, indent=1))
        return None
    w = Winds3D(gfs_cycle, have)
    run = f"GFS {gfs_cycle:%HZ %a %-d %b}"
    block = {"start_m": list(START_M), "back_hours": BACK_HOURS, "fwd_hours": FWD_HOURS, "run": run, "domains": {}}
    mid = (FLIGHT_WINDOW[0] + FLIGHT_WINDOW[1]) // 2
    nh = len(START_M)
    for dom in BRIEF_DOMAINS:
        info = brief["domains"][dom.key]
        lon0 = np.repeat([t.center[0] for t in dom.targets], nh)
        lat0 = np.repeat([t.center[1] for t in dom.targets], nh)
        h0 = np.tile(np.array(START_M, "f8"), len(dom.targets))
        recs = {}
        for day in days:
            if day > len(info["days"]):
                continue
            label = info["days"][day - 1]["label"]
            when = local_to_utc(dom, day_date(cycle, dom, day), mid)
            if not w.covers(when - timedelta(hours=BACK_HOURS), when + timedelta(hours=FWD_HOURS)):
                continue
            p0 = start_pressure(w, lon0, lat0, when, h0)
            back = integrate3d(w, lon0, lat0, p0, when, -BACK_HOURS)
            fwd = integrate3d(w, lon0, lat0, p0, when, FWD_HOURS)
            fid = f"traj3d_d{day}"
            figure(dom, "GFS", back, fwd, when, out / dom.key / f"{fid}.png")
            info["figures"].append({
                "id": fid, "group": "Chemistry", "title": f"Air paths with height, {label}",
                "source": f"Computed here from {run} winds, vertical motion and heights on pressure levels",
                "note": "A first look at transport, not a HYSPLIT or STILT run.", "file": f"{dom.key}/{fid}.png"})
            rec = {"label": label, "time": fmt_local(dom, when), "fig": fid, "targets": {}}
            for n, t in enumerate(dom.targets):
                rec["targets"][t.key] = [{"start_m": int(START_M[h]), "back": describe(back, n * nh + h, -BACK_HOURS),
                                          "fwd": describe(fwd, n * nh + h, FWD_HOURS)} for h in range(nh)]
            recs[str(day)] = rec
        block["domains"][dom.key] = {"days": recs}
        print(f"traj3d {dom.key}: days {', '.join(recs) or 'none'}", flush=True)
    brief["traj3d"] = block
    brief_file.write_text(json.dumps(brief, indent=1))
    return block


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    cycle = datetime.strptime(argv[0], "%Y%m%d%H").replace(tzinfo=UTC)
    build(cycle, Path(argv[1]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
