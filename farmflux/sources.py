"""Where each model lives on public cloud storage and which GRIB messages we take.

All sources are anonymous HTTPS. A field is picked out of a large GRIB2 file by
reading the small index file next to it and requesting only that byte range.

Field patterns are lists of substrings that must all appear in one index line
(NCEP .idx files). ``{fh}`` and ``{fh1}`` expand to the forecast hour and the
hour before it. ECMWF index files are JSON lines and are matched on keys.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

S3 = "https://{bucket}.s3.amazonaws.com/{key}"


@dataclass(frozen=True)
class Model:
    key: str
    label: str
    kind: str                      # "ncep" or "ecmwf" (index flavour)
    bucket: str
    path: str                      # str.format template: ymd, hh, fh
    fields: dict                   # canonical name -> pattern
    static: dict = field(default_factory=dict)   # time-invariant fields (terrain)
    ai: bool = False
    res_km: float = 3.0
    note: str = ""

    def url(self, cycle: datetime, fh: int, **kw) -> str:
        key = self.path.format(ymd=cycle.strftime("%Y%m%d"), hh=cycle.strftime("%H"), fh=fh, **kw)
        return S3.format(bucket=self.bucket, key=key)

    def idx_url(self, cycle: datetime, fh: int, **kw) -> str:
        u = self.url(cycle, fh, **kw)
        return u[: -len(".grib2")] + ".index" if self.kind == "ecmwf" else u + ".idx"


_ATM = ":entire atmosphere"

HRRR = Model(
    key="hrrr", label="HRRR", kind="ncep", bucket="noaa-hrrr-bdp-pds",
    path="hrrr.{ymd}/conus/hrrr.t{hh}z.wrfsfcf{fh:02d}.grib2",
    fields={
        "refc": [":REFC:entire atmosphere:"],
        "apcp1h": [":APCP:surface:{fh1}-{fh} hour acc fcst"],
        "tcc": [":TCDC:entire atmosphere:"],
        "lcc": [":LCDC:low cloud layer:"],
        "mcc": [":MCDC:middle cloud layer:"],
        "hcc": [":HCDC:high cloud layer:"],
        "ceil": [":HGT:cloud ceiling:"],
        "cbase": [":HGT:cloud base:"],
        "u10": [":UGRD:10 m above ground:"],
        "v10": [":VGRD:10 m above ground:"],
        "u80": [":UGRD:80 m above ground:"],
        "v80": [":VGRD:80 m above ground:"],
        "gust": [":GUST:surface:"],
        "hpbl": [":HPBL:surface:"],
        "t2m": [":TMP:2 m above ground:"],
        "d2m": [":DPT:2 m above ground:"],
        "smoke": [":MASSDEN:8 m above ground:"],
    },
    static={"orog": [":HGT:surface:"]},
    res_km=3.0, note="NOAA 3 km, hourly to 48 h at 00/06/12/18Z",
)

RRFS = Model(
    key="rrfs", label="RRFS", kind="ncep", bucket="noaa-rrfs-ops-pds",
    path="rrfs.{ymd}/{hh}/rrfs.t{hh}z.2dfld.3km.f{fh:03d}.conus.grib2",
    fields={
        "refc": [":REFC:entire atmosphere"],
        "apcp1h": [":APCP:surface:{fh1}-{fh} hour acc fcst"],
        "tcc": [":TCDC:entire atmosphere", "hour fcst:"],
        "lcc": [":LCDC:low cloud layer:"],
        "mcc": [":MCDC:middle cloud layer:"],
        "hcc": [":HCDC:high cloud layer:"],
        "ceil": [":HGT:cloud ceiling:"],
        "cbase": [":HGT:cloud base:"],
        "u10": [":UGRD:10 m above ground:"],
        "v10": [":VGRD:10 m above ground:"],
        "u80": [":UGRD:80 m above ground:"],
        "v80": [":VGRD:80 m above ground:"],
        "upbl": [":UGRD:planetary boundary layer:"],
        "vpbl": [":VGRD:planetary boundary layer:"],
        "gust": [":GUST:surface:"],
        "hpbl": [":HPBL:surface:"],
        "t2m": [":TMP:2 m above ground:"],
        "d2m": [":DPT:2 m above ground:"],
        "tsoil": [":TSOIL:0.04-0.04 m below ground:"],
        "soilw": [":SOILW:0.04-0.04 m below ground:"],
        "smoke": [":MASSDEN:8 m above ground:", "hour fcst:", "Particulate organic matter dry"],
        "dust": [":MASSDEN:8 m above ground:", "hour fcst:", "aerosol=Dust dry:aerosol_size <2.5e-06"],
    },
    static={"orog": [":HGT:surface:"]},
    res_km=3.0, note="NOAA 3 km, replaced NAM in Nov 2026; 84 h at 00/06/12/18Z",
)

REFS = Model(
    key="refs", label="REFS", kind="ncep", bucket="noaa-rrfs-ops-pds",
    path="refs.{ymd}/{hh}/ensprod/refs.t{hh}z.prob.f{fh:02d}.conus.grib2",
    fields={
        "p_refc20": [":REFC:", "prob >20:"],
        "p_ceil3k": [":HGT:cloud ceiling:", "prob <915:"],
        "p_ceil6k": [":HGT:cloud ceiling:", "prob <1830:"],
        "p_wind20kt": [":WIND:10 m above ground:", "prob >10.3:"],
    },
    res_km=3.0, note="NOAA ensemble built on RRFS, replaced HREF; 60 h",
)

REFS_EAS = Model(
    key="refs_eas", label="REFS", kind="ncep", bucket="noaa-rrfs-ops-pds",
    path="refs.{ymd}/{hh}/ensprod/refs.t{hh}z.eas.f{fh:02d}.conus.grib2",
    fields={
        "p_rain1h": [":APCP:surface:{fh1}-{fh} hour acc fcst:prob >0.254:"],
        "p_rain6h": [":APCP:surface:{fh6}-{fh} hour acc fcst:prob >0.254:"],
    },
    res_km=3.0,
)

HRRRCAST = Model(
    key="hrrrcast", label="HRRR-Cast (AI)", kind="ncep", bucket="noaa-gsl-experimental-pds",
    path="HRRRCast/{ymd}/{hh}/hrrrcast.{member}.t{hh}z.pgrb2.f{fh:02d}",
    fields={
        "refc": [":REFC:entire atmosphere:"],
        "apcp1h": [":APCP:surface:{fh1}-{fh} hour acc fcst"],
        "tcc": [":TCDC:entire atmosphere:"],
        "lcc": [":LCDC:low cloud layer:"],
        "mcc": [":MCDC:middle cloud layer:"],
        "hcc": [":HCDC:high cloud layer:"],
        "ceil": [":HGT:cloud ceiling:"],
        "u10": [":UGRD:10 m above ground:"],
        "v10": [":VGRD:10 m above ground:"],
        "u80": [":UGRD:80 m above ground:"],
        "v80": [":VGRD:80 m above ground:"],
        "t2m": [":TMP:2 m above ground:"],
    },
    static={"orog": [":HGT:surface:"]},
    ai=True, res_km=3.0, note="NOAA GSL experimental AI emulator of HRRR, 3 km, 48 h",
)

GFS = Model(
    key="gfs", label="GFS", kind="ncep", bucket="noaa-gfs-bdp-pds",
    path="gfs.{ymd}/{hh}/atmos/gfs.t{hh}z.pgrb2.0p25.f{fh:03d}",
    fields={
        "mslp": [":PRMSL:mean sea level:"],
        "apcp_acc": [":APCP:surface:0-", " acc fcst"],
        "tcc": [":TCDC:entire atmosphere:", "hour fcst:"],
        "lcc": [":LCDC:low cloud layer:", "hour fcst:"],
        "u10": [":UGRD:10 m above ground:"],
        "v10": [":VGRD:10 m above ground:"],
        "upbl": [":UGRD:planetary boundary layer:"],
        "vpbl": [":VGRD:planetary boundary layer:"],
        "gust": [":GUST:surface:"],
        "hpbl": [":HPBL:surface:"],
        "t2m": [":TMP:2 m above ground:"],
        "z500": [":HGT:500 mb:"],
        "tsoil": [":TSOIL:0-0.1 m below ground:"],
        "soilw": [":SOILW:0-0.1 m below ground:"],
    },
    res_km=25.0, note="NOAA global physics model, 0.25 degree",
)

AIGFS = Model(
    key="aigfs", label="AIGFS (AI)", kind="ncep", bucket="noaa-nws-graphcastgfs-pds",
    path="aigfs.{ymd}/{hh}/model/atmos/grib2/aigfs.t{hh}z.sfc.f{fh:03d}.grib2",
    fields={
        "mslp": [":PRMSL:mean sea level:"],
        "apcp_acc": [":APCP:surface:0-", " acc fcst"],
        "u10": [":UGRD:10 m above ground:"],
        "v10": [":VGRD:10 m above ground:"],
        "t2m": [":TMP:2 m above ground:"],
    },
    ai=True, res_km=25.0, note="NOAA AI global model (GraphCast-based), 0.25 degree, 6-hourly",
)

_ECMWF_FIELDS = {
    "mslp": {"param": "msl", "levtype": "sfc"},
    "apcp_acc": {"param": "tp", "levtype": "sfc"},
    "tcc": {"param": "tcc", "levtype": "sfc"},
    "lcc": {"param": "lcc", "levtype": "sfc"},
    "u10": {"param": "10u", "levtype": "sfc"},
    "v10": {"param": "10v", "levtype": "sfc"},
    "u100": {"param": "100u", "levtype": "sfc"},
    "v100": {"param": "100v", "levtype": "sfc"},
    "t2m": {"param": "2t", "levtype": "sfc"},
    "z500": {"param": "gh", "levtype": "pl", "levelist": "500"},
}

IFS = Model(
    key="ifs", label="ECMWF IFS", kind="ecmwf", bucket="ecmwf-forecasts",
    path="{ymd}/{hh}z/ifs/0p25/oper/{ymd}{hh}0000-{fh}h-oper-fc.grib2",
    fields=_ECMWF_FIELDS, res_km=25.0, note="ECMWF physics model, open data at 0.25 degree",
)

AIFS = Model(
    key="aifs", label="ECMWF AIFS (AI)", kind="ecmwf", bucket="ecmwf-forecasts",
    path="{ymd}/{hh}z/aifs-single/0p25/oper/{ymd}{hh}0000-{fh}h-oper-fc.grib2",
    fields=_ECMWF_FIELDS, ai=True, res_km=25.0,
    note="ECMWF AI model, open data at 0.25 degree, 6-hourly",
)

MODELS = {m.key: m for m in (HRRR, RRFS, REFS, REFS_EAS, HRRRCAST, GFS, AIGFS, IFS, AIFS)}
