"""Approximate in vivo reference spectra for algal groups and Chl d / Chl f cyanobacteria (CyanoTools, 2026-12-24),
and their check against whole-cell spectra with HPLC pigments (Clementson & Wojtasiewicz 2019).

Libraries built here (all mass-specific, (ug/mL)^-1 cm^-1, all records ``calibrated: False``):

- ``chromista``  diatoms, brown algae, haptophytes, dinoflagellates, eustigmatophytes: Chl a, Chl c, carotenoid pool,
  fucoxanthin, peridinin
- ``red``        red algae: Chl a, carotenoid pool, phycoerythrin (B-PE type), phycocyanin, allophycocyanin
- ``crypto``     cryptophytes: Chl a, Chl c, carotenoid pool, phycoerythrin 545
- ``farred``     Acaryochloris / far-red light cyanobacteria: Chl a, Chl d, Chl f, carotenoids, PC, APC

Each in vitro spectrum is turned into its in vivo form with ``invivo.transform`` (red shift + broadening, integral
preserved), as for the calibrated Synechocystis library. Chl a, PC, APC and the carotenoid transform are those
calibrated on Synechocystis (assumed for the other organisms). The shifts of the new pigments are not fitted to any
data: they move the solvent maxima to the in vivo maxima reported in the literature (constants below), so the
check against Clementson & Wojtasiewicz 2019b stays independent.

Sources (see also data/*.json and UPSTREAM.md)
- Chl c1, Chl c2, fucoxanthin, peridinin, diadinoxanthin, violaxanthin, alloxanthin, lutein, zeaxanthin,
  beta-carotene: Gauss-peak spectra and specific absorption coefficients of Thrane et al. 2015 PLoS ONE 10: e0137645
  (CC BY 4.0; Kupper et al. 2007 method), data/gps_thrane2015.json.
- Chl d, Chl f: PhotochemCAD (Taniguchi & Lindsey 2021, doi:10.1111/php.13319; methanol spectra NCHL024 Li 2012,
  NCHL033 Kobayashi 2013), scaled with the molar extinction coefficients of Li et al. 2012 (doi:10.1016/j.bbabio.2012.02.026),
  data/chld_chlf_photochemcad.json.
- In vivo positions: Bidigare et al. 1990 (Proc SPIE 1302: 290, doi:10.1117/12.21451): Chl c 460 / 586 / 636 nm;
  photosynthetic carotenoids (fucoxanthin, peridinin, 19'-hexanoyloxyfucoxanthin) a broad band with a plateau at
  490-510 nm, near zero at 570 nm.
- Phycoerythrins: B-phycoerythrin of Porphyridium (Glazer & Hixson 1977, J Biol Chem 252: 32-42): maxima 545 and
  563 nm (molar extinction 2.41e6 and 2.33e6 M^-1 cm^-1, 240 kDa), shoulder 498 nm. Cryptophyte PE 545: maximum
  545 nm, shoulder 564-566 nm; no extinction coefficient found, the B-PE mass coefficient is assumed
  (phycobiliproteins: 7-10 L g^-1 cm^-1).
- Check: Clementson LA, Wojtasiewicz B (2019) Dataset on the in vivo absorption characteristics and pigment
  composition of various phytoplankton species. Data in Brief 25: 104020, doi:10.1016/j.dib.2019.104020, CC BY 4.0
  (22 cultures, filter-pad absorption + HPLC), data/validation_cw2019b.json.
"""
from __future__ import annotations
import json
import math
from pathlib import Path
import numpy as np
from . import invivo
from ._utils import K_FWHM
from .reference import ReferenceLibrary, LIBRARIES, get_library, MASS_SPECIFIC

DATA_DIR = Path(__file__).parent / "data"
FINE, TABLE = invivo.FINE, invivo.TABLE
VERSION = "1.1.0"
CW_PATH = DATA_DIR / "validation_cw2019b.json"
CW_REPORT_PATH = DATA_DIR / "validation_cw2019b.report.json"

# ---------------------------------------------------------------------------------------- in vivo constants
# Chl c: acetone maxima 444 / 630 nm (Chl c2; Clementson & Wojtasiewicz 2019a Table 1) -> in vivo 460 / 636 nm
CHLC_SHIFT = (16.0, 6.0)
CHLC_WEIGHTS = {"Chl.c1": 0.5, "Chl.c2": 0.5}
# protein-bound photosynthetic carotenoids: solvent maximum (fucoxanthin 443 nm acetone, peridinin 475 nm ethanol)
# moved and broadened to the in vivo band (plateau 490-510 nm, ~0 at 570 nm)
FUCO_SHIFT, FUCO_SIGMA = 40.0, 15.0
PERID_SHIFT, PERID_SIGMA = 20.0, 12.0
# carotenoid pools (equal mass; rescaled to the extract anchor 0.221 at 470 nm, Synechocystis transform and
# amplitude factor, as the green pool)
CAR_POOLS = {"chromista": ("Diadino", "Viola", "bb.Car"),    # diadinoxanthin (diatoms, haptophytes, dinoflagellates),
                                                              # violaxanthin (brown algae, eustigmatophytes)
             "red": ("Zea", "Lut", "bb.Car"),
             "crypto": ("Allo", "bb.Car")}
# Chl a maxima in methanol (Soret, Qy; Lichtenthaler 1987) for moving the methanol Chl d / f spectra with the
# calibrated Chl a in vivo shift (calibrated from diethyl ether)
CHLA_METHANOL = (432.0, 665.2)
# B-phycoerythrin (Glazer & Hixson 1977): bands (centre, FWHM, relative height); the 565 nm height is solved so that
# A563/A545 = 2.33/2.41; the 498 nm shoulder height and the widths are assumptions (wider than in the purified protein:
# in cells the 545 / 563 nm maxima merge into one broad band; the Porphyridium check favours even wider bands, which
# changes the fitted amounts by < 3 %, but one culture is not a calibration)
BPE_BANDS = ((498.0, 30.0, 0.30), (545.0, 28.0, 1.0), (565.0, 26.0, None))
BPE_EPS = (2.41e6, 2.33e6, 240000.0)          # M^-1 cm^-1 at 545 and 563 nm, g/mol
CRPE_BANDS = ((545.0, 30.0, 1.0), (566.0, 22.0, 0.55))

SOURCES = {
    "Chlc": ("Chl c (approximate): equal-mass Chl c1 + Chl c2 Gauss-peak spectra in acetone (Thrane et al. 2015 PLoS ONE, "
             "doi:10.1371/journal.pone.0137645, CC BY 4.0; 318 / 374 L g^-1 cm^-1 at 443 / 444 nm); in vivo Soret +16 nm, "
             "Q +6 nm to the in vivo maxima 460 / 636 nm (Bidigare et al. 1990, doi:10.1117/12.21451), Chl a broadening."),
    "Fuco": ("Fucoxanthin (approximate; with haptophytes also 19'-acyloxyfucoxanthins): Gauss-peak spectrum in acetone "
             "(Thrane et al. 2015, CC BY 4.0; 166 L g^-1 cm^-1 at 443 nm), shifted +40 nm and broadened (sigma 15 nm) to the "
             "in vivo band of protein-bound photosynthetic carotenoids (plateau 490-510 nm; Bidigare et al. 1990)."),
    "Perid": ("Peridinin (approximate): Gauss-peak spectrum in ethanol (Thrane et al. 2015, CC BY 4.0; 135 L g^-1 cm^-1 at "
              "475 nm), shifted +20 nm and broadened (sigma 12 nm) to the in vivo band of the peridinin-Chl a protein "
              "(Bidigare et al. 1990)."),
    "Car_chromista": ("Carotenoid pool (approximate): equal-mass diadinoxanthin, violaxanthin, beta-carotene Gauss-peak "
                      "spectra (Thrane et al. 2015, CC BY 4.0), scaled to 0.221 (ug/mL)^-1 cm^-1 at 470 nm, cyanobacterial in "
                      "vivo transform and amplitude factor."),
    "Car_red": ("Carotenoid pool (approximate): equal-mass zeaxanthin, lutein, beta-carotene Gauss-peak spectra (Thrane et al. "
                "2015, CC BY 4.0), scaled to 0.221 (ug/mL)^-1 cm^-1 at 470 nm, cyanobacterial in vivo transform and amplitude factor."),
    "Car_crypto": ("Carotenoid pool (approximate): equal-mass alloxanthin, beta-carotene Gauss-peak spectra (Thrane et al. 2015, "
                   "CC BY 4.0), scaled to 0.221 (ug/mL)^-1 cm^-1 at 470 nm, cyanobacterial in vivo transform and amplitude factor."),
    "PE_red": ("Phycoerythrin, B-PE type (approximate): Gaussian bands at 498 (shoulder), 545 and 565 nm reproducing the "
               "B-phycoerythrin maxima of Porphyridium (Glazer & Hixson 1977, J Biol Chem 252:32-42): 2.41e6 / 2.33e6 M^-1 cm^-1 "
               "at 545 / 563 nm, 240 kDa (10.0 L g^-1 cm^-1 at 545 nm). R-phycoerythrin of red macroalgae absorbs more at "
               "498 nm (not modelled). Band widths assumed; not calibrated on cells."),
    "PE_crypto": ("Phycoerythrin 545 of cryptophytes (approximate): Gaussian bands at 545 nm and the 566 nm shoulder; no "
                  "extinction coefficient found, the B-phycoerythrin mass coefficient (10.0 L g^-1 cm^-1 at 545 nm, Glazer & "
                  "Hixson 1977) is assumed. Band widths assumed; not calibrated on cells."),
    "Chld": ("Chl d (approximate): PhotochemCAD spectrum in methanol (NCHL024, Li 2012; Taniguchi & Lindsey 2021, "
             "doi:10.1111/php.13319), 63.68e3 M^-1 cm^-1 at 697 nm (Li et al. 2012, doi:10.1016/j.bbabio.2012.02.026; "
             "71.1 L g^-1 cm^-1); in vivo with the calibrated Chl a shift relative to methanol (Qy ~711 nm), broadening and "
             "Soret flattening."),
    "Chlf": ("Chl f (approximate): PhotochemCAD spectrum in methanol (NCHL033, Kobayashi 2013; Taniguchi & Lindsey 2021, "
             "doi:10.1111/php.13319), 71.11e3 M^-1 cm^-1 at 707 nm (Li et al. 2012, doi:10.1016/j.bbabio.2012.02.026; "
             "78.4 L g^-1 cm^-1); in vivo with the calibrated Chl a shift relative to methanol (Qy ~722 nm), broadening and "
             "Soret flattening."),
}
ASSUMED = " (in vivo shape calibrated on Synechocystis, assumed here)"
LIBRARY_DESCRIPTIONS = {
    "chromista": ("Approximate mass-specific in vivo reference spectra for algae with Chl c (diatoms, brown algae, haptophytes, "
                  "dinoflagellates) and eustigmatophytes, (ug/mL)^-1 cm^-1: Chl a as calibrated on Synechocystis; Chl c, "
                  "fucoxanthin, peridinin and a carotenoid pool from Thrane et al. 2015 Gauss-peak spectra moved to their "
                  "literature in vivo positions. Not calibrated on algal cells; checked against Clementson & Wojtasiewicz 2019."),
    "red": ("Approximate mass-specific in vivo reference spectra for red algae, (ug/mL)^-1 cm^-1: Chl a, phycocyanin and "
            "allophycocyanin as calibrated on Synechocystis, a B-phycoerythrin band model and a zeaxanthin/lutein/beta-carotene "
            "pool. Not calibrated on red algal cells."),
    "crypto": ("Approximate mass-specific in vivo reference spectra for cryptophytes, (ug/mL)^-1 cm^-1: Chl a as calibrated on "
               "Synechocystis, Chl c, an alloxanthin/beta-carotene pool and a phycoerythrin 545 band model. Not calibrated on cells."),
    "farred": ("Approximate mass-specific in vivo reference spectra for cyanobacteria with Chl d (Acaryochloris) or Chl f "
               "(far-red light photoacclimation), (ug/mL)^-1 cm^-1: Chl a, carotenoids, PC, APC as calibrated on Synechocystis, "
               "Chl d and Chl f from PhotochemCAD methanol spectra with the Chl a in vivo shift. Not calibrated on cells."),
}


def _g(wl, c, fwhm):
    return np.exp(-0.5 * ((np.asarray(wl, float) - c) / (fwhm / K_FWHM)) ** 2)


def _gps(key):
    """Thrane 2015 pigment, (ug/mL)^-1 cm^-1 on FINE (its specific absorption at its reference wavelength)."""
    d = invivo.gps_data()["pigments"][key]
    y = invivo.gps(key, FINE)
    sa = d["specific_absorption"]
    return y / float(np.interp(sa["nm"], FINE, y)) * sa["L_g_cm"] / 1000.0


def _params():
    syn = get_library("synechocystis")
    return syn.select("Chl")["transform"], float(syn.select("Car").get("amplitude_factor", 1.0))


# ---------------------------------------------------------------------------------------- in vitro
def chl_c_invitro():
    tot = sum(CHLC_WEIGHTS.values())
    return sum(w / tot * _gps(k) for k, w in CHLC_WEIGHTS.items())


_fr_cache = None


def far_red_invitro(key: str) -> np.ndarray:
    """Chl d / Chl f in methanol on FINE, (ug/mL)^-1 cm^-1. Beyond the tabulated end the Qy tail decays
    exponentially with the slope of its last 10 nm (as the PhotochemCAD Chl a in ``invivo``)."""
    global _fr_cache
    if _fr_cache is None:
        _fr_cache = json.loads((DATA_DIR / "chld_chlf_photochemcad.json").read_text(encoding="utf-8"))
    d = _fr_cache["pigments"][key]
    w, y = np.asarray(d["wavelength"], float), np.asarray(d["absorbance"], float)
    last = float(w.max())
    y10, ylast = float(np.interp(last - 10, w, y)), float(np.interp(last, w, y))
    tau = 10.0 / math.log(y10 / ylast) if y10 > ylast > 0 else 10.0
    out = np.interp(FINE, w, y)
    out[FINE > last] = ylast * np.exp(-(FINE[FINE > last] - last) / tau)
    out[FINE < w.min()] = 0.0
    me = d["molar_extinction"]
    return out / float(np.interp(me["nm"], FINE, out)) * me["M_cm"] / d["molar_mass_g_mol"] / 1000.0


def _band_model(bands, at, value):
    shape = sum(h * _g(FINE, c, f) for c, f, h in bands)
    return shape / float(np.interp(at, FINE, shape)) * value


def bpe_invitro():
    """B-phycoerythrin, (ug/mL)^-1 cm^-1: 565 nm band height solved for A563/A545 = eps563/eps545."""
    from scipy.optimize import brentq
    (c1, f1, h1), (c2, f2, h2), (c3, f3, _) = BPE_BANDS
    e545, e563, mw = BPE_EPS
    def bands(h3):
        return ((c1, f1, h1), (c2, f2, h2), (c3, f3, h3))
    def ratio(h3):
        y = sum(h * _g(np.array([545.0, 563.0]), c, f) for c, f, h in bands(h3))
        return y[1] / y[0] - e563 / e545
    h3 = brentq(ratio, 0.05, 3.0)
    return _band_model(bands(h3), 545.0, e545 / mw / 1000.0)


def crpe_invitro():
    """Cryptophyte phycoerythrin 545 (approximate), (ug/mL)^-1 cm^-1, B-PE mass coefficient at 545 nm."""
    return _band_model(CRPE_BANDS, 545.0, BPE_EPS[0] / BPE_EPS[2] / 1000.0)


def car_pool(keys, params, car_amp):
    w = {k: 1.0 for k in keys}
    mix = invivo.car_pool_invitro(FINE, w)
    return car_amp * invivo.transform(mix, params["car_shift"], None, params["car_sigma"])


# ---------------------------------------------------------------------------------------- in vivo
def far_red_shift(params) -> tuple:
    """(Soret, Qy) shift of a methanol spectrum: the calibrated Chl a shift (from diethyl ether) minus the Chl a
    solvent difference methanol - diethyl ether (maxima of the PhotochemCAD ether spectrum)."""
    ether = invivo.chl_a_shape()
    soret_e = float(FINE[(FINE >= 400) & (FINE <= 460)][np.argmax(ether[(FINE >= 400) & (FINE <= 460)])])
    qy_e = float(FINE[(FINE >= 640) & (FINE <= 700)][np.argmax(ether[(FINE >= 640) & (FINE <= 700)])])
    return (params["chl_shift_soret"] - (CHLA_METHANOL[0] - soret_e), params["chl_shift_qy"] - (CHLA_METHANOL[1] - qy_e))


def algae_invivo(params=None, car_amp=None) -> dict:
    """{name: in vivo spectrum on TABLE}: Chlc, Fuco, Perid, Chld, Chlf, PE_red, PE_crypto, Car_<pool>."""
    if params is None or car_amp is None:
        p0, a0 = _params()
        params, car_amp = params or p0, a0 if car_amp is None else car_amp
    p = {**invivo.PARAM_START, **params}
    sr, sq = far_red_shift(p)
    out = {
        "Chlc": invivo.transform(chl_c_invitro(), CHLC_SHIFT[0], CHLC_SHIFT[1], p["chl_sigma"]),
        "Fuco": invivo.transform(_gps("Fuco"), FUCO_SHIFT, None, FUCO_SIGMA),
        "Perid": invivo.transform(_gps("Peri"), PERID_SHIFT, None, PERID_SIGMA),
        "Chld": invivo.scale_region(invivo.transform(far_red_invitro("Chld"), sr, sq, p["chl_sigma"]), p["chl_soret_scale"]),
        "Chlf": invivo.scale_region(invivo.transform(far_red_invitro("Chlf"), sr, sq, p["chl_sigma"]), p["chl_soret_scale"]),
        "PE_red": invivo.transform(bpe_invitro(), 0.0, None, p["pbs_sigma"]),
        "PE_crypto": invivo.transform(crpe_invitro(), 0.0, None, p["pbs_sigma"]),
    }
    for name, keys in CAR_POOLS.items():
        out[f"Car_{name}"] = car_pool(keys, p, car_amp)
    return {k: np.interp(TABLE, FINE, v) for k, v in out.items()}


def _record(pig, rid, source, y, transform, template_start=None):
    rec = {"id": rid, "pigment": pig, "units": MASS_SPECIFIC, "origin": "in vivo (transformed from in vitro)",
           "calibrated": False, "method": "shift + broadening to literature in vivo maxima, integral preserved",
           "source": source, "transform": {k: (round(float(v), 3) if isinstance(v, (int, float)) else v)
                                            for k, v in transform.items()},
           "wavelength": TABLE.tolist(), "absorbance": [float(f"{x:.6g}") for x in y]}
    if template_start:
        rec["template_start"] = list(template_start)
    return rec


def _copy(rec, rid):
    out = {k: v for k, v in rec.items() if k not in ("id", "calibration")}
    out.update({"id": rid, "calibrated": False, "source": rec["source"] + ASSUMED})
    return out


def build_libraries(write=True) -> dict:
    """The four approximate libraries (see module doc). Deterministic."""
    params, car_amp = _params()
    iv = algae_invivo(params, car_amp)
    syn = get_library("synechocystis")
    base = {p: syn.select(p) for p in ("Chl", "Car", "PC", "APC")}
    car_t = {"car_shift": params["car_shift"], "car_sigma": params["car_sigma"], "amplitude_factor": car_amp}
    chl_t = {"chl_sigma": params["chl_sigma"], "chl_soret_scale": params["chl_soret_scale"]}
    sr, sq = far_red_shift({**invivo.PARAM_START, **params})
    libs = {}
    lib = ReferenceLibrary(version=VERSION, description=LIBRARY_DESCRIPTIONS["chromista"])
    lib.add(_copy(base["Chl"], "chl_invivo_chromista"))
    lib.add(_record("Chlc", "chlc_invivo", SOURCES["Chlc"], iv["Chlc"],
                    {"shift_soret": CHLC_SHIFT[0], "shift_q": CHLC_SHIFT[1], "chl_sigma": params["chl_sigma"]},
                    (410, 440, 455, 470, 490, 540, 585, 610, 640, 665)))
    lib.add(_record("Car", "car_invivo_chromista", SOURCES["Car_chromista"], iv["Car_chromista"], car_t))
    lib.add(_record("Fuco", "fuco_invivo", SOURCES["Fuco"], iv["Fuco"], {"shift": FUCO_SHIFT, "sigma": FUCO_SIGMA},
                    (405, 440, 465, 490, 515, 540, 565)))
    lib.add(_record("Perid", "perid_invivo", SOURCES["Perid"], iv["Perid"], {"shift": PERID_SHIFT, "sigma": PERID_SIGMA},
                    (400, 440, 470, 495, 520, 545, 570)))
    libs["chromista"] = lib
    lib = ReferenceLibrary(version=VERSION, description=LIBRARY_DESCRIPTIONS["red"])
    lib.add(_copy(base["Chl"], "chl_invivo_red"))
    lib.add(_record("Car", "car_invivo_red", SOURCES["Car_red"], iv["Car_red"], car_t))
    lib.add(_record("PE", "pe_invivo_red", SOURCES["PE_red"], iv["PE_red"], {"pbs_sigma": params["pbs_sigma"]},
                    (498, 545, 565)))
    lib.add(_copy(base["PC"], "pc_invivo_red"))
    lib.add(_copy(base["APC"], "apc_invivo_red"))
    libs["red"] = lib
    lib = ReferenceLibrary(version=VERSION, description=LIBRARY_DESCRIPTIONS["crypto"])
    lib.add(_copy(base["Chl"], "chl_invivo_crypto"))
    lib.add(_record("Chlc", "chlc_invivo_crypto", SOURCES["Chlc"], iv["Chlc"],
                    {"shift_soret": CHLC_SHIFT[0], "shift_q": CHLC_SHIFT[1], "chl_sigma": params["chl_sigma"]},
                    (410, 440, 455, 470, 490, 540, 585, 610, 640, 665)))
    lib.add(_record("Car", "car_invivo_crypto", SOURCES["Car_crypto"], iv["Car_crypto"], car_t))
    lib.add(_record("PE", "pe_invivo_crypto", SOURCES["PE_crypto"], iv["PE_crypto"], {"pbs_sigma": params["pbs_sigma"]},
                    (545, 566)))
    libs["crypto"] = lib
    lib = ReferenceLibrary(version=VERSION, description=LIBRARY_DESCRIPTIONS["farred"])
    lib.add(_copy(base["Chl"], "chl_invivo_farred"))
    fr_t = {"shift_soret": sr, "shift_qy": sq, **chl_t}
    lib.add(_record("Chld", "chld_invivo", SOURCES["Chld"], iv["Chld"], fr_t,
                    (380, 400, 415, 440, 470, 600, 640, 670, 695, 712, 735)))
    lib.add(_record("Chlf", "chlf_invivo", SOURCES["Chlf"], iv["Chlf"], fr_t,
                    (385, 405, 420, 445, 475, 600, 645, 680, 705, 723, 745)))
    lib.add(_copy(base["Car"], "car_invivo_farred"))
    lib.add(_copy(base["PC"], "pc_invivo_farred"))
    lib.add(_copy(base["APC"], "apc_invivo_farred"))
    libs["farred"] = lib
    if write:
        for name, lib in libs.items():
            LIBRARIES[name].write_text(lib.to_json(), encoding="utf-8")
    return {k: v.pigments() for k, v in libs.items()}


# ---------------------------------------------------------------------------------------- Clementson & Wojtasiewicz 2019b
CW_CLASS_PIGMENTATION = {"Chlorophyceae": "green", "Prasinophyceae": "green", "Prymnesiaphyceae": "hapto",
                         "Rhodophyceae": "red", "Bacillariophyceae": "diatom", "Dinophyceae": "dino",
                         "Cyanophyceae": "pbs_pe", "Eustigmataceae": "eustig"}
CW_SOURCE = ("Clementson LA, Wojtasiewicz B (2019) Dataset on the in vivo absorption characteristics and pigment composition "
             "of various phytoplankton species. Data in Brief 25: 104020, doi:10.1016/j.dib.2019.104020. CC BY 4.0. "
             "Files mmc1.xlsx (particulate absorption, beta-corrected filter pad, m^-1, no null-point correction), "
             "mmc2.xlsx (phytoplankton absorption, experiment 2), mmc3.xlsx (HPLC pigments, ug/L), "
             "https://ars.els-cdn.com/content/image/1-s2.0-S2352340919303737-mmc{1,2,3}.xlsx")
CW_GRID = np.arange(400.0, 800.01, 1.0)


def import_cw2019b(mmc1, mmc2, mmc3, write=True) -> dict:
    """Convert the published Excel files into data/validation_cw2019b.json (1 nm grid, linear interpolation of the
    published 0.85 / 1.33 nm grid; values as published, natural-log absorption coefficients in m^-1)."""
    import openpyxl
    rows = list(openpyxl.load_workbook(mmc1, read_only=True, data_only=True).worksheets[0].iter_rows(values_only=True))
    aph_rows = list(openpyxl.load_workbook(mmc2, read_only=True, data_only=True).worksheets[0].iter_rows(values_only=True))
    prow = list(openpyxl.load_workbook(mmc3, read_only=True, data_only=True).worksheets[0].iter_rows(values_only=True))
    hdr = [h for h in prow[1][4:] if h]
    pig_rows = [r for r in prow[3:] if r[0]]
    def spectrum(rows_, wcol, c, first):
        wl = np.array([r[wcol] for r in rows_[first:] if r[wcol] is not None], float)
        y = np.array([rows_[first + i][c] for i in range(len(wl))], float)
        o = np.argsort(wl)
        return [float(f"{v:.6g}") for v in np.interp(CW_GRID, wl[o], y[o])]
    strains, k = [], 0
    for exp, (wcol, cols) in enumerate([(0, range(1, 6)), (7, range(8, 14)), (15, range(16, 27))], start=1):
        for c in cols:
            cls = str(rows[4][c]).strip().split(" ")[0]
            pr = pig_rows[k]
            rec = {"name": str(pr[0]).strip(), "code": str(rows[3][c]).strip(), "class": cls, "experiment": exp,
                   "pigmentation": CW_CLASS_PIGMENTATION[cls], "chl_a_mg_m3": float(rows[5][c]),
                   "hplc_ug_L": {h: float(v or 0.0) for h, v in zip(hdr, pr[4:4 + len(hdr)])},
                   "a_p": spectrum(rows, wcol, c, 8)}
            if exp == 2:
                rec["a_ph"] = spectrum(aph_rows, 0, c - 7, 7)
            strains.append(rec)
            k += 1
    out = {"source": CW_SOURCE, "license": "CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/)",
           "units": {"a_p": "m^-1 (natural log; particulate absorption, beta-corrected, no null-point correction)",
                     "a_ph": "m^-1 (phytoplankton absorption; experiment 2 only)", "hplc_ug_L": "ug/L"},
           "wavelength": CW_GRID.tolist(), "strains": strains}
    if write:
        CW_PATH.write_text(json.dumps(out, indent=1), encoding="utf-8")
    return out


def cw_markers(h: dict) -> dict:
    """HPLC amounts (ug/L) matching the model pigments. Fuco = fucoxanthin + 19'-hexanoyloxy-, 19'-butanoyloxy-,
    4-keto-19'-hexanoyloxyfucoxanthin; Car = all other carotenoids."""
    car = sum(h.get(k, 0.0) for k in ("Neo", "Viola", "Astax", "Diadinochrome", "Dino", "Diadino", "Antherax", "Diato",
                                       "Myxo", "Zea", "Lut", "Canthax", "carotene mix"))
    return {"Chl": h["Tot. MV Chl a"], "Chlb": h["Chl b"], "Chlc": h["Chl c1"] + h["Chl c2"] + h["Chl c3"],
            "Fuco": h["Fuco"] + h["Hex-fuco"] + h["But-fuco"] + h["4-keto-Hex"], "Perid": h["Perid"], "Car": car}


# validation protocol: filter-pad spectra measured in an integrating sphere carry little scattering, so no scattering
# curve is fitted (a fitted power law trades off against the blue pigment bands: exponent at its bound)
CW_PROTOCOL = {"range": (450.0, 750.0), "null_point": 750.0, "baseline": "none", "spectrum": "a_p"}


def validate_cw2019b(write=True, methods=("nnls", "gaussian")) -> dict:
    """Fit every culture with the library and pigmentation of its class; compare with HPLC:
    Chl a (absolute, ug/L) and pigment / Chl a ratios. Returns the report (also written to CW_REPORT_PATH)."""
    from .pigments import PIGMENTATION, PIGMENTATION_LIBRARIES
    from .pipeline import analyze
    d = json.loads(CW_PATH.read_text(encoding="utf-8"))
    wl = np.asarray(d["wavelength"], float)
    rows = []
    for s in d["strains"]:
        a = np.asarray(s[CW_PROTOCOL["spectrum"]], float)
        a = a - float(np.interp(CW_PROTOCOL["null_point"], wl, a))
        A = a / (math.log(10) * 100.0)           # natural-log m^-1 -> decadic absorbance per cm
        pigm = s["pigmentation"]
        lib = PIGMENTATION_LIBRARIES[pigm][0]
        res = analyze({"spectra": {"wavelength": wl, "samples": {"s": A}}, "library": lib, "pigmentation": pigm,
                       "uncertainty": {"n": 0}, "interpret": False,
                       "deconvolution": {"method": list(methods), "range": list(CW_PROTOCOL["range"]),
                                         "baseline": CW_PROTOCOL["baseline"], "gaussian": {"band_mode": "shapes"}}})
        hp = cw_markers(s["hplc_ug_L"])
        row = {"name": s["name"], "code": s["code"], "class": s["class"], "pigmentation": pigm, "library": lib,
               "hplc": {p: round(v, 4) for p, v in hp.items() if p in PIGMENTATION[pigm]}, "methods": {}}
        for m in methods:
            f = res["deconvolution"]["s"][m]
            conc = {p: f["pigments"][p]["conc"] * 1000.0 for p in PIGMENTATION[pigm] if "conc" in f["pigments"][p]}
            row["methods"][m] = {"r2": round(f["fit"]["r2"], 5), "conc_ug_L": {p: round(v, 4) for p, v in conc.items()}}
        rows.append(row)
    summary = {}
    for m in methods:
        acc = {}
        for r in rows:
            c, h = r["methods"][m]["conc_ug_L"], r["hplc"]
            if h.get("Chl", 0) > 0 and "Chl" in c:
                acc.setdefault((r["pigmentation"], "Chl a (ug/L)"), []).append((c["Chl"], h["Chl"]))
                for p in ("Chlb", "Chlc", "Fuco", "Perid", "Car"):
                    if p in c and p in h and h[p] > 0 and c["Chl"] > 0:
                        acc.setdefault((r["pigmentation"], f"{p}/Chl a"), []).append((c[p] / c["Chl"], h[p] / h["Chl"]))
        summary[m] = {f"{g}|{q}": _stats(v) for (g, q), v in sorted(acc.items())}
    report = {"source": CW_SOURCE, "protocol": {k: (list(v) if isinstance(v, tuple) else v) for k, v in CW_PROTOCOL.items()},
              "basis": "independent: the in vivo spectra were not fitted to these data", "summary": summary, "strains": rows}
    if write:
        CW_REPORT_PATH.write_text(json.dumps(report, indent=1), encoding="utf-8")
    return report


def _stats(pairs):
    a = np.asarray(pairs, float)
    pred, obs = a[:, 0], a[:, 1]
    lr = np.log(np.maximum(pred, 1e-6 * obs) / obs)
    out = {"n": int(len(a)), "median_pred_over_obs": round(float(np.exp(np.median(lr))), 3),
           "median_abs_log_error": round(float(np.median(np.abs(lr))), 3)}
    if len(a) >= 3 and np.std(pred) > 0 and np.std(obs) > 0:
        out["pearson_r"] = round(float(np.corrcoef(pred, obs)[0, 1]), 3)
    return out


# marker pigment per algal group for the calibration plot (the pigment that identifies the group)
CW_MARKER = {"dino": "Perid", "diatom": "Fuco", "hapto": "Fuco", "green": "Chlb"}


def cw2019b_points(method: str = "nnls") -> dict:
    """Per-culture points of the shipped report for the page's calibration plots: tool vs HPLC Chl a (ug/L)
    and marker pigment / Chl a. Pooled statistics with the report's own ``_stats``."""
    if not CW_REPORT_PATH.is_file():
        return {}
    rep = json.loads(CW_REPORT_PATH.read_text(encoding="utf-8"))
    pts = []
    for r in rep["strains"]:
        c, h = r["methods"][method]["conc_ug_L"], r["hplc"]
        mk = CW_MARKER.get(r["pigmentation"])
        ok = lambda x: isinstance(x, (int, float)) and x > 0      # noqa: E731
        pt = {"name": r["name"], "class": r["class"], "pigmentation": r["pigmentation"], "r2": r["methods"][method]["r2"],
              "chl": [c.get("Chl"), h.get("Chl")] if ok(c.get("Chl")) and ok(h.get("Chl")) else None}
        if mk and pt["chl"] and mk in c and ok(h.get(mk)):
            pt["marker"] = mk
            pt["marker_ratio"] = [round(c[mk] / c["Chl"], 5), round(h[mk] / h["Chl"], 5)]
        pts.append(pt)
    chl = [p["chl"] for p in pts if p["chl"]]
    mkr = [p["marker_ratio"] for p in pts if p.get("marker_ratio")]
    return {"source": rep["source"], "protocol": rep["protocol"], "basis": rep["basis"], "method": method,
            "points": pts, "stats": {"chl": _stats(chl) if chl else None, "marker_ratio": _stats(mkr) if mkr else None}}


def validation_note(pigmentation: str, method: str = "nnls") -> dict:
    """{quantity: stats} of the shipped report for one pigmentation (empty if none)."""
    if not CW_REPORT_PATH.is_file():
        return {}
    rep = json.loads(CW_REPORT_PATH.read_text(encoding="utf-8"))
    return {k.split("|", 1)[1]: v for k, v in rep["summary"].get(method, {}).items() if k.split("|", 1)[0] == pigmentation}
