"""
E2E tests for the browser-built MIMS exports (js_MIMS.js).

* ``mims_<name>_data_<stamp>.xlsx``     — "Download data .XLSX file" (#download-early-xlsx)
* ``mims_<name>_analyzed_<stamp>.xlsx`` — "Download .XLSX" (#download-xlsx)

Since Phase 2 of the export redesign both are built by the shared server builder
(CyanoExport → /api/export_xlsx). Sheet/column renames (Phase 2): 'Regression Table' →
'Intervals' (times) + 'Rates_long' (one row per interval × signal × quantity);
'Photosynthesis Rates' + 'Recalculated Photo Rates' → 'Photosynthesis'.

Regressions are created by calling the page's own ``applyLinearRegression``
(the same function the zoom-select / "Confirm selection" UI calls), so the
tests do not depend on Plotly drag gestures.

Bugs pinned here:
1. Regression Table 'Start/End Time (s)' held minutes for MS GAS / QMS files
   (now 'Intervals' 'Start/End (s)').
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
    headers, rows = _sheet_dicts(wb["Intervals"])
    assert "Start (s)" in headers and "End (s)" in headers
    assert rows
    for r in rows:
        smin, emin = r["Start (min)"].value, r["End (min)"].value
        assert r["Start (s)"].value == pytest.approx(60 * smin, abs=0.6)   # min col was 2-dp; now full precision
        assert r["End (s)"].value == pytest.approx(60 * emin, abs=0.6)
        assert r["End (s)"].value > r["Start (s)"].value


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
    headers, rows = _sheet_dicts(wb["Rates_long"])
    # per-factor rates: Quantity 'Rate per sample factor', unit in the Unit column
    by_key = {(r["Interval #"].value, str(r["Signal"].value)): r for r in rows
              if r["Quantity"].value == "Rate per sample factor"}
    units = {str(r["Signal"].value): r["Unit"].value for r in by_key.values()}

    checked = 0
    for reg in regs:
        base = _base_slope(reg)
        if not isinstance(base, (int, float)):
            continue
        row = by_key[(reg["selectionId"], reg["signal"])]
        f = factor[reg["selectionId"]]
        if reg["signal"] == cal_sig:
            assert units[cal_sig] == "umol / mgChl / min"            # calibrated per-factor rate
            assert row["Value"].value == pytest.approx(base * 3.0 / f, rel=1e-9, abs=0)
        else:
            assert units[reg["signal"]] == "r.u. / mgChl / min"
            assert row["Value"].value == pytest.approx(base / f, rel=1e-9, abs=0)
        checked += 1
    assert checked >= 3

    # Photosynthesis sheet: light #1 / dark #2, both in sample A
    ph_headers, ph_rows = _sheet_dicts(wb["Photosynthesis"])
    for col in ("Net per sample factor", "Resp. per sample factor", "Gross per sample factor"):
        assert col in ph_headers
    regs_by = {(r["selectionId"], r["signal"]): r for r in regs}
    for pr in ph_rows:
        sig = str(pr["Signal"].value)
        assert pr["Per-factor unit"].value.endswith("/ mgChl / min")
        light, dark = regs_by[(1, sig)], regs_by[(2, sig)]
        s = 3.0 if sig == cal_sig else 1.0
        net, resp = _base_slope(light), _base_slope(dark)
        assert pr["Net per sample factor"].value == pytest.approx(net * s / 2.0, rel=1e-9, abs=0)
        assert pr["Resp. per sample factor"].value == pytest.approx(resp * s / 2.0, rel=1e-9, abs=0)
        assert pr["Gross per sample factor"].value == pytest.approx((net - resp) * s / 2.0, rel=1e-9, abs=0)


# ── Bug 4: light/dark pair spanning two samples (decided 2026-12-23) ───────
# Rule: a light/dark row uses the LIGHT regression's sample factor for net,
# resp and gross, as the on-screen Photosynthesis Rates table and the
# Recalculated tab plots do. The old 'Recalculated Photo Rates' sheet used to
# divide the dark rate by its own sample; since Phase 2 it is merged into the
# single 'Photosynthesis' sheet (per-factor columns).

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

    _, rc_rows = _sheet_dicts(wb["Photosynthesis"])
    rc = [r for r in rc_rows if str(r["Signal"].value) == cal_sig]
    assert len(rc) == 1
    rc = rc[0]
    assert rc["Sample"].value == "A"
    assert rc["Net per sample factor"].value == pytest.approx(net / f_light, rel=1e-9, abs=0)
    assert rc["Resp. per sample factor"].value == pytest.approx(resp / f_light, rel=1e-9, abs=0)
    assert rc["Gross per sample factor"].value == pytest.approx((net - resp) / f_light, rel=1e-9, abs=0)

    # and the calibrated and per-factor columns of that row agree (same light factor)
    assert rc["Resp. per sample factor"].value == pytest.approx(rc["Resp. (cal.)"].value / f_light, rel=1e-9, abs=0)
    assert rc["Gross per sample factor"].value == pytest.approx(rc["Gross (cal.)"].value / f_light, rel=1e-9, abs=0)
