#!/usr/bin/env bash
# Build one briefing from a model cycle: data, figures and table, deck, website.
# Usage: ./run_briefing.sh 2026121412     (cycle as YYYYMMDDHH in UTC)
# With no cycle it takes the newest 12Z run that is at least 5 hours old.
set -euo pipefail
CYCLE="${1:-$(date -u -d '17 hours ago' +%Y%m%d)12}"
PY="${PYTHON:-python}"
OUT="out/${CYCLE}"

"$PY" -m farmflux.pipeline "$CYCLE"          # 1. download and crop model data into data/
"$PY" -m farmflux.build "$CYCLE" "$OUT"      # 2. draft table, figures, brief.json
node deck/build_deck.js "$OUT" "${OUT}/FarmFlux_weather_briefing_${CYCLE}.pptx"   # 3. slides
"$PY" -m farmflux.site "$OUT" site           # 4. static website in site/
echo "Deck: ${OUT}/FarmFlux_weather_briefing_${CYCLE}.pptx"
echo "Site: site/index.html (serve with: python -m http.server -d site 8000)"
