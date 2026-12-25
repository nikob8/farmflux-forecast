"""Read a flight plan workbook and turn it into a path in time.

    python -m farmflux.flightplan            lists every plan in flightplans/ and how it was read

A plan is one .xlsx file in ``flightplans/`` named ``FF <name> v<number>.xlsx``. When a name has several
versions the highest number is used, so a new version only has to be added to the folder.

What the workbook holds (the layout the flight scientists already use):

* a table with the columns Identifier, Altitude_ft, Leg_NM, Leg_Time, ETE, Notes. One row is one waypoint.
  A row that repeats the waypoint above it, or leaves the name empty, changes altitude there.
* gray shading on the name of a waypoint where a flux line starts.
* the waypoints with latitude and longitude, next to the table or under it.

Altitudes are feet above the ground. Letters stand for levels that are only settled in flight, and the numbers
used for them here are the flight scientists' own assumptions: see ``LEVELS``.

Times come from the ETE column, or from the leg times where ETE is empty. What a table cannot say is filled in by
a few plain rules, and each use of one is written down in ``Plan.remarks``:

* A climb starts at the waypoint before it. A descent ends at the waypoint after it. Both use 1,500 ft/min, or
  faster (up to 3,000) when the plan leaves less time, or the rate written in the notes.
* When a leg has over two minutes more than its distance needs at 210 knots, the extra time is spent at the waypoint
  it leads to: a low approach, a spiral, or a delay.

Where a workbook leaves a question open, ``PLAN_GUESSES`` in config.py can hold an educated guess for that version of
the plan. A guess that was used is written down in ``Plan.guesses`` and shown on the page as an estimate.
"""
from __future__ import annotations

import math
import re
import sys
from dataclasses import dataclass, field
from datetime import time as clock
from pathlib import Path

import numpy as np

from .config import DOMAINS, PLAN_GUESSES, WIND_ESTIMATES, WIND_RULES, Area, PlanGuess, WindRule

FOLDER = Path(__file__).resolve().parent.parent / "flightplans"
NAME = re.compile(r"^(?:FF[ _]+)?(?P<name>.+?)[ _]+v(?P<v>\d+)$", re.I)

# letters in the altitude column -> (feet, above "ground" or "sea")
LEVELS = {"PD": (20000.0, "sea"), "MIN": (50.0, "ground"), "ABL": (10000.0, "ground")}
LEVEL_TEXT = {"PD": "transit, pilot's discretion", "MIN": "low approach", "ABL": "above the boundary layer"}
CRUISE_KT = 210.0          # flux legs are flown at 200 to 220 knots true airspeed
RATE, MAX_RATE = 1500.0, 3000.0   # climb and descent, feet per minute
EXTRA_MIN = 2.0            # a leg with this many spare minutes has a delay in it
LOW_PASS_MIN = 1.0         # time at the lowest point of a low approach


def bearing(a, b) -> float:
    """Initial true course from point a to point b, both (longitude, latitude)."""
    lo1, la1, lo2, la2 = map(math.radians, (*a, *b))
    y = math.sin(lo2 - lo1) * math.cos(la2)
    x = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(lo2 - lo1)
    return math.degrees(math.atan2(y, x)) % 360.0


def distance_nm(a, b) -> float:
    lo1, la1, lo2, la2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 3440.065 * math.asin(math.sqrt(h))


@dataclass
class Leg:
    """One stretch between two rows of the table: a move, a stay at one place, or a move and then a stay."""
    a: str
    b: str
    t0: float                  # minutes after take-off
    t1: float
    move: float                # minutes spent moving; the rest is spent at b
    level0: tuple[float, str]  # commanded altitude at the start: (feet, "ground" or "sea")
    level1: tuple[float, str]  # altitude to reach at the end
    code: str                  # PD, MIN, ABL, or "" for a number
    rate: float
    flux: bool = False
    note: str = ""


@dataclass
class Plan:
    name: str
    version: int
    file: str
    waypoints: dict = field(default_factory=dict)       # name -> (longitude, latitude)
    legs: list[Leg] = field(default_factory=list)
    remarks: list[str] = field(default_factory=list)
    guesses: list[str] = field(default_factory=list)     # educated guesses that changed the times of the workbook

    @property
    def key(self) -> str:
        return re.sub(r"[^a-z0-9]+", "_", self.name.lower()).strip("_")

    @property
    def minutes(self) -> float:
        return self.legs[-1].t1

    @property
    def flux(self) -> list[Leg]:
        return [l for l in self.legs if l.flux]

    @property
    def flux_knots(self) -> float:
        """Ground speed over all flux legs together, as the plan's own times give it."""
        nm = sum(distance_nm(self.waypoints[l.a], self.waypoints[l.b]) for l in self.flux)
        return nm / max(sum(l.move for l in self.flux), 0.1) * 60

    @property
    def work(self) -> tuple[float, float]:
        """Minutes after take-off that belong to the science part: a little before the first waypoint that is not
        a transit, to a little after the last one."""
        end = self.legs[-1].t1
        low = [l for l in self.legs[:-1] if l.code != "PD"]
        if not low:
            return 0.0, end
        return max(0.0, low[0].t0 + low[0].move - 6.0), min(end, low[-1].t1 + 4.0)

    # ------------------------------------------------------------------ where
    def position(self, t):
        """Longitude, latitude and course at minutes after take-off (arrays)."""
        t = np.atleast_1d(np.asarray(t, "f8"))
        lon, lat, trk = (np.zeros(t.shape) for _ in range(3))
        last = 0.0
        for i, l in enumerate(self.legs):
            m = (t >= l.t0) & (t <= l.t1) if i == len(self.legs) - 1 else (t >= l.t0) & (t < l.t1)
            a, b = self.waypoints[l.a], self.waypoints[l.b]
            f = np.clip((t[m] - l.t0) / l.move, 0, 1) if l.move > 0 else np.ones(m.sum())
            lon[m], lat[m] = a[0] + f * (b[0] - a[0]), a[1] + f * (b[1] - a[1])
            if a != b:
                last = bearing(a, b)
            trk[m] = last
        return lon, lat, trk

    def leg_index(self, t) -> np.ndarray:
        ends = np.array([l.t1 for l in self.legs])
        return np.minimum(np.searchsorted(ends, np.atleast_1d(t), side="right"), len(self.legs) - 1)

    def altitude(self, t, ground_ft) -> np.ndarray:
        """Feet above sea level at evenly spaced times ``t`` over ground of height ``ground_ft`` at the same times."""
        t, g = np.asarray(t, "f8"), np.asarray(ground_ft, "f8")
        dt = float(t[1] - t[0])
        which = self.leg_index(t)
        ground_at_end = np.interp([l.t1 for l in self.legs], t, g)
        out = np.zeros(t.shape)
        alt = g[0]
        for k, (x, i) in enumerate(zip(t, which)):
            l = self.legs[i]
            at = lambda level: level[0] + (g[k] if level[1] == "ground" else 0.0)
            start, end = at(l.level0), at(l.level1)
            if end >= start:
                want = end
            else:
                stay = LOW_PASS_MIN if l.code == "MIN" and l.t1 - l.t0 > 3 else 0.0
                floor = l.level1[0] + (ground_at_end[i] if l.level1[1] == "ground" else 0.0)
                # aim for the height over the waypoint ahead, but keep the leg's own clearance over hills before it
                want = max(min(start, floor + l.rate * max(0.0, l.t1 - stay - x)), end)
            alt += np.clip(want - alt, -MAX_RATE * dt, l.rate * dt)      # behind a ridge it may come down faster
            alt = max(alt, g[k] + (0.0 if l.level1[0] == 0 or l.level0[0] == 0 else LEVELS["MIN"][0]))
            out[k] = alt
        return out

    # ------------------------------------------------------------------ what for
    def region(self):
        """The forecast region whose map holds the flux lines, and the flight area that holds most of them."""
        pts = [self.waypoints[w] for l in (self.flux or self.legs) for w in (l.a, l.b)]
        best = (None, None, -1)
        for dom in DOMAINS.values():
            if dom.key == "conus":
                continue
            w, e, s, n = dom.extent
            inside = sum(w <= x <= e and s <= y <= n for x, y in pts)
            if inside < len(pts):
                continue
            for a in dom.areas:
                hit = sum(bool(a.contains(x, y)) for x, y in pts)
                if hit > best[2]:
                    best = (dom, a, hit)
        return best[0], (best[1] if best[2] > 0 else None)

    def wind_rule(self) -> WindRule | None:
        """The wind that crosses the flux lines at a right angle, taking all of them together by length."""
        x = y = 0.0
        for l in self.flux:
            a, b = self.waypoints[l.a], self.waypoints[l.b]
            two = math.radians(2 * bearing(a, b))
            x, y = x + distance_nm(a, b) * math.cos(two), y + distance_nm(a, b) * math.sin(two)
        if not self.flux:
            return None
        line = math.degrees(math.atan2(y, x)) / 2 % 180.0
        best = round((line + 90.0) % 180.0) % 180
        return WindRule(best=(float(best), float(best + 180)), source=f"flight plan {self.name} v{self.version}")


# ---------------------------------------------------------------------- reading
def _minutes(v) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, clock):
        return v.hour * 60 + v.minute + v.second / 60
    if isinstance(v, (int, float)):
        return float(v) * 1440 if 0 < v < 1 else float(v)     # a spreadsheet time is a fraction of a day
    m = re.match(r"^\s*(\d+):(\d+)(?::(\d+))?\s*$", str(v))
    if not m:
        return None
    return int(m[1]) * 60 + int(m[2]) + int(m[3] or 0) / 60


def _shaded(cell) -> bool:
    f = cell.fill
    if f is None or f.fill_type != "solid":
        return False
    c = f.fgColor
    if c.type == "rgb":
        return str(c.rgb)[-6:].upper() != "FFFFFF"
    return not (c.type == "theme" and c.theme == 0 and abs(c.tint or 0) < 0.02)


def _waypoint(a, b, c) -> bool:
    number = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)
    return isinstance(a, str) and number(b) and number(c) and 10 < b < 75 and -180 < c < -30


def _at_speed(rows: list[dict], knots: float) -> bool:
    """Time every leg between the transits by its distance at one speed. Later rows move along. True when used."""
    late = 0.0
    for i in range(1, len(rows)):
        a, b = rows[i - 1], rows[i]
        span = b["t"] + late - a["t"]
        if b["nm"] > 0.1 and 1 < i < len(rows) - 1 and a["code"] != "PD":
            late += b["nm"] / knots * 60 - span
        b["t"] += late
    return abs(late) > 0.01


def _drop_waits(rows: list[dict], names: tuple[str, ...], knots: float) -> bool:
    """Take the unexplained spare minutes at these waypoints out of the plan. Later rows move along. True when used."""
    early = 0.0
    for i in range(1, len(rows)):
        a, b = rows[i - 1], rows[i]
        b["t"] -= early
        need = b["nm"] / knots * 60
        spare = b["t"] - a["t"] - need
        stays = i + 1 < len(rows) and rows[i + 1]["name"] == b["name"]     # a spiral or altitude change explains it
        if b["name"] in names and b["nm"] > 0.1 and spare > EXTRA_MIN and not b["code"] and not stays:
            b["t"] -= spare
            early += spare
    return early > 0


def read(path: Path, guess: PlanGuess | None = None) -> Plan:
    """The plan in one workbook. ``guess`` replaces the entry of PLAN_GUESSES for it, if there is one."""
    import openpyxl

    m = NAME.match(path.stem)
    plan = Plan(m["name"].replace("_", " ") if m else path.stem, int(m["v"]) if m else 1, path.name)
    ws = openpyxl.load_workbook(path, data_only=True).worksheets[0]
    grid = [list(r) for r in ws.iter_rows()]
    for r in grid:
        for i in range(len(r) - 2):
            a, b, c = (x.value for x in r[i:i + 3])
            if _waypoint(a, b, c):
                plan.waypoints[a.strip().upper()] = (c, b)
    top = next((i for i, r in enumerate(grid) if str(r[0].value or "").strip().lower() == "identifier"), None)
    if top is None:
        raise ValueError("no table with an Identifier column")
    heads = [str(c.value or "").strip().lower() for c in grid[top]]

    def col(*names):
        for n in names:
            if n in heads:
                return heads.index(n)
        raise ValueError(f"no column named {names[0]}")
    ca, ct, ce, cn = col("altitude_ft"), col("leg_time"), col("ete"), col("notes")

    rows = []
    for r in grid[top + 1:]:
        v = [c.value for c in r]
        if _waypoint(*v[:3]) or all(x in (None, "") for x in v[:6]):
            continue
        name = str(v[0]).strip().upper() if v[0] not in (None, "") else None
        if name is None and not rows:
            continue
        name = name or rows[-1]["name"]
        if name not in plan.waypoints:
            raise ValueError(f"waypoint {name} has no latitude and longitude")
        alt = v[ca].strip().upper() if isinstance(v[ca], str) else v[ca]
        rows.append({"name": name, "alt": alt, "dt": _minutes(v[ct]), "ete": _minutes(v[ce]),
                     "note": str(v[cn] or "").strip(), "flux": _shaded(r[0])})
    if len(rows) < 2:
        raise ValueError("the table has fewer than two rows")

    # altitudes
    level, code = (0.0, "ground"), ""
    for i, r in enumerate(rows):
        a = r["alt"]
        if i == len(rows) - 1:
            level, code = (0.0, "ground"), ""
        elif isinstance(a, (int, float)):
            level, code = (float(a), "ground"), ""
        elif a in LEVELS:
            level, code = LEVELS[a], a
        elif a not in (None, ""):
            raise ValueError(f"altitude {a!r} at {r['name']} is not a number, PD, MIN or ABL")
        else:
            plan.remarks.append(f"{r['name']} has no altitude: it is flown at the altitude of the row above it")
        r["level"], r["code"] = level, code

    # times
    t = 0.0
    for i, r in enumerate(rows):
        r["t"] = 0.0 if i == 0 else r["ete"] if r["ete"] is not None else t + (r["dt"] or 0.0)
        if r["t"] < t:
            plan.remarks.append(f"the time at {r['name']} runs backwards: the leg time is used there")
            r["t"] = t + (r["dt"] or 0.0)
        t = r["t"]
    for i in range(1, len(rows)):
        moved = distance_nm(plan.waypoints[rows[i - 1]["name"]], plan.waypoints[rows[i]["name"]])
        rows[i]["nm"] = moved
        if moved > 0.1 and rows[i]["t"] - rows[i - 1]["t"] < 0.05:      # the table rounds a short hop to 0 minutes
            room = (rows[i + 1]["t"] - rows[i]["t"]) / 2 if i + 1 < len(rows) else 1.0
            rows[i]["t"] += min(moved / 300 * 60, max(room, 0.1))
    guess = guess or PLAN_GUESSES.get(f"{plan.name} v{plan.version}")
    cruise = guess.knots if guess and guess.knots else CRUISE_KT
    if guess:
        before = rows[-1]["t"]
        used = [bool(guess.knots) and _at_speed(rows, guess.knots), _drop_waits(rows, guess.no_wait, cruise)]
        if any(used):
            longer = rows[-1]["t"] - before
            plan.guesses.append(f"{guess.why}. The whole flight is {abs(longer):.0f} minutes "
                                f"{'longer' if longer > 0 else 'shorter'} than in the workbook")

    # legs
    spare = 0.0
    for i in range(1, len(rows)):
        a, b = rows[i - 1], rows[i]
        after = rows[i + 1] if i + 1 < len(rows) else None
        span, nm = b["t"] - a["t"], b["nm"]
        if nm <= 0.1 and span + spare < 0.01:
            continue                                      # only the commanded altitude changes: the next leg carries it
        m = re.search(r"(\d[\d,]*)\s*(?:'|ft)\s*/\s*min", b["note"])
        t0, t1 = a["t"] - spare, b["t"]
        spare = 0.0
        need = nm / cruise * 60
        move = 0.0 if nm <= 0.1 else (need if span - need > EXTRA_MIN and i < len(rows) - 1 and b["code"] not in ("PD", "ABL") else span)
        extra = t1 - t0 - move if nm > 0.1 else 0.0
        if extra > EXTRA_MIN:
            turn = after is not None and after["name"] == b["name"] and after["t"] - b["t"] < 0.01 \
                and abs(after["level"][0] - b["level"][0]) > 2000
            if turn:                                      # a spiral written as a row without its own time
                spare, t1 = extra, t0 + move
                plan.remarks.append(f"{b['name']}: the leg has {extra:.0f} minutes more than its distance needs, "
                                    f"used for the {'spiral' if 'spiral' in after['note'].lower() else 'altitude change'} there")
            elif b["code"] != "MIN":
                plan.remarks.append(f"{b['name']}: the leg has {extra:.0f} minutes more than its distance needs, "
                                    "spent at that waypoint")
        start = a["level"]
        rate = float(m[1].replace(",", "")) if m else RATE
        gap = abs(b["level"][0] - start[0]) / max(t1 - t0, 0.1)
        if b["code"] != "PD":                             # a transit may go on climbing into the next leg
            rate = max(rate, min(MAX_RATE, 1.1 * gap))
        plan.legs.append(Leg(a["name"], b["name"], t0, t1, move, start, b["level"], b["code"], rate,
                             bool(a["flux"] and nm > 0.1), b["note"]))
        if after is not None and spare:
            after["t"] = b["t"]
            b["t"] = t1 + 0.0
            spare = 0.0 if after["t"] - b["t"] > 0.01 else spare
    if not plan.flux:
        plan.remarks.append("no waypoint is shaded, so no flux lines are marked")
    elif (kt := plan.flux_knots) > 250:
        plan.remarks.append(f"the leg times put the flux legs at about {round(kt, -1):.0f} knots, above the 200 to 220 knots "
                            "of the plan's notes: the times are used as they are")
    return plan


def load_all(folder: Path = FOLDER) -> list[Plan]:
    """The newest version of every plan in the folder. A file that cannot be read is reported and left out."""
    best: dict[str, Plan] = {}
    for f in sorted(folder.glob("*.xlsx")):
        if f.name.startswith("~"):
            continue
        try:
            p = read(f)
        except Exception as e:  # noqa: BLE001
            print(f"flight plan {f.name} left out: {e}")
            continue
        if p.key not in best or p.version > best[p.key].version:
            best[p.key] = p
    return sorted(best.values(), key=lambda p: p.name)


def wind_rules(plans: list[Plan] | None = None) -> dict[str, WindRule]:
    """Best wind directions per area key: WIND_RULES first, then the area's own flight plan, then WIND_ESTIMATES."""
    out = dict(WIND_ESTIMATES)
    for p in load_all() if plans is None else plans:
        _, area = p.region()
        rule = p.wind_rule()
        if area is not None and rule is not None:
            out[area.key] = rule
    out.update(WIND_RULES)
    return out


def main() -> int:
    for p in load_all():
        dom, area = p.region()
        print(f"\n{p.name} v{p.version}: {len(p.legs)} legs, {len(p.flux)} flux legs, {p.minutes:.0f} minutes, "
              f"region {dom.name if dom else 'none'}, area {area.key if area else 'none'}, "
              f"science part {p.work[0]:.0f} to {p.work[1]:.0f} min, best wind {p.wind_rule()}")
        for l in p.legs:
            nm = distance_nm(p.waypoints[l.a], p.waypoints[l.b])
            print(f"  {l.t0:6.1f} {l.t1:6.1f}  {l.a:>8} > {l.b:<8} {nm:5.0f} NM  move {l.move:4.1f}  "
                  f"{l.level0[0]:6.0f} > {l.level1[0]:6.0f} {l.code:3} {l.rate:5.0f} ft/min {'FLUX' if l.flux else ''}")
        for r in p.guesses:
            print("  ? educated guess:", r)
        for r in p.remarks:
            print("  *", r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
