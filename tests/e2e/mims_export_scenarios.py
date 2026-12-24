"""
Deterministic MIMS analysis scenarios for the export tests (export redesign, Phase 2).

Each scenario loads one "Try with example data" file, places regressions with the
page's own ``applyLinearRegression`` (the function the zoom / click UI calls), and
optionally tags light/dark conditions, applies calibrations through the real
calibration form (``applyCalibration``) and sets a normalisation factor.

The same scenarios produced the pre-migration pins (tests/golden/mims_export_baseline.json)
and are replayed by tests/e2e/test_mims_export_pins.py against the new exports.

Kept in a uniquely named module (see tests/export_test_utils.py for why).
"""

import io

import openpyxl

# (start fraction, end fraction, condition) of the run's time span
WINDOWS = [
    (0.10, 0.15, 'light'),
    (0.20, 0.25, 'dark'),
    (0.40, 0.45, 'light'),   # sample A (multi mode) ...
    (0.55, 0.60, 'dark'),    # ... paired dark in sample B: light-sample rule
    (0.70, 0.80, 'light'),
    (0.85, 0.90, None),
]

SCENARIOS = {
    'MASsoft_single': {'label': 'MASsoft', 'photo': True, 'cal': True, 'norm': 'single'},
    'Quadera_multi': {'label': 'Quadera', 'photo': True, 'cal': True, 'norm': 'multi'},
    'Quadstar_photo': {'label': 'Quadstar', 'photo': True, 'cal': False, 'norm': None},
    'Quadera_plain': {'label': 'Quadera', 'photo': False, 'cal': False, 'norm': None},
}

# Calibration of the first signal: manual; of the second: 3-point fit (through the form).
CAL_SETUP = """
() => {
  const sigs = mimsYFields;
  const sid = s => `cal_${s.replace(/[^a-zA-Z0-9]/g, '_')}`;
  const set = (id, v) => { const el = document.getElementById(id); el.value = v; };
  const a = sid(sigs[0]), b = sid(sigs[1]);
  set(`${a}_type`, 'manual'); updateCalibrationInputs(sigs[0], a);
  set(`${a}_slope`, '3.0'); set(`${a}_intercept`, '0.1'); set(`${a}_unit_manual`, 'umol/L');
  set(`${b}_type`, 'points'); updateCalibrationInputs(sigs[1], b);
  set(`${b}_pointstext`, '0, 0\\n1e-9, 50\\n3e-9, 160');
  set(`${b}_unit_points`, 'nmol/L');
  applyCalibration();
  return [sigs[0], sigs[1]];
}
"""

NORM_SETUP = """
([mode, mid]) => {
  if (mode === 'single') mimsNormFactor = { mode: 'single', value: 0.5, unit: 'mgChl' };
  else mimsNormFactor = { mode: 'multi', unit: 'mgChl', samples: [
    { name: 'A', start: 0,   end: mid,      value: 2.0 },
    { name: 'B', start: mid, end: Infinity, value: 5.0 },
  ]};
  refreshRegressionTable();
}
"""


def load_example(page, label):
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


def time_range(page):
    return page.evaluate(
        "(() => { const t = mimsRawData.map(r => r[mimsXField]).filter(v => typeof v === 'number');"
        " return [Math.min(...t), Math.max(...t)]; })()")


def run_scenario(page, name):
    """Set up scenario `name` on a fresh page; returns a dict of facts for the checks."""
    sc = SCENARIOS[name]
    load_example(page, sc['label'])
    t0, t1 = time_range(page)
    span = t1 - t0
    if sc['photo']:
        page.evaluate("togglePhotoMode(); setNewRegCond(null)")
    for i, (f0, f1, cond) in enumerate(WINDOWS, start=1):
        page.evaluate("([a, b]) => applyLinearRegression(a, b)", [t0 + f0 * span, t0 + f1 * span])
        if sc['photo'] and cond:
            page.evaluate("([id, c]) => { regressionConditions[id] = c; refreshRegressionTable(); }", [i, cond])
    cal_signals = page.evaluate(CAL_SETUP) if sc['cal'] else []
    mid = t0 + 0.5 * span
    if sc['norm']:
        page.evaluate(NORM_SETUP, [sc['norm'], mid])
    return {'label': sc['label'], 'cal_signals': cal_signals, 'mid': mid, 't0': t0, 't1': t1}


def download(page, button_id, timeout=180000):
    """Click a download button (also when hidden) and return (filename, workbook)."""
    with page.expect_download(timeout=timeout) as dl:
        page.evaluate(f"document.getElementById('{button_id}').click()")
    with open(dl.value.path(), "rb") as fh:
        raw = fh.read()
    return dl.value.suggested_filename, openpyxl.load_workbook(io.BytesIO(raw), data_only=True)
