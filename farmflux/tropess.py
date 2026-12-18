"""TROPESS ammonia from CrIS on NOAA-20 (JPL): find, download and cut out the newest day.

    python -m farmflux.tropess list                       # which days the archive holds (no login)
    python -m farmflux.tropess fetch [--day 20261204]     # needs EARTHDATA_TOKEN; newest day when none is given
    python -m farmflux.tropess describe [--day 20261204]  # print what the downloaded file holds
    python -m farmflux.tropess pack [--day 20261204]      # print the lower-48 soundings to a log as text
    python -m farmflux.tropess unpack job.log             # read them back from a saved log

The product is "TROPESS CrIS-JPSS1 L2 Ammonia for Forward Stream, Summary Product" (short name
TRPSYL2NH3CRS1FS, version 2) at NASA GES DISC: one netCDF file a day with every retrieved
sounding. NOAA-20 passes near 13:30 local solar time by day and 01:30 by night. Files usually
arrive a few days after the measurement, sometimes in batches two weeks late, so this is a look
back at the newest day there is, never yesterday.

The folder listing is public. The files need an Earthdata login: a user token from
urs.earthdata.nasa.gov in the environment variable EARTHDATA_TOKEN (on GitHub: the repository
secret of the same name), from an account that has approved "NASA GESDISC DATA ARCHIVE". The
token is sent only to NASA's Earthdata hosts, over HTTPS, and is never printed.
"""
from __future__ import annotations

import base64
import io
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse

import numpy as np

from . import fetch
from .config import UTC

ARCHIVE = "https://tropess.gesdisc.eosdis.nasa.gov/data/TROPESS_Summary/TRPSYL2NH3CRS1FS.2/"
NAME = re.compile(r"TROPESS_CrIS-JPSS1_L2_Summary_NH3_(\d{8})_MUSES_R(\d+)p(\d+)_FS_F(\d+)p(\d+)_J(\d+)\.nc")
DIR = fetch.DATA / "tropess"
BOX = (-127.0, -65.0, 22.0, 52.0)               # west, east, south, north: the lower 48 with a margin
PACK_MARK = "FARMFLUX-TROPESS-NH3"
SOUNDINGS = "soundings.npz"
TOKEN_HOSTS = ("urs.earthdata.nasa.gov", ".gesdisc.eosdis.nasa.gov")     # the only hosts the token is sent to


# ------------------------------------------------------------------ the archive
def parse_listing(html: str) -> dict[str, str]:
    """Day (YYYYMMDD) -> file name from one folder page. When a day has files from two algorithm
    releases, the higher release wins."""
    best: dict[str, tuple] = {}
    for m in NAME.finditer(html):
        rank = tuple(int(g) for g in m.groups()[1:])
        if m.group(1) not in best or rank > best[m.group(1)][0]:
            best[m.group(1)] = (rank, m.group(0))
    return {day: name for day, (rank, name) in sorted(best.items())}


def list_days(now: datetime | None = None) -> dict[str, str]:
    """Every day the archive holds for this year and, in January and February, the year before."""
    now = now or datetime.now(UTC)
    days: dict[str, str] = {}
    for year in ([now.year - 1] if now.month <= 2 else []) + [now.year]:
        try:
            days.update(parse_listing(fetch.http_get(f"{ARCHIVE}{year}/", tries=3, timeout=60).decode("utf-8", "replace")))
        except FileNotFoundError:
            pass
    return days


def newest_day(not_after: datetime | None = None, now: datetime | None = None) -> tuple[datetime, str] | None:
    days = list_days(now)
    keep = [d for d in days if not_after is None or d <= f"{not_after:%Y%m%d}"]
    if not keep:
        return None
    return datetime.strptime(keep[-1], "%Y%m%d").replace(tzinfo=UTC), days[keep[-1]]


# -------------------------------------------------------------------- download
class LoginError(RuntimeError):
    pass


def _token_goes_to(url: str, hosts=TOKEN_HOSTS) -> bool:
    u = urlparse(url)
    host = (u.hostname or "").lower()
    return u.scheme == "https" and any(host == h or (h.startswith(".") and host.endswith(h)) for h in hosts)


GESDISC_HINT = "the account has not approved the application NASA GESDISC DATA ARCHIVE"
# NASA's archives now and then answer 401 to a token they accepted seconds earlier (seen on 17 Dec 2026
# on the fifth of seven files). So a refusal is asked again after these waits, in seconds, before it counts.
REFUSED_WAITS = (30.0, 90.0)


def _pause(seconds: float) -> None:
    import time

    time.sleep(seconds)


def download(url: str, dest: Path, token: str | None = None, session=None, hosts=TOKEN_HOSTS, hint: str = GESDISC_HINT,
             waits=None) -> Path:
    """Download one archive file with the Earthdata token. Redirects are followed by hand so the
    token only ever goes to the NASA Earthdata hosts in ``hosts``. ``hint`` ends the message when
    the archive refuses: what else, besides an expired token, the person may have to do.
    A refusal (401 or 403) is asked again after each of ``waits`` seconds (``REFUSED_WAITS``)."""
    import requests

    token = (token if token is not None else os.environ.get("EARTHDATA_TOKEN", "")).strip()
    if not token:
        raise LoginError("no Earthdata token: set EARTHDATA_TOKEN (on GitHub, the repository secret of that name)")
    s = session or requests.Session()
    s.headers["User-Agent"] = "forecast-dashboard/0.1"
    waits = list(REFUSED_WAITS if waits is None else waits)
    while True:
        u, r = url, None
        for _ in range(8):
            head = {"Authorization": f"Bearer {token}"} if _token_goes_to(u, hosts) else {}
            r = s.get(u, headers=head, allow_redirects=False, stream=True, timeout=(fetch.CONNECT_TIMEOUT, 180))
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                u = urljoin(u, r.headers["Location"])
                r.close()
                continue
            break
        host = urlparse(u).hostname
        if r.status_code in (401, 403) and waits:
            wait = waits.pop(0)
            print(f"download: {host} refused the token (HTTP {r.status_code}); asking again in {wait:g} s", flush=True)
            r.close()
            _pause(wait)
            continue
        break
    if r.status_code in (401, 403):
        raise LoginError(f"{host} refused the token (HTTP {r.status_code}): it may have expired (they last 60 days), or {hint}")
    if r.status_code == 404:
        raise FileNotFoundError(url)
    r.raise_for_status()
    if "html" in r.headers.get("Content-Type", "").lower():
        raise LoginError(f"{host} answered with a web page instead of the file: the token was not accepted, or {hint}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with open(tmp, "wb") as f:
        for chunk in r.iter_content(1 << 20):
            f.write(chunk)
    with open(tmp, "rb") as f:
        magic = f.read(8)
    if not (magic.startswith(b"\x89HDF") or magic.startswith(b"CDF")):
        tmp.unlink()
        raise LoginError(f"what {host} sent is not a netCDF file, so it is not kept")
    tmp.replace(dest)
    return dest


def day_file(day: datetime) -> Path | None:
    got = sorted((DIR / f"{day:%Y%m%d}").glob("TROPESS_*.nc"))
    return got[-1] if got else None


def fetch_day(day: datetime | None = None, now: datetime | None = None, days: dict[str, str] | None = None,
              waits=None) -> tuple[datetime, Path] | None:
    """Download the file of ``day``, or of the newest day in the archive. Returns (day, path).
    A file that is already on disk is not asked for again. ``days`` is the archive's listing when the
    caller has it already, and ``waits`` goes to ``download``."""
    days = list_days(now) if days is None else days
    if not days:
        print("tropess: the archive lists no files")
        return None
    key = f"{day:%Y%m%d}" if day else max(days)
    if key not in days:
        print(f"tropess: no file for {key}; the newest day in the archive is {max(days)}")
        return None
    day = datetime.strptime(key, "%Y%m%d").replace(tzinfo=UTC)
    dest = DIR / key / days[key]
    kept = dest.exists()
    if not kept:
        download(f"{ARCHIVE}{key[:4]}/{days[key]}", dest, waits=waits)
        for old in dest.parent.glob("TROPESS_*.nc"):        # an earlier processing version of the same day
            if old.name != dest.name:
                old.unlink()
    print(f"tropess: {days[key]} ({dest.stat().st_size / 1e6:.1f} MB)" + (", kept from an earlier build" if kept else ""), flush=True)
    return day, dest


# -------------------------------------------------------------------- the file
def _walk(g, prefix=""):
    for name, v in g.variables.items():
        yield prefix + name, v
    for name, sub in g.groups.items():
        yield from _walk(sub, f"{prefix}{name}/")


def _kind(v) -> str:
    """Type letter of a netCDF variable; text variables report the Python type ``str`` instead of a dtype."""
    return getattr(v.dtype, "kind", "U")


def describe(path: Path) -> None:
    """Print every variable with its shape, type, units and range, and the global attributes that matter."""
    import netCDF4 as nc

    with nc.Dataset(path) as d:
        print(f"file {path.name}")
        print("dimensions:", ", ".join(f"{k}={len(v)}" for k, v in d.dimensions.items()))
        for k in d.ncattrs():
            v = str(d.getncattr(k))
            if len(v) <= 160:
                print(f"  attribute {k}: {v}")
        for name, v in _walk(d):
            a = np.ma.filled(v[:].astype("f8"), np.nan) if _kind(v) in "fiu" else None
            rng = ""
            if a is not None and a.size:
                a = np.where(a <= -990, np.nan, a)
                if np.isfinite(a).any():
                    rng = f"  range {np.nanmin(a):.6g} to {np.nanmax(a):.6g}, median {np.nanmedian(a):.6g}, {int(np.isfinite(a).sum())} good"
            print(f"  {name} {v.dimensions} {v.dtype} units={getattr(v, 'units', '')!r} "
                  f"long_name={str(getattr(v, 'long_name', ''))[:70]!r}{rng}")


def soundings(path: Path, box=BOX) -> dict:
    """Every sounding inside ``box`` as plain arrays, one entry per variable of the file that runs
    along the sounding dimension. Fill values become NaN."""
    import netCDF4 as nc

    out: dict = {}
    with nc.Dataset(path) as d:
        var = {name.split("/")[-1]: v for name, v in _walk(d)}
        lat = np.ma.filled(var["latitude"][:].astype("f8"), np.nan)
        lon = np.ma.filled(var["longitude"][:].astype("f8"), np.nan)
        keep = (lon >= box[0]) & (lon <= box[1]) & (lat >= box[2]) & (lat <= box[3])
        for name, v in var.items():
            if _kind(v) not in "fiu" or not v.dimensions or v.shape[0] != lat.shape[0]:
                continue
            a = np.ma.filled(v[:], np.nan if _kind(v) == "f" else -999)[keep]
            if a.dtype.kind == "f":
                a = np.where(a <= -990, np.nan, a)
            out[name] = a
        out["levels"] = np.array([len(v) for k, v in d.dimensions.items() if k.lower() in ("level", "levels", "lev")][:1], "i4")
    return out


# ------------------------------------------------------- a copy that fits in a log
SLIM = ("latitude", "longitude", "time", "col", "col_error", "surf_pres", "day_night_flag", "land_flag")


def pack(day: datetime, slim: bool = False) -> bool:
    """Print the lower-48 soundings of one day to the log as text, for a machine that cannot log in.
    Floats keep four significant digits, which is far below the retrieval error. ``slim`` leaves
    out the profiles and keeps the columns, places and times."""
    path = day_file(day)
    if path is None:
        print(f"tropess pack: no file for {day:%Y%m%d}")
        return False
    d = soundings(path)
    small = {}
    for k, a in d.items():
        if slim and k not in SLIM:
            continue
        if a.dtype.kind == "f" and k not in ("latitude", "longitude", "time"):
            a = a.astype("f8")
            with np.errstate(divide="ignore", invalid="ignore"):
                mag = np.where(np.isfinite(a) & (a != 0), np.floor(np.log10(np.abs(a))), 0)
            a = (np.round(a / 10.0 ** mag, 3) * 10.0 ** mag).astype("f4")
        small[k] = a
    small["source_file"] = np.array(path.name)
    buf = io.BytesIO()
    np.savez_compressed(buf, **small)
    print(f"tropess pack: {day:%Y%m%d}, {len(d['latitude'])} soundings in the lower 48")
    print_block(PACK_MARK, f"{day:%Y%m%d}", buf.getvalue())
    return True


def print_block(mark: str, label: str, raw: bytes) -> None:
    text = base64.b64encode(raw).decode()
    print(f"{mark} BEGIN {label} {len(raw)}")
    for k in range(0, len(text), 120):
        print(text[k:k + 120])
    print(f"{mark} END")


def read_blocks(log: Path, mark: str) -> list[tuple[str, bytes]]:
    """Every block printed by ``print_block`` under ``mark``: (label, bytes). A block whose size
    does not match what its first line says is left out."""
    lines = [re.sub(r"^\S*\d{4}-\d\d-\d\dT[\d:.]+Z ", "", ln).strip() for ln in log.read_text(errors="replace").splitlines()]
    out, k = [], 0
    while k < len(lines):
        if lines[k].startswith(mark + " BEGIN"):
            end = next((j for j in range(k + 1, len(lines)) if lines[j].startswith(mark + " END")), None)
            head = lines[k].split()
            if end is None or len(head) != 4:
                break
            try:
                raw = base64.b64decode("".join(lines[k + 1:end]))
            except ValueError:
                raw = b""
            if len(raw) == int(head[3]):
                out.append((head[2], raw))
            else:
                print(f"unpack: block {head[2]} has {len(raw)} bytes, {head[3]} expected, so it is not used")
            k = end
        k += 1
    return out


def unpack(log: Path) -> list[Path]:
    """Write every day of soundings found in a saved log to data/tropess/<day>/soundings.npz."""
    done = []
    for day, raw in read_blocks(log, PACK_MARK):
        if not re.fullmatch(r"\d{8}", day):
            continue
        path = DIR / day / SOUNDINGS
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        done.append(path)
    if not done:
        print("tropess unpack: no packed soundings in this log")
    return done


def days_on_disk() -> list[datetime]:
    """Days with a downloaded file or a copy read back from a log, oldest first."""
    out = []
    for p in sorted(DIR.glob("2???????")):
        if p.is_dir() and (any(p.glob("TROPESS_*.nc")) or (p / SOUNDINGS).exists()):
            out.append(datetime.strptime(p.name, "%Y%m%d").replace(tzinfo=UTC))
    return out


def load(day: datetime) -> dict | None:
    """The lower-48 soundings of one day: from the downloaded file, or from a copy read back from a log."""
    path = day_file(day)
    if path is not None:
        return soundings(path)
    copy = DIR / f"{day:%Y%m%d}" / SOUNDINGS
    if copy.exists():
        with np.load(copy) as z:
            return {k: z[k] for k in z.files}
    return None


# ---------------------------------------------------------------------- main
def _opt(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("list", "fetch", "describe", "pack", "unpack"):
        print(__doc__)
        return 2
    d = _opt(argv, "--day")
    day = datetime.strptime(d, "%Y%m%d").replace(tzinfo=UTC) if d else None
    if argv[0] == "list":
        days = list_days()
        now = datetime.now(UTC)
        print(f"tropess: {len(days)} days in the archive, {min(days)} to {max(days)}" if days else "tropess: the archive lists no files")
        for k in sorted(days)[-8:]:
            print(f"  {k}  {days[k]}  ({(now - datetime.strptime(k, '%Y%m%d').replace(tzinfo=UTC) - timedelta(days=1)).days} days old)")
        return 0 if days else 1
    if argv[0] == "unpack":
        done = unpack(Path(argv[1]))
        for p in done:
            print(f"wrote {p}")
        return 0 if done else 1
    if argv[0] == "fetch":
        try:
            return 0 if fetch_day(day) else 1
        except LoginError as e:
            print(f"tropess: {e}")
            return 1
    if day is None:
        got = [d for d in days_on_disk() if day_file(d)]
        if not got:
            print("tropess: nothing downloaded yet")
            return 1
        day = got[-1]
    if argv[0] == "describe":
        path = day_file(day)
        if path is None:
            print(f"tropess: no file for {day:%Y%m%d}")
            return 1
        describe(path)
        s = soundings(path)
        print(f"lower 48: {len(s['latitude'])} soundings; variables kept: {', '.join(sorted(s))}")
        return 0
    return 0 if pack(day) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
