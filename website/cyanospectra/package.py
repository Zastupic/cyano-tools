"""Package effect: how much a pigment absorbs when packed in a cell, relative to the same pigment dispersed
(CyanoTools; optional correction of the whole-cell NNLS fit for cell size).

Physics (Duysens 1956, Biochim Biophys Acta 19: 1-12, doi:10.1016/0006-3002(56)90380-8; Morel & Bricaud 1981,
Deep-Sea Res 28A: 1375-1393, doi:10.1016/0198-0149(81)90039-X): a cell with absorption coefficient a (per µm)
absorbs the fraction 1 - exp(-a l) of the light on a path of length l through it. Averaged over the paths
(chords) of randomly oriented cells, the absorption efficiency relative to dispersed pigment is

    Q*(rho) = E[1 - exp(-rho t)] / (rho E[t]),     rho = a d,  t = l / d   (d = cell or filament diameter)

Q* = 1 for transparent cells and falls as rho grows: peaks flatten more than troughs. Chord distributions:
sphere p(t) = 2t on [0, 1] (gives the closed form of Duysens / Morel & Bricaud, checked in the tests);
long cylinder (filament, ends ignored) t = cos(phi) / sin(theta) for a line at offset sin(phi) from the axis
and angle theta to it, weighted cos(phi) sin(theta)^2 (isotropic random lines), so E[t] = 1.

The reference spectra are in vivo spectra of Synechocystis (about 2 µm spheres): its packaging is already in
them. A sample of diameter d is therefore corrected relative to Synechocystis,

    f(lambda) = Q*(a(lambda) d, shape) / Q*(a(lambda) d_ref, sphere),

with a(lambda) the intracellular absorption coefficient of the dispersed pigments, from the fitted composition
per µg Chl a and the Chl a content per cell volume. f = 1 at the reference size (sphere).

Default Chl a per cell volume: Synechocystis PCC 6803, 50-96 fg Chl a per cell at 1.96-2.19 µm diameter
(3.97-5.49 µm3), i.e. about 13-18 mg mL-1 (1 fg µm-3 = 1 mg mL-1): Zavrel et al. 2019 eLife 8: e42508
(doi:10.7554/eLife.42508). Larger eukaryotic algae often hold several-fold less per volume.
"""
from __future__ import annotations
from functools import lru_cache
import numpy as np

REF_DIAMETER_UM = 2.0          # Synechocystis cells of the calibration dataset (1.96-2.19 µm, Zavrel et al. 2019)
CHL_DENSITY_MG_ML = 15.0       # Chl a per cell volume of Synechocystis (13-18 mg mL-1, Zavrel et al. 2019)
SHAPES = ("sphere", "cylinder")
LIMITS = {"diameter_um": (0.3, 200.0), "chl_density_mg_ml": (0.5, 40.0)}
# decadal absorbance per cm per (µg mL-1)  ->  natural absorption coefficient per µm per (mg mL-1):
# x 1000 (mg -> µg) x ln 10 x 1e-4 (cm -> µm)
_UNITS = 1000.0 * np.log(10.0) * 1e-4
_RHO = np.logspace(-6, 4, 2001)
STRONG = 0.5                   # f below this somewhere (more than 2x correction): warn


def _gl(n, lo, hi):
    x, w = np.polynomial.legendre.leggauss(n)
    return 0.5 * (hi - lo) * x + 0.5 * (hi + lo), 0.5 * (hi - lo) * w


@lru_cache(maxsize=None)
def _chords(shape: str):
    """Normalised chord lengths t = l / d and their weights (sum 1) for randomly oriented cells."""
    if shape == "sphere":
        t, w = _gl(400, 0.0, 1.0)
        w = w * 2.0 * t
    elif shape == "cylinder":
        phi, wp = _gl(200, 0.0, np.pi / 2)
        th, wt = _gl(400, 0.0, np.pi / 2)
        P, T = np.meshgrid(phi, th, indexing="ij")
        t = (np.cos(P) / np.sin(T)).ravel()
        w = (np.outer(wp * np.cos(phi), wt * np.sin(th) ** 2)).ravel()
    else:
        raise ValueError(f"shape must be one of {SHAPES}")
    return t, w / w.sum()


@lru_cache(maxsize=None)
def _table(shape: str) -> np.ndarray:
    t, w = _chords(shape)
    mean_t = float(np.sum(w * t))
    return np.array([float(np.sum(w * -np.expm1(-r * t))) / (r * mean_t) for r in _RHO])


def q_star(rho, shape: str = "sphere") -> np.ndarray:
    """Absorption of packed relative to dispersed pigment, Q*(rho = a d); 1 at rho -> 0."""
    rho = np.asarray(rho, float)
    tab = _table(shape)
    out = np.interp(np.log(np.clip(rho, _RHO[0], _RHO[-1])), np.log(_RHO), tab)
    return np.where(rho <= _RHO[0], 1.0, out)


def q_star_sphere_exact(rho) -> np.ndarray:
    """Closed form for spheres (Morel & Bricaud 1981, eq. for Q_a): Q* = 3 Q_a / (2 rho). Tests only."""
    rho = np.asarray(rho, float)
    qa = 1.0 + 2.0 * np.exp(-rho) / rho + 2.0 * (np.exp(-rho) - 1.0) / rho ** 2
    return 1.5 * qa / rho


def intrinsic(a_app, d_ref: float = REF_DIAMETER_UM) -> tuple:
    """Dispersed absorption coefficient a (per µm) whose packed value in d_ref spheres is a_app:
    solves a Q*(a d_ref) = a_app (monotone). Returns (a, saturated mask: a_app beyond what such cells can
    absorb, clipped)."""
    a_app = np.clip(np.asarray(a_app, float), 0.0, None)
    g = _RHO * _table("sphere")                 # rho Q*(rho), increasing towards 3/2
    target = a_app * d_ref
    sat = target >= g[-1]
    rho = np.interp(np.minimum(target, g[-1]), g, _RHO)
    return np.where(target <= 0, 0.0, rho / d_ref), sat


def factor(a_app, diameter_um: float, shape: str = "sphere", d_ref: float = REF_DIAMETER_UM) -> np.ndarray:
    """f(lambda): absorption of the sample's cells relative to the reference cells, same pigments."""
    a, _ = intrinsic(a_app, d_ref)
    return q_star(a * diameter_um, shape) / q_star(a * d_ref, "sphere")


def clean_config(cfg) -> dict | None:
    """{'diameter_um', 'shape', 'chl_density_mg_ml'} validated, or None (no correction)."""
    if not isinstance(cfg, dict):
        return None
    try:
        d = float(cfg.get("diameter_um"))
    except (TypeError, ValueError):
        return None
    shape = cfg.get("shape", "sphere")
    if shape not in SHAPES or not np.isfinite(d) or d <= 0:
        return None
    try:
        rho = float(cfg.get("chl_density_mg_ml", CHL_DENSITY_MG_ML))
    except (TypeError, ValueError):
        rho = CHL_DENSITY_MG_ML
    rho = rho if np.isfinite(rho) else CHL_DENSITY_MG_ML
    lo, hi = LIMITS["diameter_um"]
    rlo, rhi = LIMITS["chl_density_mg_ml"]
    return {"diameter_um": min(max(d, lo), hi), "shape": shape, "chl_density_mg_ml": min(max(rho, rlo), rhi)}


def composition_factor(A_ref: np.ndarray, w: np.ndarray, chl_index: int, cfg: dict) -> np.ndarray:
    """f(lambda) for a fitted composition. A_ref: reference spectra (columns, absorbance per µg mL-1, 1 cm) on
    the grid; w: concentrations (µg mL-1); chl_index: the Chl a column. No Chl a -> no correction (f = 1).
    The ONE place the correction is computed (fit, manual amounts and display beyond the fit range)."""
    n = A_ref.shape[0]
    chl = float(w[chl_index]) if chl_index is not None else 0.0
    if not cfg or chl <= 1e-12:
        return np.ones(n)
    per_chl = (A_ref @ np.asarray(w, float)) / chl           # absorbance per (µg Chl a mL-1), 1 cm
    a_app = _UNITS * cfg["chl_density_mg_ml"] * per_chl      # per µm inside the cells
    return factor(a_app, cfg["diameter_um"], cfg["shape"])


def summary(wl, f) -> dict:
    """Numbers shown to the user: f at the Chl a red peak (675-685 nm) and at 440 nm, and the smallest f."""
    wl, f = np.asarray(wl, float), np.asarray(f, float)

    def at(lo, hi):
        m = (wl >= lo) & (wl <= hi)
        return float(np.min(f[m])) if m.any() else None
    return {"factor_red": at(675, 685), "factor_440": at(437, 443), "factor_min": float(np.min(f)) if f.size else None}
