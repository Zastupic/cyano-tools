"""Tests of the vendored cyanospectra library (website/cyanospectra).

Part 1 is ported from upstream tests/test_all.py (cyanospectra 0.1.0). Tests of the parts that are
not vendored (agent.py, classification models) are left out; everything else is unchanged.
Part 2 covers the CyanoTools patches (parser, grouping, mass-specific references, extracts).
"""
import json
import math
from pathlib import Path

import numpy as np
import pytest
from matplotlib.figure import Figure

import website.cyanospectra as cs
from website.cyanospectra import extracts, invivo, viz
from website.cyanospectra.reference import ReferenceLibrary, MASS_SPECIFIC
from website.cyanospectra.synthetic import generate_spectrum, generate_dataset

pytestmark = pytest.mark.absorption

WL = np.arange(400.0, 751.0)
EXAMPLES = Path(__file__).resolve().parents[1] / "website" / "cyanospectra" / "data" / "calibration"  # full example dataset


# =============================================================================== Part 1: upstream
def test_synthetic_is_seeded_and_truth_consistent():
    a, b = generate_spectrum(seed=5), generate_spectrum(seed=5)
    assert np.array_equal(a["absorbance"], b["absorbance"])
    t = a["truth"]
    assert abs(t["ratios"]["PC/Chl"] - 0.52) < 0.01
    for p, amt in t["composition"].items():
        assert sum(x["area"] for x in t["bands"] if x["pigment"] == p) == pytest.approx(amt)
    n = generate_spectrum(noise_sd=0, seed=1)
    assert np.allclose(n["absorbance"], n["truth"]["clean"] + n["truth"]["scattering"])


def _table(sep, dec):
    rows = [["wavelength", "WT_LL_rep1", "WT_LL_rep2"]] + [[str(w), f"{0.5 + w / 5000:.3f}".replace(".", dec),
                                                            f"{0.51 + w / 5000:.3f}".replace(".", dec)] for w in range(400, 421)]
    return "\n".join(sep.join(r) for r in rows)


@pytest.mark.parametrize("sep,dec", [("\t", "."), ("\t", ","), (";", ","), (",", "."), (" ", ".")])
def test_parse_pasted_delimiters_and_decimals(sep, dec):
    sp = cs.parse_pasted(_table(sep, dec))
    assert list(sp["samples"]) == ["WT_LL_rep1", "WT_LL_rep2"]
    assert sp["wavelength"][0] == 400 and sp["wavelength"][-1] == 420
    assert sp["samples"]["WT_LL_rep1"][0] == pytest.approx(0.58, abs=1e-6)


def test_parse_resamples_to_1nm_and_handles_descending_order():
    txt = "wl\tA\n" + "\n".join(f"{w}\t{w / 1000}" for w in range(750, 399, -5))
    sp = cs.parse_pasted(txt)
    assert np.allclose(np.diff(sp["wavelength"]), 1.0)
    assert sp["samples"]["A"][0] == pytest.approx(0.4)


def test_parse_excel_roundtrip(tmp_path):
    import pandas as pd
    p = tmp_path / "x.xlsx"
    pd.DataFrame({"wavelength": WL, "s1": generate_spectrum(seed=1)["absorbance"]}).to_excel(p, index=False)
    assert len(cs.parse_table(p)["wavelength"]) == 351
    assert len(cs.parse_table(p.read_bytes())["wavelength"]) == 351


def test_metadata():
    m = cs.parse_metadata("sample,strain,light\nA_rep1,WT,LL\nB_rep1,MUT,HL")
    assert m["B_rep1"]["light"] == "HL"
    assert cs.metadata_from_names(["WT_LL_rep1"])["WT_LL_rep1"]["light"] == "LL"


def test_qc_findings():
    good = generate_spectrum(seed=1)["absorbance"]
    sp = {"wavelength": WL, "samples": {"good": good, "sat": good * 5, "neg": good - 0.3}}
    codes = {(f["code"], f["sample"]) for f in cs.run_qc(sp)}
    assert ("SATURATION", "sat") in codes and ("NEGATIVE_VALUES", "neg") in codes
    assert not any(c == "SATURATION" and s == "good" for c, s in codes)


def test_qc_outlier_replicate_and_range():
    base = generate_spectrum(seed=1, noise_sd=0.001)["absorbance"]
    sp = {"wavelength": WL, "samples": {"S_rep1": base, "S_rep2": base + 0.001, "S_rep3": base * 1.6}}
    f = cs.run_qc(sp)
    assert [x["sample"] for x in f if x["code"] == "OUTLIER_REPLICATE"] == ["S_rep3"]
    narrow = {"wavelength": WL[:100], "samples": {"a": base[:100]}}
    assert any(x["code"] == "NARROW_RANGE" and x["severity"] == "error" for x in cs.run_qc(narrow))


def test_preprocessing_logged_and_scattering_reduces_baseline():
    s = generate_spectrum(seed=2, noise_sd=0.001)
    sp = {"wavelength": WL, "samples": {"a": s["absorbance"]}}
    out, log = cs.preprocess(sp, {"scattering": "power_law", "smoothing": "savgol", "normalise": "chl_peak"})
    assert [l["step"] for l in log] == ["scattering", "smoothing", "normalise"]
    assert "a500" in log[0]["details"]["a"]
    assert abs(out["samples"]["a"][260:301].max() - 1.0) < 1e-9
    out2, _ = cs.preprocess(sp, {"scattering": "power_law"})
    assert abs(out2["samples"]["a"][-10:].mean()) < 0.02


def test_average_replicates():
    s = generate_spectrum(seed=2)["absorbance"]
    sp = {"wavelength": WL, "samples": {"G_rep1": s, "G_rep2": s + 0.02}}
    out, log = cs.preprocess(sp, {"average_replicates": True})
    assert list(out["samples"]) == ["G"] and np.allclose(out["samples"]["G"], s + 0.01)


def test_reference_library_documents_origin_and_unit_area():
    lib = cs.default_library()
    for rec in lib.spectra:
        assert rec["origin"] and rec["method"] and rec["source"]
    S = lib.matrix(WL, ["Chl", "PC"])
    assert S.shape == (351, 2) and (S >= 0).all()
    with pytest.raises(ValueError):
        lib.add({"id": "x", "pigment": "PC", "bands": []})


def test_user_can_add_spectrum_without_code_change():
    lib = cs.ReferenceLibrary.load()
    lib.add({"id": "pc_measured", "pigment": "PC", "origin": "in vitro", "solvent": "phosphate buffer",
             "method": "spectrophotometer", "source": "own data", "wavelength": [500, 620, 740], "absorbance": [0, 1, 0]})
    assert lib.render(WL, "PC", "pc_measured").shape == (351,)


def test_recovers_known_ratios_noise_free_no_jitter():
    s = generate_spectrum(noise_sd=0.0, seed=1)
    y = s["absorbance"] - s["truth"]["scattering"]
    for method in ("gaussian", "nnls"):
        r = cs.deconvolve(WL, y, method)
        for k, t in s["truth"]["ratios"].items():
            assert abs(r["ratios"][k] - t) / t < 0.03, (method, k)


@pytest.mark.parametrize("method", ["gaussian", "nnls"])
def test_recovers_known_ratios_realistic_conditions(method):
    c = cs.run_condition(noise_sd=0.002, scatter_mode="joint", n_rep=8, seed=11, methods=(method,))["methods"][method]
    assert c["median_rel_error"] < 0.08, c
    assert c["failure_rate_25pct"] < 0.15, c


def test_gaussian_exact_without_noise_and_centres_within_bound():
    s = generate_spectrum(noise_sd=0.0, seed=1)
    y = s["absorbance"] - s["truth"]["scattering"]
    r = cs.deconvolve(WL, y, "gaussian")
    assert r["fit"]["rmse"] < 1e-5
    for b in r["bands"]:
        assert abs(b["centre"] - next(n for n in cs.get_deconvolver("gaussian").bands if n["name"] == b["name"])["centre"]) <= 5 + 1e-6
    for k, v in s["truth"]["ratios"].items():
        assert r["ratios"][k] == pytest.approx(v, rel=0.02)


def test_pe_strain_is_detected_by_information_criterion():
    s = generate_spectrum({"PE": 8.0}, noise_sd=0.001, seed=4)
    r = cs.deconvolve(WL, s["absorbance"], "gaussian", baseline="power_law")
    assert any(b["pigment"] == "PE" for b in r["bands"])
    assert r["pigments"]["PE"]["area"] == pytest.approx(8.0, rel=0.3)


def test_nnls_weights_nonnegative_and_common_interface():
    s = generate_spectrum(seed=1)
    r = cs.deconvolve(WL, s["absorbance"], "nnls", baseline="power_law")
    assert all(p["area"] >= 0 for p in r["pigments"].values())
    g = cs.deconvolve(WL, s["absorbance"], "gaussian", baseline="power_law")
    assert set(r) >= {"fitted", "residual", "pigments", "ratios", "fit"} and set(g) >= set(r) - {"x"}


def test_uncertainty_is_seeded_and_reasonable():
    s = generate_spectrum(seed=1)
    kw = dict(baseline="power_law", uncertainty={"method": "bootstrap", "n": 15, "seed": 7})
    a = cs.deconvolve(WL, s["absorbance"], "nnls", **kw)["uncertainty"]["metrics"]["ratio:PC/Chl"]
    b = cs.deconvolve(WL, s["absorbance"], "nnls", **kw)["uncertainty"]["metrics"]["ratio:PC/Chl"]
    assert a == b and a["sd"] > 0 and a["ci95"][0] <= a["mean"] <= a["ci95"][1]
    mc = cs.deconvolve(WL, s["absorbance"], "gaussian", baseline="power_law",
                       uncertainty={"method": "monte_carlo", "n": 8})["uncertainty"]
    assert mc["metrics"]["ratio:PC/Chl"]["sd"] >= 0


def test_benchmark_runs_and_documents_failure_modes():
    b = cs.run_benchmark(noise_levels=(0.002,), overlap_scales=(1.0,), scatter_modes=("oracle:0", "oracle:+0.3"), n_rep=3)
    assert b["best_method"] in ("gaussian", "nnls")
    ok = b["sweeps"]["scatter"][0]["methods"]["nnls"]["median_rel_error"]
    bad = b["sweeps"]["scatter"][1]["methods"]["gaussian"]["median_rel_error"]
    assert ok < 0.1 and bad > ok
    assert isinstance(viz.plot_benchmark(b), Figure)


def test_analyze_end_to_end_json_and_excel():
    d = generate_dataset(n_cultures=1, n_rep=2, seed=1)
    res = cs.analyze({"spectra": d["spectra"], "uncertainty": {"n": 5}, "preprocessing": {"smoothing": "savgol"}})
    json.dumps(res)
    assert set(res["ratios"]) == set(d["spectra"]["samples"])
    assert res["preprocessing_log"][0]["step"] == "smoothing"
    assert cs.export_excel(res)[:2] == b"PK"
    assert cs.from_json(cs.to_json(res))["version"] == res["version"]


def test_analyze_accepts_pasted_text_and_replays_identically():
    s = generate_spectrum(seed=1)
    txt = "wavelength\tS1\n" + "\n".join(f"{w:.0f}\t{a:.5f}".replace(".", ",") for w, a in zip(s["wavelength"], s["absorbance"]))
    p = {"spectra": txt, "uncertainty": {"n": 0}, "deconvolution": {"method": "nnls"}}
    r1, r2 = cs.analyze(p), cs.analyze(p)
    assert r1["ratios"] == r2["ratios"] and abs(r1["ratios"]["S1"]["PC/Chl"] - 0.52) < 0.1


def test_analyze_reports_qc_not_prints(capsys):
    s = generate_spectrum(seed=1)["absorbance"] * 6
    r = cs.analyze({"spectra": {"wavelength": WL, "samples": {"x": s}}, "uncertainty": {"n": 0}})
    assert r["qc_has_errors"] and any(f["code"] == "SATURATION" for f in r["qc"])
    assert capsys.readouterr().out == ""


def test_figures_are_returned_not_shown():
    d = generate_dataset(n_cultures=1, n_rep=1, seed=1)
    sp = d["spectra"]
    r = cs.analyze({"spectra": sp, "uncertainty": {"n": 0}})
    n = list(sp["samples"])[0]
    figs = [viz.plot_spectra(sp), viz.plot_difference(sp, n, list(sp["samples"])[1]),
            viz.plot_derivative(sp, 2), viz.plot_derivative(sp, 4),
            viz.plot_deconvolution(r["deconvolution"][n]["nnls"]), viz.plot_deconvolution(r["deconvolution"][n]["gaussian"]),
            viz.plot_overlay({"a": (WL, WL)})]
    assert all(isinstance(f, Figure) for f in figs)


def test_rule_based_interpreter():
    assert cs.interpret_ratios({"PC/Chl": 0.3, "APC/PC": 0.3, "Car/Chl": 0.8, "PBS/Chl": 0.4})["light_regime"] == "HL-like"
    assert cs.interpret_ratios({"PC/Chl": 0.8, "APC/PC": 0.3, "Car/Chl": 0.3, "PBS/Chl": 1.0})["light_regime"] == "LL-like"
    assert cs.interpret_ratios({"PC/Chl": 0.05, "APC/PC": 0.3, "Car/Chl": 0.5, "PBS/Chl": 0.08})["nitrogen_limitation"] == "likely"


# =============================================================================== Part 2: CyanoTools patches
# ---------------------------------------------------------------- security: strings are never paths
def test_parse_table_never_opens_a_path_given_as_string(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("wl\tA\n400\t0.1\n401\t0.2\n402\t0.3\n", encoding="utf-8")
    with pytest.raises(ValueError):
        cs.parse_table(str(secret))            # parsed as text -> no data rows, file never read
    assert len(cs.parse_table(str(secret), allow_paths=True)["wavelength"]) == 3
    assert len(cs.parse_table(secret)["wavelength"]) == 3     # explicit Path is fine


def test_analyze_does_not_read_path_strings(tmp_path):
    p = tmp_path / "x.txt"
    p.write_text("wl\tA\n" + "\n".join(f"{w}\t0.1" for w in range(400, 751)), encoding="utf-8")
    with pytest.raises(ValueError):
        cs.analyze({"spectra": str(p), "uncertainty": {"n": 0}})


def test_parse_metadata_does_not_read_path_strings(tmp_path):
    p = tmp_path / "m.csv"
    p.write_text("sample,light\nA,LL\n", encoding="utf-8")
    m = cs.parse_metadata(str(p))
    assert "A" not in m                        # the path string itself was parsed as CSV text


def test_reference_from_json_never_reads_path_strings(tmp_path):
    with pytest.raises(json.JSONDecodeError):
        ReferenceLibrary.from_json(str(tmp_path / "lib.json"))


# ---------------------------------------------------------------- parser patches
def _grid_text(rows):
    return "\n".join("\t".join("" if c is None else str(c) for c in r) for r in rows)


def test_empty_and_partial_columns_are_dropped_with_findings():
    rows = [["nm", "A", "empty", "partial"]]
    for w in range(400, 751):
        rows.append([w, 0.1 + w / 1e4, None, 0.2 if w < 430 else None])
    sp = cs.parse_pasted(_grid_text(rows))
    assert list(sp["samples"]) == ["A"]
    assert sp["wavelength"][0] == 400 and sp["wavelength"][-1] == 750
    codes = {(f["code"], f["sample"]) for f in sp["source"]["findings"]}
    assert ("EMPTY_COLUMN", "empty") in codes and ("PARTIAL_COLUMN", "partial") in codes
    qc = cs.run_qc(sp)
    assert any(f["code"] == "PARTIAL_COLUMN" for f in qc)


def test_annotation_rows_give_dilution_and_blank_is_separated():
    rows = [[None, None, "10x dilluted", None, "2x diluted"],
            ["nm", "blank", "S 1_1", "S 2_1", "S 3_1"]]
    for w in range(500, 751):
        rows.append([w, 0.001, 0.3, 0.31, 0.29])
    sp = cs.parse_pasted(_grid_text(rows))
    assert list(sp["samples"]) == ["S 1_1", "S 2_1", "S 3_1"]
    assert "blank" in sp["blanks"]
    assert sp["metadata"]["S 1_1"]["dilution"] == 10.0
    assert sp["metadata"]["S 3_1"]["dilution"] == 2.0
    assert "S 2_1" not in sp["metadata"]


def test_shimadzu_uvprobe_text_uses_the_title_as_sample_name():
    txt = '"LL 1_1.spc - RawData"\n"Wavelength nm.","Abs."\n' + \
          "\n".join(f"{w:.2f},{0.1 + w / 1e4:.4f}" for w in range(750, 399, -1))
    sp = cs.parse_pasted(txt)
    assert list(sp["samples"]) == ["LL 1_1"]
    assert sp["wavelength"][0] == 400 and sp["samples"]["LL 1_1"][0] == pytest.approx(0.14)


def test_merge_spectra_combines_files():
    a = cs.parse_pasted("nm\tA\n" + "\n".join(f"{w}\t0.1" for w in range(400, 751)))
    b = cs.parse_pasted("nm\tA\n" + "\n".join(f"{w}\t0.2" for w in range(400, 741)))
    m = cs.merge_spectra([a, b])
    assert list(m["samples"]) == ["A", "A_2"] and m["wavelength"][-1] == 740


def test_izrael_example_files_parse():
    whole = cs.parse_table((EXAMPLES / "synechocystis_whole_cells_3_phases.xlsx").read_bytes())
    assert len(whole["samples"]) == 33 and "Blank" in whole["blanks"]
    assert whole["wavelength"][0] == 400 and whole["wavelength"][-1] == 750
    assert {f["sample"] for f in whole["source"]["findings"] if f["code"] == "EMPTY_COLUMN"} == \
        {"HL 3_1", "HL 3_2", "HL 3_3"}
    pbs = cs.parse_table((EXAMPLES / "synechocystis_pbs_extracts_3_phases.xlsx").read_bytes())
    assert pbs["wavelength"][0] == 500
    assert {f["sample"] for f in pbs["source"]["findings"] if f["code"] == "PARTIAL_COLUMN"} == {"HL 1_2", "HH 3_1"}
    dil = {n: m["dilution"] for n, m in pbs["metadata"].items()}
    assert dil["LL 1_3"] == 10 and dil["LH 2_2"] == 2 and dil["HH 3_2"] == 2 and len(dil) == 13


# ---------------------------------------------------------------- grouping
def test_group_modes():
    assert cs.group_of("LL 1_2", "first_number") == "LL _2"
    assert cs.group_of("LL 1_2") == "LL 1"                     # upstream default, unchanged
    assert cs.group_of("WT_LL_rep2") == "WT_LL"
    assert cs.suggest_group_mode(["LL 1_1", "LL 2_1", "HH 3_2"]) == "first_number"
    assert cs.suggest_group_mode(["WT_LL_rep1", "WT_LL_rep2"]) == "trailing"


def test_analyze_uses_grouping_mode_for_replicate_qc():
    base = generate_spectrum(seed=1, noise_sd=0.001)["absorbance"]
    sp = {"wavelength": WL, "samples": {"S 1_1": base, "S 2_1": base + 0.001, "S 3_1": base * 1.6}}
    r = cs.analyze({"spectra": sp, "uncertainty": {"n": 0}, "grouping": {"mode": "first_number"}})
    assert r["groups"]["S 3_1"] == "S _1"
    assert [f["sample"] for f in r["qc"] if f["code"] == "OUTLIER_REPLICATE"] == ["S 3_1"]


# ---------------------------------------------------------------- extract equations (hand-computed)
def _flat_spectrum(values, lo=400, hi=750):
    wl = np.arange(lo, hi + 1.0)
    y = np.zeros_like(wl)
    for nm, a in values.items():
        y[wl == nm] = a
    return wl, y


def test_chl_car_methanol_equation():
    wl, y = _flat_spectrum({665: 0.55, 470: 0.30, 720: 0.05})
    r = extracts.chl_car(wl, y)
    chl = 12.9447 * (0.55 - 0.05)
    car = (1000 * (0.30 - 0.05) - 2.86 * chl) / 221
    assert r["Chl a"] == pytest.approx(chl, abs=1e-9)
    assert r["Car"] == pytest.approx(car, abs=1e-9)
    assert r["Car/Chl"] == pytest.approx(car / chl)


def test_bennett_bogorad_equation_and_dilution():
    wl, y = _flat_spectrum({615: 0.60, 652: 0.20, 720: 0.02}, 500, 750)
    r = extracts.phycobiliproteins(wl, y)
    a615, a652 = 0.58, 0.18
    assert r["PC"] == pytest.approx(1000 * (a615 - 0.474 * a652) / 5.34)
    assert r["APC"] == pytest.approx(1000 * (a652 - 0.208 * a615) / 5.09)
    assert extracts.to_culture(r["PC"], dilution=10, solvent_ml=1.0, culture_ml=2.0) == pytest.approx(r["PC"] * 5)


def test_bennett_bogorad_inversion_round_trips():
    e = extracts.pbs_specific_absorption()
    pc, apc = 80.0, 20.0     # ug/mL
    a615 = pc * e["pc_615"] + apc * e["apc_615"]
    a652 = pc * e["pc_652"] + apc * e["apc_652"]
    wl, y = _flat_spectrum({615: a615, 652: a652}, 500, 750)
    r = extracts.phycobiliproteins(wl, y, turbidity_nm=None)
    assert r["PC"] == pytest.approx(pc, rel=1e-9) and r["APC"] == pytest.approx(apc, rel=1e-9)


def test_extract_flags_saturation_and_missing_range():
    wl, y = _flat_spectrum({665: 2.5, 470: 3.0, 720: 0.0})
    assert any(f["code"] == "SATURATION" for f in extracts.chl_car(wl, y)["flags"])
    wl2 = np.arange(500.0, 751.0)
    r = extracts.chl_car(wl2, np.zeros_like(wl2))
    assert math.isnan(r["Chl a"]) and r["flags"][0]["code"] == "WAVELENGTH_MISSING"


def test_analyze_extracts_reads_dilution_from_file_metadata():
    sp = cs.parse_table((EXAMPLES / "synechocystis_pbs_extracts_3_phases.xlsx").read_bytes())
    out = extracts.analyze_extracts(sp, "pbs")["samples"]
    s = out["LL 1_3"]
    assert s["settings"]["dilution"] == 10
    assert s["culture"]["PC"] == pytest.approx(s["PC"] * 10)


# ---------------------------------------------------------------- mass-specific references
def test_invitro_anchors_match_extract_coefficients():
    F = invivo.FINE
    chl = invivo.chl_a_invitro(F)
    qy = (F >= 640) & (F <= 700)
    assert chl[qy].max() == pytest.approx(1 / 12.9447, rel=1e-9)
    assert np.interp(470, F, invivo.car_pool_invitro(F)) == pytest.approx(0.221, rel=1e-9)
    e = extracts.pbs_specific_absorption()
    for h in (0.0, 0.45):
        pc = invivo.pc_invitro(F, h, 581.0)
        assert np.interp(615, F, pc) == pytest.approx(e["pc_615"], rel=1e-6)
        assert np.interp(652, F, pc) / np.interp(615, F, pc) == pytest.approx(0.208, rel=1e-4)
    apc = invivo.apc_invitro(F)
    assert np.interp(652, F, apc) == pytest.approx(e["apc_652"], rel=1e-9)
    assert np.interp(615, F, apc) / np.interp(652, F, apc) == pytest.approx(0.474, rel=1e-6)


def test_invivo_transform_preserves_integral_and_shifts():
    F = invivo.FINE
    chl = invivo.chl_a_invitro(F)
    out = invivo.transform(chl, 9.0, 18.0, 6.0)
    assert np.trapezoid(out, F) == pytest.approx(np.trapezoid(chl, F), rel=1e-9)
    red = F > 600
    assert F[red][np.argmax(out[red])] == pytest.approx(F[red][np.argmax(chl[red])] + 18.0, abs=1.0)


def test_mass_specific_nnls_returns_concentrations():
    lib = cs.get_library("synechocystis")
    assert lib.mass_specific
    truth = {"Chl": 2.0, "Car": 0.8, "PC": 15.0, "APC": 3.0}
    y = sum(c * lib.render(WL, p) for p, c in truth.items()) + 0.02 * (WL / 500.0) ** -1.5
    r = cs.deconvolve(WL, y, "nnls", library=lib, baseline="power_law")
    assert r["ratio_basis"] == "mass"
    for p, c in truth.items():
        assert r["pigments"][p]["conc"] == pytest.approx(c, rel=0.02), p
    assert r["ratios"]["Car/Chl"] == pytest.approx(0.4, rel=0.02)


def test_library_rejects_mixed_units():
    lib = cs.ReferenceLibrary.load()
    lib.add({"id": "m", "pigment": "PE", "units": MASS_SPECIFIC, "origin": "x", "method": "x", "source": "x",
             "wavelength": [500, 560, 620], "absorbance": [0, 1, 0]})
    with pytest.raises(ValueError):
        lib.units


def test_synechocystis_library_documents_provenance():
    lib = cs.get_library("synechocystis")
    # 2026-12-24: an approximate phycoerythrin record was added (pigmentation "with PE"); it is marked
    # calibrated: False because the dataset has no PE-containing strain to calibrate it on
    assert set(lib.pigments()) == {"Chl", "Car", "PC", "APC", "PE"}
    for rec in lib.spectra:
        assert rec["units"] == MASS_SPECIFIC and rec["source"] and rec["transform"]
        if rec["pigment"] == "PE":
            assert rec["calibrated"] is False
        else:
            assert "calibration" in rec


def test_pipeline_mass_library_and_method_disagreement():
    lib = cs.get_library("synechocystis")
    y = 2.0 * lib.render(WL, "Chl") + 0.9 * lib.render(WL, "Car") + 15 * lib.render(WL, "PC") + \
        3 * lib.render(WL, "APC")
    r = cs.analyze({"spectra": {"wavelength": WL, "samples": {"s": y}}, "library": "synechocystis",
                    "uncertainty": {"n": 0}, "deconvolution": {"method": "both"}})
    assert r["ratio_basis"] == "mass" and r["library"]["units"] == MASS_SPECIFIC
    assert "conc" in r["deconvolution"]["s"]["nnls"]["pigments"]["Chl"]
    assert "conc" in r["deconvolution"]["s"]["gaussian"]["pigments"]["Chl"]
    assert r["interpretation"]["s"]["light_regime"] == "not assessed"
    findings = cs.method_disagreement({"x": {"nnls": {"PC/Chl": 1.0}, "gaussian": {"PC/Chl": 2.0}}})
    assert findings and findings[0]["code"] == "METHOD_DISAGREEMENT"


# ---------------------------------------------------------------- derivative / difference / figures
def test_derivative_of_a_parabola():
    sp = {"wavelength": WL, "samples": {"p": 3e-5 * (WL - 550.0) ** 2 + 0.1}}
    d2 = cs.derivative(sp, 2, 15)["samples"]["p"]
    np.testing.assert_allclose(d2, 6e-5, rtol=1e-6)
    d1 = cs.derivative(sp, 1, 15)["samples"]["p"]
    assert abs(d1[150]) < 1e-9 and d1[0] < 0 < d1[-1]  # WL[150] = 550 nm


def test_derivative_validates_order_and_short_spectra():
    sp = {"wavelength": WL, "samples": {"p": np.ones_like(WL)}}
    with pytest.raises(ValueError):
        cs.derivative(sp, 3.5)
    short = {"wavelength": WL[:5], "samples": {"p": np.ones(5)}}
    with pytest.raises(ValueError):
        cs.derivative(short, 4, 51)
    assert cs.derivative({"wavelength": WL[:30], "samples": {"p": np.ones(30)}}, 2, 51)["samples"]["p"].size == 30


def test_difference_drops_reference():
    sp = {"wavelength": WL, "samples": {"a": np.full(WL.size, 2.0), "b": np.full(WL.size, 0.5)}}
    d = cs.difference(sp, "b")
    assert list(d["samples"]) == ["a"] and np.allclose(d["samples"]["a"], 1.5)
    with pytest.raises(KeyError):
        cs.difference(sp, "zzz")


def test_publication_figures_render():
    fig = viz.plot_curves(WL, [{"label": "a", "y": np.sin(WL / 50), "sd": np.full(WL.size, 0.1), "dash": 2},
                               {"label": "b", "y": np.cos(WL / 50), "color": "#257de0"}], zero_line=True)
    assert isinstance(fig, Figure)
    assert viz.figure_bytes(fig, "png")[:8] == b"\x89PNG\r\n\x1a\n"
    assert b"<svg" in viz.figure_bytes(fig, "svg")[:400]
    bars = viz.plot_group_bars(["x", "y"], [1.0, float("nan")], [0.1, 0.0], [[0.9, 1.1], []], "Car/Chl")
    assert isinstance(bars, Figure)
    with pytest.raises(ValueError):
        viz.figure_bytes(fig, "pdf")


def test_viz_derivative_uses_library_derivative():
    sp = {"wavelength": WL, "samples": {"p": 3e-5 * (WL - 550.0) ** 2}}
    fig = viz.plot_derivative(sp, 2, 15)
    y = fig.axes[0].lines[0].get_ydata()
    np.testing.assert_allclose(y, cs.derivative(sp, 2, 15)["samples"]["p"])


# ---------------------------------------------------------------- 2026-12-24: pigment shapes, pigmentation, extra spectra
@pytest.mark.parametrize("name", ["synechocystis", "green", "parametric"])
def test_gauss_templates_reproduce_the_reference_spectra(name):
    from website.cyanospectra.reference import gauss_template
    lib = cs.get_library(name)
    for p in lib.pigments():
        t = gauss_template(lib, p)
        assert t["r2"] > 0.999 and t["max_rel_residual"] < 0.06, (name, p, t["r2"])
        assert all(b["height"] > 0 and b["fwhm"] > 0 for b in t["bands"])


def test_shape_gaussian_recovers_concentrations_of_reference_mixture():
    lib = cs.get_library("synechocystis")
    wl = np.arange(450.0, 751.0)
    true = {"Chl": 5.0, "Car": 2.0, "PC": 4.0, "APC": 1.0}
    y = sum(v * lib.render(wl, p) for p, v in true.items()) + 0.02 * (wl / 500.0) ** -2
    r = cs.deconvolve(wl, y, "gaussian", band_mode="shapes", library=lib, pigments=list(true),
                      baseline="power_law", include_pe=False)
    assert r["model"]["band_mode"] == "shapes" and set(r["components"]) == set(true)
    conc = {p: r["pigments"][p]["conc"] for p in true}
    assert conc["Chl"] == pytest.approx(5.0, rel=0.02) and conc["Car"] == pytest.approx(2.0, rel=0.02)
    # PC and APC overlap: their sum is well defined, the split less so
    assert conc["PC"] + conc["APC"] == pytest.approx(5.0, rel=0.10)
    assert conc["APC"] > 0.5                         # no collapse of APC (free bands: APC/PC ~ 0 on real data)
    assert r["fit"]["r2"] > 0.9999
    for v in r["shape_params"].values():
        assert abs(v["shift"]) <= 5.0 + 1e-9 and 0.8 - 1e-9 <= v["width"] <= 1.25 + 1e-9
    # uncertainty refit works from the shape parameters
    u = cs.deconvolve(wl, y + np.random.default_rng(0).normal(0, 5e-4, wl.size), "gaussian", band_mode="shapes",
                      library=lib, pigments=list(true), uncertainty={"method": "bootstrap", "n": 5, "seed": 0})
    assert u["uncertainty"]["failed"] == 0 and "ratio:Car/Chl" in u["uncertainty"]["metrics"]


def test_pipeline_pigmentation_limits_pigments_and_ratios():
    green = cs.get_library("green")
    wl = np.arange(450.0, 751.0)
    y = 4.0 * green.render(wl, "Chl") + 1.5 * green.render(wl, "Chlb") + 1.0 * green.render(wl, "Car")
    r = cs.analyze({"spectra": {"wavelength": wl, "samples": {"s": y}}, "library": "green", "pigmentation": "green",
                    "uncertainty": {"n": 0}, "deconvolution": {"method": "nnls"}})
    assert r["pigments_model"] == ["Chl", "Chlb", "Car"]
    d = r["deconvolution"]["s"]["nnls"]
    assert d["model"]["pigments"] == ["Chl", "Chlb", "Car"]
    assert d["ratios"]["Chl a/b"] == pytest.approx(4.0 / 1.5, rel=0.02)
    assert d["ratios"]["Car/Chl"] == pytest.approx(1.0 / 5.5, rel=0.02)  # total Chl = a + b
    syn = cs.get_library("synechocystis")
    y2 = 3.0 * syn.render(wl, "Chl") + 1.0 * syn.render(wl, "Car") + 6.0 * syn.render(wl, "PC") + 2.0 * syn.render(wl, "APC")
    for pigm, has_pe in (("pbs", False), ("pbs_pe", True)):
        r2 = cs.analyze({"spectra": {"wavelength": wl, "samples": {"s": y2}}, "library": "synechocystis",
                         "pigmentation": pigm, "uncertainty": {"n": 0},
                         "deconvolution": {"method": ["nnls", "gaussian"], "gaussian": {"band_mode": "free"}}})
        for m in ("nnls", "gaussian"):
            res = r2["deconvolution"]["s"][m]
            pigs = res["model"]["pigments"] if m == "nnls" else {b["pigment"] for b in res["bands"]}
            assert ("PE" in pigs) == has_pe, (pigm, m)
            assert "Chlb" not in pigs
    with pytest.raises(ValueError):
        cs.analyze({"spectra": {"wavelength": wl, "samples": {"s": y2}}, "pigmentation": "nope", "uncertainty": {"n": 0}})


def test_generic_library_keeps_cyanobacterial_default_without_pigmentation():
    from website.cyanospectra.pigments import default_model_pigments, nominal_bands
    lib = cs.get_library("parametric")
    assert "Chlb" in lib.pigments()                        # available on request ("green")
    assert default_model_pigments(lib.pigments()) == ["Chl", "Car", "PE", "PC", "APC"]
    assert default_model_pigments(["Chl", "Chlb", "Car"]) == ["Chl", "Chlb", "Car"]
    assert {b["pigment"] for b in nominal_bands()} == {"Chl", "Car", "PE", "PC", "APC"}
    assert cs.get_deconvolver("nnls", library=lib).pigments == ["Chl", "Car", "PE", "PC", "APC"]


def test_extra_spectra_have_their_expected_band_positions():
    syn, green = cs.get_library("synechocystis"), cs.get_library("green")
    wl = np.arange(400.0, 751.0)
    pe, chlb, car = syn.render(wl, "PE"), green.render(wl, "Chlb"), green.render(wl, "Car")
    assert 560 <= wl[np.argmax(pe)] <= 575 and pe[wl == 652][0] < 0.05 * pe.max()   # PE: green-yellow, none at APC
    red = (wl >= 620) & (wl <= 700)
    assert 640 <= wl[red][np.argmax(chlb[red])] <= 660 and 455 <= wl[np.argmax(chlb)] <= 485
    assert 440 <= wl[np.argmax(car)] <= 500 and car[wl == 600][0] < 0.02 * car.max()


# ---------------------------------------------------------------- solvents of Chl a / carotenoid extracts (2026-12-31)
# (Chl a wavelength, ug/mL per A, carotenoid wavelength, carotenoid alpha, Chl a alpha there): typed from the papers
SOLVENT_COEFFICIENTS = {
    "methanol": (665.0, 12.9447, 470.0, 221.0, 2.86),            # Ritchie 2006 Table 2; Wellburn 1994 Table 4 (1-4 nm)
    "ethanol": (665.0, 11.9035, 470.0, 209.0, 2.13),             # Ritchie 2006 Table 2; Lichtenthaler & Buschmann 2001
    "acetone80": (663.0, 1000 / 86.90, 470.0, 198.0, 3.27),      # Wellburn 1994 p. 312 and Table 4 (1-4 nm)
    "acetone90": (664.0, 11.4062, None, None, None),             # Ritchie 2006 Table 2
    "acetone100": (661.6, 1000 / 92.45, 470.0, 214.0, 1.90),     # Lichtenthaler & Buschmann 2001 Table F4.3.1
    "dmf": (664.0, 1000 / 90.41, 480.0, 245.0, 0.89),            # Wellburn 1994 Tables 3 and 4 (1-4 nm)
    "dmso": (665.0, 1000 / 88.08, 480.0, 220.0, 2.14),           # Wellburn 1994 Tables 3 and 4 (1-4 nm)
}


def test_every_solvent_has_reference_coefficients():
    assert set(extracts.SOLVENTS) == set(SOLVENT_COEFFICIENTS) and extracts.SOLVENTS[0] == "methanol"
    assert extracts.SOLVENT_EQUATION["methanol"] == extracts.DEFAULT_EQUATION["chl_car"]


@pytest.mark.parametrize("solvent", sorted(SOLVENT_COEFFICIENTS))
def test_solvent_equation_recovers_known_concentrations(solvent):
    """A synthetic extract built from the published coefficients gives back the concentrations it was made of."""
    w_chl, k, w_car, a_car, a_chl = SOLVENT_COEFFICIENTS[solvent]
    chl, car, turb = 5.0, 2.0, 0.03
    wl = np.round(np.arange(400.0, 750.01, 0.1), 1)               # 0.1 nm grid: 661.6 nm is a measured point
    y = np.full_like(wl, turb)
    y[wl == w_chl] += chl / k
    if w_car:
        y[wl == w_car] += (car * a_car + chl * a_chl) / 1000
    r = extracts.chl_car(wl, y, extracts.SOLVENT_EQUATION[solvent])
    assert not r["flags"] and r["Chl a"] == pytest.approx(chl, rel=1e-9)
    if w_car:
        assert r["Car"] == pytest.approx(car, rel=1e-9) and r["Car/Chl"] == pytest.approx(car / chl, rel=1e-9)
    else:
        assert math.isnan(r["Car"]) and math.isnan(r["Car/Chl"])


def test_chl_only_solvent_does_not_need_the_carotenoid_range():
    wl = np.arange(600.0, 751.0)
    y = np.where(wl == 664, 0.5, 0.0)
    r = extracts.chl_car(wl, y, extracts.SOLVENT_EQUATION["acetone90"])
    assert r["Chl a"] == pytest.approx(0.5 * 11.4062) and not r["flags"]
    assert extracts.chl_car(wl, y, extracts.SOLVENT_EQUATION["ethanol"])["flags"][0]["code"] == "WAVELENGTH_MISSING"
