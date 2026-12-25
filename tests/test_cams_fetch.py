"""The CAMS download with a pretend store: every file of the archive is kept and the archive itself is removed.

    python tests/test_cams_fetch.py        (or: pytest tests)
"""
from __future__ import annotations

import sys
import tempfile
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from farmflux import cams  # noqa: E402

INSIDE = {"cams_single.zip": ("data_sfc.nc",), "cams_level.zip": ("data_mlev.nc", "data_plev.nc")}


class Store:
    def retrieve(self, dataset, request, path):
        with zipfile.ZipFile(path, "w") as z:
            for name in INSIDE[Path(path).name]:
                z.writestr(name, name)


def test_every_file_is_kept():
    kept = cams.key, cams._client, cams._known
    cams.key, cams._client, cams._known = (lambda: "x"), Store, (lambda names: list(names))
    try:
        with tempfile.TemporaryDirectory() as d:
            files = cams.fetch("20261224", "00", d)
            folder = Path(d) / "2026122400"
            on_disk = {p.name: p.read_text() for p in folder.iterdir()}
            assert cams.complete(folder) and not cams.complete(Path(d) / "2026122300")
            files[0].unlink()                                    # a kept copy with a file missing is downloaded again
            assert not cams.complete(folder)
    finally:
        cams.key, cams._client, cams._known = kept
    assert [p.name for p in files] == ["cams_single_data_sfc.nc", "cams_level_data_mlev.nc", "cams_level_data_plev.nc"]
    assert {n: t for n, t in on_disk.items() if n.endswith(".nc")} == {p.name: p.name.split("_", 2)[2] for p in files}
    assert not any(n.endswith(".zip") for n in on_disk)


if __name__ == "__main__":
    test_every_file_is_kept()
    print("PASS test_every_file_is_kept")
