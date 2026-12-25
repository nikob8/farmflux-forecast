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

# The steps after the table and the figures each get a time limit, and all of them together LIMIT_MIN minutes from the
# start of this script. A server that stops answering can then cost its own panel, but not the slides and the page.
LIMIT_MIN="${LIMIT_MIN:-70}"
step() {   # step <most minutes> <name> <command ...>
  local most=$(( $1 * 60 )) name="$2" left=$(( LIMIT_MIN * 60 - SECONDS )) rc=0
  shift 2
  if (( left < 30 )); then echo "$name skipped: the time for this build is used up"; return 0; fi
  if (( left < most )); then most=$left; fi
  timeout -k 20 "$most" "$@" || rc=$?
  if (( rc == 124 || rc == 137 )); then echo "$name stopped after $(( most / 60 )) minutes, continuing"
  elif (( rc != 0 )); then echo "$name failed, continuing"; fi
  return 0
}

"$PY" -m farmflux.pipeline "$CYCLE"          # 1. download and crop model data into data/
"$PY" -m farmflux.build "$CYCLE" "$OUT"      # 2. draft table, figures, brief.json
# 2b. the weather maps for every hour of the flight window, for the hour slider on the Maps tab
step 15 "hourly weather maps" "$PY" -m farmflux.wxhours "$CYCLE" "$OUT"
# 3. current conditions and icing. These add to brief.json; a failure here must not stop the briefing.
step 12 "current conditions step" "$PY" -m farmflux.current "$OUT" ${AT:+--at "$AT"}
step 15 "icing step" "$PY" -m farmflux.icing "$CYCLE" "$OUT" ${AT:+--at "$AT"}
# 3c. chemistry: GEOS-CF nitrogen species, smoke, dust, particles
step 30 "chemistry step" "$PY" -m farmflux.chem "$CYCLE" "$OUT"
# 3c2. the flight plans in flightplans/ flown through the forecast (after chem, whose near-surface ammonia it reads)
step 12 "flight plan step" "$PY" -m farmflux.flights "$CYCLE" "$OUT"
step 12 "air path step" "$PY" -m farmflux.traj "$CYCLE" "$OUT"
# 3d2. air paths with height: downloads GFS winds, vertical motion and heights on pressure levels (about 2.5 GB read, 0.3 GB kept)
step 15 "paths with height" "$PY" -m farmflux.traj3d "$CYCLE" "$OUT"
# 3d. CAMS beside GEOS-CF. Uses a run already in data/cams, or downloads it when ADS_API_KEY is set; otherwise left out.
step 12 "CAMS step" "$PY" -m farmflux.cams build "$CYCLE" "$OUT"
# 3e. satellite check: TEMPO and TROPOMI NO2 and formaldehyde beside GEOS-CF (and CAMS when its columns are in data/satcheck)
#     SATCHECK_DAY (YYYYMMDD) fixes the satellite day, so a build that downloaded CAMS for that day earlier draws the same day.
step 30 "satellite check" "$PY" -m farmflux.satcheck build "$OUT" ${AT:+--at "$AT"} ${SATCHECK_DAY:+--day "$SATCHECK_DAY"}
# 3f. ammonia check: the newest week of TROPESS CrIS soundings in data/tropess beside GEOS-CF and CAMS. To download them first
#     (needs EARTHDATA_TOKEN, and ADS_API_KEY for the CAMS part): python -m farmflux.nh3check fetch
step 22 "ammonia check" "$PY" -m farmflux.nh3check build "$OUT"
# 3g. soil moisture measured by SMAP beside the model's. Uses the map in data/smap; to download it first
#     (needs EARTHDATA_TOKEN): python -m farmflux.smap fetch
step 8 "SMAP step" "$PY" -m farmflux.smap build "$CYCLE" "$OUT"
node deck/build_deck.js "$OUT" "${OUT}/FarmFlux_weather_briefing_${CYCLE}.pptx" || echo "weather deck failed, continuing"   # 4. slides
node deck/build_chem_deck.js "$OUT" "${OUT}/FarmFlux_chemistry_outlook_${CYCLE}.pptx" || echo "chemistry deck failed, continuing"
"$PY" -m farmflux.site "$OUT" site           # 5. static website in site/
echo "Decks: ${OUT}/FarmFlux_weather_briefing_${CYCLE}.pptx and ${OUT}/FarmFlux_chemistry_outlook_${CYCLE}.pptx"
echo "Site: site/index.html (serve with: python -m http.server -d site 8000)"
