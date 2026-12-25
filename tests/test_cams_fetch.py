"""The CAMS download with a pretend store: what is kept, how long a build waits, and what the next build picks up.

    python tests/test_cams_fetch.py        (or: pytest tests)
"""
from __future__ import annotations

import sys
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from farmflux import cams  # noqa: E402

INSIDE = {"cams_single.zip": ("data_sfc.nc",), "cams_level.zip": ("data_mlev.nc", "data_plev.nc")}


class Remote:
    """One request at the store. ``slow`` looks pass before it is finished."""
    def __init__(self, rid, request, slow=1, lost=False):
        self.request_id, self.request, self.slow, self.lost, self.loads = rid, request, slow, lost, 0

    @property
    def status(self):
        return "successful" if self.slow <= 0 else "accepted"

    @property
    def results_ready(self):
        self.slow -= 1
        return self.slow < 0

    @property
    def json(self):                     # the store writes the values back as strings
        ids = {k: [str(x) for x in v] for k, v in self.request.items() if isinstance(v, list)}
        return {"processID": cams.DATASET, "status": self.status, "metadata": {"request": {"ids": ids}}}

    def download(self, path):
        if self.lost:
            raise OSError("the result is gone")
        self.loads += 1
        with zipfile.ZipFile(path, "w") as z:
            for name in INSIDE[Path(path).name]:
                z.writestr(name, name)


class Store:
    def __init__(self, slow=1):
        self.jobs, self.slow = [], slow

    def submit(self, dataset, request):
        self.jobs.insert(0, Remote(f"request-{len(self.jobs)}", request, self.slow))      # newest first, as listed
        return self.jobs[0]

    def get_jobs(self, limit, sortby, status):
        assert sortby == "-created"
        return SimpleNamespace(request_ids=[j.request_id for j in self.jobs if j.status in status][:limit])

    def get_remote(self, rid):
        return next(j for j in self.jobs if j.request_id == rid)


class Clock:
    """Time that only passes while the code sleeps."""
    def __init__(self):
        self.now = 0.0

    def sleep(self, s):
        self.now += s

    def __call__(self):
        return self.now


def fetch(store, folder):
    """One build's download from the pretend store, and the minutes it waited."""
    kept, clock = (cams.key, cams.api, cams._known, cams.time, cams.deliver.__defaults__), Clock()
    cams.key, cams.api, cams._known = (lambda: "x"), (lambda: store), (lambda names: list(names))
    cams.time = SimpleNamespace(monotonic=clock, sleep=clock.sleep)
    cams.deliver.__defaults__ = (clock.sleep, clock)
    try:
        return cams.fetch("20261224", "00", folder), clock.now / 60
    finally:
        cams.key, cams.api, cams._known, cams.time, cams.deliver.__defaults__ = kept


def test_every_file_is_kept():
    with tempfile.TemporaryDirectory() as d:
        store = Store()
        files, _ = fetch(store, d)
        folder = Path(d) / "2026122400"
        on_disk = {p.name: p.read_text() for p in folder.iterdir()}
        assert cams.complete(folder) and not cams.complete(Path(d) / "2026122300")
        files[0].unlink()                                    # a kept copy with a file missing is downloaded again
        assert not cams.complete(folder)
    assert len(store.jobs) == 2
    assert [p.name for p in files] == ["cams_single_data_sfc.nc", "cams_level_data_mlev.nc", "cams_level_data_plev.nc"]
    assert {n: t for n, t in on_disk.items() if n.endswith(".nc")} == {p.name: p.name.split("_", 2)[2] for p in files}
    assert not any(n.endswith(".zip") for n in on_disk)


def test_a_build_stops_waiting_and_the_next_one_picks_the_request_up():
    with tempfile.TemporaryDirectory() as d:
        store = Store(slow=10 ** 6)
        files, minutes = fetch(store, d)
        assert files == [] and len(store.jobs) == 1          # nothing more is asked while the first request waits
        assert abs(minutes - cams.FETCH_WAIT) < 0.01
        assert not cams.complete(Path(d) / "2026122400")
        first = store.jobs[0]
        first.slow, store.slow = 0, 1                        # the store finishes it after the build has gone on
        files, minutes = fetch(store, d)
        assert len(files) == 3 and first.loads == 1 and len(store.jobs) == 2 and minutes < 1


def test_a_waiting_request_is_not_sent_twice():
    with tempfile.TemporaryDirectory() as d:
        store = Store(slow=10 ** 6)
        fetch(store, d), fetch(store, d)
        assert len(store.jobs) == 1


def test_a_result_that_is_gone_is_asked_for_again():
    with tempfile.TemporaryDirectory() as d:
        store = Store()
        fetch(store, d)
        for j in store.jobs:
            j.lost = True
        files, _ = fetch(store, d)
        assert len(files) == 3 and len(store.jobs) == 4


def test_same_request():
    a = {"date": ["2026-12-24/2026-12-24"], "time": ["00:00"], "leadtime_hour": [0, 3], "variable": ["x", "y"], "model_level": ["137"]}
    assert cams.same_request(a, {**a, "leadtime_hour": ["3", "0"], "variable": ("y", "x"), "area": [1, 2]})
    assert not cams.same_request(a, {**a, "date": ["2026-12-25/2026-12-25"]})
    assert not cams.same_request(a, {k: v for k, v in a.items() if k != "model_level"})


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
