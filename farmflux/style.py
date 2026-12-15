"""One look for every figure: inks, surfaces, colour scales.

Rules followed here: one hue per sequential scale (light to dark), a neutral
midpoint for the diverging temperature scale, and the stoplight colours kept
for status only. Radar reflectivity keeps the familiar green-yellow-red steps
because forecasters read that scale by habit.
"""
from __future__ import annotations

import matplotlib as mpl
import numpy as np
from matplotlib.colors import BoundaryNorm, LinearSegmentedColormap, ListedColormap

INK = "#1c2430"
INK2 = "#5b6675"
INK3 = "#8c96a3"
RULE = "#d9dee5"
PAPER = "#ffffff"
LAND = "#f4f2ed"
WATER = "#dbe6f0"
BORDER = "#8f98a3"
ACCENT = "#0b5cad"

# status (stoplight) colours, plus softer fills used for low-confidence cells
GOOD, WARN, BAD = "#2e9e44", "#f2b90f", "#d8433b"
GOOD_SOFT, WARN_SOFT, BAD_SOFT = "#bfe3c6", "#fae7a8", "#f3c3bf"
NEUTRAL = "#e9edf2"
CU = "#3c8dd9"           # fair-weather cumulus marker

# series colours (fixed order, never recycled)
SERIES = {"rrfs": "#257de0", "hrrr": "#f47230", "hrrrcast": "#00b894",
          "gfs": "#6a4ce2", "ifs": "#f2a600", "aifs": "#ee7fac", "aigfs": "#008a17"}


def _fonts():
    """Inter when it is installed, otherwise matplotlib's own DejaVu Sans (no warnings)."""
    from matplotlib import font_manager
    have = {f.name for f in font_manager.fontManager.ttflist}
    return [f for f in ("Inter", "DejaVu Sans") if f in have] or ["sans-serif"]


def setup():
    mpl.rcParams.update({
        "font.family": _fonts(),
        "font.size": 10.5,
        "axes.edgecolor": RULE, "axes.labelcolor": INK2, "axes.titleweight": "bold",
        "axes.spines.top": False, "axes.spines.right": False,
        "xtick.color": INK2, "ytick.color": INK2, "text.color": INK,
        "axes.grid": True, "grid.color": "#e8ebef", "grid.linewidth": 0.7,
        "figure.facecolor": PAPER, "savefig.facecolor": PAPER, "axes.facecolor": PAPER,
        "figure.dpi": 100, "savefig.dpi": 170,
        "hatch.linewidth": 0.5, "hatch.color": "#7d8794",
    })


def ramp(name, stops, n=256):
    return LinearSegmentedColormap.from_list(name, stops, N=n)


def stepped(stops, levels, under=None, over=None, extend="max"):
    """Discrete colour map and norm for the given level edges."""
    n = len(levels) - 1 + (1 if extend in ("max", "both") else 0) + (1 if extend in ("min", "both") else 0)
    base = ramp("r", stops)
    cols = [base(i / max(n - 1, 1)) for i in range(n)]
    cmap = ListedColormap(cols)
    norm = BoundaryNorm(levels, cmap.N, extend=extend)
    return cmap, norm


# ---- colour scales ---------------------------------------------------------
CLOUD_LEVELS = [10, 30, 50, 70, 90, 100.01]
CLOUD_CMAP, CLOUD_NORM = stepped(["#dfe3e9", "#a9b2bf", "#6d7786"], CLOUD_LEVELS, extend="neither")

REFL_LEVELS = [15, 20, 25, 30, 35, 40, 45, 50, 55]
REFL_COLORS = ["#a8e6a1", "#52c25a", "#1f8f3a", "#f6e11c", "#f2b100", "#f07e12", "#e0312a", "#b3122f", "#c02ac8"]
REFL_CMAP = ListedColormap(REFL_COLORS)
REFL_NORM = BoundaryNorm(REFL_LEVELS, REFL_CMAP.N, extend="max")

CEIL_LEVELS = [0, 1000, 3000, 5000, 10000]           # ft above ground
CEIL_COLORS = ["#5a2a82", "#9558b8", "#c9a3de", "#ebdcf3"]
CEIL_CMAP = ListedColormap(CEIL_COLORS)
CEIL_NORM = BoundaryNorm(CEIL_LEVELS, CEIL_CMAP.N)

PBL_LEVELS = [0, 250, 500, 750, 1000, 1250, 1500, 2000, 2500, 3000]
PBL_CMAP, PBL_NORM = stepped(["#f1f6f4", "#9fd3c7", "#3b9c95", "#17606e", "#0d3350"], PBL_LEVELS)

WSPD_LEVELS = [0, 2, 4, 6, 8, 10, 13, 16, 20]
WSPD_CMAP, WSPD_NORM = stepped(["#f3f0fa", "#b9a9e8", "#7a5bd0", "#432a8f"], WSPD_LEVELS)

HOURS_LEVELS = [0.5, 1.5, 2.5, 3.5, 4.5, 5.5, 6.5, 7.5]
HOURS_CMAP, HOURS_NORM = stepped(["#e3f2e1", "#8fd09a", "#2e9e55", "#0f6b3c"], HOURS_LEVELS, extend="neither")

TURN_LEVELS = [0, 15, 30, 45, 60, 90, 180]
TURN_CMAP, TURN_NORM = stepped(["#f7f2ea", "#f0c987", "#e08a3c", "#a8431c", "#6b1d12"], TURN_LEVELS, extend="neither")

PROB_LEVELS = [5, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100.01]
PROB_CMAP, PROB_NORM = stepped(["#eef3fb", "#9dbfe8", "#3f7fd0", "#143f8c"], PROB_LEVELS, extend="neither")

RAIN_LEVELS = [0.25, 1, 2.5, 5, 10, 15, 25, 40]
RAIN_CMAP, RAIN_NORM = stepped(["#d8ecf8", "#7cbbe6", "#2b7fc9", "#15418f", "#3b1a73"], RAIN_LEVELS)

SOILW_LEVELS = [0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.40, 0.45]
SOILW_CMAP, SOILW_NORM = stepped(["#f3ead7", "#d9c79a", "#9cc7a3", "#3f9a9b", "#17587a"], SOILW_LEVELS, extend="both")

TEMP_LEVELS = list(range(-12, 33, 2))
_TEMP = ramp("t", ["#1d3f8f", "#4f86d6", "#a9c8ee", "#eceff3", "#f6c9a8", "#ea7f50", "#b3261e"])


def temp_scale(levels=TEMP_LEVELS):
    """Diverging scale with its grey midpoint at 0 C (frozen against thawed)."""
    lo, hi = levels[0], levels[-1]
    span = max(abs(lo), abs(hi))
    n = len(levels) + 1
    mids = [lo - 2] + [(a + b) / 2 for a, b in zip(levels[:-1], levels[1:])] + [hi + 2]
    cols = [_TEMP(0.5 + 0.5 * m / span) for m in mids]
    cmap = ListedColormap(cols)
    return cmap, BoundaryNorm(levels, cmap.N, extend="both")


TEMP_CMAP, TEMP_NORM = temp_scale()
