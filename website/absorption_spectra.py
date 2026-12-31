"""Absorption Spectra & Pigments tool.

Whole-cell spectra -> pigment concentrations / ratios (cyanospectra NNLS + Gaussian deconvolution);
extracts in organic solvents and PBS extracts -> Chl a, carotenoids, PC, APC (fixed-wavelength equations, ``extracts``);
validation of whole-cell fits against extracts.

Privacy: uploads are parsed in memory and never written to disk; nothing is stored.
All endpoints are stateless. CSRF tokens come from the fetch wrapper in base.html.
"""
from __future__ import annotations

import io
import json
import logging
import math
import os
import re

import numpy as np
from flask import Blueprint, jsonify, redirect, render_template, request, send_file, url_for
from markupsafe import Markup

from . import limiter
from . import cyanospectra as cs

from .cyanospectra import extracts
from .cyanospectra.uncertainty import fisher_ci

absorption_bp = Blueprint("absorption_spectra", __name__)

# --------------------------------------------------------------------------- limits & whitelists
ALLOWED_EXT = {".xlsx", ".xls", ".xlsm", ".csv", ".txt", ".tsv", ".dat", ".asc", ".spc"}
MAX_FILES = 100            # one file per sample (Shimadzu .spc / text); the 100 MB request cap still applies
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 5_000_000
MAX_SAMPLES = 200
MAX_POINTS = 3000
MAX_UNC_N = 50
MAX_UNC_WORK = 3000          # samples x draws per request
MODES = ("whole", "chl_car", "pbs")
LIBRARIES = ("synechocystis", "parametric", "green", "chromista", "red", "crypto", "farred")
METHODS = ("gaussian", "nnls")   # "both" removed 2026-12-25 (developer): it ran the same as "nnls"
# what each choice runs (first = the method shown by default). The reference-spectra fit (NNLS) is the
# default (developer decision 2026-12-24: "offered as the default method of spectra fitting"); it is
# the method the library was calibrated and cross-validated with. The other method always runs
# alongside as the cross-check (METHOD_DISAGREEMENT).
METHOD_RUNS = {"nnls": ["nnls", "gaussian"], "gaussian": ["gaussian", "nnls"]}
# organism pigmentation (as the 77 K tool's Chl / Chl+PC / Chl+PC+PE switch): pigments.PIGMENTATION
PIGMENTATIONS = tuple(cs.pigments.PIGMENTATION)
# Gaussian band model: 'shapes' = each pigment is its reference spectrum as tied Gaussians (amplitude,
# shift, width factor per pigment); 'free' = independent generic bands (the band editor)
BAND_MODES = ("shapes", "free")
# libraries usable with each pigmentation (the first is the fallback)
PIGMENTATION_LIBRARIES = cs.pigments.PIGMENTATION_LIBRARIES
LIBRARY_LABELS = {"synechocystis": "Reference spectra (Synechocystis, calibrated on extracts)",
                  "green": "Reference spectra (green algae / plants, approximate)",
                  "chromista": "Reference spectra (algae with Chl c, approximate)",
                  "red": "Reference spectra (red algae, approximate)",
                  "crypto": "Reference spectra (cryptophytes, approximate)",
                  "farred": "Reference spectra (cyanobacteria with Chl d / Chl f, approximate)",
                  "parametric": "Generic bands (nominal positions, relative areas only)"}
# the Reference spectra select (order = display order) and the short name used in summaries
LIBRARY_OPTIONS = (("synechocystis", "Cyanobacteria: Synechocystis PCC 6803 (\u00b5g mL\u207b\u00b9)", "Synechocystis PCC 6803"),
                   ("farred", "Cyanobacteria with Chl d / Chl f (\u00b5g mL\u207b\u00b9, approximate)", "Chl d / Chl f cyanobacteria (approximate)"),
                   ("red", "Red algae (\u00b5g mL\u207b\u00b9, approximate)", "red algae (approximate)"),
                   ("crypto", "Cryptophytes (\u00b5g mL\u207b\u00b9, approximate)", "cryptophytes (approximate)"),
                   ("chromista", "Algae with Chl c (\u00b5g mL\u207b\u00b9, approximate)", "algae with Chl c (approximate)"),
                   ("green", "Green algae / plants (\u00b5g mL\u207b\u00b9, approximate)", "green algae / plants (approximate)"),
                   ("parametric", "Generic bands (relative areas only)", "Generic bands"))
# "Try with example data": one workbook, the same exponential-phase cultures measured three ways, one sheet
# per method (built by cyanospectra.examples). Each button uploads it with its method; the server reads the
# sheet named for the method (parsing.pick_sheet), as it does for any user workbook laid out the same way.
EXAMPLE_FILE = "files/examples/absorption/" + cs.examples.FILENAME


def example_files() -> dict:
    """{'file': static path, 'sheets': {mode: sheet name}} for the example buttons and the download link."""
    return {"file": EXAMPLE_FILE, "sheets": dict(cs.examples.SHEETS)}


# --------------------------------------------------------------------------- cited literature
# One registry for the in-text citations and the References list of the page (template, script and library notes), so
# they cannot differ. In the text a citation is "Authors year", linked to the DOI (``cite``); the full reference is in
# part 6 of "Method, accuracy and interpretation". Bibliographic data: Crossref.
CYANOSPECTRA_URL = "https://github.com/teridan28/AI-agents/tree/main"
# key: (short citation, authors, title (HTML), source (HTML), DOI, note)
_REFS = {
    "bennett1973": ("Bennett & Bogorad 1973", "Bennett A, Bogorad L (1973)",
                    "Complementary chromatic adaptation in a filamentous blue-green alga", "<em>J Cell Biol</em> 58(2): 419–435",
                    "10.1083/jcb.58.2.419", ""),
    "bidigare1990": ("Bidigare et al. 1990", "Bidigare RR, Ondrusek ME, Morrow JH, Kiefer DA (1990)",
                     "In-vivo absorption properties of algal pigments", "<em>Proc SPIE</em> 1302: 290", "10.1117/12.21451", ""),
    "chazaux2022": ("Chazaux et al. 2022", "Chazaux M, Schiphorst C, Lazzari G, Caffarri S (2022)",
                    "Precise estimation of chlorophyll <em>a</em>, <em>b</em> and carotenoid content by deconvolution of the "
                    "absorption spectrum and new simultaneous equations for Chl determination",
                    "<em>Plant J</em> 109(6): 1630–1648", "10.1111/tpj.15643", ""),
    "clementson2019": ("Clementson & Wojtasiewicz 2019", "Clementson LA, Wojtasiewicz B (2019)",
                       "Dataset on the in vivo absorption characteristics and pigment composition of various phytoplankton species",
                       "<em>Data in Brief</em> 25: 104020", "10.1016/j.dib.2019.104020", "Data used here under CC BY 4.0."),
    "dixon2005": ("Dixon et al. 2005", "Dixon JM, Taniguchi M, Lindsey JS (2005)",
                  "PhotochemCAD 2: a refined program with accompanying spectral databases for photochemical calculations",
                  "<em>Photochem Photobiol</em> 81(1): 212–213", "10.1111/j.1751-1097.2005.tb01544.x", ""),
    "duysens1956": ("Duysens 1956", "Duysens LNM (1956)",
                    "The flattering of the absorption spectrum of suspensions, as compared to that of solutions",
                    "<em>Biochim Biophys Acta</em> 19: 1–12", "10.1016/0006-3002(56)90380-8", ""),
    "fuente2021": ("Fuente et al. 2021", "Fuente D, Lazar D, Oliver-Villanueva JV, Urchueguía JF (2021)",
                   "Reconstruction of the absorption spectrum of <em>Synechocystis</em> sp. PCC 6803 optical mutants from the "
                   "in vivo signature of individual pigments", "<em>Photosynth Res</em> 147(1): 75–90",
                   "10.1007/s11120-020-00799-8", ""),
    "glazer1977": ("Glazer & Hixson 1977", "Glazer AN, Hixson CS (1977)",
                   "Subunit structure and chromophore composition of rhodophytan phycoerythrins. <em>Porphyridium cruentum</em> "
                   "B-phycoerythrin and b-phycoerythrin", "<em>J Biol Chem</em> 252(1): 32–42",
                   "10.1016/s0021-9258(17)32794-1", ""),
    "kandilian2013": ("Kandilian et al. 2013", "Kandilian R, Lee E, Pilon L (2013)",
                      "Radiation and optical properties of <em>Nannochloropsis oculata</em> grown under different irradiances and spectra",
                      "<em>Bioresour Technol</em> 137: 63–73", "10.1016/j.biortech.2013.03.058", ""),
    "kupper2000": ("Küpper et al. 2000", "Küpper H, Spiller M, Küpper FC (2000)",
                   "Photometric method for the quantification of chlorophylls and their derivatives in complex mixtures: "
                   "fitting with Gauss-peak spectra", "<em>Anal Biochem</em> 286(2): 247–256", "10.1006/abio.2000.4794", ""),
    "kupper2007": ("Küpper et al. 2007", "Küpper H, Seibert S, Parameswaran A (2007)",
                   "Fast, sensitive, and inexpensive alternative to analytical pigment HPLC: quantification of chlorophylls and "
                   "carotenoids in crude extracts by fitting with Gauss peak spectra", "<em>Anal Chem</em> 79(20): 7611–7627",
                   "10.1021/ac070236m", ""),
    "kupper2009": ("Küpper et al. 2009", "Küpper H, Andresen E, Wiegert S, Šimek M, Leitenmaier B, Šetlík I (2009)",
                   "Reversible coupling of individual phycobiliprotein isoforms during state transitions in the cyanobacterium "
                   "<em>Trichodesmium</em> analysed by single-cell fluorescence kinetic measurements",
                   "<em>Biochim Biophys Acta Bioenerg</em> 1787(3): 155–167", "10.1016/j.bbabio.2009.01.001", ""),
    "lauceri2018": ("Lauceri et al. 2018", "Lauceri R, Bresciani M, Lami A, Morabito G (2018)",
                    "Chlorophyll <em>a</em> interference in phycocyanin and allophycocyanin spectrophotometric quantification",
                    "<em>J Limnol</em> 77(1): 169–177", "10.4081/jlimnol.2017.1691", ""),
    "li2012": ("Li et al. 2012", "Li Y, Scales N, Blankenship RE, Willows RD, Chen M (2012)",
               "Extinction coefficient for red-shifted chlorophylls: chlorophyll <em>d</em> and chlorophyll <em>f</em>",
               "<em>Biochim Biophys Acta Bioenerg</em> 1817(8): 1292–1298", "10.1016/j.bbabio.2012.02.026", ""),
    "lichtenthaler1987": ("Lichtenthaler 1987", "Lichtenthaler HK (1987)",
                          "Chlorophylls and carotenoids: pigments of photosynthetic biomembranes",
                          "<em>Methods Enzymol</em> 148: 350–382", "10.1016/0076-6879(87)48036-1", ""),
    "lichtenthaler2001": ("Lichtenthaler & Buschmann 2001", "Lichtenthaler HK, Buschmann C (2001)",
                          "Chlorophylls and carotenoids: measurement and characterization by UV-VIS spectroscopy",
                          "<em>Curr Protoc Food Anal Chem</em> 1(1): F4.3.1–F4.3.8", "10.1002/0471142913.faf0403s01", ""),
    "merzlyak2000": ("Merzlyak & Naqvi 2000", "Merzlyak MN, Naqvi KR (2000)",
                     "On recording the true absorption spectrum and the scattering spectrum of a turbid sample: application to "
                     "cell suspensions of the cyanobacterium <em>Anabaena variabilis</em>",
                     "<em>J Photochem Photobiol B</em> 58(2–3): 123–129", "10.1016/s1011-1344(00)00114-7", ""),
    "morel1981": ("Morel & Bricaud 1981", "Morel A, Bricaud A (1981)",
                  "Theoretical results concerning light absorption in a discrete medium, and application to specific absorption of "
                  "phytoplankton", "<em>Deep Sea Res A</em> 28(11): 1375–1393", "10.1016/0198-0149(81)90039-X", ""),
    "naqvi2004": ("Naqvi et al. 2004", "Naqvi KR, Merzlyak MN, Melø TB (2004)",
                  "Absorption and scattering of light by suspensions of cells and subcellular particles: an analysis in terms of "
                  "Kramers-Kronig relations", "<em>Photochem Photobiol Sci</em> 3(1): 132–137", "10.1039/b304781d", ""),
    "pottier2005": ("Pottier et al. 2005", "Pottier L, Pruvost J, Deremetz J, Cornet JF, Legrand J, Dussap CG (2005)",
                    "A fully predictive model for one-dimensional light attenuation by <em>Chlamydomonas reinhardtii</em> in a torus "
                    "photobioreactor", "<em>Biotechnol Bioeng</em> 91(5): 569–582", "10.1002/bit.20475", ""),
    "richaud2001": ("Richaud et al. 2001", "Richaud C, Zabulon G, Joder A, Thomas JC (2001)",
                    "Nitrogen or sulfur starvation differentially affects phycobilisome degradation and expression of the "
                    "<em>nblA</em> gene in <em>Synechocystis</em> strain PCC 6803", "<em>J Bacteriol</em> 183(10): 2989–2994",
                    "10.1128/JB.183.10.2989-2994.2001", ""),
    "ritchie2006": ("Ritchie 2006", "Ritchie RJ (2006)",
                    "Consistent sets of spectrophotometric chlorophyll equations for acetone, methanol and ethanol solvents",
                    "<em>Photosynth Res</em> 89(1): 27–41", "10.1007/s11120-006-9065-9", ""),
    "ritchie2008": ("Ritchie 2008", "Ritchie RJ (2008)",
                    "Universal chlorophyll equations for estimating chlorophylls <em>a</em>, <em>b</em>, <em>c</em>, and <em>d</em> and "
                    "total chlorophylls in natural assemblages of photosynthetic organisms using acetone, methanol, or ethanol solvents",
                    "<em>Photosynthetica</em> 46(1): 115–126", "10.1007/s11099-008-0019-7", ""),
    "rottgers2012": ("Röttgers & Gehnke 2012", "Röttgers R, Gehnke S (2012)",
                     "Measurement of light absorption by aquatic particles: improvement of the quantitative filter technique by use of "
                     "an integrating sphere approach", "<em>Appl Opt</em> 51(9): 1336–1351", "10.1364/AO.51.001336", ""),
    "schagerl2007": ("Schagerl & Künzl 2007", "Schagerl M, Künzl G (2007)",
                     "Chlorophyll <em>a</em> extraction from freshwater algae — a reevaluation", "<em>Biologia</em> 62(3): 270–275",
                     "10.2478/s11756-007-0048-x", ""),
    "simis2012": ("Simis & Kauko 2012", "Simis SGH, Kauko HM (2012)",
                  "In vivo mass-specific absorption spectra of phycobilipigments through selective bleaching",
                  "<em>Limnol Oceanogr Methods</em> 10(4): 214–226", "10.4319/lom.2012.10.214", ""),
    "strain1963": ("Strain et al. 1963", "Strain HH, Thomas MR, Katz JJ (1963)",
                   "Spectral absorption properties of ordinary and fully deuteriated chlorophylls <em>a</em> and <em>b</em>",
                   "<em>Biochim Biophys Acta</em> 75: 306–311", "10.1016/0006-3002(63)90617-6", ""),
    "taniguchi2021": ("Taniguchi & Lindsey 2021", "Taniguchi M, Lindsey JS (2021)",
                      "Absorption and fluorescence spectral database of chlorophylls and analogues",
                      "<em>Photochem Photobiol</em> 97(1): 136–165", "10.1111/php.13319", ""),
    "solovchenko2011": ("Solovchenko et al. 2011", "Solovchenko A, Khozin-Goldberg I, Recht L, Boussiba S (2011)",
                        "Stress-induced changes in optical properties, pigment and fatty acid content of <em>Nannochloropsis</em> sp.: "
                        "implications for non-destructive assay of total fatty acids", "<em>Mar Biotechnol</em> 13: 527–535",
                        "10.1007/s10126-010-9323-x", ""),
    "thrane2015": ("Thrane et al. 2015", "Thrane JE, Kyle M, Striebel M, Haande S, Grung M, Rohrlack T, Andersen T (2015)",
                   "Spectrophotometric analysis of pigments: a critical assessment of a high-throughput method for analysis of algal "
                   "pigment mixtures by spectral deconvolution", "<em>PLoS One</em> 10(9): e0137645", "10.1371/journal.pone.0137645",
                   "Pigment spectra used here under CC BY 4.0."),
    "wellburn1994": ("Wellburn 1994", "Wellburn AR (1994)",
                     "The spectral determination of chlorophylls <em>a</em> and <em>b</em>, as well as total carotenoids, using various "
                     "solvents with spectrophotometers of different resolution", "<em>J Plant Physiol</em> 144(3): 307–313",
                     "10.1016/S0176-1617(11)81192-2", ""),
    "wojtasiewicz2016": ("Wojtasiewicz & Stoń-Egiert 2016", "Wojtasiewicz B, Stoń-Egiert J (2016)",
                         "Bio-optical characterization of selected cyanobacteria strains present in marine and freshwater ecosystems",
                         "<em>J Appl Phycol</em> 28(4): 2299–2314", "10.1007/s10811-015-0774-3", ""),
    "zavrel2015": ("Zavřel et al. 2015", "Zavřel T, Sinetova MA, Červený J (2015)",
                   "Measurement of chlorophyll <em>a</em> and carotenoids concentration in cyanobacteria",
                   "<em>Bio-protocol</em> 5(9): e1467", "10.21769/BioProtoc.1467", ""),
    "zavrel2018": ("Zavřel et al. 2018", "Zavřel T, Chmelík D, Sinetova MA, Červený J (2018)",
                   "Spectrophotometric determination of phycobiliprotein content in cyanobacterium <em>Synechocystis</em>",
                   "<em>J Vis Exp</em> 139: e58076", "10.3791/58076", ""),
    "zavrel2019": ("Zavřel et al. 2019", "Zavřel T, Faizi M, Loureiro C, Poschmann G, Stühler K, Sinetova M, Zorina A, Steuer R, "
                   "Červený J (2019)", "Quantitative insights into the cyanobacterial cell economy", "<em>eLife</em> 8: e42508",
                   "10.7554/eLife.42508", ""),
    "zavrel2021": ("Zavřel et al. 2021", "Zavřel T, Schoffman H, Lukeš M, Fedorko J, Keren N, Červený J (2021)",
                   "Monitoring fitness and productivity in cyanobacteria batch cultures", "<em>Algal Res</em> 56: 102328",
                   "10.1016/j.algal.2021.102328", ""),
    "zhang2017": ("Zhang et al. 2017", "Zhang Y, Huang J, Wang F, Blackburn GA, Zhang HK, Wang X, Wei C, Zhang K, Wei C (2017)",
                  "An extended PROSPECT: advance in the leaf optical properties model separating total chlorophylls into chlorophyll "
                  "<em>a</em> and <em>b</em>", "<em>Sci Rep</em> 7: 6429", "10.1038/s41598-017-06694-y", ""),
    "zhu2025": ("Zhu et al. 2025", "Zhu Y, Miao Q, Lyu H, Zheng Y, Liu W, Li Y, Li J, Chen F, Miao S (2025)",
                "An approach for mapping phytoplankton communities in freshwater lakes based on phytoplankton absorption features",
                "<em>Water Res</em> 282: 123665", "10.1016/j.watres.2025.123665", ""),
}


def ref_url(key: str) -> str:
    return "https://doi.org/" + _REFS[key][4]


def cite(key: str) -> Markup:
    """In-text citation: 'Authors year' linked to the DOI."""
    return Markup('<a class="abs-cite" href="{}" target="_blank" rel="noopener">{}</a>').format(ref_url(key), _REFS[key][0])


def cyanospectra_link() -> Markup:
    return Markup('<a href="{}" target="_blank" rel="noopener"><em>cyanospectra</em></a>').format(CYANOSPECTRA_URL)


def reference_list() -> list:
    """Full references in alphabetical order: [{key, authors, title, source, doi, url, note}] (title, source: HTML)."""
    out = [{"key": k, "authors": a, "title": Markup(t), "source": Markup(s), "doi": d, "url": ref_url(k), "note": n}
           for k, (_, a, t, s, d, n) in _REFS.items()]
    plain = str.maketrans("ŘřüöíČč", "RruoiCc")
    return sorted(out, key=lambda r: r["authors"].translate(plain).lower())


def references_js() -> dict:
    """{key: {short, url, doi}} for the page script."""
    return {k: {"short": v[0], "url": ref_url(k), "doi": v[4]} for k, v in _REFS.items()}


_CAL = ("The in vitro spectra (sources) were shifted and broadened to their in vivo form; the shift and broadening were "
        "calibrated on whole-cell spectra of <em>Synechocystis</em> sp. PCC 6803 (approach of "
        + str(cite("fuente2021")) + ").")
_LIT = ("Literature spectra (sources) moved to their in vivo positions; Chl a{extra} and the shift and broadening of the "
        "carotenoid pool are those calibrated on <em>Synechocystis</em>, assumed here. Not calibrated on {what}: amounts are "
        "indicative.")
LIBRARY_NOTES = {
    "synechocystis": _CAL,
    "green": _LIT.format(extra="", what="green cells"),
    "chromista": _LIT.format(extra="", what="algal cells") + (" In larger cells the pigment package effect flattens the bands, "
                                                            "so absolute amounts are less reliable than ratios."),
    "red": _LIT.format(extra=", phycocyanin, allophycocyanin", what="red algal cells"),
    "crypto": _LIT.format(extra="", what="cryptophyte cells"),
    "farred": _LIT.format(extra=", carotenoids, phycocyanin, allophycocyanin", what="Chl d / Chl f cells") +
              " Chl f absorbs up to about 750 nm: measure to 800 nm and extend the fit range.",
    "parametric": ("Generic bands: one to three Gaussian bands per pigment at nominal in vivo positions (original "
                   + str(cyanospectra_link()) + " library), each of unit area. Results are relative band areas, so ratios are not on the scale of extract "
                   "(mass) ratios."),
}
BASELINES = ("power_law", "offset", "none")
SCATTERING = ("none", "power_law", "offset_750")
GROUP_MODES = ("auto", "first_number", "trailing", "none")
TURBIDITY = {"720": 720.0, "750": 750.0, "none": None}
WL_LIMITS = (300.0, 900.0)
# expected Chl a red maximum (nm): in vivo cyanobacteria (extracts: extracts.chl_peak_range)
WHOLE_CELL_CHL_PEAK = (670.0, 690.0)
# the red maximum of cells with Chl d / Chl f lies further in the red (Chl d ~711 nm, Chl f ~722 nm in vivo)
PIGMENTATION_CHL_PEAK = {"chld": (670.0, 725.0), "chlf": (670.0, 735.0)}
# whole cells: warning above this absorbance, error above DEFAULTS["saturation"] (extracts: the latter only)
WHOLE_HIGH_ABSORBANCE = 1.0
# default fit range: the whole measured range (developer, 2026-12-25). The reference spectra were calibrated and
# checked on 450-750 nm; from 400 nm Car/Chl vs extracts is less accurate (docs/absorption_spectra.md)
DEFAULT_RANGE = (400.0, 750.0)
# whole-cell fit plots start here even when the fit starts later (400-450 nm shown, marked "not fitted")
DISPLAY_FROM = 400.0
DEFAULTS = {"library": "synechocystis", "method": "nnls", "pigmentation": cs.pigments.DEFAULT_PIGMENTATION,
            "band_mode": "shapes", "baseline": "power_law", "scattering": "none",
            "range": list(DEFAULT_RANGE), "smoothing": 0, "grouping": "auto", "uncertainty_n": 0,
            "blank": None, "turbidity": "720", "include_pe": False, "saturation": 1.5, "chl_correction": "none",
            "solvent": "methanol",          # of the Chl a / carotenoid extracts: selects the equations (extracts.SOLVENTS)
            "freedom": 1, "bands": None, "pigments": None,
            # cell-size (package effect) correction of the reference-spectra fit (cyanospectra/package.py):
            # 'none' = off; diameter of the cells or filaments in µm; Chl a per cell volume in mg/mL
            "cell_shape": "none", "cell_diameter": cs.package.REF_DIAMETER_UM,
            "chl_density": cs.package.CHL_DENSITY_MG_ML}
CELL_SHAPES = ("none",) + cs.package.SHAPES
# Gaussian constraint level (Deconvolution tab, as in the 77 K tool): k x the nominal limits
# (centre +-5 nm, FWHM x0.6-1.6); 0 = free. -> (max_shift nm, (fwhm low, high factor))
FREEDOM = {1: (5.0, (0.6, 1.6)), 2: (10.0, (0.36, 2.56)), 3: (15.0, (0.216, 4.1)), 5: (25.0, (0.1, 5.0)),
           0: (60.0, (0.1, 5.0))}
# the same levels for pigment shapes: one shift and one width factor per pigment (all its bands together)
FREEDOM_SHAPES = {1: (5.0, (0.8, 1.25)), 2: (10.0, (0.65, 1.55)), 3: (15.0, (0.5, 2.0)), 5: (25.0, (0.4, 2.5)),
                  0: (60.0, (0.25, 4.0))}
MAX_BANDS = 16
MAX_BANDS_IN = 64          # bands read from a request (the editor may send every pigment's bands)
BAND_LIMITS = {"centre": (350.0, 800.0), "fwhm": (4.0, 150.0)}
_NAME_RE = re.compile(r"[^\w\s.,()+\-/#:%µ]", re.UNICODE)


class InputError(ValueError):
    """Bad user input: reported as 400 with the message."""


# --------------------------------------------------------------------------- helpers
def _clean_name(s: str, limit: int = 80) -> str:
    s = _NAME_RE.sub("", str(s)).strip()
    return s[:limit] or "sample"


def _num(v, lo, hi, default):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(x):
        return default
    return min(max(x, lo), hi)


def clean_settings(raw) -> dict:
    """Whitelist + clamp every setting. Unknown keys are dropped."""
    raw = raw if isinstance(raw, dict) else {}
    s = dict(DEFAULTS)
    for key, allowed in (("library", LIBRARIES), ("method", METHODS), ("baseline", BASELINES),
                         ("scattering", SCATTERING), ("grouping", GROUP_MODES), ("pigmentation", PIGMENTATIONS),
                         ("band_mode", BAND_MODES), ("solvent", extracts.SOLVENTS)):
        if raw.get(key) in allowed:
            s[key] = raw[key]
    if s["library"] not in PIGMENTATION_LIBRARIES[s["pigmentation"]]:
        s["library"] = PIGMENTATION_LIBRARIES[s["pigmentation"]][0]
    if str(raw.get("turbidity")) in TURBIDITY:
        s["turbidity"] = str(raw.get("turbidity"))
    rng = raw.get("range")
    if isinstance(rng, (list, tuple)) and len(rng) == 2:
        lo = _num(rng[0], *WL_LIMITS, DEFAULT_RANGE[0])
        hi = _num(rng[1], *WL_LIMITS, DEFAULT_RANGE[1])
        if hi - lo >= 150:
            s["range"] = [lo, hi]
    w = int(_num(raw.get("smoothing"), 0, 51, 0))
    s["smoothing"] = 0 if w < 5 else (w | 1)
    s["uncertainty_n"] = int(_num(raw.get("uncertainty_n"), 0, MAX_UNC_N, 0))
    s["include_pe"] = bool(raw.get("include_pe"))
    s["saturation"] = _num(raw.get("saturation"), 0.5, 4.0, 1.5)
    # Chl a correction of aqueous extracts: not defined for extracts with phycoerythrin
    if raw.get("chl_correction") in extracts.CHL_CORRECTIONS and not s["include_pe"]:
        s["chl_correction"] = raw["chl_correction"]
    try:
        f = int(raw.get("freedom", 1))
    except (TypeError, ValueError):
        f = 1
    s["freedom"] = f if f in FREEDOM else 1
    if raw.get("cell_shape") in CELL_SHAPES:
        s["cell_shape"] = raw["cell_shape"]
    s["cell_diameter"] = _num(raw.get("cell_diameter"), *cs.package.LIMITS["diameter_um"], DEFAULTS["cell_diameter"])
    s["chl_density"] = _num(raw.get("chl_density"), *cs.package.LIMITS["chl_density_mg_ml"], DEFAULTS["chl_density"])
    s["bands"] = clean_bands(raw.get("bands"), cs.pigments.PIGMENTATION[s["pigmentation"]])
    if s["bands"] and raw.get("band_mode") not in BAND_MODES:
        s["band_mode"] = "free"           # edited bands are free bands (the band editor's model)
    if isinstance(raw.get("blank"), str) and raw["blank"].strip():
        s["blank"] = _clean_name(raw["blank"])
    # per-sample refit (Adjust panel): a subset of the organism's pigments; None = all of them
    if isinstance(raw.get("pigments"), list):
        allowed = cs.pigments.PIGMENTATION[s["pigmentation"]]
        sel = [p for p in cs.pigments.PIGMENTS if p in raw["pigments"] and p in allowed]
        s["pigments"] = sel or None
    return s


# limits of the manual sliders (Adjust panel); the server clamps every value
MANUAL_LIMITS = {"amount": (0.0, 1e4), "height": (0.0, 20.0), "a500": (0.0, 20.0), "b": (0.5, 4.0),
                 "offset": (-5.0, 5.0), "shift": (-60.0, 60.0), "width": (0.1, 5.0)}


def clean_manual(raw, settings: dict):
    """Manual parameters of one sample from the sliders -> (method, params) for ``Deconvolver.manual``.
    Whitelisted and clamped; the parameter set must match the method (and the Gaussian band model)."""
    if not isinstance(raw, dict):
        raise InputError("manual parameters missing")
    method = raw.get("method")
    if method not in METHODS:
        raise InputError("unknown method")
    L = MANUAL_LIMITS
    pigs = set(cs.pigments.PIGMENTS)
    b = raw.get("baseline") if isinstance(raw.get("baseline"), dict) else {}
    base = {}
    if settings["scattering"] == "none":
        if settings["baseline"] == "power_law":
            base = {"a500": _num(b.get("a500"), *L["a500"], 0.0), "b": _num(b.get("b"), *L["b"], 2.0)}
        elif settings["baseline"] == "offset":
            base = {"offset": _num(b.get("offset"), *L["offset"], 0.0)}
    out = {"baseline": base}
    if method == "nnls":
        am = raw.get("amounts") if isinstance(raw.get("amounts"), dict) else {}
        out["amounts"] = {p: _num(v, *L["amount"], 0.0) for p, v in list(am.items())[:MAX_BANDS] if p in pigs}
        if not out["amounts"]:
            raise InputError("no pigment amounts")
    elif settings["band_mode"] == "shapes":
        sh = raw.get("shapes") if isinstance(raw.get("shapes"), dict) else {}
        out["shapes"] = {p: {"amplitude": _num(v.get("amplitude"), *L["amount"], 0.0),
                             "shift": _num(v.get("shift"), *L["shift"], 0.0),
                             "width": _num(v.get("width"), *L["width"], 1.0)}
                         for p, v in list(sh.items())[:MAX_BANDS] if p in pigs and isinstance(v, dict)}
        if not out["shapes"]:
            raise InputError("no pigment shapes")
    else:
        bands, seen = [], set()
        for x in (raw.get("bands") if isinstance(raw.get("bands"), list) else [])[:MAX_BANDS]:
            if not isinstance(x, dict) or x.get("pigment") not in pigs:
                continue
            c = _num(x.get("centre"), *BAND_LIMITS["centre"], None)
            f = _num(x.get("fwhm"), *BAND_LIMITS["fwhm"], None)
            if c is None or f is None:
                continue
            name = cs.pigments.band_name(x["pigment"], c)
            while name in seen:
                name += "b"
            seen.add(name)
            bands.append({"name": name, "pigment": x["pigment"], "centre": c, "fwhm": f,
                          "height": _num(x.get("height"), *L["height"], 0.0)})
        if not bands:
            raise InputError("no bands")
        out["bands"] = bands
    return method, out


def default_bands() -> list:
    """Nominal in vivo Gaussian bands for the band editor (Deconvolution tab), every pigment; the page
    shows the bands of the chosen pigmentation."""
    return [{"name": b["name"], "pigment": b["pigment"], "centre": b["centre"], "fwhm": b["fwhm"],
             "optional": b["name"] in cs.pigments.OPTIONAL_BANDS, "lock_centre": False, "lock_width": False}
            for b in cs.pigments.nominal_bands(cs.pigments.PIGMENTS)]


def ratio_keys(pigmentation: str) -> list:
    return list(cs.pigments.PIGMENTATION_RATIOS[pigmentation])


def model_info(settings: dict) -> dict:
    """What the page needs to label a whole-cell fit: pigments in the model, ratios to show."""
    lib = cs.get_library(settings["library"])
    pig = [p for p in lib.pigments() if p in cs.pigments.PIGMENTATION[settings["pigmentation"]]]
    return {"pigmentation": settings["pigmentation"], "pigments_model": pig,
            "ratio_keys": ratio_keys(settings["pigmentation"]), "band_mode": settings["band_mode"]}


def clean_bands(raw, pigments=None):
    """User band list -> library band dicts, or None (= nominal bands). Whitelisted and clamped:
    pigment from PIGMENTS (and from `pigments`, the pigmentation, when given: bands of other pigments are
    dropped before the cap), centre/FWHM within BAND_LIMITS, at most MAX_BANDS, names regenerated."""
    if not isinstance(raw, list) or not raw:
        return None
    allowed = set(cs.pigments.PIGMENTS) if pigments is None else set(pigments) & set(cs.pigments.PIGMENTS)
    out, seen = [], set()
    for b in raw[:MAX_BANDS_IN]:
        if len(out) >= MAX_BANDS:
            break
        if not isinstance(b, dict) or b.get("pigment") not in allowed:
            continue
        c = _num(b.get("centre"), *BAND_LIMITS["centre"], None)
        f = _num(b.get("fwhm"), *BAND_LIMITS["fwhm"], None)
        if c is None or f is None:
            continue
        name = cs.pigments.band_name(b["pigment"], c)
        while name in seen:
            name += "b"
        seen.add(name)
        d = {"name": name, "pigment": b["pigment"], "centre": c, "fwhm": f, "rel_height": 1.0,
             "optional": bool(b.get("optional"))}
        if b.get("lock_centre"):
            d["max_shift"] = 0.0
        if b.get("lock_width"):
            d["fwhm_range"] = (1.0, 1.0)
        out.append(d)
    if not out:
        raise InputError("no valid band left: give each band a pigment, a centre and a width")
    return sorted(out, key=lambda x: x["centre"])


def _sample_settings(raw) -> dict:
    """Per-sample settings of extracts {name: {dilution, solvent_ml, culture_ml, path_cm}}, clamped. (Dilution and path
    length of whole cells only rescale the concentrations: the page applies them, ``cellFactor`` in the JS.)"""
    out = {}
    if not isinstance(raw, dict):
        return out
    for name, v in list(raw.items())[:MAX_SAMPLES]:
        if not isinstance(v, dict):
            continue
        d = {}
        for k, lo, hi in (("dilution", 1e-3, 1e4), ("solvent_ml", 1e-3, 1e4), ("culture_ml", 1e-3, 1e4),
                          ("path_cm", 0.01, 10.0)):
            if k in v:
                x = _num(v[k], lo, hi, None)
                if x is not None:
                    d[k] = x
        out[_clean_name(name)] = d
    return out


def _r(a, digits=6):
    """Round an array/number to ``digits`` significant digits for a slim JSON payload."""
    if a is None:
        return None
    if isinstance(a, (list, tuple, np.ndarray)):
        arr = np.asarray(a, float)
        out = []
        for x in arr.tolist():
            out.append(float(f"{x:.{digits}g}") if math.isfinite(x) else None)
        return out
    try:
        x = float(a)
    except (TypeError, ValueError):
        return a
    return float(f"{x:.{digits}g}") if math.isfinite(x) else None


# --------------------------------------------------------------------------- parsing (uploads)
def _parse_upload(name: str, raw: bytes, kind: str | None = None) -> dict:
    ext = os.path.splitext(name)[1].lower()
    if ext not in ALLOWED_EXT:
        raise InputError(f"{name}: unsupported file type (use .xlsx, .xls, .csv, .txt, .tsv or Shimadzu .spc)")
    if len(raw) > MAX_FILE_BYTES:
        raise InputError(f"{name}: file larger than {MAX_FILE_BYTES // (1024 * 1024)} MB")
    if ext in (".xlsx", ".xls", ".xlsm") and not cs.parsing.is_excel_bytes(raw):
        raise InputError(f"{name}: not a valid Excel file")
    stem = _clean_name(os.path.splitext(name)[0])
    if ext == ".spc":
        # Shimadzu UVProbe native file; the Galactic/GRAMS format shares the extension but is not read
        if not cs.parsing.is_uvprobe_bytes(raw):
            raise InputError(f"{name}: not a Shimadzu UVProbe .spc file (other .spc formats such as "
                             "Galactic/GRAMS are not supported: export the spectra as text or Excel)")
        sp = cs.parsing.parse_uvprobe_spc(raw, name=stem)
    else:
        # a workbook with one sheet per measurement type: read the sheet named for this type
        sp = cs.parse_table(raw, sheet_name=cs.parsing.pick_sheet(raw, kind))   # bytes only: never a path
    # one generic column (e.g. Shimadzu 'Abs.' without a title): name it after the file
    if len(sp["samples"]) == 1:
        (only,) = sp["samples"]
        if re.fullmatch(r"Sample_\d+", only):
            sp["samples"] = {stem: sp["samples"][only]}
            if only in sp.get("metadata", {}):
                sp["metadata"] = {stem: sp["metadata"][only]}
    for f in sp.get("source", {}).get("findings", []):
        f["file"] = stem
    sp["files"] = {n: stem for n in sp["samples"]}
    return sp


def parse_request_spectra(kind: str | None = None) -> dict:
    """Spectra from multipart files and/or pasted text, merged onto one grid (kind picks the workbook sheet)."""
    files = [f for f in request.files.getlist("files") if f and f.filename]
    text = request.form.get("text", "")
    if not files and not text.strip():
        raise InputError("Upload at least one file or paste data.")
    if len(files) > MAX_FILES:
        raise InputError(f"At most {MAX_FILES} files per request.")
    parsed, file_of = [], {}
    for f in files:
        name = os.path.basename(f.filename)
        try:
            sp = _parse_upload(name, f.read(), kind)
        except InputError:
            raise
        except ValueError as e:
            raise InputError(f"{_clean_name(name)}: {e}")
        parsed.append(sp)
    if text.strip():
        if len(text) > MAX_TEXT_CHARS:
            raise InputError("Pasted text is too long.")
        try:
            sp = cs.parse_pasted(text)
        except ValueError as e:
            raise InputError(f"Pasted data: {e}")
        sp["files"] = {n: "pasted" for n in sp["samples"]}
        parsed.append(sp)
    for sp in parsed:
        for n, fn in sp.get("files", {}).items():
            file_of.setdefault(n, fn)
    try:
        merged = cs.merge_spectra(parsed)
    except ValueError as e:
        raise InputError(str(e))
    merged["files"] = {n: file_of.get(n, file_of.get(re.sub(r"_\d+$", "", n), "")) for n in merged["samples"]}
    return merged


def _validate_spectra_json(obj) -> dict:
    """Spectra posted back by the browser: {wavelength: [...], samples: {name: [...]}, metadata?, files?}."""
    if not isinstance(obj, dict):
        raise InputError("spectra missing")
    wl = obj.get("wavelength")
    samples = obj.get("samples")
    if not isinstance(wl, list) or not isinstance(samples, dict) or not samples:
        raise InputError("spectra must have 'wavelength' and 'samples'")
    if len(wl) > MAX_POINTS or len(wl) < 10:
        raise InputError(f"wavelength grid must have 10-{MAX_POINTS} points")
    if len(samples) > MAX_SAMPLES:
        raise InputError(f"at most {MAX_SAMPLES} samples")
    try:
        w = np.asarray(wl, float)
    except (TypeError, ValueError):
        raise InputError("wavelength must be numeric")
    if not np.all(np.isfinite(w)) or np.any(np.diff(w) <= 0):
        raise InputError("wavelength must be finite and increasing")
    out = {}
    for name, y in samples.items():
        if not isinstance(y, list) or len(y) != len(wl):
            raise InputError(f"sample '{_clean_name(name)}' has the wrong length")
        try:
            arr = np.asarray([np.nan if v is None else v for v in y], float)
        except (TypeError, ValueError):
            raise InputError(f"sample '{_clean_name(name)}' must be numeric")
        out[_clean_name(name)] = arr
    meta = {}
    for name, m in (obj.get("metadata") or {}).items():
        if isinstance(m, dict) and _clean_name(name) in out:
            meta[_clean_name(name)] = {str(k)[:40]: (v if isinstance(v, (int, float, str, type(None))) else str(v))
                                       for k, v in list(m.items())[:20]}
    blanks = {}
    for name, y in (obj.get("blanks") or {}).items():
        if isinstance(y, list) and len(y) == len(wl):
            try:
                blanks[_clean_name(name)] = np.asarray([np.nan if v is None else v for v in y], float)
            except (TypeError, ValueError):
                continue
    files = {_clean_name(k): _clean_name(v) for k, v in (obj.get("files") or {}).items() if isinstance(v, str)}
    return {"wavelength": w, "samples": out, "metadata": meta, "blanks": blanks, "files": files,
            "source": {"findings": [f for f in (obj.get("findings") or []) if isinstance(f, dict)][:500]}}


def spectra_payload(sp: dict) -> dict:
    """Parsed spectra for the browser (it posts them back for re-analysis)."""
    return {"wavelength": _r(sp["wavelength"], 7), "samples": {n: _r(y) for n, y in sp["samples"].items()},
            "blanks": {n: _r(y) for n, y in (sp.get("blanks") or {}).items()},
            "metadata": sp.get("metadata") or {}, "files": sp.get("files") or {},
            "findings": cs._utils.to_jsonable((sp.get("source") or {}).get("findings", []))}


# --------------------------------------------------------------------------- analysis
def _groups(names, meta, mode):
    if mode == "auto":
        mode = cs.suggest_group_mode(names)
    out = {}
    for n in names:
        g = (meta.get(n) or {}).get("group")
        out[n] = str(g) if g not in (None, "") else cs.group_of(n, mode)
    return out, mode


def _apply_blank(sp, blank):
    if not blank:
        return sp, None
    b = (sp.get("blanks") or {}).get(blank)
    if b is None:
        b = sp["samples"].get(blank)
    if b is None:
        raise InputError(f"blank '{blank}' not found")
    samples = {n: y - b for n, y in sp["samples"].items() if n != blank}
    return {**sp, "samples": samples}, blank


def suggested_groups(names) -> dict:
    """Groups the "Auto-detect groups" button offers (never applied without the user)."""
    groups, mode = _groups(names, {}, "auto")
    return {"groups": groups, "mode": mode}


def chl_peak_range(settings: dict) -> tuple:
    """Expected red maximum of whole cells for the QC peak-position check (depends on the pigmentation)."""
    return PIGMENTATION_CHL_PEAK.get(settings.get("pigmentation"), WHOLE_CELL_CHL_PEAK)


def whole_qc_options(settings: dict) -> dict:
    """QC limits of whole-cell spectra (data step and fit use the same)."""
    return {"saturation": settings["saturation"], "chl_peak_range": chl_peak_range(settings),
            "high_absorbance": min(WHOLE_HIGH_ABSORBANCE, settings["saturation"])}


def prepare_whole(sp: dict, settings: dict, include=None) -> dict:
    """Whole cells without fitting: data QC, groups, measurement check. Deconvolution is its own step
    (Deconvolution tab -> /api/absorption_analyze with fit: true), as in the 77 K tool."""
    sp, used_blank = _apply_blank(sp, settings["blank"])
    names = [n for n in sp["samples"] if include is None or n in include]
    if not names:
        raise InputError("no samples selected")
    groups, mode = _groups(names, sp.get("metadata") or {}, settings["grouping"])
    sub = {"wavelength": sp["wavelength"], "samples": {n: sp["samples"][n] for n in names},
           "source": sp.get("source") or {}}
    qc = cs.run_qc(sub, groups=groups, **whole_qc_options(settings))
    lo, hi = settings["range"]
    wl = sp["wavelength"]
    grid = wl[(wl >= min(lo, DISPLAY_FROM)) & (wl <= hi)]
    lib = cs.get_library(settings["library"])
    return {"mode": "whole", "fitted": False, "wavelength": _r(grid, 7), "samples": {n: {} for n in names},
            "methods": [], "default_method": METHOD_RUNS[settings["method"]][0],
            "qc": cs._utils.to_jsonable(qc), "qc_has_errors": cs.has_errors(qc), "groups": groups, "group_mode": mode,
            "library": {"name": settings["library"], "version": lib.version, "units": lib.units,
                        "description": lib.description},
            "ratio_basis": "mass" if lib.mass_specific else "area", "preprocessing_log": [], "fit_range": [lo, hi],
            "files": sp.get("files") or {}, "blank": used_blank, "settings": settings,
            "reference": reference_payload(settings["library"]), **model_info(settings)}


def package_config(settings: dict):
    """Cell-size correction of the reference-spectra fit, or None (off, or a library without µg units)."""
    if settings.get("cell_shape", "none") == "none" or not cs.get_library(settings["library"]).mass_specific:
        return None
    return {"diameter_um": settings["cell_diameter"], "shape": settings["cell_shape"],
            "chl_density_mg_ml": settings["chl_density"]}


def analyze_whole(sp: dict, settings: dict, include=None, manual=None) -> dict:
    """manual: {sample: (method, params)} -> that method only, assembled from the parameters (Adjust panel)."""
    sp, used_blank = _apply_blank(sp, settings["blank"])
    names = [n for n in sp["samples"] if include is None or n in include]
    if not names:
        raise InputError("no samples selected")
    S = {n: sp["samples"][n] for n in names}
    groups, mode = _groups(names, sp.get("metadata") or {}, settings["grouping"])
    pre = {}
    if settings["scattering"] != "none":
        pre["scattering"] = settings["scattering"]
    if settings["smoothing"]:
        pre["smoothing"] = {"window": settings["smoothing"], "polyorder": 3}
    lo, hi = settings["range"]
    wl = sp["wavelength"]
    lo, hi = max(lo, float(wl.min())), min(hi, float(wl.max()))
    if hi - lo < 150:
        raise InputError(f"fit range {lo:.0f}-{hi:.0f} nm is too narrow; the data cover "
                         f"{wl.min():.0f}-{wl.max():.0f} nm")
    dec = {"method": METHOD_RUNS[settings["method"]], "range": [lo, hi]}
    if settings["scattering"] == "none":
        dec["baseline"] = settings["baseline"]
    if settings["band_mode"] == "shapes":
        shift, wrange = FREEDOM_SHAPES[settings["freedom"]]
        dec["gaussian"] = {"band_mode": "shapes", "max_shift": shift, "width_range": wrange}
    else:
        shift, frange = FREEDOM[settings["freedom"]]
        dec["gaussian"] = {"band_mode": "free", "max_shift": shift, "fwhm_range": frange}
        if settings["bands"]:
            dec["gaussian"]["bands"] = settings["bands"]
    if settings["pigments"]:   # per-sample refit with a subset of the organism's pigments
        sel = settings["pigments"]
        lib_p = [p for p in sel if p in cs.get_library(settings["library"]).pigments()]
        if not lib_p:
            raise InputError("none of the chosen pigments is in the reference library")
        dec["nnls"] = {"pigments": lib_p, "include_pe": "PE" in lib_p}
        if settings["band_mode"] == "shapes":
            dec["gaussian"].update({"pigments": lib_p, "include_pe": "PE" in lib_p})
        else:
            bands = settings["bands"] or cs.pigments.nominal_bands(cs.pigments.PIGMENTATION[settings["pigmentation"]])
            dec["gaussian"]["bands"] = [b for b in bands if b["pigment"] in sel]
            dec["gaussian"]["include_pe"] = "PE" in sel
            if not dec["gaussian"]["bands"]:
                raise InputError("no Gaussian band belongs to the chosen pigments")
    pkg = package_config(settings)
    if pkg:
        dec["nnls"] = {**(dec.get("nnls") or {}), "package": pkg}
    n_unc = settings["uncertainty_n"]
    if manual:
        dec["manual"] = {n: {m: prm} for n, (m, prm) in manual.items()}
        dec["method"] = sorted({m for m, _ in manual.values()})
        n_unc = 0
    payload = {"spectra": {"wavelength": wl, "samples": S, "metadata": {}, "source": sp.get("source") or {}},
               "metadata": {n: {"group": g} for n, g in groups.items()},
               "library": settings["library"], "pigmentation": settings["pigmentation"],
               "preprocessing": pre, "deconvolution": dec,
               "qc": whole_qc_options(settings),
               "uncertainty": {"method": "bootstrap", "n": n_unc, "seed": 0} if n_unc else {"n": 0},
               "interpret": False}
    res = cs.analyze(payload)
    assess_fits(res, settings)
    extend_display(res, wl, S, pre, lo, settings["library"])
    out = slim_result(res, sp, groups, mode, used_blank, settings)
    out["fit_range"] = [lo, hi]
    return out


def assess_fits(res: dict, settings: dict) -> None:
    """Reference-spectra fits with a power-law background: 95% range of every ratio and concentration
    (``uncertainty.fit_interval``) and, for the cyanobacterial reference spectra, the check for a systematic misfit at
    600-700 nm (``qc.residual_misfit``). Both were tested for this fit only; values set by hand are left out."""
    if settings["baseline"] != "power_law" or settings["scattering"] != "none" or res["ratio_basis"] != "mass":
        return
    lib = cs.get_library(settings["library"])
    wl = np.asarray(res["wavelength"], float)
    for name, by in res["deconvolution"].items():
        r = by.get("nnls")
        if not r or r.get("manual"):
            continue
        pigs = r["model"]["pigments"]
        A = lib.matrix(wl, pigs, {})
        if r.get("package"):                       # cell-size correction: held at the fitted size
            A = A * np.asarray(r["package"]["factor"], float)[:, None]
        r["interval"] = cs.uncertainty.fit_interval(A, wl, r["observed"], pigs, r)
        if settings["library"] != "synechocystis":
            continue
        x = cs.qc.residual_misfit(wl, r["observed"], r["residual"])
        r["misfit"] = x
        if x > cs.qc.RESIDUAL_LIMIT:
            res["qc"].append({"code": "RESIDUAL_PATTERN", "severity": "warning", "sample": name, "value": x, "message":
                              f"{name}: systematic misfit of {100 * x:.0f}% of the signal at 600–700 nm (limit "
                              f"{100 * cs.qc.RESIDUAL_LIMIT:g}%). The reference spectra do not describe this spectrum: a pigment "
                              "may be missing in the model, the selected organism may not apply, or the wavelength scale may be "
                              "shifted. The pigment amounts and ratios of this sample are not reliable."})


def extend_display(res: dict, wl, S: dict, pre: dict, lo: float, library: str) -> None:
    """Show whole-cell fits from DISPLAY_FROM nm even when the fit starts later: the measured spectrum
    (same preprocessing) and the fitted model evaluated on DISPLAY_FROM..lo (``evaluate_curves``) are put
    in front of every curve; the residual there is None (not fitted). Fit statistics are not touched."""
    ext = wl[(wl >= DISPLAY_FROM) & (wl < lo)]
    if not ext.size or not res["deconvolution"]:
        return
    lib = cs.get_library(library)
    if pre:
        full, _ = cs.preprocess({"wavelength": wl, "samples": S}, pre)
        obs_all = full["samples"]
        wl_full = full["wavelength"]
    else:
        obs_all, wl_full = S, wl
    take = np.isin(wl_full, ext)
    for name, by in res["deconvolution"].items():
        y_ext = np.asarray(obs_all[name], float)[take]
        for r in by.values():
            e = cs.deconvolution.evaluate_curves(r, ext, lib)
            r["observed"] = np.r_[y_ext, r["observed"]]
            r["fitted"] = np.r_[e["fitted"], r["fitted"]]
            r["residual"] = np.r_[np.full(ext.size, np.nan), r["residual"]]
            r["baseline"] = np.r_[e["baseline"], r["baseline"]]
            r["components"] = {k: np.r_[e["components"].get(k, np.zeros(ext.size)), v] for k, v in r["components"].items()}
    res["wavelength"] = np.r_[ext, res["wavelength"]]


def _rc(a, tail=False):
    """Plot curves: 5 significant digits (absorbance is read to ~1e-4). ``tail``: a band's far tails
    (|y| < 1e-4 of its peak) are written as 0, so per-band Gaussian curves stay short."""
    if a is None:
        return None
    arr = np.asarray(a, float)
    if tail and arr.size and np.isfinite(arr).any():
        peak = np.nanmax(np.abs(arr))
        arr = np.where(np.abs(arr) < 1e-4 * peak, 0.0, arr)
    return [(0 if x == 0 else float(f"{x:.5g}")) if math.isfinite(x) else None for x in arr.tolist()]


def slim_result(res: dict, sp: dict, groups: dict, mode: str, blank, settings) -> dict:
    """Drop duplicated arrays, round, keep one wavelength grid."""
    samples = {}
    for name, by in res["deconvolution"].items():
        samples[name] = {}
        for m, r in by.items():
            # shares keep 9 digits so they still sum to 1 after rounding (only a few numbers)
            d = {"pigments": {p: {k: _r(v, 9 if k == "share" else 6) for k, v in x.items()}
                              for p, x in r["pigments"].items()},
                 "ratios": {k: _r(v) for k, v in r["ratios"].items()},
                 "ratio_basis": r.get("ratio_basis", "area"),
                 "fit": {k: _r(v) for k, v in r["fit"].items()},
                 "baseline_params": {k: _r(v) for k, v in r["baseline_params"].items()},
                 "observed": _rc(r["observed"]), "fitted": _rc(r["fitted"]), "residual": _rc(r["residual"]),
                 "baseline": _rc(r["baseline"]),
                 "components": {k: _rc(v, tail=True) for k, v in r["components"].items()},
                 "bands": [{k: _r(v) if not isinstance(v, str) else v for k, v in b.items()} for b in r["bands"]],
                 "model": r["model"], "model_selection": r.get("model_selection", []),
                 "warnings": r.get("warnings", [])}
            if r.get("interval"):
                d["interval"] = {k: _r(v, 4) for k, v in r["interval"].items()}
                d["misfit"] = _r(r.get("misfit"), 3)
            if r.get("package"):           # cell-size correction: settings and its size (no curve)
                d["package"] = {k: (_r(v) if isinstance(v, float) else v) for k, v in r["package"].items()
                                if k != "factor"}
            if r.get("manual"):
                d["manual"] = True           # parameters set by hand (Adjust panel), not a least-squares fit
            if r.get("shape_params"):
                d["shape_params"] = {p: {k: _r(v) for k, v in x.items()} for p, x in r["shape_params"].items()}
            if r.get("uncertainty"):
                d["uncertainty"] = {k: {kk: _r(vv) for kk, vv in v.items()}
                                    for k, v in r["uncertainty"]["metrics"].items()
                                    if k.startswith(("ratio:", "conc:", "area:Chl", "area:Car", "area:PC", "area:APC", "area:PE"))}
            samples[name][m] = d
    return {"mode": "whole", "wavelength": _r(res["wavelength"], 7), "samples": samples,
            "methods": res["methods"], "default_method": res["default_method"],
            "qc": res["qc"], "qc_has_errors": res["qc_has_errors"], "groups": groups, "group_mode": mode,
            "library": res["library"], "ratio_basis": res["ratio_basis"],
            "fitted": True, "preprocessing_log": res["preprocessing_log"],
            "files": sp.get("files") or {}, "blank": blank, "settings": settings,
            "reference": reference_payload(settings["library"]), **model_info(settings)}


_ref_cache = {}
_CITE = re.compile(r"PhotochemCAD(?: 2)?|[A-Z][a-z\u00e0-\u017e]+(?: et al\.| & [A-Z][a-z\u00e0-\u017e]+)? (?:19|20)\d\d")


def short_source(text: str) -> str:
    """'PhotochemCAD 2 · Strain et al. 1963 · Zavrel et al. 2015': the databases and citations named in a
    record's source text, in order, for the compact Source column (the full text stays available)."""
    found = list(dict.fromkeys(_CITE.findall(text or "")))
    # "Li 2012" next to "Li et al. 2012": keep the fuller form
    found = [c for c in found if not any(o != c and o.startswith(c.split(" ")[0] + " et al.") and o.endswith(c[-4:])
                                         for o in found)]
    return " \u00b7 ".join(found)


def reference_payload(name: str) -> dict:
    """Reference spectra on 400-750 nm for display (cached)."""
    if name not in _ref_cache:
        lib = cs.get_library(name)
        wl = np.arange(350.0, 801.0)
        _ref_cache[name] = {
            "name": name, "label": LIBRARY_LABELS.get(name, name), "version": lib.version, "units": lib.units,
            "note": LIBRARY_NOTES.get(name, ""),
            "description": lib.description, "wavelength": wl.tolist(),
            "spectra": {p: _r(lib.render(wl, p)) for p in lib.pigments()},
            "sources": {s["pigment"]: s.get("source", "") for s in lib.spectra},
            "sources_short": {s["pigment"]: short_source(s.get("source", "")) for s in lib.spectra},
            "transforms": {s["pigment"]: s.get("transform", "") for s in lib.spectra},
            # calibrated = scaled on measured extracts of this dataset; False = literature shape, approximate
            "calibrated": {s["pigment"]: bool(s.get("calibrated", "calibration" in s)) for s in lib.spectra},
            "validation": validation_summary(name),
            "validation_by_method": {m: validation_summary(name, m) for m in ("gaussian", "nnls")},
            "validated_settings": VALIDATED_SETTINGS,
        }
    return _ref_cache[name]


# a ratio counts as validated if it passes both limits in the leave-one-culture-out test...
VALIDATED_MIN_R = 0.9                # Pearson r against extracts
VALIDATED_MAX_BIAS = 0.10            # |median (whole cells / extract) - 1|
# ...and the fit uses the settings of that test (spectra measured with an integrating sphere)
VALIDATED_SETTINGS = {"pigmentation": "pbs", "baseline": "power_law", "scattering": "none", "cell_shape": "none",
                      "range": list(DEFAULT_RANGE), "organism": "Synechocystis sp. PCC 6803"}


# the scale of a ratio of two extractions (PC/Chl, PBS/Chl) is unknown: the volumes of the buffer extraction were not
# recorded, so only the correlation of these ratios can be judged and they cannot be validated with this dataset
VALIDATION_SCALE_KNOWN = ("Car/Chl", "APC/PC")


def is_validated(loco) -> bool:
    return (bool(loco) and loco["r"] >= VALIDATED_MIN_R and loco["median_ratio"] is not None
            and abs(loco["median_ratio"] - 1.0) <= VALIDATED_MAX_BIAS)


def fit_range_info() -> dict:
    """Numbers of the fit uncertainty and the residual check quoted on the page (library build report)."""
    rep = json.loads(cs.LIBRARIES["synechocystis"].with_suffix(".validation.json").read_text(encoding="utf-8")).get("fit_interval") or {}
    return {"half": rep.get("median_half_width_percent") or {}, "limit": f"{100 * cs.qc.RESIDUAL_LIMIT:g}"}


def validation_summary(name: str, method: str = "nnls") -> dict:
    """Agreement with extracts per ratio, from the library's build report (if any):
    {ratio: {n, r_min, r_max, median_ratio_min, median_ratio_max, basis, validated}}; NNLS also 'loco', the
    leave-one-culture-out result {n, n_cultures, r, ci, median_ratio, median_dev, max_dev}, which decides 'validated'.
    NNLS: the two cross-validation folds. Gaussian: the in-sample method check (its bands do not use
    the calibrated shapes)."""
    path = cs.LIBRARIES.get(name)
    report = path.with_suffix(".validation.json") if path is not None else None
    if report is None or not report.is_file():
        return {}
    try:
        rep = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if method != "nnls":
        mc = (rep.get("method_check") or {}).get(method) or {}
        out = {}
        for ratio in ("Car/Chl", "PC/Chl", "APC/PC", "PBS/Chl"):
            x = mc.get(ratio)
            if isinstance(x, dict) and isinstance(x.get("pearson_r"), (int, float)):
                r, mr = _r(x["pearson_r"], 3), _r(x.get("median_ratio_wholecell_to_extract"), 3)
                out[ratio] = {"n": int(x.get("n") or 0), "r_min": r, "r_max": r, "median_ratio_min": mr,
                              "median_ratio_max": mr, "basis": "in-sample", "validated": False}
        return out
    folds = rep.get("cross_validation") or {}
    lo = rep.get("leave_one_culture_out") or {}
    out = {}
    for ratio in ("Car/Chl", "PC/Chl", "APC/PC", "PBS/Chl"):
        st = [f["test"][ratio] for f in folds.values() if isinstance(f.get("test", {}).get(ratio), dict)]
        rs = [x["pearson_r"] for x in st if isinstance(x.get("pearson_r"), (int, float))]
        mr = [x["median_ratio_wholecell_to_extract"] for x in st
              if isinstance(x.get("median_ratio_wholecell_to_extract"), (int, float))]
        if rs:
            out[ratio] = {"n": sum(int(x.get("n") or 0) for x in st), "r_min": _r(min(rs), 3), "r_max": _r(max(rs), 3),
                          "median_ratio_min": _r(min(mr), 3) if mr else None,
                          "median_ratio_max": _r(max(mr), 3) if mr else None, "basis": "cross-validated"}
            q = (lo.get("ratios") or {}).get(ratio)
            loco = None if not q else {
                "n": int(q["n"]), "n_cultures": int(lo["n_cultures"]), "r": _r(q["pearson_r"], 3),
                "ci": [_r(x, 3) for x in q["r_ci95"]] if q.get("r_ci95") else None,
                **{k: _r(q[src], 3) if ratio in VALIDATION_SCALE_KNOWN else None for k, src in (
                    ("median_ratio", "median_ratio_wholecell_to_extract"), ("median_dev", "median_abs_rel_error"),
                    ("max_dev", "max_abs_rel_error"))}}
            out[ratio].update({"loco": loco, "validated": is_validated(loco)})
    return out


def analyze_extract(sp: dict, kind: str, settings: dict, sample_settings: dict, include=None) -> dict:
    sp, used_blank = _apply_blank(sp, settings["blank"])
    names = [n for n in sp["samples"] if include is None or n in include]
    if not names:
        raise InputError("no samples selected")
    sub = {**sp, "samples": {n: sp["samples"][n] for n in names}}
    groups, mode = _groups(names, sp.get("metadata") or {}, settings["grouping"])
    equation = extracts.SOLVENT_EQUATION[settings["solvent"]] if kind == "chl_car" else None
    out = extracts.analyze_extracts(sub, kind, equation, turbidity_nm=TURBIDITY[settings["turbidity"]],
                                    include_pe=settings["include_pe"], saturation=settings["saturation"],
                                    sample_settings=sample_settings, chl_correction=settings["chl_correction"])
    samples = {n: {k: ({kk: _r(vv) for kk, vv in v.items()} if isinstance(v, dict) else v if isinstance(v, list) else _r(v))
                   for k, v in r.items()} for n, r in out["samples"].items()}
    qc = cs._utils.to_jsonable((sp.get("source") or {}).get("findings", [])) + out["flags"]
    if kind == "chl_car":
        qc += [f for f in cs.run_qc({"wavelength": sp["wavelength"], "samples": sub["samples"]},
                                    saturation=1e9, chl_peak_range=extracts.chl_peak_range(equation))
               if f["code"] == "PEAK_POSITION"]
    return {"mode": kind, "samples": samples, "qc": qc, "groups": groups, "group_mode": mode,
            "equation": out["equation"], "equation_info": out["equation_info"],
            "files": sp.get("files") or {}, "blank": used_blank,
            "settings": settings,
            "coefficients": (extracts.chl_car_specific_absorption(extracts.CHL_CAR_EQUATIONS[equation]) if kind == "chl_car"
                             else extracts.pbs_specific_absorption())}


def run_mode(mode: str, sp: dict, settings: dict, sample_settings: dict, include=None, fit=True) -> dict:
    if mode == "whole":
        out = analyze_whole(sp, settings, include) if fit else prepare_whole(sp, settings, include)
    else:
        out = analyze_extract(sp, mode, settings, sample_settings, include)
    out["suggested_groups"] = suggested_groups(list(out["samples"]))
    out["measurement_check"] = measurement_check(sp, mode, include)
    if out["measurement_check"]["mismatch"]:
        out["qc"] = [measurement_finding(out["measurement_check"], mode)] + list(out["qc"])
    return out


def measurement_check(sp: dict, mode: str, include=None) -> dict:
    """Does the data look like the chosen measurement type? (band positions, ``qc.guess_measurement``)"""
    S = {n: y for n, y in sp["samples"].items() if include is None or n in include}
    g = cs.qc.guess_measurement({"wavelength": sp["wavelength"], "samples": S}) if S else {"kind": None}
    return {"guess": g.get("kind"), "share": _r(g.get("share", 0.0), 3),
            "mismatch": bool(g.get("kind") and g["kind"] != mode)}


def detect_mode(sp: dict) -> str:
    """Measurement type for "Detect automatically": the band-position guess, whole cells if unclear."""
    return measurement_check(sp, "whole")["guess"] or "whole"


def measurement_finding(check: dict, mode: str) -> dict:
    L = cs.qc.MEASUREMENT_LABELS
    return {"code": "MEASUREMENT_MISMATCH", "severity": "warning", "suggested_mode": check["guess"],
            "message": f"These spectra look like {L[check['guess']]} ({100 * check['share']:.0f} % of samples, "
                       f"from the band positions), but were analysed as {L[mode]}. "
                       f"Change the measurement type if this is wrong."}


# --------------------------------------------------------------------------- spectra view (Spectra tab)
VIEW_NORMALISE = ("none", "chl_peak", "max", "wavelength")
DERIV_ORDERS = (0, 1, 2, 4)
_SUPERSCRIPT = {1: "", 2: "\u00b2", 4: "\u2074"}


def clean_view(raw) -> dict:
    """Whitelist + clamp the Spectra-tab options."""
    raw = raw if isinstance(raw, dict) else {}
    v = {"scattering": "none", "smoothing": 0, "normalise": "none", "normalise_nm": 678.0,
         "average": bool(raw.get("average")), "derivative": 0, "deriv_window": 15, "reference": None}
    if raw.get("scattering") in SCATTERING:
        v["scattering"] = raw["scattering"]
    w = int(_num(raw.get("smoothing"), 0, 51, 0))
    v["smoothing"] = 0 if w < 5 else (w | 1)
    if raw.get("normalise") in VIEW_NORMALISE:
        v["normalise"] = raw["normalise"]
    v["normalise_nm"] = _num(raw.get("normalise_nm"), *WL_LIMITS, 678.0)
    d = int(_num(raw.get("derivative"), 0, 4, 0))
    v["derivative"] = d if d in DERIV_ORDERS else 0
    v["deriv_window"] = int(_num(raw.get("deriv_window"), 5, 51, 15)) | 1
    if isinstance(raw.get("reference"), str) and raw["reference"].strip():
        v["reference"] = _clean_name(raw["reference"])
    return v


JOINT_SCATTER_RANGE = (450.0, 750.0)


def joint_scattering(wl, S: dict, settings: dict):
    """Scattering baseline a*(lambda/500)^-b fitted together with the pigment reference spectra
    (the reference-spectra fit's joint baseline, library + pigmentation of the settings) on 450-750 nm,
    and subtracted from the whole spectrum. Replaces the 710-750 nm-only fit, which ran to its exponent
    bound and over-subtracted below 500 nm (bug 2026-12-24). -> (corrected spectra, log step)."""
    lo, hi = max(JOINT_SCATTER_RANGE[0], float(wl.min())), min(JOINT_SCATTER_RANGE[1], float(wl.max()))
    if hi - lo < 150:
        raise InputError("the scattering fit needs data across 450-750 nm (at least 150 nm of it)")
    lib = cs.get_library(settings["library"])
    pigs = [p for p in lib.pigments() if p in cs.pigments.PIGMENTATION[settings["pigmentation"]]]
    dec = cs.deconvolution.NNLSDeconvolver(library=lib, pigments=pigs, baseline="power_law",
                                           include_pe="PE" in pigs)
    m = (wl >= lo) & (wl <= hi)
    out, details = {}, {}
    for n, y in S.items():
        r = dec.fit(wl[m], y[m])
        a, b = r["baseline_params"]["a500"], r["baseline_params"]["b"]
        out[n] = y - cs.preprocessing.power_law(wl, a, b)
        details[n] = {"a500": _r(a), "b": _r(b)}
    return out, {"step": "scattering", "params": {"method": "power law fitted with the pigment reference spectra",
                                                  "range": [lo, hi], "library": settings["library"],
                                                  "pigmentation": settings["pigmentation"]}, "details": details}


def spectra_view(sp: dict, settings: dict, view: dict, include=None) -> dict:
    """Corrected / normalised / derivative / averaged / difference spectra for display.

    Order: per-sample corrections (library ``preprocess``: scattering -> smoothing -> normalise)
    -> derivative -> group mean +- SD (library ``average_replicates``) -> minus the reference.
    Averaging last makes the SD band the spread of exactly the plotted quantity."""
    sp, used_blank = _apply_blank(sp, settings["blank"])
    names = [n for n in sp["samples"] if include is None or n in include]
    if not names:
        raise InputError("no samples selected")
    wl = sp["wavelength"]
    S = {n: sp["samples"][n] for n in names}
    finite = np.all(np.isfinite(np.vstack(list(S.values()))), axis=0)
    if finite.sum() < 20:
        raise InputError("the selected spectra share fewer than 20 valid wavelengths")
    wl, S = wl[finite], {n: y[finite] for n, y in S.items()}
    groups, mode = _groups(names, sp.get("metadata") or {}, settings["grouping"])
    cfg, pre_log = {}, []
    if view["scattering"] == "power_law":
        S, step = joint_scattering(wl, S, settings)
        pre_log.append(step)
    elif view["scattering"] != "none":
        cfg["scattering"] = view["scattering"]
    if view["smoothing"]:
        cfg["smoothing"] = {"window": view["smoothing"], "polyorder": 3}
    if view["normalise"] == "wavelength":
        if not wl.min() <= view["normalise_nm"] <= wl.max():
            raise InputError(f"normalisation wavelength {view['normalise_nm']:.0f} nm is outside the data")
        cfg["normalise"] = {"method": "wavelength", "wavelength": view["normalise_nm"]}
    elif view["normalise"] != "none":
        cfg["normalise"] = view["normalise"]
    try:
        out, log = cs.preprocess({"wavelength": wl, "samples": S}, cfg)
    except ValueError as e:  # e.g. no data in the Chl-peak window
        raise InputError(f"preprocessing failed: {e}")
    log = pre_log + log
    y_label = "Absorbance" + (" (normalised)" if cfg.get("normalise") else "")
    if view["derivative"]:
        k = view["derivative"]
        try:
            out = cs.derivative(out, k, view["deriv_window"])
        except ValueError as e:
            raise InputError(str(e))
        log.append({"step": "derivative", "params": {"order": k, "window": view["deriv_window"],
                                                     "method": "savgol"}})
        y_label = f"d{_SUPERSCRIPT[k]}A/d\u03bb{_SUPERSCRIPT[k]}" + (" (normalised)" if cfg.get("normalise") else "")
    sd, members = {}, {n: [n] for n in out["samples"]}
    if view["average"]:
        out, members = cs.average_replicates(out, groups)
        sd = out.get("sd") or {}
        log.append({"step": "average_replicates", "params": {"sd": "sample SD (n-1)"}})
    reference = view["reference"]
    if reference:
        if reference not in out["samples"]:
            raise InputError(f"reference '{reference}' is not among the "
                             f"{'groups' if view['average'] else 'samples'} shown")
        out = cs.difference(out, reference)
        sd.pop(reference, None)
        log.append({"step": "difference", "params": {"reference": reference}})
        y_label = "\u0394 " + y_label
    return {"wavelength": _r(out["wavelength"], 7), "curves": {n: _r(y) for n, y in out["samples"].items()},
            "sd": {n: _r(y) for n, y in sd.items() if n in out["samples"]},
            "members": members, "groups": groups, "group_mode": mode, "blank": used_blank,
            "reference": reference, "y_label": y_label, "log": cs._utils.to_jsonable(log), "view": view}


# --------------------------------------------------------------------------- publication figures
FIG_KINDS = ("curves", "deconvolution", "groups")
FIG_FORMATS = {"png": "image/png", "svg": "image/svg+xml"}
MAX_FIG_COMPONENTS = 24
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


def _text(s, limit=120) -> str:
    """Free text for figure labels: no control characters, '$' escaped (no mathtext)."""
    s = "".join(ch for ch in str(s if s is not None else "")[:limit] if ch >= " ")
    return s.replace("$", r"\$")


def _vec(v, n, what) -> np.ndarray:
    if not isinstance(v, list) or len(v) != n:
        raise InputError(f"{what} must be a list of {n} numbers")
    try:
        return np.asarray([np.nan if x is None else x for x in v], float)
    except (TypeError, ValueError):
        raise InputError(f"{what} must be numeric")


def _grid(v) -> np.ndarray:
    if not isinstance(v, list) or not 10 <= len(v) <= MAX_POINTS:
        raise InputError(f"wavelength grid must have 10-{MAX_POINTS} points")
    w = _vec(v, len(v), "wavelength")
    if not np.all(np.isfinite(w)) or np.any(np.diff(w) <= 0):
        raise InputError("wavelength must be finite and increasing")
    return w


def _bar_colors(body, n):
    """One #rrggbb per bar (group colours of the Groups tab) or a single colour; invalid entries fall back."""
    cs_ = body.get("colors")
    if isinstance(cs_, list) and len(cs_) == n:
        return [_color(c) or "#3b7dd8" for c in cs_]
    return _color(body.get("color")) or "#3b7dd8"


def _color(c):
    return c if isinstance(c, str) and _HEX.match(c) else None


FIG_FONTS = {"sans": ["Arial", "Helvetica", "Liberation Sans", "DejaVu Sans"],
             "serif": ["Times New Roman", "Liberation Serif", "DejaVu Serif"]}
FIG_LEGENDS = ("best", "right", "top", "bottom", "none")
FIG_DPI = (150, 300, 600)
logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)  # Arial missing on the server -> quiet fallback


def clean_style(raw) -> dict:
    """Figure style (the page's 'Figure style & export' panel), whitelisted and clamped.
    width_mm 30-300 (85 single column, 175 double), aspect = width / height 0.5-2.5."""
    raw = raw if isinstance(raw, dict) else {}
    dpi = int(_num(raw.get("dpi"), 72, 1200, 300))
    return {"width_mm": _num(raw.get("width_mm"), 30, 300, 120), "aspect": _num(raw.get("aspect"), 0.5, 2.5, 1.5),
            "dpi": dpi if dpi in FIG_DPI else 300, "font_size": _num(raw.get("font_size"), 6, 16, 9),
            "font": raw.get("font") if raw.get("font") in FIG_FONTS else "sans",
            "legend": raw.get("legend") if raw.get("legend") in FIG_LEGENDS else "best",
            "grid": bool(raw.get("grid", False)), "line_width": _num(raw.get("line_width"), 0.3, 6, 1.3),
            "sd_alpha": _num(raw.get("sd_alpha"), 0, 0.6, 0.18)}


def build_figure(body: dict):
    """Validate a figure request and render it with ``cyanospectra.viz`` in the requested style."""
    sty = clean_style(body.get("style"))
    # fonts by name, not "sans-serif": only then a character missing in Arial (superscript minus) comes from the next font
    rc = {"font.size": sty["font_size"], "font.family": FIG_FONTS[sty["font"]],
          "svg.fonttype": "none"}  # SVG text stays editable text
    from matplotlib import rc_context
    with rc_context(rc):
        fig, mimetype, name = _build_figure(body, sty)
        w = sty["width_mm"] / 25.4
        fig.set_size_inches(w, w / sty["aspect"])
        if sty["grid"]:
            for ax in fig.axes:
                ax.grid(True, color="0.9", lw=0.6); ax.set_axisbelow(True)
        try:
            fig.tight_layout()
        except (ValueError, RuntimeError):
            pass
        try:
            data = cs.viz.figure_bytes(fig, name.rsplit(".", 1)[1], dpi=sty["dpi"])
        except (ValueError, RuntimeError) as e:  # e.g. a label the text engine cannot lay out
            raise InputError(f"figure could not be rendered: {e}")
    return data, mimetype, name


def _build_figure(body: dict, sty: dict):
    """Validate a figure request and render it with ``cyanospectra.viz``. Returns (bytes, mimetype, name)."""
    kind, fmt = body.get("kind"), body.get("format", "png")
    if kind not in FIG_KINDS:
        raise InputError("unknown figure kind")
    if fmt not in FIG_FORMATS:
        raise InputError("format must be png or svg")
    title = _text(body.get("title")) or None
    if kind == "curves":
        wl = _grid(body.get("wavelength"))
        raw = body.get("curves")
        if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_SAMPLES:
            raise InputError(f"1-{MAX_SAMPLES} curves expected")
        curves = []
        for i, c in enumerate(raw):
            if not isinstance(c, dict):
                raise InputError("curve must be an object")
            curves.append({"label": _text(c.get("label"), 80), "y": _vec(c.get("y"), wl.size, f"curve {i + 1}"),
                           "color": _color(c.get("color")), "dash": int(_num(c.get("dash"), 0, 3, 0)), "thin": bool(c.get("thin")),
                           "sd": _vec(c["sd"], wl.size, f"SD of curve {i + 1}") if c.get("sd") is not None else None})
        y_max = _num(body.get("y_max"), 0.01, 1e6, None) if body.get("y_max") is not None else None
        fig = cs.viz.plot_curves(wl, curves, _text(body.get("x_label")) or "Wavelength (nm)",
                                 _text(body.get("y_label")) or "Absorbance", title, bool(body.get("zero_line")),
                                 y_max=y_max, line_width=sty["line_width"], sd_alpha=sty["sd_alpha"],
                                 legend=sty["legend"])
    elif kind == "deconvolution":
        r = body.get("result")
        if not isinstance(r, dict):
            raise InputError("result missing")
        wl = _grid(r.get("wavelength"))
        comps = r.get("components")
        if not isinstance(comps, dict) or len(comps) > MAX_FIG_COMPONENTS:
            raise InputError(f"at most {MAX_FIG_COMPONENTS} components")
        res = {"wavelength": wl, "method": "NNLS" if r.get("method") == "nnls" else "Gaussian",
               "fit": {"r2": _f((r.get("fit") or {}).get("r2"))},
               "components": {_clean_name(k, 40): _vec(v, wl.size, f"component {_clean_name(k, 40)}")
                              for k, v in comps.items()}}
        for k in ("observed", "fitted", "residual", "baseline"):
            res[k] = _vec(r.get(k), wl.size, k)
        fr = body.get("fit_range")
        if isinstance(fr, list) and len(fr) == 2:
            res["fit_range"] = [_num(fr[0], *WL_LIMITS, float(wl[0])), _num(fr[1], *WL_LIMITS, float(wl[-1]))]
        fig = cs.viz.plot_deconvolution(res, title=title)
    else:
        labels = body.get("labels")
        if not isinstance(labels, list) or not 1 <= len(labels) <= MAX_SAMPLES:
            raise InputError(f"1-{MAX_SAMPLES} groups expected")
        n = len(labels)
        means, sds = _vec(body.get("means"), n, "means"), _vec(body.get("sds"), n, "sds")
        pts = body.get("points") or []
        if not isinstance(pts, list) or len(pts) not in (0, n):
            raise InputError("points must have one list per group")
        points = [list(_vec(p, len(p), "points")) if isinstance(p, list) and len(p) <= MAX_SAMPLES else []
                  for p in pts]
        fig = cs.viz.plot_group_bars([_text(x, 40) for x in labels], list(means), list(sds),
                                     points, "\n".join(_text(x) for x in str(body.get("y_label") or "").split("\n")[:2]), _bar_colors(body, n),
                                     title)
    return fig, FIG_FORMATS[fmt], f"absorption_{kind}.{fmt}"


def _error(msg, code=400):
    return jsonify({"status": "error", "error": msg}), code


def _json_field(name):
    raw = request.form.get(name)
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        raise InputError(f"'{name}' is not valid JSON")


# --------------------------------------------------------------------------- routes
@absorption_bp.route("/absorption")
def absorption_page():
    cal = calibration_payload()
    
    try:        # fitted Chl a Soret flattening of the shipped library (stands in for the package effect)
        soret = float(cs.get_library("synechocystis").select("Chl")["transform"]["chl_soret_scale"])
    except (KeyError, TypeError, ValueError):
        soret = None
    # numbers quoted in the validation text: from the shipped calibration points, never typed into the template
    pts = (cal.get("synechocystis") or {}).get("points") or []
    cal_info = {"car_factor": (cal.get("synechocystis") or {}).get("amplitude_factor_car"), "soret_scale": soret,
                "n_spectra": len(pts), "n_cultures": len({p["sample"].rsplit("_", 1)[0] for p in pts}),
                "min_r": VALIDATED_MIN_R, "max_bias": VALIDATED_MAX_BIAS,
                "error": cal.get("percent") or {}, "car_chl": interpretation_info(cal)}
    return render_template("absorption_spectra.html", validation=validation_summary("synechocystis"), cal_info=cal_info,
                           cite=cite, cyanospectra_link=cyanospectra_link, chl_ratio_limit=extracts.CHL_CONTAMINATION_RATIO,
                           fit_range=fit_range_info(),
                           references=reference_list(), references_js=references_js(),
                           validation_gauss=validation_summary("synechocystis", "gaussian"),
                           default_bands=default_bands(), pigmentation=pigmentation_payload(),
                           pigments=pigments_payload(), library_options=LIBRARY_OPTIONS,
                           example=example_files(),
                           extract_equations={k: extracts.equation_info(k, turbidity_nm=TURBIDITY[DEFAULTS["turbidity"]])
                                              for k in ("chl_car", "pbs")},
                           solvents={s: extracts.equation_info("chl_car", q, TURBIDITY[DEFAULTS["turbidity"]])
                                     for s, q in extracts.SOLVENT_EQUATION.items()},
                           chl_factors=[e["chl_factor"] for e in extracts.CHL_CAR_EQUATIONS.values()])


def pigments_payload() -> dict:
    """Pigment order, labels, colours and band-editor start positions for the page (single source:
    cyanospectra.pigments)."""
    P = cs.pigments
    return {"order": list(P.PIGMENTS), "labels": dict(P.LABELS), "colors": dict(P.COLORS),
            "band_start": dict(P.BAND_START)}


# a check quantity counts as reliable when tool / HPLC is within these bounds (and r >= CHECK_MIN_R if n >= 3)
CHECK_RATIO = (0.75, 1.33)
CHECK_MIN_R = 0.8
CHECK_MIN_N = 3


def pigmentation_check(pigmentation: str) -> list:
    """Agreement of the default fit with HPLC for this pigmentation (Clementson & Wojtasiewicz 2019 cultures,
    cyanospectra.algae report): [{quantity, n, ratio, r, status: ok | poor | few}]."""
    L = cs.pigments.LABELS
    out = []
    for q, v in cs.algae.validation_note(pigmentation).items():
        num = q.split("/")[0].split(" (")[0]
        if q.startswith("Chl a ("):
            label = "Chl a (absolute)"
        elif num == "Car" and {"Fuco", "Perid"} & set(cs.pigments.PIGMENTATION[pigmentation]):
            label = "Other carotenoids / Chl a"
        else:
            label = f"{L.get(num, num)} / Chl a"
        ratio, r, n = v["median_pred_over_obs"], v.get("pearson_r"), v["n"]
        if n < CHECK_MIN_N:
            status = "few"          # too few cultures to judge
        elif CHECK_RATIO[0] <= ratio <= CHECK_RATIO[1] and (r is None or r >= CHECK_MIN_R):
            status = "ok"
        else:
            status = "poor"
        out.append({"quantity": label, "n": n, "ratio": ratio, "r": r, "status": status})
    return out


def pigmentation_payload() -> dict:
    """Pigmentation choices for the page (single source: cyanospectra.pigments)."""
    P = cs.pigments
    return {k: {"pigments": list(P.PIGMENTATION[k]), "ratios": list(P.PIGMENTATION_RATIOS[k]),
                "label": P.PIGMENTATION_LABELS[k], "group": P.PIGMENTATION_GROUPS[k],
                "examples": P.PIGMENTATION_EXAMPLES[k], "note": P.PIGMENTATION_NOTES[k], "libraries": list(PIGMENTATION_LIBRARIES[k]),
                "check": pigmentation_check(k)}
            for k in P.PIGMENTATION}


@absorption_bp.route("/api/absorption_reference")
def absorption_reference():
    """Reference spectra of a built-in library for the Deconvolution tab (no user data involved)."""
    name = request.args.get("library", "")
    if name not in LIBRARIES:
        return jsonify({"status": "error", "error": "unknown library"}), 400
    return jsonify({"status": "ok", "reference": reference_payload(name)})


_CALIBRATION_CACHE: dict = {}
CAL_PHASE_SHOWN = "1"        # Synechocystis cultures in the calibration plot (js_absorption_spectra.js uses the same)


def _percent_errors(cal: dict) -> dict:
    """Errors in percent, 100 (estimate / measured - 1), for the page text and the plots (one source for both):
    {quantity: {n, median, median_abs, min, max, max_abs}}."""
    def stats(pairs):
        e = np.array([100.0 * (a / b - 1.0) for a, b in pairs if a is not None and b])
        return None if not e.size else {"n": int(e.size), "median": float(np.median(e)), "median_abs": float(np.median(np.abs(e))),
                                        "min": float(e.min()), "max": float(e.max()), "max_abs": float(np.abs(e).max())}
    alg = (cal.get("algae") or {}).get("points") or []
    syn = (cal.get("synechocystis") or {}).get("points") or []
    return {"chl": stats([p["chl"] for p in alg if p.get("chl")]),
            "chl_cyano": stats([p["chl"] for p in alg if p.get("chl") and p.get("class") == "Cyanophyceae"]),
            "marker_ratio": stats([p["marker_ratio"] for p in alg if p.get("marker_ratio")]),
            "syn_chl": stats([(p["whole"]["Chl"], p["extract"].get("Chl")) for p in syn if p["phase"] == CAL_PHASE_SHOWN]),
            "syn_car_chl": stats([(p["ratios_whole"]["Car/Chl"], p["ratios_extract"].get("Car/Chl")) for p in syn])}


def interpretation_info(cal: dict) -> dict:
    """Example numbers of the "How to interpret the results" card: mean Car/Chl per condition and growth phase,
    whole cells and extracts, from the shipped points (HL = high light, low CO2; LH = low light, high CO2)."""
    out = {}
    for cond in ("HL", "LH"):
        for phase in ("1", "2"):
            q = [p for p in (cal.get("synechocystis") or {}).get("points") or [] if p["condition"] == cond and p["phase"] == phase]
            if q:
                out[cond + phase] = {k: float(np.mean([p[src]["Car/Chl"] for p in q]))
                                     for k, src in (("whole", "ratios_whole"), ("extract", "ratios_extract"))}
    return out


def calibration_payload() -> dict:
    """Points behind the validation table (Synechocystis, cross-validated, build_reference.calibration_points) and
    the independent algae check (Clementson & Wojtasiewicz 2019, algae.cw2019b_points). Shipped data only."""
    if not _CALIBRATION_CACHE:
        from .cyanospectra import algae, build_reference
        syn = {}
        if build_reference.POINTS_PATH.is_file():
            syn = json.loads(build_reference.POINTS_PATH.read_text(encoding="utf-8"))
        _CALIBRATION_CACHE.update({"synechocystis": syn, "algae": algae.cw2019b_points("nnls")})
        _CALIBRATION_CACHE["percent"] = _percent_errors(_CALIBRATION_CACHE)
    return _CALIBRATION_CACHE


@absorption_bp.route("/api/absorption_calibration")
@limiter.limit("30 per minute")
def absorption_calibration():
    """Calibration plots of the reference-spectra fit (no user data involved)."""
    return jsonify({"status": "ok", **calibration_payload()})


@absorption_bp.route("/absorption_spectra")
def absorption_redirect():
    return redirect(url_for("absorption_spectra.absorption_page"), 301)


@absorption_bp.route("/api/absorption_process", methods=["POST"])
@limiter.limit("30 per minute")
def absorption_process():
    """Multipart: files[] and/or text, mode, settings (JSON), sample_settings (JSON)."""
    try:
        mode = request.form.get("mode", "whole")
        if mode not in MODES and mode != "auto":
            raise InputError("unknown mode")
        settings = clean_settings(_json_field("settings"))
        sample_settings = _sample_settings(_json_field("sample_settings"))
        sp = parse_request_spectra(mode)
        if len(sp["samples"]) > MAX_SAMPLES:
            raise InputError(f"At most {MAX_SAMPLES} samples per analysis.")
        auto = mode == "auto"
        if auto:
            mode = detect_mode(sp)
        if settings["uncertainty_n"] * len(sp["samples"]) > MAX_UNC_WORK:
            raise InputError("Too many uncertainty draws for this many samples; lower n.")
        fit = request.form.get("fit", "true") != "false"
        result = run_mode(mode, sp, settings, sample_settings, fit=fit)
        result["measurement_check"]["auto"] = auto
        result["spectra"] = spectra_payload(sp)
        result["status"] = "ok"
        return jsonify(result)
    except InputError as e:
        return _error(str(e))
    except Exception:
        import traceback
        traceback.print_exc()
        return _error("An internal error occurred while analysing the spectra.", 500)


@absorption_bp.route("/api/absorption_analyze", methods=["POST"])
@limiter.limit("60 per minute")
def absorption_analyze():
    """JSON: {mode, spectra, settings, sample_settings, include} -> re-run without re-uploading."""
    try:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise InputError("JSON body expected")
        mode = body.get("mode", "whole")
        if mode not in MODES:
            raise InputError("unknown mode")
        settings = clean_settings(body.get("settings"))
        sp = _validate_spectra_json(body.get("spectra"))
        include = body.get("include")
        include = {_clean_name(n) for n in include} if isinstance(include, list) else None
        n = len(include) if include is not None else len(sp["samples"])
        if settings["uncertainty_n"] * n > MAX_UNC_WORK:
            raise InputError("Too many uncertainty draws for this many samples; lower n.")
        result = run_mode(mode, sp, settings, _sample_settings(body.get("sample_settings")), include,
                          fit=body.get("fit", True) is not False)
        result["status"] = "ok"
        return jsonify(result)
    except InputError as e:
        return _error(str(e))
    except Exception:
        import traceback
        traceback.print_exc()
        return _error("An internal error occurred while analysing the spectra.", 500)


@absorption_bp.route("/api/absorption_manual", methods=["POST"])
@limiter.limit("600 per minute")     # the sliders call it while dragging (one request in flight at a time)
def absorption_manual():
    """JSON: {spectra (the sample, + blanks), settings, sample, params: {method, amounts|shapes|bands, baseline}}
    -> the sample's result assembled from the parameters (Adjust panel, manual sliders); nothing is optimised."""
    try:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise InputError("JSON body expected")
        settings = clean_settings(body.get("settings"))
        settings["uncertainty_n"] = 0
        sp = _validate_spectra_json(body.get("spectra"))
        name = _clean_name(body.get("sample") or "")
        if name not in sp["samples"]:
            raise InputError("sample not found")
        method, params = clean_manual(body.get("params"), settings)
        result = analyze_whole(sp, settings, include={name}, manual={name: (method, params)})
        if method not in result["samples"].get(name, {}):
            fail = next((f["message"] for f in result["qc"] if f.get("code") == "FIT_FAILED"), "manual fit failed")
            raise InputError(fail)
        result["status"] = "ok"
        return jsonify(result)
    except InputError as e:
        return _error(str(e))
    except Exception:
        import traceback
        traceback.print_exc()
        return _error("An internal error occurred while evaluating the manual fit.", 500)


@absorption_bp.route("/api/absorption_validate", methods=["POST"])
@limiter.limit("30 per minute")
def absorption_validate():
    """JSON: {whole: <whole-cell result ratios>, chl_car: <extract result>, pbs: <extract result>}.

    Matches samples by name and compares whole-cell ratios with extract ratios (per mL culture)."""
    try:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise InputError("JSON body expected")
        return jsonify({"status": "ok", **validate_payload(body)})
    except InputError as e:
        return _error(str(e))
    except Exception:
        import traceback
        traceback.print_exc()
        return _error("An internal error occurred during validation.", 500)


@absorption_bp.route("/api/absorption_spectra_view", methods=["POST"])
@limiter.limit("60 per minute")
def absorption_spectra_view():
    """JSON: {spectra, settings (blank, grouping), view, include} -> processed spectra for display."""
    try:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise InputError("JSON body expected")
        sp = _validate_spectra_json(body.get("spectra"))
        include = body.get("include")
        include = {_clean_name(n) for n in include} if isinstance(include, list) else None
        out = spectra_view(sp, clean_settings(body.get("settings")), clean_view(body.get("view")), include)
        return jsonify({"status": "ok", **out})
    except InputError as e:
        return _error(str(e))
    except Exception:
        import traceback
        traceback.print_exc()
        return _error("An internal error occurred while processing the spectra.", 500)


@absorption_bp.route("/api/absorption_figure", methods=["POST"])
@limiter.limit("30 per minute")
def absorption_figure():
    """JSON figure request (see ``build_figure``) -> PNG (150/300/600 dpi, default 300) or SVG download."""
    try:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise InputError("JSON body expected")
        data, mimetype, name = build_figure(body)
        return send_file(io.BytesIO(data), mimetype=mimetype, as_attachment=True, download_name=name)
    except InputError as e:
        return _error(str(e))
    except Exception:
        import traceback
        traceback.print_exc()
        return _error("An internal error occurred while drawing the figure.", 500)


def _f(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return math.nan
    return x if math.isfinite(x) else math.nan


MIN_CALIBRATION = 3          # paired samples per pigment
CALIBRATED_PIGMENTS = {"Chl": ("chl_car", "Chl a"), "Car": ("chl_car", "Car"), "PC": ("pbs", "PC"), "APC": ("pbs", "APC")}
CALIBRATED_RATIOS = {"Car/Chl": (("Car",), "Chl"), "APC/PC": (("APC",), "PC"), "PC/Chl": (("PC",), "Chl"),
                     "PBS/Chl": (("PC", "APC"), "Chl")}


def _errors(pred, true) -> np.ndarray:
    return np.abs(np.asarray(pred, float) / np.asarray(true, float) - 1.0)


def calibrate(whole: dict, extract: dict, groups: dict | None = None) -> dict:
    """Factors that convert whole-cell concentrations into extract concentrations of the same cultures.

    whole, extract: {sample: {pigment: ug per mL culture}}; groups: {sample: group}. One factor per pigment = median of
    extract / whole. Its error is tested by leaving out one group at a time (one sample at a time with fewer than three
    groups) and predicting the samples left out with the factor of the others: replicates of one culture are not
    independent, so they must be left out together. A factor corrects the scale; whether the spectra follow the
    differences between the samples is a separate question ('resolves'): the 95% confidence interval of the correlation
    with the extracts must be above zero, counting groups, not replicates (never met with fewer than four). The error
    cannot answer it, because it is small whenever the samples are alike. Calibrated ratios are quotients of the calibrated
    concentrations; the page shows calibrated values only where they are closer to the extracts than the original ones
    ('improves'; not self-evident for ratios). Errors are medians (and maxima) of |predicted / extract - 1|."""
    groups = groups or {}
    unit = {n: groups.get(n) or n for n in whole}
    data, skipped, out = {}, {}, {"pigments": {}, "ratios": {}}
    for p in CALIBRATED_PIGMENTS:
        pairs = {n: (_f(whole[n].get(p)), _f((extract.get(n) or {}).get(p))) for n in whole}
        both = {n: v for n, v in pairs.items() if all(map(math.isfinite, v))}
        ok = {n: v for n, v in both.items() if min(v) > 0}
        skipped[p] = len(both) - len(ok)            # not detected in the fit or in the extract: no factor
        if len(ok) >= MIN_CALIBRATION:
            data[p] = ok
        elif both:
            out["pigments"][p] = {"n": len(ok), "n_not_positive": skipped[p]}
    by_group = len({unit[n] for ok in data.values() for n in ok}) >= MIN_CALIBRATION \
        and all(len({unit[n] for n in ok}) >= MIN_CALIBRATION for ok in data.values())
    left = unit if by_group else {n: n for n in whole}
    factor = lambda p, without=None: float(np.median([e / w for n, (w, e) in data[p].items() if left[n] != without]))  # noqa: E731

    def tested(names, w, e, predict):
        """Leave-one-out predictions of e (extract) from w (whole cells) and their errors."""
        rows = [{"sample": n, "group": groups.get(n) or None, "whole": w[n], "extract": e[n], "predicted": predict(n)} for n in names]
        for x in rows:
            x["error"] = x["predicted"] / x["extract"] - 1.0
        true = [x["extract"] for x in rows]
        x, n_groups = [w[n] for n in names], len({left[n] for n in names})
        loo, before = _errors([row["predicted"] for row in rows], true), float(np.median(_errors(x, true)))
        r = float(np.corrcoef(x, true)[0, 1]) if np.std(x) > 0 and np.std(true) > 0 else math.nan
        ci = fisher_ci(r, n_groups)
        return {"n": len(rows), "n_groups": n_groups, "before": _r(before), "loo_median": _r(np.median(loo)), "loo_max": _r(loo.max()),
                "improves": bool(np.median(loo) < before), "r": _r(r) if math.isfinite(r) else None,
                "r_ci": [_r(v) for v in ci] if ci else None, "resolves": bool(ci and ci[0] > 0),
                "rows": [{k: _r(v) if isinstance(v, float) else v for k, v in x.items()} for x in rows]}

    for p, ok in data.items():
        w, e = {n: v[0] for n, v in ok.items()}, {n: v[1] for n, v in ok.items()}
        f = np.array([e[n] / w[n] for n in ok])
        out["pigments"][p] = {**tested(list(ok), w, e, lambda n: w[n] * factor(p, left[n])), "factor": _r(factor(p)),
                              "min": _r(f.min()), "max": _r(f.max()), "cv": _r(np.std(f, ddof=1) / np.mean(f)),
                              "n_not_positive": skipped[p]}
    for q, (num, den) in CALIBRATED_RATIOS.items():
        if not all(p in data for p in (*num, den)):
            continue
        names = [n for n in whole if all(n in data[p] for p in (*num, den))]
        if len({left[n] for n in names}) < MIN_CALIBRATION:
            continue
        ratio = lambda n, k, f=lambda p: 1.0: sum(data[p][n][k] * f(p) for p in num) / (data[den][n][k] * f(den))  # noqa: E731
        out["ratios"][q] = {**tested(names, {n: ratio(n, 0) for n in names}, {n: ratio(n, 1) for n in names},
                                     lambda n: ratio(n, 0, lambda p: factor(p, left[n]))), "parts": [list(num), den]}
    out["left_out"] = "group" if by_group and any(groups.get(n) for ok in data.values() for n in ok) else "sample"
    return out


def validate_payload(body: dict) -> dict:
    whole = body.get("whole") or {}
    cc = body.get("chl_car") or {}
    pb = body.get("pbs") or {}
    if not isinstance(whole, dict) or not whole:
        raise InputError("whole-cell ratios missing")
    if len(whole) > MAX_SAMPLES:
        raise InputError(f"at most {MAX_SAMPLES} samples")
    ext = {}
    row = lambda d, n: d.get(n) if isinstance(d, dict) and isinstance(d.get(n), dict) else {}  # noqa: E731
    for n in whole:
        c, p = row(cc, n), row(pb, n)
        chl, car = _f(c.get("Chl a")), _f(c.get("Car"))
        pc, apc = _f(p.get("PC")), _f(p.get("APC"))
        r = {}
        if chl > 0 and math.isfinite(car):
            r["Car/Chl"] = car / chl
        if pc > 0 and math.isfinite(apc):
            r["APC/PC"] = apc / pc
        if chl > 0 and math.isfinite(pc):
            r["PC/Chl"] = pc / chl
            if math.isfinite(apc):
                r["PBS/Chl"] = (pc + apc) / chl
        if r:
            ext[_clean_name(n)] = r
    pairs = {}
    for k in ("Car/Chl", "APC/PC", "PC/Chl", "PBS/Chl"):
        rows = []
        for n, wr in whole.items():
            n = _clean_name(n)
            a, b = _f(wr.get(k) if isinstance(wr, dict) else None), _f(ext.get(n, {}).get(k))
            if math.isfinite(a) and math.isfinite(b):
                rows.append({"sample": n, "whole": a, "extract": b})
        stats = {}
        if len(rows) >= 3:
            a = np.array([r["whole"] for r in rows])
            b = np.array([r["extract"] for r in rows])
            stats = {"n": len(rows), "pearson_r": _r(np.corrcoef(a, b)[0, 1]) if np.std(a) > 0 and np.std(b) > 0 else None,
                     "median_ratio": _r(np.median(a / b)) if np.all(b != 0) else None,
                     "median_abs_rel_error": _r(np.median(np.abs(a - b) / np.abs(b))) if np.all(b != 0) else None}
        pairs[k] = {"rows": rows, "stats": stats}
    return {"pairs": pairs, "n_matched": len(ext), "calibration": _calibration(body, cc, pb)}


def _calibration(body: dict, cc: dict, pb: dict) -> dict:
    """Calibration from the culture concentrations the page sends: only samples whose volumes, dilutions and path lengths
    were entered (whole cells and extract)."""
    conc, groups = body.get("conc"), body.get("groups")
    if not isinstance(conc, dict) or not conc:
        return {}
    if len(conc) > MAX_SAMPLES:
        raise InputError(f"at most {MAX_SAMPLES} samples")
    src = {"chl_car": cc, "pbs": pb}
    row = lambda d, n: d.get(n) if isinstance(d, dict) and isinstance(d.get(n), dict) else {}  # noqa: E731
    whole = {_clean_name(n): {p: v.get(p) for p in CALIBRATED_PIGMENTS} for n, v in conc.items() if isinstance(v, dict)}
    extract = {_clean_name(n): {p: row(src[m], n).get(k) for p, (m, k) in CALIBRATED_PIGMENTS.items()} for n in conc}
    groups = {_clean_name(n): _clean_name(g) for n, g in groups.items() if g} if isinstance(groups, dict) else {}
    return calibrate(whole, extract, groups)
