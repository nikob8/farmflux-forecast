"""The briefing figures. Each function writes one PNG and returns its path."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import matplotlib.dates as mdates
import matplotlib.patheffects as pe
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.patches import Rectangle
from scipy.ndimage import gaussian_filter

from . import maps as M
from . import style as S
from .config import FLIGHT_WINDOW, TH, UTC, Area, Domain, WindRule, day_date, fmt_local, local_to_utc, panel_times, \
    window_times
from .cube import Run

_HALO = [pe.withStroke(linewidth=2.2, foreground="white")]


def _daytag(dom: Domain, cycle, day: int) -> str:
    d = day_date(cycle, dom, day)
    return f"Day {day} · {d.strftime('%a')} {d.day} {d.strftime('%b')}"


# ----------------------------------------------------- clouds and precipitation
def draw_clouds(ax, run: Run, t):
    lcc, mcc, hcc = run.get("lcc", t), run.get("mcc", t), run.get("hcc", t)
    if lcc is None:
        return False
    M.fill(ax, run, lcc, S.CLOUD_CMAP, S.CLOUD_NORM, mask_below=10)
    if mcc is not None and hcc is not None:
        M.hatch(ax, run, (np.maximum(mcc, hcc) >= 50) & (lcc < 30))
    refc = run.get("refc", t)
    if refc is not None:
        M.fill(ax, run, refc, S.REFL_CMAP, S.REFL_NORM, mask_below=15, zorder=2.8)
    return True


def _cloud_keys(L):
    L.bar(0.012, 0.25, S.CLOUD_CMAP, S.CLOUD_NORM, "Low cloud cover (%)", ticks=[10, 30, 50, 70, 90])
    L.key(0.30, 0.24, [("hatch", None, "Mid or high cloud, no low cloud")])
    L.bar(0.57, 0.41, S.REFL_CMAP, S.REFL_NORM, "Simulated radar reflectivity (dBZ)", ticks=S.REFL_LEVELS,
          extend="max")


def clouds(run: Run, cycle, day: int, out: Path):
    dom = run.dom
    L = M.Layout(dom, 3)
    for ax, t in zip(L.axes, panel_times(cycle, dom, day)):
        M.base(ax, dom)
        ok = draw_clouds(ax, run, t)
        M.tag(ax, fmt_local(dom, t, with_day=False), None if ok else "no data")
    _cloud_keys(L)
    return M.save(L.fig, out)


# ----------------------------------------------------------------- ceilings
def draw_ceiling(ax, run: Run, t):
    c = run.get("ceil_ft", t)
    if c is None:
        return False
    M.fill(ax, run, np.where(c >= 10000, np.nan, c), S.CEIL_CMAP, S.CEIL_NORM)
    return True


def ceiling(run: Run, cycle, day: int, out: Path):
    dom = run.dom
    L = M.Layout(dom, 3)
    for ax, t in zip(L.axes, panel_times(cycle, dom, day)):
        M.base(ax, dom)
        ok = draw_ceiling(ax, run, t)
        M.tag(ax, fmt_local(dom, t, with_day=False), None if ok else "no data")
    L.key(0.012, 0.9, [("box", S.CEIL_COLORS[0], "below 1,000 ft"), ("box", S.CEIL_COLORS[1], "1,000 to 3,000 ft"),
                       ("box", S.CEIL_COLORS[2], "3,000 to 5,000 ft"), ("box", S.CEIL_COLORS[3], "5,000 to 10,000 ft"),
                       ("box", S.LAND, "no ceiling below 10,000 ft")],
          title="Cloud ceiling above ground")
    return M.save(L.fig, out)


# ------------------------------------------------- boundary layer and wind
def draw_pbl(ax, run: Run, t):
    h = run.get("hpbl", t)
    if h is None:
        return ""
    M.fill(ax, run, h, S.PBL_CMAP, S.PBL_NORM)
    u, v, lab = run.wind(t)
    M.barbs(ax, run, u, v)
    return lab


def pblwind(run: Run, cycle, day: int, out: Path):
    dom = run.dom
    L = M.Layout(dom, 3)
    lab = ""
    for ax, t in zip(L.axes, panel_times(cycle, dom, day)):
        M.base(ax, dom)
        lab = draw_pbl(ax, run, t) or lab
        M.tag(ax, fmt_local(dom, t, with_day=False), None if lab else "no data")
    L.bar(0.012, 0.46, S.PBL_CMAP, S.PBL_NORM, "Boundary layer height (m above ground)", ticks=S.PBL_LEVELS,
          extend="max")
    L.key(0.53, 0.45, [("text", None, f"Barbs: {lab or 'wind'} in knots (half barb 5 kt, full barb 10 kt)")])
    return M.save(L.fig, out)


# ----------------------------------------------- flight-window composites
def _window_stack(run: Run, cycle, day):
    return [t for t in window_times(cycle, run.dom, day) if run.has(t)]


def flyable_hours(run: Run, cycle, day):
    """Hours in the flight window that are dry and free of low ceilings."""
    times = _window_stack(run, cycle, day)
    if len(times) < 5:
        return None, None
    n = np.zeros(run.lat.shape, "f4")
    limit = {"rain": np.zeros(run.lat.shape, "i2"), "cloud": np.zeros(run.lat.shape, "i2")}
    for t in times:
        pr, rf = run.get("apcp1h", t), run.get("refc", t)
        dry = (pr < TH.wet_mm) & (rf < TH.refl_dbz)
        c = run.get("ceil_ft", t)
        clear = ~(np.nan_to_num(c, nan=1e6) < TH.ceil_mid_ft)
        n += (dry & clear)
        limit["rain"] += ~dry
        limit["cloud"] += ~clear
    return n, limit


def flyable(run_for_day: dict, cycle, out: Path, days=(1, 2, 3)):
    dom = next(iter(run_for_day.values())).dom
    L = M.Layout(dom, len(days))
    for ax, day in zip(L.axes, days):
        run = run_for_day[day]
        M.base(ax, dom)
        n, limit = flyable_hours(run, cycle, day)
        if n is not None:
            M.fill(ax, run, n, S.HOURS_CMAP, S.HOURS_NORM, mask_below=0.5)
            half = len(_window_stack(run, cycle, day)) / 2
            M.outline(ax, run, limit["cloud"], half, "#7a3fa0", lw=1.1, sigma=4)
            M.outline(ax, run, limit["rain"], half, "#1f6fd1", lw=1.1, sigma=4)
        M.tag(ax, _daytag(dom, cycle, day), run.label if n is not None else "no data")
    h0, h1 = FLIGHT_WINDOW
    L.bar(0.012, 0.30, S.HOURS_CMAP, S.HOURS_NORM,
          f"Hours from {h0}:00 to {h1}:00 local that are dry with no ceiling below 5,000 ft",
          ticks=[1, 2, 3, 4, 5, 6, 7])
    L.key(0.40, 0.6, [("line", "#1f6fd1", "precipitation"), ("line", "#7a3fa0", "ceiling below 5,000 ft")],
          title="Outlines enclose where each limit applies for more than half the window")
    return M.save(L.fig, out)


def steady(run_for_day: dict, cycle, out: Path, days=(1, 2, 3)):
    dom = next(iter(run_for_day.values())).dom
    L = M.Layout(dom, len(days))
    lab = "wind"
    for ax, day in zip(L.axes, days):
        run = run_for_day[day]
        M.base(ax, dom)
        times = _window_stack(run, cycle, day)
        if len(times) >= 5:
            us, vs = [], []
            for t in times:
                u, v, lab = run.wind(t)
                us.append(u)
                vs.append(v)
            us, vs = np.array(us), np.array(vs)
            sp = np.hypot(us, vs)
            ang = np.arctan2(vs, us)
            turn = np.zeros(run.lat.shape, "f4")
            for i in range(len(times)):
                for j in range(i + 1, len(times)):
                    d = np.abs(ang[i] - ang[j])
                    turn = np.maximum(turn, np.minimum(d, 2 * np.pi - d))
            turn = np.rad2deg(turn)
            M.fill(ax, run, turn, S.TURN_CMAP, S.TURN_NORM)
            M.hatch(ax, run, sp.mean(axis=0) < TH.w_light, hatch="....", sigma=4)
            M.barbs(ax, run, us.mean(axis=0), vs.mean(axis=0))
        M.tag(ax, _daytag(dom, cycle, day), run.label if len(times) >= 5 else "no data")
    L.bar(0.012, 0.36, S.TURN_CMAP, S.TURN_NORM, "Largest change in wind direction during the flight window (degrees)",
          ticks=S.TURN_LEVELS)
    ax = L.key(0.44, 0.55, [("text", None, f"Barbs: mean {lab} over the window, in knots.   Dots: mean speed below 2 m/s")])
    return M.save(L.fig, out)


# ------------------------------------------------------------------- soil
def soil(run: Run, cycle, day: int, out: Path, obs: dict | None = None):
    """The soil at 1 pm local on one day and the precipitation before it (``stats.lookback``): soil
    temperature and moisture, the precipitation measured before the model run (``obs`` from
    ``mrms.total``, None when it could not be read) and the forecast from the run to that 1 pm."""
    from . import mrms
    from .stats import lookback

    dom = run.dom
    L = M.Layout(dom, 4)
    t = panel_times(cycle, dom, day)[1]
    lb = lookback(cycle, dom, day)

    def span(a, b):     # "from Mon 14 Dec, 9 am to Wed 16 Dec, 6 am CST"
        return f"from {fmt_local(dom, a).rsplit(' ', 1)[0]} to {fmt_local(dom, b)}"
    ax = L.axes[0]
    M.base(ax, dom)
    M.fill(ax, run, run.get("tsoil_c", t), S.TEMP_CMAP, S.TEMP_NORM)
    M.outline(ax, run, run.get("tsoil_c", t), 0.0, S.INK, lw=0.9, sigma=5)
    M.tag(ax, "Soil temperature", f"5 cm, {fmt_local(dom, t)}")
    ax = L.axes[1]
    M.base(ax, dom)
    M.fill(ax, run, run.get("soilw", t), S.SOILW_CMAP, S.SOILW_NORM)
    M.tag(ax, "Soil moisture", f"5 cm, {fmt_local(dom, t)}")
    ax = L.axes[2]
    M.base(ax, dom)
    if lb["obs_hours"] <= 0:
        M.tag(ax, "Precipitation already measured", "none: the period starts at the model run")
    elif obs is not None:
        g, mm = mrms.grid(dom, obs)
        M.fill(ax, g, mm, S.RAIN_CMAP, S.RAIN_NORM, mask_below=0.25)
        M.tag(ax, "Precipitation already measured", span(lb["start"], lb["run"]))
    else:
        M.tag(ax, "Precipitation already measured", "the analysis could not be read for this build")
    ax = L.axes[3]
    M.base(ax, dom)
    acc = run.accum(lb["fcst_from"], lb["end"]) if lb["fcst_hours"] > 0 else None
    if acc is not None:
        M.fill(ax, run, acc, S.RAIN_CMAP, S.RAIN_NORM, mask_below=0.25)
    M.tag(ax, "Precipitation still forecast", span(lb["fcst_from"], lb["end"]))
    L.bar(0.012, 0.225, S.TEMP_CMAP, S.TEMP_NORM, "Soil temperature (°C); black line marks 0 °C",
          ticks=S.TEMP_LEVELS[::4], extend="both")
    L.bar(0.262, 0.225, S.SOILW_CMAP, S.SOILW_NORM, "Volumetric soil moisture (m³/m³)",
          ticks=S.SOILW_LEVELS[::2], extend="both")
    L.bar(0.512, 0.47, S.RAIN_CMAP, S.RAIN_NORM, "Precipitation, liquid equivalent (mm)", ticks=S.RAIN_LEVELS,
          ticklabels=[str(x).rstrip("0").rstrip(".") if isinstance(x, float) else str(x) for x in S.RAIN_LEVELS],
          extend="max")
    return M.save(L.fig, out)


# --------------------------------------------------------- model agreement
def compare(runs: list[Run], refs: Run | None, eas: Run | None, cycle, day: int, out: Path, t=None):
    """Each model at one time, side by side. ``t`` defaults to the middle panel hour of the day."""
    dom = runs[0].dom
    t = t or panel_times(cycle, dom, day)[1]
    n = len(runs) + (1 if refs is not None else 0)
    L = M.Layout(dom, n)
    for ax, run in zip(L.axes, runs):
        M.base(ax, dom)
        ok = run.has(t) and draw_clouds(ax, run, t)
        M.tag(ax, run.label, run.init_label().split(" ", 1)[-1].replace("(AI) ", "") if ok else "no data")
    if refs is not None:
        ax = L.axes[len(runs)]
        M.base(ax, dom)
        p = refs.raw("p_ceil3k", t)
        if p is not None:
            M.fill(ax, refs, p, S.PROB_CMAP, S.PROB_NORM, mask_below=5)
        # 30% contour of the hourly precipitation chance, drawn only where it exists on the visible map
        pr = eas.raw("p_rain1h", t) if eas is not None else None
        peak = None
        if pr is not None:
            w, e, s_, n_ = dom.extent
            seen = (eas.lon >= w) & (eas.lon <= e) & (eas.lat >= s_) & (eas.lat <= n_)
            smooth = gaussian_filter(np.nan_to_num(np.asarray(pr, "f4")), 3)
            peak = float(smooth[seen].max()) if seen.any() else None
            if peak is not None and peak >= 30:
                M.outline(ax, eas, pr, 30, "#1f8f3a", lw=1.6, sigma=3)
        M.tag(ax, "REFS ensemble", "chance of ceiling below 3,000 ft")
        L.bar(0.012, 0.19, S.CLOUD_CMAP, S.CLOUD_NORM, "Low cloud cover (%)", ticks=[10, 30, 50, 70, 90])
        L.key(0.225, 0.2, [("hatch", None, "Mid or high cloud only")])
        L.bar(0.39, 0.26, S.REFL_CMAP, S.REFL_NORM, "Simulated reflectivity (dBZ)", ticks=S.REFL_LEVELS, extend="max")
        L.bar(0.69, 0.14, S.PROB_CMAP, S.PROB_NORM, "REFS chance of ceiling below 3,000 ft (%)", ticks=[10, 30, 50, 70, 90])
        if peak is not None and peak >= 30:
            L.key(0.85, 0.15, [("line", "#1f8f3a", "REFS 30% chance of precip")])
        elif peak is not None:
            L.key(0.85, 0.15, [("text", None, f"REFS precip chance max {peak:.0f}%")])
    else:
        _cloud_keys(L)
    return M.save(L.fig, out), t


def refs_probs(refs: Run, eas: Run, cycle, day: int, out: Path):
    """Ensemble chances over the whole flight window."""
    dom = refs.dom
    times = [t for t in window_times(cycle, dom, day) if refs.has(t)]
    if len(times) < 4:
        return None
    L = M.Layout(dom, 3)

    def wmax(run, name):
        a = [run.raw(name, t) for t in times if run.raw(name, t) is not None]
        return np.nanmax(np.array(a), axis=0) if a else None

    specs = [(eas, "p_rain1h", "Measurable precipitation", "peak hourly chance of 0.01 in or more"),
             (refs, "p_ceil3k", "Ceiling below 3,000 ft", "peak chance at any hour"),
             (refs, "p_ceil6k", "Ceiling below 6,000 ft", "peak chance at any hour")]
    for ax, (run, name, head, sub) in zip(L.axes, specs):
        M.base(ax, dom)
        p = wmax(run, name)
        if p is not None:
            M.fill(ax, run, p, S.PROB_CMAP, S.PROB_NORM, mask_below=5)
        M.tag(ax, head, sub if p is not None else "no data")
    L.bar(0.012, 0.42, S.PROB_CMAP, S.PROB_NORM,
          f"REFS ensemble chance during the flight window, {_daytag(dom, cycle, day)} (%)",
          ticks=[5, 10, 20, 30, 40, 50, 60, 70, 80, 90])
    return M.save(L.fig, out)


# ------------------------------------------------------- extended outlook
def extended(runs: list[Run], cycle, out: Path, days=(4, 5, 6), brief_dom: Domain | None = None):
    """Physics and AI global models side by side at midday on days 4 to 6."""
    dom = runs[0].dom
    L = M.Layout(dom, len(runs), nrows=len(days), row_label_w=0.34, key_h=0.74, col_title_h=0.32)
    ref_dom = brief_dom or dom
    for r, day in enumerate(days):
        d = day_date(cycle, ref_dom, day)
        t = datetime(d.year, d.month, d.day, 18, tzinfo=UTC)
        L.row_label(r, f"Day {day} · {d.strftime('%a')} {d.day} {d.strftime('%b')}")
        for c, run in enumerate(runs):
            ax = L.axes[r * len(runs) + c]
            M.base(ax, dom, labels=False, lw=0.7)
            ok = run.has(t)
            if ok:
                lcc = run.get("lcc", t)
                if lcc is not None:
                    M.fill(ax, run, lcc, S.CLOUD_CMAP, S.CLOUD_NORM, mask_below=30)
                pr = run.accum(t - timedelta(hours=6), t)
                if pr is not None:
                    M.fill(ax, run, pr, S.RAIN_CMAP, S.RAIN_NORM, mask_below=0.25, zorder=2.8)
                p = run.get("mslp_hpa", t)
                if p is not None:
                    x, y = M.xy(run)
                    cs = ax.contour(x, y, gaussian_filter(p, 3), levels=np.arange(940, 1060, 4), colors=[S.INK],
                                    linewidths=0.55, zorder=4)
                    ax.clabel(cs, levels=cs.levels[::2], fontsize=5.5, fmt="%d", inline_spacing=1)
            if r == 0:
                ax.set_title(run.label, fontsize=10.5, fontweight="bold", color=S.ACCENT if run.model.ai else S.INK,
                             pad=5)
                ax.text(0.5, 1.0, "", transform=ax.transAxes)
            ax.text(0.015, 0.03, (f"init {run.cycle:%HZ %-d %b}" if ok else "no data"), transform=ax.transAxes,
                    fontsize=6.5, color=S.INK2, zorder=20, path_effects=_HALO)
    x0 = L.row_label_w / L.width
    L.bar(x0 + 0.005, 0.26, S.RAIN_CMAP, S.RAIN_NORM, "Precipitation in the 6 h ending midday Central (mm)",
          ticks=S.RAIN_LEVELS, ticklabels=["0.25", "1", "2.5", "5", "10", "15", "25", "40"], extend="max")
    L.bar(x0 + 0.30, 0.16, S.CLOUD_CMAP, S.CLOUD_NORM, "Low cloud cover (%)", ticks=[30, 50, 70, 90])
    L.key(x0 + 0.50, 0.45, [("line", S.INK, "sea-level pressure, every 4 hPa"),
                            ("text", None, "AIGFS provides no cloud field")])
    return M.save(L.fig, out)


# ---------------------------------------------------------------- meteogram
def meteogram(area: Area, dom: Domain, cycle, series: dict, out: Path, days=(1, 2, 3), rule: WindRule | None = None):
    """Six stacked time series for one flight area. ``series`` maps model key to a DataFrame. ``rule`` holds the
    wind directions that suit the flux lines of the area, drawn as bands behind the wind direction."""
    zone = dom.zone
    main = series.get("rrfs")
    alt = series.get("hrrr")
    if main is None or main.empty:
        return None
    fig = plt.figure(figsize=(12.6, 6.1))
    hr = [0.62, 0.8, 1.0, 0.8, 1.0, 1.0]
    gs = fig.add_gridspec(len(hr), 1, height_ratios=hr, hspace=0.26, left=0.085, right=0.915, top=0.90, bottom=0.075)
    axs = [fig.add_subplot(gs[i]) for i in range(len(hr))]
    t0, t1 = main.index[0], main.index[-1]
    cm, ca = S.SERIES["rrfs"], S.SERIES["hrrr"]

    def lt(idx):
        return [t.astimezone(zone).replace(tzinfo=None) for t in idx]

    x = lt(main.index)
    xa = lt(alt.index) if alt is not None and not alt.empty else None
    for ax in axs:
        for day in days:
            w = window_times(cycle, dom, day)
            ax.axvspan(w[0].astimezone(zone).replace(tzinfo=None), w[-1].astimezone(zone).replace(tzinfo=None),
                       color="#eef3f9", zorder=0, lw=0)
        ax.set_xlim(x[0], x[-1])
        ax.tick_params(labelsize=8, length=0)
        ax.grid(axis="x", visible=False)
        ax.yaxis.set_label_coords(-0.052, 0.5)
    for day in days:
        w = window_times(cycle, dom, day)
        mid = w[len(w) // 2].astimezone(zone).replace(tzinfo=None)
        d = day_date(cycle, dom, day)
        axs[0].text(mid, 1.2, f"Day {day} · {d.strftime('%a')} {d.day} {d.strftime('%b')}", transform=axs[0].get_xaxis_transform(),
                    ha="center", va="bottom", fontsize=9, fontweight="bold", color=S.INK)

    def endlabel(ax, xs, ys, text, color, dy=0.0):
        ys = np.asarray(ys, float)
        ok = ~np.isnan(ys)
        if ok.any():
            i = np.where(ok)[0][-1]
            ax.annotate(text, (xs[i], ys[i]), xytext=(5, dy), textcoords="offset points", fontsize=8,
                        color=S.INK, va="center", annotation_clip=False)
            ax.plot([xs[i]], [ys[i]], marker="o", ms=3.5, color=color, clip_on=False, zorder=5)

    def note(ax, text):
        ax.text(0.004, 0.97, text, transform=ax.transAxes, fontsize=7, color=S.INK2, va="top", zorder=6,
                bbox=dict(fc="white", ec="none", alpha=0.75, pad=1.2))

    # 1 sky: low, mid, high cloud as strips
    ax = axs[0]
    strip = np.vstack([main["hcc"].values, main["mcc"].values, main["lcc"].values])
    ext = [mdates.date2num(x[0]) - 1 / 48, mdates.date2num(x[-1]) + 1 / 48, 0, 3]
    ax.imshow(strip, aspect="auto", extent=ext, cmap=S.ramp("c", ["#ffffff", "#aab2bf", "#59636f"]), vmin=0, vmax=100,
              origin="upper", interpolation="nearest", zorder=1)
    ax.set_yticks([0.5, 1.5, 2.5], ["low", "mid", "high"])
    ax.set_ylabel("Cloud\ncover", fontsize=8.5)
    ax.grid(False)
    ax.xaxis_date()
    for yy in (1, 2):
        ax.axhline(yy, color="white", lw=1.2, zorder=2)
    # 2 precipitation (all types)
    ax = axs[1]
    ax.bar(x, main["rain_share"], width=1 / 24 * 0.8, color=cm, zorder=2, align="center")
    if xa is not None:
        ax.step(xa, alt["rain_share"], where="mid", color=ca, lw=1.4, zorder=3)
    ax.set_ylim(0, max(25, float(np.nanmax(main["rain_share"])) * 1.15))
    ax.set_ylabel("Precip,\n% of box", fontsize=8.5)
    note(ax, "share of the box with precipitation or radar echo each hour")
    # 3 wind speed
    ax = axs[2]
    ax.plot(x, main["ws"], color=cm, lw=2, zorder=3)
    if xa is not None:
        ax.plot(xa, alt["ws"], color=ca, lw=2, zorder=3)
    if "gust" in main:
        ax.plot(x, main["gust"], color=cm, lw=1, ls=(0, (2, 2)), zorder=2)
    note(ax, "solid: boundary-layer mean (RRFS), 80 m (HRRR)   dotted: gusts")
    ax.set_ylim(0, max(14, float(np.nanmax(main.get("gust", main["ws"]))) * 1.1))
    ax.set_ylabel("Wind,\nm/s", fontsize=8.5)
    if TH.w_speed_limit is not None:
        ax.axhline(TH.w_speed_limit, color="#a03028", lw=1, zorder=2)
    # 4 direction
    ax = axs[3]
    if rule is not None:
        off = np.array([rule.off(d) for d in range(361)])
        for sel, col in ((off <= rule.good_within, "#d6ecd9"), (off > rule.poor_beyond, "#f8dcd8")):
            edge = np.flatnonzero(np.diff(np.r_[False, sel, False].astype(int)))
            for a, b in zip(edge[::2], edge[1::2]):
                ax.axhspan(a - 0.5, b - 0.5, color=col, zorder=0.5, lw=0)
    ax.scatter(x, main["wd"], s=9, color=cm, zorder=3)
    if xa is not None:
        ax.scatter(xa, alt["wd"], s=9, color=ca, zorder=3, marker="D")
    ax.set_ylim(0, 360)
    ax.set_yticks([0, 90, 180, 270, 360], ["N", "E", "S", "W", "N"])
    ax.set_ylabel("Wind\nfrom", fontsize=8.5)
    if rule is not None:
        note(ax, "green: within reach of the estimated best direction   red: far from it" if rule.estimate else
             "green: the wind crosses the flux lines well   red: it blows along them")
    # 5 boundary layer
    ax = axs[4]
    ax.plot(x, main["hpbl"], color=cm, lw=2, zorder=3)
    if xa is not None and "hpbl" in alt:
        ax.plot(xa, alt["hpbl"], color=ca, lw=2, zorder=3)
    if "cbase" in main:
        ax.scatter(x, main["cbase"], s=10, marker="_", color=S.INK2, zorder=4, linewidths=1.3)
    note(ax, "lines: boundary layer height   grey dashes: low cloud base")
    ax.set_ylim(0, max(1500, float(np.nanmax(main["hpbl"])) * 1.2))
    ax.set_ylabel("Boundary\nlayer, m", fontsize=8.5)
    # 6 temperature
    ax = axs[5]
    ax.axhline(0, color=S.INK3, lw=0.8, zorder=1)
    ax.plot(x, main["t2m"], color=cm, lw=2, zorder=3)
    if "tsoil" in main and main["tsoil"].notna().any():
        ax.plot(x, main["tsoil"], color="#8a5a2b", lw=2, zorder=3)
    if xa is not None:
        ax.plot(xa, alt["t2m"], color=ca, lw=1.4, zorder=2)
    note(ax, "blue and orange: air at 2 m   brown: soil at 5 cm (RRFS)")
    ax.set_ylabel("Temp.,\n°C", fontsize=8.5)
    for ax in axs[:-1]:
        ax.set_xticklabels([])
    ax = axs[-1]
    ax.xaxis.set_major_locator(mdates.HourLocator(byhour=[0, 6, 12, 18]))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%-I %p"))
    ax.tick_params(axis="x", labelsize=8)
    for lbl in ax.get_xticklabels():
        lbl.set_color(S.INK2)
    tzname = main.index[0].astimezone(zone).tzname()
    fig.text(0.915, 0.012, f"local time ({tzname}); shaded bands are the {FLIGHT_WINDOW[0]}:00 to {FLIGHT_WINDOW[1]}:00 flight window",
             ha="right", fontsize=8, color=S.INK2)
    fig.text(0.085, 0.012, "Box averages.", fontsize=8, color=S.INK2)
    # series key, top right
    fig.text(0.915, 0.965, "■ RRFS", color=cm, fontsize=9, fontweight="bold", ha="right")
    fig.text(0.862, 0.965, "■ HRRR (first 48 h)", color=ca, fontsize=9, fontweight="bold", ha="right")
    fig.text(0.085, 0.965, f"{area.key} · {area.name}", fontsize=12, fontweight="bold", color=S.INK)
    fig.text(0.085 + 0.012 * (len(area.key) + len(area.name) + 4), 0.966, area.note, fontsize=9, color=S.INK2)
    return M.save(fig, out)
