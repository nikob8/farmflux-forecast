"""Step 4 of a run: assemble the static website from brief.json and the figures.

    python -m farmflux.site out/2026121412 site

The result is a plain folder (index.html, brief.json, img/) that any static
host can serve, GitHub Pages included. Figures are converted to WebP to keep
the site small.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

from PIL import Image

TEMPLATE = Path(__file__).resolve().parent.parent / "site_src" / "template.html"


def _convert(src: Path, dst: Path, quality: int = 86, max_w: int = 2142):
    dst.parent.mkdir(parents=True, exist_ok=True)
    im = Image.open(src).convert("RGB")
    if im.width > max_w:
        im = im.resize((max_w, round(im.height * max_w / im.width)), Image.LANCZOS)
    im.save(dst, "WEBP", quality=quality, method=6)


def build_site(out: Path, site: Path) -> Path:
    brief = json.loads((out / "brief.json").read_text())
    if site.exists():
        shutil.rmtree(site)
    (site / "img").mkdir(parents=True)

    done: set[str] = set()

    def take(rel: str) -> str:
        new = "img/" + rel.replace("/", "_").rsplit(".", 1)[0] + ".webp"
        if new not in done:                      # two figure entries may share one picture
            _convert(out / rel, site / new)
            done.add(new)
        return new

    for dom in brief["domains"].values():
        for f in dom["figures"]:
            f["file"] = take(f["file"])
        if dom.get("area_map"):
            dom["area_map"]["file"] = take(dom["area_map"]["file"])
    for cur in (brief.get("current") or {}).get("domains", {}).values():
        for fr in cur.get("frames", []):
            fr["file"] = take(fr["file"])
    if brief.get("extended"):
        brief["extended"]["file"] = take(brief["extended"]["file"])
    for e in brief.get("external", []):
        e["file"] = take(e["file"])
    # the flights: the page loads one plan and one run at a time from their own files
    if (out / "flights").is_dir():
        (site / "flights").mkdir()
        for f in sorted((out / "flights").glob("*.json")):
            shutil.copy(f, site / "flights" / f.name)
        for p in (brief.get("flights") or {}).get("plans", []):
            f = site / p["file"]
            path = json.loads(f.read_text())
            new = path["map"]["file"].rsplit(".", 1)[0] + ".webp"
            _convert(out / path["map"]["file"], site / new)
            path["map"]["file"] = new
            f.write_text(json.dumps(path, separators=(",", ":")))
    (site / "brief.json").write_text(json.dumps(brief, separators=(",", ":")))
    shutil.copy(TEMPLATE, site / "index.html")
    (site / ".nojekyll").write_text("")
    return site


if __name__ == "__main__":
    o = Path(sys.argv[1])
    s = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("site")
    p = build_site(o, s)
    n = sum(1 for _ in p.rglob("*") if _.is_file())
    mb = sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) / 1e6
    print(f"site: {p} ({n} files, {mb:.1f} MB)")
