"""Single entry point: analyze(payload: dict) -> dict (JSON-serializable, no file I/O, no global state)."""
from __future__ import annotations
import io
import json
import numpy as np
import pandas as pd
from ._utils import as_spectra, to_jsonable, group_of, trapz
from .interpretation import interpret_ratios
from .deconvolution import deconvolve, get_deconvolver
from .reference import get_library
from .pigments import PIGMENTATION, nominal_bands, default_model_pigments
from .parsing import parse_table, parse_metadata
from .preprocessing import preprocess
from .qc import run_qc, has_errors

VERSION = "0.1.0"
# Chosen from the synthetic benchmark (see README): NNLS is most robust across noise, band overlap and
# scattering-correction error; the Gaussian fit gives band centres/widths and is equally good with a joint baseline.
DEFAULT_METHOD = "nnls"
DEFAULT_UNCERTAINTY = {"method": "bootstrap", "n": 30, "seed": 0}
_RESERVED = {"method", "range", "options", "uncertainty", "gaussian", "nnls", "manual"}
# relative difference between NNLS and Gaussian ratios that raises METHOD_DISAGREEMENT
DISAGREEMENT_THRESHOLD = 0.20


def _groups(names, meta, grouping):
    """Replicate groups: metadata 'group' field wins, else the grouping mode applied to the name."""
    mode = (grouping or {}).get("mode", "trailing") if isinstance(grouping, dict) else (grouping or "trailing")
    out = {}
    for n in names:
        m = meta.get(n) if isinstance(meta.get(n), dict) else {}
        out[n] = m.get("group") or group_of(n, mode)
    return out


def method_disagreement(ratios_by_method: dict, threshold: float = DISAGREEMENT_THRESHOLD) -> list:
    """QC findings where two methods give ratios differing by more than ``threshold`` (relative)."""
    out = []
    for name, by in ratios_by_method.items():
        if len(by) < 2:
            continue
        (m1, r1), (m2, r2) = list(by.items())[:2]
        for k in sorted(set(r1) & set(r2)):
            a, b = r1[k], r2[k]
            if a is None or b is None or not (np.isfinite(a) and np.isfinite(b)) or max(abs(a), abs(b)) == 0:
                continue
            rel = abs(a - b) / max(abs(a), abs(b))
            if rel > threshold:
                out.append({"code": "METHOD_DISAGREEMENT", "severity": "warning", "sample": name,
                            "message": f"{name}: {k} differs between {m1} ({a:.3g}) and {m2} ({b:.3g}) "
                                       f"by {rel:.0%}.", "value": rel})
    return out


def _methods(spec):
    if spec in (None, "both"):
        return [DEFAULT_METHOD] + [m for m in ("gaussian", "nnls") if m != DEFAULT_METHOD]
    return [spec] if isinstance(spec, str) else list(spec)


def analyze(payload: dict) -> dict:
    """Run the full chain: parsing -> QC -> preprocessing -> deconvolution -> derived parameters -> interpretation.

    payload keys (all but 'spectra' optional):
      spectra        parsed spectra dict, or pasted text / bytes / path (parsed with parse_table)
      metadata       {sample: {...}} or table; a 'group' field defines replicate groups
      grouping       {'mode': 'trailing'|'first_number'|'none'} for samples without a metadata group
      library        built-in reference library name: 'parametric' (default), 'synechocystis' or 'green'
      pigmentation   which pigments the organism has (pigments.PIGMENTATION key: 'pbs', 'pbs_pe',
                     'chl_car', 'green'); limits both methods to those pigments (PE on/off explicitly).
                     Omitted: every library pigment, PE by model selection (the original behaviour)
      qc             kwargs of run_qc
      preprocessing  {'scattering': 'power_law'|'offset'|None, 'smoothing': 'savgol', 'normalise': ..,
                      'average_replicates': bool, 'drop': [names]}
      deconvolution  {'method': 'nnls'|'gaussian'|'both'|[..], 'range': [lo, hi], 'baseline': ..,
                      'gaussian': {.., 'band_mode': 'free'|'shapes'}, 'nnls': {..}}  (default baseline: joint 'power_law' unless a
                      scattering correction is requested in preprocessing)
                     'manual': {sample: {method: params}} assembles that sample's result from parameters set by
                      hand (``Deconvolver.manual``) instead of fitting; the result carries ``manual: True``
      uncertainty    {'method': 'bootstrap'|'monte_carlo', 'n': 30, 'seed': 0}; n=0 disables
      interpret      bool (default True) - rule-based interpretation of the ratios
    """
    p = dict(payload)
    spectra = p["spectra"]
    # strings are parsed as text, never opened as paths (parse_table(allow_paths=False))
    spectra = as_spectra(spectra if isinstance(spectra, dict) else parse_table(spectra))
    meta = parse_metadata(p["metadata"]) if p.get("metadata") is not None else spectra.get("metadata") or {}
    groups = _groups(list(spectra["samples"]), meta, p.get("grouping"))
    lib = get_library(p.get("library") or "parametric")
    pigm = p.get("pigmentation")
    if pigm is not None and pigm not in PIGMENTATION:
        raise ValueError(f"unknown pigmentation '{pigm}', choose from {sorted(PIGMENTATION)}")
    allowed = [x for x in lib.pigments() if x in PIGMENTATION[pigm]] if pigm else None
    if pigm and not allowed:
        raise ValueError(f"library '{p.get('library')}' has none of the pigments of '{pigm}'")
    qc = run_qc(spectra, groups=groups, **(p.get("qc") or {}))
    pre_cfg = p.get("preprocessing") or {}
    pre, log = preprocess(spectra, pre_cfg, groups)
    dcfg = p.get("deconvolution") or {}
    methods = _methods(dcfg.get("method"))
    shared = {**{k: v for k, v in dcfg.items() if k not in _RESERVED}, **(dcfg.get("options") or {})}
    shared.setdefault("baseline", "none" if pre_cfg.get("scattering") else "power_law")
    unc = p.get("uncertainty", DEFAULT_UNCERTAINTY)
    wl, S = pre["wavelength"], pre["samples"]
    if dcfg.get("range"):
        m = (wl >= dcfg["range"][0]) & (wl <= dcfg["range"][1])
        wl, S = wl[m], {n: y[m] for n, y in S.items()}
    conc_per_area = None
    if lib.mass_specific:
        conc_per_area = {}
        for pig in lib.pigments():
            a = trapz(lib.render(wl, pig), wl)
            if a > 0:
                conc_per_area[pig] = 1.0 / a
    out = {"version": VERSION, "qc": qc, "qc_has_errors": has_errors(qc), "preprocessing_log": log,
           "library": {"name": p.get("library") or "parametric", "version": lib.version,
                       "units": lib.units, "description": lib.description},
           "ratio_basis": "mass" if lib.mass_specific else "area", "groups": groups,
           "pigmentation": pigm, "pigments_model": allowed or default_model_pigments(lib.pigments()),
           "default_method": methods[0], "methods": methods, "wavelength": wl, "deconvolution": {},
           "ratios": {}, "ratios_by_method": {}, "pigments": {}, "interpretation": {}, "metadata": meta,
           "settings": to_jsonable({k: v for k, v in p.items() if k not in ("spectra", "metadata")})}
    for name, y in S.items():
        out["deconvolution"][name], out["ratios_by_method"][name] = {}, {}
        for m in methods:
            opts = {**shared, **(dcfg.get(m) or {})}
            if allowed:
                opts.setdefault("include_pe", "PE" in allowed)
            if m == "nnls" or (m == "gaussian" and opts.get("band_mode") == "shapes"):
                opts.setdefault("library", lib)
                if allowed:
                    opts.setdefault("pigments", allowed)
            elif m == "gaussian":
                if conc_per_area:
                    opts.setdefault("conc_per_area", conc_per_area)
                if allowed:
                    bands = opts.get("bands") or nominal_bands(PIGMENTATION[pigm])
                    opts["bands"] = [b for b in bands if b["pigment"] in PIGMENTATION[pigm]]
                    if not opts["bands"]:
                        raise ValueError("no Gaussian band belongs to the chosen pigmentation")
            manual = ((dcfg.get("manual") or {}).get(name) or {}).get(m)
            try:
                if manual:   # parameters set by hand (CyanoTools): assembled, not optimised
                    res = get_deconvolver(m, **opts).manual(wl, y, manual)
                else:
                    res = deconvolve(wl, y, m, uncertainty=unc if unc else None, **opts)
            except Exception as e:  # keep going; report structured failure
                out["qc"].append({"code": "FIT_FAILED", "severity": "error", "sample": name,
                                  "message": f"{m} fit failed: {e}", "value": None})
                continue
            out["deconvolution"][name][m] = res
            out["ratios_by_method"][name][m] = res["ratios"]
        first = next((m for m in methods if m in out["deconvolution"][name]), None)
        if first:
            r = out["deconvolution"][name][first]
            out["ratios"][name] = r["ratios"]
            out["pigments"][name] = r["pigments"]
            if p.get("interpret", True):
                out["interpretation"][name] = interpret_ratios(r["ratios"], p.get("thresholds"),
                                                               r.get("ratio_basis", "area"))
    if (dcfg.get("nnls") or {}).get("package") and lib.mass_specific:
        # the cell-size correction applies to the reference-spectra fit only: comparing it with the uncorrected
        # Gaussian fit would flag the correction itself (CyanoTools, 2026-12-27)
        out["qc"].append({"code": "METHOD_COMPARISON_SKIPPED", "severity": "info", "sample": None, "value": None,
                          "message": "Methods not compared: the cell-size correction applies to the reference-"
                                     "spectra fit only, not to the Gaussian bands."})
    else:
        out["qc"] += method_disagreement(out["ratios_by_method"])
    out["qc_has_errors"] = has_errors(out["qc"])
    return to_jsonable(out)


def to_json(result: dict) -> str:
    """Session file: the full result (incl. settings and preprocessing log) as JSON text."""
    return json.dumps(to_jsonable(result))


def from_json(text: str) -> dict:
    return json.loads(text)


def export_excel(result: dict) -> bytes:
    """Excel workbook as bytes (ratios, pigments, bands, fit quality, QC). Nothing is written to disk."""
    rat, pig, bands, fit = [], [], [], []
    for n, by in result["deconvolution"].items():
        for m, r in by.items():
            unc = (r.get("uncertainty") or {}).get("metrics", {})
            rat.append({"sample": n, "method": m, **{k: v for k, v in r["ratios"].items()},
                        **{f"{k} sd": unc[f"ratio:{k}"]["sd"] for k in r["ratios"] if f"ratio:{k}" in unc}})
            pig.append({"sample": n, "method": m, **{f"{k} area": v["area"] for k, v in r["pigments"].items()},
                        **{f"{k} share": v["share"] for k, v in r["pigments"].items()}})
            bands += [{"sample": n, "method": m, **b} for b in r["bands"]]
            fit.append({"sample": n, "method": m, **r["fit"]})
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        for name, rows in (("Ratios", rat), ("Pigments", pig), ("Bands", bands), ("Fit", fit),
                           ("QC", [{k: v for k, v in f.items()} for f in result["qc"]])):
            pd.DataFrame(rows if rows else [{}]).to_excel(xw, sheet_name=name, index=False)
    return buf.getvalue()
