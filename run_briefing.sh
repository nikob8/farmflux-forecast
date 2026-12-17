#!/usr/bin/env bash
# Build one briefing from a model cycle: data, figures and table, current conditions, deck, website.
# Usage: ./run_briefing.sh 2026121412               (cycle as YYYYMMDDHH in UTC)
#        ./run_briefing.sh 2026121412 202612142000  (and "now" as YYYYMMDDHHMM in UTC, for a past case)
# With no cycle it takes the newest 12Z run that is at least 5 hours old.
set -euo pipefail
CYCLE="${1:-$(date -u -d '17 hours ago' +%Y%m%d)12}"
AT="${2:-}"
PY="${PYTHON:-python}"
OUT="out/${CYCLE}"

"$PY" -m farmflux.pipeline "$CYCLE"          # 1. download and crop model data into data/
"$PY" -m farmflux.build "$CYCLE" "$OUT"      # 2. draft table, figures, brief.json
# 2b. the weather maps for every hour of the flight window, for the hour slider on the Maps tab
"$PY" -m farmflux.wxhours "$CYCLE" "$OUT" || echo "hourly weather maps failed, continuing"
# 3. current conditions and icing. These add to brief.json; a failure here must not stop the briefing.
"$PY" -m farmflux.current "$OUT" ${AT:+--at "$AT"} || echo "current conditions step failed, continuing"
"$PY" -m farmflux.icing "$CYCLE" "$OUT" ${AT:+--at "$AT"} || echo "icing step failed, continuing"
# 3c. chemistry (GEOS-CF nitrogen species, smoke, dust, particles) and air paths from model winds
"$PY" -m farmflux.chem "$CYCLE" "$OUT" || echo "chemistry step failed, continuing"
"$PY" -m farmflux.traj "$CYCLE" "$OUT" || echo "air path step failed, continuing"
# 3d2. air paths with height: downloads GFS winds, vertical motion and heights on pressure levels (about 2.5 GB read, 0.3 GB kept)
"$PY" -m farmflux.traj3d "$CYCLE" "$OUT" || echo "paths with height failed, continuing"
# 3d. CAMS beside GEOS-CF. Uses a run already in data/cams, or downloads it when ADS_API_KEY is set; otherwise left out.
"$PY" -m farmflux.cams build "$CYCLE" "$OUT" || echo "CAMS step failed, continuing"
# 3e. satellite check: TEMPO and TROPOMI NO2 and formaldehyde beside GEOS-CF (and CAMS when its columns are in data/satcheck)
#     SATCHECK_DAY (YYYYMMDD) fixes the satellite day, so a build that downloaded CAMS for that day earlier draws the same day.
"$PY" -m farmflux.satcheck build "$OUT" ${AT:+--at "$AT"} ${SATCHECK_DAY:+--day "$SATCHECK_DAY"} || echo "satellite check failed, continuing"
# 3f. ammonia check: the newest week of TROPESS CrIS soundings in data/tropess beside GEOS-CF and CAMS. To download them first
#     (needs EARTHDATA_TOKEN, and ADS_API_KEY for the CAMS part): python -m farmflux.nh3check fetch
"$PY" -m farmflux.nh3check build "$OUT" || echo "ammonia check failed, continuing"
# 3g. soil moisture measured by SMAP beside the model's. Uses the map in data/smap; to download it first
#     (needs EARTHDATA_TOKEN): python -m farmflux.smap fetch
"$PY" -m farmflux.smap build "$CYCLE" "$OUT" || echo "SMAP step failed, continuing"
node deck/build_deck.js "$OUT" "${OUT}/FarmFlux_weather_briefing_${CYCLE}.pptx" || echo "weather deck failed, continuing"   # 4. slides
node deck/build_chem_deck.js "$OUT" "${OUT}/FarmFlux_chemistry_outlook_${CYCLE}.pptx" || echo "chemistry deck failed, continuing"
"$PY" -m farmflux.site "$OUT" site           # 5. static website in site/
echo "Decks: ${OUT}/FarmFlux_weather_briefing_${CYCLE}.pptx and ${OUT}/FarmFlux_chemistry_outlook_${CYCLE}.pptx"
echo "Site: site/index.html (serve with: python -m http.server -d site 8000)"
