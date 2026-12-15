"""CAMS global composition forecast (ECMWF) from the Copernicus Atmosphere Data Store.

CAMS needs a personal ADS key. This module reads it from the environment variable
ADS_API_KEY and never prints it. Without the key every command here stops with a
short message and exit status 0, so a build without CAMS still works.

    python -m farmflux.cams check                 # what the store offers, no download
    python -m farmflux.cams fetch 20261214 00 data/cams   # regional subset for one run

CAMS runs at 00 and 12 UTC, out to 120 hours. ECMWF guarantees the 00 UTC run by
10:00 UTC, so the 00 UTC run is the one an afternoon briefing can use.
"""
from __future__ import annotations

import json
import os
import re
import sys
import zipfile
from pathlib import Path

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
WORDS = ("ammoni", "nitr", "dust", "particulate", "ozone")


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


def _client():
    import cdsapi

    return cdsapi.Client(url=URL, key=key())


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


def fetch(day: str, hour: str, out: str | Path) -> list[Path]:
    """Download the lower-48 subset of one CAMS run. Returns the NetCDF files written."""
    if not key():
        print("No ADS_API_KEY in the environment, so CAMS is left out.")
        return []
    out = Path(out) / f"{day}{hour}"
    out.mkdir(parents=True, exist_ok=True)
    date = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
    base = {"date": [f"{date}/{date}"], "time": [f"{hour}:00"], "leadtime_hour": LEADS,
            "type": ["forecast"], "data_format": "netcdf_zip", "area": AREA}
    jobs = [("single", {**base, "variable": _known(SINGLE_LEVEL)}),
            ("level", {**base, "variable": _known(MODEL_LEVEL), "model_level": [SURFACE_MODEL_LEVEL]})]
    written: list[Path] = []
    client = _client()
    for tag, request in jobs:
        if not request["variable"]:
            continue
        target = out / f"cams_{tag}.zip"
        print(f"Requesting {tag}: {request['variable']}")
        client.retrieve(DATASET, request, str(target))
        with zipfile.ZipFile(target) as z:
            for name in z.namelist():
                dest = out / f"cams_{tag}_{Path(name).name}"
                dest.write_bytes(z.read(name))
                written.append(dest)
        target.unlink()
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


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("check", "fetch"):
        print(__doc__)
        return 2
    if argv[0] == "check":
        return check()
    day, hour, out = argv[1], argv[2], argv[3]
    files = fetch(day, hour, out)
    if files:
        summarize(files)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
