"""Integration tests of the Absorption Spectra & Pigments blueprint (website/absorption_spectra.py).

Tiers: endpoint shape, domain ranges on the Izrael example data, golden extract values,
re-analysis round trip, validation endpoint, and security (path strings, extensions, clamps, size caps).
Domain notes: .claude/docs/absorption_spectra.md.
"""
import io
import json
import os
import re

import numpy as np
import pytest

from website import absorption_spectra as A

pytestmark = pytest.mark.absorption

ROOT = os.path.join(os.path.dirname(__file__), "..")
EX = os.path.join(ROOT, "website", "cyanospectra", "data", "calibration")   # full three-phase example dataset
FILES = {"whole": "synechocystis_whole_cells_3_phases.xlsx", "chl_car": "synechocystis_methanol_extracts_3_phases.xlsx",
         "pbs": "synechocystis_pbs_extracts_3_phases.xlsx"}


def _post(client, mode, files, settings=None, text=None):
    data = {"mode": mode}
    if settings is not None:
        data["settings"] = json.dumps(settings)
    if text is not None:
        data["text"] = text
    if files:
        data["files"] = [(io.BytesIO(open(os.path.join(EX, f), "rb").read()) if isinstance(f, str) and f in FILES.values()
                          else io.BytesIO(f[1]), f if isinstance(f, str) else f[0]) for f in files]
    return client.post("/api/absorption_process", data=data, content_type="multipart/form-data")


@pytest.fixture(scope="module")
def results(client):
    out = {}
    for mode, f in FILES.items():
        r = _post(client, mode, [f])
        assert r.status_code == 200, r.data[:400]
        out[mode] = r.get_json()
    return out


# ---------------------------------------------------------------- shape
def test_page_renders(client):
    r = client.get("/absorption")
    assert r.status_code == 200 and b"Absorption Spectra" in r.data
    assert client.get("/absorption_spectra").status_code == 301


def test_whole_cell_response_shape(results):
    j = results["whole"]
    assert j["status"] == "ok" and j["mode"] == "whole"
    assert j["library"]["name"] == "synechocystis" and j["ratio_basis"] == "mass"
    assert len(j["samples"]) == 33
    assert j["settings"]["range"] == [400.0, 750.0]                 # default fit range since 2026-12-25 (was 450)
    # fits are shown from 400 nm (2026-12-24) and fitted on the default 400-750 nm
    assert j["wavelength"][0] == 400 and j["wavelength"][-1] == 750 and j["fit_range"] == [400.0, 750.0]
    s = j["samples"]["LL 1_1"]["nnls"]
    assert set(s) >= {"pigments", "ratios", "fit", "observed", "fitted", "residual", "baseline", "components"}
    assert len(s["observed"]) == len(j["wavelength"])
    assert j["spectra"]["blanks"] and len(j["spectra"]["samples"]["LL 1_1"]) == 351
    assert j["groups"]["LL 1_2"] == "LL _2" and j["group_mode"] == "first_number"
    assert {f["sample"] for f in j["qc"] if f["code"] == "EMPTY_COLUMN"} == {"HL 3_1", "HL 3_2", "HL 3_3"}


def test_json_is_slim(results):
    """One shared wavelength grid; payload stays small (raw library JSON was ~3 MB for 18 spectra)."""
    size = len(json.dumps(results["whole"]))
    assert size < 2_500_000, size


# ---------------------------------------------------------------- domain ranges
def test_shifted_spectrum_is_flagged(results):
    """HH 3_2 in the Izrael whole-cell file is red-shifted by ~20 nm (Chl a maximum at 698 nm)."""
    flagged = {f["sample"]: f["value"] for f in results["whole"]["qc"] if f["code"] == "PEAK_POSITION"}
    assert set(flagged) == {"HH 3_2"} and flagged["HH 3_2"] == 698
    assert not any(f["code"] == "PEAK_POSITION" for f in results["chl_car"]["qc"])


def test_whole_cell_domain_ranges(results):
    j = results["whole"]
    shifted = {f["sample"] for f in j["qc"] if f["code"] == "PEAK_POSITION"}
    for name, by in j["samples"].items():
        r = by["nnls"]
        if name not in shifted:
            assert r["fit"]["r2"] > 0.97, (name, r["fit"]["r2"])
        for p, v in r["pigments"].items():
            assert v["conc"] >= 0 and v["area"] >= 0
        shares = sum(v["share"] for v in r["pigments"].values())
        assert shares == pytest.approx(1.0, abs=1e-6)
        assert 0.05 < r["ratios"]["Car/Chl"] < 2.0, (name, r["ratios"])
        assert r["pigments"]["PE"]["conc"] == 0


def test_whole_cell_car_chl_tracks_extracts(results):
    """Validation gate (phases _1 and _2): Car/Chl agrees with the methanol extracts.
    HH 3_2 is left out (developer, 2026-12-25): QC flags its spectrum (shifted red maximum), the calibration
    excludes it, and the Validate tab leaves flagged spectra out by default."""
    w, cc = results["whole"]["samples"], results["chl_car"]["samples"]
    names = [n for n in w if n.split("_")[-1] in ("1", "2") and n in cc and n != "HH 3_2"]
    a = np.array([w[n]["nnls"]["ratios"]["Car/Chl"] for n in names])
    b = np.array([cc[n]["Car/Chl"] for n in names])
    assert len(names) == 21
    assert np.corrcoef(a, b)[0, 1] > 0.7
    assert 0.8 < np.median(a / b) < 1.25


def test_extract_golden_values(results):
    """Hand-checked against the Zavrel 2015 and Bennett & Bogorad equations (rounded output)."""
    cc = results["chl_car"]["samples"]["LL 1_1"]
    a665, a470, a720 = cc["absorbance"]["A665"], cc["absorbance"]["A470"], cc["absorbance"]["A720"]
    chl = 12.9447 * (a665 - a720)
    assert cc["Chl a"] == pytest.approx(chl, rel=1e-5)
    assert cc["Car"] == pytest.approx((1000 * (a470 - a720) - 2.86 * chl) / 221, rel=1e-5)
    pb = results["pbs"]["samples"]["LL 1_3"]
    assert pb["settings"]["dilution"] == 10
    a615, a652, t = pb["absorbance"]["A615"], pb["absorbance"]["A652"], pb["absorbance"]["A720"]
    pc = 1000 * ((a615 - t) - 0.474 * (a652 - t)) / 5.34
    assert pb["PC"] == pytest.approx(pc, rel=1e-5)
    assert pb["culture"]["PC"] == pytest.approx(pc * 10, rel=1e-5)


def test_extract_flags_dense_samples(results):
    sat = {f["sample"] for f in results["chl_car"]["qc"] if f["code"] == "SATURATION"}
    assert sat and all(n.endswith("_3") for n in sat)


# ---------------------------------------------------------------- re-analysis
def test_reanalyse_round_trip(client, results):
    sp = results["whole"]["spectra"]
    meta = {n: {"group": "G"} for n in sp["samples"]}
    body = {"mode": "whole", "spectra": {**sp, "metadata": meta}, "include": ["LL 1_1", "LL 2_1"],
            "settings": {"library": "parametric", "method": "both", "range": [400, 750], "grouping": "none"}}
    r = client.post("/api/absorption_analyze", json=body)
    assert r.status_code == 200, r.data[:400]
    j = r.get_json()
    assert set(j["samples"]) == {"LL 1_1", "LL 2_1"}
    assert j["ratio_basis"] == "area" and set(j["methods"]) == {"nnls", "gaussian"}
    assert j["groups"] == {"LL 1_1": "G", "LL 2_1": "G"}
    assert j["samples"]["LL 1_1"]["gaussian"]["bands"]


def test_reanalyse_extract_with_sample_volumes(client, results):
    sp = results["chl_car"]["spectra"]
    body = {"mode": "chl_car", "spectra": sp, "include": ["LL 1_1"],
            "sample_settings": {"LL 1_1": {"culture_ml": 2.0, "solvent_ml": 1.0}}}
    j = client.post("/api/absorption_analyze", json=body).get_json()
    s = j["samples"]["LL 1_1"]
    assert s["culture"]["Chl a"] == pytest.approx(s["Chl a"] / 2, rel=1e-5)


def test_blank_subtraction(client, results):
    sp = results["whole"]["spectra"]
    j = client.post("/api/absorption_analyze", json={"mode": "whole", "spectra": sp, "include": ["LL 1_1"],
                                                      "settings": {"blank": "Blank"}}).get_json()
    assert j["status"] == "ok" and j["blank"] == "Blank"


def test_pasted_text_and_shimadzu_files(client):
    wl = np.arange(400, 751)
    y = 0.1 + 0.05 * np.exp(-0.5 * ((wl - 678) / 10) ** 2) + 0.08 * np.exp(-0.5 * ((wl - 437) / 15) ** 2)
    txt = "nm\tS1\n" + "\n".join(f"{w}\t{v:.4f}".replace(".", ",") for w, v in zip(wl, y))
    r = _post(client, "whole", [], text=txt)
    assert r.status_code == 200 and "S1" in r.get_json()["samples"]
    shim = ('"Wavelength nm.","Abs."\n' + "\n".join(f"{w:.2f},{v:.4f}" for w, v in zip(wl, y))).encode()
    r = _post(client, "whole", [("sample A.txt", shim), ("sample B.txt", shim)])
    j = r.get_json()
    assert r.status_code == 200, j
    assert set(j["samples"]) == {"sample A", "sample B"}


def test_validate_endpoint(client, results):
    w = {n: by["nnls"]["ratios"] for n, by in results["whole"]["samples"].items()}
    cc = {n: s["culture"] for n, s in results["chl_car"]["samples"].items()}
    pb = {n: s["culture"] for n, s in results["pbs"]["samples"].items()}
    j = client.post("/api/absorption_validate", json={"whole": w, "chl_car": cc, "pbs": pb}).get_json()
    assert j["status"] == "ok"
    assert j["pairs"]["Car/Chl"]["stats"]["n"] == 33
    assert j["pairs"]["PC/Chl"]["stats"]["n"] == 31


# ---------------------------------------------------------------- security
def test_rejects_unsupported_extension(client):
    r = _post(client, "whole", [("evil.exe", b"MZ....")])
    assert r.status_code == 400 and "unsupported" in r.get_json()["error"]


def test_rejects_fake_excel(client):
    r = _post(client, "whole", [("fake.xlsx", b"not a zip")])
    assert r.status_code == 400


def test_path_string_is_never_opened(client, tmp_path):
    p = tmp_path / "secret.txt"
    p.write_text("nm\tA\n" + "\n".join(f"{w}\t0.1" for w in range(400, 751)), encoding="utf-8")
    r = _post(client, "whole", [], text=str(p))
    assert r.status_code == 400          # parsed as text: no data rows, file not read


def test_settings_are_whitelisted_and_clamped():
    s = A.clean_settings({"library": "../../etc/passwd", "method": "rm", "range": [-1e9, 1e9],
                          "smoothing": 1000, "uncertainty_n": 10 ** 6, "unknown": 1, "baseline": "none"})
    # default method: reference spectra (NNLS), developer decision 2026-12-24 (was Gaussian)
    assert s["library"] == "synechocystis" and s["method"] == "nnls" and s["baseline"] == "none"
    assert s["range"] == [300.0, 900.0] and s["smoothing"] == 51 and s["uncertainty_n"] == A.MAX_UNC_N
    assert "unknown" not in s
    assert A.clean_settings({"range": [500, 550]})["range"] == list(A.DEFAULT_RANGE)


def test_reanalyse_rejects_malformed_spectra(client):
    bad = [{"wavelength": [1, 2], "samples": {"a": [1, 2]}},
           {"wavelength": list(range(400, 451)), "samples": {"a": [0.1] * 10}},
           {"wavelength": list(range(450, 400, -1)), "samples": {"a": [0.1] * 50}},
           {"wavelength": list(range(400, 451)), "samples": {"a": ["x"] * 51}}]
    for sp in bad:
        r = client.post("/api/absorption_analyze", json={"mode": "whole", "spectra": sp})
        assert r.status_code == 400, sp


def test_uncertainty_work_cap(client, results):
    sp = results["whole"]["spectra"]
    r = client.post("/api/absorption_analyze", json={"mode": "whole", "spectra": sp,
                                                      "settings": {"uncertainty_n": 50, "method": "nnls"},
                                                      "sample_settings": {}, "include": list(sp["samples"]) * 3})
    # 33 unique samples x 50 = 1650 < cap: allowed; the include list is de-duplicated
    assert r.status_code == 200
    j = r.get_json()
    u = j["samples"]["LL 1_1"]["nnls"]["uncertainty"]["ratio:Car/Chl"]
    assert u["sd"] >= 0 and u["n"] >= 40


def test_nothing_written_to_uploads(client, app):
    up = app.config.get("UPLOAD_FOLDER") or os.path.join(ROOT, "website", "static", "uploads")
    before = set(os.listdir(up)) if os.path.isdir(up) else set()
    _post(client, "pbs", [FILES["pbs"]])
    after = set(os.listdir(up)) if os.path.isdir(up) else set()
    assert after == before


# ---------------------------------------------------------------- Spectra tab (view endpoint)
def _view(client, results, view, mode="whole", settings=None):
    return client.post("/api/absorption_spectra_view", json={
        "spectra": results[mode]["spectra"], "settings": settings or {}, "view": view})


def test_spectra_view_default_returns_every_sample(client, results):
    r = _view(client, results, {})
    assert r.status_code == 200, r.data[:300]
    j = r.get_json()
    assert len(j["curves"]) == 33 and j["sd"] == {}
    assert j["y_label"] == "Absorbance" and j["log"] == []
    assert len(j["wavelength"]) == len(next(iter(j["curves"].values())))


def test_spectra_view_group_means_cover_all_samples(client, results):
    j = _view(client, results, {"average": True}).get_json()
    assert len(j["curves"]) == 12 and set(j["sd"]) == set(j["curves"])
    assert sorted(n for ns in j["members"].values() for n in ns) == sorted(results["whole"]["spectra"]["samples"])
    # the mean of a group equals the mean of its members' raw spectra
    sp = results["whole"]["spectra"]
    wl = np.asarray(sp["wavelength"])
    m = np.isin(wl, j["wavelength"])
    raw = np.mean([np.asarray(sp["samples"][n], float)[m] for n in j["members"]["LL _1"]], axis=0)
    np.testing.assert_allclose(j["curves"]["LL _1"], raw, rtol=1e-5, atol=1e-6)


def test_spectra_view_chl_peak_normalisation(client, results):
    j = _view(client, results, {"normalise": "chl_peak"}).get_json()
    wl = np.asarray(j["wavelength"])
    w = (wl >= 660) & (wl <= 700)
    for y in j["curves"].values():
        assert np.max(np.asarray(y)[w]) == pytest.approx(1.0, abs=1e-5)


def test_spectra_view_second_derivative_marks_chl_band(client, results):
    j = _view(client, results, {"derivative": 2, "deriv_window": 21, "average": True}).get_json()
    assert j["y_label"].startswith("d\u00b2A")
    wl = np.asarray(j["wavelength"])
    w = (wl >= 650) & (wl <= 700)
    y = np.asarray(j["curves"]["LL _1"])
    # minimum of the 2nd derivative = in vivo Chl a Qy band (~680 nm)
    assert 672 <= wl[w][np.argmin(y[w])] <= 688


def test_spectra_view_difference_drops_reference(client, results):
    base = _view(client, results, {"average": True, "normalise": "chl_peak"}).get_json()
    j = _view(client, results, {"average": True, "normalise": "chl_peak", "reference": "LL _1"}).get_json()
    assert "LL _1" not in j["curves"] and len(j["curves"]) == 11
    assert j["y_label"].startswith("\u0394")
    np.testing.assert_allclose(j["curves"]["HL _1"],
                               np.asarray(base["curves"]["HL _1"]) - np.asarray(base["curves"]["LL _1"]), atol=2e-5)


def test_spectra_view_errors_are_400(client, results):
    assert _view(client, results, {"reference": "nope"}).status_code == 400
    assert _view(client, results, {"normalise": "wavelength", "normalise_nm": 880}).status_code == 400
    assert client.post("/api/absorption_spectra_view", json={"spectra": {"wavelength": [1, 2], "samples": {}}}).status_code == 400


def test_view_options_are_whitelisted_and_clamped():
    v = A.clean_view({"derivative": 3, "deriv_window": 500, "smoothing": 4, "normalise": "area; drop",
                      "scattering": "../x", "normalise_nm": 99999, "reference": "<b>x</b>"})
    assert v["derivative"] == 0 and v["deriv_window"] == 51 and v["smoothing"] == 0
    assert v["normalise"] == "none" and v["scattering"] == "none" and v["normalise_nm"] == 900.0
    assert "<" not in v["reference"]


def test_spectra_view_works_for_extracts(client, results):
    j = _view(client, results, {"normalise": "max"}, mode="chl_car").get_json()
    assert j["curves"] and all(max(y) == pytest.approx(1.0, abs=1e-6) for y in j["curves"].values())


# ---------------------------------------------------------------- publication figures
def _fig(client, body):
    return client.post("/api/absorption_figure", json=body)


def test_figure_curves_png_and_svg(client, results):
    j = _view(client, results, {"average": True}).get_json()
    curves = [{"label": n, "y": y, "sd": j["sd"][n], "color": "#257de0", "dash": 1} for n, y in j["curves"].items()]
    r = _fig(client, {"kind": "curves", "format": "png", "wavelength": j["wavelength"], "curves": curves,
                      "y_label": "A ($x$ µg mL⁻¹)"})
    assert r.status_code == 200 and r.mimetype == "image/png" and r.data[:8] == b"\x89PNG\r\n\x1a\n"
    assert "attachment" in r.headers["Content-Disposition"]
    r = _fig(client, {"kind": "curves", "format": "svg", "wavelength": j["wavelength"], "curves": curves[:2]})
    assert r.status_code == 200 and r.mimetype == "image/svg+xml" and b"<svg" in r.data[:400]


def test_figure_deconvolution_and_groups(client, results):
    w = results["whole"]
    s = w["samples"]["LL 1_2"]["nnls"]
    body = {"kind": "deconvolution", "format": "png", "title": "LL 1_2",
            "result": {"wavelength": w["wavelength"], "method": "nnls", "fit": s["fit"], "components": s["components"],
                       **{k: s[k] for k in ("observed", "fitted", "residual", "baseline")}}}
    r = _fig(client, body)
    assert r.status_code == 200 and r.data[:4] == b"\x89PNG"
    r = _fig(client, {"kind": "groups", "format": "svg", "labels": ["LL", "HL"], "means": [0.3, None],
                      "sds": [0.02, None], "points": [[0.29, 0.31], []], "y_label": "Car/Chl", "color": "#c98a00"})
    assert r.status_code == 200 and b"<svg" in r.data[:400]


def test_figure_rejects_bad_requests(client):
    wl = list(range(400, 451))
    assert _fig(client, {"kind": "pie", "format": "png"}).status_code == 400
    assert _fig(client, {"kind": "curves", "format": "pdf", "wavelength": wl, "curves": [{"y": [0] * 51}]}).status_code == 400
    assert _fig(client, {"kind": "curves", "wavelength": wl, "curves": [{"y": [0] * 50}]}).status_code == 400
    assert _fig(client, {"kind": "curves", "wavelength": wl[::-1], "curves": [{"y": [0] * 51}]}).status_code == 400
    assert _fig(client, {"kind": "curves", "wavelength": wl, "curves": [{"y": [0] * 51}] * (A.MAX_SAMPLES + 1)}).status_code == 400
    assert _fig(client, {"kind": "curves", "wavelength": wl, "curves": [{"y": ["a"] * 51}]}).status_code == 400
    assert _fig(client, {"kind": "deconvolution", "result": {"wavelength": wl,
                         "components": {str(i): [0] * 51 for i in range(A.MAX_FIG_COMPONENTS + 1)}}}).status_code == 400
    # a colour that is not #rrggbb is ignored, not passed to matplotlib
    r = _fig(client, {"kind": "curves", "wavelength": wl, "curves": [{"y": [0] * 51, "color": "red;</svg>"}]})
    assert r.status_code == 200


def test_reference_payload_carries_validation(results):
    v = results["whole"]["reference"]["validation"]
    assert set(v) == {"Car/Chl", "PC/Chl", "APC/PC", "PBS/Chl"}
    assert v["Car/Chl"]["r_min"] > 0.9  # docs/absorption_spectra.md: Car/Chl is the validated ratio
    assert A.validation_summary("parametric") == {}


def test_new_endpoints_write_nothing(client, app, results):
    up = app.config.get("UPLOAD_FOLDER") or os.path.join(ROOT, "website", "static", "uploads")
    before = set(os.listdir(up)) if os.path.isdir(up) else set()
    j = _view(client, results, {"average": True}).get_json()
    _fig(client, {"kind": "curves", "format": "png", "wavelength": j["wavelength"],
                  "curves": [{"y": y} for y in j["curves"].values()]})
    after = set(os.listdir(up)) if os.path.isdir(up) else set()
    assert after == before


# ---------------------------------------------------------------- measurement type (auto-detect, mismatch)
def test_measurement_check_matches_the_examples(results):
    for mode in FILES:
        c = results[mode]["measurement_check"]
        assert c["guess"] == mode and not c["mismatch"] and c["auto"] is False, (mode, c)


@pytest.mark.parametrize("mode", ["chl_car", "pbs"])
def test_auto_mode_detects_extracts(client, mode):
    j = _post(client, "auto", [FILES[mode]]).get_json()
    assert j["status"] == "ok" and j["mode"] == mode
    assert j["measurement_check"]["auto"] is True and j["measurement_check"]["guess"] == mode


def test_wrong_measurement_type_is_flagged(client):
    j = _post(client, "pbs", [FILES["chl_car"]]).get_json()
    assert j["measurement_check"]["mismatch"] is True
    f = j["qc"][0]
    assert f["code"] == "MEASUREMENT_MISMATCH" and f["severity"] == "warning" and f["suggested_mode"] == "chl_car"


def test_auto_mode_falls_back_to_whole_cells_when_unclear():
    flat = {"wavelength": list(range(400, 751)), "samples": {"a": [0.1] * 351}}
    assert A.detect_mode(flat) == "whole"


def test_unknown_mode_is_rejected(client):
    assert _post(client, "../whole", [FILES["pbs"]]).status_code == 400


# ---------------------------------------------------------------- deconvolution as its own step (2026-12-23)
def test_upload_without_fit_returns_prepared_samples(client):
    j = _post_fit(client, "whole", [FILES["whole"]], fit=False)
    assert j["status"] == "ok" and j["fitted"] is False and j["methods"] == []
    assert set(j["samples"]) and all(v == {} for v in j["samples"].values())
    assert "spectra" in j and j["qc"] is not None
    assert j["suggested_groups"]["groups"]["LL 1_2"] == "LL _2"  # offered, not applied by the page


def _post_fit(client, mode, files, fit, settings=None):
    data = {"mode": mode, "fit": "true" if fit else "false"}
    if settings is not None:
        data["settings"] = json.dumps(settings)
    data["files"] = [(io.BytesIO(open(os.path.join(EX, f), "rb").read()), f) for f in files]
    return client.post("/api/absorption_process", data=data, content_type="multipart/form-data").get_json()


def test_chunked_refit_with_custom_bands(client):
    prep = _post_fit(client, "whole", [FILES["whole"]], fit=False)
    bands = A.default_bands()
    for b in bands:
        if b["name"] == "Chl_678":
            b["centre"], b["lock_centre"] = 680.0, True
    body = {"mode": "whole", "spectra": prep["spectra"], "include": ["LL 1_1", "LL 2_1"], "fit": True,
            "settings": {"method": "gaussian", "bands": bands, "freedom": 2}}
    j = client.post("/api/absorption_analyze", json=body).get_json()
    assert j["status"] == "ok" and set(j["samples"]) == {"LL 1_1", "LL 2_1"}
    g = j["samples"]["LL 1_1"]["gaussian"]
    chl = next(b for b in g["bands"] if b["name"] == "Chl_680")
    assert abs(chl["centre"] - 680.0) < 1e-3          # locked centre stays put
    assert not any("Chl_680" in w["message"] for w in g["warnings"])  # a lock is not a bound problem
    assert j["settings"]["freedom"] == 2


def test_bands_are_whitelisted():
    assert A.clean_bands(None) is None
    out = A.clean_bands([{"pigment": "Chl", "centre": 1e9, "fwhm": 20}, {"pigment": "../x", "centre": 600, "fwhm": 20},
                         {"pigment": "PC", "centre": 620, "fwhm": 40, "lock_width": True}] + [{"pigment": "Car", "centre": 480, "fwhm": 20}] * 30)
    assert len(out) <= A.MAX_BANDS and all(b["pigment"] in ("Chl", "PC", "Car") for b in out)
    assert next(b for b in out if b["pigment"] == "PC")["fwhm_range"] == (1.0, 1.0)
    assert len({b["name"] for b in out}) == len(out)
    with pytest.raises(A.InputError):
        A.clean_bands([{"pigment": "nope", "centre": 600, "fwhm": 20}])
    assert A.clean_settings({"freedom": 7})["freedom"] == 1


def _png_size(data):
    import struct
    return struct.unpack(">II", data[16:24])


def test_figure_style_sets_size_dpi_and_editable_svg_text(client):
    """Figure style panel: width (mm) x DPI really sets the PNG size; SVG text stays text."""
    wl = list(range(400, 701))
    curves = [{"label": f"S{i}", "y": [0.1 + 0.01 * i] * 301} for i in range(3)]
    base = {"kind": "curves", "format": "png", "wavelength": wl, "curves": curves}
    w1, h1 = _png_size(_fig(client, {**base, "style": {"width_mm": 85, "aspect": 1.5, "dpi": 300}}).data)
    w2, h2 = _png_size(_fig(client, {**base, "style": {"width_mm": 85, "aspect": 1.5, "dpi": 600}}).data)
    target = 85 / 25.4 * 300  # 1004 px; bbox_inches="tight" trims a little white margin
    assert 0.85 * target < w1 <= 1.02 * target, w1
    assert abs(w2 / w1 - 2) < 0.05 and abs(h2 / h1 - 2) < 0.05
    wide, _ = _png_size(_fig(client, {**base, "style": {"width_mm": 175, "dpi": 300}}).data)
    assert wide > 1.8 * w1
    svg = _fig(client, {**base, "format": "svg", "style": {"font": "serif", "legend": "right", "grid": True}}).data
    assert b"<text" in svg  # svg.fonttype none: labels editable in Illustrator / Inkscape


def test_figure_style_is_clamped():
    s = A.clean_style({"width_mm": 9999, "aspect": -1, "dpi": 1000, "font": "Comic", "legend": "<x>",
                       "line_width": 100, "sd_alpha": 5, "font_size": 1})
    assert s["width_mm"] == 300 and s["aspect"] == 0.5 and s["dpi"] == 300 and s["font"] == "sans"
    assert s["legend"] == "best" and s["line_width"] == 6 and s["sd_alpha"] == 0.6 and s["font_size"] == 6
    assert A.clean_style(None)["dpi"] == 300


def test_group_bar_figure_takes_one_colour_per_group(client):
    body = {"kind": "groups", "format": "svg", "labels": ["LL", "HL", "HH"], "means": [0.3, 0.4, 0.5], "sds": [0.01, 0.02, 0.03],
            "colors": ["#1f77b4", "#ff7f0e", "bad;</svg>"]}
    r = _fig(client, body)
    assert r.status_code == 200
    svg = r.data.decode()
    assert "#1f77b4" in svg and "#ff7f0e" in svg and "bad;" not in svg



# ---------------------------------------------------------------- 2026-12-24 overhaul (pigmentation, shapes, scattering)
def test_power_law_scattering_view_does_not_drive_spectra_negative(client, results):
    """Bug (2026-12-24): the Spectra-tab power law fitted on 710-750 nm alone ran to its exponent bound
    (b = 4) and subtracted more than the measured absorbance at 400-500 nm. The scattering baseline is
    now fitted together with the pigment reference spectra (the deconvolution's joint baseline)."""
    j = _view(client, results, {"scattering": "power_law"}).get_json()
    wl = np.asarray(j["wavelength"])
    raw = results["whole"]["spectra"]
    rw = np.asarray(raw["wavelength"])
    m = (wl >= 450) & (wl <= 700)
    broken = {f["sample"] for f in results["whole"]["qc"] if f["code"] == "PEAK_POSITION"}  # HH 3_2, shifted 20 nm
    for n, y in j["curves"].items():
        if n in broken:
            continue
        y = np.asarray(y, float)
        peak = np.nanmax(y[(wl >= 660) & (wl <= 700)])
        assert np.nanmin(y[m]) > -0.05 * peak, n
        orig = np.asarray(raw["samples"][n], float)[np.isin(rw, wl)]
        assert np.all(y[m] <= orig[m] + 1e-6), n                # a subtraction, never an addition
    step = next(s for s in j["log"] if s["step"] == "scattering")
    bs = [d["b"] for d in step["details"].values()]
    assert sum(1 for b in bs if b >= 3.99) <= len(bs) // 4     # not stuck at the exponent bound


def test_pigmentation_settings_are_whitelisted_and_pick_a_matching_library():
    s = A.clean_settings({})
    assert s["pigmentation"] == "pbs" and s["band_mode"] == "shapes" and s["library"] == "synechocystis"
    assert A.clean_settings({"pigmentation": "green"})["library"] == "green"            # coerced
    assert A.clean_settings({"pigmentation": "green", "library": "parametric"})["library"] == "parametric"
    assert A.clean_settings({"library": "green"})["library"] == "synechocystis"         # green lib needs green pigmentation
    assert A.clean_settings({"pigmentation": "<x>", "band_mode": "rm"})["pigmentation"] == "pbs"
    assert A.clean_settings({"band_mode": "rm"})["band_mode"] == "shapes"
    bands = [{"pigment": "Chl", "centre": 678, "fwhm": 22}]
    assert A.clean_settings({"bands": bands})["band_mode"] == "free"                    # edited bands are free bands


def test_whole_cell_fit_follows_pigmentation(client, results):
    sp = results["whole"]["spectra"]
    base = {"mode": "whole", "spectra": sp, "include": ["LL 1_1", "HL 1_1"], "fit": True}
    j = client.post("/api/absorption_analyze", json={**base, "settings": {}}).get_json()
    assert j["default_method"] == "nnls" and j["methods"] == ["nnls", "gaussian"]
    assert j["pigments_model"] == ["Chl", "Car", "PC", "APC"] and j["ratio_keys"] == ["Car/Chl", "PC/Chl", "APC/PC", "PBS/Chl"]
    g = j["samples"]["LL 1_1"]["gaussian"]
    assert set(g["shape_params"]) == {"Chl", "Car", "PC", "APC"} and set(g["components"]) == {"Chl", "Car", "PC", "APC"}
    assert g["pigments"]["APC"]["conc"] > 0.05 * g["pigments"]["PC"]["conc"]          # APC does not collapse
    pe = client.post("/api/absorption_analyze", json={**base, "settings": {"pigmentation": "pbs_pe"}}).get_json()
    assert "PE" in pe["pigments_model"] and "PE/PC" in pe["ratio_keys"]
    assert "PE" in pe["samples"]["LL 1_1"]["nnls"]["components"]
    gr = client.post("/api/absorption_analyze", json={**base, "settings": {"pigmentation": "green"}}).get_json()
    assert gr["library"]["name"] == "green" and gr["pigments_model"] == ["Chl", "Chlb", "Car"]
    assert "Chl a/b" in gr["samples"]["LL 1_1"]["nnls"]["ratios"]
    assert "PC/Chl" not in gr["ratio_keys"]


def test_reference_endpoint(client):
    j = client.get("/api/absorption_reference?library=synechocystis").get_json()
    ref = j["reference"]
    assert j["status"] == "ok" and set(ref["spectra"]) == {"Chl", "Car", "PE", "PC", "APC"}
    assert ref["calibrated"] == {"Chl": True, "Car": True, "PC": True, "APC": True, "PE": False}
    assert "Bennett" in ref["sources"]["PC"] and ref["label"].startswith("Reference spectra")
    assert client.get("/api/absorption_reference?library=green").get_json()["reference"]["calibrated"]["Chlb"] is False
    assert client.get("/api/absorption_reference?library=../x").status_code == 400


# ---------------------------------------------------------------- extract equations shown with their papers
def test_equation_text_is_written_from_the_coefficients():
    """2026-12-25: the page shows the equations and links the papers. The text is generated from the
    coefficients in extracts.py; pinned here to the wording the page used before (hand-written)."""
    from website.cyanospectra import extracts as E
    cc = E.equation_info("chl_car")
    assert cc["formulas"] == ["Chl a = 12.9447 (A665 − A720)", "Car = [1000 (A470 − A720) − 2.86 Chl a] / 221"]
    assert cc["doi"] == "10.21769/BioProtoc.1467" and cc["doi"] in cc["citation"] and cc["unit"] == "µg mL⁻¹"
    pb = E.equation_info("pbs")
    assert pb["formulas"] == ["PC = (A615 − 0.474 A652) / 5.34", "APC = (A652 − 0.208 A615) / 5.09"]
    assert pb["doi"] == "10.1083/jcb.58.2.419" and pb["doi"] in pb["citation"] and pb["unit"] == "mg mL⁻¹"
    assert "shown in µg mL⁻¹" in pb["unit_note"] and "shown" not in cc["unit_note"]
    assert E.equation_info("pbs", include_pe=True)["formulas"][2] == "PE = (A562 − 2.41 PC − 0.849 APC) / 9.62"
    assert E.equation_info("chl_car", turbidity_nm=None)["formulas"][0] == "Chl a = 12.9447 A665"
    assert E.equation_info("chl_car", turbidity_nm=750.0)["formulas"][0] == "Chl a = 12.9447 (A665 − A750)"


def test_extract_response_carries_the_equation_and_doi(results, client):
    for mode, doi in (("chl_car", "10.21769/BioProtoc.1467"), ("pbs", "10.1083/jcb.58.2.419")):
        e = results[mode]["equation_info"]
        assert e["doi"] == doi and e["formulas"] and results[mode]["equation"] == e["citation"]
    sp = results["pbs"]["spectra"]
    j = client.post("/api/absorption_analyze", json={"mode": "pbs", "spectra": sp,
                                                     "settings": {"include_pe": True, "turbidity": "none"}}).get_json()
    assert j["equation_info"]["formulas"][2].startswith("PE = ") and j["equation_info"]["turbidity"] == "no turbidity correction"


def test_how_it_works_links_the_extract_papers(client):
    html = client.get("/absorption").get_data(as_text=True)
    start = html.index('id="abs-how-extracts"')
    block = html[start:html.index("</p>", start)]
    assert 'href="https://doi.org/10.21769/BioProtoc.1467"' in block and 'href="https://doi.org/10.1083/jcb.58.2.419"' in block
    assert "Chl a = 12.9447 (A665 − A720)" in block and "PC = (A615 − 0.474 A652) / 5.34" in block


# ---------------------------------------------------------------- example workbook (2026-12-25)
def _xlsx(sheets):
    import openpyxl
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name in sheets:
        ws = wb.create_sheet(name)
        ws.append(["nm", "S1"])
        for w in range(400, 751, 10):
            ws.append([w, 0.1])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_pick_sheet_reads_the_sheet_named_for_the_measurement():
    from website.cyanospectra.parsing import pick_sheet
    b = _xlsx(["Whole cells", "Methanol extracts", "PBS extracts", "About"])
    assert [pick_sheet(b, k) for k in ("whole", "chl_car", "pbs")] == ["Whole cells", "Methanol extracts", "PBS extracts"]
    assert pick_sheet(b, "auto") == 0 and pick_sheet(b, None) == 0          # auto-detect reads the first sheet
    assert pick_sheet(_xlsx(["Sheet1", "Sheet2"]), "pbs") == 0               # no named sheet: the first, as before
    assert pick_sheet(_xlsx(["Data"]), "chl_car") == 0
    assert pick_sheet(b"nm\tS1\n400\t0.1\n", "pbs") == 0                     # text: no sheets


def test_example_workbook_matches_the_calibration_data(tmp_path):
    """The shipped workbook is what cyanospectra.examples builds from the calibration files: the same ten
    exponential-phase cultures in each method sheet, values unchanged."""
    import openpyxl
    from website.cyanospectra import examples, parse_table
    from website.cyanospectra.parsing import pick_sheet
    shipped = os.path.join(ROOT, "website", "static", *A.example_files()["file"].split("/"))
    rebuilt = tmp_path / "ex.xlsx"
    rep = examples.build(rebuilt)
    assert rep["samples"] == ["HH 1_1", "HH 2_1", "HL 1_1", "HL 2_1", "LH 1_1", "LH 2_1", "LH 3_1",
                              "LL 1_1", "LL 2_1", "LL 3_1"]
    a, b = openpyxl.load_workbook(shipped), openpyxl.load_workbook(rebuilt)
    assert a.sheetnames == b.sheetnames == ["Whole cells", "Methanol extracts", "PBS extracts", "About"]
    for name in examples.SHEETS.values():
        assert list(a[name].values) == list(b[name].values)
    raw = open(shipped, "rb").read()
    for kind, f in FILES.items():
        sp = parse_table(raw, sheet_name=pick_sheet(raw, kind))
        full = parse_table(open(os.path.join(EX, f), "rb").read())
        assert list(sp["samples"]) == rep["samples"] and list(sp["blanks"]) == ["Blank"]
        for n in rep["samples"]:
            np.testing.assert_allclose(sp["samples"][n], full["samples"][n], atol=1e-12)


def test_workbook_upload_reads_the_sheet_of_the_chosen_method(client):
    raw = open(os.path.join(ROOT, "website", "static", *A.example_files()["file"].split("/")), "rb").read()
    for mode in ("chl_car", "pbs"):
        j = _post(client, mode, [("example.xlsx", raw)]).get_json()
        assert j["status"] == "ok" and j["mode"] == mode and not j["measurement_check"]["mismatch"]
    j = _post(client, "auto", [("example.xlsx", raw)]).get_json()
    assert j["mode"] == "whole"                                              # auto: first sheet


def test_method_both_was_removed(client):
    """2026-12-25 (developer): 'Both' ran the same as 'Reference spectra' (both methods always run); removed.
    A saved 'both' falls back to the default."""
    assert "both" not in A.METHODS and A.clean_settings({"method": "both"})["method"] == "nnls"
    html = client.get("/absorption").get_data(as_text=True)
    assert 'data-method="both"' not in html and '<option value="both">Both</option>' not in html
    assert 'data-method="nnls"' in html and 'data-method="gaussian"' in html


# ---------------------------------------------------------------- Shimadzu UVProbe .spc (2026-12-26)
SPC = os.path.join(ROOT, "tests", "fixtures", "absorption_spc")
SPC_SPHERE = ["File_220319_115401", "File_220319_115747", "File_220319_120632"]   # UV-2400PC, integrating sphere
SPC_SHORT = "File_220308_162944"                                                    # aborted scan, 541-750 nm


def _spc(name):
    return (f"{name}.spc", open(os.path.join(SPC, f"{name}.spc"), "rb").read())


def test_uvprobe_spc_matches_the_uvprobe_export():
    """Golden: the .spc arrays equal UVProbe's own data export (3 decimals) of the same scans."""
    import pandas as pd
    ref = pd.read_csv(os.path.join(SPC, "uvprobe_export_3dec.csv"))
    for n in SPC_SPHERE:
        sp = A.cs.parsing.parse_uvprobe_spc(_spc(n)[1], name=n)
        wl = sp["wavelength"]
        assert wl[0] == 350 and wl[-1] == 750 and np.all(np.diff(wl) == 1)       # file runs 750 -> 350 nm
        y = np.interp(ref["wavelength_nm"], wl, sp["samples"][n])
        np.testing.assert_allclose(y, ref[n], atol=0.0005 + 1e-9)


def test_uvprobe_spc_upload(client):
    r = _post(client, "whole", [_spc(n) for n in SPC_SPHERE])
    j = r.get_json()
    assert r.status_code == 200, j
    assert set(j["samples"]) == set(SPC_SPHERE)                                   # named after the files
    assert j["spectra"]["files"] == {n: n for n in SPC_SPHERE}
    note = j["spectra"]["metadata"]["File_220319_115401"]["annotation"]
    assert note == "UV-2400PC Series, measured 2022-03-19 11:54, slit 1.0 nm"
    assert not any(f["code"] in ("RANGE_LIMITED", "PARTIAL_COLUMN") for f in j["qc"])


def test_uvprobe_short_scan_is_named_as_the_range_limit(client):
    j = _post(client, "whole", [_spc(SPC_SPHERE[0]), _spc(SPC_SHORT)]).get_json()
    lim = [f for f in j["qc"] if f["code"] == "RANGE_LIMITED"]
    assert len(lim) == 1 and lim[0]["sample"] == SPC_SHORT and lim[0]["value"] == [541.0, 750.0]
    assert SPC_SHORT in lim[0]["message"]


def test_uvprobe_non_absorbance_mode_is_rejected(client):
    name, raw = _spc(SPC_SPHERE[0])
    assert raw.count(b"Absorbance") >= 1
    r = _post(client, "whole", [(name, raw.replace(b"Absorbance", b"Reflectanc"))])   # same length: stream intact
    assert r.status_code == 400 and "only absorbance" in r.get_json()["error"]


@pytest.mark.parametrize("raw", [b"\x4b\x4b" + b"\0" * 600,                          # Galactic SPC-like header
                                 b"not a compound file",
                                 None])                                              # truncated UVProbe file
def test_other_or_damaged_spc_is_a_clear_400(client, raw):
    if raw is None:
        raw = _spc(SPC_SPHERE[0])[1][:3000]
    r = _post(client, "whole", [("x.spc", raw)])
    assert r.status_code == 400
    assert "UVProbe" in r.get_json()["error"]


def test_uvprobe_spc_is_not_mistaken_for_excel():
    """UVProbe .spc and legacy .xls share the OLE2 magic: the .spc reader must win, whatever the extension."""
    raw = _spc(SPC_SPHERE[0])[1]
    assert A.cs.parsing.is_excel_bytes(raw) and A.cs.parsing.is_uvprobe_bytes(raw)
    sp = A.cs.parse_table(raw)
    assert sp["wavelength"][0] == 350 and len(sp["samples"]) == 1


def _write_cfb(streams: dict) -> bytes:
    """Minimal OLE2 compound-file writer for tests: {"/a/b/stream": bytes} -> file bytes.
    Every stream lives in regular 512-byte sectors (mini-stream cutoff 0); siblings are chained via 'right'."""
    import struct
    SEC, END, FREE, FATSEC, NOS = 512, 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD, 0xFFFFFFFF
    nodes = {"": {"type": 5, "children": []}}
    for path in streams:
        parts = path.strip("/").split("/")
        for i in range(len(parts)):
            p = "/" + "/".join(parts[:i + 1])
            if p not in nodes:
                nodes[p] = {"type": 2 if i == len(parts) - 1 else 1, "children": []}
                nodes["/" + "/".join(parts[:i]) if i else ""]["children"].append(p)
    order = list(nodes)                                    # root first
    idx = {p: i for i, p in enumerate(order)}
    data, fat, start = b"", [], {}
    for p in order:
        b = streams.get(p, b"")
        if nodes[p]["type"] != 2 or not b:
            start[p] = END
            continue
        n = -(-len(b) // SEC)
        start[p] = len(fat)
        fat += [len(fat) + k + 1 for k in range(n - 1)] + [END]
        data += b.ljust(n * SEC, b"\0")
    dirs = b""
    for p in order:
        nd = nodes[p]
        name = ("Root Entry" if p == "" else p.rsplit("/", 1)[1]).encode("utf-16-le") + b"\0\0"
        sibs = nodes["" if p.count("/") == 1 else p.rsplit("/", 1)[0]]["children"] if p else []
        right = idx[sibs[sibs.index(p) + 1]] if p and sibs.index(p) + 1 < len(sibs) else NOS
        child = idx[nd["children"][0]] if nd["children"] else NOS
        e = name.ljust(64, b"\0") + struct.pack("<HBBIII", len(name), nd["type"], 1, NOS, right, child)
        e += b"\0" * 36 + struct.pack("<IQ", start[p], len(streams.get(p, b"")))
        dirs += e
    n_dir = -(-len(dirs) // SEC)
    dir_start = len(fat)
    fat += [len(fat) + k + 1 for k in range(n_dir - 1)] + [END]
    data += dirs.ljust(n_dir * SEC, b"\0")
    n_fat = 1
    while -(-(len(fat) + n_fat) // (SEC // 4)) > n_fat:
        n_fat += 1
    fat_start = len(fat)
    fat += [FATSEC] * n_fat
    fat += [FREE] * (n_fat * SEC // 4 - len(fat))
    data += struct.pack(f"<{len(fat)}I", *fat)
    difat = [fat_start + k for k in range(n_fat)] + [FREE] * (109 - n_fat)
    hdr = bytes.fromhex("d0cf11e0a1b11ae1") + b"\0" * 16 + struct.pack("<HHHHH", 0x3E, 3, 0xFFFE, 9, 6) + b"\0" * 6
    hdr += struct.pack("<IIIIIIIII", 0, n_fat, dir_start, 0, 0, END, 0, END, 0) + struct.pack("<109I", *difat)
    return hdr + data


def _spc_streams(raw):
    cfb = A.cs.uvprobe._Cfb(raw)
    return {p: cfb.read(p) for p, e in cfb.paths.items() if e["type"] == 2}


def test_uvprobe_spc_with_several_spectra():
    """A .spc holding two data sets gives two samples. No real multi-spectrum file was available
    (2026-12-26): the file is built from a real one with a second data set (Y halved)."""
    st = _spc_streams(_spc(SPC_SPHERE[0])[1])
    ds1 = "/DataStorage1/DataSetGroup/DataSet1/"
    assert _write_cfb(st) and A.cs.parsing.parse_uvprobe_spc(_write_cfb(st), name="one")["samples"].keys() == {"one"}
    two = dict(st)
    for p, b in st.items():
        if p.startswith(ds1):
            two[p.replace("/DataSet1/", "/DataSet2/")] = b
    y = np.frombuffer(st[ds1 + "DataSpectrumStorage/Data/Y Data.1"], "<f8")
    two["/DataStorage1/DataSetGroup/DataSet2/DataSpectrumStorage/Data/Y Data.1"] = (y / 2).astype("<f8").tobytes()
    sp = A.cs.parsing.parse_uvprobe_spc(_write_cfb(two), name="F")
    assert list(sp["samples"]) == ["F_1", "F_2"]                         # data sets named "RawData": generic
    np.testing.assert_allclose(sp["samples"]["F_2"], sp["samples"]["F_1"] / 2, atol=1e-12)
    # informative, unique data-set names are used
    for k, label in ((1, "WT light"), (2, "WT dark")):
        h = two[f"/DataStorage1/DataSetGroup/DataSet{k}/DataSetHeaderInfo"]
        old = h[0] + 1
        two[f"/DataStorage1/DataSetGroup/DataSet{k}/DataSetHeaderInfo"] = bytes([len(label)]) + label.encode() + h[old:]
    sp = A.cs.parsing.parse_uvprobe_spc(_write_cfb(two), name="F")
    assert list(sp["samples"]) == ["F - WT light", "F - WT dark"]
    assert "2022-03-19" in sp["metadata"]["F - WT dark"]["annotation"]   # header still read after the name


# ---------------------------------------------------------------- Adjust panel: own settings + manual sliders
def _amount(v):
    return v["conc"] if "conc" in v else v["area"]


def _manual_params(r, method):
    """The slider values the page starts from: the fitted parameters of the sample (js manualParams)."""
    bp = r.get("baseline_params") or {}
    base = {k: bp[k] for k in ("a500", "b", "offset") if k in bp}
    if method == "nnls":
        return {"method": "nnls", "baseline": base, "amounts": {p: _amount(r["pigments"][p]) for p in r["components"]}}
    if r.get("shape_params"):
        return {"method": "gaussian", "baseline": base,
                "shapes": {p: {k: v[k] for k in ("amplitude", "shift", "width")} for p, v in r["shape_params"].items()}}
    return {"method": "gaussian", "baseline": base,
            "bands": [{k: b[k] for k in ("pigment", "height", "centre", "fwhm")} for b in r["bands"]]}


def _one(sp, n):
    return {"wavelength": sp["wavelength"], "samples": {n: sp["samples"][n]}, "blanks": sp.get("blanks") or {},
            "metadata": {}, "files": {}}


@pytest.fixture(scope="module")
def adj_prep(client):
    return _post_fit(client, "whole", [FILES["whole"]], fit=False)["spectra"]


@pytest.mark.parametrize("settings", [{"method": "nnls", "scattering": "none"},
                                      {"method": "gaussian", "band_mode": "shapes", "scattering": "none"},
                                      {"method": "gaussian", "band_mode": "free", "scattering": "none"}])
def test_manual_with_the_fitted_parameters_reproduces_the_fit(client, adj_prep, settings):
    n = "LL 1_1"
    m = settings["method"]
    fit = client.post("/api/absorption_analyze", json={"mode": "whole", "spectra": adj_prep, "include": [n],
                                                       "fit": True, "settings": settings}).get_json()
    r = fit["samples"][n][m]
    assert not r.get("manual")
    j = client.post("/api/absorption_manual", json={"spectra": _one(adj_prep, n), "settings": settings,
                                                    "sample": n, "params": _manual_params(r, m)})
    assert j.status_code == 200, j.data[:400]
    man = j.get_json()["samples"][n]
    assert set(man) == {m}                                      # only the adjusted method is evaluated
    assert man[m]["manual"] is True
    assert abs(man[m]["fit"]["r2"] - r["fit"]["r2"]) < 1e-4
    for k, v in r["ratios"].items():
        np.testing.assert_allclose(man[m]["ratios"][k], v, rtol=1e-3, atol=1e-6)
    assert not any(w.get("code") == "BOUND_HIT" for w in man[m].get("warnings", []))


def test_manual_amount_scales_the_ratio(client, adj_prep):
    n, s = "LL 1_1", {"method": "nnls", "scattering": "none"}
    r = client.post("/api/absorption_analyze", json={"mode": "whole", "spectra": adj_prep, "include": [n],
                                                     "fit": True, "settings": s}).get_json()["samples"][n]["nnls"]
    prm = _manual_params(r, "nnls")
    pc = prm["amounts"]["PC"]
    prm["amounts"]["PC"] = pc * 1.3
    man = client.post("/api/absorption_manual", json={"spectra": _one(adj_prep, n), "settings": s, "sample": n,
                                                      "params": prm}).get_json()["samples"][n]["nnls"]
    np.testing.assert_allclose(man["ratios"]["PC/Chl"], r["ratios"]["PC/Chl"] * 1.3, rtol=1e-3)
    assert man["fit"]["r2"] < r["fit"]["r2"]                    # moved off the least-squares optimum


def test_refit_with_own_pigment_set(client, adj_prep):
    n = "LL 1_1"
    s = {"method": "nnls", "pigments": ["Chl", "Car", "PC"]}
    j = client.post("/api/absorption_analyze", json={"mode": "whole", "spectra": adj_prep, "include": [n],
                                                     "fit": True, "settings": s}).get_json()
    assert j["status"] == "ok"
    assert set(j["samples"][n]["nnls"]["components"]) == {"Chl", "Car", "PC"}
    assert "APC" not in j["samples"][n]["nnls"]["components"]


def test_pigment_setting_is_whitelisted():
    s = A.clean_settings({"pigments": ["PC", "Chl", "nonsense", "../x"]})
    assert set(s["pigments"]) == {"PC", "Chl"}
    assert A.clean_settings({})["pigments"] is None
    assert A.clean_settings({"pigments": "PC"})["pigments"] is None


def test_clean_manual_whitelists_and_clamps():
    s = A.clean_settings({"method": "nnls", "scattering": "none", "baseline": "power_law"})
    m, p = A.clean_manual({"method": "nnls", "amounts": {"PC": 1e9, "Chl": -4, "evil": 3, "__class__": 1},
                           "baseline": {"a500": 99, "b": 0, "x": 1}}, s)
    assert m == "nnls" and set(p["amounts"]) == {"PC", "Chl"}
    assert p["amounts"]["PC"] == A.MANUAL_LIMITS["amount"][1] and p["amounts"]["Chl"] == 0.0
    assert p["baseline"] == {"a500": A.MANUAL_LIMITS["a500"][1], "b": A.MANUAL_LIMITS["b"][0]}
    # with a scattering model the baseline is not a manual parameter
    s2 = A.clean_settings({"method": "nnls", "scattering": "power_law"})
    if s2["scattering"] != "none":
        assert A.clean_manual({"method": "nnls", "amounts": {"PC": 1}, "baseline": {"a500": 1}}, s2)[1]["baseline"] == {}
    g = A.clean_settings({"method": "gaussian", "band_mode": "shapes"})
    _, p = A.clean_manual({"method": "gaussian", "shapes": {"PC": {"amplitude": 1, "shift": 500, "width": 0}}}, g)
    assert p["shapes"]["PC"] == {"amplitude": 1.0, "shift": A.MANUAL_LIMITS["shift"][1], "width": A.MANUAL_LIMITS["width"][0]}
    f = A.clean_settings({"method": "gaussian", "band_mode": "free"})
    _, p = A.clean_manual({"method": "gaussian", "bands": [{"pigment": "PC", "centre": 620, "fwhm": 40, "height": 1, "name": "<b>"},
                                                            {"pigment": "PC", "centre": 621, "fwhm": 40, "height": 1},
                                                            {"pigment": "nope", "centre": 600, "fwhm": 40}]}, f)
    names = [b["name"] for b in p["bands"]]
    assert len(names) == 2 and len(set(names)) == 2 and all("<" not in x for x in names)


@pytest.mark.parametrize("raw,settings", [
    (None, {}), ({"method": "evil"}, {}),
    ({"method": "nnls", "amounts": {"evil": 1}}, {"method": "nnls"}),
    ({"method": "nnls", "shapes": {"PC": {"amplitude": 1}}}, {"method": "nnls"}),      # wrong parameter set
    ({"method": "gaussian", "amounts": {"PC": 1}}, {"method": "gaussian", "band_mode": "shapes"}),
    ({"method": "gaussian", "bands": "x"}, {"method": "gaussian", "band_mode": "free"}),
])
def test_clean_manual_rejects_bad_parameters(raw, settings):
    with pytest.raises(A.InputError):
        A.clean_manual(raw, A.clean_settings(settings))


def test_manual_endpoint_errors_are_400_and_write_nothing(client, app, adj_prep):
    up = app.config.get("UPLOAD_FOLDER") or os.path.join(ROOT, "website", "static", "uploads")
    before = set(os.listdir(up)) if os.path.isdir(up) else set()
    n = "LL 1_1"
    ok = {"spectra": _one(adj_prep, n), "settings": {"method": "nnls"}, "sample": n,
          "params": {"method": "nnls", "amounts": {"Chl": 5, "PC": 20}}}
    assert client.post("/api/absorption_manual", json=ok).status_code == 200
    for bad in ({**ok, "sample": "missing"}, {**ok, "params": {"method": "x"}}, {**ok, "spectra": "C:/x"}):
        r = client.post("/api/absorption_manual", json=bad)
        assert r.status_code == 400 and r.get_json()["status"] == "error"
    assert client.post("/api/absorption_manual", data="x", content_type="text/plain").status_code == 400
    after = set(os.listdir(up)) if os.path.isdir(up) else set()
    assert after == before


# ---------------------------------------------------------------- calibration plots (2026-12-26)
def _points_file():
    from website.cyanospectra import build_reference as B
    return B, json.loads(B.POINTS_PATH.read_text(encoding="utf-8"))


def test_calibration_points_match_the_validation_report():
    """The plotted points are the ones the validation table summarises: same folds, same statistics."""
    B, pts = _points_file()
    rep = json.loads(B.REPORT_PATH.read_text(encoding="utf-8"))
    assert pts["excluded_samples"] == rep["excluded_samples"] == ["HH 3_2"]
    assert len(pts["points"]) == 21 and {p["phase"] for p in pts["points"]} == {"1", "2"}
    for fold, f in rep["cross_validation"].items():
        for ratio, v in f["test"].items():
            got = pts["ratio_stats"][ratio]["folds"][fold]
            for k in ("n", "pearson_r", "median_ratio_wholecell_to_extract", "slope_through_origin"):
                np.testing.assert_allclose(got[k], v[k], rtol=1e-9, err_msg=f"{fold} {ratio} {k}")
    assert pts["amplitude_factor_car"] == rep["final"]["amplitude"]["Car"]


def test_calibration_points_are_reproducible():
    """The shipped file is what build_reference.calibration_points() computes now (regenerate with --points)."""
    B, pts = _points_file()
    fresh = B.calibration_points(write=False)
    assert [p["sample"] for p in fresh["points"]] == [p["sample"] for p in pts["points"]]
    for a, b in zip(fresh["points"], pts["points"]):
        for part in ("whole", "extract", "ratios_whole", "ratios_extract"):
            for k, v in b[part].items():
                if v is None:
                    assert a[part][k] is None
                else:
                    np.testing.assert_allclose(a[part][k], v, rtol=1e-4, err_msg=f"{b['sample']} {part} {k}")
    for pig, v in pts["absolute_stats"].items():
        np.testing.assert_allclose(fresh["absolute_stats"][pig]["pooled"]["pearson_r"], v["pooled"]["pearson_r"], rtol=1e-6)


def test_calibration_endpoint(client):
    from website.cyanospectra import algae
    j = client.get("/api/absorption_calibration").get_json()
    assert j["status"] == "ok"
    syn, al = j["synechocystis"], j["algae"]
    assert len(syn["points"]) == 21 and set(syn["ratio_stats"]) == {"Car/Chl", "PC/Chl", "APC/PC", "PBS/Chl"}
    assert syn["ratio_stats"]["Car/Chl"]["pooled"]["pearson_r"] > 0.9
    assert len(al["points"]) == 22 and al["stats"]["chl"]["n"] == 22
    # the pooled algae statistics come from the report's own function
    chl = [p["chl"] for p in al["points"] if p["chl"]]
    assert al["stats"]["chl"] == algae._stats(chl)
    markers = {p["pigmentation"]: p.get("marker") for p in al["points"]}
    assert markers["dino"] == "Perid" and markers["diatom"] == "Fuco" and markers["green"] == "Chlb" and markers["red"] is None
    assert client.post("/api/absorption_calibration").status_code == 405


def test_page_explains_the_concentration_scale(client):
    html = client.get("/absorption").data.decode("utf-8")
    assert 'id="abs-how-conc"' in html and "1/12.9447" in html and 'id="abs-cal-btn"' in html
    assert "Interpretation tab" not in html and "<strong>Interpretation</strong>" not in html   # tab removed 2026-12-23


def test_page_relates_the_method_to_fuente_2021(client):
    """Developer 2026-12-27: say whether and how the method follows Fuente et al. 2021 (Photosynth Res 147:75-90)."""
    html = client.get("/absorption").get_data(as_text=True)
    start = html.index('id="abs-how-fuente"')
    block = html[start:html.index('id="abs-how-extracts"', start)]
    assert 'href="https://doi.org/10.1007/s11120-020-00799-8"' in block
    soret = A.cs.get_library("synechocystis").select("Chl")["transform"]["chl_soret_scale"]
    assert f"({soret:.2f})" in block and "package effect" in block       # the fitted Soret factor, from the library
    car = A.calibration_payload()["synechocystis"]["amplitude_factor_car"]
    assert f"{car:.2f}×" in block


def test_page_states_what_the_validation_supports(client):
    """Text corrections of the 2026-12-29 audit (items 1-7) and the PC / extraction-volume notes. The numbers are
    checked against the shipped calibration data, so the text cannot drift from them."""
    html = " ".join(client.get("/absorption").get_data(as_text=True).split())
    cal = A.calibration_payload()
    pts = cal["synechocystis"]["points"]
    cultures = {p["sample"].rsplit("_", 1)[0] for p in pts}
    # 1: the folds are growth phases of the same cultures, not independent cultures
    assert f"{len(pts)} spectra of {len(cultures)} cultures" in html
    assert "not used for fitting" not in html and "not used for calibration" not in html
    # 2 + 3: scale of the reference spectra, package effect, Chl a band areas
    assert "absorb as much light in the cell as in solvent" not in html
    assert "already contain the package effect" not in html and 'id="abs-how-scale"' in html
    v, w = A.cs.invivo.chl_a_invitro(np.arange(350.0, 801.0)), np.arange(350.0, 801.0)
    rec = A.cs.get_library("synechocystis").select("Chl")
    c = np.interp(w, rec["wavelength"], rec["absorbance"])
    red = w >= 550
    np.testing.assert_allclose(c.sum() / v.sum(), 1.0, atol=0.01)                 # whole-spectrum area kept ...
    np.testing.assert_allclose(c[red].sum() / v[red].sum(), 1.30, atol=0.02)      # ... red band about 30% larger
    assert "about 30% larger" in html
    # 4: phycobilisome ratios are not validated; PC scale and volumes
    assert "should be read as indicative" not in html and "are not validated" in html
    lim = html[html.index('id="abs-lim-pc"'):]
    lim = lim[:lim.index("</li>")]
    assert "about +90%" in lim and "overestimated by about 90%" in lim and "10.4319/lom.2012.10.214" in lim and "10.1007/s11120-020-00799-8" in lim
    # 5: spread of the HPLC comparison, and the only cyanobacterium in it
    r = [p["chl"][0] / p["chl"][1] for p in cal["algae"]["points"] if p["chl"]]
    cyano = [p["chl"][0] / p["chl"][1] for p in cal["algae"]["points"] if p["class"] == "Cyanophyceae"]
    pct = lambda x: f"{100 * (x - 1):+.0f}%".replace("-", "\u2212")          # errors in percent (developer 2026-12-30)
    assert f"{pct(min(r))} to {pct(max(r))}" in html and len(cyano) == 1 and f"deviated by {pct(cyano[0])}" in html
    # 6 + 7: where the settings are; groups are never automatic
    assert "lets you switch the measurement type, the fitting method" not in html
    assert "are grouped as" not in html and "Auto-detect groups</em> proposes" in html


def test_citations_are_author_year_links_with_a_full_reference_list(client):
    """Developer 2026-12-30: in the text only "Authors year", linked to the study; the full references are in the
    collapsible References section after the limitations."""
    html = client.get("/absorption").get_data(as_text=True)
    a, b = html.index('id="abs-refs"'), html.index("<!-- /abs-refs -->")
    body = re.sub(r"<script.*?</script>", "", html, flags=re.S)
    text = body.replace(html[a:b], "")
    assert "doi:" not in text
    assert html.index('id="abs-lim-pc"') < a and 'data-target="#abs-refs"' in html
    short = {r["url"]: r["short"].replace("&", "&amp;") for r in A.references_js().values()}
    links = re.findall(r'<a [^>]*href="(https://doi\.org/[^"]+)"[^>]*>(.*?)</a>', text, flags=re.S)
    assert len(links) > 30
    for url, label in links:
        assert " ".join(label.split()) == short[url], (url, label)         # every citation is in the registry
    for r in A.reference_list():
        assert r["doi"] in html[a:b] and str(r["authors"]) in html[a:b]
    # a citation in the text without a link would show up here
    plain = re.sub(r"<a .*?</a>", "", re.sub(r'(title|aria-label)="[^"]*"', "", text), flags=re.S)
    assert not re.findall(r"et al\.\s*\(?\d{4}", plain)
    assert html.count(f'href="{A.CYANOSPECTRA_URL}"') >= 1


def test_page_explains_how_to_interpret_the_results(client):
    """Developer 2026-12-30: how to interpret the results, errors in percent. Every number that the shipped data can give
    is recomputed here, so the text cannot drift from the library. (Since the merge of the background cards the numbers
    are in the parts "Whole cells" and "Evidence".)"""
    from website.cyanospectra import build_reference as B
    from website.cyanospectra.deconvolution import NNLSDeconvolver
    html = client.get("/absorption").get_data(as_text=True)
    a, b, c_ = (html.index(f'id="{i}"') for i in ("int-whole", "cRef", "how-details"))
    text = " ".join(re.sub(r"<[^>]+>", "", html[a:c_]).split())              # parts 2 to 4
    assert a < b < c_ < html.index('id="upload-card"')
    assert not re.search(r"\d\s*\u00d7|times too|factor of", text)                       # percent, not "times"
    cal = A.calibration_payload()
    pts = cal["synechocystis"]["points"]
    # Car/Chl: median and largest error; same median as the validation statistics
    e = np.array([p["ratios_whole"]["Car/Chl"] / p["ratios_extract"]["Car/Chl"] - 1 for p in pts])
    np.testing.assert_allclose(np.median(np.abs(e)), cal["synechocystis"]["ratio_stats"]["Car/Chl"]["pooled"]["median_abs_rel_error"])
    assert f"{100 * np.median(np.abs(e)):.0f}% (median), at most {100 * np.abs(e).max():.0f}%" in text
    c = np.array([p["chl"][0] / p["chl"][1] - 1 for p in cal["algae"]["points"]])
    assert f"{100 * np.median(np.abs(c)):.0f}% (median), from \u2212{-100 * c.min():.0f}% to +{100 * c.max():.0f}%" in text
    # A490/A678 follows Car/Chl of the extracts as well as the fit does
    D = B.load_dataset(); wl = D["wl"]; at = lambda y, w: y[int(np.argmin(np.abs(wl - w)))]
    x = [p["ratios_extract"]["Car/Chl"] for p in pts]
    simple = np.corrcoef([at(D["samples"][p["sample"]], 490) / at(D["samples"][p["sample"]], 678) for p in pts], x)[0, 1]
    fit = np.corrcoef([p["ratios_whole"]["Car/Chl"] for p in pts], x)[0, 1]
    assert f"(r = {simple:.2f} for A490/A678, r = {fit:.2f} for the fit)" in text, (simple, fit)
    # constant background instead of the power law: Chl a +14%, PC +11%, APC about -50%
    lib = A.cs.get_library("synechocystis"); pig = ["Chl", "Car", "PC", "APC"]
    def conc(baseline):
        d = NNLSDeconvolver(library=lib, pigments=pig, baseline=baseline, select_model=False)
        out = [d.fit(wl, D["samples"][p["sample"]])["pigments"] for p in pts]
        return {k: np.array([o[k]["conc"] for o in out]) for k in pig}
    base, off = conc("power_law"), conc("offset")
    ch = {k: 100 * (np.median(off[k] / base[k]) - 1) for k in pig}
    assert abs(ch["Chl"] - 14) < 1 and abs(ch["PC"] - 11) < 1 and abs(ch["APC"] + 50) < 3, ch
    assert "+11 to +14%" in text and "about \u221250%" in text


def test_interpretation_is_split_into_whole_cells_and_extracts(client):
    """Developer 2026-12-30: two collapsible parts; the note that extracts are much clearer stands above both. The numbers
    calculated from the example extracts are recomputed here (stated in part 3, how they were obtained in part 4)."""
    from website.cyanospectra import build_reference as B, extracts as X
    html = client.get("/absorption").get_data(as_text=True)
    strip = lambda s: " ".join(re.sub(r"<[^>]+>", "", s).split())
    a, w, x = (html.index(f'id="{i}"') for i in ("cHow", "int-whole", "int-extract"))
    end = html.index('id="cRef"')
    assert a < html.index('id="abs-int-intro"') < w < html.index('id="abs-int-table"') < x < html.index('id="abs-int-ext-table"') < end
    for i in ("int-whole", "int-extract"):
        assert f'data-target="#{i}"' in html and f'<div class="collapse" id="{i}">' in html              # collapsible, closed
    assert "do not apply to extracts" in strip(html[a:w])
    ext = strip(html[x:end])
    assert not re.search(r"\d\s*\u00d7|times too|factor of", ext)
    med = {}
    for kind, f in (("chl_car", X.chl_car), ("pbs", X.phycobiliproteins)):
        tab = B.parse_table((B.EXAMPLES / B.FILES[kind]).read_bytes())
        wl = np.asarray(tab["wavelength"], float)
        ys = [np.asarray(y, float) for n, y in tab["samples"].items() if B.phase(n) in ("1", "2")]
        ys = [y for y in ys if np.isfinite(f(wl, y)["Chl a" if kind == "chl_car" else "APC"])]
        for k in (("Chl a", "Car") if kind == "chl_car" else ("PC", "APC")):
            err = lambda w2, add: np.array([100 * (f(w2, y + add)[k] / f(wl, y)[k] - 1) for y in ys])
            med[k] = max(abs(np.median(err(wl + d, 0))) for d in (-1, 1))
            if k == "Car":
                e = err(wl, 0.05 * 720.0 / wl)                                         # leftover turbidity, A720 = 0.05
                assert f"+{np.median(e):.0f}% (median; +{e.min():.0f}% to +{e.max():.0f}%)" in ext
    assert max(med["Chl a"], med["Car"], med["PC"]) < 2.2 and f"about {med['APC']:.0f}% for a wavelength error of 1 nm" in ext, med
    # the limits named in the text are those of the code
    assert X.DEFAULT_SATURATION == 1.5 and "above 1.5" in ext and "above 0.05" in ext


def test_background_is_one_card_with_ordered_parts(client):
    """Developer 2026-12-30: method, interpretation, validation and references merged into one card; closed parts that
    follow each other, essentials first. Each explanation has one place."""
    html = client.get("/absorption").get_data(as_text=True)
    cards = re.findall(r'<div id="(c\w+)" class="collapse" data-parent="#absInfo">', html)
    assert cards == ["cUse", "cFormat", "cHow"]
    info = html[html.index('id="cHow"'):html.index('id="upload-card"')]
    parts = re.findall(r'<div class="collapse" id="([\w-]+)">', info)
    assert parts == ["how-basics", "int-whole", "int-extract", "cRef", "how-details", "abs-refs"]
    titles = re.findall(r'fa-chevron-right mr-2"></i>(\d)\. ', info)
    assert titles == list("123456")
    assert 'Reference spectra, validation and limitations' not in html and "How the analysis works" not in html
    # contradictions found in the audit: PC/Chl is not validated, so it is neither the lead example nor "more reliable"
    assert "ratios, and differences between" not in html
    lead = html[html.index("At a glance"):html.index('id="absInfo"')]
    assert "phycobilisome-to-chlorophyll" not in lead
    # every paper in the References is cited somewhere: page text, script or library sources
    root = os.path.dirname(A.__file__)
    src = "".join(open(os.path.join(root, *p), encoding="utf-8").read() for p in (
        ("templates", "absorption_spectra.html"), ("static", "js_absorption_spectra.js"), ("absorption_spectra.py",)))
    fold = str.maketrans("\u0159\u00fc", "ru")
    in_library = {c.translate(fold) for lib in ("synechocystis", "green", "chromista", "red", "crypto", "farred")
                  for s in A.reference_payload(lib)["sources_short"].values() for c in s.split(" \u00b7 ")}
    missing = [k for k, r in A.references_js().items() if k not in src and r["short"].translate(fold) not in in_library]
    assert not missing, missing


def test_library_sources_cite_known_references():
    """The citations shortened for the Source column are in the reference registry (except the database itself and one of its entries)."""
    fold = str.maketrans("\u0159\u00fc", "ru")
    known = {r["short"].translate(fold) for r in A.references_js().values()} | {"PhotochemCAD", "PhotochemCAD 2", "Kobayashi 2013"}
    for lib in ("synechocystis", "green", "chromista", "red", "crypto", "farred"):
        for src in A.reference_payload(lib)["sources_short"].values():
            for c in filter(None, src.split(" \u00b7 ")):
                assert c.translate(fold) in known, (lib, c)


def test_group_figure_has_no_error_bar_without_replicates(client):
    """A single sample has no SD: the figure draws no whisker for it (it drew a zero-length one)."""
    from website.cyanospectra import viz
    count = lambda sds: sum(len(c.get_segments()) for c in viz.plot_group_bars(["a", "b"], [1.0, 2.0], sds).axes[0].collections)
    assert count([None, None]) == 0 and count([0.1, None]) == 1 and count([0.1, 0.2]) == 2
    r = _fig(client, {"kind": "groups", "format": "svg", "labels": ["a", "b"], "means": [1.0, 2.0], "sds": [None, None],
                      "points": [], "y_label": "Chl a"})
    assert r.status_code == 200


# ---------------------------------------------------------------- cell size (package effect), 2026-12-27
def test_package_sphere_matches_the_closed_form():
    """Numerical chord average for spheres = closed form of Duysens 1956 / Morel & Bricaud 1981."""
    P = A.cs.package
    rho = np.logspace(-2, 2, 41)
    np.testing.assert_allclose(P.q_star(rho, "sphere"), P.q_star_sphere_exact(rho), rtol=1e-4)
    assert P.q_star(1e-9, "sphere") == 1.0 and P.q_star(1e-9, "cylinder") == 1.0


def test_package_factor_is_relative_to_the_reference_cells():
    P = A.cs.package
    a = np.array([0.0, 0.05, 0.2, 0.4])                  # apparent absorption coefficient, per µm
    np.testing.assert_allclose(P.factor(a, P.REF_DIAMETER_UM, "sphere"), 1.0, atol=1e-9)
    f = [P.factor(a, d, "sphere") for d in (1.0, 2.0, 4.0, 10.0)]
    assert np.all(f[0][1:] > 1) and np.all(np.diff(np.array(f)[:, 1:], axis=0) < 0)   # larger -> flatter
    # same diameter: a filament has longer paths (mean chord d vs 2d/3) -> flatter than a sphere
    assert np.all(P.factor(a[1:], 2.0, "cylinder") < 1)
    assert P.factor(a, 3.0, "sphere")[0] == 1.0          # no absorption, no packaging


@pytest.mark.parametrize("diameter,shape", [(6.0, "sphere"), (4.0, "cylinder"), (1.0, "sphere")])
def test_package_correction_recovers_the_amounts(diameter, shape):
    cs = A.cs
    lib = cs.get_library("synechocystis")
    wl = np.arange(400.0, 751.0)
    pigs = ["Chl", "Car", "PC", "APC"]
    true = np.array([4.0, 1.6, 30.0, 6.0])
    M = lib.matrix(wl, pigs)
    cfg = {"diameter_um": diameter, "shape": shape, "chl_density_mg_ml": 15.0}
    f = cs.package.composition_factor(M, true, 0, cs.package.clean_config(cfg))
    y = (M @ true) * f + 0.05 * (wl / 500) ** -2
    kw = dict(library=lib, pigments=pigs, baseline="power_law")
    plain = cs.NNLSDeconvolver(**kw).fit(wl, y)
    corr = cs.NNLSDeconvolver(**kw, package=cfg).fit(wl, y)
    got = np.array([corr["pigments"][p]["conc"] for p in pigs])
    np.testing.assert_allclose(got, true, rtol=1e-3)
    assert corr["package"]["converged"] and not corr["warnings"]
    if diameter > cs.package.REF_DIAMETER_UM:
        assert plain["pigments"]["Chl"]["conc"] < 0.8 * true[0] and corr["package"]["factor_red"] < 0.75
    # the same correction for amounts set by hand (Adjust panel): the fitted amounts give the fitted curve
    man = cs.NNLSDeconvolver(**kw, package=cfg).manual(wl, y, {"amounts": dict(zip(pigs, got)),
                                                               "baseline": corr["baseline_params"]})
    np.testing.assert_allclose(man["fitted"], corr["fitted"], atol=1e-5)


def test_cell_size_setting_end_to_end(client, results):
    base = results["whole"]
    off = A.clean_settings({"cell_shape": "nonsense", "cell_diameter": 1e6, "chl_density": -3})
    assert off["cell_shape"] == "none" and off["cell_diameter"] == 200.0 and off["chl_density"] == 0.5
    assert A.package_config(A.clean_settings({"cell_shape": "sphere", "library": "parametric"})) is None
    ref = _post(client, "whole", [FILES["whole"]], {"cell_shape": "sphere", "cell_diameter": 2.0}).get_json()
    fil = _post(client, "whole", [FILES["whole"]], {"cell_shape": "cylinder", "cell_diameter": 4.0}).get_json()
    n = 0
    for name, by in base["samples"].items():
        if "nnls" not in by:
            continue
        n += 1
        c0 = by["nnls"]["pigments"]["Chl"]["conc"]
        assert ref["samples"][name]["nnls"]["pigments"]["Chl"]["conc"] == pytest.approx(c0, rel=1e-4)
        f = fil["samples"][name]["nnls"]
        assert f["pigments"]["Chl"]["conc"] > 1.1 * c0
        assert f["package"]["shape"] == "cylinder" and f["package"]["diameter_um"] == 4.0
        assert 0.5 < f["package"]["factor_red"] < 1.0 and "factor" not in f["package"]
        # what is drawn adds up: baseline + components = fitted curve (also left of the fit range)
        tot = np.array(f["baseline"]) + np.sum([np.array(v) for v in f["components"].values()], axis=0)
        np.testing.assert_allclose(tot, np.array(f["fitted"]), atol=2e-4)
        # the Gaussian cross-check is not corrected
        assert fil["samples"][name]["gaussian"]["pigments"]["Chl"].get("conc") == \
            by["gaussian"]["pigments"]["Chl"].get("conc")
    assert n > 20 and "package" not in next(iter(base["samples"].values()))["nnls"]
    # the uncorrected Gaussian cross-check is not compared with the corrected fit
    assert not any(f["code"] == "METHOD_DISAGREEMENT" for f in fil["qc"])
    assert any(f["code"] == "METHOD_COMPARISON_SKIPPED" and f["severity"] == "info" for f in fil["qc"])


def test_page_explains_the_cell_size_correction_and_cites_related_work(client):
    """Cell-size option, scattering limitation and the related papers (developer 2026-12-27)."""
    html = client.get("/absorption").get_data(as_text=True)
    assert 'id="abs-cell-shape"' in html and 'id="abs-cell-diameter"' in html and 'id="abs-chl-density"' in html
    size = html[html.index('id="abs-how-size"'):html.index('id="abs-how-fuente"')]
    for doi in ("10.1016/0006-3002(56)90380-8", "10.1016/0198-0149(81)90039-X", "10.7554/eLife.42508",
                "10.1002/bit.20475", "10.1016/j.biortech.2013.03.058"):
        assert f'href="https://doi.org/{doi}"' in size, doi
    rel = html[html.index('id="abs-how-related"'):html.index('id="abs-how-extracts"')]
    for doi in ("10.1021/ac070236m", "10.1371/journal.pone.0137645", "10.1016/j.bbabio.2009.01.001",
                "10.1111/tpj.15643", "10.1016/j.watres.2025.123665"):
        assert f'href="https://doi.org/{doi}"' in rel, doi
    lim = html[html.index('id="abs-lim-scatter"'):]
    lim = lim[:lim.index("</li>")]
    assert "10.1016/s1011-1344(00)00114-7" in lim and "10.1039/b304781d" in lim and "625 and 680 nm" in lim


# ---------------------------------------------------------------- audit items 8-19 (developer 2026-12-30)
def test_validation_status_follows_from_the_leave_one_culture_out_test(client):
    """Badge and table use one verdict: recomputed here from the stored points. Only Car/Chl of the reference-spectra fit
    passes; the Gaussian bands were tested on their own calibration data only."""
    from website.cyanospectra import build_reference as B
    rep = json.loads(open(os.path.join(os.path.dirname(B.__file__), "data", "reference_library_synechocystis.validation.json"), encoding="utf-8").read())["leave_one_culture_out"]
    v = A.validation_summary("synechocystis", "nnls")
    assert {k for k, x in v.items() if x["validated"]} == {"Car/Chl"}
    for ratio, x in v.items():
        pts = [p for p in rep["points"] if (p["extract"] or {}).get(ratio) is not None]
        a, b = np.array([p["whole"][ratio] for p in pts]), np.array([p["extract"][ratio] for p in pts])
        r = np.corrcoef(a, b)[0, 1]
        half = 1.959964 / np.sqrt(len(pts) - 3)
        lo = x["loco"]
        assert lo["n"] == len(pts) and lo["n_cultures"] == 11
        np.testing.assert_allclose(lo["r"], r, atol=2e-3)
        np.testing.assert_allclose(lo["ci"], np.tanh(np.arctanh(r) + np.array([-half, half])), atol=2e-3)
        if ratio in ("Car/Chl", "APC/PC"):
            np.testing.assert_allclose(lo["median_dev"], np.median(np.abs(a / b - 1)), rtol=5e-3)
        else:                                      # volumes of the buffer extraction not recorded: no statement on the scale
            assert lo["median_dev"] is None and lo["median_ratio"] is None and lo["max_dev"] is None
    assert not any(x["validated"] for x in A.validation_summary("synechocystis", "gaussian").values())
    assert not A.is_validated(None) and not A.is_validated({"r": 0.99, "median_ratio": 1.2})
    html = client.get("/absorption").get_data(as_text=True)
    tab = html[html.index('id="abs-valid-table"'):]; tab = tab[:tab.index("</table>")]
    rows = [[re.sub(r"<[^>]+>", "", c).strip() for c in re.findall(r"<td>(.*?)</td>", r, re.S)] for r in tab.split("<tr>")[2:]]
    assert {r[0]: r[4] for r in rows} == {k: "validated" if x["validated"] else "not validated" for k, x in v.items()}
    car = next(r for r in rows if r[0] == "Car/Chl")
    assert car[1:4] == ["21", "0.97 (0.93 to 0.99)", "3%, 14%"]     # library 2.3.0 (was 0.92, 5%, 13%)


def test_whole_cells_warn_above_one_extracts_do_not(client):
    """Cell suspensions: warning above 1, error above 1.5; extracts: only the limit of 1.5."""
    wl = np.arange(400, 751)
    def text(top):
        return "Wavelength\tS1\n" + "\n".join(f"{w}\t{top * np.exp(-((w - 678) / 15) ** 2) + 0.05:.5f}" for w in wl)
    def codes(mode, top):
        j = _post(client, mode, [], text=text(top)).get_json()
        return {f["code"]: f["severity"] for f in j["qc"]}
    assert "HIGH_ABSORBANCE" not in codes("whole", 0.9) and codes("whole", 1.2)["HIGH_ABSORBANCE"] == "warning"
    high = codes("whole", 1.6)
    assert high["SATURATION"] == "error" and "HIGH_ABSORBANCE" not in high        # one finding, not two
    ext = codes("chl_car", 1.2)
    assert "HIGH_ABSORBANCE" not in ext and "SATURATION" not in ext


def test_chlorophyll_in_buffer_extracts_is_reported(results, client):
    """A680/A615 above 0.2: the dense third-phase extracts, none of phases 1 and 2 (limits named in the page text)."""
    from website.cyanospectra import extracts as X
    j = results["pbs"]
    flagged = {f["sample"] for f in j["qc"] if f["code"] == "CHL_IN_EXTRACT"}
    ratio = {n: s["A680/A615"] for n, s in j["samples"].items() if s["A680/A615"] is not None}
    assert flagged == {n for n, x in ratio.items() if x > X.CHL_CONTAMINATION_RATIO}
    assert flagged and all(n.endswith("_3") for n in flagged)
    assert max(x for n, x in ratio.items() if n not in flagged) < 0.1 and min(ratio[n] for n in flagged) > 0.25
    assert "A680/A615 is above 0.2" in " ".join(client.get("/absorption").get_data(as_text=True).split())


def test_optional_chlorophyll_correction_of_buffer_extracts(client):
    """Lauceri et al. 2018: A620 = 1.012 A620 - 0.215 A675, A652 = 1.038 A652 - 0.256 A675, then the same equations. Off by
    default; not available with phycoerythrin."""
    from website.cyanospectra import extracts as X
    assert A.clean_settings({})["chl_correction"] == "none"
    assert A.clean_settings({"chl_correction": "lauceri2018"})["chl_correction"] == "lauceri2018"
    assert A.clean_settings({"chl_correction": "lauceri2018", "include_pe": True})["chl_correction"] == "none"
    assert A.clean_settings({"chl_correction": "../x"})["chl_correction"] == "none"
    wl = np.arange(500.0, 751.0)
    y = np.interp(wl, [500, 562, 615, 620, 652, 675, 680, 720, 750], [.1, .2, .5, .52, .3, .2, .18, .02, .01])
    out = X.phycobiliproteins(wl, y, chl_correction="lauceri2018")
    x620 = 1.012 * (.52 - .02) - 0.215 * (.2 - .02); x652 = 1.038 * (.3 - .02) - 0.256 * (.2 - .02)
    eq = X.phycobiliproteins(wl, np.interp(wl, [500, 610, 615, 620, 652, 675, 720, 750], [0, x620, x620, x620, x652, 0, 0, 0]))
    np.testing.assert_allclose([out["PC"], out["APC"]], [eq["PC"], eq["APC"]], rtol=1e-9)
    plain = X.phycobiliproteins(wl, y)
    assert out["APC"] < plain["APC"]
    with pytest.raises(ValueError):
        X.phycobiliproteins(wl, y, include_pe=True, chl_correction="lauceri2018")
    j = _post(client, "pbs", [FILES["pbs"]], settings={"chl_correction": "lauceri2018"}).get_json()
    f = " ".join(j["equation_info"]["formulas"])
    assert "1.012 A620 \u2212 0.215 A675" in f and "1.038 A652 \u2212 0.256 A675" in f and "Lauceri" in j["equation_info"]["turbidity"]


def test_assumed_volumes_are_listed(client):
    """Values that were neither entered nor read from the file are reported per sample."""
    text = "\t10x diluted\t\nWavelength\tS1\tS2\n" + "\n".join(f"{w}\t{0.4 if w < 700 else 0.01}\t{0.3 if w < 700 else 0.01}" for w in range(400, 751))
    j = _post(client, "chl_car", [], text=text).get_json()
    assert j["samples"]["S1"]["settings"]["dilution"] == 10
    assert set(j["samples"]["S1"]["assumed"]) == {"solvent_ml", "culture_ml", "path_cm"}
    assert set(j["samples"]["S2"]["assumed"]) == {"dilution", "solvent_ml", "culture_ml", "path_cm"}
    body = {"mode": "chl_car", "spectra": j["spectra"], "settings": j["settings"],
            "sample_settings": {"S2": {"dilution": 1, "solvent_ml": 1, "culture_ml": 2, "path_cm": 1}}}
    k = client.post("/api/absorption_analyze", json=body).get_json()
    assert k["samples"]["S2"]["assumed"] == [] and len(k["samples"]["S1"]["assumed"]) == 3
    np.testing.assert_allclose(k["samples"]["S2"]["culture"]["Chl a"], j["samples"]["S2"]["culture"]["Chl a"] / 2, rtol=1e-5)


@pytest.mark.parametrize("font", ["sans", "serif"])
def test_figure_labels_have_no_missing_characters(client, font):
    """Arial and Times have no superscript minus: "mL\u207b\u00b9" was drawn with an empty box in the downloaded figures."""
    import warnings
    body = {"kind": "groups", "labels": ["A", "B"], "means": [1, 2], "sds": [0.1, 0.2], "points": [], "format": "png",
            "y_label": "Chl a\n(\u00b5g mL\u207b\u00b9, uncalibrated estimate)", "style": {"font": font}}
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        r = client.post("/api/absorption_figure", json=body)
    assert r.status_code == 200 and r.data[:4] == b"\x89PNG"
    assert not [str(x.message) for x in w if "missing from" in str(x.message)]


# ---------------------------------------------------------------- audit items 14 and 15 (developer 2026-12-30)
def _nnls(pigs, baseline="power_law", library="synechocystis"):
    from website.cyanospectra.deconvolution import NNLSDeconvolver
    lib = A.cs.get_library(library)
    pigs = [p for p in lib.pigments() if p in pigs]
    return lib, pigs, NNLSDeconvolver(library=lib, pigments=pigs, baseline=baseline, select_model=False)


def test_fit_range_contains_the_true_value_in_simulated_spectra():
    """Known pigment amounts + scattering + correlated noise of the size of real residuals: the 95% range holds the true
    value in >= 85% of the cases of every quantity (91-99% in 300 simulations per noise type, docs)."""
    from website.cyanospectra import build_reference as B
    from website.cyanospectra.derived import pigment_ratios
    from website.cyanospectra.uncertainty import fit_interval
    D = B.load_dataset(); wl = np.asarray(D["wl"], float)
    lib, pigs, dec = _nnls(["Chl", "Car", "PC", "APC"])
    M = lib.matrix(wl, pigs, {})
    rng = np.random.default_rng(11)
    names = [n for n in D["samples"] if B.phase(n) in ("1", "2")]
    hits = {}
    for i in range(60):
        f = dec.fit(wl, D["samples"][names[i % len(names)]])
        amount = {p: f["pigments"][p]["conc"] for p in pigs}
        blocks = [np.roll(f["residual"], -int(rng.integers(wl.size)))[:int(rng.integers(8, 40))] for _ in range(60)]
        y = M @ np.array([amount[p] for p in pigs]) + f["baseline_params"]["a500"] * (wl / 500) ** -rng.uniform(0.8, 1.9) \
            + np.concatenate(blocks)[:wl.size]
        g = dec.fit(wl, y)
        iv = fit_interval(M, wl, y, pigs, g)
        for k, t in {**{f"conc:{p}": v for p, v in amount.items()}, **{f"ratio:{r}": v for r, v in pigment_ratios(amount).items()}}.items():
            if k in iv:
                hits.setdefault(k, []).append(iv[k][0] <= t <= iv[k][1])
                est = g["pigments"][k[5:]]["conc"] if k.startswith("conc") else g["ratios"][k[6:]]
                assert iv[k][0] <= est <= iv[k][1]
    assert len(hits) == 8 and all(len(v) == 60 for v in hits.values())
    assert min(np.mean(v) for v in hits.values()) >= 0.85, {k: np.mean(v) for k, v in hits.items()}


def test_fit_range_in_the_response(client, results):
    """Range of every ratio and concentration for the reference-spectra fit; none for other methods, backgrounds or
    pigments that are not in the model; the same input gives the same range."""
    s = results["whole"]["samples"]["LL 1_1"]
    iv = s["nnls"]["interval"]
    assert set(iv) == {f"ratio:{r}" for r in ("Car/Chl", "PC/Chl", "APC/PC", "PBS/Chl")} | {f"conc:{p}" for p in ("Chl", "Car", "PC", "APC")}
    for r, v in s["nnls"]["ratios"].items():
        lo, hi = iv[f"ratio:{r}"]
        assert 0 <= lo <= v <= hi and hi - lo < 1.5 * v
    assert "interval" not in s.get("gaussian", {})
    sp = results["whole"]["spectra"]
    one = {"mode": "whole", "spectra": sp, "include": ["LL 1_1"], "fit": True}
    again = client.post("/api/absorption_analyze", json={**one, "settings": {}}).get_json()
    assert again["samples"]["LL 1_1"]["nnls"]["interval"] == iv
    off = client.post("/api/absorption_analyze", json={**one, "settings": {"baseline": "offset"}}).get_json()
    assert "interval" not in off["samples"]["LL 1_1"]["nnls"]


def test_systematic_misfit_is_reported(client, results):
    """RESIDUAL_PATTERN: of the 33 example spectra only HH 3_2, whose wavelength scale is shifted; every spectrum when the
    phycobilisome pigments are missing in the model; not applied to the approximate algal reference spectra."""
    flagged = lambda j: {f["sample"] for f in j["qc"] if f["code"] == "RESIDUAL_PATTERN"}      # noqa: E731
    assert flagged(results["whole"]) == {"HH 3_2"}
    sp = results["whole"]["spectra"]; some = ["LL 1_1", "HL 1_1", "HH 1_2", "LH 2_3"]
    post = lambda **s: client.post("/api/absorption_analyze", json={"mode": "whole", "spectra": sp, "include": some,        # noqa: E731
                                                                     "fit": True, "settings": s}).get_json()
    assert flagged(post(pigmentation="chl_car")) == set(some)
    assert flagged(post(pigments=["Chl", "Car", "PC"])) == set(some)
    assert not flagged(post(pigmentation="green", library="green"))


def test_misfit_limits_named_on_the_page(client):
    """4.1% at most / 7.7% without APC / 6.4% for algae analysed as cyanobacteria: recomputed; the limit separates them."""
    from website.cyanospectra import algae as G, build_reference as B, qc as Q
    D = B.load_dataset(); wl = np.asarray(D["wl"], float); full = ["Chl", "Car", "PC", "APC"]
    def mis(pigs, w, y):
        f = _nnls(pigs)[2].fit(w, np.asarray(y, float))
        return Q.residual_misfit(w, f["observed"], f["residual"])
    S = [y for n, y in D["samples"].items() if n != "HH 3_2"]
    rng = np.random.default_rng(0)
    normal, noapc = [mis(full, wl, y) for y in S], [mis(["Chl", "Car", "PC"], wl, y) for y in S]
    noisy = [mis(full, wl, y + rng.normal(0, 0.002, wl.size)) for y in S]
    c = json.loads(G.CW_PATH.read_text(encoding="utf-8")); w2 = np.asarray(c["wavelength"], float)
    algae = []
    for s in c["strains"]:
        if "PC" not in A.cs.pigments.PIGMENTATION[s["pigmentation"]]:
            a = np.asarray(s[G.CW_PROTOCOL["spectrum"]], float)
            algae.append(mis(full, wl, np.interp(wl, w2, a - np.interp(G.CW_PROTOCOL["null_point"], w2, a)) / (np.log(10) * 100)))
    assert max(normal + noisy) < Q.RESIDUAL_LIMIT < min(noapc + algae) and len(algae) == 20
    text = " ".join(re.sub(r"<[^>]+>", "", client.get("/absorption").get_data(as_text=True)).split())
    assert max(normal) <= 0.0411 and min(noapc) >= 0.0765 and min(algae) >= 0.0635
    assert "at most 4.1% in Synechocystis" in text and "at least 7.7% if APC" in text and "at least 6.4% if algae" in text
    half = A.fit_range_info()["half"]
    assert f"about {half['Car/Chl']:.0f}% for Car/Chl and {half['APC/PC']:.0f}% for APC/PC" in text


# ---------------------------------------------------------------- calibration on own extracts (audit item 13)
def _pairs(factors, scale=None, n=6, seed=0, noise=0.0):
    rng = np.random.default_rng(seed)
    names = [f"c{i // 2} _{i % 2 + 1}" for i in range(n)]
    whole = {k: dict(zip(factors, rng.uniform(1, 5, len(factors)))) for k in names}
    ext = {k: {p: v * factors[p] * float(np.exp(noise * rng.normal())) for p, v in whole[k].items()} for k in names}
    return whole, ext, {k: k.split(" ")[0] for k in names}


def test_calibration_recovers_known_factors():
    F = {"Chl": 2.0, "Car": 0.5, "PC": 4.0, "APC": 3.0}
    whole, ext, groups = _pairs(F, n=10)
    c = A.calibrate(whole, ext, groups)
    assert c["left_out"] == "group"
    for p, f in F.items():
        x = c["pigments"][p]
        assert x["factor"] == pytest.approx(f, rel=1e-5) and x["loo_max"] == pytest.approx(0, abs=1e-5) and x["improves"]
        assert x["n"] == 10 and x["n_groups"] == 5
    assert set(c["ratios"]) == {"Car/Chl", "APC/PC", "PC/Chl", "PBS/Chl"}
    for x in c["ratios"].values():
        assert x["loo_max"] == pytest.approx(0, abs=1e-5)


def test_calibration_leaves_out_whole_groups():
    """Independent recomputation: the factor of a prediction must not contain any sample of the same group."""
    whole, ext, groups = _pairs({"Chl": 2.0}, n=8, noise=0.3)
    x = A.calibrate(whole, ext, groups)["pigments"]["Chl"]
    for r in x["rows"]:
        f = np.median([ext[n]["Chl"] / whole[n]["Chl"] for n in whole if groups[n] != groups[r["sample"]]])
        assert r["predicted"] == pytest.approx(whole[r["sample"]]["Chl"] * f, rel=1e-4)
    err = [abs(r["predicted"] / r["extract"] - 1) for r in x["rows"]]
    assert x["loo_median"] == pytest.approx(np.median(err), rel=1e-3) and x["loo_max"] == pytest.approx(max(err), rel=1e-3)
    # without groups: one sample at a time
    y = A.calibrate(whole, ext)
    assert y["left_out"] == "sample" and y["pigments"]["Chl"]["n_groups"] == 8


def test_calibration_needs_three_pairs_and_detected_pigments():
    whole, ext, _ = _pairs({"Chl": 2.0, "Car": 1.0}, n=4)
    names = list(whole)
    whole[names[0]]["Car"] = 0.0                      # not detected in the fit: no factor from this pair
    ext[names[1]]["Car"] = -0.1
    c = A.calibrate(whole, ext)["pigments"]
    assert "factor" not in c["Car"] and c["Car"]["n"] == 2 and c["Car"]["n_not_positive"] == 2
    assert c["Chl"]["n"] == 4
    assert A.calibrate({n: whole[n] for n in names[:2]}, ext)["pigments"]["Chl"].keys() == {"n", "n_not_positive"}


def test_calibration_scale_without_correlation_is_not_called_resolved():
    """Alike samples: a factor gives small errors, but says nothing on differences between the samples."""
    rng = np.random.default_rng(3)
    names = [f"s{i}" for i in range(12)]
    whole = {n: {"Chl": 1.0 + 0.05 * rng.normal()} for n in names}
    ext = {n: {"Chl": 2.0 + 0.1 * rng.normal()} for n in names}
    x = A.calibrate(whole, ext)["pigments"]["Chl"]
    assert x["improves"] and x["loo_median"] < 0.1 and not x["resolves"] and x["r_ci"][0] < 0
    three = A.calibrate({n: {"Chl": v} for n, v in zip("abc", (1, 2, 3))}, {n: {"Chl": v} for n, v in zip("abc", (2.1, 4, 6))})["pigments"]["Chl"]
    assert three["r"] > 0.99 and three["r_ci"] is None and not three["resolves"]


def test_calibration_of_the_example_agrees_with_the_validation(client, results):
    """Same verdict as the published validation: only Car/Chl follows the extracts, and its original value is already
    closer to them than the quotient of two calibrated concentrations."""
    S = results["whole"]["samples"]
    names = [n for n in S if not n.endswith("_3") and n != "HH 3_2"]
    body = {"whole": {n: S[n]["nnls"]["ratios"] for n in names},
            "conc": {n: {p: v["conc"] for p, v in S[n]["nnls"]["pigments"].items()} for n in names},
            "groups": {n: n.rsplit("_", 1)[0] for n in names},
            "chl_car": {n: s["culture"] for n, s in results["chl_car"]["samples"].items()},
            "pbs": {n: s["culture"] for n, s in results["pbs"]["samples"].items()}}
    c = client.post("/api/absorption_validate", json=body).get_json()["calibration"]
    assert c["left_out"] == "group"
    assert {k for k, x in c["ratios"].items() if x["resolves"]} == {"Car/Chl"}
    assert not c["ratios"]["Car/Chl"]["improves"] and c["ratios"]["PC/Chl"]["improves"]
    # no concentrations sent (volumes not entered): comparison only
    del body["conc"]
    assert client.post("/api/absorption_validate", json=body).get_json()["calibration"] == {}


@pytest.mark.parametrize("conc", [{"a": None}, {"a": {"Chl": "x"}}, {"a": {"Chl": 1e400}, "b": 3}, [1], "x"])
def test_calibration_with_malformed_input(client, conc):
    r = client.post("/api/absorption_validate", json={"whole": {"a": {"Car/Chl": 0.3}}, "conc": conc, "groups": ["x"], "chl_car": {"a": 1}, "pbs": 5})
    assert r.status_code in (200, 400)


# ---------------------------------------------------------------- scattering exponent (audit item 20)
def test_scattering_exponent_equals_a_full_search_in_steps_of_001():
    """The staged search finds the exponent, concentrations and residual of the full grid, on every example spectrum."""
    from scipy.optimize import nnls
    from website.cyanospectra import build_reference as B
    d = B.load_dataset()
    wl, pigs = d["wl"], list(B.CAL_PIGMENTS)
    lib = A.cs.get_library("synechocystis")
    dec = A.cs.NNLSDeconvolver(library=lib, pigments=pigs, baseline="power_law", select_model=False)
    M = lib.matrix(wl, pigs, dec.ids)
    grid = np.arange(0.5, 4.0001, 0.01)
    for n in list(d["samples"])[::4]:
        y = d["samples"][n]
        full = [nnls(np.column_stack([M, (wl / 500.0) ** -b]), y) for b in grid]
        i = int(np.argmin([rn for _, rn in full]))
        f = dec.fit(wl, y)
        assert f["baseline_params"]["b"] == pytest.approx(grid[i], abs=1e-6), n
        assert [f["pigments"][p]["conc"] for p in pigs] == pytest.approx(list(full[i][0][:-1]), rel=1e-6, abs=1e-9)
        assert f["fit"]["rss"] == pytest.approx(full[i][1] ** 2, rel=1e-6)


def test_scattering_exponent_stays_within_its_limits():
    wl = np.arange(400.0, 751.0)
    lib = A.cs.get_library("synechocystis")
    dec = A.cs.NNLSDeconvolver(library=lib, pigments=["Chl"], baseline="power_law", select_model=False)
    for b, want in ((0.1, 0.5), (6.0, 4.0), (1.37, 1.37)):
        y = 0.05 * lib.matrix(wl, ["Chl"], dec.ids)[:, 0] + 0.1 * (wl / 500.0) ** -b
        assert dec.fit(wl, y)["baseline_params"]["b"] == pytest.approx(want, abs=1e-6)


# ---------------------------------------------------------------- solvent of the Chl a / carotenoid extracts (2026-12-31)
def _extract_with(client, settings):
    r = _post(client, "chl_car", [FILES["chl_car"]], settings)
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    return r.get_json()


@pytest.mark.parametrize("solvent,has_car", [("ethanol", True), ("acetone80", True), ("acetone90", False), ("acetone100", True),
                                             ("dmf", True), ("dmso", True)])
def test_solvent_selects_the_equations(client, results, solvent, has_car):
    from website.cyanospectra import extracts as E
    j = _extract_with(client, {"solvent": solvent})
    e = j["equation_info"]
    assert j["settings"]["solvent"] == e["solvent"] == solvent and j["equation"] == e["citation"]
    eq = E.CHL_CAR_EQUATIONS[E.SOLVENT_EQUATION[solvent]]
    assert len(e["formulas"]) == (2 if has_car else 1) and e["has_car"] is has_car
    for n, s in j["samples"].items():
        a = s["absorbance"]
        chl = eq["chl_factor"] * (a[f"A{eq['wavelengths']['chl']:g}"] - a["A720"])
        assert s["Chl a"] == pytest.approx(chl, rel=1e-4)
        if has_car:
            car = (1000 * (a[f"A{eq['wavelengths']['car']:g}"] - a["A720"]) - eq["car_chl"] * chl) / eq["car_div"]
            assert s["Car"] == pytest.approx(car, rel=1e-3)
        else:
            assert s["Car"] is None and s["Car/Chl"] is None and s["culture"]["Car"] is None
    assert [s["Chl a"] for s in j["samples"].values()] != [s["Chl a"] for s in results["chl_car"]["samples"].values()]


def test_solvent_defaults_to_methanol(client, results):
    """Unknown or missing solvent: methanol, with the values the tool gave before the solvent menu."""
    for bad in ({}, {"solvent": "water"}, {"solvent": ["ethanol"]}):
        j = _extract_with(client, bad)
        assert j["settings"]["solvent"] == "methanol" and j["samples"] == results["chl_car"]["samples"]


def test_page_lists_solvents_with_equations_and_sources(client):
    from website.absorption_spectra import _REFS
    from website.cyanospectra import extracts as E
    html = client.get("/absorption").get_data(as_text=True)
    table = html.split('id="abs-how-solvents"')[1].split("</table>")[0]
    for q in E.SOLVENT_EQUATION.values():
        e = E.equation_info("chl_car", q)
        assert e["solvent_label"] in table
        assert all(f.split(" = ")[1] in table for f in e["formulas"])
        for s in e["sources"]:
            assert _REFS[s["ref"]][4] in table                    # DOI link of every source
    for sel in ("abs-solvent-up", "abs-solvent", "abs-solvent-val"):
        assert html.split(f'<select id="{sel}"')[1].split("</select>")[0].count("<option") == len(E.SOLVENTS)
