"""Read the cropped model fields back by valid time, with derived quantities."""
from __future__ import annotations

from datetime import datetime, timedelta
from functools import lru_cache

import numpy as np

from . import fetch
from .config import Domain, fh_of
from .sources import MODELS

LCC_GRIDS = {"hrrr", "rrfs", "refs", "refs_eas", "hrrrcast"}   # share the HRRR Lambert grid
_LCC_N = np.sin(np.deg2rad(38.5))
_LCC_LON0 = -97.5
FT = 3.28084


class Run:
    """One model run cropped to one domain."""

    def __init__(self, model_key: str, cycle: datetime, dom: Domain, tag: str = ""):
        self.model = MODELS[model_key]
        self.key = model_key
        self.cycle = cycle
        self.dom = dom
        self.tag = tag
        g = np.load(fetch.grid_file(self.model, dom))
        self.lat, self.lon, self.orog = g["lat"], g["lon"], g["orog"]
        self._rot = None
        if model_key in LCC_GRIDS:
            a = _LCC_N * np.deg2rad(self.lon - _LCC_LON0)
            self._rot = (np.cos(a), np.sin(a))

    @property
    def label(self) -> str:
        return self.model.label

    def init_label(self) -> str:
        return f"{self.model.label} {self.cycle:%HZ %a %-d %b}"

    def fh(self, valid: datetime) -> int:
        return fh_of(self.cycle, valid)

    def has(self, valid: datetime) -> bool:
        return fetch.hour_file(self.model, self.cycle, self.fh(valid), self.dom, self.tag).exists()

    @lru_cache(maxsize=400)
    def _raw(self, fh: int) -> dict:
        f = fetch.hour_file(self.model, self.cycle, fh, self.dom, self.tag)
        if not f.exists():
            return {}
        with np.load(f) as z:
            return {k: z[k] for k in z.files}

    def raw(self, name: str, valid: datetime):
        return self._raw(self.fh(valid)).get(name)

    def _earth(self, un: str, vn: str, valid):
        u, v = self.raw(un, valid), self.raw(vn, valid)
        if u is None or v is None:
            return None, None
        if self._rot is None:
            return u, v
        c, s = self._rot
        return c * u + s * v, -s * u + c * v

    def wind(self, valid: datetime, level: str = "best"):
        """Earth-relative (u, v, label). 'best' prefers the boundary-layer mean."""
        order = {"best": ("pbl", "80", "100", "10"), "sfc": ("10",)}.get(level, (level,))
        names = {"pbl": ("upbl", "vpbl", "PBL-mean wind"), "80": ("u80", "v80", "80 m wind"),
                 "100": ("u100", "v100", "100 m wind"), "10": ("u10", "v10", "10 m wind")}
        for lev in order:
            un, vn, lab = names[lev]
            u, v = self._earth(un, vn, valid)
            if u is not None:
                return u, v, lab
        return None, None, ""

    def get(self, name: str, valid: datetime):
        r = lambda n: self.raw(n, valid)
        if name == "ceil_ft":       # ceiling above ground, feet; NaN = no ceiling
            c = r("ceil")
            if c is None:
                return None
            agl = (c - self.orog) * FT
            agl[(c > 15000) | (c < -500)] = np.nan
            return np.clip(agl, 0, None)
        if name == "cbase_m":       # cloud base above ground, m
            c = r("cbase")
            if c is None:
                return None
            agl = c - self.orog
            agl[(c > 15000) | (c < -500)] = np.nan
            return np.clip(agl, 0, None)
        if name in ("t2m_c", "tsoil_c", "d2m_c"):
            a = r(name[:-2])
            return None if a is None else a - 273.15
        if name in ("tcc", "lcc", "mcc", "hcc"):
            a = r(name)
            if a is None:
                return None
            return a * 100.0 if np.nanmax(a) <= 1.5 else a
        if name == "mslp_hpa":
            a = r("mslp")
            return None if a is None else a / 100.0
        if name == "precip":        # mm in the hour (3 km models) or since the previous 6-hourly step
            a = r("apcp1h")
            if a is not None:
                return a
            return self.accum(valid - timedelta(hours=6), valid)
        return r(name)

    def accum(self, t0: datetime, t1: datetime):
        """Precipitation (mm) between two valid times."""
        if self.raw("apcp_acc", t1) is not None:
            a1 = self.raw("apcp_acc", t1)
            a0 = self.raw("apcp_acc", t0)
            if a0 is None:
                if self.fh(t0) == 0:
                    a0 = 0.0
                else:
                    return None
            return np.clip(a1 - a0, 0, None)
        tot, t = None, t0 + timedelta(hours=1)
        while t <= t1:
            a = self.raw("apcp1h", t)
            if a is None:
                return None
            tot = a.copy() if tot is None else tot + a
            t += timedelta(hours=1)
        return tot


def area_mask(grid, area) -> np.ndarray:
    """The grid cells of a run (or any object with ``lon`` and ``lat``) that lie inside one flight area."""
    return area.contains(grid.lon, grid.lat)
