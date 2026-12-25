"""Offline checks of the flight plan reader, the wind rule and the flight areas. Needs no network and no model data.

    python tests/test_flightplan.py        (or: pytest tests)
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import openpyxl  # noqa: E402
from openpyxl.styles import PatternFill  # noqa: E402

from farmflux import flightplan as fp  # noqa: E402
from farmflux.config import BRIEF_DOMAINS, CALIFORNIA, PLAN_GUESSES, VIRGINIA, WIND_ESTIMATES, PlanGuess, WindRule  # noqa: E402

GRAY = PatternFill("solid", fgColor="FFBFBFBF")


def workbook(folder: Path, name: str, rows, points, shaded=()) -> Path:
    """A workbook in the layout of the flight scientists: table on the left, waypoints beside it."""
    wb = openpyxl.Workbook()
    ws = wb.active
    for c, head in enumerate(("Identifier", "Altitude_ft", "Leg_NM", "Leg_Time", "ETE", "Notes"), 1):
        ws.cell(1, c, head)
    for r, row in enumerate(rows, 2):
        for c, v in enumerate(row, 1):
            if v is not None:
                ws.cell(r, c, v)
        if r - 2 in shaded:
            ws.cell(r, 1).fill = GRAY
    for r, (key, lat, lon) in enumerate(points, 2):
        ws.cell(r, 9, key), ws.cell(r, 10, lat), ws.cell(r, 11, lon)
    out = folder / f"{name}.xlsx"
    wb.save(out)
    return out


def simple(folder: Path, name="FF Test v1"):
    """One flux line due north, flown up at 1,000 ft and back at 500 ft, from an airport 21 nautical miles west."""
    rows = [("KAAA", None, None, None, 0, None), ("SOUTH", 1000, 21, 6, 6, None), ("NORTH", 1000, 21, 6, 12, None),
            ("NORTH", 500, None, None, 12, None), ("SOUTH", 500, 21, 6, 18, None), ("KAAA", 0, 21, 6, 24, None)]
    points = [("KAAA", 36.0, -119.94), ("SOUTH", 36.0, -119.5), ("NORTH", 36.35, -119.5)]
    return workbook(folder, name, rows, points, shaded=(1, 3))


def test_plans_in_the_folder():
    plans = {p.key: p for p in fp.load_all()}
    assert {"tulare", "imperial", "sac_valley"} <= set(plans)
    for p in plans.values():
        assert len(p.flux) >= 5 and p.minutes > 60
        assert all(b.t0 == a.t1 for a, b in zip(p.legs, p.legs[1:])), "legs must follow each other without gaps"
        dom, area = p.region()
        assert dom is CALIFORNIA and area is not None
    assert [plans[k].region()[1].key for k in ("tulare", "imperial", "sac_valley")] == ["SJV", "IMP", "SAC"]


def test_workbooks_carry_no_names():
    for f in fp.FOLDER.glob("*.xlsx"):
        p = openpyxl.load_workbook(f).properties
        assert p.creator in (None, "", "FarmFlux", "openpyxl") and not p.lastModifiedBy, f.name


def test_new_plan_is_read():
    with tempfile.TemporaryDirectory() as d:
        p = fp.read(simple(Path(d)))
    assert (p.name, p.version, p.key) == ("Test", 1, "test")
    assert [(l.a, l.b) for l in p.flux] == [("SOUTH", "NORTH"), ("NORTH", "SOUTH")]
    assert p.minutes == 24
    assert sorted(round(b) % 360 for b in p.wind_rule().best) == [90, 270]        # across a north-south line


def test_newest_version_wins_and_bad_files_are_left_out():
    with tempfile.TemporaryDirectory() as d:
        simple(Path(d), "FF Test v2"), simple(Path(d), "FF Test v10")
        (Path(d) / "FF Broken v1.xlsx").write_bytes(b"not a workbook")
        plans = fp.load_all(Path(d))
    assert [(p.name, p.version) for p in plans] == [("Test", 10)]


def test_position_and_altitude():
    with tempfile.TemporaryDirectory() as d:
        p = fp.read(simple(Path(d)))
    lon, lat, course = p.position([6.0, 9.0, 11.99, 15.0])
    assert np.allclose(lat, [36.0, 36.175, 36.35, 36.175], atol=1e-2) and np.allclose(lon, -119.5, atol=1e-3)
    assert np.allclose(course[:2], 0, atol=0.1) and np.allclose(course[3], 180, atol=0.1)
    t = np.arange(0, 24.01, 0.5)
    for ground in (np.zeros(t.shape), np.full(t.shape, 800.0), 300 + 200 * np.sin(t / 3)):
        agl = p.altitude(t, ground) - ground
        assert (agl[2:-2] > 0).all()
        assert abs(np.median(agl[(t >= 8) & (t < 12)]) - 1000) < 150 and abs(np.median(agl[(t >= 14) & (t < 18)]) - 500) < 150


def test_flux_legs_are_flown_at_their_height():
    t = np.arange(0, 400, 0.5)
    for p in fp.load_all():
        x = t[t <= p.minutes]
        agl, which = p.altitude(x, np.zeros(x.shape)), p.leg_index(x)
        for i, l in enumerate(p.legs):
            if l.flux:
                assert abs(np.median(agl[which == i]) - l.level0[0]) < 1, f"{p.name}: {l.a} to {l.b}"


def test_wind_rule():
    r = WindRule(best=(80.0, 260.0))
    assert [r.off(d) for d in (80.0, 260.0, 350.0, 110.0, 245.0)] == [0, 0, 90, 30, 15]
    one = WindRule(best=(10.0,))
    assert [one.off(d) for d in (350.0, 190.0)] == [20, 180]              # a single best direction is one-sided


def test_guess_for_the_speed():
    """The low legs are timed at the given speed; the transits and every height stay as they are."""
    with tempfile.TemporaryDirectory() as d:
        f = simple(Path(d))
        plain, slow = fp.read(f), fp.read(f, PlanGuess(why="slower", knots=105.0))
    assert not plain.guesses and slow.guesses[0].startswith("slower. The whole flight is ")
    assert np.isclose(slow.legs[0].t1, 6) and np.isclose(slow.legs[-1].t1 - slow.legs[-1].t0, 6)      # to and from the line
    assert [round(l.move) for l in slow.flux] == [12, 12] and [round(l.move) for l in plain.flux] == [6, 6]
    assert np.isclose(slow.minutes, 36, atol=0.2) and "12 minutes longer" in slow.guesses[0]
    assert [l.level0 for l in slow.legs] == [l.level0 for l in plain.legs]


def test_guess_for_a_wait():
    """Unexplained spare minutes are dropped only at the waypoint that is named, and only without a spiral there."""
    rows = [("KAAA", None, None, None, 0, None), ("SOUTH", 1000, 21, 6, 6, None), ("NORTH", 1000, 21, 15, 21, None),
            ("SOUTH", 1000, 21, 15, 36, None), ("SOUTH", "ABL", None, 5, 41, "spiral"), ("KAAA", 0, 21, 6, 47, None)]
    points = [("KAAA", 36.0, -119.94), ("SOUTH", 36.0, -119.5), ("NORTH", 36.35, -119.5)]
    with tempfile.TemporaryDirectory() as d:
        f = workbook(Path(d), "FF Wait v1", rows, points, shaded=(1, 2))
        asis = fp.read(f)
        north, south = (fp.read(f, PlanGuess(why="left over", no_wait=(n,))) for n in ("NORTH", "SOUTH"))
    assert asis.minutes == 47 and any("NORTH" in r for r in asis.remarks)
    assert np.isclose(north.minutes, 38, atol=0.2) and "9 minutes shorter" in north.guesses[0]
    assert south.minutes == 47 and not south.guesses


def test_guesses_name_plans_that_exist():
    plans = {f"{p.name} v{p.version}": p for p in fp.load_all()}
    for name in PLAN_GUESSES:
        assert name not in plans or plans[name].guesses, f"the guess for {name} changes nothing: delete it"
    for p in plans.values():
        assert 195 < p.flux_knots < 230, f"{p.name}: flux legs at {p.flux_knots:.0f} knots"


def test_order_of_wind_directions():
    """An estimate gives way to a flight plan."""
    rules = fp.wind_rules()
    assert {a.key for d in BRIEF_DOMAINS for a in d.areas} == set(rules)
    assert {k for k, r in rules.items() if r.estimate} == set(WIND_ESTIMATES) - {p.region()[1].key for p in fp.load_all()}
    assert not any(rules[k].estimate for k in ("SAC", "SJV", "IMP"))
    for r in WIND_ESTIMATES.values():
        assert abs(r.best[0] - r.best[1]) == 180


def test_circle_area():
    a = VIRGINIA.areas[0]
    lon, lat, nm = a.circle
    assert nm == 50 and a.contains(lon, lat)
    assert a.contains(lon, lat + 49 / 60) and not a.contains(lon, lat + 51 / 60)
    k = np.cos(np.radians(lat))
    assert a.contains(lon + 49 / 60 / k, lat) and not a.contains(lon + 51 / 60 / k, lat)


if __name__ == "__main__":
    bad = 0
    for name, f in list(globals().items()):
        if name.startswith("test_"):
            try:
                f()
                print("PASS", name)
            except Exception as e:  # noqa: BLE001
                bad += 1
                print("FAIL", name, type(e).__name__, e)
    sys.exit(bool(bad))
