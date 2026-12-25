"""Regions, flight areas, flight window and draft thresholds.

Everything a forecaster is likely to tune lives in this file.
The Midwest areas are PLACEHOLDERS until their flight plans arrive.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc

# Local hours (inclusive) that count as the flight window, and the three
# snapshot hours used for the map panels (same as the April 2026 deck).
FLIGHT_WINDOW = (10, 16)
PANEL_HOURS = (11, 13, 16)
N_DAYS = 5


@dataclass(frozen=True)
class Area:
    """One flight area: a rectangle, or a circle when ``circle`` is set (``box`` then encloses it)."""
    key: str
    name: str
    note: str
    box: tuple[float, float, float, float]  # west, east, south, north
    priority: int = 1
    circle: tuple[float, float, float] | None = None  # longitude, latitude, radius in nautical miles

    @property
    def center(self) -> tuple[float, float]:
        w, e, s, n = self.box
        return (w + e) / 2, (s + n) / 2

    def contains(self, lon, lat):
        """True where a point (or each point of two arrays) lies inside the area."""
        w, e, s, n = self.box
        inside = (lon >= w) & (lon <= e) & (lat >= s) & (lat <= n)
        if self.circle:
            lo, la, nm = self.circle
            dx = (lon - lo) * 60.0 * math.cos(math.radians(la))
            dy = (lat - la) * 60.0
            inside = inside & (dx * dx + dy * dy <= nm * nm)
        return inside

    def outline(self, n: int = 12) -> tuple[list[float], list[float]]:
        """Longitudes and latitudes of the closed edge, for drawing."""
        w, e, s, north = self.box
        if self.circle:
            lo, la, nm = self.circle
            ang = [2 * math.pi * k / (8 * n) for k in range(8 * n + 1)]
            return ([lo + nm / 60.0 / math.cos(math.radians(la)) * math.sin(x) for x in ang],
                    [la + nm / 60.0 * math.cos(x) for x in ang])
        step = [k / (n - 1) for k in range(n)]
        lons = [w + (e - w) * x for x in step] + [e] * n + [e - (e - w) * x for x in step] + [w] * n
        lats = [north] * n + [north - (north - s) * x for x in step] + [s] * n + [s + (north - s) * x for x in step]
        return lons, lats


def around(key: str, name: str, note: str, lon: float, lat: float, nm: float, priority: int = 1) -> Area:
    """A flight area that is a circle of ``nm`` nautical miles around a point."""
    dy, dx = nm / 60.0, nm / 60.0 / math.cos(math.radians(lat))
    return Area(key, name, note, (lon - dx, lon + dx, lat - dy, lat + dy), priority, (lon, lat, nm))


@dataclass(frozen=True)
class WindRule:
    """Which wind directions suit the flux lines of one area.

    ``best`` holds the best directions in degrees (where the wind comes from). The color of the W column is the
    angle between the forecast wind and the nearest of them: up to ``good_within`` degrees is favorable, more than
    ``poor_beyond`` is unfavorable, anything between is marginal. Both limits can differ from area to area.
    """
    best: tuple[float, ...]
    good_within: float = 30.0
    poor_beyond: float = 60.0
    source: str = "set by hand"
    estimate: bool = False       # a stand-in until a flight plan or a flight scientist says otherwise

    def off(self, wd: float) -> float:
        """Degrees between a wind direction and the nearest best direction."""
        return min(abs((wd - b + 180.0) % 360.0 - 180.0) for b in self.best)


@dataclass(frozen=True)
class Domain:
    key: str
    name: str
    extent: tuple[float, float, float, float]  # west, east, south, north
    tz: str
    areas: tuple[Area, ...]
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
    areas=(
        Area("ND", "North Dakota", "Red River Valley cropland", (-99.5, -96.6, 46.0, 48.6), 1),
        Area("NE", "Nebraska", "Platte valley, near Lincoln base", (-100.5, -96.0, 40.0, 42.0), 1),
        Area("KS", "Kansas", "Southwest and central feedlots", (-101.5, -97.5, 37.0, 39.0), 1),
        Area("AR", "Arkansas", "Delta rice country", (-92.0, -90.2, 33.8, 36.2), 2),
    ),
    airports=(("LNK", -96.759, 40.851), ("MCI", -94.714, 39.298)),
    barb_km=120.0,
)

CALIFORNIA = Domain(
    key="california",
    name="California",
    extent=(-124.8, -113.8, 32.0, 41.2),
    tz="America/Los_Angeles",
    areas=(
        Area("SAC", "Sacramento Valley", "Rice", (-122.5, -121.4, 38.7, 40.0), 1),
        Area("SJV", "San Joaquin Valley S.", "Tree nuts, citrus, dairies", (-120.4, -118.8, 35.0, 36.9), 1),
        Area("IMP", "Imperial Valley", "Alfalfa, feedlots", (-115.9, -115.1, 32.65, 33.35), 1),
    ),
    airports=(("RIV", -117.259, 33.881),),
    barb_km=70.0,
)

# Test flights from Langley: 50 nautical miles around KLFI. This region has the weather products only.
VIRGINIA = Domain(
    key="virginia",
    name="Virginia",
    extent=(-79.2, -73.9, 34.95, 39.2),
    tz="America/New_York",
    areas=(around("VA", "Virginia test flights", "50 nautical miles around KLFI", -76.3605, 37.0829, 50.0),),
    airports=(("LFI", -76.3605, 37.0829),),
    barb_km=36.0,
)

CONUS = Domain(
    key="conus",
    name="United States",
    extent=(-125.5, -67.0, 23.0, 50.5),
    tz="America/Chicago",
    areas=MIDWEST.areas + CALIFORNIA.areas + VIRGINIA.areas,
    barb_km=400.0,
    margin=10.0,
)

DOMAINS = {d.key: d for d in (MIDWEST, CALIFORNIA, VIRGINIA, CONUS)}
BRIEF_DOMAINS = (MIDWEST, CALIFORNIA, VIRGINIA)   # weather products
CHEM_DOMAINS = (MIDWEST, CALIFORNIA)              # chemistry, air paths and satellite checks

# Best wind directions per flight area, by area key, for example
#     "SJV": WindRule(best=(340, 160), good_within=30, poor_beyond=60, source="flight scientist, January 2027"),
# An area listed here uses these values. An area that is not listed takes them from its flight plan: the wind that
# crosses the flux lines at a right angle is best (see flightplan.py). An area with neither uses its estimate below.
WIND_RULES: dict[str, WindRule] = {}

# Estimates for the areas without a flight plan. Flux lines are normally laid across the usual wind, so the estimate
# is the axis with the most hours within 30 degrees of it, in both directions, rounded to 10 degrees. It comes from
# hourly winds of 2 m/s or more between 10 am and 4 pm local time at two airports in or next to each area (Iowa
# Environmental Mesonet archive, 2017 to 2026), in spring for the Midwest and in late winter for Virginia. In the
# three California areas the same method lands 16 to 20 degrees from the directions their flight plans give. These
# winds scatter: only 54 to 61 percent of the hours lie within 30 degrees of the estimate. A flight plan or an entry
# in WIND_RULES replaces an estimate.
_USUAL = "estimate from the usual daytime wind"
WIND_ESTIMATES: dict[str, WindRule] = {
    "ND": WindRule(best=(170.0, 350.0), source=_USUAL, estimate=True),    # Fargo, Grand Forks
    "NE": WindRule(best=(170.0, 350.0), source=_USUAL, estimate=True),    # Grand Island, Lincoln
    "KS": WindRule(best=(180.0, 0.0), source=_USUAL, estimate=True),      # Hays, Dodge City
    "AR": WindRule(best=(200.0, 20.0), source=_USUAL, estimate=True),     # Jonesboro, Stuttgart
    "VA": WindRule(best=(230.0, 50.0), source=_USUAL, estimate=True),     # Langley, Newport News
}


@dataclass(frozen=True)
class PlanGuess:
    """How to fly one version of a flight plan where its workbook leaves a question open.

    ``knots`` replaces the times of every leg that is not a transit by distance over this speed. ``no_wait`` names
    waypoints whose spare minutes are dropped when nothing in the plan explains them (a spiral or a low approach).
    ``why`` is shown on the page.
    """
    why: str
    knots: float | None = None
    no_wait: tuple[str, ...] = ()


# By plan name and version, so that a new version is read as it is written. Delete an entry once the question behind
# it is answered: the plan is then flown with the times of its workbook.
PLAN_GUESSES: dict[str, PlanGuess] = {
    "Sac Valley v2": PlanGuess(
        knots=210.0,
        why="The workbook gives the low legs the speed of the transits, about 325 knots. The plan's notes say 200 to "
            "220 knots, so everything between the two transits is flown at 210 knots here"),
    "Imperial v2": PlanGuess(
        no_wait=("FREMEN",),
        why="The second leg from MOADIB to FREMEN has 9 minutes more than its distance needs. They look left over from "
            "the spiral at FREMEN earlier in the flight, so they are dropped here"),
}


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
    # P: share of the flight area that gets measurable precipitation in the flight window (%).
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
    # W: the color is the wind direction against the flux lines of each area (see WindRule above). Wind speed and
    # gusts are shown as numbers without a judgement. A speed limit for flight safety goes here once the pilots
    # name one (m/s, None = no limit): hourly mean boundary-layer wind, and gusts at 10 m.
    w_speed_limit: float | None = None
    w_gust_limit: float | None = None
    w_light: float = 2.0             # below this mean speed the direction is poorly defined, so the table says "light"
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
