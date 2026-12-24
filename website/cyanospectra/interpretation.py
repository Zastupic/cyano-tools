"""Rule-based interpretation of pigment ratios (moved from upstream classification.py, without sklearn).

The default thresholds are for *area* ratios with the parametric (unit-area) library. They do not
apply to mass ratios from a mass-specific library; ``interpret_ratios`` then returns no verdict.
"""
from __future__ import annotations
import numpy as np

DEFAULT_THRESHOLDS = {"car_chl_high": 0.60, "car_chl_low": 0.45, "pc_chl_high": 0.60, "pc_chl_low": 0.30,
                      "pbs_chl_very_low": 0.20, "apc_pc_high": 0.40}


def interpret_ratios(ratios: dict, thresholds=None, basis: str = "area") -> dict:
    """Transparent rules, no training. Thresholds are uncalibrated defaults: calibrate on your strain/instrument."""
    t = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    if basis != "area" and not thresholds:
        return {"light_regime": "not assessed", "nitrogen_limitation": "not assessed", "flags": [],
                "thresholds": t, "disclaimer": "Default thresholds are defined for area ratios; "
                "mass ratios need thresholds calibrated for your strain."}
    pc, apc, car, pbs = (ratios.get(k, float("nan")) for k in ("PC/Chl", "APC/PC", "Car/Chl", "PBS/Chl"))
    flags = []
    if np.isfinite(pbs) and pbs < t["pbs_chl_very_low"]:
        n_lim = "likely"
        flags.append({"code": "ANTENNA_LOSS", "evidence": {"PBS/Chl": pbs},
                      "message": f"PBS/Chl {pbs:.2f} < {t['pbs_chl_very_low']}: strong phycobilisome degradation (chlorosis, e.g. nitrogen limitation)."})
    elif np.isfinite(pc) and np.isfinite(apc) and pc < t["pc_chl_low"] and apc > t["apc_pc_high"]:
        n_lim = "possible"
        flags.append({"code": "ANTENNA_REDUCED", "evidence": {"PC/Chl": pc, "APC/PC": apc},
                      "message": "Low PC/Chl with high APC/PC: rods shortened relative to the core (nutrient stress or high-light acclimation)."})
    else:
        n_lim = "unlikely"
    if np.isfinite(car) and np.isfinite(pc) and car >= t["car_chl_high"] and pc < t["pc_chl_high"]:
        light = "HL-like"
        flags.append({"code": "HIGH_LIGHT_PATTERN", "evidence": {"Car/Chl": car, "PC/Chl": pc},
                      "message": "High Car/Chl with moderate/low PC/Chl: photoprotective, high-light-like acclimation."})
    elif np.isfinite(car) and np.isfinite(pc) and pc >= t["pc_chl_high"] and car < t["car_chl_low"]:
        light = "LL-like"
        flags.append({"code": "LOW_LIGHT_PATTERN", "evidence": {"Car/Chl": car, "PC/Chl": pc},
                      "message": "High PC/Chl with low Car/Chl: large antenna, low-light-like acclimation."})
    else:
        light = "intermediate/undetermined"
    return {"light_regime": light, "nitrogen_limitation": n_lim, "flags": flags, "thresholds": t,
            "disclaimer": "Rule-based heuristics with uncalibrated default thresholds; not a validated diagnosis."}
