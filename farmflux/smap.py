"""Soil moisture measured by SMAP (NASA): the newest retrieval at each place over the lower 48.

    python -m farmflux.smap list [--days 4]      # which half orbits the archive holds (no login)
    python -m farmflux.smap fetch [--days 4]     # needs EARTHDATA_TOKEN; downloads what is new, keeps a small copy
    python -m farmflux.smap describe             # print what one downloaded file holds (needs EARTHDATA_TOKEN)
    python -m farmflux.smap build 2026121612 out/2026121612   # figure and box numbers beside the model's soil moisture
    python -m farmflux.smap pack                 # print the kept map to a log as text
    python -m farmflux.smap unpack job.log       # read it back from a saved log

SMAP is a satellite radiometer that senses the water in the top 5 cm of soil from the microwave
glow of the ground. It passes near 6 am (southbound) and 6 pm (northbound) local time and sees a
given place every two to three days. The product here is "SMAP Enhanced L2 Radiometer Half-Orbit
9 km EASE-Grid Soil Moisture" (short name SPL2SMP_E) at NASA's NSIDC archive: one file for every
half orbit, ready within about a day. Values are given every 9 km, but the instrument's footprint
is about 35 km wide, so a single irrigated field is not resolved: a wet district is.

There is no retrieval over frozen or snow-covered ground, open water or dense forest, and it is
marked "not of recommended quality" under dense crops, near water, towns and mountains.

The list of files is public. The files need an Earthdata login: the same user token as for the
ammonia check, in the environment variable EARTHDATA_TOKEN (on GitHub the repository secret of
that name). The token is sent only to NASA's Earthdata login and to the NSIDC archive host, over
HTTPS, and is never printed.
"""
from __future__ import annotations

import io
import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode, urlparse

import numpy as np

from . import fetch
from .config import UTC, Domain

SHORT = "SPL2SMP_E"
PROVIDER = "NSIDC_CPRD"
CMR = "https://cmr.earthdata.nasa.gov/search/granules.json"
DATA_HOST = "data.nsidc.earthdatacloud.nasa.gov"
TOKEN_HOSTS = ("urs.earthdata.nasa.gov", DATA_HOST)         # the only hosts the token is sent to
HINT = "the account may need to accept NASA's terms for NSIDC data once (sign in at urs.earthdata.nasa.gov and open a SMAP file in a browser)"
NAME = re.compile(r"SMAP_L2_SM_P_E_(\d{5})_([AD])_(\d{8}T\d{6})_R(\d+)_(\d{3})\.h5")
GROUP = "Soil_Moisture_Retrieval_Data"
DAYS = 4                                         # SMAP sees every place in 3 days, and files arrive up to a day late
BOX = (-127.0, -65.0, 22.0, 52.0)                # west, east, south, north: the lower 48 with a margin
DIR = fetch.DATA / "smap"
ORBITS = DIR / "orbits"                          # one small file per half orbit: its retrievals inside BOX
COMPOSITE = DIR / "composite.npz"
PACK_MARK = "FARMFLUX-SMAP-SM"
J2000 = datetime(2000, 1, 1, 11, 58, 55, 816000, tzinfo=UTC)    # tb_time_seconds counts from here

# EASE-Grid 2.0 Global at 9 km (EPSG:6933): 3856 columns by 1624 rows
EASE_COLS, EASE_ROWS = 3856, 1624
EASE_CELL = 9008.055210146
EASE_X0, EASE_Y0 = -17367530.445161, 7314540.830638


# ------------------------------------------------------------------ the grid
def ease_lonlat(rows, cols) -> tuple[np.ndarray, np.ndarray]:
    """Centre longitude of each column and latitude of each row. The grid is cylindrical, so the
    longitude depends only on the column and the latitude only on the row."""
    from pyproj import Transformer

    tr = Transformer.from_crs("EPSG:6933", "EPSG:4326", always_xy=True)
    rows, cols = np.asarray(rows, "f8"), np.asarray(cols, "f8")
    lon, _ = tr.transform(EASE_X0 + (cols + 0.5) * EASE_CELL, np.zeros_like(cols))
    _, lat = tr.transform(np.zeros_like(rows), EASE_Y0 - (rows + 0.5) * EASE_CELL)
    return np.asarray(lon), np.asarray(lat)


def window(box=BOX) -> tuple[int, int, int, int]:
    """Rows r0..r1 and columns c0..c1 (ends not included) of the grid cells whose centres lie in ``box``."""
    lon, lat = ease_lonlat(np.arange(EASE_ROWS), np.arange(EASE_COLS))
    c = np.where((lon >= box[0]) & (lon <= box[1]))[0]
    r = np.where((lat >= box[2]) & (lat <= box[3]))[0]
    return int(r[0]), int(r[-1]) + 1, int(c[0]), int(c[-1]) + 1


# --------------------------------------------------------------- the archive
def parse_granules(feed: dict) -> list[dict]:
    """The half orbits in one answer of NASA's catalogue, oldest first. When a half orbit was
    processed more than once, the newest processing wins."""
    best: dict[tuple, dict] = {}
    for e in feed.get("feed", {}).get("entry", []):
        url = next((ln.get("href", "") for ln in e.get("links", [])
                    if ln.get("href", "").startswith("https://") and urlparse(ln["href"]).hostname == DATA_HOST
                    and NAME.search(ln["href"].rsplit("/", 1)[-1]) and ln["href"].endswith(".h5")), None)
        if not url:
            continue
        m = NAME.search(url.rsplit("/", 1)[-1])
        orbit, node, stamp, crid, count = m.groups()
        v = re.search(r"V(\d+)\s*$", e.get("dataset_id", ""))
        rank = (int(v.group(1)) if v else 0, int(crid), int(count))
        try:
            size = float(e.get("granule_size") or 0)
        except ValueError:
            size = 0.0
        g = {"name": m.group(0), "url": url, "orbit": int(orbit), "node": node,
             "start": datetime.strptime(stamp, "%Y%m%dT%H%M%S").replace(tzinfo=UTC), "mb": size, "rank": rank}
        if (orbit, node) not in best or rank > best[(orbit, node)]["rank"]:
            best[(orbit, node)] = g
    return sorted(best.values(), key=lambda g: g["start"])


def granules(now: datetime | None = None, days: int = DAYS) -> list[dict]:
    """Every half orbit that crossed the lower 48 in the last ``days`` days and is in the archive."""
    now = now or datetime.now(UTC)
    q = {"short_name": SHORT, "provider": PROVIDER, "page_size": 2000, "sort_key": "start_date",
         "bounding_box": f"{BOX[0]},{BOX[2]},{BOX[1]},{BOX[3]}",
         "temporal": f"{now - timedelta(days=days):%Y-%m-%dT%H:%M:%SZ},{now:%Y-%m-%dT%H:%M:%SZ}"}
    raw = fetch.http_get(f"{CMR}?{urlencode(q)}", headers={"User-Agent": "forecast-dashboard/0.1"}, tries=4, timeout=90)
    return parse_granules(json.loads(raw.decode("utf-8", "replace")))


# ------------------------------------------------------------------ one file
def read_granule(path: Path, box=BOX) -> dict:
    """The footprints of one half orbit inside ``box``: grid row and column, soil moisture (NaN
    where there is no retrieval), the quality flag and the time (seconds since 1970)."""
    import netCDF4 as nc

    with nc.Dataset(path) as d:
        g = d.groups[GROUP]

        def v(name, kind="f8"):
            var = g.variables[name]
            var.set_auto_maskandscale(False)
            return np.asarray(var[:]).astype(kind).ravel()
        lat, lon = v("latitude"), v("longitude")
        keep = (lon >= box[0]) & (lon <= box[1]) & (lat >= box[2]) & (lat <= box[3])
        sm = v("soil_moisture", "f4")[keep]
        sec = v("tb_time_seconds")[keep]
        out = {"row": v("EASE_row_index", "i4")[keep], "col": v("EASE_column_index", "i4")[keep],
               "sm": np.where((sm > 0) & (sm < 1), sm, np.nan).astype("f4"),
               "flag": v("retrieval_qual_flag", "i4")[keep].astype("u2"),
               "time": np.where(sec > 0, sec + J2000.timestamp(), np.nan),
               "lat": lat[keep].astype("f4"), "lon": lon[keep].astype("f4")}
    return out


def orbit_file(name: str) -> Path:
    return ORBITS / (name[:-3] + ".npz")


def fetch_granule(g: dict, keep_file: bool = False) -> Path:
    """Download one half orbit, keep its lower-48 footprints as a small file and drop the download."""
    from . import tropess

    dest = orbit_file(g["name"])
    if dest.exists():
        return dest
    raw = DIR / "files" / g["name"]
    tropess.download(g["url"], raw, hosts=TOKEN_HOSTS, hint=HINT)
    d = read_granule(raw)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part.npz")
    np.savez_compressed(tmp, node=np.array(g["node"]), start=np.array(g["start"].timestamp()), **d)
    tmp.replace(dest)
    if not keep_file:
        raw.unlink()
    return dest


# ------------------------------------------------------------- the kept map
def compose(names: list[str], box=BOX) -> dict | None:
    """Lay the half orbits over each other, oldest first, so every grid cell ends with its newest
    retrieval. ``seen`` marks the cells the satellite looked at, with or without a retrieval."""
    r0, r1, c0, c1 = window(box)
    lon, lat = ease_lonlat(np.arange(r0, r1), np.arange(c0, c1))
    shape = (r1 - r0, c1 - c0)
    sm = np.full(shape, np.nan, "f4")
    when = np.full(shape, np.nan, "f8")
    good = np.zeros(shape, bool)
    evening = np.zeros(shape, bool)
    seen = np.zeros(shape, bool)
    used, starts = [], []
    for name in sorted(names, key=lambda n: NAME.search(n).group(3)):
        f = orbit_file(name)
        if not f.exists():
            continue
        with np.load(f) as z:
            j, i = z["row"] - r0, z["col"] - c0
            ok = (j >= 0) & (j < shape[0]) & (i >= 0) & (i < shape[1])
            if not ok.any():
                continue
            j, i, v, t, q = j[ok], i[ok], z["sm"][ok], z["time"][ok], z["flag"][ok]
            node, start = str(z["node"]), float(z["start"])
        seen[j, i] = True
        has = np.isfinite(v)
        j, i, v, t, q = j[has], i[has], v[has], t[has], q[has]
        sm[j, i] = v
        when[j, i] = np.where(np.isfinite(t), t, start)
        good[j, i] = (q & 1) == 0
        evening[j, i] = node == "A"
        used.append(name)
        starts.append(start)
    if not used:
        return None
    return {"lat": lat.astype("f4"), "lon": lon.astype("f4"), "sm": sm, "time": when, "good": good,
            "evening": evening, "seen": seen, "files": np.array(used), "first": np.array(min(starts)),
            "last": np.array(max(starts)), "made": np.array(datetime.now(UTC).timestamp())}


def save(d: dict, path: Path | None = None) -> Path:
    path = path or COMPOSITE          # looked up when called, so a test can point COMPOSITE elsewhere
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part.npz")
    np.savez_compressed(tmp, **d)
    tmp.replace(path)
    return path


def load(path: Path | None = None) -> dict | None:
    """The kept map, or None. Times come back as ``datetime``."""
    path = path or COMPOSITE
    if not path.exists():
        return None
    with np.load(path) as z:
        d = {k: z[k] for k in z.files}
    for k in ("first", "last", "made"):
        d[k] = datetime.fromtimestamp(float(d[k]), UTC)
    d["files"] = [str(x) for x in d["files"]]
    return d


def summary(d: dict) -> str:
    n = d["sm"].size
    got = np.isfinite(d["sm"])
    return (f"{len(d['files'])} half orbits from {d['first']:%a %-d %b %HZ} to {d['last']:%a %-d %b %HZ}; "
            f"looked at {100 * d['seen'].mean():.0f}% of the lower-48 box, soil moisture retrieved over {100 * got.mean():.0f}% "
            f"({100 * (got & d['good']).sum() / n:.0f}% of recommended quality), median {np.nanmedian(d['sm']) if got.any() else float('nan'):.3f} m3/m3")


def fetch_newest(now: datetime | None = None, days: int = DAYS) -> dict | None:
    """Download the half orbits of the last ``days`` days that are not kept yet, drop the kept ones
    that are older, and write the map. A half orbit that fails to download is left out."""
    from .tropess import LoginError

    now = now or datetime.now(UTC)
    try:
        todo = granules(now, days)
    except Exception as e:  # noqa: BLE001
        kept = sorted(f.name[:-4] + ".h5" for f in ORBITS.glob("SMAP_*.npz")) if ORBITS.exists() else []
        kept = [n for n in kept if NAME.fullmatch(n) and datetime.strptime(NAME.fullmatch(n).group(3), "%Y%m%dT%H%M%S").replace(tzinfo=UTC) >= now - timedelta(days=days)]
        print(f"smap: NASA's catalogue could not be read ({type(e).__name__}: {e}); using the {len(kept)} half orbits kept from before")
        d = compose(kept)
        if d is None:
            return None
        save(d)
        d = load()
        print("smap: " + summary(d))
        return d
    if not todo:
        print(f"smap: the archive lists no half orbits over the lower 48 for the last {days} days")
        return None
    new = failed = 0
    for g in todo:
        if orbit_file(g["name"]).exists():
            continue
        try:
            fetch_granule(g)
            new += 1
        except LoginError as e:
            print(f"smap: {e}")
            failed = len(todo)
            break
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"smap: {g['name']} failed ({type(e).__name__}: {e})")
    keep = {orbit_file(g["name"]).name for g in todo}
    for f in ORBITS.glob("*.npz") if ORBITS.exists() else []:
        if f.name not in keep:
            f.unlink()
    d = compose([g["name"] for g in todo])
    print(f"smap: {len(todo)} half orbits in the archive for the last {days} days, {new} downloaded now, {failed} failed")
    if d is None:
        return None
    save(d)
    d = load()
    print("smap: " + summary(d))
    return d


# ------------------------------------------------------------ for the maps
def grid(dom: Domain, d: dict):
    """A map grid for the part of the kept map that covers ``dom``, and the index arrays to cut any
    of its fields to it: ``d["sm"][np.ix_(j, i)]``."""
    from .icing import Grid

    w, e, s, n = dom.extent
    j = np.where((d["lat"] >= s - 0.5) & (d["lat"] <= n + 0.5))[0]
    i = np.where((d["lon"] >= w - 0.5) & (d["lon"] <= e + 0.5))[0]
    lon, lat = np.meshgrid(d["lon"][i], d["lat"][j])
    return Grid(f"smap{len(i)}x{len(j)}", dom, lon, lat, (j[0], j[-1] + 1, i[0], i[-1] + 1)), j, i


def cell_of(lon, lat) -> tuple[np.ndarray, np.ndarray]:
    """Row and column of the 9 km grid cell that holds each point."""
    from pyproj import Transformer

    x, y = Transformer.from_crs("EPSG:4326", "EPSG:6933", always_xy=True).transform(np.asarray(lon, "f8"), np.asarray(lat, "f8"))
    return np.floor((EASE_Y0 - y) / EASE_CELL).astype("i8"), np.floor((x - EASE_X0) / EASE_CELL).astype("i8")


def model_on_cells(lon, lat, field, win, footprint: int = 3) -> np.ndarray:
    """A model field averaged into the 9 km cells of ``win`` (rows r0..r1, columns c0..c1 of the
    whole grid), then averaged over ``footprint`` by ``footprint`` cells, because what SMAP reports
    for a 9 km cell is really the mean of a patch about 30 km wide. NaN where the model has nothing."""
    from scipy.ndimage import uniform_filter

    r0, r1, c0, c1 = win
    row, col = cell_of(lon, lat)
    a = np.asarray(field, "f8")
    ok = np.isfinite(a) & (row >= r0) & (row < r1) & (col >= c0) & (col < c1)
    shape = (r1 - r0, c1 - c0)
    k = (row[ok] - r0) * shape[1] + (col[ok] - c0)
    tot = np.bincount(k, weights=a[ok], minlength=shape[0] * shape[1]).reshape(shape)
    cnt = np.bincount(k, minlength=shape[0] * shape[1]).reshape(shape).astype("f8")
    if footprint > 1:
        tot = uniform_filter(tot, footprint, mode="constant")
        cnt = uniform_filter(cnt, footprint, mode="constant")
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(cnt > 1e-9, tot / cnt, np.nan).astype("f4")


def numbers(dom: Domain, d: dict, model: np.ndarray | None = None) -> dict:
    """For every target box: the mean of SMAP's soil moisture, how much of the box has a retrieval
    and how much of it is of recommended quality (%), when the passes were, and, when ``model`` (on
    the cells of ``grid(dom, d)``) is given, the model's mean over the same cells."""
    g, j, i = grid(dom, d)
    sm, good, when = d["sm"][np.ix_(j, i)], d["good"][np.ix_(j, i)], d["time"][np.ix_(j, i)]
    out = {}
    for t in dom.targets:
        w, e, s, n = t.box
        m = (g.lon >= w) & (g.lon <= e) & (g.lat >= s) & (g.lat <= n)
        got = m & np.isfinite(sm)
        if not m.any():
            continue
        rec = {"cells": int(m.sum()), "cover": round(float(100.0 * got.sum() / m.sum()), 1),
               "good": round(float(100.0 * (got & good).sum() / m.sum()), 1)}
        if got.any():
            rec.update(sm=round(float(sm[got].mean()), 3), newest=float(np.nanmax(when[got])), oldest=float(np.nanmin(when[got])))
            if model is not None:
                both = got & np.isfinite(model)
                if both.any():
                    rec.update(model=round(float(model[both].mean()), 3), diff=round(float((sm[both] - model[both]).mean()), 3))
        out[t.key] = rec
    return out


# ------------------------------------------------------------------ the figure
DIFF_LEVELS = [-0.20, -0.15, -0.10, -0.05, -0.02, 0.02, 0.05, 0.10, 0.15, 0.20]
DIFF_COLORS = ["#5e3a0c", "#8a5a1f", "#b48545", "#d6b684", "#ecdcc0", "#eceeed", "#c5e4df", "#8ccbc2", "#4aa59c", "#197a74", "#0b4f4c"]
NO_VALUE = "#c9ced6"


def figure(dom: Domain, d: dict, run, when_model: datetime | None, model_cells: np.ndarray | None, out: Path):
    """Three maps: SMAP's newest soil moisture, the model's, and SMAP minus the model."""
    from matplotlib.colors import BoundaryNorm, ListedColormap, Normalize

    from . import maps as M
    from . import style as S
    from .config import fmt_local

    g, j, i = grid(dom, d)
    sm, good, seen = d["sm"][np.ix_(j, i)], d["good"][np.ix_(j, i)], d["seen"][np.ix_(j, i)]
    L = M.Layout(dom, 3, key_h=1.5, bar_y=0.95)

    def water(ax):          # sea and lakes over the fills, so "no value" grey marks land only
        for k in ("ocean", "lakes"):
            ax.add_feature(M._features()[k], zorder=2.6)
    span = f"{fmt_local(dom, d['first']).split(',')[0]} to {fmt_local(dom, d['last']).split(',')[0]}"
    ax = L.axes[0]
    M.base(ax, dom, lw=0.8)
    M.fill(ax, g, np.where(seen & ~np.isfinite(sm), 1.0, np.nan), ListedColormap([NO_VALUE]), Normalize(0, 2), zorder=1.9)
    M.fill(ax, g, sm, S.SOILW_CMAP, S.SOILW_NORM)
    poor = np.isfinite(sm) & ~good
    if poor.any():
        M.hatch(ax, g, poor, hatch="////", sigma=1)
    water(ax)
    M.tag(ax, "SMAP · measured", f"newest pass at each place, {span}")
    ax = L.axes[1]
    M.base(ax, dom, labels=False, lw=0.8)
    field = run.get("soilw", when_model) if run is not None and when_model is not None else None
    if field is not None:
        M.fill(ax, run, field, S.SOILW_CMAP, S.SOILW_NORM)
        M.tag(ax, f"{run.label} · model", f"4 cm deep, {fmt_local(dom, when_model)}")
    else:
        M.tag(ax, "Model", "no model soil moisture for this build")
    ax = L.axes[2]
    M.base(ax, dom, labels=False, lw=0.8)
    cmap, norm = ListedColormap(DIFF_COLORS[1:-1]), None
    cmap.set_under(DIFF_COLORS[0])
    cmap.set_over(DIFF_COLORS[-1])
    norm = BoundaryNorm(DIFF_LEVELS, cmap.N)
    if model_cells is not None:
        M.fill(ax, g, sm - model_cells, cmap, norm)
        water(ax)
        M.tag(ax, "SMAP minus model", "green: the ground is wetter than the model has it")
    else:
        M.tag(ax, "SMAP minus model", "no model soil moisture for this build")
    L.bar(0.012, 0.40, S.SOILW_CMAP, S.SOILW_NORM, "Volumetric soil moisture in the top 5 cm (m³/m³)", ticks=S.SOILW_LEVELS, extend="both")
    L.bar(0.676, 0.312, cmap, norm, "SMAP minus model (m³/m³)",
          ticks=DIFF_LEVELS, ticklabels=[f"{v:+g}".replace("-", "−") for v in DIFF_LEVELS], extend="both")
    L.key(0.012, 0.9, [("box", NO_VALUE, "SMAP passed but has no value (frozen or snow-covered ground, dense forest)"),
                       ("hatch", None, "value not of recommended quality (dense plants, water, towns or mountains nearby)")])
    L.note("SMAP senses a patch about 35 km wide, so it shows a wet district, not a single field; for the third map the model is averaged "
           "over about 30 km. Nearly frozen ground can read too dry.")
    return M.save(L.fig, out)


def model_start(run, cycle: datetime, hours: int = 12) -> datetime | None:
    """The first hour of the run that has soil moisture on disk."""
    for h in range(0, hours + 1):
        t = cycle + timedelta(hours=h)
        if run.has(t) and run.get("soilw", t) is not None:
            return t
    return None


def build(cycle: datetime, out: Path) -> dict | None:
    """Add the figure ``soil_smap`` to each region's "Soil" group and a ``smap`` block to brief.json.
    Without a kept map (no token, or the download failed) the block and figures are taken out."""
    from . import style as S
    from .config import BRIEF_DOMAINS, TH, fmt_local
    from .cube import Run

    S.setup()
    brief_file = out / "brief.json"
    brief = json.loads(brief_file.read_text())
    for dom in BRIEF_DOMAINS:
        info = brief["domains"][dom.key]
        info["figures"] = [f for f in info["figures"] if f["id"] != "soil_smap"]
    brief.pop("smap", None)
    d = load()
    if d is None:
        brief_file.write_text(json.dumps(brief, indent=1))
        print("smap: no SMAP map on disk (python -m farmflux.smap fetch needs EARTHDATA_TOKEN), so the page goes without it")
        return None
    age_h = (datetime.now(UTC) - d["last"]).total_seconds() / 3600.0
    block = {"product": "SMAP Enhanced L2 Radiometer Half-Orbit 9 km EASE-Grid Soil Moisture (SPL2SMP_E), NASA NSIDC DAAC",
             "passes": len(d["files"]), "first": d["first"].strftime("%Y-%m-%dT%H:%MZ"), "last": d["last"].strftime("%Y-%m-%dT%H:%MZ"),
             "dry": TH.s_dry, "wet": TH.s_wet, "domains": {}}
    for dom in BRIEF_DOMAINS:
        info = brief["domains"][dom.key]
        g, j, i = grid(dom, d)
        r0, _, c0, _ = window()
        win = (r0 + int(j[0]), r0 + int(j[-1]) + 1, c0 + int(i[0]), c0 + int(i[-1]) + 1)
        run = when = cells = None
        try:
            run = Run("rrfs", cycle, dom)
            when = model_start(run, cycle)
            if when is not None:
                cells = model_on_cells(run.lon, run.lat, run.get("soilw", when), win)
        except Exception as e:  # noqa: BLE001
            print(f"smap {dom.key}: model soil moisture left out ({type(e).__name__}: {e})")
            run = when = cells = None
        p = figure(dom, d, run, when, cells, out / dom.key / "soil_smap.png")
        num = numbers(dom, d, cells)
        for rec in num.values():
            for k in ("newest", "oldest"):
                if k in rec:
                    t = datetime.fromtimestamp(round(rec[k] / 3600.0) * 3600, UTC)
                    rec[k] = fmt_local(dom, t)
            if "sm" in rec:
                rec["state"] = "dry" if rec["sm"] < TH.s_dry else ("wet" if rec["sm"] >= TH.s_wet else "moist")
        span = f"{fmt_local(dom, d['first']).split(',')[0]} to {fmt_local(dom, d['last']).split(',')[0]}"
        fig = {"id": "soil_smap", "group": "Soil", "title": f"Soil moisture measured by satellite, {span}, beside the model",
               "source": "NASA SMAP enhanced 9 km soil moisture (SPL2SMP_E) from the NSIDC DAAC"
                         + (f"; model: {run.init_label()}" if cells is not None else ""),
               "note": f"First map: the newest SMAP value at each place from the last {DAYS} days. Second map: the model's soil moisture "
                       "at the start of its run. Third map: the first minus the second. Where it is green in dry weather, the ground "
                       "is wetter than the model has it, which points to irrigation or flooding that the model does not know about.",
               "file": f"{dom.key}/{p.name}"}
        k = max([n for n, f in enumerate(info["figures"]) if f.get("group") == "Soil"], default=len(info["figures"]) - 1)
        info["figures"].insert(k + 1, fig)
        block["domains"][dom.key] = {"span": span, "model": run.init_label() if cells is not None else None,
                                     "model_time": fmt_local(dom, when) if cells is not None else None, "targets": num}
        print(f"smap {dom.key}: " + ", ".join(f"{k} {v.get('sm', float('nan')):.2f} (model {v.get('model', float('nan')):.2f}, {v['cover']:.0f}% of the box)"
                                              for k, v in num.items()), flush=True)
    brief["smap"] = block
    brief_file.write_text(json.dumps(brief, indent=1))
    print(f"smap: {len(d['files'])} half orbits, newest started {age_h:.0f} h ago")
    return block


# ------------------------------------------------------ a copy that fits in a log
def pack(path: Path | None = None) -> bool:
    """Print the kept map to the log as text: soil moisture to three decimals, times to the hour."""
    from .tropess import print_block

    path = path or COMPOSITE
    if not path.exists():
        print("smap pack: no map on disk")
        return False
    with np.load(path) as z:
        d = {k: z[k] for k in z.files}
    t0 = float(d["first"])
    small = {"lat": d["lat"], "lon": d["lon"], "sm": np.round(d["sm"], 3).astype("f4"),
             "hours": np.where(np.isfinite(d["time"]), np.round((d["time"] - t0) / 3600.0), -1).astype("i2"),
             "good": d["good"], "evening": d["evening"], "seen": d["seen"],
             "files": d["files"], "first": d["first"], "last": d["last"], "made": d["made"]}
    buf = io.BytesIO()
    np.savez_compressed(buf, **small)
    print_block(PACK_MARK, f"{datetime.fromtimestamp(float(d['last']), UTC):%Y%m%d%H}", buf.getvalue())
    return True


def unpack(log: Path, path: Path | None = None) -> Path | None:
    from .tropess import read_blocks

    path = path or COMPOSITE

    blocks = read_blocks(log, PACK_MARK)
    if not blocks:
        print("smap unpack: no packed map in this log")
        return None
    with np.load(io.BytesIO(blocks[-1][1])) as z:
        d = {k: z[k] for k in z.files}
    hours = d.pop("hours").astype("f8")
    d["time"] = np.where(hours >= 0, float(d["first"]) + hours * 3600.0, np.nan)
    return save(d, path)


# ------------------------------------------------------------------ command line
def _opt(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("list", "fetch", "describe", "pack", "unpack", "build"):
        print(__doc__)
        return 2
    days = int(_opt(argv, "--days") or DAYS)
    at = _opt(argv, "--at")
    now = datetime.strptime(at, "%Y%m%d%H%M").replace(tzinfo=UTC) if at else datetime.now(UTC)
    if argv[0] == "build":
        build(datetime.strptime(argv[1], "%Y%m%d%H").replace(tzinfo=UTC), Path(argv[2]))
    elif argv[0] == "list":
        got = granules(now, days)
        for g in got:
            print(f"  {g['name']}  {'6 pm' if g['node'] == 'A' else '6 am'} pass  starts {g['start']:%a %-d %b %H:%MZ}  {g['mb']:.1f} MB")
        newest = f"; the newest started {(now - got[-1]['start']).total_seconds() / 3600:.1f} h ago" if got else ""
        print(f"smap: {len(got)} half orbits over the lower 48 in the last {days} days, {sum(g['mb'] for g in got):.0f} MB in all{newest}")
    elif argv[0] == "fetch":
        return 0 if fetch_newest(now, days) is not None else 1
    elif argv[0] == "describe":
        from . import tropess

        got = granules(now, days)
        if not got:
            print("smap: nothing to describe")
            return 1
        g = max(got, key=lambda g: g["mb"])
        raw = DIR / "files" / g["name"]
        if not raw.exists():
            tropess.download(g["url"], raw, hosts=TOKEN_HOSTS, hint=HINT)
        tropess.describe(raw)
        d = read_granule(raw)
        lon, lat = ease_lonlat(d["row"], d["col"])
        print(f"read {len(d['sm'])} footprints in the box, {int(np.isfinite(d['sm']).sum())} with soil moisture")
        if len(d["sm"]):
            print(f"grid check: latitude differs from the file by at most {np.abs(lat - d['lat']).max():.5f} deg, "
                  f"longitude by at most {np.abs(lon - d['lon']).max():.5f} deg")
            flags, counts = np.unique(d["flag"], return_counts=True)
            print("quality flags: " + ", ".join(f"{int(f)} ({int(f):016b}) x{int(c)}" for f, c in sorted(zip(flags, counts), key=lambda x: -x[1])[:12]))
            t = d["time"][np.isfinite(d["time"])]
            if t.size:
                print(f"times: {datetime.fromtimestamp(float(t.min()), UTC):%Y-%m-%d %H:%M:%SZ} to {datetime.fromtimestamp(float(t.max()), UTC):%H:%M:%SZ}; "
                      f"the file name says {g['start']:%Y-%m-%d %H:%M:%SZ}")
    elif argv[0] == "pack":
        return 0 if pack() else 1
    else:
        p = unpack(Path(argv[1]))
        print(f"wrote {p}: {summary(load(p))}" if p else "nothing written")
        return 0 if p else 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
