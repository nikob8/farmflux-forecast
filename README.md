# FarmFlux forecast briefing: first version

Builds three things from one model cycle, using only free public data:

1. a **draft stoplight table** (P, C, W, T, S for each target and Day 1 to 5),
2. a **PowerPoint briefing** built around that table,
3. a **static website** (dashboard) showing the same table and figures.

Everything is an automated draft for the forecaster to check. Target boxes and
thresholds are placeholders and live in one file, `farmflux/config.py`.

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
| 2 | `python -m farmflux.build 2026121412 out/2026121412` | figures, CSV time series, `brief.json` |
| 3a | `python -m farmflux.current out/2026121412` | station flight categories and satellite images, added to `brief.json` |
| 3b | `python -m farmflux.icing 2026121412 out/2026121412` | icing by altitude, added to `brief.json` |
| 4 | `node deck/build_deck.js out/2026121412 briefing.pptx` | the slide deck |
| 5 | `python -m farmflux.site out/2026121412 site` | the website in `site/` |

Steps 3a and 3b take `--at YYYYMMDDHHMM` (UTC) to rebuild a past moment. Without it they use the present time.

View the site with `python -m http.server -d site 8000`.

## Where the data comes from

All model data is read anonymously over HTTPS from the NOAA and ECMWF open-data
buckets on AWS. Only the fields needed are downloaded, using the GRIB index files.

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
| Satellite images | `noaa-goes19` (Midwest) and `noaa-goes18` (California) on AWS, product `ABI-L2-MCMIPC` | true colour by day, infrared at night; four scans one hour apart, 40 to 60 MB each |
| Flight-day icing | NOAA in-flight icing forecast on NOMADS (`com/dafs/prod`, `ifi.3km.conus`) | official; chance, severity and large-droplet potential every 500 ft; hourly runs to 18 h; NOAA keeps about two days |
| Icing, Days 1 to 3 | RRFS pressure-level files on `noaa-rrfs-ops-pds` | supercooled liquid water worked out here from cloud water, rain water and temperature; **not** an official icing forecast |

Chemistry: `python -m farmflux.cams check` and `fetch` read the CAMS global forecast from the
Copernicus Atmosphere Data Store. They need a personal key in the environment variable
`ADS_API_KEY` (on GitHub: the repository secret of the same name). The workflow
"Check CAMS access" tests it.

## Code map

| File | What it does |
|---|---|
| `farmflux/config.py` | domains, target boxes, flight window, **all thresholds** |
| `farmflux/sources.py` | where each model lives and which fields are read |
| `farmflux/fetch.py` | byte-range download, decode, crop, cache |
| `farmflux/pipeline.py` | fetches everything for one cycle |
| `farmflux/cube.py` | reads the cache; derived fields (ceiling in feet, earth-relative wind, accumulations) |
| `farmflux/stats.py` | box statistics and the rules that colour the table |
| `farmflux/maps.py`, `style.py` | map layout, colour scales |
| `farmflux/products.py` | every figure |
| `farmflux/build.py` | runs it all and writes `brief.json` |
| `farmflux/current.py` | station flight categories and GOES images ("Now") |
| `farmflux/icing.py` | icing by altitude layer: official forecast for the flight day, RRFS estimate for Days 1 to 3 |
| `farmflux/cams.py` | CAMS access check and download (needs `ADS_API_KEY`) |
| `deck/build_deck.js` | slides from `brief.json` |
| `farmflux/site.py`, `site_src/template.html` | website from `brief.json` |
| `.github/workflows/build-site.yml` | builds on GitHub when started by hand; publishes to Pages once the repository is public; daily schedule is switched off |
| `.github/workflows/cams-check.yml` | started by hand: lists what CAMS offers and downloads a small sample |

## Known limits of this first version

- Target boxes are rough rectangles, not the flight plans.
- Precipitation is the model total of rain, snow, sleet and freezing rain (liquid equivalent); the types are not separated yet.
- T is a number with no judgement. S is favorable when the soil is thawing or moist (a first guess from the forecaster's guidance, thresholds in `farmflux/config.py`). The day's headline counts P, C and W only.
- The 2 m/s wind minimum marks calm California valley days as unfavorable.
- Days 4 and 5 are a vote of four global models at 0.25 degrees, and AIGFS has no cloud field.
- The fair-weather cumulus flag is a first guess and needs checking against real cases.
- The Now page is a snapshot from build time. It does not refresh by itself.
- Icing on Days 1 to 3 is an estimate from RRFS, without severity. Layers are above sea level.
- No automated tests yet. Figures use the Inter font when installed, otherwise DejaVu Sans.
- Chemistry products are not included yet.
