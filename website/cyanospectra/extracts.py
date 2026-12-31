"""Pigment concentrations from extract spectra (fixed-wavelength equations).

Single source of truth for every extract coefficient in CyanoTools: the extract modes, the
validation of whole-cell fits and the mass-specific reference library all read the constants
from here.

Equations
---------
Chl a and carotenoids, methanol extract (Zavrel, Sinetova & Cerveny 2015, Bio-protocol 5(9): e1467,
doi:10.21769/BioProtoc.1467; Chl a after Ritchie 2006, carotenoids after Wellburn 1994):
    Chl a [ug/mL] = 12.9447 * (A665 - A720)
    Car   [ug/mL] = (1000 * (A470 - A720) - 2.86 * Chl a) / 221

Other solvents (Chl a, carotenoids; organisms with Chl a as the only chlorophyll): CHL_CAR_EQUATIONS below. Every
coefficient was read from the original papers (Ritchie 2006 Table 2; Wellburn 1994 Tables 3, 4 and p. 312; Lichtenthaler &
Buschmann 2001 Table F4.3.1 and the equations on p. F4.3.6); where a paper gives a specific absorption coefficient alpha
(L g-1 cm-1), Chl a [ug/mL] = 1000 / alpha * A.

Phycobiliproteins, aqueous extract (Bennett & Bogorad 1973, J Cell Biol 58: 419-435,
doi:10.1083/jcb.58.2.419), concentrations in mg/mL (reported here in ug/mL):
    PC  = (A615 - 0.474 * A652) / 5.34
    APC = (A652 - 0.208 * A615) / 5.09
    PE  = (A562 - 2.41 * PC - 0.849 * APC) / 9.62      (only for PE-containing strains)

All absorbances are for a 1 cm path. Turbidity is corrected by subtracting the absorbance at a
reference wavelength (default 720 nm), as in the Zavrel 2015 protocol.
"""
from __future__ import annotations
import math
import numpy as np

NAN = float("nan")

# --------------------------------------------------------------------------- coefficients
ZAVREL_2015_METHANOL = {
    "id": "zavrel2015_methanol",
    "label": "Methanol, Zavřel et al. 2015 (Bio-protocol)",
    "solvent": "methanol",
    "solvent_label": "Methanol",
    "chl_factor": 12.9447,            # ug/mL Chl a per absorbance unit at its red maximum (665 nm)
    "car_div": 221.0,                 # specific absorption of total carotenoids at 470 nm (L g-1 cm-1)
    "car_chl": 2.86,                  # specific absorption of Chl a at 470 nm (L g-1 cm-1)
    "wavelengths": {"chl": 665.0, "car": 470.0},
    "citation": "Zavřel T, Sinetova MA, Červený J (2015) Measurement of chlorophyll a and carotenoids "
                "concentration in cyanobacteria. Bio-protocol 5(9): e1467. doi:10.21769/BioProtoc.1467",
    "short": "Zavřel et al. 2015, Bio-protocol 5(9): e1467",
    "doi": "10.21769/BioProtoc.1467",
    "sources": [{"ref": "zavrel2015", "for": ""}],
    "note": "",
    "unit": "µg mL⁻¹",
}

_CIT = {        # ref (key of the page's reference list): (citation, short, doi)
    "ritchie2006": ("Ritchie RJ (2006) Consistent sets of spectrophotometric chlorophyll equations for acetone, methanol "
                    "and ethanol solvents. Photosynth Res 89: 27-41. doi:10.1007/s11120-006-9065-9",
                    "Ritchie 2006, Photosynth Res 89: 27–41", "10.1007/s11120-006-9065-9"),
    "wellburn1994": ("Wellburn AR (1994) The spectral determination of chlorophylls a and b, as well as total carotenoids, "
                     "using various solvents with spectrophotometers of different resolution. J Plant Physiol 144: 307-313. "
                     "doi:10.1016/S0176-1617(11)81192-2",
                     "Wellburn 1994, J Plant Physiol 144: 307–313", "10.1016/S0176-1617(11)81192-2"),
    "lichtenthaler2001": ("Lichtenthaler HK, Buschmann C (2001) Chlorophylls and carotenoids: measurement and characterization "
                          "by UV-VIS spectroscopy. Curr Protoc Food Anal Chem 1: F4.3.1-F4.3.8. "
                          "doi:10.1002/0471142913.faf0403s01",
                          "Lichtenthaler & Buschmann 2001, Curr Protoc Food Anal Chem 1: F4.3.1–F4.3.8",
                          "10.1002/0471142913.faf0403s01"),
}


def _solvent(key, label, chl_nm, chl_factor, chl_ref, car=None, car_ref=None, note=""):
    """Equation set of one solvent. car: (wavelength, specific absorption of carotenoids, of Chl a) or None (Chl a only)."""
    refs = [chl_ref] + ([car_ref] if car_ref and car_ref != chl_ref else [])
    both = len(refs) == 1
    return {"id": key, "label": f"{label}, {' and '.join(_CIT[r][1].split(',')[0] for r in refs)}", "solvent": key,
            "solvent_label": label, "chl_factor": chl_factor, "car_div": car[1] if car else None,
            "car_chl": car[2] if car else None,
            "wavelengths": {"chl": chl_nm, "car": car[0] if car else None},
            "citation": "; ".join(f"{_CIT[r][0]}" for r in refs), "short": "; ".join(_CIT[r][1] for r in refs),
            "doi": _CIT[chl_ref][2], "note": note, "unit": "µg mL⁻¹",
            "sources": [{"ref": chl_ref, "for": "" if both and car else "Chl a"}] +
                       ([] if both else [{"ref": car_ref, "for": "carotenoids"}])}


# Total carotenoids: all equations derive from leaf carotenoids. Wellburn 1994: coefficients for spectrophotometers with a
# spectral resolution of 1-4 nm; Lichtenthaler & Buschmann 2001: high-resolution instruments.
_ALPHA = lambda a: 1000.0 / a  # noqa: E731   specific absorption coefficient (L g-1 cm-1) -> ug/mL per absorbance unit
_SOLVENTS = (
    _solvent("ethanol", "Ethanol", 665.0, 11.9035, "ritchie2006", (470.0, 209.0, 2.13), "lichtenthaler2001",
             "Chl a equation for 99.5–100% ethanol, carotenoid equation for 95% ethanol."),
    _solvent("acetone80", "80% acetone", 663.0, _ALPHA(86.90), "wellburn1994", (470.0, 198.0, 3.27), "wellburn1994",
             "80% acetone may not extract Chl a and β-carotene completely (Wellburn 1994)."),
    _solvent("acetone90", "90% acetone", 664.0, 11.4062, "ritchie2006",
             note="Chl a only: the cited sources give no carotenoid equation for 90% acetone; carotenoids and Car/Chl are not calculated."),
    _solvent("acetone100", "100% acetone", 661.6, _ALPHA(92.45), "lichtenthaler2001", (470.0, 214.0, 1.90), "lichtenthaler2001",
             "Coefficients determined with a high-resolution spectrophotometer."),
    _solvent("dmf", "Dimethylformamide (DMF)", 664.0, _ALPHA(90.41), "wellburn1994", (480.0, 245.0, 0.89), "wellburn1994"),
    _solvent("dmso", "Dimethyl sulfoxide (DMSO)", 665.0, _ALPHA(88.08), "wellburn1994", (480.0, 220.0, 2.14), "wellburn1994"),
)

BENNETT_BOGORAD_1973 = {
    "id": "bennett_bogorad_1973",
    "label": "Phycobiliproteins, Bennett & Bogorad 1973",
    "solvent": "aqueous buffer",
    "pc_A615": 1.0, "pc_A652": -0.474, "pc_div": 5.34,
    "apc_A652": 1.0, "apc_A615": -0.208, "apc_div": 5.09,
    "pe_A562": 1.0, "pe_pc": -2.41, "pe_apc": -0.849, "pe_div": 9.62,
    "wavelengths": {"pc": 615.0, "apc": 652.0, "pe": 562.0},
    "citation": "Bennett A, Bogorad L (1973) Complementary chromatic adaptation in a filamentous blue-green "
                "alga. J Cell Biol 58: 419-435. doi:10.1083/jcb.58.2.419",
    "short": "Bennett & Bogorad 1973, J Cell Biol 58: 419–435",
    "doi": "10.1083/jcb.58.2.419",
    "unit": "mg mL⁻¹",
}

CHL_CAR_EQUATIONS = {e["id"]: e for e in (ZAVREL_2015_METHANOL, *_SOLVENTS)}
SOLVENT_EQUATION = {e["solvent"]: e["id"] for e in CHL_CAR_EQUATIONS.values()}      # menu order; methanol = default
SOLVENTS = tuple(SOLVENT_EQUATION)
PBS_EQUATIONS = {BENNETT_BOGORAD_1973["id"]: BENNETT_BOGORAD_1973}
DEFAULT_EQUATION = {"chl_car": ZAVREL_2015_METHANOL["id"], "pbs": BENNETT_BOGORAD_1973["id"]}
DEFAULT_SATURATION = 1.5

# Chl a in aqueous extracts: absorbances corrected before the phycobiliprotein equations are applied
# (Lauceri et al. 2018, J Appl Phycol; Microcystis in phosphate buffer; PC read at 620 nm instead of 615 nm)
LAUCERI_2018 = {
    "id": "lauceri2018", "pc": 620.0, "apc": 652.0, "chl": 675.0,
    "pc_a": 1.012, "pc_b": 0.215, "apc_a": 1.038, "apc_b": 0.256,
    "short": "Lauceri et al. 2018",
}
CHL_CORRECTIONS = ("none", LAUCERI_2018["id"])
# A680/A615 of an aqueous extract above this value: Chl a (example data: 0.03-0.09 in clean extracts, 0.29-0.61 in
# extracts of dense cultures with a visible Chl a band)
CHL_CONTAMINATION_RATIO = 0.2


# --------------------------------------------------------------------------- equation text
def _n(v: float) -> str:
    return f"{abs(v):g}"


def chl_peak_range(equation: str | None = None) -> tuple:
    """Expected position of the red Chl a maximum in the extract (nm): 5 nm around the wavelength of the equation."""
    w = CHL_CAR_EQUATIONS[equation or DEFAULT_EQUATION["chl_car"]]["wavelengths"]["chl"]
    return (w - 5.0, w + 5.0)


def equation_info(kind: str, equation: str | None = None, turbidity_nm: float | None = 720.0,
                  include_pe: bool = False, chl_correction: str = "none") -> dict:
    """The equations as displayed text, written from the coefficients above (so the page and the
    numbers cannot diverge), with the citation and its DOI.

    Returns {'citation', 'short', 'doi', 'unit', 'unit_note', 'formulas': [str], 'turbidity': str}; Chl a and carotenoids
    also {'solvent', 'solvent_label', 'note', 'has_car', 'sources': [{'ref', 'for'}]}.
    """
    eq = (CHL_CAR_EQUATIONS if kind == "chl_car" else PBS_EQUATIONS)[equation or DEFAULT_EQUATION[kind]]
    t = f"A{turbidity_nm:.0f}" if turbidity_nm else ""
    if kind == "chl_car":
        w_chl = _n(eq["wavelengths"]["chl"])
        formulas = [f"Chl a = {_n(eq['chl_factor'])} " + (f"(A{w_chl} − {t})" if t else f"A{w_chl}")]
        if eq["car_div"]:
            w_car, div, cross = _n(eq["wavelengths"]["car"]), _n(eq["car_div"]), _n(eq["car_chl"])
            formulas.append(f"Car = [1000 (A{w_car} − {t}) − {cross} Chl a] / {div}" if t
                            else f"Car = (1000 A{w_car} − {cross} Chl a) / {div}")
        turb = f"{t} subtracted for turbidity" if t else "no turbidity correction"
    else:
        w_pc, w_apc, w_pe = (f"{eq['wavelengths'][k]:.0f}" for k in ("pc", "apc", "pe"))
        L = LAUCERI_2018
        corrected = chl_correction == L["id"]
        if corrected:
            w_pc, w_apc = f"{L['pc']:.0f}*", f"{L['apc']:.0f}*"
        formulas = [f"PC = (A{w_pc} − {_n(eq['pc_A652'])} A{w_apc}) / {_n(eq['pc_div'])}",
                    f"APC = (A{w_apc} − {_n(eq['apc_A615'])} A{w_pc}) / {_n(eq['apc_div'])}"]
        if include_pe:
            formulas.append(f"PE = (A{w_pe} − {_n(eq['pe_pc'])} PC − {_n(eq['pe_apc'])} APC) / {_n(eq['pe_div'])}")
        if corrected:
            formulas += [f"A{w_pc} = {_n(L['pc_a'])} A{L['pc']:.0f} − {_n(L['pc_b'])} A{L['chl']:.0f}",
                         f"A{w_apc} = {_n(L['apc_a'])} A{L['apc']:.0f} − {_n(L['apc_b'])} A{L['chl']:.0f}"]
        turb = f"{t} subtracted from each absorbance for turbidity" if t else "no turbidity correction"
        if corrected:
            turb += f"; absorbances corrected for Chl a ({L['short']})"
    unit_note = f"{eq['unit']} of extract, 1 cm path" + ("" if eq["unit"] == "µg mL⁻¹" else "; results shown in µg mL⁻¹")
    return {"citation": eq["citation"], "short": eq["short"], "doi": eq["doi"], "unit": eq["unit"],
            "unit_note": unit_note, "formulas": formulas, "turbidity": turb,
            **({k: eq[k] for k in ("solvent", "solvent_label", "note", "sources")} | {"has_car": bool(eq["car_div"])} if kind == "chl_car" else {})}


# --------------------------------------------------------------------------- specific absorption
def chl_car_specific_absorption(eq=ZAVREL_2015_METHANOL) -> dict:
    """Specific absorption implied by the equations of one solvent (default methanol), in (ug/mL)^-1 cm^-1.

    Methanol: chl_665: Chl a at 665 nm; car_470: carotenoids at 470 nm; chl_470: Chl a at 470 nm. The keys carry the
    wavelengths of the solvent; the carotenoid terms are left out where the solvent has no carotenoid equation.
    """
    w = eq["wavelengths"]
    out = {f"chl_{_n(w['chl'])}": 1.0 / eq["chl_factor"]}
    if eq["car_div"]:
        out[f"car_{_n(w['car'])}"] = 1.0 / (1000.0 / eq["car_div"])
        out[f"chl_{_n(w['car'])}"] = eq["car_chl"] / 1000.0
    return out


def pbs_specific_absorption(eq=BENNETT_BOGORAD_1973) -> dict:
    """Specific absorption of pure PC and APC at 615 and 652 nm, in (ug/mL)^-1 cm^-1.

    Inverting the two Bennett & Bogorad equations for a pure pigment gives
        PC:  e615 - 0.474 e652 = 5.34,  e652 - 0.208 e615 = 0
        APC: e652 - 0.208 e615 = 5.09,  e615 - 0.474 e652 = 0
    (values per mg/mL, divided by 1000 here). The cross-terms fix each pigment's A652/A615 shape.
    """
    a, b = -eq["pc_A652"], -eq["apc_A615"]          # 0.474, 0.208
    pc615 = eq["pc_div"] / (1.0 - a * b)
    pc652 = b * pc615
    apc652 = eq["apc_div"] / (1.0 - a * b)
    apc615 = a * apc652
    # PE: PE = (A562 - 2.41 PC - 0.849 APC) / 9.62 -> a pure PE solution absorbs 9.62 per mg/mL at 562 nm
    return {"pc_615": pc615 / 1000.0, "pc_652": pc652 / 1000.0,
            "apc_615": apc615 / 1000.0, "apc_652": apc652 / 1000.0,
            "pe_562": eq["pe_div"] / 1000.0}


# --------------------------------------------------------------------------- helpers
def _at(wl, y, nm):
    wl = np.asarray(wl, float)
    if nm < wl.min() - 1e-9 or nm > wl.max() + 1e-9:
        return NAN
    return float(np.interp(nm, wl, np.asarray(y, float)))


def _flag(code, severity, message, sample=None, value=None):
    return {"code": code, "severity": severity, "message": message, "sample": sample, "value": value}


def to_culture(conc_ug_ml: float, dilution: float = 1.0, solvent_ml: float = 1.0, culture_ml: float = 1.0,
               path_cm: float = 1.0) -> float:
    """Extract concentration (ug/mL extract, 1 cm) -> ug per mL of culture.

    conc_culture = conc_extract * dilution * (solvent volume / culture volume) / path length
    """
    if conc_ug_ml is None or not math.isfinite(conc_ug_ml):
        return NAN
    if culture_ml <= 0 or path_cm <= 0 or dilution <= 0 or solvent_ml <= 0:
        raise ValueError("dilution, volumes and path length must be positive")
    return conc_ug_ml * dilution * solvent_ml / culture_ml / path_cm


def _ratio(a, b):
    return a / b if (math.isfinite(a) and math.isfinite(b) and b > 0) else NAN


# --------------------------------------------------------------------------- Chl a + carotenoids
def chl_car(wl, y, equation: str = "zavrel2015_methanol", turbidity_nm: float | None = 720.0,
            saturation: float = DEFAULT_SATURATION, name=None) -> dict:
    """Chl a and total carotenoids (ug/mL extract, 1 cm) from one extract spectrum. Carotenoids are NaN for a solvent
    without a carotenoid equation (90% acetone)."""
    eq = CHL_CAR_EQUATIONS[equation]
    with_car = eq["car_div"] is not None
    t = _at(wl, y, turbidity_nm) if turbidity_nm else 0.0
    a_chl = _at(wl, y, eq["wavelengths"]["chl"])
    a_car = _at(wl, y, eq["wavelengths"]["car"]) if with_car else NAN
    used = {f"A{_n(eq['wavelengths']['chl'])}": a_chl, **({f"A{_n(eq['wavelengths']['car'])}": a_car} if with_car else {})}
    flags = []
    if not all(math.isfinite(v) for v in (t, *used.values())):
        flags.append(_flag("WAVELENGTH_MISSING", "error",
                           f"{name}: spectrum must cover {eq['wavelengths']['car' if with_car else 'chl']:.0f}-"
                           f"{max(eq['wavelengths']['chl'], turbidity_nm or 0):.0f} nm.", name))
        return {"Chl a": NAN, "Car": NAN, "Car/Chl": NAN, "flags": flags, "absorbance": {}}
    chl = eq["chl_factor"] * (a_chl - t)
    car = (1000.0 * (a_car - t) - eq["car_chl"] * chl) / eq["car_div"] if with_car else NAN
    peak = max(*used.values(), float(np.nanmax(np.asarray(y, float))))
    if peak > saturation:
        flags.append(_flag("SATURATION", "warning",
                           f"{name}: absorbance {peak:.2f} above {saturation}; outside the "
                           "linear range - dilute the extract and measure again.", name, peak))
    if turbidity_nm and t > 0.05:
        flags.append(_flag("TURBIDITY", "warning", f"{name}: A{turbidity_nm:.0f} = {t:.3f}; extract is turbid "
                           "(centrifuge again).", name, t))
    if chl < 0 or car < 0:
        flags.append(_flag("NEGATIVE_RESULT", "warning", f"{name}: negative concentration; check the blank.", name))
    return {"Chl a": chl, "Car": car, "Car/Chl": _ratio(car, chl), "flags": flags,
            "absorbance": {**used, **({f"A{turbidity_nm:.0f}": t} if turbidity_nm else {})}}


# --------------------------------------------------------------------------- phycobiliproteins
def phycobiliproteins(wl, y, equation: str = "bennett_bogorad_1973", turbidity_nm: float | None = 720.0,
                      include_pe: bool = False, saturation: float = DEFAULT_SATURATION, name=None,
                      chl_correction: str = "none") -> dict:
    """PC, APC (and optionally PE) in ug/mL extract (1 cm) from one aqueous extract spectrum.

    chl_correction 'lauceri2018': A620 and A652 corrected for Chl a with A675 (not defined for PE)."""
    if chl_correction not in CHL_CORRECTIONS:
        raise ValueError(f"unknown Chl a correction {chl_correction!r}")
    if include_pe and chl_correction != "none":
        raise ValueError("the Chl a correction is not defined for extracts with phycoerythrin")
    eq = PBS_EQUATIONS[equation]
    t = _at(wl, y, turbidity_nm) if turbidity_nm else 0.0
    a615 = _at(wl, y, eq["wavelengths"]["pc"]) - t
    a652 = _at(wl, y, eq["wavelengths"]["apc"]) - t
    flags = []
    if not all(math.isfinite(v) for v in (t, a615, a652)):
        flags.append(_flag("WAVELENGTH_MISSING", "error", f"{name}: spectrum must cover 615-"
                           f"{max(652, turbidity_nm or 0):.0f} nm.", name))
        return {"PC": NAN, "APC": NAN, "PBS": NAN, "APC/PC": NAN, "flags": flags, "absorbance": {}}
    x_pc, x_apc = a615, a652
    a680 = _at(wl, y, 680.0) - t
    chl_ratio = a680 / a615 if a615 > 0 else NAN
    if chl_correction == LAUCERI_2018["id"]:
        L = LAUCERI_2018
        a620, a675 = _at(wl, y, L["pc"]) - t, _at(wl, y, L["chl"]) - t
        x_pc, x_apc = L["pc_a"] * a620 - L["pc_b"] * a675, L["apc_a"] * a652 - L["apc_b"] * a675
    pc = 1000.0 * (eq["pc_A615"] * x_pc + eq["pc_A652"] * x_apc) / eq["pc_div"]
    apc = 1000.0 * (eq["apc_A652"] * x_apc + eq["apc_A615"] * x_pc) / eq["apc_div"]
    out = {"PC": pc, "APC": apc}
    if math.isfinite(chl_ratio) and chl_ratio > CHL_CONTAMINATION_RATIO:
        flags.append(_flag("CHL_IN_EXTRACT", "warning", f"{name}: A680/A615 = {chl_ratio:.2f}, above "
                           f"{CHL_CONTAMINATION_RATIO:g}: the extract contains Chl a, " +
                           ("which was corrected with the equations of " + LAUCERI_2018["short"] + "."
                            if chl_correction != "none" else "so PC and especially APC are overestimated."),
                           name, chl_ratio))
    pe = 0.0
    if include_pe:
        a562 = _at(wl, y, eq["wavelengths"]["pe"]) - t
        pe = 1000.0 * (eq["pe_A562"] * a562 + eq["pe_pc"] * pc / 1000.0 + eq["pe_apc"] * apc / 1000.0) / eq["pe_div"]
        out["PE"] = pe
    out["PBS"] = pc + apc + (pe if include_pe and math.isfinite(pe) else 0.0)
    out["APC/PC"] = _ratio(apc, pc)
    out["A680/A615"] = chl_ratio
    peak = max(a615 + t, a652 + t)
    if peak > saturation:
        flags.append(_flag("SATURATION", "warning", f"{name}: absorbance {peak:.2f} above {saturation}; "
                           "dilute the extract.", name, peak))
    if turbidity_nm and t > 0.05:
        flags.append(_flag("TURBIDITY", "warning", f"{name}: A{turbidity_nm:.0f} = {t:.3f}; extract is turbid; "
                           "turbidity correction is approximate.", name, t))
    if pc < 0 or apc < 0:
        flags.append(_flag("NEGATIVE_RESULT", "warning", f"{name}: negative concentration; check the blank.", name))
    out["flags"] = flags
    out["absorbance"] = {"A615": a615 + t, "A652": a652 + t, **({f"A{turbidity_nm:.0f}": t} if turbidity_nm else {})}
    return out


# --------------------------------------------------------------------------- batch
def analyze_extracts(spectra: dict, kind: str, equation: str | None = None, turbidity_nm: float | None = 720.0,
                     include_pe: bool = False, saturation: float = DEFAULT_SATURATION,
                     sample_settings: dict | None = None, chl_correction: str = "none") -> dict:
    """All samples of an extract file.

    kind: 'chl_car' or 'pbs'. equation: id of the equation set (chl_car: one per solvent, SOLVENT_EQUATION). sample_settings: {name: {dilution, solvent_ml, culture_ml, path_cm}};
    the dilution defaults to spectra['metadata'][name]['dilution'] (parsed from the file) or 1.
    'assumed' lists the settings of a sample that were neither entered nor read from the file (value 1).
    Returns {'samples': {name: {..extract.., 'culture': {..ug/mL culture..}, 'settings': {..}}}, 'flags': [..]}.
    """
    wl = np.asarray(spectra["wavelength"], float)
    meta = spectra.get("metadata") or {}
    settings = sample_settings or {}
    out, flags = {}, []
    for name, y in spectra["samples"].items():
        if kind == "chl_car":
            r = chl_car(wl, y, equation or "zavrel2015_methanol", turbidity_nm, saturation, name)
            keys = ("Chl a", "Car")
        elif kind == "pbs":
            r = phycobiliproteins(wl, y, equation or "bennett_bogorad_1973", turbidity_nm, include_pe, saturation, name,
                                  chl_correction)
            keys = ("PC", "APC", "PE", "PBS")
        else:
            raise ValueError("kind must be 'chl_car' or 'pbs'")
        given = dict(settings.get(name) or {})
        if (meta.get(name) or {}).get("dilution"):
            given.setdefault("dilution", float(meta[name]["dilution"]))
        s = {"dilution": 1.0, "solvent_ml": 1.0, "culture_ml": 1.0, "path_cm": 1.0, **given}
        r["settings"] = s
        r["assumed"] = [k for k in s if k not in given]
        r["culture"] = {k: to_culture(r[k], s["dilution"], s["solvent_ml"], s["culture_ml"], s["path_cm"])
                        for k in keys if k in r}
        flags += r.pop("flags")
        out[name] = r
    info = equation_info(kind, equation, turbidity_nm, include_pe, chl_correction)
    return {"kind": kind, "samples": out, "flags": flags, "equation": info["citation"], "equation_info": info}
