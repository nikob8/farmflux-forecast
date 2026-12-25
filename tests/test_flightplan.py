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
from farmflux.config import CALIFORNIA, VIRGINIA, WindRule  # noqa: E402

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
