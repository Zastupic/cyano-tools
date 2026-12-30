"""Build and validate the mass-specific Synechocystis reference library.

    python -m website.cyanospectra.build_reference            # calibrate, validate, write JSON
    python -m website.cyanospectra.build_reference --check    # validate the shipped JSON only
    python -m website.cyanospectra.build_reference --extend   # add the approximate spectra (PE; green set)
    python -m website.cyanospectra.build_reference --points   # per-sample points of the page's calibration plots

Calibration data: the Izrael dataset (Synechocystis sp. PCC 6803 WT, integrating sphere; whole cells,
methanol extracts, PBS extracts; T. Danisova), all three growth phases, kept in
website/cyanospectra/data/calibration/ (the page's example buttons serve the exponential-phase cultures).

Two calibration steps, both cross-validated (calibrate on phase _1, test on _2, and vice versa; the
shipped library is calibrated on _1 + _2; phase _3 is not used, decision D9):
1. Shape: shift, broadening, Chl a Soret scale and C-PC shoulder (``invivo.PARAM_NAMES``), by
   minimising the NNLS residual of the whole-cell fits. No extract data is used in this step.
2. Amplitude: one scale factor for Car (relative to Chl a): the median whole-cell / extract Car/Chl on
   the calibration half (volume-independent). APC was tried and rejected (unstable across folds).
   PC/Chl cannot be calibrated this way until the extraction volumes are known.
"""
from __future__ import annotations
import argparse
import json
import math
import sys
import time
from pathlib import Path
import numpy as np
from scipy.optimize import differential_evolution, minimize
from . import extracts, invivo
from .deconvolution import NNLSDeconvolver
from .parsing import parse_table
from .qc import run_qc
from .reference import ReferenceLibrary, LIBRARIES, get_library, MASS_SPECIFIC

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = Path(__file__).parent / "data" / "calibration"   # full three-phase dataset (not served)
FILES = {"whole": "synechocystis_whole_cells_3_phases.xlsx", "chl_car": "synechocystis_methanol_extracts_3_phases.xlsx",
         "pbs": "synechocystis_pbs_extracts_3_phases.xlsx"}
RATIOS = ("Car/Chl", "APC/PC", "PC/Chl", "PBS/Chl")
# 2026-12-25: calibrated on 400-750 nm, the tool's default fit range (developer). With the earlier 450-750
# calibration a 400 nm fit gave Car/Chl ~15 % low; recalibrated on 400-750 the cross-validation matches the
# old 450-750 one (Car/Chl r 0.98 / 0.96, median error 4 %; HH 3_2, a flagged spectrum, excluded as before).
FIT_RANGE = (400.0, 750.0)
# ratios whose numerator amplitude is calibrated against the extracts (volume-independent pairs).
# Only Car: its factor is stable across the cross-validation folds (0.60 vs 0.56). The APC factor was not
# (1.74 vs 0.88), so APC keeps the Bennett & Bogorad anchor (see docs/absorption_spectra.md).
AMPLITUDE_RATIOS = {"Car": "Car/Chl"}
REPORT_PATH = LIBRARIES["synechocystis"].with_suffix(".validation.json")
VERSION = "2.0.0"
CHL_PEAK_RANGE = (670.0, 690.0)
# pigments the calibration fits (PE and Chl b are approximate extras, see extend())
CAL_PIGMENTS = ("Chl", "Car", "PC", "APC")
EXTRA_VERSION = "2.1.0"
PE_SOURCE = ("C-phycoerythrin (approximate): Gaussian band at 565 nm, FWHM 40 nm (540 nm shoulder not modelled), "
             "height = Bennett & Bogorad 1973 PE coefficient at 562 nm, 9.62 (mg/mL)^-1 cm^-1 "
             "(doi:10.1083/jcb.58.2.419); in vivo with the calibrated phycobiliprotein shift/broadening. "
             "Not calibrated on PE-containing cells.")
CHLB_SOURCE = ("Chl b (approximate): Gauss-peak spectrum in ethanol, Thrane et al. 2015 PLoS ONE "
               "(doi:10.1371/journal.pone.0137645, CC BY 4.0; digitised from Lichtenthaler 1987, Methods Enzymol "
               "148:350), 107 L g^-1 cm^-1 at 464 nm; in vivo Soret +8 nm, Qy +3 nm (light-harvesting complexes), "
               "Chl a broadening and Soret flattening. Not calibrated on whole cells.")
CARG_SOURCE = ("Carotenoid pool, green lineage (approximate): equal-mass lutein, beta-carotene, violaxanthin, "
               "neoxanthin Gauss-peak spectra (Kupper et al. 2007; Thrane et al. 2015, CC BY 4.0), scaled to "
               "0.221 (ug/mL)^-1 cm^-1 at 470 nm, cyanobacterial in vivo transform and amplitude factor. "
               "Not calibrated on whole cells.")


# --------------------------------------------------------------------------- data
def load_dataset() -> dict:
    sp = {k: parse_table((EXAMPLES / f).read_bytes()) for k, f in FILES.items()}
    cc = extracts.analyze_extracts(sp["chl_car"], "chl_car")["samples"]
    pb = extracts.analyze_extracts(sp["pbs"], "pbs")["samples"]
    ref, conc = {}, {}
    for n in sp["whole"]["samples"]:
        if n not in cc:
            continue
        chl, car = cc[n]["culture"]["Chl a"], cc[n]["culture"]["Car"]
        conc[n] = {"Chl": chl, "Car": car}
        r = {"Car/Chl": car / chl if chl > 0 else math.nan}
        if n in pb:
            pc, apc = pb[n]["culture"]["PC"], pb[n]["culture"]["APC"]
            conc[n].update({"PC": pc, "APC": apc})
            r.update({"APC/PC": apc / pc if pc > 0 else math.nan, "PC/Chl": pc / chl if chl > 0 else math.nan,
                      "PBS/Chl": (pc + apc) / chl if chl > 0 else math.nan})
        ref[n] = r
    wl = sp["whole"]["wavelength"]
    m = (wl >= FIT_RANGE[0]) & (wl <= FIT_RANGE[1])
    # spectra with a misplaced Chl a maximum (wavelength shift; HH 3_2 in this dataset) are excluded
    shifted = sorted({f["sample"] for f in run_qc(sp["whole"], chl_peak_range=CHL_PEAK_RANGE)
                      if f["code"] == "PEAK_POSITION"})
    return {"wl": wl[m], "samples": {n: y[m] for n, y in sp["whole"]["samples"].items() if n not in shifted},
            "extract_ratios": ref, "extract_conc": conc, "excluded": shifted}


def phase(name: str) -> str:
    return name.rsplit("_", 1)[-1]


# --------------------------------------------------------------------------- library from parameters
def make_library(params: dict, calibration: dict | None = None, amplitude: dict | None = None) -> ReferenceLibrary:
    """amplitude: {pigment: factor}; the pigment's spectrum is multiplied by the factor."""
    spec = invivo.invivo_spectra(params, invivo.TABLE)
    for pig, k in (amplitude or {}).items():
        spec[pig] = spec[pig] * k
    p = {**invivo.PARAM_START, **params}
    common = {"units": MASS_SPECIFIC, "origin": "in vivo (transformed from in vitro)",
              "transform": {k: round(float(v), 3) for k, v in p.items()}}
    amp = {k: round(float(v), 4) for k, v in (amplitude or {}).items()}
    src = {
        "Chl": ("Chl a: PhotochemCAD 2 (diethyl ether; Strain et al. 1963 extinction) shape; Qy maximum scaled to "
                "1/12.9447 (ug/mL)^-1 cm^-1 (methanol, Zavrel et al. 2015 Bio-protocol, doi:10.21769/BioProtoc.1467)",
                "Soret/Qy red-shift + Gaussian broadening, integral preserved"),
        "Car": ("Carotenoid pool: equal-mass beta-carotene, zeaxanthin, echinenone, myxoxanthophyll Gauss-peak spectra "
                "(Kupper et al. 2007; Thrane et al. 2015 PLoS ONE, doi:10.1371/journal.pone.0137645, CC BY 4.0); "
                "scaled to 0.221 (ug/mL)^-1 cm^-1 at 470 nm (Zavrel et al. 2015 / Wellburn 1994)",
                "red-shift + Gaussian broadening, integral preserved"),
        "PC": ("C-phycocyanin: Gaussian band at 620 nm whose width and height reproduce the Bennett & Bogorad 1973 "
               "coefficients at 615 and 652 nm (doi:10.1083/jcb.58.2.419)", "shift + broadening, integral preserved"),
        "APC": ("Allophycocyanin: 652 nm band + 618 nm shoulder reproducing the Bennett & Bogorad 1973 coefficients "
                "at 615 and 652 nm (doi:10.1083/jcb.58.2.419)", "shift + broadening, integral preserved"),
    }
    lib = ReferenceLibrary(version=VERSION, description=(
        "Mass-specific in vivo reference spectra for Synechocystis sp. PCC 6803, (ug/mL)^-1 cm^-1. In vitro shapes "
        "from open sources, anchored to the extract equations, transformed to in vivo with shape parameters "
        "calibrated on whole-cell spectra (Izrael dataset)."))
    for pig, v in spec.items():
        lib.add({"id": f"{pig.lower()}_invivo_synechocystis", "pigment": pig, **common,
                 "method": src[pig][1], "source": src[pig][0],
                 "wavelength": invivo.TABLE.tolist(), "absorbance": [float(f"{x:.6g}") for x in v],
                 **({"amplitude_factor": amp[pig]} if pig in amp else {}),
                 **({"calibration": calibration} if calibration else {})})
    return lib


def _fit_all(lib, wl, samples):
    dec = NNLSDeconvolver(library=lib, pigments=[p for p in CAL_PIGMENTS if p in lib.pigments()],
                          baseline="power_law", select_model=False)
    return {n: dec.fit(wl, y) for n, y in samples.items()}


def objective_factory(wl, samples):
    names = list(samples)
    Y = [samples[n] for n in names]
    norm = [float(np.sum(y ** 2)) for y in Y]
    keys = invivo.PARAM_NAMES

    def f(x):
        lib = make_library(dict(zip(keys, x)))
        dec = NNLSDeconvolver(library=lib, baseline="power_law", select_model=False)
        return float(sum(dec._solve(wl, y, ["Chl", "Car", "PC", "APC"])["rss"] / nm for y, nm in zip(Y, norm)))
    return f


def calibrate(wl, samples, seed=0, maxiter=60) -> dict:
    keys = invivo.PARAM_NAMES
    bounds = [invivo.PARAM_BOUNDS[k] for k in keys]
    f = objective_factory(wl, samples)
    de = differential_evolution(f, bounds, seed=seed, maxiter=maxiter, popsize=10, tol=1e-6, polish=False,
                                x0=[invivo.PARAM_START[k] for k in keys])
    res = minimize(f, de.x, method="Powell", bounds=bounds, options={"xtol": 1e-3, "ftol": 1e-9})
    x = res.x if res.fun <= de.fun else de.x
    return {"params": dict(zip(keys, map(float, x))), "objective": float(min(res.fun, de.fun)),
            "n_spectra": len(samples)}


def amplitude_factors(fits: dict, extract_ratios: dict) -> dict:
    """{pigment: median(whole-cell ratio / extract ratio)} for the volume-independent ratios."""
    out = {}
    for pig, r in AMPLITUDE_RATIOS.items():
        q = [fits[n]["ratios"].get(r) / extract_ratios[n][r] for n in fits
             if n in extract_ratios and extract_ratios[n].get(r) and fits[n]["ratios"].get(r)
             and np.isfinite(fits[n]["ratios"][r]) and np.isfinite(extract_ratios[n][r]) and extract_ratios[n][r] > 0]
        if len(q) >= 3:
            out[pig] = float(np.median(q))
    return out


def calibrate_full(wl, samples, extract_ratios, seed=0, maxiter=60) -> dict:
    c = calibrate(wl, samples, seed, maxiter)
    fits = _fit_all(make_library(c["params"]), wl, samples)
    c["amplitude"] = amplitude_factors(fits, extract_ratios)
    return c


# --------------------------------------------------------------------------- validation
def agreement(pairs) -> dict | None:
    """Whole-cell (a) vs extract (b) pairs -> n, Pearson r, median a/b, median |a-b|/b, slope through the origin.
    One function for the validation report, the calibration plots and the algae check."""
    pairs = [(a, b) for a, b in pairs if a is not None and b is not None and np.isfinite(a) and np.isfinite(b)]
    if len(pairs) < 3:
        return None
    a, b = np.array(pairs, dtype=float).T
    return {"n": len(pairs), "pearson_r": float(np.corrcoef(a, b)[0, 1]),
            "median_ratio_wholecell_to_extract": float(np.median(a / b)),
            "median_abs_rel_error": float(np.median(np.abs(a - b) / b)),
            "slope_through_origin": float(np.dot(a, b) / np.dot(b, b))}


def compare(fits: dict, extract_ratios: dict) -> dict:
    out = {}
    for r in RATIOS:
        st = agreement([(fits[n]["ratios"].get(r), extract_ratios[n].get(r)) for n in fits if n in extract_ratios])
        if st:
            out[r] = st
    return out


# --------------------------------------------------------------------------- calibration plots
POINTS_PATH = LIBRARIES["synechocystis"].with_name("reference_library_synechocystis.calibration_points.json")


def _sig(x, digits=5):
    return None if x is None or not np.isfinite(x) else float(f"{x:.{digits}g}")


def calibration_points(write=True) -> dict:
    """Per-sample points behind the validation table, for the page's calibration plots.

    Whole-cell values are the cross-validated predictions (each phase fitted with the library calibrated on
    the other phase, parameters from the validation report), so the plots show exactly what the table
    summarises. Extract values are per mL culture with the protocol volumes (the PBS volumes of this dataset
    are not recorded: PC and APC are off in scale)."""
    d = load_dataset()
    rep = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
    ext_r, ext_c = d["extract_ratios"], d["extract_conc"]
    points, ratio_stats = [], {r: {"folds": {}} for r in RATIOS}
    for fold, f in rep["cross_validation"].items():
        test = fold.rsplit("_", 1)[-1]
        S = {n: y for n, y in d["samples"].items() if phase(n) == test and n in ext_r}
        fits = _fit_all(make_library(f["params"], amplitude=f["amplitude"]), d["wl"], S)
        for r, v in compare(fits, ext_r).items():
            ratio_stats[r]["folds"][fold] = v
        for n, ft in fits.items():
            points.append({"sample": n, "phase": test, "condition": n.split()[0], "fold": fold,
                           "whole": {p: _sig(ft["pigments"][p]["conc"]) for p in CAL_PIGMENTS},
                           "extract": {p: _sig(v) for p, v in ext_c[n].items()},
                           "ratios_whole": {r: _sig(ft["ratios"].get(r)) for r in RATIOS},
                           "ratios_extract": {r: _sig(v) for r, v in ext_r[n].items()}})
    for r in RATIOS:
        ratio_stats[r]["pooled"] = agreement([(p["ratios_whole"].get(r), p["ratios_extract"].get(r)) for p in points])
    abs_stats = {}
    for pig in CAL_PIGMENTS:
        pair = lambda q: (q["whole"].get(pig), q["extract"].get(pig))     # noqa: E731
        abs_stats[pig] = {"pooled": agreement([pair(q) for q in points]),
                          "by_phase": {ph: agreement([pair(q) for q in points if q["phase"] == ph]) for ph in ("1", "2")}}
    out = {"dataset": "Izrael: Synechocystis sp. PCC 6803 WT, integrating sphere; whole cells, methanol and PBS "
                      "extracts of the same cultures; growth phases _1 and _2 (phase _3 not used: saturated extracts)",
           "fit_range_nm": list(FIT_RANGE), "excluded_samples": d["excluded"],
           "library_version": get_library("synechocystis").version,
           "basis": "cross-validated: each phase fitted with the library calibrated on the other phase",
           "whole_units": "ug/mL of the measured suspension, 1 cm (dilution of the whole-cell samples not recorded)",
           "extract_units": "ug/mL culture, protocol volumes (PBS extraction volumes not recorded)",
           "amplitude_factor_car": rep["final"]["amplitude"].get("Car"),
           "points": points, "ratio_stats": ratio_stats, "absolute_stats": abs_stats}
    if write:
        POINTS_PATH.write_text(json.dumps(out, indent=1), encoding="utf-8")
    return out


def by_condition(fits, extract_ratios, ratio):
    """Median whole-cell/extract ratio per light x CO2 condition (first token of the name)."""
    g = {}
    for n, f in fits.items():
        a, b = f["ratios"].get(ratio), extract_ratios.get(n, {}).get(ratio)
        if a is not None and b is not None and np.isfinite(a) and np.isfinite(b) and b > 0:
            g.setdefault(n.split()[0], []).append(a / b)
    return {k: float(np.median(v)) for k, v in sorted(g.items())}


def run(write=True, seed=0, maxiter=60) -> dict:
    t0 = time.time()
    d = load_dataset()
    wl, S, ext = d["wl"], d["samples"], d["extract_ratios"]
    sets = {ph: {n: y for n, y in S.items() if phase(n) == ph and n in ext} for ph in ("1", "2")}
    report = {"fit_range_nm": list(FIT_RANGE), "excluded_samples": d["excluded"], "cross_validation": {},
              "parametric_baseline": {}}
    for cal, test in (("1", "2"), ("2", "1")):
        c = calibrate_full(wl, sets[cal], ext, seed, maxiter)
        test_fits = _fit_all(make_library(c["params"], amplitude=c["amplitude"]), wl, sets[test])
        report["cross_validation"][f"calibrate_{cal}_test_{test}"] = {
            "params": c["params"], "amplitude": c["amplitude"], "test": compare(test_fits, ext),
            "test_shape_only": compare(_fit_all(make_library(c["params"]), wl, sets[test]), ext)}
    allset = {**sets["1"], **sets["2"]}
    final = calibrate_full(wl, allset, ext, seed, maxiter)
    cal_info = {"dataset": "Izrael (Synechocystis sp. PCC 6803 WT, integrating sphere), phases _1 + _2",
                "excluded_samples": d["excluded"],
                "n_spectra": final["n_spectra"], "fit_range_nm": list(FIT_RANGE), "objective": final["objective"],
                "amplitude_ratios": AMPLITUDE_RATIOS, "date": time.strftime("%Y-%m-%d")}
    lib = make_library(final["params"], cal_info, final["amplitude"])
    fits = _fit_all(lib, wl, allset)
    report["final"] = {"params": final["params"], "amplitude": final["amplitude"], "in_sample": compare(fits, ext),
                       "by_condition_PC/Chl": by_condition(fits, ext, "PC/Chl"),
                       "by_condition_Car/Chl": by_condition(fits, ext, "Car/Chl"),
                       "median_r2": float(np.median([f["fit"]["r2"] for f in fits.values()])),
                       "median_rmse": float(np.median([f["fit"]["rmse"] for f in fits.values()]))}
    base = _fit_all(get_library("parametric"), wl, allset)
    report["parametric_baseline"] = compare(base, ext)
    report["seconds"] = round(time.time() - t0, 1)
    if write:
        LIBRARIES["synechocystis"].write_text(lib.to_json(), encoding="utf-8")
        REPORT_PATH.write_text(json.dumps(report, indent=1), encoding="utf-8")
        from .reference import _cache
        _cache.pop("synechocystis", None)
        extend(write=True)              # re-add the approximate extras on top of the new calibration
        calibration_points(write=True)  # the per-sample points of the page's calibration plots
        leave_one_culture_out(write=True)
    return report


def check() -> dict:
    """Validate the shipped library on the calibration data (in-sample; for regression tests)."""
    d = load_dataset()
    S = {n: y for n, y in d["samples"].items() if phase(n) in ("1", "2") and n in d["extract_ratios"]}
    fits = _fit_all(get_library("synechocystis"), d["wl"], S)
    return {"in_sample": compare(fits, d["extract_ratios"]),
            "median_r2": float(np.median([f["fit"]["r2"] for f in fits.values()]))}


def evaluate_methods(write=True) -> dict:
    """Score each deconvolution method of the tool (pipeline.analyze, shipped library, FIT_RANGE,
    pigmentation 'pbs') against the extracts on phases _1 + _2:
      nnls           reference spectra (the tool's default)
      gaussian       Gaussian pigment shapes (tied templates of the reference spectra; the tool's Gaussian)
      gaussian_free  independent generic bands (only their area-to-concentration factors use the
                     library, so this is close to an independent test)
    In-sample for the shipped library. Stored in the report under 'method_check'."""
    from .pipeline import analyze
    d = load_dataset()
    S = {n: y for n, y in d["samples"].items() if phase(n) in ("1", "2") and n in d["extract_ratios"]}
    runs = {"nnls": ("nnls", {}), "gaussian": ("gaussian", {"band_mode": "shapes"}),
            "gaussian_free": ("gaussian", {"band_mode": "free"})}
    out = {}
    for key, (m, opts) in runs.items():
        res = analyze({"spectra": {"wavelength": d["wl"], "samples": S}, "library": "synechocystis",
                       "pigmentation": "pbs",
                       "deconvolution": {"method": [m], "range": list(FIT_RANGE), m: opts},
                       "uncertainty": {"n": 0}, "interpret": False})
        fits = {n: by[m] for n, by in res["deconvolution"].items() if m in by}
        out[key] = {"basis": "in-sample (shipped library)", **compare(fits, d["extract_ratios"]),
                    "median_r2": float(np.median([f["fit"]["r2"] for f in fits.values()]))}
    if write and REPORT_PATH.is_file():
        rep = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
        rep["method_check"] = out
        REPORT_PATH.write_text(json.dumps(rep, indent=1), encoding="utf-8")
    return out


def fisher_ci(r: float, n: int, z: float = 1.96) -> list | None:
    """95 % confidence interval of a Pearson r (Fisher transformation; assumes n independent points)."""
    if n < 4 or not np.isfinite(r) or abs(r) >= 1:
        return None
    return [float(np.tanh(np.arctanh(r) + s * z / np.sqrt(n - 3))) for s in (-1, 1)]


def culture(name: str) -> str:
    """'HL 1_2' -> 'HL 1': the culture; its growth phases are not independent samples."""
    return name.rsplit("_", 1)[0]


def _loco_one(args):
    """Refit the shape parameters without one culture (from the shipped values), then fit that culture."""
    left, wl, S, ext, start = args
    train = {n: y for n, y in S.items() if culture(n) != left}
    test = {n: y for n, y in S.items() if culture(n) == left}
    keys = invivo.PARAM_NAMES
    f = objective_factory(wl[::3], {n: y[::3] for n, y in train.items()})
    res = minimize(f, [start[k] for k in keys], method="Powell", bounds=[invivo.PARAM_BOUNDS[k] for k in keys],
                   options={"maxfev": 350, "xtol": 1e-2, "ftol": 1e-6})
    params = dict(zip(keys, map(float, res.x)))
    amp = amplitude_factors(_fit_all(make_library(params), wl, train), ext)
    fits = _fit_all(make_library(params, amplitude=amp), wl, test)
    return left, amp, {n: ft["ratios"] for n, ft in fits.items()}


def loco_stats(points: list) -> dict:
    """{ratio: agreement + 95 % CI of r + largest deviation} of the leave-one-culture-out points."""
    out = {}
    for r in RATIOS:
        pairs = [(p["whole"].get(r), p["extract"].get(r)) for p in points]
        st = agreement(pairs)
        if st:
            dev = [abs(a / b - 1.0) for a, b in pairs if a is not None and b]
            out[r] = {**st, "r_ci95": fisher_ci(st["pearson_r"], st["n"]), "max_abs_rel_error": float(max(dev))}
    return out


def leave_one_culture_out(write=True, workers=4) -> dict:
    """Stricter test than the two growth-phase folds, which share their cultures: the shape parameters and the
    carotenoid factor are refitted without one whole culture, which is then predicted; repeated for every culture.
    Stored in the report under 'leave_one_culture_out'."""
    from concurrent.futures import ProcessPoolExecutor
    d = load_dataset()
    ext = d["extract_ratios"]
    S = {n: y for n, y in d["samples"].items() if phase(n) in ("1", "2") and n in ext}
    rep = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
    names = sorted({culture(n) for n in S})
    jobs = [(c, d["wl"], S, ext, rep["final"]["params"]) for c in names]
    points, car = [], []
    with ProcessPoolExecutor(workers) as ex:
        for left, amp, ratios in ex.map(_loco_one, jobs):
            car.append(amp.get("Car"))
            points += [{"sample": n, "culture": left, "whole": {r: _sig(q.get(r)) for r in RATIOS},
                        "extract": {r: _sig(ext[n].get(r, np.nan)) for r in RATIOS}} for n, q in ratios.items()]
    out = {"basis": "leave one culture out: shapes and carotenoid factor refitted without the culture, then predicted",
           "n_cultures": len(names), "n_spectra": len(points), "car_factor_range": [min(car), max(car)],
           "ratios": loco_stats(points), "points": points}
    if write:
        rep["leave_one_culture_out"] = out
        REPORT_PATH.write_text(json.dumps(rep, indent=1), encoding="utf-8")
    return out


def interval_summary(write=True) -> dict:
    """Median half-width (%) of the 95% fit range per ratio (``uncertainty.fit_interval``) and the largest systematic
    misfit (``qc.residual_misfit``) of the calibration spectra, for the page text. Report key 'fit_interval'."""
    from .qc import residual_misfit
    from .uncertainty import fit_interval
    d = load_dataset()
    lib, pigs = get_library("synechocystis"), ["Chl", "Car", "PC", "APC"]
    dec = NNLSDeconvolver(library=lib, pigments=pigs, baseline="power_law", select_model=False)
    A, half, mis = lib.matrix(d["wl"], pigs, {}), {r: [] for r in RATIOS}, []
    names = [n for n in d["samples"] if phase(n) in ("1", "2") and n in d["extract_ratios"]]
    for n in names:
        f = dec.fit(d["wl"], d["samples"][n])
        iv = fit_interval(A, d["wl"], f["observed"], pigs, f)
        mis.append(residual_misfit(d["wl"], f["observed"], f["residual"]))
        for r in RATIOS:
            half[r].append(50.0 * (iv[f"ratio:{r}"][1] - iv[f"ratio:{r}"][0]) / f["ratios"][r])
    out = {"n": len(names), "median_half_width_percent": {r: round(float(np.median(v)), 2) for r, v in half.items()},
           "max_misfit": round(float(max(mis)), 4)}
    if write:
        rep = json.loads(REPORT_PATH.read_text(encoding="utf-8"))
        rep["fit_interval"] = out
        REPORT_PATH.write_text(json.dumps(rep, indent=1), encoding="utf-8")
    return out


def _extra_record(pig, units_src, method, wl, y, rid, transform):
    return {"id": rid, "pigment": pig, "units": MASS_SPECIFIC, "origin": "in vivo (transformed from in vitro)",
            "calibrated": False, "method": method, "source": units_src,
            "transform": {k: round(float(v), 3) for k, v in transform.items()},
            "wavelength": wl.tolist(), "absorbance": [float(f"{x:.6g}") for x in y]}


def extend(write=True) -> dict:
    """Add the approximate spectra without touching the calibrated ones:
    - PE to the Synechocystis (cyanobacteria) library;
    - the green-lineage library (Chl a as calibrated, Chl b, green carotenoid pool).
    Both use the shipped calibration's transform parameters and carotenoid amplitude factor."""
    lib = get_library("synechocystis")
    chl = lib.select("Chl")
    params = chl["transform"]
    car_amp = float(lib.select("Car").get("amplitude_factor", 1.0))
    ex = invivo.extra_invivo_spectra(params, invivo.TABLE, car_amplitude=car_amp)
    method = "shift + broadening with the calibrated Synechocystis transform, integral preserved"
    d = lib.to_dict()
    d["spectra"] = [r for r in d["spectra"] if r["pigment"] != "PE"]
    d["spectra"].append(_extra_record("PE", PE_SOURCE, method, invivo.TABLE, ex["PE"], "pe_invivo_cyanobacteria",
                                     {"pc_shift": params["pc_shift"], "pbs_sigma": params["pbs_sigma"]}))
    d["version"] = EXTRA_VERSION
    d["description"] = (lib.description.split(" Approximate extra")[0] +
                        " Approximate extra (not calibrated): phycoerythrin.")
    green = ReferenceLibrary(version=EXTRA_VERSION, description=(
        "Approximate mass-specific in vivo reference spectra for green algae and plants, (ug/mL)^-1 cm^-1: Chl a as in "
        "the calibrated Synechocystis set, Chl b and a lutein/beta-carotene/violaxanthin/neoxanthin pool from "
        "Thrane et al. 2015 Gauss-peak spectra with the same in vivo transform. Not calibrated on green cells: "
        "concentrations and ratios are indicative."))
    green.add({**{k: v for k, v in chl.items() if k not in ("id", "calibration")},
               "id": "chl_invivo_green", "calibrated": False,
               "source": chl["source"] + " (in vivo shape calibrated on Synechocystis, assumed here)"})
    green.add(_extra_record("Chlb", CHLB_SOURCE, method, invivo.TABLE, ex["Chlb"], "chlb_invivo_green",
                            {"chlb_shift_soret": invivo.CHLB_SHIFT[0], "chlb_shift_qy": invivo.CHLB_SHIFT[1],
                             "chl_sigma": params["chl_sigma"], "chl_soret_scale": params["chl_soret_scale"]}))
    green.add(_extra_record("Car", CARG_SOURCE, method, invivo.TABLE, ex["CarGreen"], "car_invivo_green",
                            {"car_shift": params["car_shift"], "car_sigma": params["car_sigma"],
                             "amplitude_factor": car_amp}))
    if write:
        LIBRARIES["synechocystis"].write_text(json.dumps(d, indent=1), encoding="utf-8")
        LIBRARIES["green"].write_text(green.to_json(), encoding="utf-8")
    return {"synechocystis": [r["pigment"] for r in d["spectra"]], "green": green.pigments()}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="validate the shipped library only")
    ap.add_argument("--methods", action="store_true",
                    help="score the tool's methods (Gaussian, NNLS) against the extracts; adds 'method_check' to the report")
    ap.add_argument("--extend", action="store_true",
                    help="add the approximate PE spectrum and write the green-lineage library")
    ap.add_argument("--algae", action="store_true",
                    help="write the approximate algal libraries (chromista, red, crypto, farred; cyanospectra.algae)")
    ap.add_argument("--import-cw2019b", nargs=3, metavar=("MMC1", "MMC2", "MMC3"),
                    help="convert the Clementson & Wojtasiewicz 2019b Excel files into data/validation_cw2019b.json")
    ap.add_argument("--validate-algae", action="store_true",
                    help="fit the Clementson & Wojtasiewicz cultures and compare with HPLC (writes the .report.json)")
    ap.add_argument("--points", action="store_true",
                    help="write the per-sample calibration points (page plots) from the shipped validation report")
    ap.add_argument("--loco", action="store_true",
                    help="leave-one-culture-out test of the reference spectra (adds it to the validation report)")
    ap.add_argument("--intervals", action="store_true",
                    help="median fit uncertainty of the calibration spectra (adds it to the validation report)")
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--maxiter", type=int, default=60)
    a = ap.parse_args(argv)
    from . import algae
    if a.algae:
        rep = algae.build_libraries(write=not a.no_write)
    elif a.import_cw2019b:
        rep = algae.import_cw2019b(*a.import_cw2019b, write=not a.no_write)
    elif a.validate_algae:
        rep = algae.validate_cw2019b(write=not a.no_write)["summary"]
    elif a.extend:
        rep = extend(write=not a.no_write)
    elif a.points:
        rep = {k: v for k, v in calibration_points(write=not a.no_write).items() if k != "points"}
    elif a.loco:
        rep = {k: v for k, v in leave_one_culture_out(write=not a.no_write).items() if k != "points"}
    elif a.intervals:
        rep = interval_summary(write=not a.no_write)
    elif a.methods:
        rep = evaluate_methods(write=not a.no_write)
    else:
        rep = check() if a.check else run(write=not a.no_write, maxiter=a.maxiter)
    json.dump(rep, sys.stdout, indent=1)
    print()


if __name__ == "__main__":
    main()
