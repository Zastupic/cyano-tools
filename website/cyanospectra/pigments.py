"""Nominal in vivo pigment bands (from the project overview table).

Each band is (centre_nm, fwhm_nm, relative_height). Relative heights only fix the
shape of a pigment inside the model; the absolute amount of a pigment is its total
band area (absorbance * nm).
"""
from __future__ import annotations
import math

PIGMENTS = ("Chl", "Chlb", "Car", "PE", "PC", "APC")
PBS_PIGMENTS = ("PC", "APC", "PE")
LABELS = {"Chl": "Chl a", "Chlb": "Chl b", "Car": "Carotenoids", "PE": "Phycoerythrin",
          "PC": "Phycocyanin", "APC": "Allophycocyanin"}

# Pigmentation of the organism (CyanoTools; as the 77 K tool's Chl / Chl+PC / Chl+PC+PE switch):
# which pigments a whole-cell fit may use. One definition for both methods, the ratios and the UI.
PIGMENTATION = {
    "pbs": ("Chl", "Car", "PC", "APC"),               # cyanobacteria (default)
    "pbs_pe": ("Chl", "Car", "PC", "APC", "PE"),      # cyanobacteria / red algae with phycoerythrin
    "green": ("Chl", "Chlb", "Car"),                  # green algae, plants
    "chl_car": ("Chl", "Car"),                        # no phycobilisomes, no Chl b
}
DEFAULT_PIGMENTATION = "pbs"
# what the user picks: organism group + the pigments fitted (abbreviations as in the plots)
PIGMENTATION_LABELS = {"pbs": "Cyanobacteria (Chl a, Car, PC, APC)",
                       "pbs_pe": "Cyanobacteria with phycoerythrin (Chl a, Car, PC, APC, PE)",
                       "chl_car": "No phycobilisomes or Chl b, e.g. PBS-less mutants (Chl a, Car)",
                       "green": "Green algae and plants (Chl a, Chl b, Car)"}
# lineage heading the choice is listed under (optgroup), and examples (tooltip)
PIGMENTATION_GROUPS = {"pbs": "Cyanobacteria", "pbs_pe": "Cyanobacteria", "chl_car": "Other",
                       "green": "Green lineage"}
PIGMENTATION_EXAMPLES = {"pbs": "e.g. Synechocystis, Synechococcus elongatus, Arthrospira",
                         "pbs_pe": "e.g. Nostoc, marine Synechococcus; the PE spectrum is approximate",
                         "chl_car": "e.g. phycobilisome-less cyanobacterial mutants",
                         "green": "e.g. Chlamydomonas, Chlorella, leaves; approximate spectra"}
# ratios that make sense for each pigmentation (order = display order)
PIGMENTATION_RATIOS = {
    "pbs": ("Car/Chl", "PC/Chl", "APC/PC", "PBS/Chl"),
    "pbs_pe": ("Car/Chl", "PC/Chl", "APC/PC", "PE/PC", "PBS/Chl"),
    "chl_car": ("Car/Chl",),
    "green": ("Chl a/b", "Car/Chl"),
}

PIGMENT_BANDS = {
    "Chl": [(435.0, 28.0, 0.85), (678.0, 22.0, 1.00)],
    # Chl b in light-harvesting complexes: Soret ~470 nm, Qy ~650 nm (generic bands only)
    "Chlb": [(470.0, 30.0, 1.00), (650.0, 22.0, 0.45)],
    "Car": [(450.0, 26.0, 0.80), (478.0, 24.0, 1.00), (500.0, 24.0, 0.70)],
    "PE": [(565.0, 40.0, 0.60)],
    "PC": [(620.0, 48.0, 1.00)],
    "APC": [(650.0, 30.0, 1.00)],
}
# bands that may be dropped during model selection
OPTIONAL_BANDS = ("Car_500", "PE_565")


def band_name(pigment: str, centre: float) -> str:
    return f"{pigment}_{int(round(centre))}"


def default_model_pigments(available) -> list:
    """Pigments a fit uses when no pigmentation is given: everything the library has, except Chl b in a
    library that also has phycobilins (the generic library carries every pigment; Chl b is then only fitted
    when the pigmentation asks for it, so a cyanobacterial fit is unchanged)."""
    av = [p for p in PIGMENTS if p in available]
    return [p for p in av if not (p == "Chlb" and any(q in av for q in PBS_PIGMENTS))]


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
