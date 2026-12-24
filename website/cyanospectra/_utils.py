from __future__ import annotations
import math
import re
from pathlib import Path
import numpy as np

K_FWHM = 2.0 * math.sqrt(2.0 * math.log(2.0))  # FWHM = K_FWHM * sigma


def fwhm_to_sigma(f):
    return np.asarray(f, float) / K_FWHM


def gaussian(x, h, c, sigma):
    return h * np.exp(-((x - c) ** 2) / (2.0 * sigma ** 2))


def gaussian_area(h, sigma):
    return h * sigma * math.sqrt(2.0 * math.pi)


def trapz(y, x) -> float:
    f = np.trapezoid if hasattr(np, "trapezoid") else np.trapz
    return float(f(y, x))


def estimate_noise_sd(y) -> float:
    """Robust white-noise estimate from the second difference (var(d2) = 6 sigma^2)."""
    y = np.asarray(y, float)
    y = y[np.isfinite(y)]
    if y.size < 5:
        return float("nan")
    d2 = y[2:] - 2 * y[1:-1] + y[:-2]
    mad = np.median(np.abs(d2 - np.median(d2)))
    return float(1.4826 * mad / math.sqrt(6))


_REP = re.compile(r"[_\-\s.]+(?:rep|r)?\d+$|rep\d+$", re.I)


def group_of(name: str, mode: str = "trailing") -> str:
    """Replicate group of a sample name.

    mode 'trailing' (upstream default): strip a trailing replicate number, 'WT_LL_rep2' -> 'WT_LL'.
    mode 'first_number': drop the first number, which is the replicate in names such as
      '<condition> <replicate>_<phase>': 'LL 1_2' -> 'LL _2' (replicates of LL in phase 2).
    mode 'none': every sample is its own group.
    """
    name = str(name)
    if mode == "none":
        return name
    if mode == "first_number":
        g = _FIRST_NUM.sub("", name, count=1).strip()
        return g if g else name
    g = _REP.sub("", name)
    return g if g else name


_FIRST_NUM = re.compile(r"(?<![A-Za-z])\d+")
_TWO_NUM = re.compile(r"\d+\D+\d+")


def suggest_group_mode(names) -> str:
    """'first_number' when most names carry two numbers (replicate + phase/time), else 'trailing'."""
    names = [str(n) for n in names]
    if not names:
        return "trailing"
    two = sum(1 for n in names if _TWO_NUM.search(n))
    return "first_number" if two >= 0.8 * len(names) else "trailing"


def to_jsonable(o):
    if isinstance(o, dict):
        return {str(k): to_jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [to_jsonable(v) for v in o]
    if isinstance(o, np.ndarray):
        return to_jsonable(o.tolist())
    if isinstance(o, np.generic):
        return to_jsonable(o.item())
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, Path):
        return str(o)
    return o


def as_spectra(obj) -> dict:
    """Normalise a spectra container: {'wavelength': array, 'samples': {name: array}}."""
    wl = np.asarray(obj["wavelength"], float)
    samples = {str(k): np.asarray(v, float) for k, v in obj["samples"].items()}
    for k, v in samples.items():
        if v.shape != wl.shape:
            raise ValueError(f"sample '{k}' has {v.size} points, wavelength has {wl.size}")
    out = dict(obj)
    out["wavelength"], out["samples"] = wl, samples
    return out
