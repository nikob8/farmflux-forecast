"""Satellite check: NO2 and formaldehyde seen by TEMPO and TROPOMI beside GEOS-CF and CAMS.

    python -m farmflux.satcheck build out/2026121512                  # newest complete satellite day
    python -m farmflux.satcheck build out/2026121512 --day 20261214   # a chosen day
    python -m farmflux.satcheck fetch-cams [--day 20261214]           # needs ADS_API_KEY
    python -m farmflux.satcheck day                                   # print the newest complete satellite day
    python -m farmflux.satcheck pack-cams [--day 20261214]            # print the CAMS columns to a log
    python -m farmflux.satcheck unpack-cams job.log                   # read them back from a saved log

Adds the figures ``sat_no2`` and ``sat_hcho`` to each region's "Chemistry" group and a
``satcheck`` block to brief.json. Everything is a vertical column in 10^15 molecules per cm2,
for the early-afternoon TROPOMI pass of one day:

* TEMPO (NASA and the Smithsonian Astrophysical Observatory; geostationary, one scan an hour in
  daylight). Near-real-time level 3 grids at 0.02 degree, read as numbers from NASA's Earthdata
  GIS image services. No login. NASA has already removed poor retrievals (quality flag, cloud
  fraction above 0.5, sun lower than 10 degrees above the horizon). The service keeps two days.
* TROPOMI (ESA Sentinel-5P; one pass a day near 13:30 local solar time). Near-real-time level 2
  from the Sentinel-5P open data on AWS, as GeoTIFF at 0.035 degree. No login. Pixels are kept
  when the quality value is above 0.75 for NO2 and above 0.5 for formaldehyde.
* GEOS-CF (NASA): tropospheric columns, the mean of the hour that holds the pass. From the newest
  forecast when it covers that hour, otherwise from the analysis series.
* CAMS (ECMWF): formaldehyde as the total column. CAMS has no tropospheric NO2 column, so its
  whole-atmosphere column is used with the part above 200 hPa taken off; that part is summed from
  CAMS's own NO2 on pressure levels (see ``cams_columns``). Needs the ADS key.

The satellite columns are used as delivered: no averaging kernels are applied to the models.
"""
from __future__ import annotations

import base64
import io
import json
import re
import sys
import zipfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode

import numpy as np

from . import fetch
from .config import CHEM_DOMAINS, UTC, Domain, fmt_local

BOX = (-127.0, -84.0, 26.0, 51.0)               # west, east, south, north: both regions
SAT_DIR = fetch.DATA / "satcheck"

GIS = "https://gis.earthdata.nasa.gov/portal/rest/services"
TEMPO = {
    "no2": GIS + "/C3685668637-LARC_CLOUD/TEMPO_NO2_L3_NRT_V02_HOURLY_TROPOSPHERIC_VERTICAL_COLUMN/ImageServer",
    "hcho": GIS + "/C3685668680-LARC_CLOUD/TEMPO_HCHO_L3_NRT_V02_HOURLY_VERTICAL_COLUMN/ImageServer",
}
TEMPO_RES = 0.02
S5P = "https://meeo-s5p.s3.eu-central-1.amazonaws.com/"
TROPOMI = {      # product folder, file ending, lowest quality value kept (0 to 100)
    "no2": ("L2__NO2___", "PRODUCT_nitrogendioxide_tropospheric_column_4326.tif", 75),
    "hcho": ("L2__HCHO__", "PRODUCT_formaldehyde_tropospheric_vertical_column_4326.tif", 50),
}
QA_END = "PRODUCT_qa_value_4326.tif"
PASS_HOURS = (16, 24)                            # UTC hours of the day in which a pass can touch the lower 48
MOL_M2 = 6.02214076e4                            # mol per m2 to 10^15 molecules per cm2

CF = "https://opendap.nccs.nasa.gov/dods/gmao/geos-cf/v2/{kind}/xgc_tavg_1hr_glo_L1440x721_slv{tail}"
CF_NAMES = {"no2": "tropcol_no2", "hcho": "tropcol_hcho"}

CAMS_SINGLE = ["total_column_formaldehyde", "surface_pressure", "total_column_nitrogen_dioxide"]
CAMS_LEVELS = ["1000", "950", "925", "900", "850", "800", "700", "600", "500", "400", "300", "250", "200",
               "150", "100", "70", "50", "30", "20", "10", "7", "5", "3", "2", "1"]           # hPa
TROP_TOP = 20000.0                               # Pa: what lies above this level counts as stratosphere
CAMS_LEADS = ["15", "18", "21", "24"]
CAMS_FILE = "cams_columns.npz"
PACK_MARK = "FARMFLUX-SATCHECK-CAMS"
G0, AVOGADRO = 9.80665, 6.02214076e23
M_NO2, M_HCHO = 46.0055e-3, 30.026e-3            # kg per mol

# One hue per gas, light to dark: NO2 keeps the orange-brown of the other nitrogen-oxide maps,
# formaldehyde gets a blue-green that no other chemistry map uses.
KINDS = {
    "no2": {"word": "NO2", "name": "nitrogen dioxide", "res": 0.1, "levels": [0.5, 1, 1.5, 2, 3, 4, 6, 10],
            "stops": ["#fbeee0", "#f2c18c", "#e0823c", "#a8451d", "#5c1c10"],
            "unit": "NO2 in the troposphere, 10¹⁵ molecules per cm²"},
    "hcho": {"word": "HCHO", "name": "formaldehyde", "res": 0.25, "levels": [1, 2, 3, 4, 6, 8, 12, 16],
             "stops": ["#e4f2f1", "#a5d6d2", "#4fa7a6", "#1c6f78", "#0c3c4c"],
             "unit": "Formaldehyde column, 10¹⁵ molecules per cm²"},
}
NO_DATA = "#c3c9d1"
MIN_COVER = 30.0                                 # % of a flight area a satellite must see for its mean to be shown


# --------------------------------------------------------------- common grid
class Cells:
    """A regular grid over BOX on which both satellites are averaged."""

    def __init__(self, res: float):
        self.res = res
        self.nx = int(round((BOX[1] - BOX[0]) / res))
        self.ny = int(round((BOX[3] - BOX[2]) / res))
        self.lon = BOX[0] + res * (np.arange(self.nx) + 0.5)
        self.lat = BOX[2] + res * (np.arange(self.ny) + 0.5)

    def index(self, lon, lat):
        i = np.floor((np.asarray(lon) - BOX[0]) / self.res).astype(int)
        j = np.floor((np.asarray(lat) - BOX[2]) / self.res).astype(int)
        return j, i, (i >= 0) & (i < self.nx) & (j >= 0) & (j < self.ny)

    def nearest(self, lat, lon, a):
        """A model field on its own regular grid, sampled at the centre of every cell."""
        j = np.clip(np.round((self.lat - lat[0]) / (lat[1] - lat[0])).astype(int), 0, len(lat) - 1)
        i = np.clip(np.round((self.lon - lon[0]) / (lon[1] - lon[0])).astype(int), 0, len(lon) - 1)
        return np.asarray(a)[np.ix_(j, i)]

    def grid(self, dom: Domain) -> tuple:
        from .icing import Grid          # here, so the CAMS commands run without the map libraries

        w, e, s, n = dom.extent
        j = np.where((self.lat >= s - 0.6) & (self.lat <= n + 0.6))[0]
        i = np.where((self.lon >= w - 0.6) & (self.lon <= e + 0.6))[0]
        lon, lat = np.meshgrid(self.lon[i], self.lat[j])
        return Grid(f"sat{self.res}", dom, lon, lat, (j[0], j[-1] + 1, i[0], i[-1] + 1)), (j, i)


def sat_day(now: datetime) -> datetime:
    """The newest day whose afternoon passes are complete in both near-real-time feeds:
    the California pass ends near 22 UTC and the files follow about three hours later.

    The answer changes at 01:30 UTC. A build that downloads CAMS in one step and draws in a later
    one must ask once and pass the day on (``--day``), or the two steps can straddle that minute
    and work on different days."""
    d = now.astimezone(UTC) - timedelta(hours=25, minutes=30)
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def nominal_pass(dom: Domain, day: datetime) -> datetime:
    """13:30 local solar time at the middle of the region."""
    return day + timedelta(hours=13.5 - dom.lon0 / 15.0)


# --------------------------------------------------------------------- TEMPO
def tempo_slices(kind: str) -> list[tuple[int, datetime]]:
    """(slice id, start of the hourly scan) for every scan the service holds."""
    j = json.loads(fetch.http_get(TEMPO[kind] + "/slices?f=json", tries=4, timeout=90))
    out = []
    for s in j.get("slices", []):
        v = s["multidimensionalDefinition"][0]["values"][0]
        v = v[0] if isinstance(v, (list, tuple)) else v
        out.append((int(s["sliceId"]), datetime.fromtimestamp(float(v) / 1000.0, UTC)))
    return sorted(out, key=lambda x: x[1])


def tempo_seen(dom: Domain, start: datetime) -> datetime:
    """Roughly when a scan that starts at ``start`` reaches the region: TEMPO sweeps from the
    east coast to the west coast in a little under an hour."""
    return start + timedelta(minutes=55.0 * float(np.clip((-65.0 - dom.lon0) / 60.0, 0, 1)))


def tempo_scan(kind: str, start: datetime, cells: Cells, folder: Path) -> dict:
    """The hourly scan that began at ``start``, over BOX, averaged from 0.02 degree onto ``cells``.

    The service only takes a slice number, and the numbers move down by one each time NASA adds a scan
    and drops the oldest. So the number is looked up just before the image is asked for and checked
    again just after; if it moved in between, the image may be the wrong scan and is asked for again."""
    cache = folder / f"tempo_{kind}_{start:%Y%m%d%H%M}_{cells.res}.npz"
    if cache.exists():
        return dict(np.load(cache))
    from PIL import Image

    w, e, s, n = BOX
    nx, ny = int(round((e - w) / TEMPO_RES)), int(round((n - s) / TEMPO_RES))
    number = lambda: next((i for i, t in tempo_slices(kind) if abs((t - start).total_seconds()) < 1), None)
    raw = None
    for _ in range(3):
        slice_id = number()
        if slice_id is None:
            raise RuntimeError(f"TEMPO service no longer holds the scan from {start:%H:%MZ %-d %b}")
        q = {"bbox": f"{w},{s},{e},{n}", "bboxSR": 4326, "imageSR": 4326, "size": f"{nx},{ny}", "format": "tiff",
             "pixelType": "F32", "interpolation": "RSP_NearestNeighbor", "sliceId": slice_id, "f": "image"}
        got = fetch.http_get(TEMPO[kind] + "/exportImage?" + urlencode(q), tries=4, timeout=300)
        if number() == slice_id:
            raw = got
            break
        print(f"satcheck: TEMPO slice numbers moved while reading the {start:%H:%MZ} scan, reading it again")
    if raw is None:
        raise RuntimeError("TEMPO slice numbers kept moving")
    if raw[:2] not in (b"II", b"MM"):
        raise RuntimeError(f"TEMPO service did not return an image: {raw[:120]!r}")
    a = np.array(Image.open(io.BytesIO(raw)), "f4")[::-1]          # rows south to north
    if a.shape != (ny, nx):
        raise RuntimeError(f"TEMPO image is {a.shape}, expected {(ny, nx)}")
    good = np.isfinite(a) & (a > -1e30)
    lon, lat = np.meshgrid(w + TEMPO_RES * (np.arange(nx) + 0.5), s + TEMPO_RES * (np.arange(ny) + 0.5))
    j, i, _ = cells.index(lon, lat)
    flat, size = (j * cells.nx + i).ravel(), cells.nx * cells.ny
    pixels = np.bincount(flat, minlength=size)
    count = np.bincount(flat, good.ravel().astype("f8"), size)
    total = np.bincount(flat, np.where(good, a / 1e15, 0.0).ravel().astype("f8"), size)
    shape = (cells.ny, cells.nx)
    out = {"mean": np.where(count > 0, total / np.maximum(count, 1), np.nan).reshape(shape).astype("f4"),
           "share": (count / np.maximum(pixels, 1)).reshape(shape).astype("f4")}
    folder.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(cache, **out)
    return out


# ------------------------------------------------------------------- TROPOMI
def s5p_list(prefix: str) -> list[tuple[str, int]]:
    out, token = [], None
    while True:
        q = {"list-type": 2, "prefix": prefix, "max-keys": 1000}
        if token:
            q["continuation-token"] = token
        xml = fetch.http_get(S5P + "?" + urlencode(q), tries=4, timeout=90).decode("utf-8", "replace")
        out += [(k, int(z)) for k, z in re.findall(r"<Key>([^<]+)</Key>.*?<Size>(\d+)</Size>", xml, re.S)]
        m = re.search(r"<NextContinuationToken>([^<]+)</NextContinuationToken>", xml)
        if "<IsTruncated>true" not in xml or not m:
            return out
        token = m.group(1)


def tropomi_granules(kind: str, day: datetime) -> list[dict]:
    """The near-real-time granules of one day that could touch the lower 48: value file, quality file, times."""
    product, ending, _ = TROPOMI[kind]
    keys = dict(s5p_list(f"COGT/NRTI/{product}/{day:%Y/%m/%d}/"))
    out = []
    for key in sorted(keys):
        if not key.endswith(ending):
            continue
        m = re.search(r"_(\d{8}T\d{6})_(\d{8}T\d{6})_(\d{5})_", key)
        qa = key[: -len(ending)] + QA_END
        if not m or qa not in keys:
            continue
        t0, t1 = (datetime.strptime(x, "%Y%m%dT%H%M%S").replace(tzinfo=UTC) for x in m.groups()[:2])
        if PASS_HOURS[0] <= (t0 - day).total_seconds() / 3600 < PASS_HOURS[1]:
            out.append({"value": key, "qa": qa, "mid": t0 + (t1 - t0) / 2, "orbit": int(m.group(3)), "size": keys[key]})
    return out


def _tiff(raw: bytes):
    """(array with row 0 in the north, west edge, north edge, pixel size, nodata) of a north-up GeoTIFF."""
    from PIL import Image

    im = Image.open(io.BytesIO(raw))
    scale, tie, nodata = im.tag_v2.get(33550), im.tag_v2.get(33922), im.tag_v2.get(42113)
    if not scale or not tie:
        raise ValueError("no georeference in the file")
    return np.array(im), float(tie[3]), float(tie[4]), float(scale[0]), float(scale[1]), nodata


def _granule(g: dict, cells: Cells, limit: int):
    """Sums of one granule on ``cells``: (sum, count, sum of time), or None when it holds nothing useful."""
    qa, west, north, dx, dy, _ = _tiff(fetch.http_get(S5P + g["qa"], tries=4, timeout=120))
    ny, nx = qa.shape
    lon, lat = west + dx * (np.arange(nx) + 0.5), north - dy * (np.arange(ny) + 0.5)
    cols = np.where((lon >= BOX[0]) & (lon < BOX[1]))[0]
    rows = np.where((lat >= BOX[2]) & (lat < BOX[3]))[0]
    if not len(cols) or not len(rows):
        return None
    win = np.ix_(rows, cols)
    ok = (qa[win] > limit) & (qa[win] <= 100)
    if not ok.any():
        return None
    val, w2, n2, dx2, dy2, nodata = _tiff(fetch.http_get(S5P + g["value"], tries=4, timeout=300))
    if val.shape != qa.shape or abs(w2 - west) > 1e-6 or abs(n2 - north) > 1e-6:
        raise ValueError("value and quality files are on different grids")
    v = val[win].astype("f8")
    ok &= np.isfinite(v) & (v != float(nodata if nodata is not None else -9999)) & (np.abs(v) < 1.0)
    if not ok.any():
        return None
    lo2, la2 = np.meshgrid(lon[cols], lat[rows])
    j, i, inside = cells.index(lo2[ok], la2[ok])
    flat = j[inside] * cells.nx + i[inside]
    size = cells.nx * cells.ny
    total = np.bincount(flat, v[ok][inside] * MOL_M2, size)
    count = np.bincount(flat, minlength=size).astype("f8")
    return g["orbit"], total, count, count * g["mid"].timestamp()


def tropomi(kind: str, day: datetime, cells: Cells, folder: Path) -> dict | None:
    """The passes of one day on ``cells``, kept apart by orbit: for each orbit the summed column,
    the pixels per cell and their summed time."""
    grans = tropomi_granules(kind, day)
    cache = folder / f"tropomi_{kind}_{cells.res}.npz"
    if cache.exists():
        d = dict(np.load(cache))
        if int(d["candidates"]) == len(grans):
            return d
    if not grans:
        return None
    with ThreadPoolExecutor(6) as ex:
        parts = list(ex.map(lambda g: _safe(_granule, g, cells, TROPOMI[kind][2]), grans))
    used = [p for p in parts if p is not None]
    if not used:
        return None
    shape = (cells.ny, cells.nx)
    orbits = sorted({p[0] for p in used})
    per_orbit = lambda k: np.stack([sum(p[k] for p in used if p[0] == o).reshape(shape) for o in orbits])
    out = {"orbits": np.array(orbits), "osum": per_orbit(1), "ocount": per_orbit(2).astype("f4"), "otsum": per_orbit(3),
           "candidates": np.array(len(grans)), "used": np.array(len(used))}
    folder.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(cache, **out)
    return out


def passes(got: dict, cells: Cells, dom: Domain) -> list[dict]:
    """The orbits that saw the region, the one with the most cells first: [{"orbit", "cells", "time"}]."""
    _, (j, i) = cells.grid(dom)
    out = []
    for k, orbit in enumerate(got["orbits"]):
        n = got["ocount"][k][np.ix_(j, i)]
        if n.sum() > 0:
            out.append({"orbit": int(orbit), "cells": int((n >= 2).sum()),
                        "time": datetime.fromtimestamp(float(got["otsum"][k][np.ix_(j, i)].sum() / n.sum()), UTC)})
    out.sort(key=lambda p: -p["cells"])
    return [p for p in out if p["cells"] >= 0.1 * max(out[0]["cells"], 1)]


def composite(got: dict, order: list[int]) -> tuple:
    """One map from several passes: each cell takes the first orbit in ``order`` that saw it with at
    least two pixels. Returns (mean column, seen)."""
    ids = list(got["orbits"])
    mean = np.full(got["osum"].shape[1:], np.nan, "f4")
    for orbit in order:
        k = ids.index(orbit)
        take = (got["ocount"][k] >= 2) & ~np.isfinite(mean)
        mean[take] = (got["osum"][k][take] / got["ocount"][k][take]).astype("f4")
    return mean, np.isfinite(mean)


def _safe(fn, g, *args):
    try:
        return fn(g, *args)
    except Exception as e:  # noqa: BLE001  one bad granule must not lose the pass
        print(f"satcheck: granule {g['value'].split('/')[-1][:60]} left out ({type(e).__name__}: {e})")
        return None


# ------------------------------------------------------------------- GEOS-CF
@lru_cache(maxsize=None)
def _cf_axis(url: str) -> tuple[datetime, int]:
    das = fetch.http_get(url + ".das", tries=3, timeout=60).decode("latin-1")
    block = das[das.index("time {"):]
    t0 = datetime.strptime(re.search(r'grads_min "([^"]+)"', block).group(1), "%H:%Mz%d%b%Y").replace(tzinfo=UTC)
    return t0, int(re.search(r'grads_size "(\d+)"', block).group(1))


CF_WAITS = (60, 120, 240, 300)  # seconds between tries when NASA's server does not answer (it has stayed silent for 15 minutes)
CF_PATIENCE = 15 * 60           # no new try once this many seconds have gone: a hanging server makes one try last 6 minutes
_cf = {"failed": False, "gave_up": False}


def geoscf_patient(when: datetime, folder: Path, waits: tuple = CF_WAITS, sleep=time.sleep) -> dict | None:
    """``geoscf``, asked again after a pause while the server fails to answer.

    NASA's server sometimes shuts a build machine out for a few minutes. A column that neither the
    forecast nor the analysis holds is not a failure and is not asked for again. Once every try has
    failed, later calls in the same run ask only once."""
    start = time.monotonic()
    cf = _try(geoscf, when, folder)
    for wait in (() if _cf["gave_up"] else waits):
        if cf is not None or not _cf["failed"]:
            break
        if time.monotonic() - start + wait > CF_PATIENCE:
            print(f"satcheck: GEOS-CF did not answer for {(time.monotonic() - start) / 60:.0f} minutes, going on without it", flush=True)
            break
        print(f"satcheck: GEOS-CF did not answer; asking again in {wait:g} s", flush=True)
        sleep(wait)
        fetch._down.clear()               # the earlier failures must not stop these requests at once
        fetch._throttled.clear()
        _cf_axis.cache_clear()
        cf = _try(geoscf, when, folder)
    if cf is None and _cf["failed"]:
        _cf["gave_up"] = True
    return cf


def geoscf(when: datetime, folder: Path) -> dict | None:
    """Tropospheric NO2 and formaldehyde columns for the hour that holds ``when``."""
    from .chem import _dap_arrays

    _cf["failed"] = False

    stamp = when.replace(minute=30, second=0, microsecond=0)
    cache = folder / f"geoscf_{stamp:%Y%m%d%H%M}.npz"
    if cache.exists():
        d = dict(np.load(cache, allow_pickle=False))
        return {**d, "source": str(d["source"]), "run": str(d["run"])}
    w, e, s, n = BOX
    x0, x1 = int(round((w + 180) / 0.25)), int(round((e + 180) / 0.25))
    y0, y1 = int(round((s + 90) / 0.25)), int(round((n + 90) / 0.25))
    for source, url in (("forecast", CF.format(kind="fcst", tail=".latest")), ("analysis", CF.format(kind="ana", tail=""))):
        try:
            t0, nt = _cf_axis(url)
            idx = int(round((stamp - t0).total_seconds() / 3600))
            if not 0 <= idx < nt:
                continue
            parts = [f"{v}.{v}[{idx}:{idx}][{y0}:{y1}][{x0}:{x1}]" for v in CF_NAMES.values()]
            arr = _dap_arrays(fetch.http_get(url + ".dods?" + ",".join(parts).replace("[", "%5B").replace("]", "%5D"),
                                             tries=3, timeout=180))
        except Exception as e:  # noqa: BLE001
            _cf["failed"] = True
            print(f"satcheck: GEOS-CF {source} failed ({type(e).__name__}: {e})")
            continue
        out = {k: np.where(np.abs(arr[v]) > 1e14, np.nan, arr[v]).reshape(y1 - y0 + 1, x1 - x0 + 1).astype("f4")
               for k, v in CF_NAMES.items() if v in arr}
        if len(out) < len(CF_NAMES):
            continue
        out.update(lat=(np.arange(y0, y1 + 1) * 0.25 - 90).astype("f4"), lon=(np.arange(x0, x1 + 1) * 0.25 - 180).astype("f4"),
                   source=np.array(source), run=np.array((t0 - timedelta(minutes=30)).strftime("%HZ %-d %b") if source == "forecast" else ""))
        folder.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(cache, **out)
        return {**out, "source": source, "run": str(out["run"])}
    return None


# ---------------------------------------------------------------------- CAMS
def _nc(path: Path) -> dict:
    """A CAMS NetCDF file as {"lat", "lon", "times", "levels", name: {"a": (time[, level], lat, lon), "long", "units"}}
    with latitude and longitude ascending and longitude from -180 to 180."""
    import netCDF4

    with netCDF4.Dataset(path) as ds:
        lat = np.asarray(ds["latitude"][:], "f8")
        lon = ((np.asarray(ds["longitude"][:], "f8") + 180.0) % 360.0) - 180.0
        epoch = "seconds since 1970-01-01"
        if "valid_time" in ds.variables:
            vt = ds["valid_time"]
            secs = np.ravel(netCDF4.date2num(netCDF4.num2date(np.ravel(vt[:]), vt.units), epoch))
        else:
            ref, per = ds["forecast_reference_time"], ds["forecast_period"]
            t0 = float(np.ravel(netCDF4.date2num(netCDF4.num2date(np.ravel(ref[:]), ref.units), epoch))[0])
            secs = t0 + np.ravel(per[:]).astype("f8") * (3600.0 if getattr(per, "units", "hours").lower().startswith("hour") else 1.0)
        jo, io_ = np.argsort(lat), np.argsort(lon)
        out = {"lat": lat[jo], "lon": lon[io_], "times": np.asarray(secs, "f8"), "levels": None}
        for name, v in ds.variables.items():
            if not {"latitude", "longitude"} <= set(v.dimensions) or name in ("latitude", "longitude"):
                continue
            a = np.ma.filled(v[:].astype("f8"), np.nan)
            dims = list(v.dimensions)
            lev = next((d for d in dims if "level" in d), None)
            order = [d for d in dims if d not in ("latitude", "longitude", lev)] + ([lev] if lev else []) + ["latitude", "longitude"]
            a = np.transpose(a, [dims.index(d) for d in order])
            shape = (len(secs),) + ((a.shape[-3],) if lev else ()) + a.shape[-2:]
            a = a.reshape(shape)[..., jo, :][..., io_]
            if lev and out["levels"] is None and lev in ds.variables:
                out["levels"] = np.asarray(ds[lev][:], "f8")
            out[name] = {"a": a, "long": str(getattr(v, "long_name", "")), "units": str(getattr(v, "units", ""))}
    return out


def _pick(d: dict, *words: str):
    for name, v in d.items():
        if isinstance(v, dict) and any(w in (name + " " + v["long"]).lower() for w in words):
            return v["a"]
    return None


def no2_column(q_levels, levels_pa, q_surface, p_surface):
    """NO2 between the surface and the top pressure level, in 10^15 molecules per cm2.

    ``q_levels`` is (time, level, lat, lon) in kg per kg. Levels under the ground are skipped: the sum
    starts at the surface pressure with the mixing ratio of the lowest model level."""
    order = np.argsort(-np.asarray(levels_pa))                      # from the ground up
    p = np.asarray(levels_pa, "f8")[order]
    q = np.asarray(q_levels, "f8")[:, order]
    ps = np.asarray(p_surface, "f8")
    pc = np.minimum(p[None, :, None, None], ps[:, None])            # a level under the ground sits at the surface
    qc = np.where(p[None, :, None, None] >= ps[:, None], np.asarray(q_surface, "f8")[:, None], q)
    pc = np.concatenate([ps[:, None], pc], axis=1)
    qc = np.concatenate([np.asarray(q_surface, "f8")[:, None], qc], axis=1)
    mass = (0.5 * (qc[:, :-1] + qc[:, 1:]) * (pc[:, :-1] - pc[:, 1:])).sum(axis=1) / G0     # kg per m2
    return mass * AVOGADRO / M_NO2 / 1e4 / 1e15


def no2_above(q_levels, levels_pa, floor_pa: float = TROP_TOP):
    """NO2 above ``floor_pa`` in 10^15 molecules per cm2, summed over the pressure levels from there to the
    top one, with the top level's mixing ratio carried on to the top of the atmosphere."""
    lev = np.asarray(levels_pa, "f8")
    keep = np.where(lev <= floor_pa + 1.0)[0]
    order = keep[np.argsort(-lev[keep])]
    p, q = lev[order], np.asarray(q_levels, "f8")[:, order]
    mass = (0.5 * (q[:, :-1] + q[:, 1:]) * (p[:-1] - p[1:])[None, :, None, None]).sum(axis=1) + q[:, -1] * p[-1]
    return mass / G0 * AVOGADRO / M_NO2 / 1e4 / 1e15


def cams_columns(folder: Path) -> dict | None:
    """Work out the two columns from the raw CAMS files in ``folder`` and save them as one small file."""
    files = {tag: sorted(folder.glob(f"cams_{tag}_*.nc")) for tag in ("single", "plev", "mlev")}
    if not files["single"]:
        return None
    single = {}
    for p in files["single"]:
        single.update(_nc(p))
    out = {"lat": single["lat"].astype("f4"), "lon": single["lon"].astype("f4"), "times": single["times"]}
    hcho = _pick(single, "formaldehyde", "hcho")
    if hcho is not None:
        out["hcho"] = (hcho * AVOGADRO / M_HCHO / 1e4 / 1e15).astype("f4")
    sp = _pick(single, "surface pressure")
    if sp is not None and files["plev"] and files["mlev"]:
        plev, mlev = _nc(files["plev"][0]), _nc(files["mlev"][0])
        q, qs = _pick(plev, "nitrogen dioxide", "no2"), _pick(mlev, "nitrogen dioxide", "no2")
        same = q is not None and qs is not None and q.shape[0] == sp.shape[0] and q.shape[-2:] == sp.shape[-2:]
        if same and plev["levels"] is not None:
            lev = plev["levels"] * (100.0 if plev["levels"].max() < 2000 else 1.0)
            low = lev >= TROP_TOP - 1.0
            summed = no2_column(q[:, low], lev[low], qs.reshape(sp.shape), sp)
            out["top_hpa"] = np.array(TROP_TOP / 100.0)
            # The sum from the ground up is only as good as 13 levels follow the profile: where the lowest
            # few hundred metres are very polluted it can be off by a fifth. CAMS's own whole-atmosphere
            # column has no such error, and NO2 above 200 hPa changes smoothly with height, so a sum over
            # levels is accurate there. The column used is therefore the whole one minus the part above.
            whole = _pick(single, "total column nitrogen dioxide", "tcno2")
            high = lev <= TROP_TOP + 1.0
            if whole is not None and high.sum() >= 8 and lev.min() <= 1000.0:
                whole = whole * AVOGADRO / M_NO2 / 1e4 / 1e15
                above = no2_above(q, lev)
                out["no2"], out["no2_how"] = (whole - above).astype("f4"), np.array("whole")
                d = out["no2"] - summed
                print(f"NO2 above {TROP_TOP / 100:.0f} hPa, summed over {int(high.sum())} levels: {np.nanmin(above):.2f} to "
                      f"{np.nanmax(above):.2f}, median {np.nanmedian(above):.2f} x 1e15 molecules per cm2")
                print("whole column minus that part, against the sum from the ground up: percentiles 1, 10, 50, 90, 99 of "
                      "the difference " + ", ".join(f"{v:.2f}" for v in np.nanpercentile(d, [1, 10, 50, 90, 99])))
                for k, t in enumerate(out["times"]):
                    print(f"   {datetime.fromtimestamp(float(t), UTC):%d %HZ}: above median {np.nanmedian(above[k]):.2f}, "
                          f"difference median {np.nanmedian(d[k]):.2f}, 10th and 90th percentile "
                          f"{np.nanpercentile(d[k], 10):.2f} and {np.nanpercentile(d[k], 90):.2f}")
            else:
                out["no2"], out["no2_how"] = summed.astype("f4"), np.array("sum")
        else:
            print("satcheck: CAMS level files do not match the surface file, so no NO2 column")
    np.savez_compressed(folder / CAMS_FILE, **out)
    return out


CAMS_WAIT = 6.0          # minutes a build waits for the CAMS fields of the check, all requests together


def fetch_cams(day: datetime, minutes: float = CAMS_WAIT) -> Path | None:
    """Download the few CAMS fields the check needs from the 00 UTC run of ``day``. Needs the ADS key."""
    import time

    from . import cams as C
    from .nh3check import is_ours

    if not C.key():
        print("No ADS_API_KEY in the environment, so the satellite check goes without CAMS.")
        return None
    try:
        store = C.api()
    except C.StoreDown as e:
        print(f"{e} The satellite check goes without CAMS.")
        return None
    folder = SAT_DIR / f"{day:%Y%m%d}"
    folder.mkdir(parents=True, exist_ok=True)
    date = f"{day:%Y-%m-%d}"
    base = {"date": [f"{date}/{date}"], "time": ["00:00"], "leadtime_hour": CAMS_LEADS, "type": ["forecast"],
            "data_format": "netcdf_zip", "area": C.AREA}
    try:
        offered = C.constraints({})
    except Exception as e:  # noqa: BLE001
        print(f"Could not read the dataset description ({e}); asking with the names as written.")
        offered = {}
    names = set(offered.get("variable", [])) or set(CAMS_SINGLE + ["nitrogen_dioxide"])
    levels = [p for p in CAMS_LEVELS if p in set(offered.get("pressure_level", CAMS_LEVELS))]
    single = [n for n in CAMS_SINGLE if n in names]
    print("single-level names kept:", single, "| pressure levels:", ",".join(levels))
    jobs = [("single", {**base, "variable": single}),
            ("plev", {**base, "variable": ["nitrogen_dioxide"], "pressure_level": levels}),
            ("mlev", {**base, "variable": ["nitrogen_dioxide"], "model_level": [C.SURFACE_MODEL_LEVEL]})]
    # When the forecast just before this is still stuck in the queue, more requests would only join it there. The
    # request of the ammonia check does not count: it may wait for hours while others pass.
    stuck = [j for j in C.waiting(store) if not is_ours(j["request"]) and not any(C.same_request(j["request"], r) for _, r in jobs)]
    if stuck:
        print(f"The store still has {len(stuck)} CAMS request(s) of this account in its queue, so the satellite check goes without CAMS.")
        return None
    end = time.monotonic() + minutes * 60
    for tag, request in jobs:
        if not request["variable"]:
            continue
        dest = folder / f"cams_{tag}.zip"
        print(f"Requesting {tag}: {request['variable']}", flush=True)
        try:
            C.deliver(store, request, dest, end)
        except C.StoreSlow as e:
            print(f"{e} The satellite check goes without CAMS.")
            return None
        with zipfile.ZipFile(dest) as z:
            for name in z.namelist():
                (folder / f"cams_{tag}_{Path(name).name}").write_bytes(z.read(name))
        dest.unlink()
    for p in sorted(folder.glob("cams_*.nc")):
        d = _nc(p)
        print(f"{p.name}: {len(d['times'])} times, {len(d['lat'])} x {len(d['lon'])} points"
              + (f", levels {d['levels'].tolist()}" if d["levels"] is not None else ""))
        for name, v in d.items():
            if isinstance(v, dict):
                print(f"   {name:8s} {v['long'][:44]:44s} {v['units']:10s} shape {v['a'].shape} "
                      f"min {np.nanmin(v['a']):.3e} max {np.nanmax(v['a']):.3e}")
    cols = cams_columns(folder)
    for k in ("no2", "hcho"):
        if cols is not None and k in cols:
            print(f"column {k}: median {np.nanmedian(cols[k]):.2f}, highest {np.nanmax(cols[k]):.1f} x 1e15 molecules per cm2")
    return folder / CAMS_FILE if cols is not None else None


def cams_at(day: datetime, when: datetime) -> dict | None:
    """The saved CAMS columns, interpolated between the two forecast steps around ``when``."""
    path = SAT_DIR / f"{day:%Y%m%d}" / CAMS_FILE
    if not path.exists():
        return None
    d = dict(np.load(path))
    t, x = d["times"], when.timestamp()
    if not t[0] <= x <= t[-1]:
        return None
    b = int(np.searchsorted(t, x, side="right") - 1)
    a = min(b + 1, len(t) - 1)
    w = 0.0 if a == b else (x - t[b]) / (t[a] - t[b])
    out = {"lat": d["lat"], "lon": d["lon"], "top_hpa": float(d["top_hpa"]) if "top_hpa" in d else None,
           "no2_how": str(d["no2_how"]) if "no2_how" in d else "sum"}
    for k in ("no2", "hcho"):
        if k in d:
            out[k] = ((1 - w) * d[k][b] + w * d[k][a]).astype("f4")
    return out


def cams_missing(day: datetime, when: datetime) -> str:
    """One line for the log on why ``cams_at`` had nothing, so a build without CAMS explains itself."""
    path = SAT_DIR / f"{day:%Y%m%d}" / CAMS_FILE
    if path.exists():
        t = np.load(path)["times"]
        a, b = (datetime.fromtimestamp(float(x), UTC) for x in (t[0], t[-1]))
        return (f"the CAMS columns for {day:%-d %b} run from {a:%-d %b %HZ} to {b:%-d %b %HZ}, "
                f"which does not hold the pass at {when:%-d %b %H:%MZ}")
    have = sorted(p.parent.name for p in SAT_DIR.glob(f"*/{CAMS_FILE}"))
    return (f"no CAMS columns on disk for {day:%-d %b}"
            + (f" (on disk: {', '.join(have[-3:])})" if have else " (none on disk for any day)"))


def pack_cams(day: datetime) -> bool:
    """Print the saved columns to the log as text. Three significant digits are plenty for a map."""
    path = SAT_DIR / f"{day:%Y%m%d}" / CAMS_FILE
    if not path.exists():
        print(f"satcheck pack: no CAMS columns for {day:%-d %b}")
        return False
    d = dict(np.load(path))
    box = {"lat": (d["lat"] >= BOX[2]) & (d["lat"] <= BOX[3]), "lon": (d["lon"] >= BOX[0]) & (d["lon"] <= BOX[1])}
    small = {"lat": d["lat"][box["lat"]], "lon": d["lon"][box["lon"]], "times": d["times"]}
    for k in ("no2", "hcho"):
        if k in d:
            a = d[k][:, box["lat"]][:, :, box["lon"]].astype("f8")
            with np.errstate(divide="ignore", invalid="ignore"):
                mag = np.where(a != 0, np.floor(np.log10(np.abs(a))), 0)
            small[k] = (np.round(a / 10.0 ** mag, 2) * 10.0 ** mag).astype("f4")
    for k in ("top_hpa", "no2_how"):
        if k in d:
            small[k] = d[k]
    buf = io.BytesIO()
    np.savez_compressed(buf, **small)
    raw = buf.getvalue()
    text = base64.b64encode(raw).decode()
    print(f"{PACK_MARK} BEGIN {day:%Y%m%d} {len(raw)}")
    for k in range(0, len(text), 120):
        print(text[k:k + 120])
    print(f"{PACK_MARK} END")
    return True


def unpack_cams(log: Path) -> Path | None:
    lines = [re.sub(r"^\S*\d{4}-\d\d-\d\dT[\d:.]+Z ", "", ln).strip() for ln in log.read_text(errors="replace").splitlines()]
    try:
        a = next(k for k, ln in enumerate(lines) if ln.startswith(PACK_MARK + " BEGIN"))
        b = next(k for k, ln in enumerate(lines) if ln.startswith(PACK_MARK + " END") and k > a)
    except StopIteration:
        print("satcheck unpack: no packed columns in this log")
        return None
    _, _, day, size = lines[a].split()
    raw = base64.b64decode("".join(lines[a + 1:b]))
    if len(raw) != int(size) or not re.fullmatch(r"\d{8}", day):
        print(f"satcheck unpack: {len(raw)} bytes read, {size} expected, so the copy is not used")
        return None
    path = SAT_DIR / day / CAMS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return path


# -------------------------------------------------------------------- figure
def scale(kind: str):
    from . import style as S

    return S.stepped(KINDS[kind]["stops"], KINDS[kind]["levels"])


def figure(dom: Domain, kind: str, cells: Cells, panels: list[dict], note: str, out: Path):
    """Four maps in a row on one colour scale. Each panel: {"title", "sub", "data" (on cells or None),
    "seen" (boolean on cells, for satellites) }."""
    from matplotlib.colors import ListedColormap, Normalize

    from . import maps as M

    k = KINDS[kind]
    cmap, norm = scale(kind)
    grid, ji = cells.grid(dom)
    L = M.Layout(dom, len(panels), key_h=1.06, bar_y=0.5)
    grey = ListedColormap([NO_DATA])
    for n, (ax, p) in enumerate(zip(L.axes, panels)):
        M.base(ax, dom, labels=(n == 0), lw=0.8)
        if p["data"] is not None:
            a = p["data"][np.ix_(*ji)]
            if p.get("seen") is not None:
                blank = np.where(p["seen"][np.ix_(*ji)], np.nan, 1.0)
                M.fill(ax, grid, blank, grey, Normalize(0, 2), zorder=1.9)
                a = np.where(p["seen"][np.ix_(*ji)], a, np.nan)
            M.fill(ax, grid, a, cmap, norm, mask_below=k["levels"][0])
        M.tag(ax, p["title"], p["sub"])
    L.bar(0.012, 0.36, cmap, norm, k["unit"], ticks=k["levels"], ticklabels=[f"{v:g}" for v in k["levels"]], extend="max")
    L.key(0.41, 0.4, [("box", NO_DATA, "satellite has no usable measurement (cloud, snow, low sun)")])
    L.note(note)
    return M.save(L.fig, out)


# --------------------------------------------------------------------- build
def _clock(dom: Domain, t: datetime, step: int = 5) -> str:
    t = datetime.fromtimestamp(round(t.timestamp() / (60 * step)) * 60 * step, UTC)
    return fmt_local(dom, t, with_day=False)


def _box_stats(cells: Cells, area, data, seen=None) -> dict:
    w, e, s, n = area.box
    lo, la = np.meshgrid(cells.lon, cells.lat)
    m = (lo >= w) & (lo <= e) & (la >= s) & (la <= n)
    if data is None or not m.any():
        return {"mean": None, "cover": None}
    ok = m & np.isfinite(data) & (seen if seen is not None else True)
    cover = 100.0 * ok.sum() / m.sum()
    return {"mean": float(np.mean(data[ok])) if ok.any() else None, "cover": round(float(cover), 1)}


def build(out: Path, day: datetime | None = None, now: datetime | None = None) -> dict:
    from . import style as S

    S.setup()
    now = now or datetime.now(UTC)
    day = day or sat_day(now)
    folder = SAT_DIR / f"{day:%Y%m%d}"
    brief_file = out / "brief.json"
    brief = json.loads(brief_file.read_text())
    for dom in CHEM_DOMAINS:
        info = brief["domains"][dom.key]
        info["figures"] = [f for f in info["figures"] if not f["id"].startswith("sat_")]
    block = {"day": f"{day:%Y-%m-%d}", "label": f"{day:%a} {day.day} {day:%b}", "min_cover": MIN_COVER,
             "kinds": {k: {"word": v["word"], "name": v["name"], "res": v["res"]} for k, v in KINDS.items()},
             "domains": {d.key: {"kinds": {}} for d in CHEM_DOMAINS}}

    cells = {k: Cells(v["res"]) for k, v in KINDS.items()}
    trop, slices = {}, {}
    for kind in KINDS:
        try:
            trop[kind] = tropomi(kind, day, cells[kind], folder)
        except Exception as e:  # noqa: BLE001
            print(f"satcheck: TROPOMI {kind} failed ({type(e).__name__}: {e})")
            trop[kind] = None
        try:
            slices[kind] = [s for s in tempo_slices(kind) if day <= s[1] < day + timedelta(days=1)]
        except Exception as e:  # noqa: BLE001
            print(f"satcheck: TEMPO {kind} list failed ({type(e).__name__}: {e})")
            slices[kind] = []
        got = trop[kind]
        print(f"satcheck {kind}: TROPOMI " + (f"{int(got['used'])} of {int(got['candidates'])} granules used" if got else "no data")
              + f", TEMPO {len(slices[kind])} scans on {block['label']}", flush=True)

    for dom in CHEM_DOMAINS:
        info = brief["domains"][dom.key]
        # when the pass crossed this region: from the NO2 pixels, else the nominal time
        when, seen_by, seen = nominal_pass(dom, day), "nominal", []
        lead = "no2" if trop.get("no2") is not None else "hcho"
        if trop.get(lead) is not None:
            seen = passes(trop[lead], cells[lead], dom)
            if seen:
                when, seen_by = seen[0]["time"], "tropomi"
        clocks = [_clock(dom, p["time"]) for p in sorted(seen, key=lambda p: p["time"])]
        pass_text = ("pass near " + clocks[0]) if len(clocks) == 1 else ("passes near " + " and ".join(clocks)) if clocks else "no data"
        cf = geoscf_patient(when, folder)
        ca = _try(cams_at, day, when)
        if ca is None:
            print(f"satcheck {dom.key}: {cams_missing(day, when)}", flush=True)
        rec = {"pass": _clock(dom, when), "pass_utc": f"{when:%H:%MZ}", "pass_from": seen_by, "passes": clocks,
               "geoscf": ({"source": cf["source"], "run": cf["run"],
                           "hour": _clock(dom, when.replace(minute=0, second=0, microsecond=0), 60)} if cf else None),
               "cams": ({"run": f"00Z {day.day} {day:%b}", "top_hpa": ca.get("top_hpa"), "no2_how": ca.get("no2_how")} if ca else None),
               "kinds": {}}
        for kind, K in KINDS.items():
            c = cells[kind]
            tr = tr_seen = None
            if trop[kind] is not None:
                here = [p["orbit"] for p in (seen if kind == lead else passes(trop[kind], c, dom))]
                first = [o for o in (p["orbit"] for p in seen) if o in here]          # same order as the timing
                tr, tr_seen = composite(trop[kind], first + [o for o in here if o not in first])
            # the TEMPO scan that reaches the region nearest the pass
            te = te_start = None
            if slices[kind]:
                _, te_start = min(slices[kind], key=lambda s: abs((tempo_seen(dom, s[1]) - when).total_seconds()))
                if abs((tempo_seen(dom, te_start) - when).total_seconds()) <= 5400:
                    te = _try(tempo_scan, kind, te_start, c, folder)
            te_seen = te["share"] >= 0.5 if te is not None else None
            cf_c = c.nearest(cf["lat"], cf["lon"], cf[kind]) if cf else None
            ca_c = c.nearest(ca["lat"], ca["lon"], ca[kind]) if ca and kind in ca else None
            panels = [
                {"title": f"TEMPO · {K['word']}", "sub": f"hourly scan from {_clock(dom, te_start, 1)}" if te is not None else "no scan for this time",
                 "data": te["mean"] if te is not None else None, "seen": te_seen},
                {"title": f"TROPOMI · {K['word']}", "sub": pass_text if tr is not None else "no data",
                 "data": tr, "seen": tr_seen},
                {"title": f"GEOS-CF · {K['word']}", "sub": (f"hour from {rec['geoscf']['hour']}, {cf['source']}" if cf else "no data"),
                 "data": cf_c},
                {"title": f"CAMS · {K['word']}", "sub": (f"forecast for {_clock(dom, when)}" if ca_c is not None else "not in this build"),
                 "data": ca_c},
            ]
            note = (f"{block['label']}. Satellites averaged to {K['res']:g}°; GEOS-CF is 0.25° and CAMS 0.4°. "
                    "Columns as delivered: no averaging kernels are applied to the models.")
            p = figure(dom, kind, c, panels, note, out / dom.key / f"sat_{kind}.png")
            src = ["TEMPO near-real-time level 3 (NASA and SAO, provisional) from NASA Earthdata GIS",
                   "Sentinel-5P TROPOMI near-real-time level 2 (ESA, Copernicus)"]
            src += ["NASA GEOS-CF " + (f"{cf['run']} forecast" if cf["source"] == "forecast" else "analysis")] if cf else []
            src += [f"ECMWF CAMS 00Z {day.day} {day:%b} forecast"] if ca_c is not None else []
            info["figures"].append({"id": f"sat_{kind}", "group": "Chemistry",
                                    "title": f"Satellite check, {K['name']}, {block['label']}",
                                    "source": "; ".join(src), "note": "Where a satellite panel is grey it has no usable measurement.",
                                    "file": f"{dom.key}/{p.name}"})
            rows = {}
            for t in dom.areas:
                a, b = _box_stats(c, t, te["mean"] if te is not None else None, te_seen), _box_stats(c, t, tr, tr_seen)
                rows[t.key] = {"tempo": a["mean"], "tempo_cover": a["cover"], "tropomi": b["mean"], "tropomi_cover": b["cover"],
                               "geoscf": _box_stats(c, t, cf_c)["mean"], "cams": _box_stats(c, t, ca_c)["mean"]}
            rec["kinds"][kind] = {"tempo_scan": _clock(dom, te_start, 1) if te is not None else None,
                                  "tropomi": tr is not None, "areas": rows}
        block["domains"][dom.key] = rec
        print(f"satcheck {dom.key}: pass {rec['pass']} ({seen_by}), GEOS-CF {'yes' if cf else 'no'}, CAMS {'yes' if ca else 'no'}", flush=True)
    brief["satcheck"] = block
    brief_file.write_text(json.dumps(brief, indent=1))
    return block


def _try(fn, *args):
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001
        print(f"satcheck: {fn.__name__} failed ({type(e).__name__}: {e})")
        return None


def _opt(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("build", "fetch-cams", "pack-cams", "unpack-cams", "day"):
        print(__doc__)
        return 2
    at = _opt(argv, "--at")
    now = datetime.strptime(at, "%Y%m%d%H%M").replace(tzinfo=UTC) if at else datetime.now(UTC)
    d = _opt(argv, "--day")
    day = datetime.strptime(d, "%Y%m%d").replace(tzinfo=UTC) if d else sat_day(now)
    if argv[0] == "day":
        print(f"{day:%Y%m%d}")
    elif argv[0] == "build":
        build(Path(argv[1]), day, now)
    elif argv[0] == "fetch-cams":
        if (SAT_DIR / f"{day:%Y%m%d}" / CAMS_FILE).exists():
            print(f"satcheck: the CAMS columns for {day:%-d %b} are already on disk, so nothing is asked of the store")
        else:
            fetch_cams(day)
    elif argv[0] == "pack-cams":
        pack_cams(day)
    else:
        p = unpack_cams(Path(argv[1]))
        print(f"wrote {p}" if p else "nothing written")
        return 0 if p else 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
