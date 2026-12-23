"""
E2E tests for the browser-built MIMS exports (js_MIMS.js).

* ``<name>_data.xlsx``     — SheetJS, "Download data .XLSX file" (#download-early-xlsx)
* ``<name>_analyzed.xlsx`` — ExcelJS, "Download .XLSX" (#download-xlsx)

Regressions are created by calling the page's own ``applyLinearRegression``
(the same function the zoom-select / "Confirm selection" UI calls), so the
tests do not depend on Plotly drag gestures.

Bugs pinned here:
1. Regression Table 'Start/End Time (s)' held minutes for MS GAS / QMS files.
2. Data sheet 'Time (min)' was written as text (toFixed) in _data.xlsx.
3. Multi-sample normalisation ({mode:'multi', samples}) exported blank
   'Rate / <unit> / min' columns (divided by the undefined ``.value``).
"""

import io

import openpyxl
import pytest

pytestmark = pytest.mark.mims


# ── helpers ────────────────────────────────────────────────────────────────

def _load_example(page, label):
    """Open the MIMS page and load an example file via its 'Try' button."""
    page.goto("/MIMS_data_analysis", wait_until="domcontentloaded", timeout=60000)
    page.wait_for_function("typeof loadMimsExampleData === 'function' && typeof Plotly !== 'undefined'",
                           timeout=60000)
    page.evaluate("localStorage.clear()")
    page.locator(f"button[onclick*=\"loadMimsExampleData('{label}'\"]").click()
    page.wait_for_function("Array.isArray(mimsRawData) && mimsRawData.length > 10", timeout=60000)
    page.evaluate("plotNormalizedData()")
    page.wait_for_function(
        "(() => { const el = document.getElementById('normalized-plot-div'); return el && el.data && el.data.length; })()",
        timeout=30000)


def _time_range(page):
    return page.evaluate(
        "(() => { const t = mimsRawData.map(r => r[mimsXField]).filter(v => typeof v === 'number');"
        " return [Math.min(...t), Math.max(...t)]; })()")


def _add_regressions(page, fractions):
    """Create one regression per (f0, f1) fraction-of-run window, in time order."""
    t0, t1 = _time_range(page)
    span = t1 - t0
    for f0, f1 in fractions:
        page.evaluate("([a, b]) => applyLinearRegression(a, b)", [t0 + f0 * span, t0 + f1 * span])
    return page.evaluate("regressionResults")


def _download(page, button_id, timeout=120000):
    with page.expect_download(timeout=timeout) as dl:
        page.evaluate(f"document.getElementById('{button_id}').click()")
    with open(dl.value.path(), "rb") as fh:
        return openpyxl.load_workbook(io.BytesIO(fh.read()), data_only=True)


def _sheet_dicts(ws):
    rows = list(ws.iter_rows())
    headers = [c.value for c in rows[0]]
    return headers, [{h: c for h, c in zip(headers, r)} for r in rows[1:]]


def _base_slope(r):
    s = r.get("slopeNorm")
    return s if isinstance(s, (int, float)) else r["slopeRaw"]


# ── Bug 1: seconds columns hold minutes ────────────────────────────────────

@pytest.mark.parametrize("label", ["Quadera", "Quadstar"])
def test_regression_table_seconds_are_seconds(page, label):
    _load_example(page, label)
    _add_regressions(page, [(0.2, 0.3), (0.6, 0.7)])
    wb = _download(page, "download-xlsx")
    headers, rows = _sheet_dicts(wb["Regression Table"])
    assert "Start Time (s)" in headers and "End Time (s)" in headers
    assert rows
    for r in rows:
        smin, emin = r["Start Time (min)"].value, r["End Time (min)"].value
        assert r["Start Time (s)"].value == pytest.approx(60 * smin, abs=0.6)   # min col is 2-dp
        assert r["End Time (s)"].value == pytest.approx(60 * emin, abs=0.6)
        assert r["End Time (s)"].value > r["Start Time (s)"].value


# ── Bug 2: Time (min) stored as text ───────────────────────────────────────

@pytest.mark.parametrize("label", ["MASsoft", "Quadera"])
def test_data_export_time_min_is_numeric(page, label):
    _load_example(page, label)
    wb = _download(page, "download-early-xlsx")
    headers, rows = _sheet_dicts(wb["Data"])
    assert "Time (min)" in headers
    cells = [r["Time (min)"] for r in rows if r["Time (min)"].value is not None]
    assert len(cells) > 10
    bad = [c.coordinate for c in cells if c.data_type != "n"]
    assert not bad, f"{len(bad)} text Time (min) cells, e.g. {bad[:5]}"
    # value not rounded away: matches the in-memory minutes
    mins = page.evaluate("mimsRawData.map(r => r.min).filter(v => v !== null && v !== undefined)")
    assert [c.value for c in cells] == pytest.approx(mins, abs=1e-9)


def test_analyzed_export_time_min_is_numeric(page):
    _load_example(page, "Quadera")
    _add_regressions(page, [(0.2, 0.3)])
    wb = _download(page, "download-xlsx")
    headers, rows = _sheet_dicts(wb["Data"])
    cells = [r["Time (min)"] for r in rows if r["Time (min)"].value is not None]
    assert len(cells) > 10
    assert all(c.data_type == "n" for c in cells)


# ── Bug 3: multi-sample normalisation → blank per-factor rate columns ──────

MULTI_SETUP = """
([mid, sig]) => {
  mimsCalibrations[sig] = { type: 'manual', slope: 3.0, intercept: 0, unit: 'umol' };
  mimsNormFactor = { mode: 'multi', unit: 'mgChl', samples: [
    { name: 'A', start: 0,   end: mid,      value: 2.0 },
    { name: 'B', start: mid, end: Infinity, value: 5.0 },
  ]};
  photoMode = true;
  regressionConditions[1] = 'light';
  regressionConditions[2] = 'dark';
  refreshRegressionTable();
}
"""


def test_multi_sample_norm_rates_exported(page):
    _load_example(page, "Quadera")
    # sel 1 + 2 in sample A (light / dark pair), sel 3 in sample B
    regs = _add_regressions(page, [(0.10, 0.15), (0.20, 0.25), (0.70, 0.80)])
    t0, t1 = _time_range(page)
    mid = t0 + 0.5 * (t1 - t0)
    cal_sig = regs[0]["signal"]
    page.evaluate(MULTI_SETUP, [mid, cal_sig])
    factor = {1: 2.0, 2: 2.0, 3: 5.0}

    wb = _download(page, "download-xlsx")
    headers, rows = _sheet_dicts(wb["Regression Table"])
    assert "Rate / mgChl / min" in headers
    assert "Calibrated Rate / mgChl / min" in headers
    by_key = {(r["Selection #"].value, r["Signal"].value): r for r in rows}

    checked = 0
    for reg in regs:
        base = _base_slope(reg)
        if not isinstance(base, (int, float)):
            continue
        row = by_key[(reg["selectionId"], reg["signal"])]
        f = factor[reg["selectionId"]]
        if reg["signal"] == cal_sig:
            assert row["Calibrated Rate / mgChl / min"].value == pytest.approx(base * 3.0 / f, rel=1e-9, abs=0)
        else:
            assert row["Rate / mgChl / min"].value == pytest.approx(base / f, rel=1e-9, abs=0)
        checked += 1
    assert checked >= 3

    # Photosynthesis Rates sheet: light #1 / dark #2, both in sample A
    ph_headers, ph_rows = _sheet_dicts(wb["Photosynthesis Rates"])
    for col in ("Net / mgChl / min", "Resp. / mgChl / min", "Gross / mgChl / min"):
        assert col in ph_headers
    regs_by = {(r["selectionId"], r["signal"]): r for r in regs}
    for pr in ph_rows:
        sig = pr["Signal"].value
        light, dark = regs_by[(1, sig)], regs_by[(2, sig)]
        s = 3.0 if sig == cal_sig else 1.0
        net, resp = _base_slope(light), _base_slope(dark)
        assert pr["Net / mgChl / min"].value == pytest.approx(net * s / 2.0, rel=1e-9, abs=0)
        assert pr["Resp. / mgChl / min"].value == pytest.approx(resp * s / 2.0, rel=1e-9, abs=0)
        assert pr["Gross / mgChl / min"].value == pytest.approx((net - resp) * s / 2.0, rel=1e-9, abs=0)


# ── Bug 4: light/dark pair spanning two samples (decided 2026-12-23) ───────
# Rule: a light/dark row uses the LIGHT regression's sample factor for net,
# resp and gross, as the on-screen Photosynthesis Rates table, the
# Recalculated tab plots and the 'Photosynthesis Rates' sheet already do.
# 'Recalculated Photo Rates' used to divide the dark rate by its own sample.

def test_recalc_photo_rates_use_light_sample(page):
    _load_example(page, "Quadera")
    # light #1 just before the sample boundary (A), dark #2 just after it (B)
    regs = _add_regressions(page, [(0.40, 0.45), (0.55, 0.60)])
    t0, t1 = _time_range(page)
    mid = t0 + 0.5 * (t1 - t0)
    cal_sig = regs[0]["signal"]
    page.evaluate(MULTI_SETUP, [mid, cal_sig])

    wb = _download(page, "download-xlsx")
    regs_by = {(r["selectionId"], r["signal"]): r for r in regs}
    light, dark = regs_by[(1, cal_sig)], regs_by[(2, cal_sig)]
    net, resp = _base_slope(light) * 3.0, _base_slope(dark) * 3.0
    f_light = 2.0  # sample A

    _, rc_rows = _sheet_dicts(wb["Recalculated Photo Rates"])
    rc = [r for r in rc_rows if r["Signal"].value == cal_sig]
    assert len(rc) == 1
    rc = rc[0]
    assert rc["Sample"].value == "A"
    assert rc["Net rate (measured in light)"].value == pytest.approx(net / f_light, rel=1e-9, abs=0)
    assert rc["Resp. rate (measured in dark)"].value == pytest.approx(resp / f_light, rel=1e-9, abs=0)
    assert rc["Gross rate (light-dark)"].value == pytest.approx((net - resp) / f_light, rel=1e-9, abs=0)

    # and the two sheets agree
    _, ph_rows = _sheet_dicts(wb["Photosynthesis Rates"])
    ph = [r for r in ph_rows if r["Signal"].value == cal_sig][0]
    assert ph["Resp. / mgChl / min"].value == pytest.approx(rc["Resp. rate (measured in dark)"].value, rel=1e-9, abs=0)
    assert ph["Gross / mgChl / min"].value == pytest.approx(rc["Gross rate (light-dark)"].value, rel=1e-9, abs=0)
