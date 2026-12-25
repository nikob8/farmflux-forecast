"""Map figures. Every figure is a row (or grid) of panels on one shared base map."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import cartopy.crs as ccrs
import cartopy.feature as cfeature
import cartopy.io.shapereader as shp
import matplotlib.patheffects as pe
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.cm import ScalarMappable
from matplotlib.patches import Rectangle
from scipy.ndimage import gaussian_filter

from . import style as S
from .config import UTC, Domain, fmt_local
from .cube import Run

PC = ccrs.PlateCarree()
_xy_cache: dict = {}
_HALO = [pe.withStroke(linewidth=2.4, foreground="white")]


def crs_of(dom: Domain):
    return ccrs.LambertConformal(central_longitude=dom.lon0, central_latitude=dom.lat0,
                                 standard_parallels=(dom.lat0, dom.lat0))


def limits(dom: Domain):
    crs = crs_of(dom)
    w, e, s, n = dom.extent
    x0 = crs.transform_point(w, dom.lat0, PC)[0]
    x1 = crs.transform_point(e, dom.lat0, PC)[0]
    y0 = crs.transform_point(dom.lon0, s, PC)[1]
    y1 = crs.transform_point(dom.lon0, n, PC)[1]
    return x0, x1, y0, y1


def aspect(dom: Domain) -> float:
    x0, x1, y0, y1 = limits(dom)
    return (x1 - x0) / (y1 - y0)


def xy(run: Run):
    k = (run.key, run.dom.key)
    if k not in _xy_cache:
        p = crs_of(run.dom).transform_points(PC, run.lon.astype("f8"), run.lat.astype("f8"))
        _xy_cache[k] = (p[..., 0], p[..., 1])
    return _xy_cache[k]


def to_map_wind(run: Run, u, v):
    """Rotate earth-relative wind into the map projection."""
    a = np.sin(np.deg2rad(run.dom.lat0)) * np.deg2rad(run.lon - run.dom.lon0)
    return u * np.cos(a) - v * np.sin(a), u * np.sin(a) + v * np.cos(a)


# ------------------------------------------------------------------- base map
_FEAT = {}


def _features(res="50m"):
    if not _FEAT:
        _FEAT["land"] = cfeature.NaturalEarthFeature("physical", "land", res, facecolor=S.LAND, edgecolor="none")
        _FEAT["ocean"] = cfeature.NaturalEarthFeature("physical", "ocean", res, facecolor=S.WATER, edgecolor="none")
        _FEAT["lakes"] = cfeature.NaturalEarthFeature("physical", "lakes", res, facecolor=S.WATER, edgecolor="none")
        _FEAT["lakes_line"] = cfeature.NaturalEarthFeature("physical", "lakes", res, facecolor="none", edgecolor=S.BORDER)
        _FEAT["states"] = cfeature.NaturalEarthFeature("cultural", "admin_1_states_provinces_lakes", res,
                                                       facecolor="none", edgecolor=S.BORDER)
        _FEAT["countries"] = cfeature.NaturalEarthFeature("cultural", "admin_0_countries", res,
                                                          facecolor="none", edgecolor="#5d6672")
    return _FEAT


def base(ax, dom: Domain, areas=True, labels=True, lw=1.0):
    f = _features()
    ax.set_extent(limits(dom), crs=crs_of(dom))
    ax.add_feature(f["land"], zorder=0)
    ax.add_feature(f["ocean"], zorder=1)
    ax.add_feature(f["lakes"], zorder=1)
    ax.add_feature(f["lakes_line"], linewidth=0.4, zorder=3)
    ax.add_feature(f["states"], linewidth=0.5, zorder=3)
    ax.add_feature(f["countries"], linewidth=0.8, zorder=3)
    for sp in ax.spines.values():
        sp.set_edgecolor("#aab2bd")
        sp.set_linewidth(0.8)
    if areas:
        draw_areas(ax, dom, labels=labels, lw=lw)


def draw_areas(ax, dom: Domain, labels=True, lw=1.0, color=S.INK):
    for t in dom.areas:
        w, _, _, n = t.box
        lons, lats = t.outline()
        ax.plot(lons, lats, transform=PC, color="white", lw=lw + 1.4, zorder=6, solid_joinstyle="round")
        ax.plot(lons, lats, transform=PC, color=color, lw=lw, zorder=7, solid_joinstyle="round")
        if labels:
            if t.circle:                            # inside the circle at its western edge
                w, n = t.circle[0] - 0.62 * (t.circle[0] - w), t.circle[1] + 0.70 * (n - t.circle[1])
            ax.annotate(t.key, (w, n), xycoords=PC._as_mpl_transform(ax), xytext=(3, -3),
                        textcoords="offset points", ha="left", va="top", fontsize=8.5, fontweight="bold",
                        color=color, zorder=8, path_effects=_HALO)
    for name, lon, lat in dom.airports:
        ax.plot(lon, lat, marker="^", ms=5, mfc=S.INK, mec="white", mew=0.8, transform=PC, zorder=8)
        if labels:
            # two airports close together: the northern label goes up, the southern one down
            near = [la for n, lo, la in dom.airports if n != name and abs(lo - lon) < 0.9 and abs(la - lat) < 0.4]
            va = "center" if not near else ("bottom" if lat >= near[0] else "top")
            ax.text(lon, lat, f"  {name}", transform=PC, fontsize=7, color=S.INK, va=va, zorder=8,
                    path_effects=_HALO)


def tag(ax, text, sub=None):
    """Panel label in the lower-left corner, clear of every flight area."""
    y = 0.03
    if sub:
        ax.text(0.022, y, sub, transform=ax.transAxes, ha="left", va="bottom", fontsize=8, color=S.INK2,
                zorder=20, bbox=dict(boxstyle="round,pad=0.25", fc="white", ec="none", alpha=0.9))
        y += 0.052 * 5.9 / max(ax.get_figure().get_size_inches()[1] * ax.get_position().height, 1.0)
    ax.text(0.022, y, text, transform=ax.transAxes, ha="left", va="bottom", fontsize=10.5, fontweight="bold",
            color=S.INK, zorder=21,
            bbox=dict(boxstyle="round,pad=0.3", fc="white", ec="#c8cfd8", lw=0.7))


# ------------------------------------------------------------------ drawing
def fill(ax, run: Run, data, cmap, norm, alpha=1.0, mask_below=None, zorder=2):
    if data is None:
        return None
    x, y = xy(run)
    d = np.array(data, dtype="f4")
    if mask_below is not None:
        d = np.where(d < mask_below, np.nan, d)
    return ax.pcolormesh(x, y, np.ma.masked_invalid(d), cmap=cmap, norm=norm, shading="nearest",
                         alpha=alpha, rasterized=True, zorder=zorder, linewidth=0)


def hatch(ax, run: Run, mask, hatch="////", sigma=3):
    x, y = xy(run)
    f = gaussian_filter(mask.astype("f4"), sigma)
    ax.contourf(x, y, f, levels=[0.5, 1.5], colors="none", hatches=[hatch], zorder=2.5)


def outline(ax, run: Run, field, level, color, lw=1.0, sigma=3, ls="-", zorder=4):
    x, y = xy(run)
    a = np.asarray(field, "f4")
    gone = ~np.isfinite(a)
    f = gaussian_filter(np.where(gone, 0.0, a), sigma)
    if gone.any():          # no line where there is no value, for example soil over the sea
        f = np.where(gone, np.nan, f / np.maximum(gaussian_filter((~gone).astype("f4"), sigma), 1e-3))
    return ax.contour(x, y, f, levels=[level], colors=[color], linewidths=lw, linestyles=[ls], zorder=zorder)


def barbs(ax, run: Run, u, v, color=S.INK, length=5.0, km=None):
    if u is None:
        return
    x, y = xy(run)
    um, vm = to_map_wind(run, u, v)
    step = max(1, int(round((km or run.dom.barb_km) / run.model.res_km)))
    off = step // 2
    sl = (slice(off, None, step), slice(off, None, step))
    k = 1.94384
    ax.barbs(x[sl], y[sl], um[sl] * k, vm[sl] * k, length=length, linewidth=0.55, color=color, zorder=5,
             sizes=dict(emptybarb=0.08, spacing=0.2, height=0.45), pivot="middle")


def arrows(ax, run: Run, u, v, color=S.INK, km=None, scale=260):
    x, y = xy(run)
    um, vm = to_map_wind(run, u, v)
    step = max(1, int(round((km or run.dom.barb_km) / run.model.res_km)))
    off = step // 2
    sl = (slice(off, None, step), slice(off, None, step))
    return ax.quiver(x[sl], y[sl], um[sl], vm[sl], color=color, scale=scale, width=0.0035, headwidth=3.6,
                     headlength=4.2, zorder=5, pivot="middle")


# ------------------------------------------------------------- figure frame
class Layout:
    """A grid of map panels with a strip underneath for colour keys.

    Positions in the key strip are given as fractions of the figure width, so
    the same call works for any number of panels."""

    def __init__(self, dom: Domain, ncols: int, nrows: int = 1, width: float = 12.6, key_h: float = 0.72,
                 gap: float = 0.12, row_label_w: float = 0.0, col_title_h: float = 0.0, bar_y: float = 0.24):
        asp = aspect(dom)
        self.width, self.key_h, self.bar_y = width, key_h, bar_y
        pw = (width - row_label_w - gap * (ncols - 1)) / ncols
        ph = pw / asp
        self.height = nrows * ph + gap * (nrows - 1) + key_h + col_title_h
        self.fig = plt.figure(figsize=(width, self.height))
        self.axes = []
        for r in range(nrows):
            for c in range(ncols):
                left = (row_label_w + c * (pw + gap)) / width
                bottom = (key_h + (nrows - 1 - r) * (ph + gap)) / self.height
                self.axes.append(self.fig.add_axes([left, bottom, pw / width, ph / self.height],
                                                   projection=crs_of(dom)))
        self.pw, self.ph, self.nrows, self.ncols = pw, ph, nrows, ncols
        self.row_label_w, self.gap = row_label_w, gap

    def _rect(self, x, w, y_in, h_in):
        return [x, y_in / self.height, w, h_in / self.height]

    def bar(self, x, w, cmap, norm, label, ticks=None, ticklabels=None, extend="neither"):
        cax = self.fig.add_axes(self._rect(x, w, self.bar_y, 0.14))
        cb = self.fig.colorbar(ScalarMappable(norm=norm, cmap=cmap), cax=cax, orientation="horizontal",
                               ticks=ticks, extend=extend, extendfrac=0.04, drawedges=False)
        cb.outline.set_edgecolor("#aab2bd")
        cb.outline.set_linewidth(0.6)
        cax.grid(False)
        cax.tick_params(labelsize=8, length=2.5, color="#aab2bd", pad=2)
        if ticklabels is not None:
            cax.set_xticklabels(ticklabels)
        cax.set_title(label, fontsize=8.5, color=S.INK2, loc="left", pad=3, fontweight="regular")
        return cb

    def key(self, x, w, items, title=None):
        """Legend of (kind, colour, label) entries; kind is box, hatch, line or outline."""
        ax = self.fig.add_axes(self._rect(x, w, 0.06, 0.5))
        ax.set_axis_off()
        ax.set_xlim(0, w * self.width)       # inches
        ax.set_ylim(0, 0.5)
        if title:
            ax.text(0, 0.47, title, fontsize=8.5, color=S.INK2, va="top")
        y = 0.25 if not title else 0.16
        xx = 0.0
        for kind, col, lab in items:
            if kind == "box":
                ax.add_patch(Rectangle((xx, y - 0.07), 0.22, 0.14, fc=col, ec="#aab2bd", lw=0.6))
            elif kind == "hatch":
                ax.add_patch(Rectangle((xx, y - 0.07), 0.22, 0.14, fc="white", ec="#7d8794", lw=0.6, hatch="/////"))
            elif kind == "line":
                ax.plot([xx, xx + 0.22], [y, y], color=col, lw=1.6)
            elif kind == "dash":
                ax.plot([xx, xx + 0.22], [y, y], color=col, lw=1.4, ls=(0, (3, 2)))
            elif kind == "outline":
                ax.add_patch(Rectangle((xx, y - 0.07), 0.22, 0.14, fc="none", ec=col, lw=1.3))
            elif kind == "text":
                xx -= 0.28
            t = ax.text(xx + 0.28, y, lab, fontsize=8.5, va="center", color=S.INK if kind != "text" else S.INK2)
            self.fig.canvas.draw_idle()
            xx += 0.28 + 0.062 * len(lab) + 0.25
        return ax

    def note(self, text, x=0.012, y_in=0.07):
        """One line of small print along the bottom edge, under the colour keys."""
        return self.fig.text(x, y_in / self.height, text, ha="left", va="bottom", fontsize=8.5, color=S.INK2)

    def row_label(self, r, text):
        y = (self.key_h + (self.nrows - 1 - r) * (self.ph + self.gap) + self.ph / 2) / self.height
        self.fig.text(self.row_label_w * 0.45 / self.width, y, text, rotation=90, ha="center", va="center",
                      fontsize=10.5, fontweight="bold", color=S.INK)


def save(fig, path: Path, dpi=170):
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, dpi=dpi)
    plt.close(fig)
    return path


# ------------------------------------------------------- base maps the page draws on
def base_map(dom: Domain, edges, out: Path, town_pt: float = 10, avoid=()) -> dict:
    """Terrain, borders and towns between the edges (west, east, south, north). Longitude and latitude are evenly
    spaced on the picture, so the page can place anything on it from the returned edges. No town is named beside the
    points in ``avoid``, where the page puts names of its own."""
    w, e, s, n = edges
    c = np.cos(np.radians((s + n) / 2))
    wide = 8.0
    fig = plt.figure(figsize=(wide, wide * (n - s) / ((e - w) * c)))
    ax = fig.add_axes([0, 0, 1, 1], projection=PC)
    ax.set_extent((w, e, s, n), crs=PC)
    ax.set_aspect("auto")
    ax.set_facecolor("#ffffff")
    try:
        run = Run("rrfs", datetime(2000, 1, 1, tzinfo=UTC), dom)          # only its grid and terrain are used
        cmap, norm = S.stepped(["#f4f2ea", "#e6e0cf", "#d3c9b0", "#bdb092", "#a39474"], [0, 60, 150, 300, 600, 1000, 1500, 2200])
        ax.pcolormesh(run.lon, run.lat, run.orog, cmap=cmap, norm=norm, shading="nearest", zorder=0, rasterized=True)
    except FileNotFoundError:
        pass
    f = _features()
    for name in ("ocean", "lakes"):
        ax.add_feature(f[name], zorder=1)
    ax.add_feature(f["states"], linewidth=0.9, zorder=2)
    ax.add_feature(f["countries"], linewidth=1.2, zorder=2)
    try:
        shown, taken, k = 0, list(avoid), town_pt / 10
        towns = list(shp.Reader(shp.natural_earth("10m", "cultural", "populated_places")).records())
        for r in sorted(towns, key=lambda r: -(r.attributes.get("POP_MAX") or 0)):
            lo, la = r.geometry.x, r.geometry.y
            if not (w + 0.02 * (e - w) < lo < e - 0.16 * k * (e - w) and s + 0.03 * (n - s) < la < n - 0.03 * (n - s)):
                continue
            if any(abs(lo - p) < 0.17 * k * (e - w) and abs(la - q) < 0.055 * k * (n - s) for p, q in taken) or shown > 7:
                continue
            shown += 1
            taken.append((lo, la))
            ax.plot(lo, la, marker="s", ms=3.2, color="#7b8490", zorder=3)
            ax.text(lo, la, "  " + r.attributes["NAME"], fontsize=town_pt, color="#59626e", va="center", zorder=3, clip_on=True)
    except Exception as err:  # noqa: BLE001
        print(f"maps: town names left out ({type(err).__name__})")
    ax.axis("off")
    fig.savefig(out, dpi=130)
    plt.close(fig)
    return {"edges": [round(float(v), 5) for v in (w, e, s, n)], "ratio": round(float((n - s) / ((e - w) * c)), 4)}


def area_map(dom: Domain, out: Path, ratio: float = 1.1) -> dict:
    """The base map under all flight areas of a region. The page draws the areas on it."""
    we, ea, so, no = dom.extent
    x = [v for a in dom.areas for v in a.box[:2]] + [p[1] for p in dom.airports]
    y = [v for a in dom.areas for v in a.box[2:]] + [p[2] for p in dom.airports]
    c = np.cos(np.radians((min(y) + max(y)) / 2))
    room = 1.12 if len(dom.areas) > 1 else 1.35
    half_y = min(max((max(y) - min(y)) / 2, (max(x) - min(x)) / 2 * c * ratio) * room, (no - so) / 2)
    half_x = min(half_y / (c * ratio), (ea - we) / 2)
    cx = min(max((min(x) + max(x)) / 2, we + half_x), ea - half_x)
    cy = min(max((min(y) + max(y)) / 2, so + half_y), no - half_y)
    return {"file": f"{dom.key}/{out.name}", **base_map(dom, (cx - half_x, cx + half_x, cy - half_y, cy + half_y), out, 15, [p[1:] for p in dom.airports])}
