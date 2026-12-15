"""Current conditions for the flight day: station flight categories and satellite images.

    python -m farmflux.current out/2026121412                 # as of now
    python -m farmflux.current out/2026121412 --at 202612142000   # as of a past time (UTC)

Adds a "Now" group of figures and a ``current`` block to ``brief.json`` in the output
folder. Station reports (METAR) come from the Iowa Environmental Mesonet archive, and
satellite images from the NOAA GOES buckets on AWS. Both are open, with no key.
"""
from __future__ import annotations

import io
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from . import fetch, maps as M, style as S
from .config import BRIEF_DOMAINS, UTC, Domain, fmt_local

IEM = ("https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?network={net}"
       "&data=vsby&data=skyc1&data=skyc2&data=skyc3&data=skyc4&data=skyl1&data=skyl2&data=skyl3&data=skyl4"
       "&data=sknt&data=drct&data=gust&data=tmpf&data=wxcodes&data=metar"
       "&sts={t0:%Y-%m-%dT%H:%MZ}&ets={t1:%Y-%m-%dT%H:%MZ}&tz=Etc/UTC&format=onlycomma&latlon=yes"
       "&missing=M&trace=T&report_type=3&report_type=4")
MAX_AGE_MIN = 80

# Flight categories as US aviation charts colour them (not the stoplight colours of the table).
CATS = ("VFR", "MVFR", "IFR", "LIFR")
CAT_COLOR = {"VFR": "#2e9e44", "MVFR": "#2f6fde", "IFR": "#d8433b", "LIFR": "#c026d3"}
CAT_RULE = {"VFR": "ceiling above 3,000 ft and visibility above 5 miles",
            "MVFR": "ceiling 1,000 to 3,000 ft or visibility 3 to 5 miles",
            "IFR": "ceiling 500 to under 1,000 ft or visibility 1 to under 3 miles",
            "LIFR": "ceiling under 500 ft or visibility under 1 mile"}

# Which satellite looks at which region. Both scan the lower 48 every 5 minutes;
# the briefing keeps FRAMES of them, FRAME_STEP_MIN apart.
FRAMES, FRAME_STEP_MIN = 8, 30
SATELLITE = {"california": ("noaa-goes18", "GOES-18"), "default": ("noaa-goes19", "GOES-19")}
SAT_PRODUCT = "ABI-L2-MCMIPC"
GOES_DIR = fetch.DATA / "goes"


# ------------------------------------------------------------------ stations
def states_in(dom: Domain) -> list[str]:
    """Postal codes of the US states that touch the map."""
    import cartopy.io.shapereader as shp

    w, e, s, n = dom.extent
    f = shp.natural_earth("50m", "cultural", "admin_1_states_provinces_lakes")
    out = []
    for r in shp.Reader(f).records():
        a = r.attributes
        if a.get("iso_a2") != "US" or not a.get("postal"):
            continue
        x0, y0, x1, y1 = r.geometry.bounds
        if x0 < e and x1 > w and y0 < n and y1 > s:
            out.append(a["postal"])
    return sorted(set(out))


def flight_category(vis, layers) -> tuple[str | None, float | None]:
    """(category, ceiling in ft). The ceiling is the lowest broken or overcast layer, or vertical visibility."""
    ceil = min((h for c, h in layers if c in ("BKN", "OVC", "VV") and h == h), default=None)
    if ceil is None and (vis is None or vis != vis):
        return None, None
    c = ceil if ceil is not None else 99999.0
    v = vis if (vis is not None and vis == vis) else 99.0
    if c < 500 or v < 1:
        return "LIFR", ceil
    if c < 1000 or v < 3:
        return "IFR", ceil
    if c <= 3000 or v <= 5:
        return "MVFR", ceil
    return "VFR", ceil


def _one_network(net: str, at: datetime, tries: int = 2) -> pd.DataFrame | None:
    """Reports from one state network. None means the request failed (not that it was empty)."""
    url = IEM.format(net=net, t0=at - timedelta(minutes=MAX_AGE_MIN), t1=at + timedelta(minutes=1))
    try:
        txt = fetch.http_get(url, tries=tries, timeout=60).decode("utf-8", "replace")
    except Exception:
        return None
    if not txt.startswith("station,"):
        return None
    return pd.read_csv(io.StringIO(txt), na_values=["M"], keep_default_na=False, low_memory=False)


def stations(dom: Domain, at: datetime) -> pd.DataFrame:
    """Latest report from every airport station on the map, with its flight category."""
    nets = [f"{s}_ASOS" for s in states_in(dom)]
    with ThreadPoolExecutor(3) as ex:
        got = dict(zip(nets, ex.map(lambda n: _one_network(n, at), nets)))
    for n in [n for n, p in got.items() if p is None]:      # the server sometimes refuses a burst: ask again, one by one
        got[n] = _one_network(n, at, tries=5)
    missing = sorted(n[:2] for n, p in got.items() if p is None)
    parts = [p for p in got.values() if p is not None and not p.empty]
    if not parts:
        return pd.DataFrame()
    df = pd.concat(parts, ignore_index=True)
    df.attrs["missing_states"] = missing
    df["valid"] = pd.to_datetime(df["valid"], utc=True)
    df = df[df["valid"] <= pd.Timestamp(at)].sort_values("valid").groupby("station", as_index=False).last()
    w, e, s, n = dom.extent
    df = df[(df.lon >= w - 0.5) & (df.lon <= e + 0.5) & (df.lat >= s - 0.5) & (df.lat <= n + 0.5)].copy()
    for k in ("vsby", "skyl1", "skyl2", "skyl3", "skyl4", "sknt", "drct", "gust", "tmpf"):
        df[k] = pd.to_numeric(df[k].replace("T", 0.0), errors="coerce")
    cats, ceils = [], []
    for r in df.itertuples():
        cat, ceil = flight_category(r.vsby, [(getattr(r, f"skyc{i}"), getattr(r, f"skyl{i}")) for i in (1, 2, 3, 4)])
        cats.append(cat)
        ceils.append(ceil)
    df["cat"], df["ceil"] = cats, ceils
    out = df[df["cat"].notna()].reset_index(drop=True)
    out.attrs["missing_states"] = missing
    return out


def _obs_line(r) -> str:
    nb = "\u00a0"       # keeps a number and its unit on one line
    bits = [r.cat]
    bits.append(f"ceiling {int(r.ceil):,}{nb}ft" if r.ceil == r.ceil and r.ceil is not None else "no ceiling")
    if r.vsby == r.vsby:
        bits.append(f"visibility {r.vsby:g}{nb}mi")
    if r.sknt == r.sknt:
        wind = "calm" if r.sknt < 1 else f"wind {int(r.drct):03d}° at {int(r.sknt)}{nb}kt" if r.drct == r.drct else f"wind variable at {int(r.sknt)}{nb}kt"
        if r.gust == r.gust:
            wind += f" gusting{nb}{int(r.gust)}"
        bits.append(wind)
    if r.tmpf == r.tmpf:
        bits.append(f"{(r.tmpf - 32) / 1.8:.0f}{nb}°C")
    return ", ".join(bits)


def summarize(dom: Domain, df: pd.DataFrame) -> dict:
    out = {"n": int(len(df)), "counts": {c: int((df.cat == c).sum()) for c in CATS}, "targets": {}, "airports": [],
           "missing_states": df.attrs.get("missing_states", [])}
    for t in dom.targets:
        w, e, s, n = t.box
        sub = df[(df.lon >= w) & (df.lon <= e) & (df.lat >= s) & (df.lat <= n)]
        counts = {c: int((sub.cat == c).sum()) for c in CATS}
        worst = next((c for c in reversed(CATS) if counts[c]), None)
        low = sub["ceil"].min() if sub["ceil"].notna().any() else None
        out["targets"][t.key] = {"n": int(len(sub)), "counts": counts, "worst": worst,
                                 "lowest_ceiling_ft": None if low is None else float(low),
                                 "min_vis_mi": float(sub["vsby"].min()) if sub["vsby"].notna().any() else None}
    for name, _, _ in dom.airports:
        hit = df[df.station == name]
        if len(hit):
            r = next(hit.itertuples())
            out["airports"].append({"id": name, "cat": r.cat, "time": fmt_local(dom, r.valid.to_pydatetime(), with_day=False),
                                    "text": _obs_line(r), "metar": str(getattr(r, "metar", "") or "")})
    return out


# ----------------------------------------------------------------- satellite
def _goes_keys(bucket: str, hour: datetime) -> list[tuple[datetime, str]]:
    url = (f"https://{bucket}.s3.amazonaws.com/?list-type=2&prefix={SAT_PRODUCT}/"
           f"{hour:%Y}/{hour:%j}/{hour:%H}/")
    try:
        xml = fetch.http_get(url, tries=3, timeout=40).decode()
    except Exception:
        return []
    out = []
    for key in re.findall(r"<Key>([^<]+\.nc)</Key>", xml):
        m = re.search(r"_s(\d{4})(\d{3})(\d{2})(\d{2})(\d{2})", key)
        if m:
            y, j, hh, mm, ss = map(int, m.groups())
            out.append((datetime(y, 1, 1, hh, mm, ss, tzinfo=UTC) + timedelta(days=j - 1), key))
    return sorted(out)


def _goes_file(bucket: str, key: str) -> Path:
    """One scan file, downloaded once."""
    GOES_DIR.mkdir(parents=True, exist_ok=True)
    f = GOES_DIR / f"{bucket}_{Path(key).name}"
    if not f.exists():
        tmp = f.with_suffix(".part")
        tmp.write_bytes(fetch.http_get(f"https://{bucket}.s3.amazonaws.com/{key}", tries=4, timeout=300))
        tmp.rename(f)
    return f


def goes_frames(bucket: str, at: datetime, frames: int = FRAMES, step_min: int = FRAME_STEP_MIN) -> list[tuple[datetime, Path]]:
    """The newest scan that started before ``at`` (within 40 minutes) and the scans every
    ``step_min`` minutes before it, oldest first. The satellite scans every 5 minutes, so the
    spacing is exact unless a scan is missing."""
    top = at.replace(minute=0, second=0, microsecond=0)
    hours = [top - timedelta(hours=h) for h in range(int(frames * step_min / 60) + 3)]
    with ThreadPoolExecutor(4) as ex:
        keys = sorted(k for part in ex.map(lambda h: _goes_keys(bucket, h), hours) for k in part if k[0] <= at)
    if not keys or at - keys[-1][0] > timedelta(minutes=40):
        return []
    picks = []
    for n in range(frames - 1, -1, -1):
        want = keys[-1][0] - timedelta(minutes=n * step_min)
        near = min(keys, key=lambda tk: abs(tk[0] - want))
        if abs(near[0] - want) <= timedelta(minutes=8) and near not in picks:
            picks.append(near)
    with ThreadPoolExecutor(4) as ex:
        files = list(ex.map(lambda tk: _goes_file(bucket, tk[1]), picks))
    return [(t, f) for (t, _), f in zip(picks, files)]


def cos_zenith(when: datetime, lon, lat):
    """Cosine of the solar zenith angle. Good to about a degree, which is plenty for shading."""
    doy = when.timetuple().tm_yday
    g = 2 * np.pi * (doy - 1 + (when.hour - 12) / 24) / 365
    dec = (0.006918 - 0.399912 * np.cos(g) + 0.070257 * np.sin(g) - 0.006758 * np.cos(2 * g)
           + 0.000907 * np.sin(2 * g))
    eot = 229.18 * (0.000075 + 0.001868 * np.cos(g) - 0.032077 * np.sin(g) - 0.014615 * np.cos(2 * g)
                    - 0.040849 * np.sin(2 * g))
    minutes = when.hour * 60 + when.minute + when.second / 60 + eot + 4 * lon
    ha = np.deg2rad(minutes / 4 - 180)
    la = np.deg2rad(lat)
    return np.sin(la) * np.sin(dec) + np.cos(la) * np.cos(dec) * np.cos(ha)


class Scan:
    """One GOES multi-band file, ready to be drawn on a map of ``dom``."""

    def __init__(self, path: Path, when: datetime):
        import netCDF4

        self.when = when
        with netCDF4.Dataset(path) as ds:
            p = ds["goes_imager_projection"]
            self.h = float(p.perspective_point_height)
            self.lon0 = float(p.longitude_of_projection_origin)
            self.a, self.b = float(p.semi_major_axis), float(p.semi_minor_axis)
            self.x = np.asarray(ds["x"][:], "f8")
            self.y = np.asarray(ds["y"][:], "f8")
            self.band = {b: np.ma.filled(ds[f"CMI_C{b:02d}"][:].astype("f4"), np.nan) for b in (1, 2, 3, 13)}

    def on_map(self, dom: Domain, width_px: int):
        """(rgb image, share of the map in daylight) on the map's own projection, top row first."""
        import pyproj

        x0, x1, y0, y1 = M.limits(dom)
        ny = int(round(width_px * (y1 - y0) / (x1 - x0)))
        mx, my = np.meshgrid(np.linspace(x0, x1, width_px), np.linspace(y1, y0, ny))
        lcc = pyproj.CRS.from_user_input(M.crs_of(dom))
        geos = pyproj.CRS.from_proj4(f"+proj=geos +h={self.h} +lon_0={self.lon0} +sweep=x +a={self.a} +b={self.b} +units=m")
        gx, gy = pyproj.Transformer.from_crs(lcc, geos, always_xy=True).transform(mx, my)
        lon, lat = pyproj.Transformer.from_crs(lcc, "EPSG:4326", always_xy=True).transform(mx, my)
        dx, dy = self.x[1] - self.x[0], self.y[1] - self.y[0]
        ix = np.rint((gx / self.h - self.x[0]) / dx)
        iy = np.rint((gy / self.h - self.y[0]) / dy)
        ok = np.isfinite(ix) & np.isfinite(iy) & (ix >= 0) & (ix < self.x.size) & (iy >= 0) & (iy < self.y.size)
        ix, iy = np.where(ok, ix, 0).astype(int), np.where(ok, iy, 0).astype(int)
        pick = lambda b: np.where(ok, self.band[b][iy, ix], np.nan)
        cz = cos_zenith(self.when, lon, lat)
        red, blue, veg = pick(2), pick(1), pick(3)
        green = 0.45 * red + 0.10 * veg + 0.45 * blue
        # the air itself scatters blue light: take a little off each band before brightening
        day = np.dstack([red - 0.012, green - 0.028, blue - 0.048]) / np.clip(cz, 0.22, 1.0)[..., None]
        day = np.clip(day, 0, 1) ** (1 / 2.2)
        day = np.clip((day - 0.10) / 0.90, 0, 1)
        ir = np.clip((303.0 - pick(13)) / (303.0 - 203.0), 0, 1) ** 1.15      # cold tops white, warm ground dark
        night = np.dstack([ir, ir, ir])
        wgt = np.clip((cz - 0.03) / 0.12, 0, 1)[..., None]
        rgb = np.where(np.isfinite(day), day, 0) * wgt + np.where(np.isfinite(night), night, 0) * (1 - wgt)
        rgb = np.where(ok[..., None] & np.isfinite(ir)[..., None], rgb, 0.82)
        return np.clip(rgb, 0, 1), float((cz > 0.09).mean())


def _sat_panel(ax, dom: Domain, scan: Scan, width_px: int, labels=True):
    rgb, sunlit = scan.on_map(dom, width_px)
    x0, x1, y0, y1 = M.limits(dom)
    ax.imshow(rgb, extent=(x0, x1, y0, y1), origin="upper", zorder=2, interpolation="nearest")
    f = M._features()
    ax.set_extent((x0, x1, y0, y1), crs=M.crs_of(dom))
    ax.add_feature(f["states"], linewidth=0.5, zorder=3, edgecolor="#f3d27a")
    ax.add_feature(f["countries"], linewidth=0.8, zorder=3, edgecolor="#f3d27a")
    for sp in ax.spines.values():
        sp.set_edgecolor("#aab2bd")
        sp.set_linewidth(0.8)
    M.draw_targets(ax, dom, labels=labels, lw=1.0)
    return sunlit


def _sat_note(shares) -> str:
    lo, hi = min(shares), max(shares)
    if lo > 0.9:
        return "True colour (daylight)"
    if hi < 0.1:
        return "Infrared only (night): low cloud and fog show poorly"
    return "True colour where the sun is up, infrared (grey) where it is dark"


# ------------------------------------------------------------------- figures
def now_figure(dom: Domain, df: pd.DataFrame, scan: Scan | None, at: datetime, sat_name: str, path: Path):
    L = M.Layout(dom, 2 if scan is not None else 1, width=12.6 if scan is not None else 7.4)
    ax = L.axes[0]
    M.base(ax, dom)
    order = {"VFR": (16, 0.9), "MVFR": (34, 1.0), "IFR": (46, 1.0), "LIFR": (58, 1.0)}
    for c in CATS:
        sub = df[df.cat == c]
        if len(sub):
            ax.scatter(sub.lon, sub.lat, s=order[c][0], c=CAT_COLOR[c], edgecolors="white", linewidths=0.6,
                       alpha=order[c][1], transform=M.PC, zorder=5 + CATS.index(c))
    gone = df.attrs.get("missing_states", [])
    M.tag(ax, f"Station reports, {fmt_local(dom, at)}",
          sub=f"{len(df)} stations, none older than {MAX_AGE_MIN} min" + (f". No data from {', '.join(gone)}" if gone else ""))
    sunlit = None
    if scan is not None:
        sunlit = _sat_panel(L.axes[1], dom, scan, 1150)
        M.tag(L.axes[1], f"{sat_name}, {fmt_local(dom, scan.when)}")
    ax_k = L.fig.add_axes(L._rect(0.012, 0.6, 0.06, 0.5))
    ax_k.set_axis_off()
    ax_k.set_xlim(0, 0.6 * L.width)
    ax_k.set_ylim(0, 0.5)
    xx = 0.05
    for c in CATS:
        n = int((df.cat == c).sum())
        ax_k.scatter([xx + 0.08], [0.25], s=70, c=CAT_COLOR[c], edgecolors="white", linewidths=0.6)
        lab = f"{c}  {n}"
        ax_k.text(xx + 0.24, 0.25, lab, fontsize=9.5, va="center", color=S.INK, fontweight="bold")
        xx += 0.24 + 0.085 * len(lab) + 0.3
    if scan is not None:
        L.fig.text(0.988, 0.31 / L.height, _sat_note([sunlit]), ha="right", va="center", fontsize=8.5, color=S.INK2)
    return M.save(L.fig, path)


def _frame_tag(dom: Domain, when: datetime) -> str:
    return f"{fmt_local(dom, when, with_day=False)} · {when:%H%M}Z"


def loop_figure(dom: Domain, scans: list[Scan], sat_name: str, path: Path):
    """All frames on one sheet, oldest at top left: one row up to four frames, two rows beyond.

    The two-row sheet is drawn at the size it has on a slide, so the time labels stay readable there."""
    n = len(scans)
    if n <= 4:
        L = M.Layout(dom, n, key_h=0.34)
        label = lambda sc: _frame_tag(dom, sc.when)
    else:
        L = M.Layout(dom, (n + 1) // 2, nrows=2, width=7.8, gap=0.08, key_h=0.34)
        label = lambda sc: f"{fmt_local(dom, sc.when, with_day=False).rsplit(' ', 1)[0]} · {sc.when:%H%M}Z"
    shares = []
    for ax, sc in zip(L.axes, scans):
        shares.append(_sat_panel(ax, dom, sc, 620, labels=False))
        M.tag(ax, label(sc))
    for ax in L.axes[n:]:
        ax.set_visible(False)
    zone = scans[-1].when.astimezone(dom.zone).tzname()
    L.fig.text(0.012, 0.15 / L.height, f"{sat_name}. Times are {zone} and UTC. {_sat_note(shares)}.", ha="left", va="center",
               fontsize=8.5, color=S.INK2)
    return M.save(L.fig, path, dpi=220 if n > 4 else 170)


def frame_figure(dom: Domain, scan: Scan, path: Path):
    """One frame on its own, for the loop player on the dashboard."""
    L = M.Layout(dom, 1, width=5.0, key_h=0.0)
    _sat_panel(L.axes[0], dom, scan, 850, labels=True)
    M.tag(L.axes[0], _frame_tag(dom, scan.when))
    return M.save(L.fig, path, dpi=150)


# ---------------------------------------------------------------------- main
def build(out: Path, at: datetime | None = None, frames: int = FRAMES, step_min: int = FRAME_STEP_MIN) -> dict:
    S.setup()
    live = at is None
    at = at or datetime.now(UTC)
    brief_file = out / "brief.json"
    brief = json.loads(brief_file.read_text())
    cur = {"at": at.strftime("%Y-%m-%dT%H:%MZ"), "live": live, "domains": {},
           "rules": CAT_RULE, "colors": CAT_COLOR}
    for dom in BRIEF_DOMAINS:
        d_out = out / dom.key
        d_out.mkdir(parents=True, exist_ok=True)
        info = brief["domains"][dom.key]
        info["figures"] = [f for f in info["figures"] if f.get("group") != "Now"]
        df = stations(dom, at)
        bucket, sat_name = SATELLITE.get(dom.key, SATELLITE["default"])
        scans = []
        try:
            got = goes_frames(bucket, at, frames, step_min)
        except Exception as e:  # noqa: BLE001
            print(f"  satellite files not reachable: {type(e).__name__}: {e}")
            got = []
        for when, f in got:
            try:
                scans.append(Scan(f, when))
            except Exception as e:  # noqa: BLE001
                print(f"  could not read {f.name}: {e}")
        block = {"label": fmt_local(dom, at), "satellite": sat_name, "frame_step_min": step_min,
                 "scans": [s.when.strftime("%Y-%m-%dT%H:%MZ") for s in scans], "frames": []}
        new = []
        if len(df):
            block.update(summarize(dom, df))
            p = now_figure(dom, df, scans[-1] if scans else None, at, sat_name, d_out / "now.png")
            new.append({"id": "now", "group": "Now", "title": f"Flight conditions at stations, {fmt_local(dom, at)}",
                        "source": "METAR reports via Iowa Environmental Mesonet" + (f"; {sat_name}" if scans else ""),
                        "note": "Dots are airport weather stations coloured by flight category.",
                        "file": f"{dom.key}/{p.name}"})
        if len(scans) >= 2:
            p = loop_figure(dom, scans, sat_name, d_out / "satloop.png")
            span = round((scans[-1].when - scans[0].when).total_seconds() / 1800) / 2
            new.append({"id": "satloop", "group": "Now",
                        "title": f"Satellite over the past {span:g} hours, to {fmt_local(dom, scans[-1].when)}",
                        "source": f"{sat_name} cloud and moisture imagery from NOAA on AWS", "note": "",
                        "file": f"{dom.key}/{p.name}"})
            for old in d_out.glob("sat_f*.png"):
                old.unlink()
            for k, sc in enumerate(scans):
                p = frame_figure(dom, sc, d_out / f"sat_f{k}.png")
                block["frames"].append({"file": f"{dom.key}/{p.name}", "time": fmt_local(dom, sc.when, with_day=False),
                                        "utc": f"{sc.when:%H%M}Z"})
        info["figures"] = new + info["figures"]
        cur["domains"][dom.key] = block
        print(f"current {dom.key}: {len(df)} stations, {len(scans)} satellite scans", flush=True)
    brief["current"] = cur
    brief_file.write_text(json.dumps(brief, indent=1))
    return cur


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    at = None
    if "--at" in argv:
        at = datetime.strptime(argv[argv.index("--at") + 1], "%Y%m%d%H%M").replace(tzinfo=UTC)
    build(Path(argv[0]), at)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
