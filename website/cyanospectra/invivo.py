"""Mass-specific in vivo reference spectra built from open in vitro sources.

Pipeline per pigment: in vitro shape -> amplitude anchor (extract coefficients from ``extracts``)
-> in vivo transformation (red-shift + Gaussian broadening, integral preserved).

Sources
-------
- Chl a: PhotochemCAD 2 database, diethyl ether (Strain et al. 1963 extinction), file
  ``data/chla_photochemcad.json``. (The Thrane 2015 ethanol Chl a has Soret/Qy ~0.99, too low for
  Chl a in organic solvent (~1.3); a weak Soret would push Soret absorption onto the carotenoids.)
- Carotenoids (beta-carotene, zeaxanthin, echinenone, myxoxanthophyll): Gauss-peak spectra of
  Kupper et al. 2007 as published by Thrane et al. 2015, PLoS ONE 10: e0137645 (CC BY 4.0),
  file ``data/gps_thrane2015.json``.
- PC and APC: Gaussian band models whose shape satisfies the Bennett & Bogorad (1973) cross-terms
  exactly (A652/A615 of pure PC = 0.208, A615/A652 of pure APC = 0.474).
- PE (CyanoTools, 2026-12-24; approximate): one Gaussian band at 565 nm, FWHM 40 nm (the C-PE maximum;
  the 540 nm shoulder is not modelled), anchored to the Bennett & Bogorad (1973) PE coefficient at
  562 nm (9.62 (mg/mL)^-1 cm^-1); ~0 at 615 / 652 nm, as their PC / APC equations assume. In vivo with
  the calibrated phycobiliprotein shift and broadening. Not calibrated on PE-containing cells.
- Chl b (green algae / plants; approximate): Thrane et al. 2015 Gauss-peak spectrum in ethanol
  (digitised from Lichtenthaler 1987), 107 L g^-1 cm^-1 at 464 nm. In vivo: Soret +8 nm, Qy +3 nm
  (light-harvesting complexes absorb near 470 / 650 nm), with the calibrated Chl a broadening and
  Soret flattening.
- Green carotenoid pool (approximate): equal-mass lutein, beta-carotene, violaxanthin, neoxanthin
  (Thrane 2015 Gauss-peak spectra), same 470 nm anchor and in vivo transform as the cyanobacterial pool.

Anchors (all from ``extracts``, so whole-cell and extract results share one calibration):
- Chl a: specific absorption at the Qy maximum = 1/12.9447 (ug/mL)^-1 cm^-1 (methanol, Zavrel 2015).
- Carotenoid pool: 0.221 (ug/mL)^-1 cm^-1 at 470 nm (Zavrel 2015 / Wellburn 1994).
- PC / APC: specific absorption at 615 and 652 nm implied by Bennett & Bogorad 1973.

In vivo, the integral of each spectrum over the wavelength grid is kept equal to its in vitro
integral (flatter, broader, same mean weight-specific absorption: Fuente et al. 2021,
Photosynth Res 147: 75-90, doi:10.1007/s11120-020-00799-8; method only, no numbers copied).
"""
from __future__ import annotations
import json
from pathlib import Path
import numpy as np
from . import extracts
from ._utils import K_FWHM, trapz

DATA_DIR = Path(__file__).parent / "data"
FINE = np.arange(300.0, 850.01, 0.5)       # working grid
TABLE = np.arange(350.0, 800.01, 1.0)      # grid stored in the library JSON
CAROTENOIDS = ("bb.Car", "Zea", "Echin", "Myxo")
CAROTENOIDS_GREEN = ("Lut", "bb.Car", "Viola", "c.Neo")
GREEN_CAR_WEIGHTS = {k: 0.25 for k in CAROTENOIDS_GREEN}
PE_BAND = (565.0, 40.0)          # centre, FWHM (nm)
# Chl b in vivo shift relative to ethanol (Soret, Qy), nm
CHLB_SHIFT = (8.0, 3.0)
# carotenoid pool: equal mass fractions (assumption; the pool is rescaled to the 470 nm anchor, so the
# weights only shape the band, not its calibration)
DEFAULT_CAR_WEIGHTS = {k: 0.25 for k in CAROTENOIDS}
# PC: one band at the C-PC maximum; APC: main band + the 618 nm shoulder (assumed widths, see module doc)
PC_CENTRE = 620.0
PC_SHOULDER_FWHM = 50.0
APC_MAIN = (652.0, 32.0)        # centre, FWHM
APC_SHOULDER = (618.0, 40.0)

_gps_cache = None


def gps_data() -> dict:
    global _gps_cache
    if _gps_cache is None:
        _gps_cache = json.loads((DATA_DIR / "gps_thrane2015.json").read_text(encoding="utf-8"))
    return _gps_cache


def gps(key: str, wl) -> np.ndarray:
    """Gauss-peak spectrum (peak-normalised shape) of a Thrane 2015 pigment key, e.g. 'Chl.a'."""
    wl = np.asarray(wl, float)
    y = np.zeros_like(wl)
    for p in gps_data()["pigments"][key]["peaks"]:
        y += p["a"] * np.exp(-0.5 * ((wl - p["xp"]) / p["s"]) ** 2)
    return y


def _g(wl, c, fwhm):
    s = fwhm / K_FWHM
    return np.exp(-0.5 * ((np.asarray(wl, float) - c) / s) ** 2)


# --------------------------------------------------------------------------- in vitro, mass-specific
_chl_cache = None


def chl_a_shape() -> np.ndarray:
    """PhotochemCAD Chl a (diethyl ether) on FINE, peak-normalised at Qy. The source ends at 700 nm;
    beyond it the tail decays exponentially with the 690-700 nm log-slope."""
    global _chl_cache
    if _chl_cache is None:
        d = json.loads((DATA_DIR / "chla_photochemcad.json").read_text(encoding="utf-8"))
        w, y = np.asarray(d["wavelength"], float), np.asarray(d["absorbance"], float)
        last = float(w[y > 0].max())                       # 700 nm
        y690, ylast = float(np.interp(last - 10, w, y)), float(np.interp(last, w, y))
        tau = 10.0 / np.log(y690 / ylast)
        out = np.interp(FINE, w, y)
        tail = FINE > last
        out[tail] = ylast * np.exp(-(FINE[tail] - last) / tau)
        out[FINE < w.min()] = 0.0
        qy = (FINE >= 640) & (FINE <= 700)
        _chl_cache = out / out[qy].max()
    return _chl_cache


def chl_a_invitro(wl=FINE) -> np.ndarray:
    """Chl a, (ug/mL)^-1 cm^-1; PhotochemCAD shape with the Qy maximum scaled to the methanol
    coefficient of Zavrel 2015 (1/12.9447)."""
    spec = chl_a_shape() * extracts.chl_car_specific_absorption()["chl_665"]
    return np.interp(np.asarray(wl, float), FINE, spec)


def carotenoid_invitro(key: str, wl=FINE) -> np.ndarray:
    """One carotenoid, (ug/mL)^-1 cm^-1, from its Thrane 2015 specific absorption coefficient."""
    d = gps_data()["pigments"][key]
    shape = gps(key, FINE)
    spec = shape / shape.max() * d["specific_absorption"]["L_g_cm"] / 1000.0
    return np.interp(np.asarray(wl, float), FINE, spec)


def car_pool_invitro(wl=FINE, weights=None) -> np.ndarray:
    """Carotenoid pool, (ug/mL)^-1 cm^-1, rescaled to 0.221 at 470 nm (the extract equation's anchor)."""
    w = weights or DEFAULT_CAR_WEIGHTS
    tot = sum(w.values())
    mix = sum((w[k] / tot) * carotenoid_invitro(k, FINE) for k in w)
    mix *= extracts.chl_car_specific_absorption()["car_470"] / float(np.interp(470.0, FINE, mix))
    return np.interp(np.asarray(wl, float), FINE, mix)


def pc_invitro(wl=FINE, shoulder_height=0.0, shoulder_centre=580.0) -> np.ndarray:
    """C-phycocyanin: main band at 620 nm + optional blue vibronic shoulder (FWHM 50 nm).

    The main band width is solved so that A652/A615 = 0.208 and the height so that A615 equals the
    Bennett & Bogorad coefficient, both exactly, whatever the shoulder.
    """
    from scipy.optimize import brentq
    e = extracts.pbs_specific_absorption()
    r = e["pc_652"] / e["pc_615"]                       # 0.208
    sh = lambda x: shoulder_height * _g(x, shoulder_centre, PC_SHOULDER_FWHM)
    shape = lambda x, f: _g(x, PC_CENTRE, f) + sh(x)
    f = brentq(lambda f: shape(652.0, f) / shape(615.0, f) - r, 5.0, 150.0)
    return e["pc_615"] / shape(615.0, f) * shape(np.asarray(wl, float), f)


def apc_invitro(wl=FINE) -> np.ndarray:
    """Allophycocyanin: 652 nm band + 618 nm shoulder; shoulder height solved for A615/A652 = 0.474."""
    e = extracts.pbs_specific_absorption()
    r = e["apc_615"] / e["apc_652"]                     # 0.474
    m615, m652 = _g(615.0, *APC_MAIN), _g(652.0, *APC_MAIN)
    s615, s652 = _g(615.0, *APC_SHOULDER), _g(652.0, *APC_SHOULDER)
    hs = (r * m652 - m615) / (s615 - r * s652)          # shoulder height relative to main band = 1
    if hs < 0:
        raise ValueError("APC band model cannot satisfy the Bennett & Bogorad cross-term")
    shape = lambda x: _g(x, *APC_MAIN) + hs * _g(x, *APC_SHOULDER)
    scale = e["apc_652"] / shape(652.0)
    return scale * shape(np.asarray(wl, float))


def pe_invitro(wl=FINE) -> np.ndarray:
    """C-phycoerythrin (approximate): Gaussian at 565 nm, FWHM 40 nm, scaled to the Bennett & Bogorad
    PE coefficient at 562 nm."""
    e = extracts.pbs_specific_absorption()
    shape = lambda x: _g(x, *PE_BAND)
    return e["pe_562"] / shape(562.0) * shape(np.asarray(wl, float))


def chl_b_invitro(wl=FINE) -> np.ndarray:
    """Chl b in ethanol, (ug/mL)^-1 cm^-1: Thrane 2015 Gauss-peak shape, maximum = 107 L g^-1 cm^-1."""
    return carotenoid_invitro("Chl.b", wl)


INVITRO = {"Chl": chl_a_invitro, "Car": car_pool_invitro, "PC": pc_invitro, "APC": apc_invitro,
           "PE": pe_invitro, "Chlb": chl_b_invitro}


# --------------------------------------------------------------------------- in vivo transformation
def transform(spec_fine, shift_blue=0.0, shift_red=None, sigma=0.0, pivot=(500.0, 600.0)) -> np.ndarray:
    """Shift and broaden a spectrum on the FINE grid; the integral over FINE is preserved.

    The shift is ``shift_blue`` below pivot[0] and ``shift_red`` above pivot[1] (linear in between),
    so Chl a can move its Soret and Qy bands by different amounts. ``sigma`` (nm) is the Gaussian
    broadening kernel.
    """
    spec = np.asarray(spec_fine, float)
    sr = shift_blue if shift_red is None else shift_red
    d = np.interp(FINE, [pivot[0], pivot[1]], [shift_blue, sr])
    out = np.interp(FINE - d, FINE, spec, left=0.0, right=0.0)
    if sigma > 0:
        step = FINE[1] - FINE[0]
        half = int(np.ceil(4 * sigma / step))
        k = np.exp(-0.5 * (np.arange(-half, half + 1) * step / sigma) ** 2)
        out = np.convolve(out, k / k.sum(), mode="same")
    a0, a1 = trapz(spec, FINE), trapz(out, FINE)
    return out * (a0 / a1) if a1 > 0 else out


PARAM_NAMES = ("chl_shift_soret", "chl_shift_qy", "chl_sigma", "chl_soret_scale", "car_shift", "car_sigma",
               "pc_shift", "apc_shift", "pbs_sigma", "pc_shoulder_height", "pc_shoulder_centre")
# Chl a starts in diethyl ether (Soret 428, Qy 660 nm); in vivo about 437 and 678 nm
# physical bounds: in vivo Synechocystis Chl a ~437 / 678 nm, PC ~620-628 nm, APC ~650-655 nm. Wider
# PBS bounds let the free PBS bands absorb the Chl a misfit (APC drifting to 660 nm, very broad).
PARAM_BOUNDS = {"chl_shift_soret": (0.0, 20.0), "chl_shift_qy": (8.0, 25.0), "chl_sigma": (0.0, 15.0),
                "car_shift": (0.0, 30.0), "car_sigma": (0.0, 20.0), "pc_shift": (0.0, 8.0),
                "apc_shift": (-4.0, 5.0), "pbs_sigma": (0.0, 6.0),
                # package effect flattens the strong Soret band more than Qy
                "chl_soret_scale": (0.5, 1.2),
                # C-PC blue vibronic shoulder (relative height, centre)
                "pc_shoulder_height": (0.0, 0.8), "pc_shoulder_centre": (565.0, 600.0)}
PARAM_START = {"chl_shift_soret": 9.0, "chl_shift_qy": 18.0, "chl_sigma": 5.0, "car_shift": 10.0,
               "car_sigma": 5.0, "pc_shift": 0.0, "apc_shift": 0.0, "pbs_sigma": 3.0,
               "chl_soret_scale": 1.0, "pc_shoulder_height": 0.0, "pc_shoulder_centre": 580.0}


def scale_region(spec_fine, factor, below=550.0, width=10.0) -> np.ndarray:
    """Multiply the part of a spectrum below ``below`` nm by ``factor`` (smooth logistic step),
    then restore the integral over FINE."""
    spec = np.asarray(spec_fine, float)
    w = 1.0 / (1.0 + np.exp((FINE - below) / width))
    out = spec * (1.0 + (factor - 1.0) * w)
    a0, a1 = trapz(spec, FINE), trapz(out, FINE)
    return out * (a0 / a1) if a1 > 0 else out


def invivo_spectra(params: dict, wl=TABLE) -> dict:
    """{pigment: in vivo mass-specific spectrum on ``wl``} for transformation parameters ``params``."""
    p = {**PARAM_START, **(params or {})}
    wl = np.asarray(wl, float)
    chl = transform(chl_a_invitro(FINE), p["chl_shift_soret"], p["chl_shift_qy"], p["chl_sigma"])
    out = {
        "Chl": scale_region(chl, p["chl_soret_scale"]),
        "Car": transform(car_pool_invitro(FINE), p["car_shift"], None, p["car_sigma"]),
        "PC": transform(pc_invitro(FINE, p["pc_shoulder_height"], p["pc_shoulder_centre"]), p["pc_shift"],
                        None, p["pbs_sigma"]),
        "APC": transform(apc_invitro(FINE), p["apc_shift"], None, p["pbs_sigma"]),
    }
    return {k: np.interp(wl, FINE, v) for k, v in out.items()}


def extra_invivo_spectra(params: dict, wl=TABLE, car_amplitude: float = 1.0) -> dict:
    """Approximate in vivo spectra that the calibration data cannot constrain, built with the calibrated
    transform ``params``: PE (phycobiliprotein shift/broadening), Chl b (own shifts, Chl a broadening and
    Soret flattening) and the green carotenoid pool (carotenoid shift/broadening; ``car_amplitude`` = the
    calibrated in vivo / in vitro carotenoid factor)."""
    p = {**PARAM_START, **(params or {})}
    wl = np.asarray(wl, float)
    chlb = transform(chl_b_invitro(FINE), CHLB_SHIFT[0], CHLB_SHIFT[1], p["chl_sigma"])
    out = {
        "PE": transform(pe_invitro(FINE), p["pc_shift"], None, p["pbs_sigma"]),
        "Chlb": scale_region(chlb, p["chl_soret_scale"]),
        "CarGreen": car_amplitude * transform(car_pool_invitro(FINE, GREEN_CAR_WEIGHTS), p["car_shift"], None,
                                              p["car_sigma"]),
    }
    return {k: np.interp(wl, FINE, v) for k, v in out.items()}
