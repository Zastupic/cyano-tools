"""Pigment concentrations from extract spectra (fixed-wavelength equations).

Single source of truth for every extract coefficient in CyanoTools: the extract modes, the
validation of whole-cell fits and the mass-specific reference library all read the constants
from here.

Equations
---------
Chl a and carotenoids, methanol extract (Zavrel, Sinetova & Cerveny 2015, Bio-protocol 5(15): e1467,
doi:10.21769/BioProtoc.1467; Chl a after Ritchie 2006, carotenoids after Wellburn 1994):
    Chl a [ug/mL] = 12.9447 * (A665 - A720)
    Car   [ug/mL] = (1000 * (A470 - A720) - 2.86 * Chl a) / 221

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
    "chl_a_per_A665": 12.9447,        # ug/mL per absorbance unit at 665 nm
    "car_per_A470": 1000.0 / 221.0,   # ug/mL per absorbance unit at 470 nm (221 = specific coeff x 1000)
    "chl_a_cross_470": 2.86,          # Chl a contribution term at 470 nm (x1000 scale)
    "wavelengths": {"chl": 665.0, "car": 470.0},
    "citation": "Zavřel T, Sinetova MA, Červený J (2015) Measurement of chlorophyll a and carotenoids "
                "concentration in cyanobacteria. Bio-protocol 5(15): e1467. doi:10.21769/BioProtoc.1467",
}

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
}

CHL_CAR_EQUATIONS = {ZAVREL_2015_METHANOL["id"]: ZAVREL_2015_METHANOL}
PBS_EQUATIONS = {BENNETT_BOGORAD_1973["id"]: BENNETT_BOGORAD_1973}
DEFAULT_SATURATION = 1.5


# --------------------------------------------------------------------------- specific absorption
def chl_car_specific_absorption(eq=ZAVREL_2015_METHANOL) -> dict:
    """Specific absorption implied by the methanol equations, in (ug/mL)^-1 cm^-1.

    chl_665: Chl a at 665 nm; car_470: carotenoids at 470 nm; chl_470: Chl a at 470 nm.
    """
    return {"chl_665": 1.0 / eq["chl_a_per_A665"],
            "car_470": 1.0 / eq["car_per_A470"],
            "chl_470": eq["chl_a_cross_470"] / 1000.0}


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
    """Chl a and total carotenoids (ug/mL extract, 1 cm) from one extract spectrum."""
    eq = CHL_CAR_EQUATIONS[equation]
    t = _at(wl, y, turbidity_nm) if turbidity_nm else 0.0
    a_chl = _at(wl, y, eq["wavelengths"]["chl"])
    a_car = _at(wl, y, eq["wavelengths"]["car"])
    flags = []
    if not all(math.isfinite(v) for v in (t, a_chl, a_car)):
        flags.append(_flag("WAVELENGTH_MISSING", "error",
                           f"{name}: spectrum must cover {eq['wavelengths']['car']:.0f}-"
                           f"{max(eq['wavelengths']['chl'], turbidity_nm or 0):.0f} nm.", name))
        return {"Chl a": NAN, "Car": NAN, "Car/Chl": NAN, "flags": flags, "absorbance": {}}
    chl = eq["chl_a_per_A665"] * (a_chl - t)
    car = (1000.0 * (a_car - t) - eq["chl_a_cross_470"] * chl) / 221.0 if equation == "zavrel2015_methanol" else NAN
    peak = float(np.nanmax(np.asarray(y, float)))
    if max(a_chl, a_car, peak) > saturation:
        flags.append(_flag("SATURATION", "warning",
                           f"{name}: absorbance {max(a_chl, a_car, peak):.2f} above {saturation}; outside the "
                           "linear range - dilute the extract and measure again.", name, max(a_chl, a_car, peak)))
    if turbidity_nm and t > 0.05:
        flags.append(_flag("TURBIDITY", "warning", f"{name}: A{turbidity_nm:.0f} = {t:.3f}; extract is turbid "
                           "(centrifuge again).", name, t))
    if chl < 0 or car < 0:
        flags.append(_flag("NEGATIVE_RESULT", "warning", f"{name}: negative concentration; check the blank.", name))
    return {"Chl a": chl, "Car": car, "Car/Chl": _ratio(car, chl), "flags": flags,
            "absorbance": {f"A{eq['wavelengths']['chl']:.0f}": a_chl, f"A{eq['wavelengths']['car']:.0f}": a_car,
                           **({f"A{turbidity_nm:.0f}": t} if turbidity_nm else {})}}


# --------------------------------------------------------------------------- phycobiliproteins
def phycobiliproteins(wl, y, equation: str = "bennett_bogorad_1973", turbidity_nm: float | None = 720.0,
                      include_pe: bool = False, saturation: float = DEFAULT_SATURATION, name=None) -> dict:
    """PC, APC (and optionally PE) in ug/mL extract (1 cm) from one aqueous extract spectrum."""
    eq = PBS_EQUATIONS[equation]
    t = _at(wl, y, turbidity_nm) if turbidity_nm else 0.0
    a615 = _at(wl, y, eq["wavelengths"]["pc"]) - t
    a652 = _at(wl, y, eq["wavelengths"]["apc"]) - t
    flags = []
    if not all(math.isfinite(v) for v in (t, a615, a652)):
        flags.append(_flag("WAVELENGTH_MISSING", "error", f"{name}: spectrum must cover 615-"
                           f"{max(652, turbidity_nm or 0):.0f} nm.", name))
        return {"PC": NAN, "APC": NAN, "PBS": NAN, "APC/PC": NAN, "flags": flags, "absorbance": {}}
    pc = 1000.0 * (eq["pc_A615"] * a615 + eq["pc_A652"] * a652) / eq["pc_div"]
    apc = 1000.0 * (eq["apc_A652"] * a652 + eq["apc_A615"] * a615) / eq["apc_div"]
    out = {"PC": pc, "APC": apc}
    pe = 0.0
    if include_pe:
        a562 = _at(wl, y, eq["wavelengths"]["pe"]) - t
        pe = 1000.0 * (eq["pe_A562"] * a562 + eq["pe_pc"] * pc / 1000.0 + eq["pe_apc"] * apc / 1000.0) / eq["pe_div"]
        out["PE"] = pe
    out["PBS"] = pc + apc + (pe if include_pe and math.isfinite(pe) else 0.0)
    out["APC/PC"] = _ratio(apc, pc)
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
                     sample_settings: dict | None = None) -> dict:
    """All samples of an extract file.

    kind: 'chl_car' or 'pbs'. sample_settings: {name: {dilution, solvent_ml, culture_ml, path_cm}};
    the dilution defaults to spectra['metadata'][name]['dilution'] (parsed from the file) or 1.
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
            r = phycobiliproteins(wl, y, equation or "bennett_bogorad_1973", turbidity_nm, include_pe, saturation, name)
            keys = ("PC", "APC", "PE", "PBS")
        else:
            raise ValueError("kind must be 'chl_car' or 'pbs'")
        s = {"dilution": float((meta.get(name) or {}).get("dilution") or 1.0), "solvent_ml": 1.0,
             "culture_ml": 1.0, "path_cm": 1.0, **(settings.get(name) or {})}
        r["settings"] = s
        r["culture"] = {k: to_culture(r[k], s["dilution"], s["solvent_ml"], s["culture_ml"], s["path_cm"])
                        for k in keys if k in r}
        flags += r.pop("flags")
        out[name] = r
    return {"kind": kind, "samples": out, "flags": flags,
            "equation": (CHL_CAR_EQUATIONS if kind == "chl_car" else PBS_EQUATIONS)[
                equation or ("zavrel2015_methanol" if kind == "chl_car" else "bennett_bogorad_1973")]["citation"]}
