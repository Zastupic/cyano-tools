"""Nominal in vivo pigment bands (from the project overview table).

Each band is (centre_nm, fwhm_nm, relative_height). Relative heights only fix the
shape of a pigment inside the model; the absolute amount of a pigment is its total
band area (absorbance * nm).
"""
from __future__ import annotations
import math

PIGMENTS = ("Chl", "Chlb", "Chlc", "Chld", "Chlf", "Car", "Fuco", "Perid", "PE", "PC", "APC")
PBS_PIGMENTS = ("PC", "APC", "PE")
LABELS = {"Chl": "Chl a", "Chlb": "Chl b", "Chlc": "Chl c", "Chld": "Chl d", "Chlf": "Chl f", "Car": "Carotenoids",
          "Fuco": "Fucoxanthin", "Perid": "Peridinin", "PE": "Phycoerythrin", "PC": "Phycocyanin",
          "APC": "Allophycocyanin"}
# plot colours (screen and figures; CyanoTools)
COLORS = {"Chl": "#2e8b57", "Chlb": "#7a9a01", "Chlc": "#57a773", "Chld": "#0f766e", "Chlf": "#7c5c2e",
          "Car": "#c98a00", "Fuco": "#a0522d", "Perid": "#e4572e", "PE": "#d6455d", "PC": "#3b7dd8", "APC": "#a0399b"}
# pigments a fit uses only when the pigmentation asks for them (2026-12-24: algal groups)
ON_REQUEST = ("Chlb", "Chlc", "Chld", "Chlf", "Fuco", "Perid")

# Pigmentation of the organism (CyanoTools; as the 77 K tool's Chl / Chl+PC / Chl+PC+PE switch):
# which pigments a whole-cell fit may use. One definition for both methods, the ratios and the UI.
# Pigment sets: Wright & Jeffrey 2005 (Hdb Env Chem 2N:71, doi:10.1007/698_2_003) and Roy et al. 2011
# (Phytoplankton Pigments, doi:10.1017/CBO9780511732263); see docs/absorption_spectra.md.
PIGMENTATION = {
    "pbs": ("Chl", "Car", "PC", "APC"),               # cyanobacteria (default)
    "pbs_pe": ("Chl", "Car", "PC", "APC", "PE"),      # cyanobacteria with phycoerythrin
    "chld": ("Chl", "Chld", "Car", "PC", "APC"),      # Acaryochloris
    "chlf": ("Chl", "Chlf", "Car", "PC", "APC"),      # far-red light photoacclimated cyanobacteria
    "red": ("Chl", "Car", "PE", "PC", "APC"),         # red algae (no Chl b / c)
    "crypto": ("Chl", "Chlc", "Car", "PE"),           # cryptophytes (lumenal PE, no APC / phycobilisomes)
    "diatom": ("Chl", "Chlc", "Car", "Fuco"),         # diatoms, brown algae
    "hapto": ("Chl", "Chlc", "Car", "Fuco"),          # haptophytes (Fuco = fucoxanthin + 19'-acyloxy-fucoxanthins)
    "dino": ("Chl", "Chlc", "Car", "Perid"),          # peridinin dinoflagellates
    "green": ("Chl", "Chlb", "Car"),                  # green algae, plants
    "euglena": ("Chl", "Chlb", "Car"),                # euglenophytes
    "eustig": ("Chl", "Car"),                         # eustigmatophytes (Chl a only)
    "chl_car": ("Chl", "Car"),                        # no phycobilisomes, no Chl b
}
DEFAULT_PIGMENTATION = "pbs"
# what the user picks: organism group + the pigments fitted (abbreviations as in the plots)
PIGMENTATION_LABELS = {
    "pbs": "Cyanobacteria (Chl a, Car, PC, APC)",
    "pbs_pe": "Cyanobacteria with phycoerythrin (Chl a, Car, PC, APC, PE)",
    "chld": "Cyanobacteria with Chl d, Acaryochloris (Chl a, Chl d, Car, PC, APC)",
    "chlf": "Far-red light cyanobacteria (Chl a, Chl f, Car, PC, APC)",
    "red": "Red algae (Chl a, Car, PE, PC, APC)",
    "crypto": "Cryptophytes (Chl a, Chl c, Car, PE)",
    "diatom": "Diatoms and brown algae (Chl a, Chl c, Car, Fucoxanthin)",
    "hapto": "Haptophytes (Chl a, Chl c, Car, Fucoxanthin + 19\u2032-Hex-fucoxanthin)",
    "dino": "Dinoflagellates (Chl a, Chl c, Car, Peridinin)",
    "green": "Green algae and plants (Chl a, Chl b, Car)",
    "euglena": "Euglenophytes (Chl a, Chl b, Car)",
    "eustig": "Eustigmatophytes, e.g. Nannochloropsis (Chl a, Car)",
    "chl_car": "No phycobilisomes or Chl b, e.g. PBS-less mutants (Chl a, Car)",
}
# lineage heading the choice is listed under (optgroup), and examples (tooltip / hint)
PIGMENTATION_GROUPS = {"pbs": "Cyanobacteria", "pbs_pe": "Cyanobacteria", "chld": "Cyanobacteria",
                       "chlf": "Cyanobacteria", "red": "Algae with phycobiliproteins",
                       "crypto": "Algae with phycobiliproteins", "diatom": "Algae with Chl c",
                       "hapto": "Algae with Chl c", "dino": "Algae with Chl c", "green": "Green lineage",
                       "euglena": "Green lineage", "eustig": "Other", "chl_car": "Other"}
# typical organisms per pigmentation; *genus* is shown in italics on the page
PIGMENTATION_EXAMPLES = {
    "pbs": "*Synechocystis*, *Synechococcus elongatus*, *Arthrospira* (Spirulina)",
    "pbs_pe": "*Nostoc*, marine *Synechococcus*, *Trichodesmium*",
    "chld": "*Acaryochloris marina*",
    "chlf": "*Chroococcidiopsis*, *Leptolyngbya*, *Synechococcus* PCC 7335 grown in far-red light",
    "red": "*Porphyridium*, *Porphyra* / *Pyropia* (nori), *Gracilaria*, *Galdieria*",
    "crypto": "*Rhodomonas*, *Cryptomonas*, *Guillardia*",
    "diatom": "*Phaeodactylum*, *Thalassiosira*, *Chaetoceros*; brown algae: kelps, *Fucus*",
    "hapto": "*Emiliania*, *Phaeocystis*, *Isochrysis*, *Pavlova*",
    "dino": "*Symbiodinium*, *Alexandrium*, *Amphidinium*",
    "green": "*Chlamydomonas*, *Chlorella*, *Desmodesmus*, leaves",
    "euglena": "*Euglena gracilis*",
    "eustig": "*Nannochloropsis*, *Microchloropsis*",
    "chl_car": "phycobilisome-less cyanobacterial mutants",
}
# what is approximate for each pigmentation (shown next to the examples); "" = calibrated
PIGMENTATION_NOTES = {
    "pbs": "",
    "pbs_pe": "phycoerythrin spectrum approximate",
    "chld": "Chl d spectrum approximate",
    "chlf": "Chl f spectrum approximate; Chl f absorbs up to ~750 nm: measure to 800 nm and fit to 800 nm",
    "red": "phycoerythrin spectrum approximate",
    "crypto": "phycoerythrin 545 and Chl c spectra approximate",
    "diatom": "Chl c and fucoxanthin spectra approximate",
    "hapto": "Chl c and fucoxanthin spectra approximate",
    "dino": "Chl c and peridinin spectra approximate",
    "green": "Chl b and carotenoid spectra approximate",
    "euglena": "Chl b and carotenoid spectra approximate",
    "eustig": "spectra approximate (not calibrated on these cells)",
    "chl_car": "",
}
# ratios that make sense for each pigmentation (order = display order)
PIGMENTATION_RATIOS = {
    "pbs": ("Car/Chl", "PC/Chl", "APC/PC", "PBS/Chl"),
    "pbs_pe": ("Car/Chl", "PC/Chl", "APC/PC", "PE/PC", "PBS/Chl"),
    "chld": ("Chl d/Chl a", "Car/Chl", "PC/Chl", "APC/PC", "PBS/Chl"),
    "chlf": ("Chl f/Chl a", "Car/Chl", "PC/Chl", "APC/PC", "PBS/Chl"),
    "red": ("Car/Chl", "PE/Chl", "PC/Chl", "APC/PC", "PE/PC", "PBS/Chl"),
    "crypto": ("Chl c/Chl a", "Car/Chl", "PE/Chl"),
    "diatom": ("Fuco/Chl a", "Chl c/Chl a", "Car/Chl"),
    "hapto": ("Fuco/Chl a", "Chl c/Chl a", "Car/Chl"),
    "dino": ("Perid/Chl a", "Chl c/Chl a", "Car/Chl"),
    "green": ("Chl a/b", "Car/Chl"),
    "euglena": ("Chl a/b", "Car/Chl"),
    "eustig": ("Car/Chl",),
    "chl_car": ("Car/Chl",),
}

# reference libraries usable with each pigmentation (the first is the default; cyanospectra.reference.LIBRARIES)
PIGMENTATION_LIBRARIES = {
    "pbs": ("synechocystis", "parametric"), "pbs_pe": ("synechocystis", "parametric"),
    "chld": ("farred", "parametric"), "chlf": ("farred", "parametric"),
    "red": ("red", "parametric"), "crypto": ("crypto", "parametric"),
    "diatom": ("chromista", "parametric"), "hapto": ("chromista", "parametric"), "dino": ("chromista", "parametric"),
    "green": ("green", "parametric"), "euglena": ("green", "parametric"),
    "eustig": ("chromista", "parametric"), "chl_car": ("synechocystis", "parametric", "green"),
}

PIGMENT_BANDS = {
    "Chl": [(435.0, 28.0, 0.85), (678.0, 22.0, 1.00)],
    # Chl b in light-harvesting complexes: Soret ~470 nm, Qy ~650 nm (generic bands only)
    "Chlb": [(470.0, 30.0, 1.00), (650.0, 22.0, 0.45)],
    # 2026-12-24 generic in vivo bands (positions: Bidigare et al. 1990, doi:10.1117/12.21451, for Chl c and the
    # photosynthetic carotenoids; Chl d / f: methanol maxima + the in vivo Chl a red shift)
    "Chlc": [(460.0, 32.0, 1.00), (586.0, 24.0, 0.10), (636.0, 20.0, 0.16)],
    "Chld": [(410.0, 30.0, 0.70), (711.0, 24.0, 1.00)],
    "Chlf": [(415.0, 30.0, 0.85), (722.0, 26.0, 1.00)],
    "Car": [(450.0, 26.0, 0.80), (478.0, 24.0, 1.00), (500.0, 24.0, 0.70)],
    "Fuco": [(465.0, 30.0, 0.80), (500.0, 36.0, 1.00), (540.0, 26.0, 0.45)],
    "Perid": [(470.0, 30.0, 0.70), (500.0, 38.0, 1.00), (535.0, 26.0, 0.45)],
    "PE": [(565.0, 40.0, 0.60)],
    "PC": [(620.0, 48.0, 1.00)],
    "APC": [(650.0, 30.0, 1.00)],
}
# first band of a new free band per pigment (band editor, nm)
BAND_START = {"Chl": 680, "Chlb": 650, "Chlc": 636, "Chld": 711, "Chlf": 722, "Car": 480, "Fuco": 500,
              "Perid": 500, "PE": 565, "PC": 620, "APC": 650}
# bands that may be dropped during model selection
OPTIONAL_BANDS = ("Car_500", "PE_565")


def band_name(pigment: str, centre: float) -> str:
    return f"{pigment}_{int(round(centre))}"


def default_model_pigments(available) -> list:
    """Pigments a fit uses when no pigmentation is given: everything the library has, except
    - the on-request pigments (Chl b, c, d, f, fucoxanthin, peridinin) in a library that also has phycobilins
      (the generic library carries every pigment; they are then only fitted when the pigmentation asks for
      them, so a cyanobacterial fit is unchanged), and
    - peridinin when fucoxanthin is available (one photosynthetic carotenoid per organism: their in vivo
      spectra are nearly the same)."""
    av = [p for p in PIGMENTS if p in available]
    pbs = any(q in av for q in PBS_PIGMENTS)
    out = [p for p in av if not (p in ON_REQUEST and pbs)]
    return [p for p in out if not (p == "Perid" and "Fuco" in out)]


# pigments whose generic bands are used when no pigmentation is given (Chl b only on request, so the
# default band set of a cyanobacterial fit is unchanged)
DEFAULT_BAND_PIGMENTS = ("Chl", "Car", "PE", "PC", "APC")


def nominal_bands(pigments=None) -> list:
    """List of band dicts with name, pigment, centre, fwhm, rel_height, area_fraction.
    pigments: which pigments' bands (default DEFAULT_BAND_PIGMENTS)."""
    out = []
    keep = DEFAULT_BAND_PIGMENTS if pigments is None else tuple(pigments)
    for pig in [p for p in PIGMENTS if p in keep]:
        raw = PIGMENT_BANDS[pig]
        areas = [h * f * math.sqrt(math.pi / (4 * math.log(2))) for _, f, h in raw]
        tot = sum(areas)
        for (c, f, h), a in zip(raw, areas):
            out.append({"name": band_name(pig, c), "pigment": pig, "centre": c, "fwhm": f,
                        "rel_height": h, "area_fraction": a / tot})
    out.sort(key=lambda b: b["centre"])
    return out
