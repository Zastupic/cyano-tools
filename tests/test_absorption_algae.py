"""Algal pigment groups of the Absorption tool (cyanospectra.algae, pigments, the blueprint payloads).

Tiers: provenance of the approximate libraries, in vivo band positions, Gaussian templates, synthetic
mixture recovery per pigmentation, new ratios, the independent check against Clementson & Wojtasiewicz
(2019) filter-pad spectra with HPLC (pinned loosely), and the page / API wiring of the new groups.
Domain notes: .claude/docs/absorption_spectra.md.
"""
import json

import numpy as np
import pytest

import website.cyanospectra as cs
from website import absorption_spectra as A
from website.cyanospectra import algae, reference
from website.cyanospectra.pigments import (PIGMENTATION, PIGMENTATION_LIBRARIES, PIGMENTS, COLORS, LABELS,
                                           BAND_START, default_model_pigments)
from website.cyanospectra.derived import pigment_ratios

pytestmark = pytest.mark.absorption

NEW_LIBS = ("chromista", "red", "crypto", "farred")
NEW_GROUPS = ("chld", "chlf", "red", "crypto", "diatom", "hapto", "dino", "euglena", "eustig")
WL = np.arange(400.0, 801.0)


# ---------------------------------------------------------------- libraries
@pytest.mark.parametrize("name", NEW_LIBS)
def test_new_libraries_are_marked_approximate_with_sources(name):
    lib = cs.get_library(name)
    assert lib.units == "mass_specific"
    for p in lib.pigments():
        rec = lib.select(p)
        assert rec["calibrated"] is False, (name, p)       # never claimed as calibrated on cells of this kind
        assert len(rec["source"]) > 30 and rec["pigment"] == p
        y = lib.render(WL, p)
        assert np.all(np.isfinite(y)) and y.min() >= -1e-9 and y.max() > 0


@pytest.mark.parametrize("name", NEW_LIBS)
def test_new_libraries_cover_their_pigmentations(name):
    have = set(cs.get_library(name).pigments())
    for k, libs in PIGMENTATION_LIBRARIES.items():
        if libs[0] == name:
            assert set(PIGMENTATION[k]) <= have, k


def test_every_pigmentation_has_existing_libraries_and_known_pigments():
    for k, pigs in PIGMENTATION.items():
        assert set(pigs) <= set(PIGMENTS), k
        assert all(lib in cs.LIBRARIES for lib in PIGMENTATION_LIBRARIES[k]), k
    for p in PIGMENTS:
        assert p in COLORS and p in LABELS and p in BAND_START
    assert len(set(COLORS.values())) == len(COLORS)


def test_default_model_stays_cyanobacterial_when_everything_is_available():
    assert default_model_pigments(list(PIGMENTS)) == ["Chl", "Car", "PE", "PC", "APC"]


def test_libraries_are_rebuilt_identically():
    out = algae.build_libraries(write=False)
    assert set(out) == set(NEW_LIBS)


# in vivo maxima (nm): literature positions of the bands in cells
BANDS = [("chromista", "Chlc", 455, 466), ("chromista", "Fuco", 482, 495), ("chromista", "Perid", 486, 498),
         ("farred", "Chld", 705, 716), ("farred", "Chlf", 716, 728), ("crypto", "PE", 543, 552),
         ("red", "PE", 545, 565), ("red", "Chl", 675, 683)]


@pytest.mark.parametrize("name,pig,lo,hi", BANDS)
def test_in_vivo_band_maxima(name, pig, lo, hi):
    y = cs.get_library(name).render(WL, pig)
    # the band in its own region: Chl a's Soret band can be the taller one (400-750 nm calibration, 2026-12-25)
    m = (WL >= lo - 40) & (WL <= hi + 40)
    assert lo <= WL[m][np.argmax(y[m])] <= hi


def test_chl_c_has_its_q_band_and_red_pe_its_563_shoulder():
    c = cs.get_library("chromista").render(WL, "Chlc")
    q = (WL >= 620) & (WL <= 645)
    assert 625 <= WL[q][np.argmax(c[q])] <= 642 and c[q].max() < 0.35 * c.max()
    pe = cs.get_library("red").render(WL, "PE")
    assert 0.85 < pe[WL == 563][0] / pe[WL == 545][0] < 1.15        # B-PE: A563 / A545 = 2.33 / 2.41 in vitro


@pytest.mark.parametrize("name", NEW_LIBS)
def test_gauss_templates_reproduce_the_new_reference_spectra(name):
    lib = cs.get_library(name)
    for p in lib.pigments():
        assert reference.gauss_template(lib, p)["r2"] > 0.999, (name, p)


def test_parametric_library_has_generic_bands_for_the_new_pigments():
    lib = cs.get_library("parametric")
    assert set(PIGMENTS) <= set(lib.pigments())


# ---------------------------------------------------------------- recovery
def _mixture(lib, true, scatter=True):
    y = sum(c * lib.render(WL, p) for p, c in true.items())
    if scatter:
        y = y + 0.02 * (WL / 500.0) ** -2.0
    return y


TRUE = {"diatom": {"Chl": 2.0, "Chlc": 0.4, "Car": 0.5, "Fuco": 1.2},
        "dino": {"Chl": 2.0, "Chlc": 0.4, "Car": 0.5, "Perid": 1.6},
        "red": {"Chl": 2.0, "Car": 0.8, "PE": 6.0, "PC": 2.0, "APC": 1.0},
        "crypto": {"Chl": 2.0, "Chlc": 0.3, "Car": 0.7, "PE": 4.0},
        "chld": {"Chl": 0.2, "Chld": 2.0, "Car": 0.6, "PC": 3.0, "APC": 1.0},
        "chlf": {"Chl": 2.0, "Chlf": 0.3, "Car": 0.6, "PC": 3.0, "APC": 1.0},
        "eustig": {"Chl": 2.0, "Car": 0.9}, "euglena": {"Chl": 2.0, "Chlb": 0.8, "Car": 0.6}}


@pytest.mark.parametrize("pigm", sorted(TRUE))
def test_nnls_recovers_synthetic_mixtures(pigm):
    lib = cs.get_library(PIGMENTATION_LIBRARIES[pigm][0])
    true = TRUE[pigm]
    m = (WL >= 450.0) & (WL <= (800.0 if pigm == "chlf" else 750.0))
    r = cs.deconvolve(WL[m], _mixture(lib, true)[m], "nnls", library=lib, pigments=list(PIGMENTATION[pigm]),
                      baseline="power_law")
    for p, c in true.items():
        assert r["pigments"][p]["conc"] == pytest.approx(c, rel=0.03), (pigm, p)


def test_new_ratios_are_reported_only_for_the_pigments_present():
    r = pigment_ratios({"Chl": 2.0, "Chlc": 0.4, "Fuco": 1.0, "Car": 0.5})
    assert r["Fuco/Chl a"] == pytest.approx(0.5) and r["Chl c/Chl a"] == pytest.approx(0.2)
    assert r["Car/Chl"] == pytest.approx(0.5 / 2.4)                 # Chl in "/Chl" ratios = all chlorophylls
    assert "Perid/Chl a" not in r and "PE/Chl" not in r and "Chl d/Chl a" not in r
    r = pigment_ratios({"Chl": 1.0, "Chld": 3.0, "Car": 0.5})
    assert r["Chl d/Chl a"] == pytest.approx(3.0)


# ---------------------------------------------------------------- independent check (Clementson & Wojtasiewicz 2019)
@pytest.fixture(scope="module")
def cw_report():
    return algae.validate_cw2019b(write=False)


def test_cw_dataset_is_complete_and_licensed():
    d = json.loads(algae.CW_PATH.read_text(encoding="utf-8"))
    assert len(d["strains"]) == 22 and d["wavelength"][0] == 400 and d["wavelength"][-1] == 800
    assert "CC BY" in d["license"] and "10.1016/j.dib.2019.104020" in d["source"]
    assert all(s["pigmentation"] in PIGMENTATION for s in d["strains"])


def test_cw_report_is_reproducible(cw_report):
    shipped = json.loads(algae.CW_REPORT_PATH.read_text(encoding="utf-8"))
    assert cw_report["summary"] == shipped["summary"]
    assert cw_report["basis"].startswith("independent")


def test_cw_marker_pigments_agree_with_hplc(cw_report):
    s = cw_report["summary"]["nnls"]
    per = s["dino|Perid/Chl a"]
    assert per["n"] >= 10 and 0.8 <= per["median_pred_over_obs"] <= 1.25 and per["pearson_r"] > 0.85
    for g in ("diatom", "hapto"):
        assert 0.7 <= s[f"{g}|Fuco/Chl a"]["median_pred_over_obs"] <= 1.3, g
    for g in ("diatom", "dino", "hapto"):
        assert 0.6 <= s[f"{g}|Chl a (ug/L)"]["median_pred_over_obs"] <= 1.5, g
    assert all(r["methods"]["nnls"]["r2"] > 0.7 for r in cw_report["strains"])


def test_page_marks_unresolved_quantities_as_not_reliable():
    chk = {c["quantity"]: c["status"] for c in A.pigmentation_check("dino")}
    assert chk["Peridinin / Chl a"] == "ok"
    assert chk["Chl c / Chl a"] == "poor" and chk["Other carotenoids / Chl a"] == "poor"
    assert all(c["status"] == "few" for c in A.pigmentation_check("red"))
    assert A.pigmentation_check("chld") == []


# ---------------------------------------------------------------- blueprint
def test_page_offers_the_new_groups_and_libraries(client):
    html = client.get("/absorption").data.decode("utf-8")
    for k in NEW_GROUPS:
        assert f'value="{k}"' in html, k
    for k in NEW_LIBS:
        assert f'<option value="{k}" title="' in html, k   # spectra-set select (title since 2026-12-25)
    assert "Diatoms and brown algae" in html and "window.ABS_PIGMENTS" in html
    assert '<option value="Fuco">Fucoxanthin</option>' in html


@pytest.mark.parametrize("pigm", NEW_GROUPS)
def test_settings_pick_the_matching_library(pigm):
    s = A.clean_settings({"pigmentation": pigm})
    assert s["pigmentation"] == pigm and s["library"] == PIGMENTATION_LIBRARIES[pigm][0]


def test_qc_peak_range_follows_the_pigmentation():
    assert A.chl_peak_range({"pigmentation": "pbs"}) == A.WHOLE_CELL_CHL_PEAK
    assert A.chl_peak_range({"pigmentation": "chld"})[1] >= 720
    assert A.chl_peak_range({"pigmentation": "chlf"})[1] >= 730


@pytest.mark.parametrize("name", NEW_LIBS)
def test_reference_endpoint_serves_the_new_libraries(client, name):
    j = client.get(f"/api/absorption_reference?library={name}").get_json()
    ref = j["reference"]
    assert j["status"] == "ok" and not any(ref["calibrated"].values())
    assert "Synechocystis" in ref["note"] and "approximate" in ref["label"]


@pytest.mark.parametrize("pigm", NEW_GROUPS)
def test_analyze_runs_for_every_new_pigmentation(client, pigm):
    lib = cs.get_library(PIGMENTATION_LIBRARIES[pigm][0])
    y = _mixture(lib, TRUE.get(pigm, {p: 1.0 for p in PIGMENTATION[pigm]}))
    sp = {"wavelength": WL.tolist(), "samples": {"s 1": (0.5 * y / y.max()).tolist()}}
    j = client.post("/api/absorption_analyze", json={"mode": "whole", "spectra": sp, "fit": True,
                                                     "settings": {"pigmentation": pigm}}).get_json()
    assert j["status"] == "ok", j
    assert j["library"]["name"] == PIGMENTATION_LIBRARIES[pigm][0]
    assert set(j["pigments_model"]) <= set(PIGMENTATION[pigm]) and "Chl" in j["pigments_model"]
    f = j["samples"]["s 1"]["nnls"]
    assert f["fit"]["r2"] > 0.99
    assert set(j["ratio_keys"]) <= set(f["ratios"])


def test_band_cap_applies_after_dropping_other_pigments():
    """Regression (2026-12-24): with the algal pigments the editor's full band list has 23 bands; the cap of
    MAX_BANDS cut off Chl 678 nm. Bands of pigments outside the pigmentation are dropped first."""
    bands = A.default_bands()
    assert len(bands) > A.MAX_BANDS
    out = A.clean_settings({"bands": bands})["bands"]
    assert {b["pigment"] for b in out} <= set(PIGMENTATION["pbs"])
    assert any(b["name"] == "Chl_678" for b in out)
    out = A.clean_settings({"bands": bands, "pigmentation": "diatom"})["bands"]
    assert {b["pigment"] for b in out} == {"Chl", "Chlc", "Car", "Fuco"}


def test_short_source_lists_the_citations():
    s = A.short_source("Chl a: PhotochemCAD 2 (diethyl ether; Strain et al. 1963 extinction); Zavrel et al. 2015 "
                       "Bio-protocol; Li 2012 spectrum; Li et al. 2012 coefficients; Bennett & Bogorad 1973")
    assert s == "PhotochemCAD 2 \u00b7 Strain et al. 1963 \u00b7 Zavrel et al. 2015 \u00b7 Li et al. 2012 \u00b7 Bennett & Bogorad 1973"
    ref = A.reference_payload("synechocystis")
    assert ref["sources_short"]["PC"] == "Bennett & Bogorad 1973"
    assert all(len(v) < len(ref["sources"][p]) for p, v in ref["sources_short"].items())


def test_every_pigmentation_has_examples_and_a_caveat_entry():
    from website.cyanospectra.pigments import PIGMENTATION_EXAMPLES, PIGMENTATION_NOTES
    for k in PIGMENTATION:
        assert PIGMENTATION_EXAMPLES[k] and k in PIGMENTATION_NOTES
        # groups whose spectra are not all calibrated say so
        approx = any(not cs.get_library(PIGMENTATION_LIBRARIES[k][0]).select(p).get("calibrated", True)
                     for p in PIGMENTATION[k] if p in cs.get_library(PIGMENTATION_LIBRARIES[k][0]).pigments())
        assert bool(PIGMENTATION_NOTES[k]) == approx, k
