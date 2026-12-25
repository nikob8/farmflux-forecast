"""CAMS global composition forecast (ECMWF) from the Copernicus Atmosphere Data Store.

CAMS needs a personal ADS key. This module reads it from the environment variable
ADS_API_KEY and never prints it. Without the key every command here stops with a
short message and exit status 0, so a build without CAMS still works.

    python -m farmflux.cams check                          # what the store offers, no download
    python -m farmflux.cams queue                          # this account's requests still waiting at the store
    python -m farmflux.cams fetch 20261214 00 data/cams    # lower-48 subset for one run
    python -m farmflux.cams fetch-cycle 2026121412         # the run a briefing from that cycle uses
    python -m farmflux.cams build 2026121412 out/2026121412   # maps beside GEOS-CF, into brief.json
    python -m farmflux.cams pack 2026121412                # small copy of the hours the maps use
    python -m farmflux.cams unpack 2026121412 job.log      # read that copy back out of a build log

CAMS runs at 00 and 12 UTC, out to 120 hours. ECMWF guarantees the 00 UTC run by
10:00 UTC, so the 00 UTC run is the one an afternoon briefing can use.

``build`` uses a run that is already on disk (data/cams/<run>/) and downloads it only when
it is missing and a key is set. ``pack`` and ``unpack`` exist because the store cannot be
reached from every machine: a GitHub job packs the few hours the maps need into a small
NetCDF file and prints it to its log, and a machine without store access reads it back.
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from .config import CHEM_DOMAINS, DOMAINS, FLIGHT_WINDOW, UTC, Domain, day_date, fmt_local, local_to_utc

URL = os.environ.get("ADS_API_URL", "https://ads.atmosphere.copernicus.eu/api").rstrip("/")
DATASET = "cams-global-atmospheric-composition-forecasts"
AREA = [52, -127, 22, -65]            # north, west, south, east: the lower 48
SURFACE_MODEL_LEVEL = "137"           # lowest of the 137 model levels
LEADS = [str(h) for h in range(0, 121, 3)]

# First guesses at the store's names. `check` lists the real ones, and `fetch` drops
# any name the store does not know instead of failing the whole request.
SINGLE_LEVEL = [
    "total_column_ammonia",
    "total_column_nitrogen_dioxide",
    "total_column_nitrogen_monoxide",
    "total_column_nitric_acid",
    "particulate_matter_2.5um",
    "dust_aerosol_optical_depth_550nm",
]
MODEL_LEVEL = [
    "ammonia",
    "nitrogen_dioxide",
    "nitrogen_monoxide",
    "nitric_acid",
    "ammonium_aerosol_mass_mixing_ratio",
]
WORDS = ("ammoni", "nitr", "dust", "particulate", "ozone", "formaldehyde", "pressure")

CAMS_DIR = Path(os.environ.get("FARMFLUX_DATA", Path(__file__).resolve().parent.parent / "data")) / "cams"
PACK_NAME = "cams_pack.nc"
PACK_BOX = (-127.0, -84.0, 26.0, 51.0)      # west, east, south, north: both briefing regions
PACK_MARK = "FARMFLUX-CAMS-PACK"
DAYS = (1, 2, 3, 4)                          # day 5 lies beyond the 120 hours of the 00 UTC run

M_AIR = 28.9644                              # g per mol
MOLAR = {"nh3": 17.031, "no": 30.006, "no2": 46.0055, "hno3": 63.013}
AVOGADRO = 6.02214076e23
# the store's short names for what the maps use
SURFACE = ("nh3", "no", "no2", "hno3")       # kg per kg on the lowest model level
COLUMNS = {"tc_nh3": "nh3", "tcno2": "no2"}  # kg per m2, whole atmosphere
EXTRA = ("pm2p5", "duaod550")


def key() -> str | None:
    """The personal key. Accepts the bare key or the whole two-line box from the ADS page
    ("url: ..." and "key: ..."), which is what people tend to copy."""
    raw = os.environ.get("ADS_API_KEY", "")
    m = re.search(r"key\s*:\s*(\S+)", raw)
    k = (m.group(1) if m else raw).strip().strip("'\"")
    return k or None


def describe_key() -> str:
    """Says whether the key has the expected shape, without showing any of it."""
    k = key()
    if not k:
        return "no ADS_API_KEY in the environment"
    shape = "a UUID" if re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", k) else "not a UUID"
    return f"ADS_API_KEY is set ({len(k)} characters, {shape})"


def constraints(inputs: dict | None = None) -> dict:
    """Valid values for every request key, given a partial request. No download, no queue."""
    import requests

    r = requests.post(f"{URL}/retrieve/v1/processes/{DATASET}/constraints",
                      json={"inputs": inputs or {}}, headers={"PRIVATE-TOKEN": key()}, timeout=90)
    if r.status_code >= 400:
        raise RuntimeError(f"constraints call failed with HTTP {r.status_code}: {r.text[:400]}")
    return r.json()


def check() -> int:
    print(describe_key())
    if not key():
        return 0
    try:
        c = constraints({})
    except Exception as e:  # noqa: BLE001
        print(f"Could not read the dataset description: {e}")
        return 1
    print("request keys:", ", ".join(f"{k} ({len(v)})" for k, v in c.items()))
    names = sorted(c.get("variable", []))
    print(f"{len(names)} variables in the dataset")
    for w in WORDS:
        hits = [n for n in names if w in n]
        print(f"\n[{w}] {len(hits)}")
        for n in hits:
            print("   ", n)
    for k in ("type", "time", "data_format", "format"):
        if k in c:
            print(f"\n{k}: {c[k]}")
    for k in ("leadtime_hour", "model_level", "pressure_level"):
        if k in c:
            v = sorted(c[k], key=lambda s: float(s))
            print(f"{k}: {len(v)} values, {v[0]} to {v[-1]}")
    for label, want in (("single level", SINGLE_LEVEL), ("model level", MODEL_LEVEL)):
        missing = [n for n in want if n not in names]
        print(f"\n{label} names this module asks for: {len(want) - len(missing)} of {len(want)} exist"
              + (f"; unknown: {missing}" if missing else ""))
    # Which of the wanted names are offered as forecasts on the surface model level?
    try:
        lev = constraints({"type": ["forecast"], "model_level": [SURFACE_MODEL_LEVEL]}).get("variable", [])
        print("on model level 137 as forecast:", [n for n in MODEL_LEVEL if n in lev])
    except Exception as e:  # noqa: BLE001
        print(f"model-level constraint check failed: {e}")
    return 0


# The client library keeps asking a store that is down or broken: 500 tries, two minutes apart, by its own
# defaults. On 23 Dec 2026 that held a build for 85 minutes, until GitHub stopped it, and the page was not
# updated. A build now gives the store a few minutes and then goes on without CAMS.
RETRY_TRIES = 5                       # tries of one call to the store before the client gives up
RETRY_WAIT = 60                       # seconds between those tries, and the longest pause between two looks at a waiting request
# A request can also be taken by a store that is up and then wait in its queue. On 25 Dec 2026 one waited for 99
# minutes, until GitHub stopped the build. The usual time is one to two minutes.
FETCH_WAIT = 10.0                     # minutes a build waits for the CAMS run, all requests together


class StoreSlow(RuntimeError):
    """The store has a request in its queue and did not finish it in the time given."""


class StoreDown(RuntimeError):
    """The store does not answer at all, so nothing is asked of it."""


def store_answers(tries: int = 3, wait: float = 20.0, timeout: float = 20.0, get=None, pause=time.sleep) -> bool:
    """True when the store's address answers. Any reply below HTTP 500 counts: this only tells a store that is
    down from one that is up, it tests neither the key nor a dataset. No key is sent."""
    import requests

    get = get or requests.get
    for n in range(tries):
        try:
            r = get(f"{URL}/catalogue/v1/messages", timeout=timeout)
            if r.status_code < 500:
                return True
            why = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            why = type(e).__name__
        print(f"The Copernicus store did not answer ({why}), try {n + 1} of {tries}", flush=True)
        if n + 1 < tries:
            pause(wait)
    return False


def _client(progress: bool = True):
    import cdsapi

    if not store_answers():
        raise StoreDown("The Copernicus store is not answering, so nothing is asked of it now.")
    return cdsapi.Client(url=URL, key=key(), progress=progress, retry_max=RETRY_TRIES, sleep_max=RETRY_WAIT)


def api():
    """The store's newer client, which can list, pick up and cancel requests (``_client()`` wraps it)."""
    return _client().client


def waiting(a=None) -> list[dict]:
    """This account's requests for the CAMS forecasts that the store has not finished, oldest first:
    [{"id", "status", "created", "request"}].

    The store lets only a few requests wait at once and refuses new ones beyond that, so a request
    must never be left waiting and then asked for again (see ``asked_before`` and ``nh3check.collect_cams``)."""
    a = a or api()
    out = []
    for rid in a.get_jobs(limit=100, sortby="created", status=["accepted", "running"]).request_ids:
        try:
            j = a.get_remote(rid).json
        except Exception as e:  # noqa: BLE001
            print(f"cams: request {rid[:8]} could not be read ({type(e).__name__})")
            continue
        if str(j.get("processID")) != DATASET:
            continue
        out.append({"id": rid, "status": str(j.get("status")), "created": str(j.get("created", "")),
                    "request": dict(((j.get("metadata") or {}).get("request") or {}).get("ids") or {})})
    return out


def same_request(a: dict, b: dict) -> bool:
    """Whether two requests ask for the same fields, however the store writes one of them back."""
    def norm(v) -> tuple:
        return () if v is None else tuple(sorted(str(x) for x in ([v] if isinstance(v, (str, int, float)) else v)))
    return all(norm(a.get(k)) == norm(b.get(k))
               for k in ("date", "time", "leadtime_hour", "variable", "model_level", "pressure_level"))


def asked_before(a, request: dict):
    """The same request among the newest ones of this account, finished or still waiting, or None. A build that was
    stopped or that stopped waiting leaves its request at the store: this picks it up instead of asking again."""
    found = {}
    for rid in a.get_jobs(limit=30, sortby="-created", status=["accepted", "running", "successful"]).request_ids:
        try:
            remote = a.get_remote(rid)
            j = remote.json
        except Exception:  # noqa: BLE001  (one that cannot be read is no help)
            continue
        ids = ((j.get("metadata") or {}).get("request") or {}).get("ids") or {}
        if str(j.get("processID")) == DATASET and same_request(ids, request):
            found.setdefault("ready" if j.get("status") == "successful" else "waiting", []).append(remote)
    return found["ready"][0] if "ready" in found else found["waiting"][-1] if "waiting" in found else None


def deliver(a, request: dict, dest: Path, end: float, sleep=time.sleep, clock=time.monotonic) -> None:
    """Bring one request to the file ``dest``. Raises ``StoreSlow`` when it is not finished at ``end`` (a time of
    ``clock``); the request then stays at the store, and the next build picks it up."""
    remote = asked_before(a, request)
    if remote is not None:
        print(f"   an earlier build already asked for this (request {remote.request_id[:8]}, {remote.status})", flush=True)
        if remote.status == "successful":
            try:
                remote.download(str(dest))
                return
            except Exception as e:  # noqa: BLE001  (results are kept for a limited time)
                print(f"   its result can no longer be downloaded ({type(e).__name__}), asking again")
                remote = None
    if remote is None:
        remote = a.submit(DATASET, request)
    pause = 2.0
    while not remote.results_ready:                # raises when the store failed or refused the request
        left = end - clock()
        if left <= 0:
            raise StoreSlow(f"The Copernicus store has not finished request {remote.request_id[:8]} in the time a build waits "
                            f"for it ({remote.status}). The next build picks it up.")
        sleep(min(pause, left))
        pause = min(pause * 1.5, 20.0)
    remote.download(str(dest))


def show_queue() -> int:
    """Print what this account has waiting at the store. Changes nothing."""
    if not key():
        print("No ADS_API_KEY in the environment, so the queue cannot be read.")
        return 0
    jobs = waiting()
    print(f"cams: {len(jobs)} request(s) of this account are waiting at the store for {DATASET}")
    for j in jobs:
        r = j["request"]
        print(f"   {j['id']}  {j['status']:9s} since {j['created']}  dates {r.get('date')}  "
              f"variables {r.get('variable')}  steps {r.get('leadtime_hour')}")
    return 0


def _known(names: list[str]) -> list[str]:
    try:
        offered = set(constraints({}).get("variable", []))
    except Exception as e:  # noqa: BLE001
        print(f"Could not check names against the store ({e}); asking for all of them.")
        return names
    dropped = [n for n in names if n not in offered]
    if dropped:
        print("Not offered by the store, left out:", dropped)
    return [n for n in names if n in offered]


def complete(folder: Path) -> bool:
    """Whether a run is on disk in full. The list of files is written last, and every file on it must be there."""
    try:
        names = json.loads((folder / "manifest.json").read_text())["files"]
    except (OSError, ValueError, KeyError):
        return False
    return bool(names) and all((folder / n).is_file() for n in names)


def fetch(day: str, hour: str, out: str | Path, minutes: float = FETCH_WAIT) -> list[Path]:
    """Download the lower-48 subset of one CAMS run. Returns the NetCDF files written, or [] when the store did not
    deliver within ``minutes``."""
    if not key():
        print("No ADS_API_KEY in the environment, so CAMS is left out.")
        return []
    try:
        store = api()
    except StoreDown as e:
        print(f"{e} CAMS is left out.")
        return []
    end = time.monotonic() + minutes * 60
    out = Path(out) / f"{day}{hour}"
    out.mkdir(parents=True, exist_ok=True)
    date = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
    base = {"date": [f"{date}/{date}"], "time": [f"{hour}:00"], "leadtime_hour": LEADS,
            "type": ["forecast"], "data_format": "netcdf_zip", "area": AREA}
    jobs = [("single", {**base, "variable": _known(SINGLE_LEVEL)}),
            ("level", {**base, "variable": _known(MODEL_LEVEL), "model_level": [SURFACE_MODEL_LEVEL]})]
    written: list[Path] = []
    for tag, request in jobs:
        if not request["variable"]:
            continue
        archive = out / f"cams_{tag}.zip"
        print(f"Requesting {tag}: {request['variable']}", flush=True)
        try:
            deliver(store, request, archive, end)
        except StoreSlow as e:
            print(f"{e} CAMS is left out of this build.")
            return []
        with zipfile.ZipFile(archive) as z:
            for name in z.namelist():
                dest = out / f"cams_{tag}_{Path(name).name}"
                dest.write_bytes(z.read(name))
                written.append(dest)
        archive.unlink()
    (out / "manifest.json").write_text(json.dumps({"run": f"{day}{hour}", "files": [p.name for p in written]}, indent=1))
    return written


def summarize(paths: list[Path]) -> None:
    import netCDF4
    import numpy as np

    for p in paths:
        print(f"\n{p.name}  {p.stat().st_size / 1e6:.1f} MB")
        with netCDF4.Dataset(p) as ds:
            print("   dims:", {k: len(v) for k, v in ds.dimensions.items()})
            for name, v in ds.variables.items():
                if v.ndim < 3:
                    continue
                a = np.ma.filled(v[:].astype("f8"), np.nan)
                print(f"   {name:10s} {getattr(v, 'long_name', '')[:48]:48s} {getattr(v, 'units', ''):12s} "
                      f"shape {a.shape}  min {np.nanmin(a):.3e}  max {np.nanmax(a):.3e}")


# ------------------------------------------------------------------ which run
def run_for(cycle: datetime) -> datetime:
    """The newest CAMS run that ECMWF guarantees before a briefing built from ``cycle``.

    A build starts at least 5 hours after its weather cycle and a CAMS run is guaranteed
    10 hours after its start, so the run must start at least 5 hours before the cycle."""
    t = (cycle - timedelta(hours=5)).replace(minute=0, second=0, microsecond=0)
    return t.replace(hour=12 if t.hour >= 12 else 0)


def map_times(cycle: datetime, days=DAYS) -> dict:
    """{(region key, day): UTC time of the middle of the flight window}."""
    mid = (FLIGHT_WINDOW[0] + FLIGHT_WINDOW[1]) // 2
    return {(d.key, day): local_to_utc(d, day_date(cycle, d, day), mid) for d in CHEM_DOMAINS for day in days}


def window_times(cycle: datetime, days=DAYS) -> dict:
    """{(region key, day, local hour): UTC time} for every hour of every flight window."""
    return {(d.key, day, h): local_to_utc(d, day_date(cycle, d, day), h)
            for d in CHEM_DOMAINS for day in days for h in range(FLIGHT_WINDOW[0], FLIGHT_WINDOW[1] + 1)}


def needed_leads(cycle: datetime, days=DAYS) -> list[int]:
    """The 3-hourly forecast hours on either side of every hour of every flight window."""
    run, out = run_for(cycle), set()
    for when in window_times(cycle, days).values():
        h = (when - run).total_seconds() / 3600
        if 0 <= h <= 120:
            out.update({int(h // 3) * 3, min(120, int(-(-h // 3)) * 3)})
    return sorted(out)


# ------------------------------------------------------------------- reading
def _read(path: Path) -> dict:
    """One CAMS NetCDF file as {"lat", "lon", "times", name: array(time, lat, lon)},
    with latitude and longitude ascending and longitude from -180 to 180."""
    import netCDF4
    import numpy as np

    with netCDF4.Dataset(path) as ds:
        lat = np.asarray(ds["latitude"][:], "f8")
        lon = ((np.asarray(ds["longitude"][:], "f8") + 180.0) % 360.0) - 180.0
        if "valid_time" in ds.variables:
            vt = ds["valid_time"]
            secs = np.asarray(netCDF4.date2num(netCDF4.num2date(np.ravel(vt[:]), vt.units), "seconds since 1970-01-01"))
        else:
            ref, per = ds["forecast_reference_time"], ds["forecast_period"]
            t0 = float(np.ravel(netCDF4.date2num(netCDF4.num2date(np.ravel(ref[:]), ref.units), "seconds since 1970-01-01"))[0])
            unit = getattr(per, "units", "hours").lower()
            secs = t0 + np.ravel(per[:]).astype("f8") * (3600.0 if unit.startswith("hour") else 1.0)
        times = [datetime.fromtimestamp(float(x), UTC) for x in secs]
        jo, io = np.argsort(lat), np.argsort(lon)
        out = {"lat": lat[jo], "lon": lon[io], "times": times}
        for name, v in ds.variables.items():
            if not {"latitude", "longitude"} <= set(v.dimensions) or name in ("latitude", "longitude"):
                continue
            a = np.ma.filled(v[:].astype("f8"), np.nan)
            keep = [k for k, d in enumerate(v.dimensions) if d in ("latitude", "longitude") or a.shape[k] == len(times)]
            a = a.reshape([a.shape[k] for k in keep])
            dims = [v.dimensions[k] for k in keep]
            if len(dims) == 2:                                   # a single time
                a, dims = a[None], ["t"] + dims
            a = np.moveaxis(a, [dims.index("latitude"), dims.index("longitude")], [1, 2])
            out[name] = a[:, jo][:, :, io]
    return out


def load(run: datetime, root: Path | None = None) -> dict | None:
    """The CAMS run on disk: the full download when it is there, else the packed copy."""
    d = Path(root or CAMS_DIR) / f"{run:%Y%m%d%H}"
    full = sorted(p for p in d.glob("cams_*.nc") if p.name != PACK_NAME)
    files = full or ([d / PACK_NAME] if (d / PACK_NAME).exists() else [])
    if not files:
        return None
    out: dict = {}
    for p in files:
        part = _read(p)
        if out and (len(part["times"]) != len(out["times"]) or part["lat"].shape != out["lat"].shape):
            print(f"cams: {p.name} has another grid or time axis, left out")
            continue
        out.update(part)
    out["packed"] = not full
    return out


LOW_SUN = 15.0      # degrees above the horizon; below this the mixing layer is shallow or gone


def sun_deg(dom, when: datetime) -> float:
    """Height of the sun over the middle of a region, in degrees.

    Near-surface ammonia in the models is several times higher in the shallow layer of early morning
    and evening than in the mixed afternoon. An hour filled in between a midday step and one taken
    with the sun low or down is pulled toward that higher value, and the page says so.
    """
    import numpy as np
    from .current import cos_zenith

    w, e, s, n = dom.extent
    return float(np.degrees(np.arcsin(np.clip(cos_zenith(when, (w + e) / 2, (s + n) / 2), -1, 1))))


def fields_at(data: dict, when: datetime) -> dict | None:
    """Plotting units at one time, interpolated between forecast steps:
    ppb near the surface, 10^15 molecules per cm2 for columns, micrograms per m3 for PM2.5."""
    import numpy as np

    times = data["times"]
    after = next((k for k, t in enumerate(times) if t >= when), None)
    if after is None or (after == 0 and times[0] != when):
        return None
    before = after if times[after] == when else after - 1
    span = (times[after] - times[before]).total_seconds()
    if span > 3 * 3600 + 1:                                      # a gap in a packed copy
        return None
    w = 0.0 if span == 0 else (when - times[before]).total_seconds() / span
    at = lambda name: (1 - w) * data[name][before] + w * data[name][after]
    out = {"lat": data["lat"].astype("f4"), "lon": data["lon"].astype("f4"), "steps": sorted({before, after}),
           "between": [times[before], times[after]]}
    for name in SURFACE:
        if name in data:
            out[name] = (at(name) * M_AIR / MOLAR[name] * 1e9).astype("f4")
    if "no" in out and "no2" in out:
        out["nox"] = out["no"] + out["no2"]
    for name, gas in COLUMNS.items():
        if name in data:
            out[gas + "_col"] = (at(name) * AVOGADRO / (MOLAR[gas] * 1e-3) / 1e4 / 1e15).astype("f4")
    if "pm2p5" in data:
        out["pm25"] = (at("pm2p5") * 1e9).astype("f4")
    if "duaod550" in data:
        out["dust_aod"] = at("duaod550").astype("f4")
    return out


# ------------------------------------------------------- pack for a build log
def pack(cycle: datetime, root: Path | None = None, days=DAYS) -> Path | None:
    """Write the hours the maps need, over both regions, as one small NetCDF file.
    Values keep 4 significant digits, which is far finer than any map or table here shows."""
    import netCDF4
    import numpy as np

    run = run_for(cycle)
    data = load(run, root)
    if data is None or data.get("packed"):
        print(f"cams pack: no full download of the {run:%HZ %-d %b} run on disk")
        return None
    leads = set(needed_leads(cycle, days))
    keep = [k for k, t in enumerate(data["times"]) if round((t - run).total_seconds() / 3600) in leads]
    w, e, s, n = PACK_BOX
    j = np.where((data["lat"] >= s) & (data["lat"] <= n))[0]
    i = np.where((data["lon"] >= w) & (data["lon"] <= e))[0]
    path = Path(root or CAMS_DIR) / f"{run:%Y%m%d%H}" / PACK_NAME
    with netCDF4.Dataset(path, "w") as ds:
        ds.createDimension("forecast_period", len(keep))
        ds.createDimension("latitude", len(j))
        ds.createDimension("longitude", len(i))
        ds.run = f"{run:%Y%m%d%H}"
        ds.note = "Subset of an ECMWF CAMS global composition forecast, 4 significant digits."
        v = ds.createVariable("valid_time", "i8", ("forecast_period",))
        v.units = "seconds since 1970-01-01"
        v[:] = [int(data["times"][k].timestamp()) for k in keep]
        for name, vals in (("latitude", data["lat"][j]), ("longitude", data["lon"][i])):
            ds.createVariable(name, "f4", (name,))[:] = vals
        for name in (*SURFACE, *COLUMNS, *EXTRA):
            if name not in data:
                continue
            a = data[name][keep][:, j][:, :, i]
            with np.errstate(divide="ignore", invalid="ignore"):
                mag = np.where(a != 0, np.floor(np.log10(np.abs(a))), 0)
            a = np.where(np.isfinite(a), np.round(a / 10.0 ** mag, 3) * 10.0 ** mag, np.nan)
            opts = dict(zlib=True, complevel=9, shuffle=True)
            try:
                var = ds.createVariable(name, "f4", ("forecast_period", "latitude", "longitude"),
                                        significant_digits=4, **opts)
            except (TypeError, ValueError, RuntimeError):
                var = ds.createVariable(name, "f4", ("forecast_period", "latitude", "longitude"), **opts)
            var[:] = a
    return path


def print_pack(path: Path) -> None:
    """Print a packed file to the log as base64 between two marker lines."""
    raw = path.read_bytes()
    text = base64.b64encode(raw).decode()
    print(f"{PACK_MARK} BEGIN {path.parent.name} {len(raw)}")
    for k in range(0, len(text), 120):
        print(text[k:k + 120])
    print(f"{PACK_MARK} END")


def unpack(cycle: datetime, log: Path, root: Path | None = None) -> Path | None:
    """Read a packed file back out of a saved build log."""
    lines = log.read_text(errors="replace").splitlines()
    clean = [re.sub(r"^\S*\d{4}-\d\d-\d\dT[\d:.]+Z ", "", ln).strip() for ln in lines]
    try:
        a = next(k for k, ln in enumerate(clean) if ln.startswith(PACK_MARK + " BEGIN"))
        b = next(k for k, ln in enumerate(clean) if ln.startswith(PACK_MARK + " END") and k > a)
    except StopIteration:
        print("cams unpack: no packed file in this log")
        return None
    _, _, run, size = clean[a].split()
    raw = base64.b64decode("".join(clean[a + 1:b]))
    if len(raw) != int(size):
        print(f"cams unpack: {len(raw)} bytes read, {size} expected, so the copy is not used")
        return None
    if run != f"{run_for(cycle):%Y%m%d%H}":
        print(f"cams unpack: the log holds run {run}, this cycle wants {run_for(cycle):%Y%m%d%H}")
    path = Path(root or CAMS_DIR) / run / PACK_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return path


# -------------------------------------------------------------------- figure
def _grid(dom: Domain, f: dict, name: str):
    import numpy as np

    from .icing import Grid

    w, e, s, n = dom.extent
    j = np.where((f["lat"] >= s - 0.6) & (f["lat"] <= n + 0.6))[0]
    i = np.where((f["lon"] >= w - 0.6) & (f["lon"] <= e + 0.6))[0]
    lon, lat = np.meshgrid(f["lon"][i], f["lat"][j])
    return Grid(f"{name}{len(i)}x{len(j)}", dom, lon, lat, (j[0], j[-1] + 1, i[0], i[-1] + 1)), (j, i)


def numbers(dom: Domain, f: dict) -> dict:
    """Mean and highest value in each flight area. A box smaller than the grid takes its nearest point."""
    import numpy as np

    grid, (j, i) = _grid(dom, f, "cams")
    out = {}
    for t in dom.areas:
        w, e, s, n = t.box
        m = (grid.lon >= w) & (grid.lon <= e) & (grid.lat >= s) & (grid.lat <= n)
        if not m.any():
            d2 = (grid.lon - (w + e) / 2) ** 2 + (grid.lat - (s + n) / 2) ** 2
            m = d2 == d2.min()
        row = {"points": int(m.sum())}
        for k in ("nh3", "nox", "hno3", "nh3_col", "no2_col", "pm25"):
            if k in f:
                a = f[k][np.ix_(j, i)][m]
                row[k], row[k + "_max"] = float(np.nanmean(a)), float(np.nanmax(a))
        out[t.key] = row
    return out


def compare_figure(dom: Domain, cf: dict | None, ca: dict, when: datetime, out: Path):
    """Four maps in a row: ammonia in GEOS-CF and CAMS, then NO + NO2 in both, each pair on one colour scale."""
    import numpy as np

    from . import chem as C, maps as M

    kinds = [("nh3", "ammonia", C.NH3_CMAP, C.NH3_NORM, C.NH3_LEVELS, "NH3 near the surface, ppb"),
             ("nox", "NO + NO2", C.NOX_CMAP, C.NOX_NORM, C.NOX_LEVELS, "NO + NO2 near the surface, ppb")]
    models = [("GEOS-CF", cf, C.cf_grid(dom, cf) if cf is not None else None),
              ("CAMS", ca, _grid(dom, ca, "cams"))]
    L = M.Layout(dom, 4, key_h=1.06, bar_y=0.5)
    for c, (name, word, cmap, norm, levels, unit) in enumerate(kinds):
        for m, (model, f, g) in enumerate(models):
            ax = L.axes[c * 2 + m]
            M.base(ax, dom, labels=(c == 0 and m == 0), lw=0.8)
            have = f is not None and name in f
            if have:
                grid, ji = g
                M.fill(ax, grid, f[name][np.ix_(*ji)], cmap, norm, mask_below=levels[0])
            M.tag(ax, f"{model} · {word}", None if have else "no data")
        tk = levels[::2] if len(levels) > 8 else levels
        L.bar(0.012 + c * 0.499, 0.26, cmap, norm, unit, ticks=tk, ticklabels=[f"{v:g}" for v in tk])
    a, b = ca["between"]
    how = f"its {a:%HZ} step" if a == b else f"between its {a:%HZ} and {b:%HZ} steps"
    L.note(f"Both for {fmt_local(dom, when)}, lowest model level. GEOS-CF (NASA): mean of the hour from then, 0.25°. "
           f"CAMS (ECMWF): {how}, 0.4°.")
    return M.save(L.fig, out)


def _frame(job) -> str:
    """Draw one hourly two-model map in a worker process."""
    from . import style as S

    key, cf, ca, when, out = job
    S.setup()
    return str(compare_figure(DOMAINS[key], cf, ca, when, Path(out)))


# --------------------------------------------------------------------- build
def build(cycle: datetime, out: Path, days=DAYS) -> dict:
    """Add a two-model figure per day and a ``cams`` block to brief.json."""
    run = run_for(cycle)
    brief_file = out / "brief.json"
    brief = json.loads(brief_file.read_text())
    for dom in CHEM_DOMAINS:
        info = brief["domains"][dom.key]
        info["figures"] = [f for f in info["figures"] if not f["id"].startswith("cams_")]
    block = {"run": f"{run:%HZ %-d %b}", "status": "ok", "domains": {d.key: {"days": {}} for d in CHEM_DOMAINS}}

    data = load(run)
    if data is None and key():
        try:
            fetch(f"{run:%Y%m%d}", f"{run:%H}", CAMS_DIR)
            data = load(run)
        except Exception as e:  # noqa: BLE001
            print(f"cams: download failed ({type(e).__name__}: {e})")
    if data is None:
        block["status"] = "no key" if not key() else "download failed"
        print(f"cams: no data for the {block['run']} run ({block['status']}), so CAMS is left out")
        brief["cams"] = block
        brief_file.write_text(json.dumps(brief, indent=1))
        return block
    block["packed"] = bool(data.get("packed"))

    from . import chem as C, style as S

    S.setup()
    # Use the GEOS-CF run the chemistry step already read: its fields are cached on disk, so the
    # comparison shows the same run as the nitrogen maps and survives NASA's server dropping out.
    seen = (brief.get("chem") or {}).get("geoscf")
    try:
        if seen:
            t0, nt = datetime.strptime(seen["first"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=UTC), int(seen["hours"])
        else:
            t0, nt = C.cf_axis(C.COLLS["chm"][0])
        cf_run = (t0 - timedelta(minutes=30)).strftime("%HZ %-d %b")
    except Exception as e:  # noqa: BLE001
        print(f"cams: GEOS-CF not reachable for the comparison ({type(e).__name__}: {e})")
        t0, nt, cf_run = None, 0, None
    hours = list(range(FLIGHT_WINDOW[0], FLIGHT_WINDOW[1] + 1))
    mid = (FLIGHT_WINDOW[0] + FLIGHT_WINDOW[1]) // 2
    times = window_times(cycle, days)
    for dom in CHEM_DOMAINS:                                   # the day's own map is now the middle hour's file
        for old in (out / dom.key).glob("cams_d*.png"):
            old.unlink()
    # GEOS-CF for every hour of the windows. The chemistry step has usually cached them all; whatever is
    # missing is asked for here, once, and after that only the cache is read.
    if t0 is not None:
        at = [t + timedelta(minutes=30) for t in times.values()]
        got = C.cf_prefetch({"chm": at, "xgc": at, "met": at}, t0, nt)
        print("cams: GEOS-CF hours on disk: " + ", ".join(f"{k} {a} of {b}" for k, (a, b) in got.items()), flush=True)
    jobs = []
    for day in days:
        for dom in CHEM_DOMAINS:
            info = brief["domains"][dom.key]
            if day > len(info["days"]):
                continue
            label = info["days"][day - 1]["label"]
            frames, entries = [], {}
            for h in hours:
                when = times[(dom.key, day, h)]
                ca = fields_at(data, when)
                if ca is None:
                    continue
                cf = C.cf_fields(when + timedelta(minutes=30), t0, nt, cached_only=True) if t0 is not None else None
                clock = fmt_local(dom, when, with_day=False)
                fid = f"cams_d{day}_h{h:02d}"
                jobs.append((dom.key, cf, ca, when, str(out / dom.key / f"{fid}.png")))
                src = f"ECMWF CAMS, {block['run']} run, 0.4 degree" + (f"; NASA GEOS-CF, {cf_run} run, 0.25 degree" if cf else "")
                entries[h] = {"id": fid, "group": "Chemistry by hour", "title": f"Nitrogen species in two models, {label}, {clock}",
                              "source": src, "note": "Where both models put high values, the forecast is on firmer ground.",
                              "file": f"{dom.key}/{fid}.png"}
                a, b = ca["between"]
                fr = {"h": h, "clock": clock, "time": fmt_local(dom, when), "fig": fid, "cams": numbers(dom, ca),
                      "cams_step": f"{a:%HZ}" if a == b else f"{a:%HZ} and {b:%HZ}", "between": a != b}
                low = [t for t in (a, b) if a != b and sun_deg(dom, t) < LOW_SUN]
                if low:                                   # an hour filled in from a step near sunrise, sunset or dark
                    fr["low_sun"] = " and ".join(f"{t:%HZ}" for t in low)
                if cf:
                    fr["geoscf"] = {k: {n: v[n] for n in ("nh3", "nox", "nh3_col", "pbl") if n in v}
                                    for k, v in C.cf_numbers(dom, cf).items()}
                frames.append(fr)
            if not frames:
                continue
            m = min(range(len(frames)), key=lambda k: abs(frames[k]["h"] - mid))
            info["figures"] += list(entries.values())
            info["figures"].append({**entries[frames[m]["h"]], "id": f"cams_d{day}", "group": "Chemistry",
                                    "title": f"Nitrogen species in two models, {label}"})
            rec = {"label": label, "time": frames[m]["time"], "cams": frames[m]["cams"], "hours": frames, "mid": m}
            if "geoscf" in frames[m]:
                rec["geoscf"] = frames[m]["geoscf"]
            block["domains"][dom.key]["days"][str(day)] = rec
        print(f"cams day {day}: done", flush=True)
    C._pool(_frame, jobs)
    print(f"cams: {len(jobs)} hourly maps drawn", flush=True)
    brief["cams"] = block
    brief_file.write_text(json.dumps(brief, indent=1))
    return block


def _cycle(text: str) -> datetime:
    return datetime.strptime(text, "%Y%m%d%H").replace(tzinfo=UTC)


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("check", "queue", "fetch", "fetch-cycle", "build", "pack", "unpack"):
        print(__doc__)
        return 2
    if argv[0] == "check":
        return check()
    if argv[0] == "queue":
        return show_queue()
    if argv[0] == "build":
        build(_cycle(argv[1]), Path(argv[2]))
        return 0
    if argv[0] == "fetch-cycle":
        run = run_for(_cycle(argv[1]))
        if complete(CAMS_DIR / f"{run:%Y%m%d%H}"):
            print(f"The {run:%HZ %-d %b} CAMS run is already on disk, so nothing is asked of the store.")
        else:
            files = fetch(f"{run:%Y%m%d}", f"{run:%H}", CAMS_DIR)
            if files:
                summarize(files)
        return 0
    if argv[0] == "pack":
        p = pack(_cycle(argv[1]))
        if p:
            print_pack(p)
        return 0
    if argv[0] == "unpack":
        p = unpack(_cycle(argv[1]), Path(argv[2]))
        print(f"wrote {p}" if p else "nothing written")
        return 0 if p else 1
    day, hour, out = argv[1], argv[2], argv[3]
    files = fetch(day, hour, out)
    if files:
        summarize(files)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
