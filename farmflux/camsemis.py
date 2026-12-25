"""CAMS global emission inventories (ECMWF, Copernicus): a stand-in for the emissions of the ECMWF model.

The CAMS global forecast does not publish the emissions it applies. Copernicus does publish the
monthly CAMS global inventories: CAMS-GLOB-ANT for human sources, farms among them, and
CAMS-GLOB-SOIL for NO from soils. This module downloads the two fields the briefing compares with
GEOS-CF, for one month, and keeps only the lower 48.

How close this is to the forecast: ECMWF's notes for cycle 49r1 (November 2024) name CAMS-GLOB-ANT 6.1
and CAMS-GLOB-SOIL 2.4. Since cycle 50r1 (12 May 2026) the forecast uses CAMS-GLOB-ANT-M1 for human
sources, a merged inventory that takes US EPA emissions over North America, and M1 is not in the
store. So over the United States the ammonia map here (v6.2, built on EDGAR) is the published
global inventory and not the one the forecast applies. The notes for 50r1 do not mention a change
to soil NO.

    python -m farmflux.camsemis check                  # what the store offers, no download
    python -m farmflux.camsemis fetch [YYYYMM]         # farm ammonia and soil NO for that month
    python -m farmflux.camsemis fetch-cycle YYYYMMDDHH # the month, or two, that a briefing from that cycle shows
    python -m farmflux.camsemis pack [YYYYMM]          # print the small file to the log as text
    python -m farmflux.camsemis unpack job.log         # read it back out of a saved log

What the store held in December 2026: CAMS-GLOB-ANT v6.2 (0.1 degree, monthly, years to 2026) with
ammonia by sector, where livestock (agl) and fertilized soils (ags) carried 83% of the lower-48 total
for December; and CAMS-GLOB-SOIL v2.4 (0.5 degree, monthly, years to 2023) with total soil NO.
The ammonia file is 665 MB for a year, so ``fetch`` keeps only the month and the box (0.3 MB).

Needs the same personal key as CAMS itself (environment variable ADS_API_KEY, never printed).
Without it every command stops with a short note and exit status 0.
"""
from __future__ import annotations

import base64
import io
import json
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import cams

DATASET = "cams-global-emission-inventories"
EMIS_DIR = cams.CAMS_DIR.parent / "camsemis"
BOX = cams.PACK_BOX                           # west, east, south, north: both briefing regions
MARK = "FARMFLUX-CAMSEMIS-PACK"
# What to ask for. ``source`` and ``variable`` are matched against the names the store offers, and
# ``sectors`` against the variables inside the files: the first group that is found whole is summed.
WANT = {
    "nh3_agr": {"source": ("anthropogenic",), "variable": ("ammonia",),
                "sectors": (("agl", "ags"), ("agriculture_livestock", "agriculture_soils"), ("agr",)),
                "what": "ammonia from livestock and fertilized soils"},
    "no_soil": {"source": ("soil",), "variable": ("nitrogen_oxides", "nitrogen_monoxide", "nox", "nitrogen"),
                "sectors": (("TotalSoilEmis",), ("total",), ("sum",)),
                "what": "NO from soils"},
}


def constraints(inputs: dict | None = None) -> dict:
    import requests

    r = requests.post(f"{cams.URL}/retrieve/v1/processes/{DATASET}/constraints",
                      json={"inputs": inputs or {}}, headers={"PRIVATE-TOKEN": cams.key()}, timeout=90)
    if r.status_code >= 400:
        raise RuntimeError(f"constraints call failed with HTTP {r.status_code}: {r.text[:400]}")
    return r.json()


def _version_key(v: str):
    nums = [int(n) for n in re.findall(r"\d+", v)]
    return (0, nums) if nums else (-1, [])


def _pick(offered: list[str], words: tuple[str, ...]) -> str | None:
    """The offered name that equals one of ``words``, or else the first that contains one."""
    low = {o.lower(): o for o in offered}
    for w in words:
        if w in low:
            return low[w]
    for w in words:
        hit = sorted(o for o in offered if w in o.lower())
        if hit:
            return hit[0]
    return None


def resolve(tag: str, year: int) -> dict | None:
    """A complete request for one of the WANT entries: newest version, the year asked or the newest before it."""
    want = WANT[tag]
    top = constraints({})
    source = _pick(top.get("source", []), want["source"])
    if source is None:
        print(f"{tag}: no source like {want['source']} among {top.get('source')}")
        return None
    c = constraints({"source": [source]})
    variable = _pick(c.get("variable", []), want["variable"])
    if variable is None:
        print(f"{tag}: no variable like {want['variable']} for source {source}: {c.get('variable')}")
        return None
    c = constraints({"source": [source], "variable": [variable]})
    versions = sorted((v for v in c.get("version", []) if re.search(r"\d", v)), key=_version_key)
    for version in reversed(versions or c.get("version", [])):
        cv = constraints({"source": [source], "variable": [variable], "version": [version]})
        years = sorted(int(y) for y in cv.get("year", []) if str(y).isdigit())
        if not years:
            continue
        use = max((y for y in years if y <= year), default=years[0])
        req = {"source": [source], "variable": [variable], "version": [version], "year": [str(use)]}
        for k in ("data_format", "format"):
            if k in top:
                vals = top[k]
                req[k] = next((v for v in vals if "zip" in v), vals[0])
        return {"request": req, "source": source, "variable": variable, "version": version, "year": use,
                "years": (years[0], years[-1])}
    print(f"{tag}: no version with a year list for {source} / {variable}")
    return None


def check() -> int:
    print(cams.describe_key())
    if not cams.key():
        return 0
    try:
        top = constraints({})
    except Exception as e:  # noqa: BLE001
        print(f"Could not read the dataset description: {e}")
        return 1
    for k, v in top.items():
        print(f"{k} ({len(v)}): {v if len(v) <= 80 else v[:80] + ['...']}")
    for source in top.get("source", []):
        try:
            c = constraints({"source": [source]})
        except Exception as e:  # noqa: BLE001
            print(f"\n[{source}] failed: {e}")
            continue
        yrs = sorted(c.get("year", []))
        print(f"\n[{source}] versions {sorted(c.get('version', []), key=_version_key)}; "
              f"years {yrs[0] if yrs else '-'} to {yrs[-1] if yrs else '-'}; variables {sorted(c.get('variable', []))}")
    now = datetime.now(timezone.utc)
    for tag in WANT:
        r = resolve(tag, now.year)
        print(f"\n{tag}: {json.dumps(r) if r else 'not resolved'}")
    return 0


def _header(ds) -> None:
    print("   dims:", {k: len(v) for k, v in ds.dimensions.items()})
    for k in ds.ncattrs():
        print(f"   @{k}: {str(ds.getncattr(k))[:160]}")
    for name, v in ds.variables.items():
        attrs = {a: str(v.getncattr(a))[:70] for a in v.ncattrs() if a in ("units", "long_name", "standard_name", "molecular_weight", "calendar")}
        print(f"   {name:28s} {str(v.dimensions):34s} {attrs}")


def _month_index(ds, year: int, month: int) -> int:
    import netCDF4

    tname = next((n for n in ("time", "Time", "date") if n in ds.variables), None)
    if tname is None:
        return month - 1
    t = ds.variables[tname]
    n = len(t)
    try:
        dates = netCDF4.num2date(t[:], t.units, getattr(t, "calendar", "standard"))
        hits = [k for k, d in enumerate(dates) if d.year == year and d.month == month]
        if hits:
            return hits[0]
        hits = [k for k, d in enumerate(dates) if d.month == month]       # another year: newest same month
        if hits:
            return hits[-1]
    except Exception as e:  # noqa: BLE001
        print(f"   time axis not decoded ({type(e).__name__}: {e}); taking month number as the index")
    return (n - 12 + month - 1) if n >= 12 else min(month - 1, n - 1)


def _crop(ds, name: str, k: int):
    """One month of one variable over BOX: (lat ascending, lon ascending in -180..180, values)."""
    latn = next(n for n in ("lat", "latitude", "Latitude") if n in ds.variables)
    lonn = next(n for n in ("lon", "longitude", "Longitude") if n in ds.variables)
    lat = np.asarray(ds.variables[latn][:], "f8")
    lon = np.asarray(ds.variables[lonn][:], "f8")
    lon180 = np.where(lon > 180, lon - 360, lon)
    w, e, s, n = BOX
    j = np.where((lat >= s) & (lat <= n))[0]
    i = np.where((lon180 >= w) & (lon180 <= e))[0]
    v = ds.variables[name]
    dims = v.dimensions
    sel = []
    for d in dims:
        if d == ds.variables[latn].dimensions[0]:
            sel.append(slice(j[0], j[-1] + 1))
        elif d == ds.variables[lonn].dimensions[0]:
            sel.append(slice(i[0], i[-1] + 1))
        else:
            sel.append(k if len(ds.dimensions[d]) > 1 else 0)
    a = np.ma.filled(v[tuple(sel)].astype("f8"), np.nan)
    la, lo = lat[j], lon180[i]
    if la[0] > la[-1]:
        la, a = la[::-1], a[::-1]
    if lo[0] > lo[-1]:
        lo, a = lo[::-1], a[:, ::-1]
    return la, lo, a


def _read(path: Path, tag: str, year: int, month: int) -> dict | None:
    import netCDF4

    with netCDF4.Dataset(path) as ds:
        print(f"\n{path.name}  {path.stat().st_size / 1e6:.1f} MB")
        _header(ds)
        maps = [n for n, v in ds.variables.items() if v.ndim >= 2 and n not in ds.dimensions]
        group = next((g for g in WANT[tag]["sectors"] if all(n in maps for n in g)), None)
        if group is None:
            if len(maps) == 1:
                group = (maps[0],)
            else:
                print(f"   none of the sector groups {WANT[tag]['sectors']} is in this file")
                return None
        k = _month_index(ds, year, month)
        total, units = None, ""
        for name in group:
            lat, lon, a = _crop(ds, name, k)
            units = getattr(ds.variables[name], "units", "")
            print(f"   {name}: month index {k}, units '{units}', box mean {np.nanmean(a):.3e}, max {np.nanmax(a):.3e}, shape {a.shape}")
            total = a if total is None else total + a
        return {"lat": lat.astype("f4"), "lon": lon.astype("f4"), "v": total.astype("f4"), "units": units,
                "sectors": list(group), "file": path.name}


def month_file(year: int, month: int, root: Path | None = None) -> Path:
    return Path(root or EMIS_DIR) / f"camsemis_{year}{month:02d}.npz"


def fetch(year: int, month: int, root: Path | None = None, keep_raw: bool = False) -> Path | None:
    """Download the month's two fields and save them as one small file. Returns its path."""
    if not cams.key():
        print("No ADS_API_KEY in the environment, so the CAMS emission inventory is left out.")
        return None
    try:
        client = cams._client(progress=False)  # no progress bar: it floods a build log
    except cams.StoreDown as e:
        print(f"{e} The CAMS emission inventory is left out.")
        return None
    out = month_file(year, month, root)
    out.parent.mkdir(parents=True, exist_ok=True)
    save, meta = {}, {"year": year, "month": month, "fields": {}}
    for tag in WANT:
        try:
            r = resolve(tag, year)
            if r is None:
                continue
            print(f"\nRequesting {tag}: {r['request']}")
            raw = out.parent / f"raw_{tag}"
            raw.mkdir(exist_ok=True)
            archive = raw / "download.zip"
            client.retrieve(DATASET, r["request"], str(archive))
            print(f"   downloaded {archive.stat().st_size / 1e6:.1f} MB")
            files = []
            if zipfile.is_zipfile(archive):
                with zipfile.ZipFile(archive) as z:
                    for name in z.namelist():
                        print(f"   in the zip: {name}  {z.getinfo(name).file_size / 1e6:.1f} MB")
                        if name.endswith((".nc", ".nc4")):
                            dest = raw / Path(name).name
                            dest.write_bytes(z.read(name))
                            files.append(dest)
            else:
                dest = raw / "download.nc"
                archive.rename(dest)
                files.append(dest)
            got = None
            for f in files:
                got = _read(f, tag, r["year"], month) or got
            if not keep_raw:
                for f in raw.glob("*"):
                    f.unlink()
                raw.rmdir()
            if got is None:
                continue
            save[f"{tag}"] = got["v"]
            save[f"{tag}_lat"], save[f"{tag}_lon"] = got["lat"], got["lon"]
            meta["fields"][tag] = {"source": r["source"], "variable": r["variable"], "version": r["version"],
                                   "year": r["year"], "years": list(r["years"]), "units": got["units"],
                                   "sectors": got["sectors"], "file": got["file"]}
        except Exception as e:  # noqa: BLE001
            print(f"{tag}: failed ({type(e).__name__}: {str(e)[:600]})")
    if not save:
        print("camsemis: nothing downloaded")
        return None
    meta["complete"] = len(meta["fields"]) == len(WANT)
    save["meta"] = np.array(json.dumps(meta))
    np.savez_compressed(out, **save)
    print(f"\nwrote {out}  {out.stat().st_size / 1e3:.0f} kB  {json.dumps(meta)}")
    return out


def complete(year: int, month: int, root: Path | None = None) -> bool:
    """True when the month's file is on disk and holds every field in WANT."""
    path = month_file(year, month, root)
    if not path.exists():
        return False
    try:
        fields = json.loads(str(np.load(path, allow_pickle=False)["meta"]))["fields"]
    except Exception:  # noqa: BLE001
        return False
    return all(tag in fields for tag in WANT)


def months_for(cycle: datetime) -> list[tuple[int, int]]:
    """The months the briefing days of a cycle fall in: usually one, two at the turn of a month."""
    from datetime import timedelta

    out = []
    for d in range(0, 6):
        t = cycle + timedelta(days=d)
        if (t.year, t.month) not in out:
            out.append((t.year, t.month))
    return out


def load(year: int, month: int, root: Path | None = None) -> dict | None:
    """The month's fields in ng per m2 per s: {tag: {"lat", "lon", "v", ...meta}}. None when not on disk."""
    path = month_file(year, month, root)
    if not path.exists():
        return None
    z = np.load(path, allow_pickle=False)
    meta = json.loads(str(z["meta"]))
    out = {"meta": meta}
    for tag, m in meta["fields"].items():
        out[tag] = {"lat": z[f"{tag}_lat"].astype("f8"), "lon": z[f"{tag}_lon"].astype("f8"),
                    "v": z[tag].astype("f8") * 1e12, **m}           # kg to ng
    return out


def print_pack(path: Path) -> None:
    raw = path.read_bytes()
    text = base64.b64encode(raw).decode()
    print(f"{MARK} BEGIN {path.name} {len(raw)}")
    for k in range(0, len(text), 120):
        print(text[k:k + 120])
    print(f"{MARK} END")


def unpack(log: Path, root: Path | None = None) -> Path | None:
    lines = log.read_text(errors="replace").splitlines()
    clean = [re.sub(r"^\S*\d{4}-\d\d-\d\dT[\d:.]+Z ", "", ln).strip() for ln in lines]
    try:
        a = next(k for k, ln in enumerate(clean) if ln.startswith(MARK + " BEGIN"))
        b = next(k for k, ln in enumerate(clean) if ln.startswith(MARK + " END") and k > a)
    except StopIteration:
        print("camsemis unpack: no packed file in this log")
        return None
    _, _, name, size = clean[a].split()
    raw = base64.b64decode("".join(clean[a + 1:b]))
    if len(raw) != int(size) or not re.fullmatch(r"camsemis_\d{6}\.npz", name):
        print(f"camsemis unpack: {len(raw)} bytes read, {size} expected, name {name!r}: not used")
        return None
    np.load(io.BytesIO(raw), allow_pickle=False)                     # must be a plain array file
    path = Path(root or EMIS_DIR) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return path


def _ym(text: str | None) -> tuple[int, int]:
    if text:
        if not re.fullmatch(r"\d{6}", text):
            raise SystemExit("month must be YYYYMM")
        return int(text[:4]), int(text[4:])
    now = datetime.now(timezone.utc)
    return now.year, now.month


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "check":
        return check()
    if cmd in ("fetch", "fetch-cycle"):
        if cmd == "fetch":
            months = [_ym(rest[0] if rest else None)]
        else:
            if not rest or not re.fullmatch(r"\d{10}", rest[0]):
                raise SystemExit("cycle must be YYYYMMDDHH")
            months = months_for(datetime.strptime(rest[0], "%Y%m%d%H").replace(tzinfo=timezone.utc))
        for y, m in months:
            if complete(y, m):
                print(f"camsemis: {month_file(y, m).name} is already on disk")
            else:
                fetch(y, m)
        return 0
    if cmd == "pack":
        y, m = _ym(rest[0] if rest else None)
        if month_file(y, m).exists():
            print_pack(month_file(y, m))
        else:
            print("camsemis pack: nothing on disk for that month")
        return 0
    if cmd == "unpack":
        p = unpack(Path(rest[0]))
        print(f"camsemis unpack: {p}" if p else "camsemis unpack: nothing written")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
