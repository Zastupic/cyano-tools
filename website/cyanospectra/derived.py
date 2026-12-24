"""Derived parameters: band parameters and physiological pigment ratios."""
from __future__ import annotations
from .pigments import PIGMENTS

NAN = float("nan")
# "Chl" in a ratio is total chlorophyll (Chl a + b + c + d + f; the accessory chlorophylls are 0 without them,
# so cyanobacterial ratios are unchanged); "Chl a" is Chl a alone.
RATIO_DEFS = {"PC/Chl": ("PC", "ChlTot"), "APC/PC": ("APC", "PC"), "Car/Chl": ("Car", "ChlTot"),
              "PBS/Chl": ("PBS", "ChlTot"), "PE/PC": ("PE", "PC"), "Chl a/b": ("Chl", "Chlb"),
              # 2026-12-24: algal groups
              "PE/Chl": ("PE", "ChlTot"), "Chl c/Chl a": ("Chlc", "Chl"), "Chl d/Chl a": ("Chld", "Chl"),
              "Chl f/Chl a": ("Chlf", "Chl"), "Fuco/Chl a": ("Fuco", "Chl"), "Perid/Chl a": ("Perid", "Chl")}
# ratios reported only when their pigment is present
_ONLY_WITH = {"PE/PC": "PE", "Chl a/b": "Chlb", "PE/Chl": "PE", "Chl c/Chl a": "Chlc", "Chl d/Chl a": "Chld",
              "Chl f/Chl a": "Chlf", "Fuco/Chl a": "Fuco", "Perid/Chl a": "Perid"}


def pigment_ratios(areas: dict) -> dict:
    """Ratios of pigment amounts: band areas, or concentrations for mass-specific fits.
    PBS = PC + APC + PE; Chl = all chlorophylls (a + b + c + d + f)."""
    a = {p: float(areas.get(p, 0.0) or 0.0) for p in PIGMENTS}
    a["PBS"] = a["PC"] + a["APC"] + a["PE"]
    a["ChlTot"] = a["Chl"] + a["Chlb"] + a["Chlc"] + a["Chld"] + a["Chlf"]
    out = {}
    for name, (num, den) in RATIO_DEFS.items():
        if name in _ONLY_WITH and a[_ONLY_WITH[name]] <= 0:
            continue
        out[name] = a[num] / a[den] if a[den] > 0 else NAN
    return out


def derive_parameters(result: dict) -> dict:
    """Band table (area, amplitude, centre, FWHM, share), pigment areas and ratios."""
    return {"bands": result.get("bands", []), "pigments": result["pigments"], "ratios": result["ratios"]}


def flatten_metrics(result: dict) -> dict:
    """Flat {'area:Chl': .., 'ratio:PC/Chl': .., 'centre:Chl_678': ..} used for uncertainty."""
    m = {}
    for p, d in result["pigments"].items():
        m[f"area:{p}"] = d["area"]
        if "conc" in d:
            m[f"conc:{p}"] = d["conc"]
    for r, v in result["ratios"].items():
        m[f"ratio:{r}"] = v
    for b in result.get("bands", []):
        m[f"centre:{b['name']}"] = b["centre"]
        m[f"fwhm:{b['name']}"] = b["fwhm"]
        m[f"area:{b['name']}"] = b["area"]
    return m
