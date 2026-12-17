"""Precipitation that already fell: NOAA's MRMS multi-sensor analysis (radar corrected with gauges).

    python -m farmflux.mrms 2026121612        # the measured period of the soil rule before that model run
    python -m farmflux.mrms 2026121612 45     # only the 45 hours before that model run

The forecast models only know the precipitation after their start. What fell on the soil before
that comes from MRMS. Every hour it publishes the totals of the past 1, 3, 6, 12, 24, 48 and 72
hours on a 1 km grid of the lower 48, as liquid equivalent in mm (snow included). Any other number
of hours is the sum of a chain of those: 45 hours to 12Z is the 24 hours to 12Z, the 12 hours
before that, then 6, then 3. The chain ends at the hour the model run starts, so observed and
forecast precipitation join without a gap or an overlap.

"Pass2" waits about two hours for more gauges and is the better analysis; "Pass1" is the fallback.
The files are public on AWS (noaa-mrms-pds) and need no key. Each 1 km field is averaged over
5 x 5 pixels (about 5 km) before it is kept in data/mrms/.
"""
from __future__ import annotations

import gzip
import sys
import tempfile
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path

import numpy as np

from . import fetch
from .config import BRIEF_DOMAINS, TH, UTC, Domain
from .icing import Grid, _box

BUCKET = "https://noaa-mrms-pds.s3.amazonaws.com/CONUS"
LENGTHS = (72, 48, 24, 12, 6, 3, 1)   # the totals MRMS publishes, in hours
STEP = 5                        # block mean over STEP x STEP pixels of 0.01 degree
PASSES = ("Pass2", "Pass1")
DIR = fetch.DATA / "mrms"


def url(kind: str, end: datetime, hours: int) -> str:
    name = f"MultiSensor_QPE_{hours:02d}H_{kind}_00.00"
    return f"{BUCKET}/{name}/{end:%Y%m%d}/MRMS_{name}_{end:%Y%m%d-%H}0000.grib2.gz"


def block_mean(a: np.ndarray, step: int = STEP) -> np.ndarray:
    """Mean over step x step blocks. A block with fewer than half of its pixels measured is NaN."""
    nj, ni = (a.shape[0] // step) * step, (a.shape[1] // step) * step
    b = a[:nj, :ni].reshape(nj // step, step, ni // step, step)
    ok = np.isfinite(b)
    n = ok.sum(axis=(1, 3))
    total = np.where(ok, b, 0.0).sum(axis=(1, 3))
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(n * 2 >= step * step, total / n, np.nan).astype("f4")


def reduce(raw: bytes) -> dict:
    """One MRMS file (gzipped GRIB2) as {"lat", "lon", "mm"} on the coarser grid, latitude ascending."""
    import eccodes

    with tempfile.NamedTemporaryFile(suffix=".grib2") as tmp:
        tmp.write(gzip.decompress(raw))
        tmp.flush()
        with open(tmp.name, "rb") as f:
            h = eccodes.codes_grib_new_from_file(f)
            try:
                ni, nj = eccodes.codes_get(h, "Ni"), eccodes.codes_get(h, "Nj")
                lat0 = eccodes.codes_get(h, "latitudeOfFirstGridPointInDegrees")
                lon0 = eccodes.codes_get(h, "longitudeOfFirstGridPointInDegrees")
                dx = eccodes.codes_get(h, "iDirectionIncrementInDegrees")
                dy = eccodes.codes_get(h, "jDirectionIncrementInDegrees")
                south_first = bool(eccodes.codes_get(h, "jScansPositively"))
                a = eccodes.codes_get_values(h).reshape(nj, ni).astype("f4")
            finally:
                eccodes.codes_release(h)
    a = np.where(a < 0, np.nan, a)                      # -3 marks pixels no radar or gauge covers
    lat = lat0 + (1 if south_first else -1) * dy * np.arange(nj)
    lon = ((lon0 + dx * np.arange(ni) + 180.0) % 360.0) - 180.0
    if not south_first:
        a, lat = a[::-1], lat[::-1]
    nj2, ni2 = (nj // STEP) * STEP, (ni // STEP) * STEP
    return {"lat": lat[:nj2].reshape(-1, STEP).mean(axis=1).astype("f4"),
            "lon": lon[:ni2].reshape(-1, STEP).mean(axis=1).astype("f4"),
            "mm": block_mean(a)}


def chain(end: datetime, hours: int) -> list[tuple[datetime, int]]:
    """The published totals that add up to the ``hours`` hours ending at ``end``, newest first:
    [(end of the total, its length in hours), ...]. Each one ends where the one before it begins."""
    out = []
    while hours > 0:
        n = next(x for x in LENGTHS if x <= hours)
        out.append((end, n))
        end, hours = end - timedelta(hours=n), hours - n
    return out


@lru_cache(maxsize=24)
def piece(end: datetime, hours: int) -> dict | None:
    """One published total, reduced: {"lat", "lon", "mm", "kind"}. None when neither pass has it."""
    DIR.mkdir(parents=True, exist_ok=True)
    for kind in PASSES:
        cache = DIR / f"mrms_{hours:02d}h_{end:%Y%m%d%H}_{kind}.npz"
        if not cache.exists():
            try:
                d = reduce(fetch.http_get(url(kind, end, hours), tries=3, timeout=120))
            except FileNotFoundError:
                continue
            except Exception as e:  # noqa: BLE001
                print(f"mrms: {hours} h {kind} to {end:%HZ %-d %b} failed ({type(e).__name__}: {str(e)[:160]})")
                continue
            np.savez_compressed(cache, **d)
        return {**dict(np.load(cache)), "kind": kind}
    return None


@lru_cache(maxsize=8)
def total(end: datetime, hours: int) -> dict | None:
    """The precipitation of the ``hours`` hours that end at ``end`` (the start of the model run):
    {"lat", "lon", "mm", "end", "hours", "kind", "pieces"}. A point is empty where any link of the
    chain has no measurement. None when a link is missing, because a partial sum would read too low."""
    if hours <= 0:
        return None
    parts = []
    for e, n in chain(end, hours):
        d = piece(e, n)
        if d is None:
            print(f"mrms: no {n}-hour analysis to {e:%HZ %-d %b}, so the {hours} hours to {end:%HZ %-d %b} are left out")
            return None
        parts.append(d)
    mm = parts[0]["mm"].astype("f4").copy()
    for d in parts[1:]:
        mm += d["mm"]                       # NaN in any link stays NaN
    kinds = sorted({d["kind"] for d in parts}, key=PASSES.index)
    return {"lat": parts[0]["lat"], "lon": parts[0]["lon"], "mm": mm, "end": end, "hours": hours,
            "kind": " and ".join(kinds), "pieces": [n for _, n in chain(end, hours)]}


def grid(dom: Domain, d: dict) -> tuple[Grid, np.ndarray]:
    """A map grid for the part of the analysis that covers ``dom``, and the field on it."""
    w, e, s, n = dom.extent
    j = np.where((d["lat"] >= s - 0.5) & (d["lat"] <= n + 0.5))[0]
    i = np.where((d["lon"] >= w - 0.5) & (d["lon"] <= e + 0.5))[0]
    lon, lat = np.meshgrid(d["lon"][i], d["lat"][j])
    return Grid(f"mrms{len(i)}x{len(j)}", dom, lon, lat, (j[0], j[-1] + 1, i[0], i[-1] + 1)), d["mm"][np.ix_(j, i)]


def numbers(dom: Domain, d: dict | None) -> dict:
    """For every target box: mean and highest observed precipitation (mm), the share of the box that got at
    least the "recent precipitation" amount of the soil rule (%), and how much of the box MRMS covers (%).
    The share says how widespread it was; the highest value alone can be one odd gauge."""
    if d is None:
        return {}
    g, mm = grid(dom, d)
    out = {}
    for t in dom.targets:
        m = _box(g, t)
        v = mm[m]
        seen = np.isfinite(v)
        if not m.any() or not seen.any():
            continue
        out[t.key] = {"mm": float(np.nanmean(v)), "max": float(np.nanmax(v)),
                      "share": float(100.0 * (v[seen] >= TH.recent_rain_mm).mean()), "cover": float(100.0 * seen.mean()),
                      "hours": int(d["hours"]), "end": d["end"].isoformat(), "kind": str(d["kind"])}
    return out


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    from .stats import lookback

    cycle = datetime.strptime(argv[0], "%Y%m%d%H").replace(tzinfo=UTC)
    asks = [(dom, None, int(argv[1])) for dom in BRIEF_DOMAINS] if len(argv) > 1 else \
        [(dom, None, lookback(cycle, dom, 1)["obs_hours"]) for dom in BRIEF_DOMAINS]   # the same period for every day
    bad = 0
    for dom, day, hours in asks:
        name = f"{dom.key}{'' if day is None else f' day {day}'}"
        if hours <= 0:
            print(f"mrms: {name}: the period starts at the model run, nothing measured counts")
            continue
        d = total(cycle, hours)
        if d is None:
            bad += 1
            continue
        print(f"mrms: {name}: {hours} hours to {d['end']:%HZ %-d %b} ({d['kind']}; totals of {', '.join(map(str, d['pieces']))} h), "
              f"measured on {100 * np.isfinite(d['mm']).mean():.0f}% of the grid")
        for k, v in numbers(dom, d).items():
            print(f"   {k:4s} mean {v['mm']:6.1f} mm  {TH.recent_rain_mm:g} mm or more on {v['share']:3.0f}% of the box  "
                  f"highest {v['max']:6.1f} mm  covered {v['cover']:.0f}%")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
