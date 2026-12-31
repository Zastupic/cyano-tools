"""
E2E tests for the Absorption Spectra & Pigments page: example data, Groups tab (explicit groups),
Deconvolution step (batch fit, refit all, adjust one sample), Spectra tab (derivatives, difference
spectra, normalised headroom), Validate tab, publication figure download, extract modes.
"""

import csv
import io
import math
import os
import statistics
import sys
from pathlib import Path

import openpyxl
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from xlsx_checks import ND, check_workbook  # noqa: E402

pytestmark = pytest.mark.absorption


@pytest.fixture
def abs_page(page):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.goto("/absorption", wait_until="domcontentloaded", timeout=60000)
    page.wait_for_function("typeof Chart !== 'undefined' && typeof ABS !== 'undefined'", timeout=30000)
    page.errors = errors
    return page


# the full three-phase example dataset (moved to the calibration data and renamed, 2026-12-25)
CAL_DIR = Path(__file__).resolve().parents[2] / "website" / "cyanospectra" / "data" / "calibration"
FULL_EXAMPLE = {"whole": "synechocystis_whole_cells_3_phases.xlsx", "chl_car": "synechocystis_methanol_extracts_3_phases.xlsx",
                "pbs": "synechocystis_pbs_extracts_3_phases.xlsx"}


def load_example(page, mode="whole"):
    """The full example dataset (33 cultures, three growth phases) through the file input. Since 2026-12-25 the
    "Try with example data" button loads only the exponential-phase subset (test_example_button_loads_...);
    the tests below keep checking the full dataset (groups, phases, flagged spectra)."""
    page.select_option("#abs-mode-select", mode)  # step 3 is a dropdown since the 2026-12-23 UI audit
    page.set_input_files("#abs-files", str(CAL_DIR / FULL_EXAMPLE[mode]))
    page.locator("#abs-analyze").click()
    page.wait_for_function(f"ABS._state.results['{mode}'] !== undefined", timeout=60000)


def fit_all(page):
    """Deconvolution is its own step (since 2026-12-23): upload only reads the spectra."""
    page.evaluate("ABS.fitAll()")
    page.wait_for_function("ABS._state.results.whole.fitted === true && !ABS._state.busy", timeout=120000)


def auto_groups(page):
    open_tab(page, "tab-groups")
    page.locator("#abs-g-auto").click()
    page.wait_for_function("Object.values(ABS._state.groups[ABS._state.mode]).some(Boolean)", timeout=5000)


def open_tab(page, pane):
    page.locator(f"a.nav-link[href='#{pane}']").click()
    page.wait_for_selector(f"#{pane}.active", timeout=5000)


def wait_view(page):
    page.wait_for_function("ABS._state.view[ABS._state.mode] !== undefined", timeout=30000)


def no_errors(page):
    real = [e for e in page.errors if "favicon" not in e and "net::ERR" not in e]
    assert not real, real


def test_spectra_tab_derivative_and_difference(abs_page):
    page = abs_page
    load_example(page)
    auto_groups(page)
    open_tab(page, "tab-spectra")
    wait_view(page)
    n_groups = page.evaluate("Object.keys(ABS._state.view.whole.curves).length")
    assert n_groups == 12  # group means once groups are assigned (4 conditions x 3 phases)

    page.evaluate("delete ABS._state.view.whole")
    page.select_option("#abs-v-deriv", "2")
    wait_view(page)
    assert page.evaluate("ABS._state.view.whole.y_label").startswith("d\u00b2A")
    assert page.locator("#abs-v-win-wrap").is_visible()

    page.evaluate("delete ABS._state.view.whole")
    page.select_option("#abs-v-deriv", "0")
    page.select_option("#abs-v-norm", "chl_peak")
    page.select_option("#abs-v-ref", "LL _1")
    wait_view(page)
    view = page.evaluate("ABS._state.view.whole")
    assert view["reference"] == "LL _1"
    assert "LL _1" not in view["curves"] and len(view["curves"]) == 11
    assert view["y_label"].startswith("\u0394")
    no_errors(page)


def test_figure_downloads(abs_page):
    page = abs_page
    load_example(page)
    fit_all(page)
    open_tab(page, "tab-fit")
    with page.expect_download() as dl:
        page.locator("#tab-fit .abs-fig[data-fmt='png']").click()
    path = dl.value.path()
    with open(path, "rb") as f:
        assert f.read(8) == b"\x89PNG\r\n\x1a\n"
    open_tab(page, "tab-pigments")
    with page.expect_download() as dl:
        page.locator("#tab-pigments .abs-fig[data-fmt='svg']").click()
    with open(dl.value.path(), "rb") as f:
        assert b"<svg" in f.read(400)
    open_tab(page, "tab-spectra")
    wait_view(page)
    with page.expect_download() as dl:
        page.locator("#tab-spectra .abs-fig[data-fmt='png']").click()
    assert dl.value.suggested_filename.endswith(".png")
    no_errors(page)


def test_extract_mode_spectra_and_hidden_whole_tabs(abs_page):
    page = abs_page
    load_example(page, "chl_car")
    assert page.locator("#abs-interp-link").count() == 0  # Interpretation tab removed
    assert not page.locator("a[href='#tab-fit']").is_visible()
    open_tab(page, "tab-spectra")
    wait_view(page)
    assert page.evaluate("Object.keys(ABS._state.view.chl_car.curves).length") > 0
    no_errors(page)


# ---------------------------------------------------------------- Excel export (shared builder)
WIDE = ("Spectra", "Group_spectra")
SUMMARY = ("Group_summary", "Group_long")


def download_xlsx(page):
    open_tab(page, "tab-export")
    with page.expect_download(timeout=120000) as dl:
        page.locator("#abs-dl-xlsx").click()
    wb = openpyxl.load_workbook(io.BytesIO(Path(dl.value.path()).read_bytes()))
    return dl.value.suggested_filename, wb


def table(ws):
    rows = list(ws.iter_rows(values_only=True))
    return [dict(zip(rows[0], r)) for r in rows[1:]]


def test_whole_cell_xlsx_follows_export_standard(abs_page):
    page = abs_page
    load_example(page)
    auto_groups(page)
    fit_all(page)
    name, wb = download_xlsx(page)
    assert name.startswith("absorption_whole_synechocystis_whole_cells_3_phases_") and name.endswith(".xlsx")
    problems = check_workbook(wb, level="strict", wide_sheets=WIDE, summary_sheets=SUMMARY)
    assert not problems, "\n".join(problems)
    assert wb.sheetnames[:3] == ["Info", "Results", "Results_long"]
    assert wb.sheetnames[-1] == "Methods"
    for s in ("Fit_curves_long", "Spectra_long", "Spectra", "Group_spectra", "Group_summary", "Group_long", "QC"):
        assert s in wb.sheetnames
    res = page.evaluate("ABS._state.results.whole")
    rows = table(wb["Results"])
    assert len(rows) == 33 * len(res["methods"])
    # values equal the API JSON
    hdr = "Car/Chl (µg µg⁻¹)"
    for r in rows:
        if r["Method"] == "NNLS":
            assert r[hdr] == pytest.approx(res["samples"][r["Sample"]]["nnls"]["ratios"]["Car/Chl"], rel=1e-9)
    # group statistics (builder) equal an independent recomputation (sample SD, n-1)
    by_group = {}
    for r in rows:
        if r["Method"] == "NNLS" and isinstance(r[hdr], (int, float)):
            by_group.setdefault(r["Group"], []).append(r[hdr])
    summ = {r["Group"]: r for r in table(wb["Group_summary"]) if r["Method"] == "NNLS"}
    for g, xs in by_group.items():
        assert summ[g]["Car/Chl mean (µg µg⁻¹)"] == pytest.approx(statistics.fmean(xs), rel=1e-9)
        sd = statistics.stdev(xs) if len(xs) > 1 else 0.0
        assert summ[g]["Car/Chl SD (µg µg⁻¹)"] == pytest.approx(sd, rel=1e-9, abs=1e-12)
    # plot-ready group spectra: one row per wavelength, a mean and an SD column per group
    gs = table(wb["Group_spectra"])
    assert len(gs) == len(page.evaluate("ABS._state.spectra.whole.wavelength"))
    assert sum(1 for h in gs[0] if h and " mean" in h) == 12
    info = {r["Key"]: r["Value"] for r in table(wb["Info"])}
    assert info["Reference library"].startswith("synechocystis") and info["Ratio basis"] == "mass"
    no_errors(page)


def test_pbs_extract_xlsx(abs_page):
    page = abs_page
    load_example(page, "pbs")
    _, wb = download_xlsx(page)
    problems = check_workbook(wb, level="strict", wide_sheets=WIDE, summary_sheets=SUMMARY)
    assert not problems, "\n".join(problems)
    rows = table(wb["Results"])
    res = page.evaluate("ABS._state.results.pbs")
    assert len(rows) == len(res["samples"])
    for r in rows:
        exp = res["samples"][r["Sample"]]["culture"]["PC"]
        got = r["Phycocyanin (µg mL⁻¹ culture)"]
        if exp is None or (isinstance(exp, float) and math.isnan(exp)):
            assert got == ND
        else:
            assert got == pytest.approx(exp, rel=1e-9)
    assert "Fit_curves_long" not in wb.sheetnames
    no_errors(page)


# ---------------------------------------------------------------- upload card + settings bar (UI audit 2026-12-23)
EX_DIR = CAL_DIR   # full three-phase files (were in static/files/examples/absorption until 2026-12-25)


def test_upload_auto_detects_measurement_type(abs_page):
    page = abs_page
    assert page.locator("#abs-mode-select").input_value() == "auto"
    page.set_input_files("#abs-files", str(EX_DIR / "synechocystis_pbs_extracts_3_phases.xlsx"))
    page.locator("#abs-analyze").click()
    page.wait_for_function("ABS._state.results.pbs !== undefined", timeout=60000)
    assert page.locator("#abs-mode-bar").input_value() == "pbs"
    assert "detected automatically" in page.locator("#abs-summary").text_content()
    # whole-cell controls are hidden for extracts; the extract turbidity control is shown in Fit settings
    assert not page.locator("#abs-method-btns").is_visible()
    page.locator("#abs-fit-toggle").click()
    page.wait_for_selector("#abs-turbidity", state="visible", timeout=5000)
    assert not page.locator("#abs-baseline").is_visible()
    no_errors(page)


def test_mismatch_banner_reanalyses(abs_page):
    page = abs_page
    page.select_option("#abs-mode-select", "pbs")
    page.set_input_files("#abs-files", str(EX_DIR / "synechocystis_methanol_extracts_3_phases.xlsx"))
    page.locator("#abs-analyze").click()
    page.wait_for_function("ABS._state.results.pbs !== undefined", timeout=60000)
    page.wait_for_selector("#abs-mismatch-btn", state="visible", timeout=5000)
    page.locator("#abs-mismatch-btn").click()
    page.wait_for_function("ABS._state.results.chl_car !== undefined && ABS._state.mode === 'chl_car'", timeout=60000)
    assert page.evaluate("ABS._state.results.pbs === undefined")
    assert not page.locator("#abs-mismatch").is_visible()
    no_errors(page)


def test_deconvolution_settings_method_and_fit_range(abs_page):
    page = abs_page
    load_example(page)
    open_tab(page, "tab-fit")
    assert page.locator("#abs-fit-empty").is_visible()  # nothing is fitted on upload
    btn = page.locator("#abs-method-btns button[data-method='nnls']")
    assert btn.is_visible()
    btn.click()
    assert not page.locator("#abs-freedom").is_visible()  # Gaussian-only control
    page.locator("#abs-fit-all").click()
    page.wait_for_function("ABS._state.results.whole.fitted && ABS._state.results.whole.settings.method === 'nnls'"
                           " && !ABS._state.busy", timeout=120000)
    lo, hi = page.locator("#abs-range-lo").bounding_box(), page.locator("#abs-range-hi").bounding_box()
    assert abs(lo["y"] - hi["y"]) < 1 and abs(lo["height"] - hi["height"]) < 1, (lo, hi)  # one aligned row
    assert hi["x"] > lo["x"] + lo["width"]
    no_errors(page)


def test_paste_format_and_volume_apply_to_all(abs_page):
    page = abs_page
    page.select_option("#abs-format", "paste")
    assert page.locator("#abs-paste").is_visible() and not page.locator("#abs-drop").is_visible()
    page.select_option("#abs-format", "table")
    load_example(page, "chl_car")
    first = page.locator("#abs-sample-table tr[data-name] .abs-ss[data-k='culture_ml']").first
    page.locator(".abs-ss-all[data-k='culture_ml']").fill("2")
    page.locator(".abs-ss-all[data-k='culture_ml']").dispatch_event("change")
    assert first.input_value() == "2"
    assert all(v.get("culture_ml") == 2 for v in page.evaluate("Object.values(ABS._state.sampleSettings.chl_car)"))
    no_errors(page)


# ---------------------------------------------------------------- audit 2026-12-23: groups, deconvolution step, validate
def test_groups_are_explicit(abs_page):
    page = abs_page
    load_example(page)
    assert page.evaluate("Object.values(ABS._state.groups.whole).filter(Boolean).length") == 0  # no automatic grouping
    open_tab(page, "tab-spectra")
    wait_view(page)
    assert page.locator("#abs-v-display option[value='mean']").is_disabled()  # group means need groups
    assert page.locator("#abs-v-display").input_value() == "individual"
    open_tab(page, "tab-groups")
    rows = page.locator("#abs-g-table tbody tr")
    assert rows.count() == 33
    rows.nth(0).locator(".abs-g-check").check()
    rows.nth(1).locator(".abs-g-check").check()
    page.fill("#abs-g-name", "My group")
    page.locator("#abs-g-assign").click()
    assert sorted(set(page.evaluate("Object.values(ABS._state.groups.whole)"))) == ["My group"]
    assert "My group (n = 2)" in page.locator("#abs-g-summary").text_content()
    page.locator("#abs-g-auto").click()
    assert len(set(page.evaluate("Object.values(ABS._state.groups.whole)"))) == 12
    page.locator("#abs-g-clear").click()
    assert page.evaluate("Object.values(ABS._state.groups.whole).filter(Boolean).length") == 0
    no_errors(page)


def test_batch_fit_refit_all_and_adjust(abs_page):
    page = abs_page
    load_example(page)
    open_tab(page, "tab-pigments")
    assert page.locator("#abs-p-empty").is_visible()  # pigments wait for the deconvolution
    open_tab(page, "tab-fit")
    # since 2026-12-24 the default is the reference-spectra fit; constraints and the band editor belong to
    # (free) Gaussian bands, so choose that model first
    page.locator("#abs-method-btns button[data-method='gaussian']").click()
    page.select_option("#abs-band-mode", "free")
    page.locator("#abs-fit-all").click()
    page.wait_for_function("ABS._state.results.whole.fitted && !ABS._state.busy", timeout=120000)
    assert page.locator(".abs-thumb").count() == 33
    assert page.locator("#abs-fit-table-all tbody tr").count() == 33
    assert "Done: 33 fitted" in page.locator("#abs-fit-progress").text_content()
    # change the batch constraints: results are marked stale until "Refit all"
    page.select_option("#abs-freedom", "2")
    assert "Refit all samples" in page.locator("#abs-fit-flagged").text_content()
    page.locator("#abs-fit-all").click()
    page.wait_for_function("!ABS._state.fitStale && !ABS._state.busy && ABS._state.results.whole.settings.freedom === 2",
                           timeout=120000)
    # adjust one sample: lock the Chl centre and refit only that sample
    name = page.locator(".abs-thumb").nth(3).get_attribute("data-name")
    page.locator(".abs-thumb").nth(3).click()
    assert page.locator("#abs-fit-sample").input_value() == name
    page.locator("#abs-adj-bands .abs-band").first.locator("button.lk").first.click()
    page.locator("#abs-adj-refit").click()
    page.wait_for_function("!ABS._state.busy", timeout=60000)
    assert page.evaluate(f"ABS._state.adjBands[{name!r}][0].lock_centre") is True
    row = page.locator(f"#abs-fit-table-all tr[data-name={name!r}]")
    assert "adjusted" in row.text_content()
    open_tab(page, "tab-pigments")
    assert not page.locator("#abs-p-empty").is_visible()
    no_errors(page)


def test_normalised_spectra_have_headroom(abs_page):
    page = abs_page
    load_example(page)
    page.locator("label[for='abs-raw-norm']").click()  # Data & QC "Normalise to maximum"
    page.wait_for_timeout(300)
    raw = page.evaluate("[ABS._state.charts.raw.scales.y.max, ABS._state.charts.raw.scales.x.min,"
                        " ABS._state.charts.raw.scales.x.max]")
    wl = page.evaluate("ABS._state.spectra.whole.wavelength")
    assert raw[0] >= 1.2  # room above the maximum (= 1)
    assert raw[1:] == [wl[0], wl[-1]]  # x axis on the data, not rounded out to the next tick
    open_tab(page, "tab-spectra")
    wait_view(page)
    page.evaluate("delete ABS._state.view.whole")
    page.select_option("#abs-v-norm", "max")
    wait_view(page)
    page.wait_for_timeout(300)
    assert page.evaluate("ABS._state.view.whole.view.normalise") == "max"
    assert page.evaluate("ABS._state.charts.view.scales.y.max") >= 1.2
    no_errors(page)


def test_validate_tab_loads_extracts_next_to_whole_cells(abs_page):
    page = abs_page
    load_example(page)
    open_tab(page, "tab-validate")
    assert "not loaded" in page.locator("#abs-val-st-chl_car").text_content()
    page.set_input_files(".abs-val-file[data-mode='chl_car']", str(EX_DIR / "synechocystis_methanol_extracts_3_phases.xlsx"))
    page.wait_for_function("ABS._state.results.chl_car !== undefined && !ABS._state.busy", timeout=60000)
    assert page.evaluate("ABS._state.mode") == "whole"  # the shown dataset does not change
    assert "samples loaded" in page.locator("#abs-val-st-chl_car").text_content()
    assert "deconvolution not run" in page.locator("#abs-val-st-whole").text_content()
    no_errors(page)


def test_format_tiles_have_no_border(abs_page):
    page = abs_page
    assert page.locator(".abs-tile.selected").count() == 1  # Excel / CSV / TXT table is preselected
    styles = page.evaluate("[...document.querySelectorAll('.abs-tile, .abs-tile img, .abs-tile-ph')].map(e => {"
                           " const c = getComputedStyle(e); return [c.outlineStyle, c.borderTopStyle, c.boxShadow]; })")
    assert all(s == ["none", "none", "none"] for s in styles), styles


def test_spectra_are_multicoloured_like_other_tools(abs_page):
    """Regression: without groups, 33 single samples fell back to neutral grey (2026-12-23).
    Colours follow the OJIP / light-curve scheme: a hue per sample, a hue family per group."""
    page = abs_page
    load_example(page)
    page.wait_for_timeout(300)
    colours = page.evaluate("ABS._state.charts.raw.data.datasets.map(d => d.borderColor)")
    assert len(colours) == 33 and len(set(colours)) == 33  # every sample its own colour
    assert all(c.startswith("#") and len(c) == 7 for c in colours)  # hex: the figure endpoint needs #rrggbb
    assert page.evaluate("ABS._state.charts.raw.scales.y.min") == 0  # grace must not push the axis below 0
    # groups: members of a group share one hue in different shades; 12 groups -> 12 base colours
    auto_groups(page)
    open_tab(page, "tab-data")
    page.wait_for_timeout(300)
    ds = page.evaluate("ABS._state.charts.raw.data.datasets.map(d => [d.label, d.borderColor])")
    grp = page.evaluate("ABS._state.groups.whole")
    members = [c for n, c in ds if grp.get(n) == "LL _1"]
    assert len(members) == 3 and len(set(members)) == 3
    # colour scheme selector, remembered in localStorage
    before = dict(ds)
    page.select_option("#abs-colours", "colorblind")
    page.wait_for_timeout(300)
    assert page.evaluate("localStorage.getItem('abs_colours')") == "colorblind"
    after = dict(page.evaluate("ABS._state.charts.raw.data.datasets.map(d => [d.label, d.borderColor])"))
    assert after != before
    # a group's middle replicate keeps the palette colour itself (shades go darker / lighter around it)
    mid = sorted(n for n in after if grp.get(n) == "HH _1")[1]
    assert after[mid].lower() in ("#0072b2", "#e69f00", "#009e73", "#cc79a7", "#56b4e9", "#d55e00", "#f0e442", "#000000")
    no_errors(page)


# ---------------------------------------------------------------- features ported from OJIP / light curves / 77 K (2026-12-23)
def test_side_legend_toggles_samples_and_survives_redraw(abs_page):
    page = abs_page
    load_example(page)
    rows = page.locator("#abs-raw-chart-legend .abs-ll-row")
    assert rows.count() == 33
    rows.first.click()
    assert page.evaluate("ABS._state.charts.raw.getDatasetMeta(0).hidden") is True
    page.select_option("#abs-colours", "paired")  # redraw keeps the hidden sample hidden
    page.wait_for_timeout(200)
    assert page.evaluate("ABS._state.charts.raw.getDatasetMeta(0).hidden") is True
    page.locator("#abs-raw-chart-legend [data-all='1']").click()
    assert page.evaluate("ABS._state.charts.raw.getDatasetMeta(0).hidden") is False
    no_errors(page)


def test_display_mode_means_with_replicates(abs_page):
    page = abs_page
    load_example(page)
    open_tab(page, "tab-spectra")
    wait_view(page)
    assert page.locator("#abs-v-display option[value='mean']").is_disabled()  # no groups yet
    assert page.evaluate("Object.keys(ABS._state.view.whole.curves).length") == 33
    auto_groups(page)
    open_tab(page, "tab-spectra")
    page.evaluate("delete ABS._state.view.whole")
    page.select_option("#abs-v-display", "both")
    page.wait_for_function("ABS._state.view.whole && ABS._state.view.whole.replicates", timeout=30000)
    page.wait_for_timeout(300)
    assert page.evaluate("ABS._state.charts.view.data.datasets.filter(d => d._rep).length") == 33
    assert page.locator("#abs-v-chart-legend .abs-ll-row").count() == 12  # replicates toggle with their group
    with page.expect_download() as dl:
        page.locator("#tab-spectra .abs-fig[data-fmt='svg']").click()
    assert b"<svg" in Path(dl.value.path()).read_bytes()[:400]
    no_errors(page)


def test_figure_style_modal_drives_png(abs_page):
    import struct
    page = abs_page
    load_example(page)
    open_tab(page, "tab-spectra")
    wait_view(page)
    page.locator("#tab-spectra .abs-figstyle-btn").click()
    page.wait_for_selector("#abs-figstyle-modal.show", timeout=5000)
    page.select_option("#abs-fs-width", "85")
    page.select_option("#abs-fs-dpi", "600")
    assert page.evaluate("JSON.parse(localStorage.getItem('abs_fig_style')).dpi") == 600
    assert page.locator("#tab-spectra .abs-fig-custom").is_visible()
    page.locator("#abs-figstyle-modal [data-dismiss='modal'].btn-primary").click()
    page.wait_for_selector("#abs-figstyle-modal", state="hidden", timeout=5000)
    with page.expect_download() as dl:
        page.locator("#tab-spectra .abs-fig[data-fmt='png']").click()
    w, _ = struct.unpack(">II", Path(dl.value.path()).read_bytes()[16:24])
    assert 0.85 * 85 / 25.4 * 600 < w <= 1.02 * 85 / 25.4 * 600, w
    page.locator("#tab-spectra .abs-figstyle-btn").click()
    page.wait_for_selector("#abs-figstyle-modal.show", timeout=5000)
    page.locator("#abs-fs-reset").click()
    assert page.evaluate("localStorage.getItem('abs_fig_style')") is None
    assert not page.locator("#tab-spectra .abs-fig-custom").is_visible()
    no_errors(page)


def test_methods_text_and_copy_table(abs_page):
    page = abs_page
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    load_example(page)
    fit_all(page)
    open_tab(page, "tab-export")
    page.locator("#abs-methods-btn").click()
    page.wait_for_selector("#abs-methods-modal.show", timeout=5000)
    text = page.locator("#abs-methods-text").input_value()
    assert "Gaussian bands" in text and "400 and 750 nm" in text            # default fit range since 2026-12-25
    page.locator("#abs-methods-copy").click()
    assert "Copied!" in page.locator("#abs-methods-copy").text_content()
    page.keyboard.press("Escape")
    page.wait_for_selector("#abs-methods-modal", state="hidden", timeout=5000)
    open_tab(page, "tab-pigments")
    page.locator(".abs-copy[data-table='abs-result-table']").click()
    tsv = page.evaluate("navigator.clipboard.readText()")
    lines = tsv.splitlines()
    assert len(lines) == 34 and lines[0].split("\t")[:2] == ["Group", "Sample"]
    no_errors(page)


def test_groups_tab_shows_group_results(abs_page):
    """After assigning groups, the Groups tab shows group spectra, parameter charts and statistics (OJIP pattern)."""
    page = abs_page
    load_example(page)
    open_tab(page, "tab-groups")
    assert page.locator("#abs-g-results-empty").is_visible() and not page.locator("#abs-g-results").is_visible()
    page.locator("#abs-g-auto").click()
    page.wait_for_function("ABS._state.charts.gspec !== undefined", timeout=30000)
    assert page.locator("#abs-g-results").is_visible()
    assert page.locator("#abs-g-spec-chart-legend .abs-ll-row").count() == 12
    assert page.evaluate("ABS._state.charts.gspec.data.datasets.filter(d => d._rep).length") == 33  # replicates shown
    assert page.locator("#abs-g-params-empty").is_visible()  # whole cells: pigments need the deconvolution
    page.locator("#abs-g-norm-btns [data-norm='max']").click()
    page.wait_for_function("ABS._state.gview.whole && ABS._state.gview.whole.j.view.normalise === 'max'", timeout=30000)
    page.wait_for_timeout(300)
    assert page.evaluate("ABS._state.charts.gspec.scales.y.max") >= 1.2
    fit_all(page)
    open_tab(page, "tab-groups")
    page.wait_for_timeout(300)
    assert not page.locator("#abs-g-params-empty").is_visible()
    assert page.locator("#abs-g-params canvas").count() >= 8  # pigments + ratios
    rows = page.locator("#abs-g-stats-table tbody tr")
    assert rows.count() == 12
    # the table uses the same statistics as the Pigments tab (groupStats, n - 1)
    assert page.locator("#abs-g-stats-table").inner_text().split("\n")[1:] and page.locator("#abs-group-table tbody tr").count() == 12
    with page.expect_download() as dl:
        page.locator("#abs-g-params .abs-fig[data-fmt='png']").first.click()
    assert Path(dl.value.path()).read_bytes()[:4] == b"\x89PNG"
    with page.expect_download() as dl:
        page.locator("#tab-groups .abs-fig[data-fig='gspectra'][data-fmt='svg']").click()
    assert b"<svg" in Path(dl.value.path()).read_bytes()[:400]
    no_errors(page)


# ---------------------------------------------------------------- 2026-12-24: reference spectra default, pigmentation, stop
def test_reference_spectra_are_the_default_and_shown_with_sources(abs_page):
    page = abs_page
    load_example(page)
    open_tab(page, "tab-fit")
    assert page.locator("#abs-method-btns button[data-method='nnls']").get_attribute("aria-pressed") == "true"
    # pigmentation is a select since 2026-12-24 (was a button row #abs-pigm-btns); options name the pigments
    assert page.locator("#abs-pigmentation").input_value() == "pbs"
    assert page.locator("#abs-pigmentation option[value='pbs']").text_content() == "Cyanobacteria (Chl a, Car, PC, APC)"
    assert not page.locator("#abs-freedom").is_visible()           # Gaussian-only control
    assert page.locator("#abs-ref-panel").is_visible()             # shown before the first fit
    rows = page.locator("#abs-ref-table tbody tr")
    assert rows.count() == 4                                       # Chl a, Car, PC, APC (no PE for cyanobacteria)
    txt = page.locator("#abs-ref-table").text_content()
    assert "calibrated" in txt and "Bennett" in txt and "Zavrel" in txt
    assert page.locator("#abs-ref-table a[href^='https://doi.org/']").count() >= 3
    fit_all(page)
    res = page.evaluate("ABS._state.results.whole")
    assert res["default_method"] == "nnls" and res["methods"] == ["nnls", "gaussian"]
    assert res["pigments_model"] == ["Chl", "Car", "PC", "APC"]
    s = res["samples"]["LL 1_1"]
    assert set(s["nnls"]["components"]) == {"Chl", "Car", "PC", "APC"}
    assert set(s["gaussian"]["shape_params"]) == {"Chl", "Car", "PC", "APC"}  # Gaussian = pigment shapes
    open_tab(page, "tab-pigments")
    note = page.locator("#abs-source-note").text_content()
    assert "deconvolution" in note and "reference spectra" in note
    opts = page.locator("#abs-param option").all_text_contents()
    assert any(o.startswith("PC/Chl") for o in opts) and not any("Chl a/b" in o for o in opts)
    no_errors(page)


def test_pigmentation_green_uses_chl_b_and_the_green_library(abs_page):
    page = abs_page
    load_example(page)
    open_tab(page, "tab-fit")
    page.select_option("#abs-pigmentation", "green")
    assert page.locator("#abs-library").input_value() == "green"
    assert page.locator("#abs-library option[value='synechocystis']").is_disabled()
    page.wait_for_function("document.querySelectorAll('#abs-ref-table tbody tr').length === 3", timeout=10000)
    assert "Chl b" in page.locator("#abs-ref-table").text_content()
    assert "approximate" in page.locator("#abs-ref-table").text_content()
    fit_all(page)
    res = page.evaluate("ABS._state.results.whole")
    assert res["pigments_model"] == ["Chl", "Chlb", "Car"] and res["library"]["name"] == "green"
    assert res["ratio_keys"] == ["Chl a/b", "Car/Chl"]
    open_tab(page, "tab-pigments")
    opts = page.locator("#abs-param option").all_text_contents()
    assert any(o.startswith("Chl b") for o in opts) and not any(o.startswith("Phycocyanin") for o in opts)
    # back to cyanobacteria with phycoerythrin: the PE spectrum joins the model
    open_tab(page, "tab-fit")
    page.select_option("#abs-pigmentation", "pbs_pe")
    assert page.locator("#abs-library").input_value() == "synechocystis"
    fit_all(page)
    assert page.evaluate("ABS._state.results.whole.pigments_model") == ["Chl", "Car", "PE", "PC", "APC"]
    no_errors(page)


def test_stop_keeps_the_samples_already_fitted(abs_page):
    page = abs_page
    load_example(page)
    open_tab(page, "tab-fit")
    # the first fit request answers at once, later ones are held back so that Stop lands mid-batch
    page.evaluate("""() => { const f = window.fetch; let n = 0;
      window.fetch = (u, o) => {
        if (!String(u).includes('absorption_analyze') || !(o && String(o.body).includes('"fit":true')) || n++ === 0) return f(u, o);
        return new Promise((res, rej) => { const t = setTimeout(() => f(u, o).then(res, rej), 4000);
          if (o.signal) o.signal.addEventListener('abort', () => { clearTimeout(t); rej(new DOMException('aborted', 'AbortError')); }); });
      }; }""")
    page.locator("#abs-fit-all").click()
    page.wait_for_function("/^[1-9]\\d* \\/ 33/.test(document.getElementById('abs-fit-all').textContent.trim())", timeout=60000)
    assert page.locator("#abs-fit-stop").is_visible()
    page.locator("#abs-fit-stop").click()
    page.wait_for_function("!ABS._state.busy", timeout=30000)
    prog = page.locator("#abs-fit-progress").text_content()
    assert prog.startswith("Stopped:") and "of 33" in prog
    fitted = page.evaluate("Object.values(ABS._state.results.whole.samples).filter(s => s.nnls).length")
    not_fitted = page.evaluate("ABS._state.notFitted.size")
    assert 0 < fitted < 33 and fitted + not_fitted == 33
    assert not page.locator("#abs-fit-stop").is_visible()
    assert page.locator(".abs-thumb .badge-secondary").count() == not_fitted   # "not fitted"
    assert "not fitted" in page.locator("#abs-fit-flagged").text_content()
    no_errors(page)


def test_validate_filters_and_generic_band_warning(abs_page):
    page = abs_page
    load_example(page)
    open_tab(page, "tab-validate")
    # the full extract files (three phases); the "example" button loads the exponential phase only (2026-12-25)
    for m in ("chl_car", "pbs"):
        page.set_input_files(f".abs-val-file[data-mode='{m}']", str(EX_DIR / FULL_EXAMPLE[m]))
        page.wait_for_function(f"ABS._state.results.{m} !== undefined && !ABS._state.busy", timeout=60000)
    fit_all(page)
    page.locator("#abs-val-run").click()
    page.wait_for_function("ABS._state.lastVal && !ABS._state.busy", timeout=180000)
    assert page.locator(".abs-val-sfx").count() == 3                      # _1, _2, _3
    excluded = page.locator("#abs-val-excluded").text_content()
    # defaults: flagged whole-cell spectra and saturated extracts (all _3 methanol extracts) are left out
    assert "HH 3_2 (flagged spectrum)" in excluded and "LL 1_3 (saturated extract)" in excluded
    n_default = page.evaluate("ABS._state.lastVal[0].pairs['Car/Chl'].rows.length")
    page.locator("label[for='abs-val-sat']").click()                       # include saturated extracts
    page.wait_for_function(f"ABS._state.lastVal[0].pairs['Car/Chl'].rows.length > {n_default}", timeout=30000)
    n_all = page.evaluate("ABS._state.lastVal[0].pairs['Car/Chl'].rows.length")
    page.locator("label[for='abs-val-sfx-_3']").click()                    # leave out the _3 samples
    page.wait_for_function(f"ABS._state.lastVal[0].pairs['Car/Chl'].rows.length < {n_all}", timeout=30000)
    rows = page.evaluate("ABS._state.lastVal[0].pairs['Car/Chl'].rows.map(r => r.sample)")
    assert rows and not any(r.endswith("_3") for r in rows)
    assert "Generic bands" not in page.locator("#abs-val-warn").text_content()
    no_errors(page)


def test_fit_plot_from_400_nm_components_not_stacked(abs_page):
    """2026-12-24: plots start at 400 nm (fit on 450-750, 400-450 shaded "not fitted"); reference spectra
    normalised by default; each pigment in the detail plot is drawn from the scattering baseline (not
    stacked), so its coloured shape is the pigment's own scaled spectrum."""
    page = abs_page
    load_example(page)
    open_tab(page, "tab-fit")
    assert page.locator("#abs-ref-norm").is_checked()
    fit_all(page)
    page.wait_for_function("Chart.getChart('abs-fit-chart') !== undefined", timeout=10000)
    chk = page.evaluate("""() => {
      const ch = Chart.getChart('abs-fit-chart'); const ds = ch.data.datasets;
      const res = ABS._state.results.whole; const r = res.samples[document.getElementById('abs-fit-sample').value].nnls;
      const bi = ds.findIndex(d => d.label === 'Scattering baseline');
      const comps = ds.filter(d => d._lower);
      let maxDiff = 0;
      comps.forEach(d => { const pig = Object.keys(r.components).find(k => d.label.startsWith(
          {Chl: 'Chl a', Car: 'Carotenoids', PC: 'Phycocyanin', APC: 'Allophycocyanin', PE: 'Phycoerythrin'}[k] || k));
        d.data.forEach((p, i) => { maxDiff = Math.max(maxDiff, Math.abs(p.y - r.baseline[i] - r.components[pig][i])); }); });
      return { n: comps.length, fills: comps.map(d => d.fill), bi, maxDiff,
               xmin: ch.scales.x.min, refXmin: Chart.getChart('abs-ref-chart').scales.x.min,
               residXmin: Chart.getChart('abs-resid-chart').scales.x.min, fitRange: res.fit_range };
    }""")
    assert chk["n"] == 4 and all(f == chk["bi"] for f in chk["fills"])   # every pigment fills to the baseline
    assert chk["maxDiff"] < 1e-12                                            # height above baseline = its own component
    assert chk["xmin"] == 400 and chk["residXmin"] == 400 and chk["refXmin"] == 400
    assert chk["fitRange"] == [400, 750]                                     # default 400-750 since 2026-12-25
    assert page.locator("#abs-fit-stats").text_content().startswith("fit 400\u2013750 nm")
    no_errors(page)


def test_algal_pigmentation_uses_its_library_and_shows_the_hplc_check(abs_page):
    """2026-12-24: algal groups (Chl c algae, red algae, cryptophytes, Chl d / f cyanobacteria) with their
    approximate libraries; next to the select, the agreement with HPLC on cultures of the group."""
    page = abs_page
    load_example(page)
    open_tab(page, "tab-fit")
    page.select_option("#abs-pigmentation", "diatom")
    assert page.locator("#abs-library").input_value() == "chromista"
    assert page.locator("#abs-library option[value='synechocystis']").is_disabled()
    # cyanobacteria also show 4 rows: wait for the new library's table, not only the row count
    page.wait_for_function("document.querySelectorAll('#abs-ref-table tbody tr').length === 4 && "
                           "document.getElementById('abs-ref-table').textContent.includes('Fucoxanthin')", timeout=10000)
    txt = page.locator("#abs-ref-table").text_content()
    assert "Fucoxanthin" in txt and "Chl c" in txt
    assert page.locator("#abs-ref-table .badge-success").count() == 0      # none claimed as calibrated
    assert page.locator("#abs-ref-table .badge-warning").count() == 4
    assert "package effect" in page.locator("#abs-ref-note").text_content()
    chk = page.locator("#abs-pigm-check").text_content()
    assert "Checked on 3 cultures" in chk and "Fucoxanthin / Chl a agrees" in chk and "Chl c / Chl a not reliable" in chk
    shown = page.evaluate("Array.from(document.querySelectorAll('#abs-band-pigment option')).filter(o => !o.hidden).map(o => o.value)")
    assert shown == ["Chl", "Chlc", "Car", "Fuco"]
    page.select_option("#abs-pigmentation", "dino")
    assert "Peridinin / Chl a agrees" in page.locator("#abs-pigm-check").text_content()
    page.select_option("#abs-pigmentation", "chld")
    assert page.locator("#abs-library").input_value() == "farred"
    assert page.locator("#abs-pigm-check").text_content() == ""
    page.select_option("#abs-pigmentation", "diatom")
    fit_all(page)
    res = page.evaluate("ABS._state.results.whole")
    assert res["library"]["name"] == "chromista" and set(res["pigments_model"]) <= {"Chl", "Chlc", "Car", "Fuco"}
    assert "Fuco/Chl a" in res["ratio_keys"] and "PC/Chl" not in res["ratio_keys"]
    no_errors(page)


def test_organism_leads_the_batch_panel_and_sources_are_compact(abs_page):
    """2026-12-25: the organism choice heads the batch panel with typical organisms (genera in italics) and
    what is approximate; the spectra set sits small in the reference panel; sources show the citations
    with the full text behind "details"."""
    page = abs_page
    load_example(page)
    open_tab(page, "tab-fit")
    first = page.evaluate("document.querySelector('.abs-batch .abs-organism select').id")
    assert first == "abs-pigmentation"
    assert page.locator("#abs-ref-panel #abs-library").count() == 1           # moved out of the batch panel
    assert page.locator(".abs-batch #abs-library").count() == 0
    hint = page.locator("#abs-pigm-hint")
    assert "Synechocystis" in hint.locator("em").first.text_content() and "calibrated spectra" in hint.text_content()
    page.select_option("#abs-pigmentation", "red")
    assert "Porphyridium" in hint.text_content() and "phycoerythrin spectrum approximate" in hint.text_content()
    assert "Not checked" in page.locator("#abs-pigm-check").text_content()
    page.wait_for_function("document.getElementById('abs-ref-table').textContent.includes('Glazer & Hixson 1977')", timeout=10000)
    src = page.locator("#abs-ref-table td.abs-src").first
    assert src.locator("details").count() == 1 and not src.locator("details > div").is_visible()
    src.locator("summary").click()
    assert src.locator("details > div").is_visible()
    no_errors(page)


@pytest.mark.parametrize("mode", ["whole", "chl_car", "pbs"])
def test_example_button_loads_the_exponential_phase(abs_page, mode):
    """2026-12-25: the example buttons load the exponential-phase cultures (replicate_1; HL has two
    replicates), cited to Zavrel et al. 2021 Algal Res 56: 102328. Since the single-workbook change the same
    ten cultures in every method (HH 3_1 left out: partial PBS extract); was 11 / 11 / 10."""
    page = abs_page
    btn = "#abs-example-btn" if mode == "whole" else f"#abs-example-btn-{mode}"
    assert page.locator("#abs-example-link").get_attribute("href").endswith(".xlsx")   # one workbook
    assert "10.1016/j.algal.2021.102328" in page.content()
    page.locator(btn).click()
    page.wait_for_function(f"ABS._state.results['{mode}'] !== undefined", timeout=60000)
    names = page.evaluate(f"Object.keys(ABS._state.results['{mode}'].samples)")
    assert len(names) == 10 and all(x.endswith("_1") for x in names)
    assert {x.split()[0] for x in names} == {"HH", "HL", "LH", "LL"}
    no_errors(page)


def test_each_method_has_its_own_example_button(abs_page):
    """2026-12-25: whole cells, methanol extracts and PBS extracts each have a button; one download link (a
    workbook with a sheet per method, was one zip per method); the button sets step 3; protocols cited."""
    page = abs_page
    from urllib.parse import unquote
    assert page.locator("a.abs-ex-dl").count() == 1
    link = unquote(page.locator("#abs-example-link").get_attribute("href"))
    assert link.endswith("Synechocystis example spectra.xlsx")
    html = page.content()
    assert "10.21769/BioProtoc.1467" in html and "10.3791/58076" in html
    page.locator("#abs-example-btn-pbs").click()
    page.wait_for_function("ABS._state.results.pbs !== undefined", timeout=60000)
    assert page.locator("#abs-mode-select").input_value() == "pbs"
    page.locator("#abs-example-btn-chl_car").click()
    page.wait_for_function("ABS._state.results.chl_car !== undefined", timeout=60000)
    assert page.locator("#abs-mode-select").input_value() == "chl_car"
    # same cultures in both extracts (one workbook, a sheet each)
    assert page.evaluate("Object.keys(ABS._state.results.pbs.samples).sort().join()") == \
        page.evaluate("Object.keys(ABS._state.results.chl_car.samples).sort().join()")
    no_errors(page)


def test_example_description_is_collapsed_and_names_the_workbook(abs_page):
    """2026-12-25: the example-data description is a collapsible (closed by default); it links the single
    workbook and names its sheets; no file name contains 'izrael'."""
    page = abs_page
    assert not page.locator("#abs-example-info").is_visible()
    page.locator("a[href='#abs-example-info']").click()
    page.wait_for_selector("#abs-example-info.show", timeout=5000)
    info = page.locator("#abs-example-info")
    assert "10.1016/j.algal.2021.102328" in info.inner_html()
    hrefs = page.evaluate("Array.from(document.querySelectorAll('#abs-example-info a[download]')).map(a => decodeURIComponent(a.href))")
    assert len(hrefs) == 1 and hrefs[0].endswith("Synechocystis example spectra.xlsx")
    assert not any("izrael" in h.lower() for h in hrefs)
    txt = info.text_content()
    assert "Whole cells, Methanol extracts, PBS extracts" in txt and "HH 3_1" in txt
    no_errors(page)


@pytest.mark.parametrize("mode,doi,formula", [("chl_car", "10.21769/BioProtoc.1467", "Chl a = 12.9447 (A665 − A720)"),
                                              ("pbs", "10.1083/jcb.58.2.419", "PC = (A615 − 0.474 A652) / 5.34")])
def test_extract_results_link_the_paper_and_show_the_equation(abs_page, mode, doi, formula):
    """2026-12-25: Pigments & ratios tab of an extract: the source line links the paper (DOI), the line below
    shows the equations used."""
    page = abs_page
    page.locator(f"#abs-example-btn-{mode}").click()
    page.wait_for_function(f"ABS._state.results['{mode}'] !== undefined", timeout=60000)
    open_tab(page, "tab-pigments")
    note = page.locator("#abs-source-note")
    assert "extract equations" in note.text_content()
    assert note.locator(f"a[href='https://doi.org/{doi}']").count() == 1
    units = page.locator("#abs-units-note").text_content()
    assert units.startswith("Equation: ") and formula in units
    no_errors(page)


def test_organism_box_is_dark_and_method_has_two_options(abs_page):
    """2026-12-25 (developer): the organism choice is a dark box (stands out as the main choice); Method has
    two options (Both removed) and says that the other method is always computed."""
    page = abs_page
    load_example(page)
    open_tab(page, "tab-fit")
    bg = page.evaluate("getComputedStyle(document.querySelector('.abs-organism')).backgroundImage")
    assert "linear-gradient" in bg
    rgb = page.evaluate("getComputedStyle(document.querySelector('.abs-organism-label')).color")
    assert rgb == "rgb(255, 255, 255)"
    assert page.locator("#abs-method-btns button").count() == 2
    assert page.locator("#abs-method-btns button[data-method='both']").count() == 0
    assert "always computed" in page.locator("#abs-method-hint").text_content()
    page.evaluate("ABS._state && document.querySelector('#abs-method-btns button[data-method=\"gaussian\"]').click()")
    assert page.locator("#abs-method").input_value() == "gaussian"
    no_errors(page)


# ---------------------------------------------------------------- Shimadzu UVProbe .spc (2026-12-26)
SPC_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "absorption_spc"


def test_shimadzu_spc_upload(abs_page):
    """.spc files picked under the default format switch it to Shimadzu; samples are named after the files and
    the File cell carries the instrument / measurement time from the file."""
    page = abs_page
    assert page.locator("#abs-format").input_value() == "table"
    assert ".spc" in page.locator("#abs-files").get_attribute("accept")
    names = ["File_220319_115401", "File_220319_115747"]
    page.set_input_files("#abs-files", [str(SPC_DIR / f"{n}.spc") for n in names])
    assert page.locator("#abs-format").input_value() == "shimadzu"
    assert ".spc" in page.locator("#abs-format-hint").inner_text()
    assert page.locator("#abs-files").get_attribute("accept") == ".spc,.txt"
    page.locator("#abs-analyze").click()
    page.wait_for_function("ABS._state.results.whole !== undefined", timeout=60000)
    assert sorted(page.evaluate("Object.keys(ABS._state.spectra.whole.samples)")) == names
    open_tab(page, "tab-data")
    cell = page.locator(f"#abs-sample-table tr[data-name='{names[0]}'] td").nth(2)
    assert "UV-2400PC" in (cell.get_attribute("title") or "")
    no_errors(page)


def test_adjust_panel_refit_and_manual_sliders(abs_page):
    """Adjust panel (2026-12-26): works with the default reference-spectra fit. Part 1 refits one sample with its
    own pigment set; part 2 moves a slider -> server-evaluated preview -> Apply stores a manual fit."""
    page = abs_page
    load_example(page)
    open_tab(page, "tab-fit")
    page.locator("#abs-fit-all").click()
    page.wait_for_function("ABS._state.results.whole.fitted && !ABS._state.busy", timeout=120000)
    name = page.locator(".abs-thumb").nth(2).get_attribute("data-name")
    page.locator(".abs-thumb").nth(2).click()
    assert page.locator("#abs-adjust").is_visible()
    assert page.locator("#abs-adj-freedom-wrap").is_hidden()          # Gaussian-only option
    # part 1: drop APC for this sample and refit it alone
    page.locator("#abs-adj-pigs input.abs-adj-pig[value='APC']").uncheck()
    page.locator("#abs-adj-refit").click()
    page.wait_for_function("!ABS._state.busy", timeout=60000)
    comps = page.evaluate(f"Object.keys(ABS._state.results.whole.samples[{name!r}].nnls.components)")
    assert "APC" not in comps and "PC" in comps
    assert page.evaluate(f"ABS._state.adjSet[{name!r}].pigments.includes('APC')") is False
    # the batch settings are untouched by a one-sample refit
    assert page.evaluate("ABS._state.results.whole.settings.pigments == null")
    row = page.locator(f"#abs-fit-table-all tr[data-name={name!r}]")
    assert "adjusted" in row.text_content()
    # part 2: manual sliders
    page.locator("#abs-man-toggle").click()
    page.wait_for_selector("#abs-man-box.show", timeout=5000)
    r2_fit = page.evaluate(f"ABS._state.results.whole.samples[{name!r}].nnls.fit.r2")
    slider = page.locator("#abs-man-sliders input.abs-man[data-k='amt:PC']")
    slider.evaluate("el => { el.value = String(parseFloat(el.value) * 1.4); el.dispatchEvent(new Event('input', {bubbles: true})); }")
    page.wait_for_function("ABS._state.manPreview && !ABS._state.manReq", timeout=30000)
    assert "PREVIEW" in page.locator("#abs-fit-stats").text_content()
    assert not page.locator("#abs-man-apply").is_disabled()
    page.locator("#abs-man-apply").click()
    page.wait_for_function(f"ABS._state.results.whole.samples[{name!r}].nnls.manual === true && !ABS._state.busy", timeout=30000)
    r2_man = page.evaluate(f"ABS._state.results.whole.samples[{name!r}].nnls.fit.r2")
    assert r2_man < r2_fit
    assert "manual" in row.text_content()
    assert "manual" in page.locator("#abs-adj-state").text_content()
    no_errors(page)


def test_interpretation_section_is_readable(abs_page):
    """How to interpret the results (developer 2026-12-30): parts of the last card of the accordion, and the tables wrap
    instead of being cut off at the right."""
    page = abs_page
    page.locator("[data-target='#cHow']").click()
    page.wait_for_function("document.querySelector('#cHow').classList.contains('show')")
    for part, table in (("int-whole", "abs-int-table"), ("int-extract", "abs-int-ext-table")):      # two collapsible parts
        assert not page.locator("#" + table).is_visible()
        page.locator(f"[data-target='#{part}']").click()
        page.wait_for_function(f"document.querySelector('#{part}').classList.contains('show')")
        ov = page.evaluate(f"(() => {{ const w = document.querySelector('#{table}').parentElement; return [w.clientWidth, w.scrollWidth - w.clientWidth]; }})()")
        assert ov[0] > 300 and ov[1] <= 1, (part, ov)
    assert page.locator("#cHow").evaluate("e => e.classList.contains('show')")      # the card itself stays open
    assert page.locator("#absInfo > .card").last.locator("#cHow").count() == 1
    # compact type for paragraphs, lists and tables alike (developer 2026-12-30)
    px = page.evaluate("['p', 'li', 'td'].map(t => parseFloat(getComputedStyle(document.querySelector('#int-whole ' + t)).fontSize))")
    assert max(px) <= 13 and min(px) >= 11.5, px
    no_errors(page)


def test_manual_handles_on_the_plot(abs_page):
    """Manual adjustment sits right under the fit plot (2026-12-26, developer: plot and sliders must be visible together)
    and the plot carries 77 K-style handles linked to the sliders: peak = amount + position, sides = width."""
    page = abs_page
    load_example(page)
    open_tab(page, "tab-fit")
    page.locator("#abs-method-btns button[data-method='gaussian']").click()
    page.select_option("#abs-band-mode", "shapes")
    page.locator("#abs-fit-all").click()
    page.wait_for_function("ABS._state.results.whole.fitted && !ABS._state.busy", timeout=120000)
    page.locator(".abs-thumb").nth(1).click()
    # layout: the manual box follows the main plot directly (before the residual and the refit panel)
    assert page.evaluate("document.querySelector('#abs-fit-chart').parentElement.nextElementSibling.id") == "abs-man-strip"
    assert page.evaluate("ABS._state.manHandles.length") == 0          # no handles until the box is opened
    page.locator("#abs-man-toggle").click()
    page.wait_for_selector("#abs-man-box.show", timeout=5000)
    page.wait_for_function("ABS._state.manHandles.length > 0", timeout=5000)
    ids = page.evaluate("ABS._state.manHandles.map(h => h.id)")
    assert {"p:PC|apex", "p:PC|side-1", "p:PC|side1", "base|a500"} <= set(ids)
    # plot and sliders fit in one 768 px high screen
    page.set_viewport_size({"width": 1366, "height": 768})
    top = page.evaluate("document.getElementById('abs-fit-chart').getBoundingClientRect().top + window.scrollY")
    bottom = page.evaluate("(() => { const r = document.getElementById('abs-man-sliders').getBoundingClientRect(); return r.bottom + window.scrollY; })()")
    assert bottom - top < 700, bottom - top

    def handle_xy(hid):
        return page.evaluate(f"""(() => {{ const c = ABS._state.charts.fit, h = ABS._state.manHandles.find(q => q.id === {hid!r});
            const r = c.canvas.getBoundingClientRect();
            return [r.left + c.scales.x.getPixelForValue(h.x), r.top + c.scales.y.getPixelForValue(h.y)]; }})()""")

    def slider(k):
        return float(page.locator(f"#abs-man-sliders input[data-k='{k}']").input_value())

    page.locator("#abs-fit-chart").scroll_into_view_if_needed()
    amp0, sh0, wd0 = slider("amp:PC"), slider("sh:PC"), slider("wd:PC")
    x, y = handle_xy("p:PC|apex")
    page.mouse.move(x, y); page.mouse.down()
    for k in range(1, 9):
        page.mouse.move(x + 3 * k, y - 4 * k)
    page.mouse.up()
    assert slider("amp:PC") > amp0 * 1.05                               # dragged up: more PC
    assert slider("sh:PC") > sh0 + 3                                    # dragged right: shifted to longer wavelengths
    page.wait_for_function("ABS._state.manPreview && !ABS._state.manReq", timeout=30000)
    assert "PREVIEW" in page.locator("#abs-fit-stats").text_content()
    # side handle: wider
    x, y = handle_xy("p:PC|side1")
    page.mouse.move(x, y); page.mouse.down()
    for k in range(1, 6):
        page.mouse.move(x + 3 * k, y)
    page.mouse.up()
    assert slider("wd:PC") > wd0
    page.wait_for_function("ABS._state.manPreview && !ABS._state.manReq", timeout=30000)
    # closing the box drops the unapplied preview and the handles
    page.locator("#abs-man-toggle").click()
    page.wait_for_selector("#abs-man-box:not(.show)", state="attached", timeout=5000)
    page.wait_for_function("!ABS._state.manPreview && ABS._state.manHandles.length === 0", timeout=5000)
    assert "PREVIEW" not in page.locator("#abs-fit-stats").text_content()
    no_errors(page)


def test_calibration_plots(abs_page):
    """Calibration plots: the link in the method details (part 5) opens them in part 4. Developer 2026-12-30: one Chl a plot
    (µg L⁻¹) with all cultures, HPLC data and Synechocystis extracts together; no separate Synechocystis plots."""
    page = abs_page
    page.locator("[data-target='#cHow']").click()
    page.wait_for_selector("#cHow.show", timeout=5000)
    page.locator("[data-target='#how-details']").click()
    page.wait_for_selector("#how-details.show", timeout=5000)
    assert "1/12.9447" in page.locator("#abs-how-conc").text_content()
    page.locator("#abs-how-conc .abs-cal-link").click()
    page.wait_for_selector("#cRef.show", timeout=5000)
    page.wait_for_function("ABS._state.calibration && Object.keys(ABS._state.calCharts || {}).length === 2", timeout=20000)
    assert page.locator("#abs-cal-grid canvas").count() == 2 and page.locator("#abs-cal-views").count() == 0
    grid = page.locator("#abs-cal-grid").text_content()
    assert "Chl a: whole-cell spectrum against pigment extraction" in grid and "Marker pigment per Chl a" in grid
    # axis titles say what was measured and how (developer 2026-12-30); no bare "tool" / "extracts"
    axes = page.evaluate("Object.values(ABS._state.calCharts).flatMap(c => [c.options.scales.x.title.text, c.options.scales.y.title.text])")
    assert "HPLC or UV-Vis" in axes[0] and "whole-cell spectrum" in axes[1] and "µg L⁻¹" in axes[0]
    assert not any(w in (grid + " ".join(axes)).lower() for w in ("median tool", "tool,", "tool /", "extracts"))
    # the explanation is below the plots
    assert page.evaluate("!!(document.getElementById('abs-cal-grid').compareDocumentPosition(document.getElementById('abs-cal-caption')) & 4)")
    assert "Phycocyanin" not in grid and "Carotenoids" not in grid
    cap = page.locator("#abs-cal-caption")
    assert "cannot calibrate absolute" in cap.text_content()
    assert cap.locator("a[href='https://doi.org/10.1016/j.algal.2021.102328']").count() == 1
    # 22 cultures with HPLC + 11 Synechocystis cultures (growth phase 1); log axes, one range for x and y, 1:1 diagonal
    sets = page.evaluate("ABS._state.calCharts[0].data.datasets.filter(d => !d._guide).map(d => [d.label, d.data])")
    syn = [d for label, d in sets if label.startswith("Synechocystis")]
    assert sum(len(d) for _, d in sets) == 33 and len(syn) == 1 and len(syn[0]) == 11
    # same units as the HPLC data: µg/mL of the shipped points × 1000
    pts = {p["sample"]: p for p in page.evaluate("ABS._state.calibration.synechocystis.points")}
    for q in syn[0]:
        p = next(v for k, v in pts.items() if k in q["name"])
        assert p["phase"] == "1"
        assert q["x"] == pytest.approx(1000 * p["extract"]["Chl"]) and q["y"] == pytest.approx(1000 * p["whole"]["Chl"])
    assert page.evaluate("ABS._state.calCharts[0].options.scales.x.type") == "logarithmic"
    assert page.evaluate("Object.values(ABS._state.calCharts).every(c => c.options.scales.x.max === c.options.scales.y.max)")
    assert page.evaluate("ABS._state.calCharts[0].data.datasets.some(d => d.label === '1:1')")
    # the HPLC statistic stays that of the 22 independent cultures; Synechocystis is reported separately
    stats = page.locator("#abs-cal-grid .abs-cal-card .s").first.text_content()
    assert "n = 22" in stats and "n = 11" in stats
    assert "relative deviation 18% (median of absolute values), from −26% to +140%" in stats and "×" not in stats        # errors in percent
    with page.expect_download() as dl:
        page.locator("#abs-cal-csv").click()
    lines = open(dl.value.path(), encoding="utf-8").read().splitlines()
    assert dl.value.suggested_filename == "absorption_calibration_points.csv" and len(lines) == 1 + 22 + 11
    assert len({len(r) for r in csv.reader(lines)}) == 1
    page.locator("#abs-cal-btn").click()                                    # hide
    assert page.locator("#abs-cal-box").is_hidden()
    no_errors(page)


def test_no_error_bars_without_groups(abs_page):
    """Developer 2026-12-30: without groups every sample is one value, so the Pigments & Ratios bars have no error
    bars and no replicate dots; an assigned group of two or more gets both, a single sample next to it does not."""
    page = abs_page
    load_example(page)
    fit_all(page)
    open_tab(page, "tab-pigments")
    bars = "ABS._state.charts.grp.data.datasets[0].data"
    assert page.evaluate(f"{bars}.length") == len(page.evaluate("Object.keys(ABS._state.results.whole.samples)")) > 5
    assert page.evaluate(f"{bars}.every(d => d.yMin === undefined && d.yMax === undefined)")
    assert page.evaluate("ABS._state.charts.grp.data.datasets.length") == 1
    assert not page.locator("#abs-show-points").is_enabled()
    assert "SD" not in page.evaluate("ABS._state.charts.grp.data.datasets[0].label")
    # one group of two, the others stay single
    page.evaluate("""() => { const n = Object.keys(ABS._state.results.whole.samples).sort();
        ABS._state.groups.whole = { [n[0]]: 'A', [n[1]]: 'A' }; document.getElementById('abs-param').dispatchEvent(new Event('change')); }""")
    sd = page.evaluate(f"{bars}.map(d => d.yMin !== undefined)")
    assert sd[0] is True and not any(sd[1:]) and len(sd) > 5
    assert page.evaluate("ABS._state.charts.grp.data.datasets[1].data.length") == 2
    assert page.locator("#abs-show-points").is_enabled()
    assert page.locator("#abs-group-table tbody tr").count() == 1            # single samples are not groups
    assert page.locator("#abs-group-table tbody").text_content().count("±") >= 8
    no_errors(page)


def test_methods_text_cites_fuente_2021(abs_page):
    """The exported Methods text names the published approach the reference spectra follow (developer 2026-12-27)."""
    page = abs_page
    load_example(page)
    fit_all(page)
    open_tab(page, "tab-export")
    page.locator("#abs-methods-btn").click()
    page.wait_for_selector("#abs-methods-modal.show", timeout=5000)
    text = page.locator("#abs-methods-text").input_value()
    assert "Fuente et al. (2021)" in text and "doi:10.1007/s11120-020-00799-8" in text
    no_errors(page)


def test_cell_size_correction_control(abs_page):
    """Cell-size (package effect) option of the reference-spectra fit (developer 2026-12-27): off by default,
    numbers enabled with a shape, marks the fit stale, raises Chl a for 4 µm filaments, named in the summary
    and the Methods text."""
    page = abs_page
    load_example(page)
    open_tab(page, "tab-fit")
    assert page.locator("#abs-cell-shape").input_value() == "none"
    assert page.locator("#abs-cell-diameter").is_disabled() and page.locator("#abs-chl-density").is_disabled()
    assert page.locator("#abs-cell-diameter").input_value() == "2" and page.locator("#abs-chl-density").input_value() == "15"
    fit_all(page)
    name = "LL 1_1"
    chl0 = page.evaluate(f"ABS._state.results.whole.samples[{name!r}].nnls.pigments.Chl.conc")
    page.select_option("#abs-cell-shape", "cylinder")
    assert not page.locator("#abs-cell-diameter").is_disabled()
    page.fill("#abs-cell-diameter", "4")
    page.locator("#abs-cell-diameter").dispatch_event("change")
    assert "Refit all samples" in page.locator("#abs-fit-flagged").text_content()
    # the three controls sit on one row
    # (read in one call: the stale banner above can scroll the page between separate reads)
    tops = page.evaluate("['abs-cell-shape', 'abs-cell-diameter', 'abs-chl-density']"
                         ".map(id => document.getElementById(id).getBoundingClientRect().top)")
    assert max(tops) - min(tops) < 6, tops
    page.locator("#abs-fit-all").click()
    page.wait_for_function("!ABS._state.busy && ABS._state.results.whole.settings.cell_shape === 'cylinder'", timeout=120000)
    pk = page.evaluate(f"ABS._state.results.whole.samples[{name!r}].nnls.package")
    chl1 = page.evaluate(f"ABS._state.results.whole.samples[{name!r}].nnls.pigments.Chl.conc")
    assert pk["diameter_um"] == 4 and pk["shape"] == "cylinder" and pk["factor_red"] < 1 and chl1 > 1.2 * chl0
    assert "cell-size correction: 4 µm filaments" in page.locator("#abs-summary").text_content()
    open_tab(page, "tab-export")
    page.locator("#abs-methods-btn").click()
    page.wait_for_selector("#abs-methods-modal.show", timeout=5000)
    assert "package effect of 4 µm filaments" in page.locator("#abs-methods-text").input_value()
    no_errors(page)


# ---------------------------------------------------------------- audit items 8-19 (developer 2026-12-30)
def test_ratios_first_with_validation_status(abs_page):
    """Whole cells: ratios before concentrations, each with its validation status; the concentrations are named
    uncalibrated estimates. The status follows the fit settings and the measurement geometry."""
    page = abs_page
    load_example(page)
    fit_all(page)
    open_tab(page, "tab-pigments")
    opts = page.locator("#abs-param option").all_text_contents()
    assert opts[0].startswith("Car/Chl") and sum("uncalibrated estimate" in o for o in opts) == 4
    assert page.locator("#abs-param").input_value() == "ratio:Car/Chl"
    badges = "[...document.querySelectorAll('#abs-result-table thead .abs-vbadge.badge')].map(b => b.textContent)"
    assert page.evaluate(badges) == ["validated", "not validated", "not validated", "not validated"]
    note = page.locator("#abs-p-validation").text_content()
    assert "r = 0.97 (95% CI 0.93 to 0.99)" in note and "11 cultures" in note
    assert "uncalibrated estimates" in page.locator("#abs-units-note").text_content()
    # no sphere: warning, the validation does not apply; no number changes
    before = page.locator("#abs-result-table tbody").text_content()
    page.select_option("#abs-geometry", "none")
    assert "without an integrating sphere" in page.locator("#abs-geom-note").text_content()
    assert page.evaluate(badges)[0] == "not validated" and "no integrating sphere" in page.locator("#abs-p-validation").text_content()
    assert page.locator("#abs-result-table tbody").text_content() == before
    page.select_option("#abs-geometry", "outside")
    assert page.evaluate(badges)[0] == "validated"
    # another scattering model than in the validation
    page.evaluate("() => { ABS._state.results.whole.settings.baseline = 'offset'; document.getElementById('abs-geometry').dispatchEvent(new Event('change')); }")
    assert page.evaluate(badges)[0] == "not validated" and "scattering baseline" in page.locator("#abs-p-validation").text_content()
    # the badge is not part of a copied table
    page.evaluate("() => { window._tsv = null; navigator.clipboard.writeText = t => { window._tsv = t; return Promise.resolve(); }; }")
    page.locator(".abs-copy[data-table='abs-result-table']").click()
    page.wait_for_function("window._tsv !== null", timeout=5000)
    assert "validated" not in page.evaluate("window._tsv") and "Car/Chl" in page.evaluate("window._tsv")
    assert "Chl a µg mL⁻¹, uncalibrated estimate" in page.evaluate("window._tsv")
    page.select_option("#abs-param", "conc:Chl")                            # long unit on a second line of the axis title
    assert page.evaluate("ABS._state.charts.grp.options.scales.y.title.text") == ["Chl a", "(µg mL⁻¹, uncalibrated estimate)"]
    no_errors(page)


def test_gaussian_ratios_are_not_validated(abs_page):
    page = abs_page
    load_example(page)
    page.evaluate("document.querySelector('#abs-method-btns .btn[data-method=gaussian]').click()")
    fit_all(page)
    open_tab(page, "tab-pigments")
    assert page.evaluate("[...document.querySelectorAll('#abs-result-table thead .abs-vbadge.badge')].every(b => b.textContent === 'not validated')")
    assert "data they were derived from" in page.locator("#abs-p-validation").text_content()


def test_whole_cell_dilution_scales_concentrations_only(abs_page, tmp_path):
    page = abs_page
    load_example(page)
    fit_all(page)
    head = page.locator("#abs-sample-table thead").text_content()
    assert "Dilution" in head and "Path" in head and "Solvent" not in head
    open_tab(page, "tab-pigments")
    col = """k => { const h = [...document.querySelectorAll('#abs-result-table thead th')].findIndex(t => t.textContent.startsWith(k));
        return [...document.querySelectorAll('#abs-result-table tbody tr')].map(r => parseFloat(r.children[h].textContent)); }"""
    chl0, car0 = page.evaluate(col, "Chl a"), page.evaluate(col, "Car/Chl")
    calls = []
    page.on("request", lambda r: calls.append(r.url) if "absorption_fit" in r.url or "absorption_analyze" in r.url else None)
    open_tab(page, "tab-data")
    for k, v in (("dilution", "10"), ("path_cm", "2")):
        page.locator(f".abs-ss-all[data-k='{k}']").fill(v)
        page.locator(f".abs-ss-all[data-k='{k}']").dispatch_event("change")
    page.wait_for_function("document.getElementById('abs-units-note').textContent.includes('refer to the culture')", timeout=5000)
    chl1, car1 = page.evaluate(col, "Chl a"), page.evaluate(col, "Car/Chl")
    assert car1 == car0 and all(abs(b / a - 5) < 0.01 for a, b in zip(chl0, chl1) if a > 0)
    assert not calls                                                        # no new fit
    # export: factors per sample, basis of the concentrations, status of the ratios
    page.select_option("#abs-geometry", "none")
    open_tab(page, "tab-export")
    with page.expect_download(timeout=90000) as d:
        page.locator("#abs-dl-xlsx").click()
    f = tmp_path / "w.xlsx"; d.value.save_as(f)
    wb = openpyxl.load_workbook(f, data_only=True)
    info = " ".join(str(c) for row in wb["Info"].iter_rows(values_only=True) for c in row if c is not None)
    assert "Car/Chl: not validated" in info and "no integrating sphere" in info and "uncalibrated estimates; they refer to the culture" in info
    cells = [[c for c in row] for row in wb["Results"].iter_rows(values_only=True)]
    h = next(r for r in cells if "Sample" in r)
    row = cells[cells.index(h) + 1]
    assert row[h.index("Dilution")] == 10 and row[h.index("Path length (cm)")] == 2
    assert "Chl a (µg mL⁻¹, uncalibrated estimate)" in h and h.index("Car/Chl (µg µg⁻¹)") < h.index("Chl a (µg mL⁻¹, uncalibrated estimate)")
    meth = " ".join(str(c) for r in wb["Methods"].iter_rows(values_only=True) for c in r if c is not None)
    assert "without an integrating sphere" in meth and "uncalibrated estimates" in meth
    no_errors(page)


def test_assumed_volumes_banner(abs_page):
    page = abs_page
    load_example(page, "chl_car")
    open_tab(page, "tab-pigments")
    b = page.locator("#abs-vol-banner")
    assert "alert-warning" in b.get_attribute("class") and "culture volume 1 mL (assumed)" in b.text_content()
    assert not page.locator("#abs-geom-note").is_visible() and not page.locator("#abs-geometry").is_visible()
    b.locator("a.abs-goto").click()
    page.wait_for_selector("#tab-data.active", timeout=5000)
    page.locator(".abs-ss-all[data-k='culture_ml']").fill("2")
    page.locator(".abs-ss-all[data-k='culture_ml']").dispatch_event("change")
    page.locator("#abs-rerun").click()
    page.wait_for_function("document.getElementById('abs-vol-banner').textContent.includes('culture volume 2 mL,')", timeout=20000)
    open_tab(page, "tab-pigments")
    page.locator("#abs-vol-confirm").click()
    page.wait_for_function("!document.getElementById('abs-vol-banner').textContent.includes('assumed')", timeout=20000)
    assert "alert-warning" not in b.get_attribute("class")
    assert page.evaluate("ABS.buildExportSpec('chl_car').sheets[0].rows.every(r => r.assumed === null && r.culture_ml === 2)")
    no_errors(page)


def test_chlorophyll_correction_control(abs_page):
    page = abs_page
    load_example(page, "pbs")
    page.locator("#abs-fit-toggle").click()
    page.wait_for_selector("#abs-chl-corr", state="visible", timeout=5000)
    page.select_option("#abs-chl-corr", "lauceri2018")
    page.locator("#abs-apply").click()
    page.wait_for_function("ABS._state.results.pbs.settings.chl_correction === 'lauceri2018'", timeout=20000)
    open_tab(page, "tab-pigments")
    assert "0.215 A675" in page.locator("#abs-units-note").text_content()
    page.locator("label[for='abs-include-pe']").click()
    assert page.locator("#abs-chl-corr").is_disabled()
    page.locator("#abs-apply").click()
    page.wait_for_function("ABS._state.results.pbs.settings.include_pe === true", timeout=20000)
    assert page.evaluate("ABS._state.results.pbs.settings.chl_correction") == "none"
    no_errors(page)


def test_fit_uncertainty_shown_and_exported(abs_page, tmp_path):
    """Range under every value of the results table (scaled with the dilution), switchable, not in copied tables; its own
    sheet in the export."""
    page = abs_page
    load_example(page)
    fit_all(page)
    open_tab(page, "tab-pigments")
    ci = "[...document.querySelectorAll('#abs-result-table tbody tr:first-child .abs-ci')].map(x => x.textContent)"
    shown = page.evaluate(ci)
    assert len(shown) == 8 and all("–" in x for x in shown)
    page.evaluate("() => { window._tsv = null; navigator.clipboard.writeText = t => { window._tsv = t; return Promise.resolve(); }; }")
    page.locator(".abs-copy[data-table='abs-result-table']").click()
    page.wait_for_function("window._tsv !== null", timeout=5000)
    float(page.evaluate("window._tsv").split("\n")[1].split("\t")[2])         # a plain number
    page.locator("label[for='abs-show-range']").click()
    assert page.evaluate(ci) == []
    page.locator("label[for='abs-show-range']").click()
    open_tab(page, "tab-data")
    page.locator(".abs-ss-all[data-k='dilution']").fill("10")
    page.locator(".abs-ss-all[data-k='dilution']").dispatch_event("change")
    page.wait_for_function("document.getElementById('abs-units-note').textContent.includes('refer to the culture')", timeout=5000)
    after = page.evaluate(ci)
    assert after[:4] == shown[:4]                                               # ratios
    assert abs(float(after[4].split("–")[0]) / float(shown[4].split("–")[0]) - 10) < 0.1
    open_tab(page, "tab-export")
    with page.expect_download(timeout=90000) as d:
        page.locator("#abs-dl-xlsx").click()
    f = tmp_path / "u.xlsx"; d.value.save_as(f)
    wb = openpyxl.load_workbook(f, data_only=True)
    assert not check_workbook(wb, level="strict", wide_sheets=WIDE, summary_sheets=SUMMARY)
    rows = [list(r) for r in wb["Fit_uncertainty"].iter_rows(values_only=True)]
    h = next(r for r in rows if "Sample" in r and "Value" in r)
    v, lo, hi = (h.index(x) for x in ("Value", "95% range low", "95% range high"))
    data = [r for r in rows[rows.index(h) + 1:] if isinstance(r[v], (int, float))]
    assert len(data) >= 8 * 30 and all(r[lo] <= r[v] * (1 + 1e-3) and r[v] <= r[hi] * (1 + 1e-3) for r in data)
    no_errors(page)


def test_missing_pigment_is_flagged(abs_page):
    page = abs_page
    load_example(page)
    open_tab(page, "tab-fit")
    page.select_option("#abs-pigmentation", "chl_car")
    fit_all(page)
    assert "33 sample(s) with a systematic misfit" in page.locator("#abs-fit-flagged").text_content()
    assert page.evaluate("ABS._state.results.whole.qc.filter(f => f.code === 'RESIDUAL_PATTERN').length") == 33
    open_tab(page, "tab-data")
    assert "a pigment may be missing in the model" in page.locator("#abs-qc").text_content()
    open_tab(page, "tab-fit")
    page.select_option("#abs-pigmentation", "pbs")
    fit_all(page)
    assert page.evaluate("ABS._state.results.whole.qc.filter(f => f.code === 'RESIDUAL_PATTERN').map(f => f.sample)") == ["HH 3_2"]
    no_errors(page)


# ---------------------------------------------------------------- calibration on own extracts (audit item 13)
def _compare(page):
    open_tab(page, "tab-validate")
    page.locator("#abs-val-run").click()
    page.wait_for_function("ABS._state.calibNew && !ABS._state.busy", timeout=60000)


def _enter_volumes(page):
    """Extracts: confirm the assumed values as correct; whole cells: undiluted, 1 cm."""
    for m in ("chl_car", "pbs"):
        page.select_option("#abs-mode-bar", m)
        open_tab(page, "tab-pigments")
        page.locator("#abs-vol-confirm").click()
        page.wait_for_function(f"!ABS._state.busy && !Object.values(ABS._state.results.{m}.samples).some(s => s.assumed.length)", timeout=60000)
    page.select_option("#abs-mode-bar", "whole")
    open_tab(page, "tab-data")
    for k, v in (("dilution", "1"), ("path_cm", "1")):
        page.locator(f".abs-ss-all[data-k='{k}']").fill(v)
        page.locator(f".abs-ss-all[data-k='{k}']").dispatch_event("change")


def _load_three(page):
    open_tab(page, "tab-validate")
    page.locator("#abs-val-example").click()
    page.wait_for_function("ABS._state.lastVal && ABS._state.calibNew && !ABS._state.busy", timeout=120000)


HEAD = "[...document.querySelectorAll('#abs-result-table thead th')].map(t => t.firstChild ? t.firstChild.textContent : '')"


def test_calibration_requires_entered_volumes(abs_page):
    page = abs_page
    load_example(page)
    _load_three(page)
    box = page.locator("#abs-own-cal")
    assert "dilution and path length of the whole-cell suspensions: 10 sample(s)" in box.text_content()
    assert page.locator("#abs-own-cal-none").count() == 1 and page.locator("#abs-own-cal-use").count() == 0
    # "enter" opens the sample table of that measurement
    page.locator("#abs-own-cal .abs-val-edit[data-mode='pbs']").click()
    page.wait_for_function("document.getElementById('tab-data').classList.contains('active') && ABS._state.mode === 'pbs'", timeout=5000)
    no_errors(page)


def test_calibration_on_own_extracts(abs_page, tmp_path):
    page = abs_page
    load_example(page)
    _load_three(page)
    _enter_volumes(page)
    _compare(page)
    table = page.locator("#abs-own-cal-table").text_content()
    assert "not applied: the original value is closer" in table and "scale only" in table
    before = page.evaluate(HEAD) if page.locator("#abs-result-table thead").count() else []
    assert not any("calibrated" in h for h in before)                           # nothing changes before the user decides
    page.locator("#abs-own-cal-use").click()
    open_tab(page, "tab-pigments")
    head = page.evaluate(HEAD)
    # next to the original values, which stay
    for x in ("Chl a", "Phycocyanin", "PC/Chl"):
        assert head[head.index(x) + 1] == f"{x}, calibrated"
    assert "Car/Chl" in head and "Car/Chl, calibrated" not in head              # validated ratio: not replaced by a worse one
    chk = page.evaluate("""() => { const c = ABS._state.calib;
        return { f: c.pigments.Chl.factor, keep: Object.keys(c.cells).length }; }""")
    i = head.index("Chl a")
    cells = page.evaluate("[...document.querySelectorAll('#abs-result-table tbody tr')].map(r => [...r.children].map(c => parseFloat(c.textContent)))")
    assert chk["keep"] == 10
    for r in cells:
        assert r[i + 1] == pytest.approx(r[i] * chk["f"], rel=2e-3)
    # export: factors, errors and samples; strict workbook check; Methods text
    open_tab(page, "tab-export")
    with page.expect_download(timeout=90000) as d:
        page.locator("#abs-dl-xlsx").click()
    f = tmp_path / "c.xlsx"; d.value.save_as(f)
    wb = openpyxl.load_workbook(f, data_only=True)
    # sheet "Calibration": one row per pigment or ratio, no Group / Sample columns
    assert not check_workbook(wb, level="strict", wide_sheets=(*WIDE, "Calibration"), summary_sheets=SUMMARY)
    assert {"Calibration", "Calibration_samples"} <= set(wb.sheetnames) and wb.sheetnames[:3] == ["Info", "Results", "Results_long"]
    methods = " ".join(str(c) for row in wb["Methods"].iter_rows(values_only=True) for c in row if c)
    assert "median ratio of the concentration in extracts" in methods and "leave-one-out" in methods and "corrects their scale only" in methods
    # another fit model: factors do not apply
    open_tab(page, "tab-fit")
    page.evaluate("() => { const e = document.getElementById('abs-baseline'); e.value = 'offset'; e.dispatchEvent(new Event('change')); }")
    fit_all(page)
    open_tab(page, "tab-pigments")
    assert not any("calibrated" in h for h in page.evaluate(HEAD))
    assert "scattering baseline" in page.locator("#abs-calib-note").text_content()
    page.evaluate("() => { const e = document.getElementById('abs-baseline'); e.value = 'power_law'; e.dispatchEvent(new Event('change')); }")
    fit_all(page)
    assert any("calibrated" in h for h in page.evaluate(HEAD))
    # a changed dilution of a calibration sample: outdated until compared again
    open_tab(page, "tab-data")
    page.locator(".abs-ss-all[data-k='dilution']").fill("4")
    page.locator(".abs-ss-all[data-k='dilution']").dispatch_event("change")
    page.wait_for_function("document.getElementById('abs-calib-note').textContent.includes('were changed')", timeout=5000)
    assert not any("calibrated" in h for h in page.evaluate(HEAD))
    no_errors(page)


def test_calibration_applies_to_files_loaded_later_and_is_not_saved(abs_page):
    page = abs_page
    load_example(page)
    _load_three(page)
    _enter_volumes(page)
    _compare(page)
    page.locator("#abs-own-cal-use").click()
    load_example(page)                                                           # a new whole-cell file: nothing entered yet
    page.wait_for_function("ABS._state.calib.live.whole === false && !ABS._state.busy", timeout=60000)
    fit_all(page)
    open_tab(page, "tab-pigments")
    head = page.evaluate(HEAD)
    row = page.evaluate("[...document.querySelectorAll('#abs-result-table tbody tr:first-child td')].map(c => c.textContent)")
    assert row[head.index("Chl a, calibrated")] == "—"                           # per mL of culture: needs the dilution
    assert float(row[head.index("PC/Chl, calibrated")]) > 0
    assert "without an entered dilution" in page.locator("#abs-calib-note").text_content()
    open_tab(page, "tab-validate")
    page.locator("#abs-own-cal-off").click()
    assert page.evaluate("ABS._state.calib") is None and not any("calibrated" in h for h in page.evaluate(HEAD))
    no_errors(page)


# ---------------------------------------------------------------- solvent menu (2026-12-31)
def _chl(page):
    return page.evaluate("Object.values(ABS._state.results.chl_car.samples).map(s => s['Chl a'])")


def _pick_solvent(page, value, menu="#abs-solvent"):
    page.select_option(menu, value)
    page.wait_for_function(f"ABS._state.results.chl_car.settings.solvent === '{value}' && !ABS._state.busy", timeout=20000)


def test_solvent_change_recalculates_immediately(abs_page):
    page = abs_page
    assert not page.locator("#abs-solvent-up").is_visible()       # only for extracts
    page.locator("#abs-example-btn-chl_car").click()
    page.wait_for_function("ABS._state.results.chl_car !== undefined && !ABS._state.busy", timeout=60000)
    assert page.locator("#abs-solvent").is_visible() and page.locator("#abs-solvent-up").is_visible()
    before = _chl(page)
    assert "12.9447 (A665" in page.locator("#abs-summary").text_content()
    open_tab(page, "tab-pigments")
    first = page.locator("#abs-result-table tbody tr").first.text_content()
    _pick_solvent(page, "ethanol")                                # no other button is pressed
    after = _chl(page)
    assert all(abs(b / a - 11.9035 / 12.9447) < 1e-4 for a, b in zip(before, after))      # both at 665 nm
    assert page.locator("#abs-result-table tbody tr").first.text_content() != first
    assert "Ethanol" in page.locator("#abs-summary").text_content() and "11.9035 (A665" in page.locator("#abs-units-note").text_content()
    src = page.locator("#abs-source-note")
    assert src.locator("a[href*='10.1007/s11120-006-9065-9']").count() == 1 and src.locator("a[href*='faf0403s01']").count() == 1
    assert page.evaluate("[...document.querySelectorAll('.abs-solvent')].every(s => s.value === 'ethanol' && !s.disabled)")
    # back to methanol: the original values
    _pick_solvent(page, "methanol", "#abs-solvent-up")
    assert _chl(page) == before
    no_errors(page)


def test_ninety_percent_acetone_gives_chl_only_and_export_names_the_solvent(abs_page):
    page = abs_page
    page.locator("#abs-example-btn-chl_car").click()
    page.wait_for_function("ABS._state.results.chl_car !== undefined && !ABS._state.busy", timeout=60000)
    _pick_solvent(page, "acetone90")
    open_tab(page, "tab-pigments")
    head = page.locator("#abs-result-table thead").text_content()
    assert "Chl a" in head and "Car" not in head
    assert "Car" not in page.locator("#abs-param").text_content()
    assert "no carotenoid equation" in page.locator("#abs-units-note").text_content()
    spec = page.evaluate("ABS.buildExportSpec('chl_car')")
    info = {k: v for k, v in spec["info"]}
    assert info["Solvent"] == "90% acetone" and "11.4062 (A664" in info["Equations used"] and "carotenoid" in info["Remark"]
    methods = " ".join(next(s for s in spec["sheets"] if s["name"] == "Methods")["lines"])
    assert "extracted in 90% acetone" in methods and "Ritchie" in methods
    assert not any("Car" in c["key"] or "Carot" in c["key"] for s in spec["sheets"] for c in s.get("columns", []))
    no_errors(page)


def test_solvent_in_validate_tab_updates_the_comparison(abs_page):
    page = abs_page
    page.evaluate("document.getElementById('abs-val-example').click()")
    page.wait_for_function("ABS._state.lastVal && !ABS._state.busy", timeout=150000)
    pairs = "ABS._state.lastVal[0].pairs"
    before = page.evaluate(f"{pairs}['PC/Chl'].rows[0].extract")
    open_tab(page, "tab-validate")
    page.select_option("#abs-solvent-val", "acetone90")
    page.wait_for_function(f"{pairs}['PC/Chl'].rows[0].extract !== {before}", timeout=20000)
    assert page.evaluate(f"{pairs}['Car/Chl'].rows.length") == 0 and page.evaluate("ABS._state.mode") == "whole"
    assert "Car/Chl is not compared" in page.locator("#abs-val-warn").text_content()
    page.wait_for_function("!ABS._state.busy", timeout=20000)
    page.select_option("#abs-solvent-val", "methanol")
    page.wait_for_function(f"{pairs}['PC/Chl'].rows[0].extract === {before}", timeout=20000)
    assert page.evaluate(f"{pairs}['Car/Chl'].rows.length") > 0
    no_errors(page)
