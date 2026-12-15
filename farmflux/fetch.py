"""Download GRIB2 messages by byte range, decode them and crop to each domain.

Output: one compressed .npz per model, cycle, forecast hour and domain under
``data/<model>/<cycle>/``. A second run skips files that already exist.
"""
from __future__ import annotations

import json
import os
import random
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import numpy as np
import requests

from .config import DOMAINS, Domain
from .sources import MODELS, Model

DATA = Path(os.environ.get("FARMFLUX_DATA", Path(__file__).resolve().parent.parent / "data"))
_local = threading.local()
MARGIN_DEG = 0.6


def _session() -> requests.Session:
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()
        s.headers["User-Agent"] = "forecast-dashboard/0.1"
        _local.s = s
    return s


# A host that keeps answering "slow down" (HTTP 503) after every retry is having a bad hour.
# After GIVE_UP_AFTER requests in a row end that way, later requests to it fail at once, so one
# throttled source costs a few minutes instead of the whole build.
GIVE_UP_AFTER = 3
_throttled: dict[str, int] = {}
# The same for a host that cannot be reached at all (no route, refused, no answer to the connection
# attempt). One build lost 20 minutes waiting on a server that had stopped answering its machine.
DOWN_AFTER = 2
CONNECT_TIMEOUT = 15          # seconds to wait for a connection; the read timeout is per request
_down: dict[str, int] = {}


# A second copy of the same files. ECMWF publishes its open data to AWS and to Google Cloud. On busy
# afternoons the AWS bucket answers most requests with HTTP 503 for hours; the Google copy then still serves.
MIRRORS = {"https://ecmwf-forecasts.s3.amazonaws.com/": "https://storage.googleapis.com/ecmwf-open-data/"}


def mirror(url: str) -> str | None:
    for first, second in MIRRORS.items():
        if url.startswith(first):
            return second + url[len(first):]
    return None


def http_get(url: str, headers: dict | None = None, tries: int = 7, timeout: int = 90) -> bytes:
    """GET with retries. A file that has a second copy is asked for there after two refusals."""
    alt = mirror(url)
    if alt is None:
        return _get(url, headers, tries, timeout)
    try:
        return _get(url, headers, min(tries, 2), timeout)
    except FileNotFoundError:
        raise
    except Exception as first:  # noqa: BLE001  throttled or unreachable: the second copy
        try:
            return _get(alt, headers, tries, timeout)
        except FileNotFoundError:
            raise first from None


def _get(url: str, headers: dict | None, tries: int, timeout: int) -> bytes:
    host = url.split("/")[2] if "://" in url else ""
    if _throttled.get(host, 0) >= GIVE_UP_AFTER:
        raise RuntimeError(f"503 {url} (host is throttling, not retried)")
    if _down.get(host, 0) >= DOWN_AFTER:
        raise RuntimeError(f"{url} (host could not be reached, not retried)")
    last, slow, cut = None, False, False
    for k in range(tries):
        try:
            r = _session().get(url, headers=headers, timeout=(CONNECT_TIMEOUT, timeout))
            if r.status_code in (200, 206):
                _throttled[host] = _down[host] = 0
                return r.content
            if r.status_code in (403, 404):
                raise FileNotFoundError(f"{r.status_code} {url}")
            last, slow, cut = RuntimeError(f"{r.status_code} {url}"), r.status_code == 503, False
        except FileNotFoundError:
            raise
        except requests.ConnectionError as e:  # could not connect, or the connection was cut
            last, slow, cut = e, False, True
        except Exception as e:  # other network hiccup: retry
            last, slow, cut = e, False, False
        if k < tries - 1:
            time.sleep(1.5 * (k + 1) + random.random() * 2)   # 503 "slow down" needs patience
    if slow:
        _throttled[host] = _throttled.get(host, 0) + 1
    if cut:
        _down[host] = _down.get(host, 0) + 1
    raise last


def exists(url: str, tries: int = 6, pause: float = 2.0) -> bool:
    """True when the file is on the server.

    "Not found" is a final answer. A throttled answer (HTTP 503) or a dropped connection says nothing
    about the file, so it is asked again a few times before giving up; otherwise a busy server would
    make a run that is there look missing.
    """
    def head(u: str) -> int:
        try:
            return _session().head(u, timeout=(CONNECT_TIMEOUT, 30)).status_code
        except Exception:  # noqa: BLE001
            return 0

    alt = mirror(url)
    for k in range(tries):
        code = head(url)
        if code == 200:
            return True
        if code in (403, 404):
            return False
        if alt and head(alt) == 200:          # the first copy is busy, the second has the file
            return True
        if k < tries - 1:
            time.sleep(pause * (k + 1) + random.random() * pause)
    return False


# ------------------------------------------------------------------ index files
def _ranges_ncep(text: str, patterns: dict, fh: int) -> dict:
    rows = []
    for line in text.splitlines():
        p = line.split(":", 2)
        if len(p) == 3:
            rows.append((int(p[1]), ":" + p[2]))
    sub = {"fh": fh, "fh1": fh - 1, "fh6": fh - 6}
    out = {}
    for name, pats in patterns.items():
        pats = [p.format(**sub) for p in pats]
        for i, (off, txt) in enumerate(rows):
            if all(p in txt for p in pats):
                end = rows[i + 1][0] - 1 if i + 1 < len(rows) else None
                out[name] = (off, end)
                break
    return out


def _ranges_ecmwf(text: str, patterns: dict) -> dict:
    out = {}
    rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    for name, want in patterns.items():
        for r in rows:
            if all(str(r.get(k)) == str(v) for k, v in want.items()):
                out[name] = (r["_offset"], r["_offset"] + r["_length"] - 1)
                break
    return out


def message_ranges(model: Model, cycle: datetime, fh: int, patterns: dict, **kw) -> dict:
    text = http_get(model.idx_url(cycle, fh, **kw)).decode()
    if model.kind == "ecmwf":
        return _ranges_ecmwf(text, patterns)
    return _ranges_ncep(text, patterns, fh)


def fetch_messages(url: str, ranges: dict, threads: int = 8) -> dict:
    def one(item):
        name, (a, b) = item
        hdr = {"Range": f"bytes={a}-{'' if b is None else b}"}
        return name, http_get(url, headers=hdr)

    with ThreadPoolExecutor(threads) as ex:
        return dict(ex.map(one, ranges.items()))


# ---------------------------------------------------------------------- decode
def decode(msg: bytes, want_latlon: bool = False):
    import eccodes as ec

    gid = ec.codes_new_from_message(msg)
    try:
        nx = ec.codes_get(gid, "Ni") if ec.codes_is_defined(gid, "Ni") else ec.codes_get(gid, "Nx")
        ny = ec.codes_get(gid, "Nj") if ec.codes_is_defined(gid, "Nj") else ec.codes_get(gid, "Ny")
        ec.codes_set(gid, "missingValue", 9.999e20)
        v = ec.codes_get_values(gid).astype("f4").reshape(ny, nx)
        v[v > 9.0e20] = np.nan
        # precipitation arrives in metres from some centres: keep everything in mm
        if ec.codes_get(gid, "shortName") in ("tp", "cp", "lsp") and ec.codes_get(gid, "units") == "m":
            v *= 1000.0
        if not want_latlon:
            return v
        lat = ec.codes_get_array(gid, "latitudes").astype("f4").reshape(ny, nx)
        lon = ec.codes_get_array(gid, "longitudes").astype("f4").reshape(ny, nx)
        lon = np.where(lon > 180, lon - 360, lon)
        return v, lat, lon
    finally:
        ec.codes_release(gid)


def _crop_slices(lat, lon, dom: Domain):
    w, e, s, n = dom.extent
    mg = dom.margin
    m = (lon >= w - mg) & (lon <= e + mg) & (lat >= s - mg) & (lat <= n + mg)
    rows = np.where(m.any(axis=1))[0]
    cols = np.where(m.any(axis=0))[0]
    return int(rows[0]), int(rows[-1]) + 1, int(cols[0]), int(cols[-1]) + 1


def grid_file(model: Model, dom: Domain) -> Path:
    return DATA / model.key / f"grid_{dom.key}.npz"


def ensure_grid(model: Model, cycle: datetime, fh: int, domains, **kw) -> dict:
    """Latitude, longitude, crop window and terrain for each domain (cached)."""
    need = [d for d in domains if not grid_file(model, d).exists()]
    if need:
        first = dict(list(model.fields.items())[:1])
        pats = {**first, **model.static}
        rng = message_ranges(model, cycle, fh, pats, **kw)
        msgs = fetch_messages(model.url(cycle, fh, **kw), rng)
        name0 = list(first)[0]
        _, lat, lon = decode(msgs[name0], want_latlon=True)
        orog = decode(msgs["orog"]) if "orog" in msgs else None
        for d in need:
            j0, j1, i0, i1 = _crop_slices(lat, lon, d)
            grid_file(model, d).parent.mkdir(parents=True, exist_ok=True)
            np.savez_compressed(
                grid_file(model, d),
                lat=lat[j0:j1, i0:i1], lon=lon[j0:j1, i0:i1], win=np.array([j0, j1, i0, i1]),
                orog=(orog[j0:j1, i0:i1] if orog is not None else np.zeros((j1 - j0, i1 - i0), "f4")),
            )
    return {d.key: np.load(grid_file(model, d)) for d in domains}


def hour_file(model: Model, cycle: datetime, fh: int, dom: Domain, tag: str = "") -> Path:
    return DATA / model.key / cycle.strftime("%Y%m%d%H") / f"f{fh:03d}{tag}_{dom.key}.npz"


def process_hour(model_key: str, cycle: datetime, fh: int, dom_keys, names=None, tag: str = "",
                 deadline: float | None = None, **kw) -> str:
    """Fetch, decode, crop and save one forecast hour. Returns a short status line.

    ``deadline`` (seconds since the epoch) is when this source's time is up: an hour that has not
    started by then is reported as skipped instead of asked for."""
    model = MODELS[model_key]
    doms = [DOMAINS[k] for k in dom_keys]
    todo = [d for d in doms if not hour_file(model, cycle, fh, d, tag).exists()]
    if not todo:
        return f"{model_key} f{fh:03d}{tag} cached"
    if deadline is not None and time.time() > deadline:
        return f"{model_key} f{fh:03d}{tag} ERROR skipped: the time allowed for this source was used up"
    pats = model.fields if names is None else {k: v for k, v in model.fields.items() if k in names}
    try:
        rng = message_ranges(model, cycle, fh, pats, **kw)
    except FileNotFoundError:
        return f"{model_key} f{fh:03d}{tag} MISSING"
    msgs = fetch_messages(model.url(cycle, fh, **kw), rng, threads=2 if model.kind == "ecmwf" else 8)
    grids = {d.key: np.load(grid_file(model, d))["win"] for d in todo}
    arrs = {name: decode(b) for name, b in msgs.items()}
    for d in todo:
        j0, j1, i0, i1 = grids[d.key]
        out = {name: a[j0:j1, i0:i1] for name, a in arrs.items()}
        f = hour_file(model, cycle, fh, d, tag)
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.parent / (f.stem + ".tmp.npz")
        np.savez_compressed(tmp, **out)
        os.replace(tmp, f)
    miss = sorted(set(pats) - set(arrs))
    return f"{model_key} f{fh:03d}{tag} ok {len(arrs)} fields" + (f" (no {','.join(miss)})" if miss else "")


def fetch_model(model_key: str, cycle: datetime, hours, dom_keys=("midwest", "california"),
                names=None, workers: int = 4, tag: str = "", verbose: bool = True, budget: float | None = None,
                **kw) -> list[str]:
    """Fetch every hour of one model run. ``budget`` is the number of seconds after which hours that
    have not started are skipped, so a throttled source cannot hold up the whole build."""
    model = MODELS[model_key]
    hours = list(hours)
    if not hours:
        return []
    doms = [DOMAINS[k] for k in dom_keys]
    try:
        ensure_grid(model, cycle, hours[0], doms, **kw)
    except Exception as e:  # the source is down or throttled: report it and let the build go on without this model
        print(f"[{model_key}{tag}] not available: {type(e).__name__}: {e}")
        return [f"{model_key} f{fh:03d}{tag} ERROR {type(e).__name__}: {e}" for fh in hours]
    out = []
    t0 = time.time()
    deadline = t0 + budget if budget else None
    if model.kind == "ecmwf":      # this bucket throttles parallel readers
        workers = min(workers, 2)
    with ProcessPoolExecutor(workers) as ex:
        futs = {ex.submit(process_hour, model_key, cycle, fh, dom_keys, names, tag, deadline, **kw): fh for fh in hours}
        for f in as_completed(futs):
            try:
                out.append(f.result())
            except Exception as e:  # keep going: one bad hour should not stop a run
                out.append(f"{model_key} f{futs[f]:03d}{tag} ERROR {type(e).__name__}: {e}")
    if verbose:
        bad = [s for s in out if "ERROR" in s or "MISSING" in s or "(no " in s]
        print(f"[{model_key}{tag}] {len(out)} hours in {time.time() - t0:.0f}s; issues: {len(bad)}")
        for s in sorted(bad)[:8]:
            print("   ", s)
    return out


def latest_cycle(model_key: str, not_after: datetime, every_h: int = 6, need_fh: int = 0, back: int = 6, **kw):
    """Newest cycle at or before ``not_after`` whose file for ``need_fh`` exists."""
    from datetime import timedelta

    model = MODELS[model_key]
    c = not_after.replace(minute=0, second=0, microsecond=0)
    c = c.replace(hour=(c.hour // every_h) * every_h)
    for _ in range(back):
        if exists(model.idx_url(c, need_fh, **kw)):
            return c
        c -= timedelta(hours=every_h)
    return None
