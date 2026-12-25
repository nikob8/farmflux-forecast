# FarmFlux forecast briefing: first version

Builds four things from one model cycle, using only free public data:

1. a **draft stoplight table** (P, C, W, T, S for each flight area and Day 1 to 5),
2. a **PowerPoint weather briefing** built around that table,
3. a short **PowerPoint chemistry outlook** (nitrogen species, smoke and dust, air paths),
4. a **static website** (dashboard) showing the same tables and figures, with a view that
   flies the flight plans in `flightplans/` through the forecast.

Everything is an automated draft for the forecaster to check. Flight areas and
thresholds live in one file, `farmflux/config.py`. The Midwest areas are placeholders.

This is a prototype under test. It is not an official NASA, NOAA or ECMWF product
and must not be used for flight safety decisions.

## Run it

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
(cd deck && npm install)            # pptxgenjs and sharp, for the slides

./run_briefing.sh 2026121412        # cycle in UTC as YYYYMMDDHH
./run_briefing.sh 2026121412 202612142000   # same, with "now" set to a past time for a test case
```

Or step by step:

| Step | Command | Result |
|---|---|---|
| 1 | `python -m farmflux.pipeline 2026121412` | cropped model fields in `data/` (about 2.3 GB per cycle) |
| 2 | `python -m farmflux.build 2026121412 out/2026121412` | figures, CSV time series, `brief.json`; also fetches the observed precipitation before the run (MRMS) for the soil figure and the S column |
| 2b | `python -m farmflux.wxhours 2026121412 out/2026121412` | weather maps for every hour of the flight window on Days 1 to 3 (low cloud and precipitation, ceiling, boundary layer and wind in one frame; ensemble chances in the hour on Days 1 and 2; model agreement on Day 1), with box numbers for each hour, added to `brief.json`; the page plays them as a movie |
| 3a | `python -m farmflux.current out/2026121412` | station flight categories and satellite images, added to `brief.json` |
| 3b | `python -m farmflux.icing 2026121412 out/2026121412` | icing by altitude: the official forecast for the flight day, and an RRFS estimate for every hour of the flight window on Days 1 to 3; added to `brief.json` |
| 3c | `python -m farmflux.chem 2026121412 out/2026121412` | nitrogen species and smoke, dust and particles, one map for every hour of the flight window (the page plays them as a movie), GEOS-CF's mixing layer height over each box for every hour (it explains much of the daily cycle of near-surface ammonia), and the day's emissions in GEOS-CF beside the monthly CAMS inventory when `data/camsemis` holds it; added to `brief.json` |
| 3c2 | `python -m farmflux.flights 2026121412 out/2026121412` | the flight plans in `flightplans/` flown through the RRFS forecast on Days 1 to 3 with take-off at 9, 10, 11 am and noon: wind and its angle to every flux leg, boundary-layer top, cloud, temperature, and GEOS-CF ammonia near the ground when step 3c has run; writes `flights/` and adds to `brief.json` |
| 3d | `python -m farmflux.traj 2026121412 out/2026121412` | forward and backward air paths from model winds, from a grid of points across each box and from each box centre, added to `brief.json` |
| 3d2 | `python -m farmflux.traj3d 2026121412 out/2026121412` | air paths with height: paths from 100, 500 and 1,500 m above each box centre that follow the GFS wind and its vertical motion, drawn on maps with a height-against-time panel for every flight area; downloads its own GFS pressure-level fields |
| 3e | `python -m farmflux.cams build 2026121412 out/2026121412` | ammonia and NO + NO2 in GEOS-CF and CAMS side by side, one map for every hour of the flight window (CAMS has these fields every 3 hours, so the hours between are interpolated in time and labelled so); left out when no CAMS run is on disk and no key is set |
| 3f | `python -m farmflux.satcheck build out/2026121412` | satellite check: NO2 and formaldehyde columns from TEMPO and TROPOMI beside GEOS-CF and CAMS for the newest complete satellite day (`--day YYYYMMDD` picks another) |
| 3g | `python -m farmflux.nh3check build out/2026121412` | ammonia check: the newest week of TROPESS CrIS soundings beside GEOS-CF and CAMS read at the same place and time, drawn as smoothed fields (a Gaussian-weighted mean of the values at the soundings, 75 km wide, the same for all three) and as one dot per sounding. Download the soundings first with `python -m farmflux.nh3check fetch` (needs `EARTHDATA_TOKEN`; the CAMS part needs `ADS_API_KEY`) |
| 3h | `python -m farmflux.smap build 2026121412 out/2026121412` | soil moisture measured by SMAP beside the model's: three maps (SMAP, RRFS, SMAP minus RRFS) and box numbers for the Soil view; uses the map kept in `data/smap` (`python -m farmflux.smap fetch` downloads it and needs `EARTHDATA_TOKEN`) |
| 4a | `node deck/build_deck.js out/2026121412 briefing.pptx` | the weather deck |
| 4b | `node deck/build_chem_deck.js out/2026121412 chemistry.pptx` | the chemistry deck |
| 5 | `python -m farmflux.site out/2026121412 site` | the website in `site/` |

Weather products cover the Midwest, California and Virginia (the test flights). Chemistry, air paths and
satellite checks cover the Midwest and California.

Steps 3a and 3b take `--at YYYYMMDDHHMM` (UTC) to rebuild a past moment. Without it they use the present time.

View the site with `python -m http.server -d site 8000`.

## Add or update a flight plan

1. Put the workbook in `flightplans/`, named `FF <name> v<number>.xlsx`, for example `FF Tulare v3.xlsx`.
   Of each name only the highest version is flown.
2. Keep the layout of the workbooks there: a table whose header starts with `Identifier`, one row per waypoint with
   distance, time, altitude and notes, and the list of waypoints with latitude and longitude beside or under it.
   A leg is a flux leg when the cell of the waypoint it starts from is shaded gray.
3. Altitudes are feet above ground. `MIN` is read as 50 ft above ground, `ABL` as 10,000 ft above ground and `PD` as
   20,000 ft above sea level. The altitude of a row belongs to the leg that ends there; to change altitude at a waypoint,
   repeat its row with the new altitude. A row without an altitude keeps the height of the row above it. Times longer than the
   distance needs are flown as a spiral or a wait at the waypoint.
4. Run `python -m farmflux.flightplan`. It prints the legs, the total time, the best wind direction and a remark for
   everything it had to guess.
5. Commit the file. The next build flies it. The plan is matched to the flight area that holds most of its flux legs, and
   the wind colours of that area follow from its flux lines. To set a direction by hand, or to change the limits of 30° and
   60° for one area, add a line to `WIND_RULES` in `farmflux/config.py`; it wins over the plan.
6. If the workbook leaves a question open, `PLAN_GUESSES` in `farmflux/config.py` can hold an educated guess for that version
   (a speed for the low legs, or a waypoint whose spare minutes are dropped). The page shows it as an estimate. Delete the
   entry once the question is answered: the plan is then flown with the times of its workbook. A new version starts without one.

The repository is public, so remove names from the file properties of a workbook before adding it.

## Where the data comes from

All model data is read anonymously over HTTPS from the NOAA and ECMWF open-data
buckets on AWS. Only the fields needed are downloaded, using the GRIB index files.
When the ECMWF bucket on AWS refuses a request, the same file is read from
ECMWF's copy on Google Cloud (`storage.googleapis.com/ecmwf-open-data`), which
uses the same paths (`MIRRORS` in `farmflux/fetch.py`).

| Model | Used for | Bucket | 12Z run complete on AWS (14 Dec 2026) |
|---|---|---|---|
| HRRR, 3 km, 48 h | Day 1, part of Day 2 | `noaa-hrrr-bdp-pds` | 13:46 UTC |
| RRFS, 3 km, 84 h | Days 1 to 3 | `noaa-rrfs-ops-pds` | 15:34 UTC |
| REFS ensemble, 60 h | precipitation and ceiling chances, Days 1 and 2 | `noaa-rrfs-ops-pds` | 15:38 UTC |
| GFS, 0.25 degrees | Days 4 to 6 | `noaa-gfs-bdp-pds` | 16:18 UTC |
| ECMWF AIFS (AI) | Days 4 to 6 | `ecmwf-forecasts` | 17:31 UTC |
| ECMWF IFS | Days 4 to 6 | `ecmwf-forecasts` | 19:34 UTC |
| NOAA AIGFS (AI) | Days 4 to 6 | `noaa-nws-graphcastgfs-pds` | usually 7.5 to 8.5 h after run time; this run took 14.5 h |
| NOAA HRRR-Cast (AI, experimental) | Day 1 comparison | `noaa-gsl-experimental-pds` | about 20:41 UTC |

NAM, HREF, SREF and HiResW were retired on 3 November 2026 and are not used.
WPC charts and SPC outlooks are downloaded from the NOAA websites at build time.

Current conditions and icing:

| Product | Source | Notes |
|---|---|---|
| Station flight categories | METAR reports from the Iowa Environmental Mesonet archive (`mesonet.agron.iastate.edu`) | VFR, MVFR, IFR, LIFR worked out from ceiling and visibility; reports older than 80 minutes are dropped |
| Satellite images | `noaa-goes19` (Midwest) and `noaa-goes18` (California) on AWS, product `ABI-L2-MCMIPC` | true colour by day, infrared at night; eight scans 30 minutes apart (`FRAMES`, `FRAME_STEP_MIN` in `current.py`), 25 to 60 MB each; the dashboard plays them as a loop |
| Observed precipitation | NOAA MRMS multi-sensor analysis on AWS (`noaa-mrms-pds`, `CONUS/MultiSensor_QPE_{01,03,06,12,24,48,72}H_Pass2_00.00`, Pass1 when Pass2 is not out yet) | radar and gauge totals ending at the model run, liquid equivalent, 1 km grid averaged to 5 km (`STEP` in `mrms.py`). MRMS publishes totals of 1 to 72 hours every hour; any other length is a chain of them (41 h = 24 + 12 + 3 + 1 + 1). About eight files of 1 to 6 MB per build |
| Measured soil moisture | NASA SMAP enhanced 9 km half-orbit soil moisture (`SPL2SMP_E`) at the NSIDC DAAC; half orbits are found through NASA's catalogue (`cmr.earthdata.nasa.gov`, public) and downloaded from `data.nsidc.earthdatacloud.nasa.gov` | the files need an Earthdata user token (`EARTHDATA_TOKEN`, the same as for the ammonia check); ready within about a day of each pass; the newest value at each place from the last 4 days is kept; about 20 files of 13 to 24 MB, read once and kept as small copies |
| Flight-day icing | NOAA in-flight icing forecast on NOMADS (`com/dafs/prod`, `ifi.3km.conus`) | official; chance, severity and large-droplet potential every 500 ft; hourly runs to 18 h; NOAA keeps about two days |
| Icing, Days 1 to 3 | RRFS pressure-level files on `noaa-rrfs-ops-pds` | supercooled liquid water worked out here from cloud water, rain water and temperature; **not** an official icing forecast |

Chemistry and air paths:

| Product | Source | Notes |
|---|---|---|
| Ammonia, NO + NO2, HNO3, their columns, emissions, PM2.5 | NASA GEOS-CF version 2, 0.25 degree, read as small subsets from `opendap.nccs.nasa.gov/dods/gmao/geos-cf/v2/fcst/<collection>.latest` | no key; one 5-day forecast a day, labelled 09Z, which reached the server between 16 and 20 UTC on the test day; hourly means, lowest model layer |
| Smoke, dust, fire power | RRFS (`2dfld` files) and HRRR-Smoke (`wrfsfc` files) on AWS | 8 m above ground; these models carry smoke and dust only, so total PM2.5 comes from GEOS-CF |
| Air paths | computed in `farmflux/traj.py` from the cached RRFS, HRRR and GFS winds | boundary-layer mean wind where the model has it, else 80 m; no vertical motion or dispersion; **not** HYSPLIT or STILT. Two kinds of figure a day: a grid of start points about 60 km apart across each whole box with one wind source (12 hours back, 8 hours on), drawn for every hour of the flight window (10 am to 4 pm local, `FLIGHT_WINDOW` in `farmflux/config.py`) so the page can step through the day, and the box centre with every wind source side by side |
| Air paths with height | computed in `farmflux/traj3d.py` from GFS 0.25 degree winds, vertical motion (omega) and heights on 17 pressure levels from 1000 to 300 hPa, every 3 hours, read by byte range from `noaa-gfs-bdp-pds` and cut to the area 140W to 68W, 16N to 60N | the position is (longitude, latitude, pressure) and the vertical step is dp/dt = omega; levels under the ground are never used, and between the ground and the first level above it a path blends that level with the 10 m wind and with the surface-pressure change along the ground, so low air follows the terrain; kept at least 1 hPa above the ground; heights are above the ground under the path; no mixing or dispersion; **not** HYSPLIT or STILT |
| CAMS (ECMWF) | Copernicus Atmosphere Data Store | 0.4 degree, runs at 00 and 12 UTC out to 120 hours; `farmflux/cams.py` downloads the lower 48 and draws it beside GEOS-CF; needs a personal key in `ADS_API_KEY` (on GitHub: the repository secret of the same name, seen by one download step only) |
| CAMS emission inventories (ECMWF) | Copernicus Atmosphere Data Store, dataset `cams-global-emission-inventories`, same key as CAMS | the published monthly CAMS inventories, a stand-in for the emissions of the CAMS forecast, which are not published. Since cycle 50r1 (12 May 2026) the forecast uses CAMS-GLOB-ANT-M1, which takes US EPA emissions over North America and is not in the store, so over the United States this is not exactly what the forecast applies. `farmflux/camsemis.py` takes ammonia from livestock and fertilized soils (CAMS-GLOB-ANT v6.2, 0.1 degree, sectors agl + ags) and total soil NO (CAMS-GLOB-SOIL v2.4, 0.5 degree, ends in 2023, so the newest year stands in) for the month of the briefing. They are drawn beside the mean of the day's GEOS-CF emissions (eight hourly values three hours apart). GEOS-CF's farm ammonia repeats the same daily cycle every day; its soil NO follows the weather |
| TEMPO NO2 and formaldehyde (satellite check) | NASA Earthdata GIS image services, `gis.earthdata.nasa.gov/portal/rest/services/<collection>/<name>/ImageServer` | no login; near-real-time level 3 at 0.02 degree, read as numbers with `exportImage` and a `sliceId` per hourly scan; the service keeps about two days; NASA has already removed poor retrievals; provisional |
| TROPOMI NO2 and formaldehyde (satellite check) | Sentinel-5P open data on AWS, bucket `meeo-s5p` (eu-central-1), `COGT/NRTI/<product>/YYYY/MM/DD/` | no login; near-real-time level 2 as GeoTIFF at 0.035 degree, one value file and one quality file per 5-minute granule; kept when quality is above 0.75 (NO2) or 0.5 (formaldehyde); files follow the pass by about three hours |
| GEOS-CF and CAMS columns (satellite check) | GEOS-CF `xgc` collection (`fcst/...latest`, or `ana/...` for hours before the newest forecast); CAMS from the Atmosphere Data Store | GEOS-CF tropospheric columns, hourly mean; CAMS formaldehyde is the total column. CAMS offers no tropospheric NO2 column, so `farmflux/satcheck.py` takes the whole-atmosphere column and subtracts the part above 200 hPa, which it estimates from CAMS NO2 on 13 pressure levels and smooths over 20 degrees of longitude |
| TROPESS ammonia from CrIS on NOAA-20 (ammonia check) | NASA GES DISC, `tropess.gesdisc.eosdis.nasa.gov/data/TROPESS_Summary/TRPSYL2NH3CRS1FS.2/YYYY/` | the folder listing is public; the files need an Earthdata user token in `EARTHDATA_TOKEN` (on GitHub, the repository secret of that name; a token lasts 60 days) from an account that has approved "NASA GESDISC DATA ARCHIVE". One netCDF file a day, about 20,000 soundings worldwide and roughly 800 daytime ones over the lower 48. Files usually arrive 3 to 4 days after the measurement and sometimes two weeks late |

HYSPLIT note: NOAA publishes HYSPLIT-format forecast weather files, but the HYSPLIT programs
refuse forecast data without a registered copy. Registration is with NOAA ARL and is the
forecaster's to do; the air paths here stand in until then.

## The public site

`.github/workflows/build-site.yml` builds everything on GitHub and publishes `site/` to GitHub Pages.
It runs by itself twice a day, at 17:05 and 19:45 UTC (about noon and 2:45 pm Eastern in winter, 1 pm
and 3:45 pm in summer), each time with that day's 12Z model runs: the first run has the 12Z HRRR, RRFS,
REFS and GFS, the second adds the 12Z ECMWF models. It also runs when started by hand (Actions tab,
"Build forecast site", "Run workflow") and once when the repository is first made public. GitHub
switches a schedule off after 60 days without a commit; "Enable workflow" on the Actions tab turns it
back on. To stop the automatic runs, comment out the `schedule:` lines in that file. Pages must be
switched on once under Settings, Pages, Source: GitHub Actions. The page carries a `noindex` tag so search engines do not list it.

## Data credits

- NOAA and the National Weather Service: HRRR, RRFS, REFS, GFS, AIGFS, HRRR-Cast, GOES imagery, the in-flight icing forecast, WPC charts and SPC outlooks.
- NASA GMAO: GEOS-CF.
- Station reports: Iowa Environmental Mesonet, Iowa State University.
- ECMWF: figures marked IFS or AIFS are modified from ECMWF open-data products, © European Centre for Medium-Range Weather Forecasts (ECMWF), licensed CC BY 4.0.
- CAMS: figures marked CAMS contain modified Copernicus Atmosphere Monitoring Service information. Neither the European Commission nor ECMWF is responsible for any use that may be made of it.
- TEMPO: NASA and the Smithsonian Astrophysical Observatory, from the Atmospheric Science Data Center through NASA Earthdata GIS services.
- TROPOMI: figures marked TROPOMI contain modified Copernicus Sentinel data.
- TROPESS: ammonia soundings are the TROPESS CrIS-JPSS1 L2 Ammonia for Forward Stream, Summary Product, version 2 (NASA JPL; doi:10.5067/A097648CDFNA), from the NASA Goddard Earth Sciences Data and Information Services Center (GES DISC).
- Coastlines and borders: Natural Earth.

## Code map

| File | What it does |
|---|---|
| `farmflux/config.py` | regions, flight areas (a box, or a circle around an airport), flight window, best wind directions, **all thresholds** |
| `farmflux/sources.py` | where each model lives and which fields are read |
| `farmflux/fetch.py` | byte-range download, decode, crop, cache |
| `farmflux/pipeline.py` | fetches everything for one cycle; when the GFS run of the cycle is still arriving it waits for it, up to 40 minutes |
| `farmflux/cube.py` | reads the cache; derived fields (ceiling in feet, earth-relative wind, accumulations) |
| `farmflux/stats.py` | box statistics and the rules that colour the table |
| `farmflux/mrms.py` | observed precipitation before the model run, for the soil figure and the S column; `python -m farmflux.mrms 2026121612` prints the box means of the measured period |
| `farmflux/smap.py` | soil moisture measured by SMAP: lists and downloads the half orbits (the token goes only to NASA's Earthdata login and the NSIDC archive host and is never printed), lays them over each other on the product's own 9 km grid so every cell holds its newest value, averages the model into the same cells, and draws the three maps and box numbers of the Soil view |
| `farmflux/maps.py`, `style.py` | map layout, colour scales |
| `farmflux/products.py` | every figure |
| `farmflux/build.py` | runs it all and writes `brief.json` |
| `farmflux/wxhours.py` | the hour-by-hour weather maps and their box numbers (draws in worker processes) |
| `farmflux/current.py` | station flight categories and GOES images ("Now") |
| `farmflux/icing.py` | icing by altitude layer: official forecast for the flight day, RRFS estimate for every hour of the flight window on Days 1 to 3 |
| `farmflux/chem.py` | GEOS-CF nitrogen species and emissions, hour by hour; RRFS and HRRR smoke, dust, fires; the two-model emission figure |
| `farmflux/camsemis.py` | CAMS global emission inventories (a stand-in for the emissions of the ECMWF model): access check, download of one month for the lower 48, packing into a log (needs `ADS_API_KEY` to download) |
| `farmflux/flightplan.py` | reads a flight plan workbook: waypoints, legs, altitudes, times, which legs are flux legs, and the best wind direction for them; `python -m farmflux.flightplan` lists what it understood |
| `farmflux/flights.py` | flies the plans through the forecast (downloads RRFS pressure levels, reads every field at the aircraft) |
| `farmflux/traj.py` | air paths to and from each flight area, from a grid across the box and from its centre (own integration, tested against a constant wind and a there-and-back run) |
| `farmflux/traj3d.py` | air paths with height from GFS pressure-level winds: download, three-dimensional integration, numbers and the map-plus-height figure (own integration, tested against steady wind, steady sinking, terrain-following flow, a there-and-back run and the interpolation in space, pressure and time) |
| `farmflux/cams.py` | CAMS access check, download, the two-model figure and numbers (needs `ADS_API_KEY` to download) |
| `farmflux/satcheck.py` | satellite check: reads TEMPO, TROPOMI, GEOS-CF and CAMS columns for one day, draws them side by side and writes box means (the CAMS part needs `ADS_API_KEY`) |
| `farmflux/tropess.py`, `farmflux/nh3check.py` | ammonia check: lists and downloads TROPESS CrIS soundings (the token goes only to NASA's Earthdata hosts and is never printed), reads GEOS-CF and CAMS at the same soundings, draws the smoothed maps and the dot maps and writes box means |
| `deck/common.js` | theme, slide layouts and figure helpers shared by both decks |
| `deck/build_deck.js` | weather slides from `brief.json` |
| `deck/build_chem_deck.js` | chemistry slides from `brief.json` |
| `farmflux/site.py`, `site_src/template.html` | website from `brief.json` |
| `.github/workflows/build-site.yml` | builds on GitHub twice a day by itself (17:05 and 19:45 UTC), when started by hand, and once when the repository is made public; publishes to Pages. It keeps what it downloaded from the CAMS store between builds (the run of the day, the fields of the satellite check, the month of the emission inventory, and the ammonia columns of the ammonia check), so a second build of a day asks the store for nothing. It also keeps the GEOS-CF columns of the satellite check and of the ammonia check, because NASA's GEOS-CF server sometimes stops answering a build machine for about 15 minutes, and the TROPESS day files of the week in use, because NASA's archive refuses single downloads now and then |
| `.github/workflows/cams-check.yml` | started by hand: lists what CAMS offers and downloads a sample; given a cycle, it also prints a small packed copy of the hours the maps use to its log; given a satellite-check day instead, it downloads only the few fields that check uses |
| `.github/workflows/emissions-check.yml` | started by hand: lists what the CAMS emission inventories offer, downloads farm ammonia and soil NO for one month and prints the lower-48 copy to its log |
| `.github/workflows/tropess-check.yml` | started by hand: lists the TROPESS days in the archive, downloads one day (or several, with the CAMS ammonia columns) and prints the lower-48 soundings to its log |
| `.github/workflows/smap-check.yml` | started by hand: lists the SMAP half orbits in the archive, downloads them with the Earthdata token, prints what one file holds and prints the kept map to the log as text (`python -m farmflux.smap unpack job.log` reads it back on a machine that cannot reach the archive) |

## Known limits of this first version

- The Midwest flight areas are rough rectangles until their flight plans arrive. The best wind direction of an area comes from its flight plan. The Midwest areas and Virginia have none yet, so theirs is an estimate (`WIND_ESTIMATES`): the axis closest to most daytime winds of 2017 to 2026 at two airports in each area. A flight plan replaces it. These winds scatter, so an estimate is good to about 20° at best.
- Two flight plans are flown with an educated guess (`PLAN_GUESSES`): Sac Valley v2 at 210 knots between its transits, and Imperial v2 without 9 spare minutes at FREMEN. The page says so above the flight.
- The flight view uses planned leg times, not a performance model: wind does not change the ground speed. Heights between waypoints are filled in with ordinary climb and descent rates. The fields are hourly on a 3 km grid with 14 pressure levels up to 600 hPa, so a cloud edge or a wind shift can be off by several miles or many minutes.
- Precipitation is the model total of rain, snow, sleet and freezing rain (liquid equivalent); the types are not separated yet.
- T is a number with no judgement. S is favorable when the soil is thawing or moist (a first guess from the forecaster's guidance, thresholds in `farmflux/config.py`). The day's headline counts P, C and W only.
- The precipitation in S is counted up to 1 pm local on the day (`stats.lookback`): what MRMS measured from 72 hours before 1 pm on Day 1 (`s_precip_lookback_h`) up to the model run, the same period for every day, plus everything the model forecasts from the run to 1 pm on that day. With a 12Z run that is 41 hours measured and 31 forecast for Day 1 in the Midwest, 72 hours in all; Day 2 has 55 forecast hours and Day 3 has 79, so the period grows by a day each time. On Days 4 and 5 the global models end it at 18Z. 5 mm together gives "recent precip". The 72 hours and the 5 mm are first guesses, and on the later days rain from the start of the period is several days old. The soil moisture itself is still the model's (RRFS), not a measurement. MRMS is weak where radar coverage is poor, mostly in the western mountains; points without coverage are left out of a box mean. When a link of the MRMS chain is missing the build counts the forecast only and says so on the page.
- SMAP soil moisture is a check on the model, not part of the S rule. Its footprint is about 35 km, so it shows an irrigated district, not a field; there is no value over frozen or snow-covered ground and dense forest; nearly frozen ground can read too dry; values flagged "not of recommended quality" are kept and hatched. The comparison uses the model's first hour, while the SMAP values are up to 4 days old.
- W judges direction only. A mean wind under 2 m/s (`w_light`) is marginal at best, because its direction means little. There is no upper speed limit yet (`w_speed_limit`, `w_gust_limit`); the flight scientists and pilots may set one.
- Days 4 and 5 are a vote of four global models at 0.25 degrees, and AIGFS has no cloud field.
- The fair-weather cumulus flag is a first guess and needs checking against real cases.
- The Now page is a snapshot from build time. It does not refresh by itself. At night the satellite frames are infrared, where low cloud and fog show poorly.
- Icing on Days 1 to 3 is an estimate from RRFS, without severity. Layers are above sea level.
- Few automated tests yet (`tests/` covers the flight plans and the CAMS download). Figures use the Inter font when installed, otherwise DejaVu Sans.
- Chemistry has no good-day thresholds: the tints only rank the flight areas. GEOS-CF and CAMS often disagree and neither has been checked against measurements here. Model ammonia follows an emission inventory and will not know about a field fertilized yesterday.
- Air paths follow a single wind level, from a grid of points across each box or from its centre. They are a first look at transport, not a footprint.
- The satellite check uses the satellite columns as delivered and applies no averaging kernels to the models, so it shows patterns and rough amounts, not a validation. A satellite mean covers only the part of a box the satellite measured. TROPOMI NO2 can come out negative at low sun over snow. Where a region is seen by two TROPOMI passes about 100 minutes apart, the pass that covers more of it comes first and sets the hour the models are shown for.
- The ammonia check looks back: TROPESS files are days late, and a day holds only a few soundings per flight area, so it pools a week. Where CrIS has little signal the retrieval stays near its starting guess (about 0.25 × 10¹⁵ molecules per cm²), so low values mean nothing was detected. No averaging kernels are applied to the models.
- The hour-by-hour weather maps come from one model each: HRRR on Day 1 when its run reaches 4 pm local, otherwise RRFS. Dry hours without a low ceiling and wind steadiness are summaries of the whole flight window and have no hourly version; the soil figure has one version per day.
- The mixing layer height is GEOS-CF's own (`zpbl`). CAMS has none in the fields read here. CAMS near-surface fields come every 3 hours, so an hour between two steps is a blend of them; near sunset that brings the evening build-up in too early, and the page says so on those frames.
- GEOS-CF publishes its daily forecast through the afternoon (UTC), so a midday build still reads yesterday's run and has GEOS-CF chemistry for Days 1 to 3 only.
- The CAMS store (ADS) lets only a few requests of one account wait at a time and refuses every new one beyond that, with the message "Maximum number queued requests for this dataset has been reached". Runs older than a few days come from tape and can wait for hours. The ammonia check therefore fetches each day's CAMS ammonia early, while it is quick, keeps it between builds, and never has more than one request waiting: a later build collects it instead of asking again. `python -m farmflux.cams queue` lists what the account has waiting.
- The CAMS store is sometimes down or answers with errors for an hour or more (23 Dec 2026). The client library would keep asking for hours, which once held a build until GitHub stopped it. `farmflux/cams.py` therefore first looks whether the store answers at all (three tries, under two minutes) and lets the library retry a failing call five times, a minute apart. After that the build goes on without the CAMS panels, and the next build asks again.
- NASA's GEOS-CF server sometimes accepts a connection and then says nothing. On 24 Dec 2026 that kept one build waiting until its 100 minutes were up, and the page was not updated. `run_briefing.sh` therefore gives every step after the table and figures its own time limit and all of them together 70 minutes (`LIMIT_MIN`); a step that is stopped or skipped costs its own panel, and the slides and the page are still made.
- The ECMWF open-data bucket on AWS sometimes refuses requests (HTTP 503). The build then reads those files from the Google Cloud copy; if both refuse, it skips those hours and says so. The 12Z ECMWF run is not out until about 19:45 UTC, so an earlier build uses the newest run that is.
