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
from .config import CHEM_DOMAINS, UTC, Domain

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
REQ_FILE = "cams_nh3_requests.json"   # the request this check has waiting at the store, if any
AHEAD_MAX = 10                        # at most this many recent days are fetched ahead of the soundings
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
GEOSCF_RETRIES = 3            # more tries for such days, after a pause
GEOSCF_WAIT = 90.0            # seconds
GEOSCF_PATIENCE = 10 * 60     # no new try once this many seconds have gone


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

    start = time.monotonic()
    for n in range(len(days)):
        one(n)
    for _ in range(retries):
        again = [n for n, d in enumerate(days) if d in _refused]
        if not again:
            break
        if time.monotonic() - start + wait > GEOSCF_PATIENCE:
            print(f"nh3check: GEOS-CF did not answer for {len(again)} of {len(days)} days, going on without them", flush=True)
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


def _norm(v) -> tuple:
    """A request value as a sorted tuple of strings, however the store writes it back."""
    if v is None:
        return ()
    if isinstance(v, (str, int, float)):
        v = [v]
    return tuple(sorted(str(x) for x in v))


def is_ours(request: dict) -> bool:
    """True for a request that only this check makes: the ammonia column alone, from 00 UTC runs,
    at the four afternoon steps."""
    return (_norm(request.get("variable")) == ("total_column_ammonia",)
            and _norm(request.get("leadtime_hour")) == _norm(CAMS_LEADS)
            and _norm(request.get("time")) == ("00:00",))


def request_days(request: dict) -> list[datetime]:
    """The days a request covers, from its "date" value ("2026-12-04/2026-12-10"). [] when unreadable."""
    v = _norm(request.get("date"))
    if len(v) != 1:
        return []
    first, _, last = v[0].partition("/")
    try:
        d0 = datetime.strptime(first.strip(), "%Y-%m-%d").replace(tzinfo=UTC)
        d1 = datetime.strptime((last or first).strip(), "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        return []
    return _run_of_days(d0, d1) if d0 <= d1 and (d1 - d0).days < 90 else []


def _run_of_days(first: datetime, last: datetime) -> list[datetime]:
    return [first + timedelta(days=k) for k in range((last - first).days + 1)]


def cams_request(first: datetime, last: datetime) -> dict:
    from . import cams as C

    return {"date": [f"{first:%Y-%m-%d}/{last:%Y-%m-%d}"], "time": ["00:00"], "leadtime_hour": CAMS_LEADS,
            "type": ["forecast"], "variable": ["total_column_ammonia"], "data_format": "netcdf_zip", "area": C.AREA}


def _notes(path: Path | None = None) -> dict:
    """Requests this check has waiting at the store: {id: {"first": "20261204", "last": "20261210"}}."""
    path = path or T.DIR / REQ_FILE
    try:
        d = json.loads(path.read_text())
        return {str(k): v for k, v in d.items() if isinstance(v, dict) and "first" in v and "last" in v}
    except Exception:  # noqa: BLE001  (no file, or a damaged one, is no notes)
        return {}


def _write_notes(notes: dict, path: Path | None = None) -> None:
    path = path or T.DIR / REQ_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(notes, indent=1))


def _note_days(note: dict) -> list[datetime]:
    try:
        d0, d1 = (datetime.strptime(note[k], "%Y%m%d").replace(tzinfo=UTC) for k in ("first", "last"))
    except Exception:  # noqa: BLE001
        return []
    return _run_of_days(d0, d1) if d0 <= d1 else []


def merge_cams(parts: list[dict], keep_from: datetime | None = None, path: Path | None = None) -> Path:
    """Add downloaded columns to the kept file. Where a time is in both, the new values win.
    Times before ``keep_from`` are dropped, so the file stays small."""
    path = path or T.DIR / CAMS_FILE
    lat, lon = parts[-1]["lat"], parts[-1]["lon"]
    if path.exists():
        try:
            old = dict(np.load(path))
            if old["lat"].shape == lat.shape and old["lon"].shape == lon.shape \
                    and np.allclose(old["lat"], lat) and np.allclose(old["lon"], lon):
                parts = [old] + parts
            else:
                print("nh3check: the kept CAMS file is on another grid, so it is replaced")
        except Exception:  # noqa: BLE001  (a damaged file is replaced)
            pass
    parts = [p for p in parts if p["nh3"].shape[1:] == (len(lat), len(lon))]
    times = np.round(np.concatenate([np.asarray(p["times"], "f8") for p in parts]))
    nh3 = np.concatenate([p["nh3"] for p in parts])
    _, back = np.unique(times[::-1], return_index=True)      # the last one of every time, in time order
    pick = len(times) - 1 - back
    times, nh3 = times[pick], nh3[pick]
    if keep_from is not None:
        m = times >= keep_from.timestamp()
        times, nh3 = times[m], nh3[m]
    path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(path, lat=lat, lon=lon, times=times, nh3=nh3.astype("f4"))
    return path


def _download(remote) -> list[dict]:
    """The finished request as a list of {"lat", "lon", "times", "nh3"}."""
    T.DIR.mkdir(parents=True, exist_ok=True)
    dest = T.DIR / "cams_nh3.zip"
    remote.download(str(dest))
    parts = []
    with zipfile.ZipFile(dest) as z:
        for name in z.namelist():
            p = T.DIR / f"cams_nh3_{Path(name).name}"
            p.write_bytes(z.read(name))
            try:
                parts.append(cams_file_to_columns(p))
            finally:
                p.unlink()
    dest.unlink()
    d = parts[0]
    print(f"CAMS ammonia: {sum(len(q['times']) for q in parts)} fields, {len(d['lat'])} x {len(d['lon'])} points, "
          f"{datetime.fromtimestamp(d['times'][0], UTC):%-d %b %HZ} to {datetime.fromtimestamp(parts[-1]['times'][-1], UTC):%-d %b %HZ}, "
          f"median {np.nanmedian(d['nh3']):.2f}, highest {np.nanmax(d['nh3']):.1f} x 1e15 molecules per cm2")
    return parts


def collect_cams(check_days: list[datetime], minutes: float, today: datetime | None = None, a=None,
                 sleep=time.sleep, clock=time.monotonic) -> list[datetime]:
    """Bring the kept CAMS file up to date and return the check days it holds.

    The store keeps recent runs at hand and older ones on tape, where a request can wait for hours.
    It also refuses every new request of an account while too many of its requests wait. So this
    asks early, asks little and leaves nothing behind without a note:

    * a day that is in the kept file is never asked for again;
    * the days after the newest TROPESS day, up to yesterday, are fetched now, while they are quick,
      so they are on disk when their soundings arrive days later;
    * at most one request of this check waits at the store. Its id is written to a small file that
      is kept with the data, and a later run collects it. Any other waiting request of this check,
      such as one a stopped run left, is cancelled. Requests of other kinds are never touched.
    """
    from . import cams as C

    today = (today or datetime.now(UTC)).replace(hour=0, minute=0, second=0, microsecond=0)
    check_days = sorted(check_days)
    newest = check_days[-1]
    ahead = [d for d in (newest + timedelta(days=k) for k in range(1, AHEAD_MAX + 1)) if d < today]
    wanted = check_days + ahead
    keep_from = check_days[0] - timedelta(days=2)
    a = a or C.api()
    end = clock() + minutes * 60
    span = lambda days: f"{days[0]:%-d %b} to {days[-1]:%-d %b}" if days else "no days"

    def missing() -> list[datetime]:
        have = set(cams_on_disk(wanted))
        return [d for d in wanted if d not in have]

    notes = _notes()
    waiting: dict[str, list[datetime]] = {}
    for rid, note in list(notes.items()):               # what an earlier run left at the store on purpose
        try:
            remote = a.get_remote(rid)
            status = remote.status
        except Exception as e:  # noqa: BLE001
            print(f"nh3check: the request an earlier run left ({rid[:8]}) can no longer be read ({type(e).__name__})")
            notes.pop(rid)
            continue
        if status == "successful":
            try:
                merge_cams(_download(remote), keep_from)
                print(f"nh3check: collected the CAMS request an earlier run left waiting ({span(_note_days(note))})")
            except Exception as e:  # noqa: BLE001
                print(f"nh3check: the finished request {rid[:8]} could not be downloaded ({type(e).__name__}: {e})")
            notes.pop(rid)
        elif status in ("accepted", "running"):
            waiting[rid] = _note_days(note)
        else:
            print(f"nh3check: the store ended request {rid[:8]} as {status}")
            notes.pop(rid)
    try:
        listed = C.waiting(a)                           # and what a stopped run may have left without a note
    except Exception as e:  # noqa: BLE001
        print(f"nh3check: the store's list of waiting requests could not be read ({type(e).__name__}), going by the notes")
        listed = []
    for j in listed:
        if j["id"] not in waiting and is_ours(j["request"]):
            waiting[j["id"]] = request_days(j["request"])
    miss = set(missing())
    use = max(waiting, key=lambda r: len(miss & set(waiting[r])), default=None)
    if use is not None and not miss & set(waiting[use]):
        use = None
    drop = [r for r in waiting if r != use]
    if drop:
        a.delete(*drop)
        print(f"nh3check: cancelled {len(drop)} waiting CAMS request(s) of this check that are not needed")
        for r in drop:
            notes.pop(r, None)
    _write_notes(notes)

    for _ in range(3):
        miss = missing()
        if use is None:
            if not miss or clock() >= end:
                break
            days = _run_of_days(miss[0], miss[-1])
            print(f"Requesting CAMS ammonia columns for {span(days)}", flush=True)
            remote = a.submit(C.DATASET, cams_request(days[0], days[-1]))
            use = remote.request_id
        else:
            days = waiting[use]
            print(f"nh3check: a CAMS request for {span(days)} is already waiting at the store, so no new one is sent", flush=True)
            remote = a.get_remote(use)
        notes[use] = {"first": f"{days[0]:%Y%m%d}", "last": f"{days[-1]:%Y%m%d}"}
        _write_notes(notes)                             # before the wait, so a stopped run still leaves the note
        pause, ready = 2.0, False
        try:
            while True:
                if remote.results_ready:                # raises when the store failed or refused the request
                    ready = True
                    break
                left = end - clock()
                if left <= 0:
                    break
                sleep(min(pause, left))
                pause = min(pause * 1.5, 30.0)
        except Exception as e:  # noqa: BLE001
            notes.pop(use, None)
            _write_notes(notes)
            text = " ".join(str(e).split())
            print(f"nh3check: the store did not take the request ({type(e).__name__}: {text[:300]})")
            if "queued requests" in text:
                print("nh3check: too many requests of this account are waiting at the store. "
                      "`python -m farmflux.cams queue` lists them.")
            break
        if not ready:
            print(f"nh3check: the store had not delivered after {minutes:g} minutes. The request stays in its "
                  "queue, and the next run collects it instead of asking again.")
            break
        merge_cams(_download(remote), keep_from)
        notes.pop(use, None)
        _write_notes(notes)
        use = None
    return cams_on_disk(check_days)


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


def fetch_cams_within(days: list[datetime], minutes: float, command: list[str] | None = None, grace: float = 4.0) -> None:
    """``collect_cams`` in a child process, which is stopped ``grace`` minutes after its own limit.

    ``collect_cams`` keeps to ``minutes`` by itself. The hard stop is for a store that does not answer
    at all, where the client would otherwise keep retrying for hours. The note of a waiting request is
    written before the wait, so a stopped child leaves nothing unknown behind."""
    import subprocess

    if command is None:
        command = [sys.executable, "-m", "farmflux.nh3check", "cams", f"{days[0]:%Y%m%d}", f"{days[-1]:%Y%m%d}",
                   "--wait", f"{minutes:g}"]
    sys.stdout.flush()
    try:
        done = subprocess.run(command, cwd=Path(__file__).resolve().parents[1], timeout=(minutes + grace) * 60)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"the store did not answer within {minutes + grace:g} minutes") from None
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
    for dom in CHEM_DOMAINS:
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
    for dom in CHEM_DOMAINS:
        info = brief["domains"][dom.key]
        w, e, so, n = dom.extent
        m = (s["lon"] >= w) & (s["lon"] <= e) & (s["lat"] >= so) & (s["lat"] <= n)
        if not m.any():
            continue
        hours = [datetime.fromtimestamp(float(t), UTC) for t in (np.percentile(s["t"][m] % 86400, 5), np.percentile(s["t"][m] % 86400, 95))]
        rec = {"n": int(m.sum()), "pass_utc": f"{hours[0]:%H:%M} to {hours[1]:%H:%M}",
               "all": {**summary(s, g, c, m), "r_geoscf": _r(s["col"][m], g[m]), "r_cams": _r(s["col"][m], c[m])},
               "areas": {}}
        for t in dom.areas:
            bw, be, bs, bn = t.box
            rec["areas"][t.key] = summary(s, g, c, (s["lon"] >= bw) & (s["lon"] <= be) & (s["lat"] >= bs) & (s["lat"] <= bn))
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
def prune(keep: list[datetime]) -> int:
    """Remove the day folders older than every day in ``keep``, so that what a build keeps for the
    next one (the day files and the GEOS-CF columns) does not grow without end. Returns how many went."""
    import shutil

    if not keep:
        return 0
    oldest = f"{min(keep):%Y%m%d}"
    gone = 0
    for p in sorted(T.DIR.glob("2???????")):
        if p.is_dir() and p.name.isdigit() and p.name < oldest:
            shutil.rmtree(p)
            gone += 1
    return gone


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
    got, refused = [], False
    for day in want:
        try:
            # A day kept from an earlier build is not asked for again. Once the archive has refused the
            # token through all the waits, each later day still gets one try, without waits: NASA's
            # archive refuses single files now and then, and a token that has really expired then
            # costs seconds, not minutes.
            if T.fetch_day(day, days=listed, waits=() if refused else None):
                got.append(day)
        except T.LoginError as e:
            print(f"nh3check: {e}", flush=True)
            refused = True
        except Exception as e:  # noqa: BLE001
            print(f"nh3check: TROPESS {day:%-d %b} failed ({type(e).__name__}: {e})", flush=True)
    gone = prune(want)
    if gone:
        print(f"nh3check: removed {gone} day folder(s) older than the {len(want)} days in use")
    if len(got) < len(want):
        print(f"nh3check: {len(got)} of {len(want)} days are on disk; the missing ones are asked for again by the next build")
    if got:
        try:
            from . import cams as C

            if C.key():
                fetch_cams_within(got, cams_wait)
            else:
                print("No ADS_API_KEY in the environment, so the ammonia check goes without CAMS.")
        except Exception as e:  # noqa: BLE001
            print(f"nh3check: CAMS step failed ({type(e).__name__}: {e})")
        kept = cams_on_disk(got)
        print(f"nh3check: CAMS ammonia is on disk for {len(kept)} of {len(got)} days"
              + ("" if kept else ", so the check goes without CAMS"))
    return got


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("build", "fetch", "cams", "pack", "unpack"):
        print(__doc__)
        return 2
    if argv[0] == "cams":       # the child process of "fetch": bring the kept CAMS file up to date for a range of days
        d0, d1 = (datetime.strptime(a, "%Y%m%d").replace(tzinfo=UTC) for a in argv[1:3])
        collect_cams(_run_of_days(d0, d1), float(T._opt(argv, "--wait") or CAMS_WAIT))
        return 0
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
