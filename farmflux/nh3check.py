"""Ammonia check: TROPESS CrIS columns beside GEOS-CF and CAMS at the same soundings.

    python -m farmflux.nh3check fetch [--days 7] [--end 20261204] [--cams-wait 8]
                                                                    # EARTHDATA_TOKEN; the CAMS part needs ADS_API_KEY
                                                                    # and is given up after --cams-wait minutes
    python -m farmflux.nh3check build out/2026121512                # the newest days that are in data/tropess
    python -m farmflux.nh3check pack                                # print soundings and CAMS columns to a log
    python -m farmflux.nh3check unpack job.log                      # read them back from a saved log

Adds two figures to each region's "Chemistry" group and an ``nh3check`` block to brief.json:
``sat_nh3`` shows the three sources as smoothed fields (a Gaussian-weighted mean of the values at
the soundings, the same for all three, so they can be compared at a glance) and ``sat_nh3_dots``
shows every sounding as a dot. Everything is an ammonia column in 10^15 molecules per cm2.

* TROPESS (JPL): CrIS on NOAA-20, the early-afternoon pass, every daytime sounding of the newest
  days in NASA's archive (see ``farmflux/tropess.py``). The forward stream retrieves a thin
  sample, about one sounding every 70 km, and its files arrive days late, so the check pools a
  week: this is a look back, not yesterday.
* GEOS-CF (NASA): tropospheric column from the analysis series, the hourly mean that holds each
  sounding, sampled at the sounding.
* CAMS (ECMWF): total column from the 00 UTC forecast of each day, between the 3-hourly steps
  around each sounding, sampled at the sounding. Needs the ADS key.

The TROPESS columns are used as delivered and no averaging kernels are applied to the models.
Where CrIS has little signal (cold ground, thick cloud) the retrieval stays near its starting
guess, about 0.25, so a low TROPESS value means "nothing detected", not a measured low.
"""
from __future__ import annotations

import io
import json
import sys
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np

from . import fetch, tropess as T
from .config import BRIEF_DOMAINS, UTC, Domain

NDAYS = 7                       # days pooled
CAMS_WAIT = 8                   # minutes "fetch" waits for the CAMS store before it goes on without CAMS
SMOOTH_KM = 75.0                # the smoothed maps: width (standard deviation) of the Gaussian weights, about one sounding spacing
GRID_DEG = 0.2                  # and the spacing of the grid they are drawn on
MIN_WEIGHT = 3.0                # a grid point is drawn when the soundings near it weigh at least this much (one on the spot weighs 1)
PAD_DEG = 4.0                   # the smoothed maps are computed this far beyond the region's box, to fill the map panel
FEW = 0.25                      # hatch the TROPESS map where under this share of the nearby soundings detected ammonia
SPAN = 21                       # and they must lie within this many days of the newest one
MOL_M2 = 6.02214076e4           # mol per m2 -> 1e15 molecules per cm2
KG_M2 = 1e3 / 17.031 * 6.02214076e23 / 1e4 / 1e15      # kg of NH3 per m2 -> 1e15 molecules per cm2
TAI93 = datetime(1993, 1, 1, tzinfo=UTC).timestamp() - 10.0   # TAI ran 27 s ahead of UTC in 1993 and 37 s now
CAMS_LEADS = ["15", "18", "21", "24"]                  # hours after 00 UTC that bracket the afternoon pass
CAMS_FILE = "cams_nh3.npz"
CAMS_MARK = "FARMFLUX-NH3-CAMS"
DETECT = 1.0                    # the lowest step of the colour scale; under it a sounding is drawn as "nothing detected"
MIN_N = 3                       # a box mean needs at least this many soundings
QUIET = "#cfd5dc"


# ------------------------------------------------------------------- soundings
def period(ndays: int = NDAYS, end: datetime | None = None) -> list[datetime]:
    """The newest ``ndays`` days on disk, oldest first, none later than ``end``."""
    days = [d for d in T.days_on_disk() if end is None or d <= end]
    if not days:
        return []
    return [d for d in days if d >= days[-1] - timedelta(days=SPAN)][-ndays:]


def daytime(days: list[datetime]) -> dict:
    """Every daytime sounding of the given days with a retrieved column: lon, lat, t (seconds, UTC)
    and col and err in 1e15 molecules per cm2, plus the index of its day."""
    out = {k: [] for k in ("lon", "lat", "t", "col", "err", "day")}
    for n, day in enumerate(days):
        d = T.load(day)
        if d is None:
            continue
        ok = (d["day_night_flag"] == 1) & np.isfinite(d["col"]) & np.isfinite(d["latitude"]) & np.isfinite(d["longitude"])
        out["lon"].append(d["longitude"][ok].astype("f8"))
        out["lat"].append(d["latitude"][ok].astype("f8"))
        out["t"].append(d["time"][ok].astype("f8") + TAI93)
        out["col"].append(d["col"][ok].astype("f8") * MOL_M2)
        out["err"].append(d["col_error"][ok].astype("f8") * MOL_M2)
        out["day"].append(np.full(int(ok.sum()), n))
    return {k: (np.concatenate(v) if v else np.zeros(0)) for k, v in out.items()}


# ---------------------------------------------------------------------- models
def bilinear(lat, lon, field, plat, plon):
    """A field on a regular grid (lat and lon ascending) at points; NaN outside the grid."""
    from scipy.ndimage import map_coordinates

    j = (np.asarray(plat, "f8") - lat[0]) / (lat[1] - lat[0])
    i = (np.asarray(plon, "f8") - lon[0]) / (lon[1] - lon[0])
    ok = (j >= 0) & (j <= len(lat) - 1) & (i >= 0) & (i <= len(lon) - 1)
    v = map_coordinates(np.asarray(field, "f8"), [np.where(ok, j, 0), np.where(ok, i, 0)], order=1, mode="nearest")
    return np.where(ok, v, np.nan)


_refused: set = set()         # days for which the server failed to answer, as opposed to days it does not hold
GEOSCF_RETRIES = 2            # more tries for such days, after a pause
GEOSCF_WAIT = 40.0            # seconds


def geoscf_day(day: datetime, t_lo: float, t_hi: float) -> dict | None:
    """GEOS-CF tropospheric NH3 column over the lower 48 for the hourly means from the one that
    holds ``t_lo`` to the one that holds ``t_hi``. Cached per day."""
    from .chem import _dap_arrays
    from .satcheck import CF, _cf_axis

    h_lo = int(t_lo // 3600)
    h_hi = int(t_hi // 3600)
    cache = T.DIR / f"{day:%Y%m%d}" / "geoscf_nh3.npz"
    if cache.exists():
        d = dict(np.load(cache))
        if d["hours"][0] <= h_lo and d["hours"][-1] >= h_hi:
            return d
    w, e, s, n = T.BOX
    x0, x1 = int(round((w + 180) / 0.25)), int(round((e + 180) / 0.25))
    y0, y1 = int(round((s + 90) / 0.25)), int(round((n + 90) / 0.25))
    for source, url in (("analysis", CF.format(kind="ana", tail="")), ("forecast", CF.format(kind="fcst", tail=".latest"))):
        try:
            t0, nt = _cf_axis(url)                                   # first stamp, at half past the hour
            first = int((t0.timestamp() - 1800) // 3600)
            i0, i1 = h_lo - first, h_hi - first
            if i0 < 0 or i1 >= nt:
                continue
            q = f"tropcol_nh3.tropcol_nh3[{i0}:{i1}][{y0}:{y1}][{x0}:{x1}]".replace("[", "%5B").replace("]", "%5D")
            a = _dap_arrays(fetch.http_get(url + ".dods?" + q, tries=3, timeout=180))["tropcol_nh3"]
        except Exception as e:  # noqa: BLE001
            print(f"nh3check: GEOS-CF {source} for {day:%-d %b} failed ({type(e).__name__}: {str(e)[:300]})")
            _refused.add(day)
            continue
        a = np.where(np.abs(a) > 1e14, np.nan, a).reshape(i1 - i0 + 1, y1 - y0 + 1, x1 - x0 + 1).astype("f4")
        d = {"hours": np.arange(h_lo, h_hi + 1), "nh3": a, "source": np.array(source),
             "lat": (np.arange(y0, y1 + 1) * 0.25 - 90).astype("f8"), "lon": (np.arange(x0, x1 + 1) * 0.25 - 180).astype("f8")}
        cache.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(cache, **d)
        _refused.discard(day)
        return d
    return None


def geoscf_at(days: list[datetime], s: dict, retries: int = GEOSCF_RETRIES, wait: float = GEOSCF_WAIT) -> np.ndarray:
    """GEOS-CF at every sounding: the hourly mean that holds its time, at its place.
    A day the server failed to answer for is asked for again after a pause, so that one refused
    connection does not leave that day out of the comparison."""
    out = np.full(len(s["t"]), np.nan)
    hour = (s["t"] // 3600).astype(int)

    def one(n: int) -> None:
        m = s["day"] == n
        if not m.any():
            return
        g = geoscf_day(days[n], float(s["t"][m].min()), float(s["t"][m].max()))
        if g is None:
            return
        for k, h in enumerate(g["hours"]):
            mm = m & (hour == h)
            if mm.any():
                out[mm] = bilinear(g["lat"], g["lon"], g["nh3"][k], s["lat"][mm], s["lon"][mm])

    for n in range(len(days)):
        one(n)
    for _ in range(retries):
        again = [n for n, d in enumerate(days) if d in _refused]
        if not again:
            break
        print(f"nh3check: GEOS-CF did not answer for {len(again)} of {len(days)} days; asking again in {wait:.0f} s", flush=True)
        time.sleep(wait)
        fetch._down.clear()               # the earlier failures must not stop these requests at once
        fetch._throttled.clear()
        for n in again:
            one(n)
    return out


def days_with(days: list[datetime], s: dict, v: np.ndarray) -> int:
    """How many of the days have a value of ``v`` at any of their soundings."""
    return int(sum(bool(np.isfinite(v[s["day"] == n]).any()) for n in range(len(days)) if (s["day"] == n).any()))


def cams_times(ds, v) -> tuple[np.ndarray, list[str]]:
    """Valid time (seconds, UTC) of every field of a CAMS variable, in the order the file stores
    them, and the names of its dimensions that are not latitude or longitude."""
    import netCDF4

    epoch = "seconds since 1970-01-01"
    secs = lambda x: np.asarray(netCDF4.date2num(netCDF4.num2date(np.ravel(x[:]), x.units), epoch), "f8")
    lead = [d for d in v.dimensions if d not in ("latitude", "longitude")]
    if "valid_time" in lead:
        return secs(ds["valid_time"]), lead
    if "valid_time" in ds.variables and list(ds["valid_time"].dimensions) == lead:
        return secs(ds["valid_time"]), lead
    ref, per = ds["forecast_reference_time"], ds["forecast_period"]
    r = secs(ref)
    p = np.ravel(per[:]).astype("f8") * (3600.0 if str(getattr(per, "units", "hours")).lower().startswith("hour") else 1.0)
    shape = [len(r) if d == "forecast_reference_time" else len(p) if d == "forecast_period" else 1 for d in lead]
    grid = np.zeros(shape)
    grid = grid + r.reshape([len(r) if d == "forecast_reference_time" else 1 for d in lead])
    grid = grid + p.reshape([len(p) if d == "forecast_period" else 1 for d in lead])
    return grid.ravel(), lead


def cams_file_to_columns(path: Path) -> dict:
    """One CAMS NetCDF file as {"lat", "lon", "times", "nh3"}: latitude and longitude ascending,
    times ascending, NH3 column in 1e15 molecules per cm2."""
    import netCDF4

    with netCDF4.Dataset(path) as ds:
        name = next(n for n, v in ds.variables.items() if {"latitude", "longitude"} <= set(v.dimensions)
                    and n not in ("latitude", "longitude") and "nh3" in (n + " " + str(getattr(v, "long_name", ""))).lower().replace("ammonia", "nh3"))
        v = ds[name]
        units = str(getattr(v, "units", ""))
        if "kg" not in units.lower():
            raise ValueError(f"CAMS ammonia column has units {units!r}, not kg per m2")
        times, lead = cams_times(ds, v)
        dims = list(v.dimensions)
        a = np.ma.filled(v[:].astype("f8"), np.nan)
        a = np.transpose(a, [dims.index(d) for d in lead + ["latitude", "longitude"]])
        a = a.reshape((len(times),) + a.shape[-2:])
        lat = np.asarray(ds["latitude"][:], "f8")
        lon = ((np.asarray(ds["longitude"][:], "f8") + 180.0) % 360.0) - 180.0
    jo, io_, to = np.argsort(lat), np.argsort(lon), np.argsort(times)
    return {"lat": lat[jo], "lon": lon[io_], "times": times[to], "nh3": (a[to][:, jo][:, :, io_] * KG_M2).astype("f4")}


def fetch_cams(days: list[datetime]) -> Path | None:
    """Download the CAMS ammonia column for the afternoon of every day from that day's 00 UTC run."""
    from . import cams as C

    if not C.key():
        print("No ADS_API_KEY in the environment, so the ammonia check goes without CAMS.")
        return None
    request = {"date": [f"{days[0]:%Y-%m-%d}/{days[-1]:%Y-%m-%d}"], "time": ["00:00"], "leadtime_hour": CAMS_LEADS,
               "type": ["forecast"], "variable": ["total_column_ammonia"], "data_format": "netcdf_zip", "area": C.AREA}
    T.DIR.mkdir(parents=True, exist_ok=True)
    target = T.DIR / "cams_nh3.zip"
    print(f"Requesting CAMS ammonia columns for {days[0]:%-d %b} to {days[-1]:%-d %b}")
    C._client().retrieve(C.DATASET, request, str(target))
    parts = []
    with zipfile.ZipFile(target) as z:
        for name in z.namelist():
            p = T.DIR / f"cams_nh3_{Path(name).name}"
            p.write_bytes(z.read(name))
            parts.append(cams_file_to_columns(p))
            p.unlink()
    target.unlink()
    d = parts[0]
    print(f"CAMS ammonia: {len(d['times'])} fields, {len(d['lat'])} x {len(d['lon'])} points, "
          f"{datetime.fromtimestamp(d['times'][0], UTC):%-d %b %HZ} to {datetime.fromtimestamp(d['times'][-1], UTC):%-d %b %HZ}, "
          f"median {np.nanmedian(d['nh3']):.2f}, highest {np.nanmax(d['nh3']):.1f} x 1e15 molecules per cm2")
    np.savez_compressed(T.DIR / CAMS_FILE, **d)
    return T.DIR / CAMS_FILE


def cams_on_disk(days: list[datetime], path: Path | None = None) -> list[datetime]:
    """The days among ``days`` whose every CAMS step is already in the saved file.

    A page build keeps this file from the build before (see the workflow), so a slow day at the
    CAMS store cannot take the CAMS panel away: the request is skipped when the file has all the
    days, and when a new request fails the days the file does have are still used."""
    path = path or T.DIR / CAMS_FILE
    if not path.exists():
        return []
    try:
        have = {int(round(float(t))) for t in np.load(path)["times"]}
    except Exception:  # noqa: BLE001  (a damaged file counts as no file)
        return []
    return [d for d in days
            if all(int((d + timedelta(hours=int(h))).timestamp()) in have for h in CAMS_LEADS)]


def fetch_cams_within(days: list[datetime], minutes: float, command: list[str] | None = None) -> None:
    """``fetch_cams`` in a child process that is stopped after ``minutes``.

    The store keeps runs older than a few days on tape, and a request for them can sit in its queue
    far longer than a page build should wait. Stopping the child does not cancel the request at the
    store, so a later identical request may be answered at once from the store's own cache."""
    import subprocess

    if command is None:
        command = [sys.executable, "-m", "farmflux.nh3check", "cams", f"{days[0]:%Y%m%d}", f"{days[-1]:%Y%m%d}"]
    sys.stdout.flush()
    try:
        done = subprocess.run(command, cwd=Path(__file__).resolve().parents[1], timeout=minutes * 60)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"the store had not delivered after {minutes:g} minutes; "
                           "it keeps working on the request, so a later run may get it at once") from None
    if done.returncode:
        raise RuntimeError(f"the request ended with an error (exit {done.returncode}), see the lines above")


def cams_at(s: dict) -> tuple[np.ndarray, datetime | None]:
    """CAMS at every sounding, linear in time between the two forecast steps around it (at most
    three hours apart) and bilinear in space. NaN where the saved steps do not bracket a sounding."""
    out = np.full(len(s["t"]), np.nan)
    path = T.DIR / CAMS_FILE
    if not path.exists() or not len(out):
        return out, None
    d = dict(np.load(path))
    t = d["times"]
    b = np.searchsorted(t, s["t"], side="right") - 1
    for k in np.unique(b):
        if k < 0 or k >= len(t) - 1 or t[k + 1] - t[k] > 3 * 3600 + 1:
            continue
        m = b == k
        w = (s["t"][m] - t[k]) / (t[k + 1] - t[k])
        lo = bilinear(d["lat"], d["lon"], d["nh3"][k], s["lat"][m], s["lon"][m])
        hi = bilinear(d["lat"], d["lon"], d["nh3"][k + 1], s["lat"][m], s["lon"][m])
        out[m] = (1 - w) * lo + w * hi
    return out, datetime.fromtimestamp(float(t[0]), UTC)


# ------------------------------------------------------- a copy that fits in a log
def pack(days: list[datetime]) -> None:
    for day in days:
        T.pack(day, slim=True)
    path = T.DIR / CAMS_FILE
    if not path.exists():
        print("nh3check pack: no CAMS columns to print")
        return
    d = dict(np.load(path))
    a = d["nh3"].astype("f8")
    with np.errstate(divide="ignore", invalid="ignore"):
        mag = np.where(np.isfinite(a) & (a != 0), np.floor(np.log10(np.abs(a))), 0)
    d["nh3"] = (np.round(a / 10.0 ** mag, 2) * 10.0 ** mag).astype("f4")
    buf = io.BytesIO()
    np.savez_compressed(buf, **d)
    T.print_block(CAMS_MARK, "cams", buf.getvalue())


def unpack(log: Path) -> list[Path]:
    done = T.unpack(log)
    for label, raw in T.read_blocks(log, CAMS_MARK):
        T.DIR.mkdir(parents=True, exist_ok=True)
        (T.DIR / CAMS_FILE).write_bytes(raw)
        done.append(T.DIR / CAMS_FILE)
    return done


# -------------------------------------------------------------------- figure
def figure(dom: Domain, s: dict, panels: list[tuple], label: str, out: Path) -> Path:
    """One map per source, every sounding a dot. ``panels``: (title, sub, values at the soundings or None)."""
    from . import chem as C, maps as M, style as S

    w, e, so, n = dom.extent
    inside = (s["lon"] >= w - 0.5) & (s["lon"] <= e + 0.5) & (s["lat"] >= so - 0.5) & (s["lat"] <= n + 0.5)
    L = M.Layout(dom, len(panels), key_h=1.06, bar_y=0.5)
    # dots sized to the spacing of the soundings, so a dense week reads as a field and a thin one as dots
    gap_pt = 72.0 * np.sqrt(L.pw * L.ph / max(int(inside.sum()), 1))
    size = float(np.clip(0.8 * gap_pt, 3.2, 9.0)) ** 2
    for k, (ax, (title, sub, v)) in enumerate(zip(L.axes, panels)):
        M.base(ax, dom, labels=(k == 0), lw=0.8)
        if v is not None:
            ok = inside & np.isfinite(v)
            order = np.argsort(v[ok])                       # the highest on top
            x, y, c = s["lon"][ok][order], s["lat"][ok][order], v[ok][order]
            low = c < DETECT
            ax.scatter(x[low], y[low], s=size * 0.55, c=QUIET, edgecolors="white", linewidths=0.25, transform=M.PC, zorder=4)
            ax.scatter(x[~low], y[~low], s=size, c=c[~low], cmap=C.NH3C_CMAP, norm=C.NH3C_NORM, edgecolors="white",
                       linewidths=0.3, transform=M.PC, zorder=5)
        M.tag(ax, title, sub)
    L.bar(0.012, 0.36, C.NH3C_CMAP, C.NH3C_NORM, "NH3 column, 10¹⁵ molecules per cm²", ticks=C.NH3C_LEVELS,
          ticklabels=[f"{v:g}" for v in C.NH3C_LEVELS], extend="max")
    kx = L.fig.add_axes(L._rect(0.41, 0.5, 0.42, 0.3))
    kx.set_axis_off()
    kx.set_xlim(0, 0.5 * L.width)
    kx.set_ylim(0, 0.3)
    kx.scatter([0.08], [0.15], s=30, c=QUIET, edgecolors="white", linewidths=0.4)
    kx.text(0.22, 0.15, f"under {DETECT:g}: for TROPESS, nothing detected (cold ground or cloud hides the signal)",
            fontsize=8.5, va="center", color=S.INK)
    L.note(f"Every dot is one daytime CrIS sounding from {label}; the models are read at the same place and time. "
           "No averaging kernels applied.")
    return M.save(L.fig, out)


def smooth_field(lon, lat, v, extent, sigma_km: float = SMOOTH_KM, step: float = GRID_DEG, min_weight: float = MIN_WEIGHT):
    """Scattered values as a smooth field: at every grid point the mean of the values around it, weighted
    by a Gaussian of the distance. Returns (grid longitudes, grid latitudes, field, weight); the field is
    NaN where the summed weight is under ``min_weight``, which is where there are too few values near."""
    lon, lat, v = (np.asarray(a, "f8") for a in (lon, lat, v))
    w, e, so, n = extent
    glon = np.arange(w, e + step / 2, step)
    glat = np.arange(so, n + step / 2, step)
    reach = 4.0 * sigma_km / 111.19
    ok = np.isfinite(v) & np.isfinite(lon) & np.isfinite(lat) & (lat >= so - reach) & (lat <= n + reach)
    ok &= (lon >= w - reach / np.cos(np.deg2rad(min(max(abs(so), abs(n)), 80.0)))) & (lon <= e + reach / np.cos(np.deg2rad(min(max(abs(so), abs(n)), 80.0))))
    lon, lat, v = lon[ok], lat[ok], v[ok]
    num = np.zeros((len(glat), len(glon)))
    den = np.zeros((len(glat), len(glon)))
    for j, y in enumerate(glat):
        near = np.abs(lat - y) <= reach
        if not near.any():
            continue
        dy = (lat[near] - y) * 111.19
        dx = (glon[:, None] - lon[near][None, :]) * 111.19 * np.cos(np.deg2rad(y))
        wt = np.exp(-(dx ** 2 + dy[None, :] ** 2) / (2.0 * sigma_km ** 2))
        num[j] = (wt * v[near][None, :]).sum(axis=1)
        den[j] = wt.sum(axis=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        field = np.where(den >= min_weight, num / den, np.nan)
    return glon, glat, field, den


def field_figure(dom: Domain, s: dict, panels: list[tuple], label: str, out: Path) -> Path:
    """One smoothed map per source, all made the same way from the values at the soundings.
    ``panels``: (title, sub, values at the soundings or None); the first is TROPESS."""
    import matplotlib as mpl

    from . import chem as C, maps as M, style as S

    L = M.Layout(dom, len(panels), key_h=1.06, bar_y=0.5)
    levels = list(C.NH3C_LEVELS) + [1.0e9]
    w, e, so, n = dom.extent
    area = (w - PAD_DEG, e + PAD_DEG, so - PAD_DEG, n + PAD_DEG)     # the map panel shows a little more than the region's box
    for k, (ax, (title, sub, v)) in enumerate(zip(L.axes, panels)):
        M.base(ax, dom, labels=(k == 0), lw=0.8)
        if v is not None:
            glon, glat, f, _ = smooth_field(s["lon"], s["lat"], v, area)
            if np.isfinite(f).any():
                ax.contourf(glon, glat, f, levels=levels, cmap=C.NH3C_CMAP, norm=C.NH3C_NORM, transform=M.PC, zorder=2,
                            antialiased=True)
            if k == 0:
                # where CrIS mostly saw nothing, a low mean is "no signal" and not a measured low: mark it
                _, _, share, _ = smooth_field(s["lon"], s["lat"], np.where(np.isfinite(v), np.asarray(v) >= DETECT, np.nan).astype("f8"), area)
                few = np.where(np.isfinite(share), (share < FEW).astype("f8"), 0.0)
                if few.any():
                    with mpl.rc_context({"hatch.color": "#8f98a3", "hatch.linewidth": 0.5}):
                        ax.contourf(glon, glat, few, levels=[0.5, 1.5], colors="none", hatches=["....."], transform=M.PC, zorder=3)
        M.tag(ax, title, sub)
    L.bar(0.012, 0.36, C.NH3C_CMAP, C.NH3C_NORM, "NH3 column, 10¹⁵ molecules per cm²", ticks=C.NH3C_LEVELS,
          ticklabels=[f"{v:g}" for v in C.NH3C_LEVELS], extend="max")
    kx = L.fig.add_axes(L._rect(0.41, 0.58, 0.42, 0.3))
    kx.set_axis_off()
    kx.set_xlim(0, 0.58 * L.width)
    kx.set_ylim(0, 0.3)
    from matplotlib.patches import Rectangle

    with mpl.rc_context({"hatch.color": "#8f98a3", "hatch.linewidth": 0.5}):
        kx.add_patch(Rectangle((0.0, 0.08), 0.3, 0.14, fc="white", ec="#aab2bd", lw=0.5, hatch="....."))
    kx.text(0.4, 0.15, f"TROPESS: ammonia detected in under 1 in {round(1 / FEW)} soundings (cold ground or cloud hides the signal)",
            fontsize=8.5, va="center", color=S.INK)
    L.note(f"Daytime CrIS soundings from {label}, averaged with Gaussian weights {SMOOTH_KM:g} km wide. The models are read at "
           "the same soundings and smoothed the same way. No averaging kernels applied.")
    return M.save(L.fig, out)


# --------------------------------------------------------------------- build
def _mean(v) -> float | None:
    v = np.asarray(v, "f8")
    v = v[np.isfinite(v)]
    return round(float(v.mean()), 2) if len(v) else None


def _r(a, b) -> float | None:
    ok = np.isfinite(a) & np.isfinite(b)
    if ok.sum() < 10 or np.std(a[ok]) == 0 or np.std(b[ok]) == 0:
        return None
    return round(float(np.corrcoef(a[ok], b[ok])[0, 1]), 2)


def summary(s: dict, g: np.ndarray, c: np.ndarray, m: np.ndarray) -> dict:
    """Means of the three sources over the soundings ``m``. A model mean covers only soundings where
    that model has a value, and the TROPESS mean beside it is over all of ``m``."""
    n = int(m.sum())
    out = {"n": n, "detected": int((s["col"][m] >= DETECT).sum()), "tropess": None, "geoscf": None, "cams": None,
           "highest": round(float(s["col"][m].max()), 1) if n else None}
    if n >= MIN_N:
        out.update(tropess=_mean(s["col"][m]), geoscf=_mean(g[m]), cams=_mean(c[m]))
    return out


def build(out: Path, ndays: int = NDAYS, end: datetime | None = None) -> dict | None:
    from . import style as S

    S.setup()
    brief_file = out / "brief.json"
    brief = json.loads(brief_file.read_text())
    for dom in BRIEF_DOMAINS:
        info = brief["domains"][dom.key]
        info["figures"] = [f for f in info["figures"] if f["id"] not in ("sat_nh3", "sat_nh3_dots")]
    brief.pop("nh3check", None)
    days = period(ndays, end)
    if not days:
        print("nh3check: no TROPESS days on disk, so the ammonia check is left out")
        brief_file.write_text(json.dumps(brief, indent=1))
        return None
    s = daytime(days)
    g = geoscf_at(days, s)
    c, cams_first = cams_at(s)
    same = days[0].month == days[-1].month
    label = (f"{days[0].day} to {days[-1].day} {days[-1]:%b}" if same else f"{days[0].day} {days[0]:%b} to {days[-1].day} {days[-1]:%b}") \
        if len(days) > 1 else f"{days[0].day} {days[0]:%b}"
    block = {"days": [f"{d:%Y-%m-%d}" for d in days], "label": label, "newest": f"{days[-1]:%a} {days[-1].day} {days[-1]:%b}",
             "detect": DETECT, "min_n": MIN_N, "soundings": int(len(s["t"])), "smooth_km": SMOOTH_KM, "few": FEW,
             "geoscf": bool(np.isfinite(g).any()), "cams": bool(np.isfinite(c).any()),
             "tropess_days": days_with(days, s, s["col"]), "geoscf_days": days_with(days, s, g), "cams_days": days_with(days, s, c),
             "domains": {}}
    print(f"nh3check: {len(days)} days ({label}), {len(s['t'])} daytime soundings over the lower 48, "
          f"GEOS-CF {'yes' if block['geoscf'] else 'no'} ({block['geoscf_days']} days), "
          f"CAMS {'yes' if block['cams'] else 'no'} ({block['cams_days']} days)", flush=True)
    for dom in BRIEF_DOMAINS:
        info = brief["domains"][dom.key]
        w, e, so, n = dom.extent
        m = (s["lon"] >= w) & (s["lon"] <= e) & (s["lat"] >= so) & (s["lat"] <= n)
        if not m.any():
            continue
        hours = [datetime.fromtimestamp(float(t), UTC) for t in (np.percentile(s["t"][m] % 86400, 5), np.percentile(s["t"][m] % 86400, 95))]
        rec = {"n": int(m.sum()), "pass_utc": f"{hours[0]:%H:%M} to {hours[1]:%H:%M}",
               "all": {**summary(s, g, c, m), "r_geoscf": _r(s["col"][m], g[m]), "r_cams": _r(s["col"][m], c[m])},
               "targets": {}}
        for t in dom.targets:
            bw, be, bs, bn = t.box
            rec["targets"][t.key] = summary(s, g, c, (s["lon"] >= bw) & (s["lon"] <= be) & (s["lat"] >= bs) & (s["lat"] <= bn))
        panels = [("TROPESS", "CrIS on NOAA-20, early afternoon", s["col"]),
                  ("GEOS-CF", "at the same soundings" if block["geoscf"] else "not available", g if block["geoscf"] else None),
                  ("CAMS", "at the same soundings" if block["cams"] else "not available for these days", c if block["cams"] else None)]
        source = ("TROPESS CrIS-JPSS1 L2 ammonia, forward stream (NASA JPL, GES DISC); GEOS-CF analysis"
                  + ("; CAMS 00Z forecasts" if block["cams"] else ""))
        p = field_figure(dom, s, panels, label, out / dom.key / "sat_nh3.png")
        info["figures"].append({
            "id": "sat_nh3", "group": "Chemistry", "title": f"Ammonia seen by TROPESS beside GEOS-CF and CAMS, {label}",
            "source": source, "note": f"Soundings smoothed with Gaussian weights {SMOOTH_KM:g} km wide; columns as delivered, "
                                      "no averaging kernels applied.", "file": f"{dom.key}/{p.name}"})
        p = figure(dom, s, panels, label, out / dom.key / "sat_nh3_dots.png")
        info["figures"].append({
            "id": "sat_nh3_dots", "group": "Chemistry", "title": f"Ammonia at each TROPESS sounding beside GEOS-CF and CAMS, {label}",
            "source": source, "note": "Columns as delivered; no averaging kernels applied.", "file": f"{dom.key}/{p.name}"})
        block["domains"][dom.key] = rec
        a = rec["all"]
        print(f"nh3check {dom.key}: {rec['n']} soundings, {a['detected']} at {DETECT:g} or more; means TROPESS {a['tropess']}, "
              f"GEOS-CF {a['geoscf']}, CAMS {a['cams']}; r {a['r_geoscf']} and {a['r_cams']}", flush=True)
    brief["nh3check"] = block
    brief_file.write_text(json.dumps(brief, indent=1))
    return block


# ---------------------------------------------------------------------- main
def fetch_all(ndays: int, end: datetime | None, cams_wait: float = CAMS_WAIT) -> list[datetime]:
    """Download the newest ``ndays`` days of TROPESS files, then the CAMS columns for them,
    waiting at most ``cams_wait`` minutes for the CAMS store."""
    listed = T.list_days()
    keys = [k for k in sorted(listed) if end is None or k <= f"{end:%Y%m%d}"]
    if not keys:
        print("nh3check: the TROPESS archive lists no days")
        return []
    newest = datetime.strptime(keys[-1], "%Y%m%d").replace(tzinfo=UTC)
    want = [datetime.strptime(k, "%Y%m%d").replace(tzinfo=UTC) for k in keys]
    want = [d for d in want if d >= newest - timedelta(days=SPAN)][-ndays:]
    got = []
    for day in want:
        try:
            if T.fetch_day(day):
                got.append(day)
        except T.LoginError as e:
            print(f"nh3check: {e}")
            break
        except Exception as e:  # noqa: BLE001
            print(f"nh3check: TROPESS {day:%-d %b} failed ({type(e).__name__}: {e})")
    if got:
        try:
            from . import cams as C

            kept = cams_on_disk(got)
            if len(kept) == len(got):
                print(f"nh3check: CAMS ammonia for all {len(got)} days is already on disk, so no new request")
            elif C.key():
                fetch_cams_within(got, cams_wait)
            else:
                print("No ADS_API_KEY in the environment, so the ammonia check goes without CAMS.")
        except Exception as e:  # noqa: BLE001
            kept = cams_on_disk(got)
            print(f"nh3check: CAMS download failed ({type(e).__name__}: {e}); "
                  + (f"the check uses the {len(kept)} of {len(got)} days kept from an earlier build" if kept
                     else "the check goes without CAMS"))
    return got


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("build", "fetch", "cams", "pack", "unpack"):
        print(__doc__)
        return 2
    if argv[0] == "cams":       # the child process of "fetch": one request to the CAMS store for a range of days
        d0, d1 = (datetime.strptime(a, "%Y%m%d").replace(tzinfo=UTC) for a in argv[1:3])
        return 0 if fetch_cams([d0, d1]) else 1
    n = int(T._opt(argv, "--days") or NDAYS)
    e = T._opt(argv, "--end")
    end = datetime.strptime(e, "%Y%m%d").replace(tzinfo=UTC) if e else None
    if argv[0] == "fetch":
        return 0 if fetch_all(n, end, float(T._opt(argv, "--cams-wait") or CAMS_WAIT)) else 1
    if argv[0] == "pack":
        pack([d for d in period(n, end) if T.day_file(d)])
        return 0
    if argv[0] == "unpack":
        done = unpack(Path(argv[1]))
        for p in done:
            print(f"wrote {p}")
        return 0 if done else 1
    build(Path(argv[1]), n, end)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
