"""Domains, targets, flight window and draft thresholds.

Everything a forecaster is likely to tune lives in this file.
Target boxes are PLACEHOLDERS until the Midwest flight plans arrive.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc

# Local hours (inclusive) that count as the flight window, and the three
# snapshot hours used for the map panels (same as the April 2026 deck).
FLIGHT_WINDOW = (10, 16)
PANEL_HOURS = (11, 13, 16)
N_DAYS = 5


@dataclass(frozen=True)
class Target:
    key: str
    name: str
    note: str
    box: tuple[float, float, float, float]  # west, east, south, north
    priority: int = 1

    @property
    def center(self) -> tuple[float, float]:
        w, e, s, n = self.box
        return (w + e) / 2, (s + n) / 2


@dataclass(frozen=True)
class Domain:
    key: str
    name: str
    extent: tuple[float, float, float, float]  # west, east, south, north
    tz: str
    targets: tuple[Target, ...]
    airports: tuple[tuple[str, float, float], ...] = ()
    barb_km: float = 110.0  # spacing of wind barbs on maps
    margin: float = 0.6     # degrees of data kept beyond the map edge

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.tz)

    @property
    def lon0(self) -> float:
        return (self.extent[0] + self.extent[1]) / 2

    @property
    def lat0(self) -> float:
        return (self.extent[2] + self.extent[3]) / 2


MIDWEST = Domain(
    key="midwest",
    name="Midwest",
    extent=(-105.5, -86.5, 28.5, 49.5),
    tz="America/Chicago",
    targets=(
        Target("ND", "North Dakota", "Red River Valley cropland", (-99.5, -96.6, 46.0, 48.6), 1),
        Target("NE", "Nebraska", "Platte valley, near Lincoln base", (-100.5, -96.0, 40.0, 42.0), 1),
        Target("IL", "Illinois", "Central corn and soybean belt", (-90.6, -87.8, 39.4, 41.4), 1),
        Target("KS", "Kansas", "Southwest and central feedlots", (-101.5, -97.5, 37.0, 39.0), 1),
        Target("AR", "Arkansas", "Delta rice country", (-92.0, -90.2, 33.8, 36.2), 2),
        Target("TX", "N. Texas", "Panhandle feedlots", (-103.0, -100.2, 34.0, 36.4), 2),
    ),
    airports=(("LNK", -96.759, 40.851), ("MCI", -94.714, 39.298)),
    barb_km=120.0,
)

CALIFORNIA = Domain(
    key="california",
    name="California",
    extent=(-124.8, -113.8, 32.0, 41.2),
    tz="America/Los_Angeles",
    targets=(
        Target("SAC", "Sacramento Valley", "Rice", (-122.5, -121.4, 38.7, 40.0), 1),
        Target("SJV", "San Joaquin Valley S.", "Tree nuts, citrus, dairies", (-120.4, -118.8, 35.0, 36.9), 1),
        Target("IMP", "Imperial Valley", "Alfalfa, feedlots", (-115.9, -115.1, 32.65, 33.35), 1),
    ),
    airports=(("ONT", -117.601, 34.056), ("RIV", -117.259, 33.881)),
    barb_km=70.0,
)

CONUS = Domain(
    key="conus",
    name="United States",
    extent=(-125.5, -67.0, 23.0, 50.5),
    tz="America/Chicago",
    targets=MIDWEST.targets + CALIFORNIA.targets,
    barb_km=400.0,
    margin=10.0,
)

DOMAINS = {d.key: d for d in (MIDWEST, CALIFORNIA, CONUS)}
BRIEF_DOMAINS = (MIDWEST, CALIFORNIA)


# ---------------------------------------------------------------- time helpers
def briefing_date(cycle: datetime, dom: Domain):
    """Local calendar date of the briefing that uses this cycle."""
    return cycle.astimezone(dom.zone).date()


def day_date(cycle: datetime, dom: Domain, day: int):
    return briefing_date(cycle, dom) + timedelta(days=day)


def local_to_utc(dom: Domain, date, hour: int) -> datetime:
    return datetime(date.year, date.month, date.day, hour, tzinfo=dom.zone).astimezone(UTC)


def window_times(cycle: datetime, dom: Domain, day: int, step_h: int = 1) -> list[datetime]:
    d = day_date(cycle, dom, day)
    return [local_to_utc(dom, d, h) for h in range(FLIGHT_WINDOW[0], FLIGHT_WINDOW[1] + 1, step_h)]


def panel_times(cycle: datetime, dom: Domain, day: int) -> list[datetime]:
    d = day_date(cycle, dom, day)
    return [local_to_utc(dom, d, h) for h in PANEL_HOURS]


def fmt_local(dom: Domain, t: datetime, with_day: bool = True) -> str:
    lt = t.astimezone(dom.zone)
    h = lt.strftime("%I").lstrip("0") + (lt.strftime(":%M") if lt.minute else "") + " " + lt.strftime("%p").lower()
    if with_day:
        return f"{lt.strftime('%a')} {lt.day} {lt.strftime('%b')}, {h} {lt.tzname()}"
    return f"{h} {lt.tzname()}"


def fh_of(cycle: datetime, valid: datetime) -> int:
    return int(round((valid - cycle).total_seconds() / 3600))


# ------------------------------------------------------- draft table thresholds
# Starting proposals only. They are meant to be tuned with the flight scientists.
@dataclass
class Thresholds:
    # P: share of the target box that gets measurable precipitation in the flight window (%).
    # Precipitation is the model total (APCP): rain, snow, sleet and freezing rain together, as liquid equivalent.
    wet_mm: float = 0.25           # "measurable" hourly/window precipitation
    refl_dbz: float = 20.0         # echo counted as precipitation
    p_green_max: float = 10.0
    p_red_min: float = 40.0
    # C: ceilings in feet above ground, cover in %
    ceil_low_ft: float = 3000.0
    ceil_mid_ft: float = 5000.0
    c_green_lowcloud: float = 25.0   # mean low cloud cover below this is green
    c_green_share: float = 20.0      # or ceilings < 5000 ft over less than this share
    c_red_share: float = 50.0        # ceilings < 3000 ft over at least this share
    # coarse global models have no ceiling: use low cloud cover alone
    c_coarse_green: float = 25.0
    c_coarse_red: float = 60.0
    # W: boundary-layer wind (m/s) and direction change through the window (deg)
    w_min_green: float = 2.0
    w_max_green: float = 10.0
    w_min_yellow: float = 1.5
    w_max_yellow: float = 13.0
    turn_green: float = 30.0
    turn_yellow: float = 60.0
    gust_red: float = 18.0
    # T carries no judgement: the table shows the window-maximum 2 m temperature (deg C).
    # The words below are only a plain description for notes.
    t_bins: tuple = ((5.0, "cold"), (15.0, "cool"), (28.0, "warm"), (99.0, "hot"))
    # S: is the soil likely to emit more nitrogen species? A first guess to be tuned.
    # From 0-5 cm soil temperature (deg C), volumetric moisture and the precipitation before 1 pm local
    # on the day (stats.lookback): measured (MRMS) from s_precip_lookback_h hours before 1 pm on Day 1
    # up to the model run, the same period for every day, plus everything forecast from the model run
    # to 1 pm on that day. Day 1 therefore covers s_precip_lookback_h hours and each later day 24 more.
    #   frozen        soil stays at or below s_thaw_c through the window            -> unfavorable
    #   thawing       soil was at or below s_frozen_c in the s_thaw_lookback_h hours
    #                 before the window and rises above s_thaw_c during it         -> favorable
    #   dry           moisture below s_dry                                          -> marginal
    #   moist, wet, recent precip (unfrozen; recent_rain_mm or more in the look-back) -> favorable
    s_frozen_c: float = 0.0
    s_thaw_c: float = 0.5
    s_thaw_lookback_h: int = 12
    s_dry: float = 0.15
    s_wet: float = 0.30
    recent_rain_mm: float = 5.0
    s_precip_lookback_h: int = 72  # the measured precipitation starts this many hours before 1 pm on Day 1
    # fair-weather cumulus flag
    cu_cover: tuple = (8.0, 55.0)        # low cloud cover range (%)
    cu_base_ratio: tuple = (0.6, 1.4)    # cloud base / PBL height


TH = Thresholds()
