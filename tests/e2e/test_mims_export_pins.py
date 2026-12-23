"""
MIMS exports on the shared builder (export redesign, Phase 2 + 3; .claude/docs/export_format.md).

Both buttons ("Download data .XLSX file" #download-early-xlsx and "Download .XLSX"
#download-xlsx) now send a spec to /api/export_xlsx (CyanoExport). Four deterministic
scenarios (tests/e2e/mims_export_scenarios.py) cover the three example instruments,
light/dark pairs, manual + multi-point calibration and single / multi-sample factors.

1. Before/after pins: every number of the pre-migration workbooks
   (tests/golden/mims_export_baseline.json, captured from the SheetJS/ExcelJS exports at
   commit 9f2ac47) is still present in the new workbook, in the sheets it moved to.
2. Strict checker on the real downloads.
3. Content: rates equal the on-screen tables; per-factor photosynthesis rates follow the
   light-sample rule.
4. Layout snapshot (tests/golden/mims_export_layout.json). Regenerate after an intended
   layout change with MIMS_UPDATE_LAYOUT=1.
"""

import bisect
import hashlib
import io
import json
import math
import os
import re
import sys
import zipfile
from pathlib import Path

import openpyxl
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))   # tests/ → xlsx_checks
from xlsx_checks import check_workbook  # noqa: E402
from mims_export_scenarios import SCENARIOS, run_scenario  # noqa: E402

pytestmark = pytest.mark.mims

GOLDEN = Path(__file__).resolve().parent.parent / 'golden'
BASELINE = json.loads((GOLDEN / 'mims_export_baseline.json').read_text(encoding='utf-8'))
LAYOUT_PATH = GOLDEN / 'mims_export_layout.json'

# Plot-ready / per-signal sheets without per-sample rows (exempt from Group/Sample):
#   Data               time series, one column per signal (wide by nature)
#   Calibration(_points)  one row per signal / calibration pair, not per sample
#   Rates_plot, Photo_plot  plot-ready wide sheets feeding the native charts
WIDE = ['Data', 'Calibration', 'Calibration_points', 'Rates_plot', 'Photo_plot']
SUMMARY = []

# old sheet → new sheets that must hold its numbers
SHEET_MAP = {
    'Regression Table': ['Intervals', 'Rates_long'],
    'Calibration': ['Calibration', 'Calibration_points'],
    'Photosynthesis Rates': ['Photosynthesis'],
    'Recalculated Slopes': ['Rates_long'],
    'Recalculated Photo Rates': ['Photosynthesis'],
}
# Columns that moved somewhere else than the rest of their sheet (intended):
#   'Calibration R2' was repeated on every Regression Table row of a calibrated signal; it is now
#   stated once per signal on the Calibration sheet.
COLUMN_MAP = {('Regression Table', 'Calibration R2'): ['Calibration']}
# old columns written rounded to 2 decimals (toFixed(2)); the new sheets store full precision
ROUNDED_2DP = {'Start Time (min)', 'End Time (min)', 'Start (min)', 'End (min)',
               'Light start (min)', 'Light end (min)'}
# Intended exceptions (old text cells that are gone on purpose):
#   '--- Points used ---', 'Signal value' — the sub-header row of the old stacked
#   calibration-points table; the points are now the separate Calibration_points table.
TEXT_EXCEPTIONS = {'--- Points used ---', 'Signal value'}
# Old text columns whose values must reappear (case-insensitive) in the mapped sheets
TEXT_COLUMNS = {'Signal', 'Condition', 'Sample', 'Unit', 'Calibration Type', 'Target Unit'}


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _download(page, button_id, timeout=240000):
    with page.expect_download(timeout=timeout) as dl:
        page.evaluate(f"document.getElementById('{button_id}').click()")
    raw = Path(dl.value.path()).read_bytes()
    return dl.value.suggested_filename, raw


SCREEN_JS = r"""
() => {
  const txt = el => el ? el.textContent.replace(/\s+/g, ' ').trim() : '';
  const out = { photo: [], regs: [] };
  document.querySelectorAll('#photo-rates-section table tbody tr').forEach(tr =>
    out.photo.push([...tr.querySelectorAll('td')].map(td => txt(td))));
  document.querySelectorAll('#regression-accordion > .card').forEach(card => {
    const m = txt(card.querySelector('.card-header strong')).match(/#(\d+)/);
    const head = [...card.querySelectorAll('thead th')].map(th => txt(th));
    card.querySelectorAll('tbody tr').forEach(tr =>
      out.regs.push({ sel: +m[1], head, cells: [...tr.querySelectorAll('td')].map(td => txt(td)) }));
  });
  return out;
}
"""


@pytest.fixture(scope='module')
def exports(browser, base_url):
    """Run each scenario once per module; cache both downloads and the screen tables."""
    cache = {}

    def get(name):
        if name not in cache:
            ctx = browser.new_context(base_url=base_url, accept_downloads=True)
            page = ctx.new_page()
            try:
                facts = run_scenario(page, name)
                facts['screen'] = page.evaluate(SCREEN_JS)
                facts['regs'] = page.evaluate('regressionResults')
                facts['yfields'] = page.evaluate('mimsYFields')
                facts['data_name'], facts['data_raw'] = _download(page, 'download-early-xlsx')
                facts['an_name'], facts['an_raw'] = _download(page, 'download-xlsx')
            finally:
                ctx.close()
            facts['data_wb'] = openpyxl.load_workbook(io.BytesIO(facts['data_raw']), data_only=True)
            facts['an_wb'] = openpyxl.load_workbook(io.BytesIO(facts['an_raw']), data_only=True)
            cache[name] = facts
        return cache[name]
    return get


def _table(ws):
    rows = list(ws.iter_rows(values_only=True))
    return list(rows[0]), [dict(zip(rows[0], r)) for r in rows[1:]]


def _numbers(wb, sheets):
    vals = []
    for s in sheets:
        if s in wb.sheetnames:
            for row in wb[s].iter_rows(min_row=2, values_only=True):
                vals.extend(float(v) for v in row if _num(v))
    return sorted(vals)


def _texts(wb, sheets):
    out = set()
    for s in sheets:
        if s in wb.sheetnames:
            for row in wb[s].iter_rows(min_row=2, values_only=True):
                out.update(str(v).lower() for v in row if v is not None)
    return out


def _present(sorted_vals, x, tol):
    i = bisect.bisect_left(sorted_vals, x - tol)
    return i < len(sorted_vals) and sorted_vals[i] <= x + tol


def _fingerprint(values):
    nums = [float(v) for v in values if _num(v)]
    text = '\n'.join(f'{float(v):.12g}' if _num(v) else '' for v in values)
    return len(nums), math.fsum(nums), hashlib.sha256(text.encode()).hexdigest()


def _new_data_header(old, fields_old, units):
    """Old SheetJS 'Data' header → new builder header."""
    if old.startswith('Time ('):
        return old
    for f in fields_old:
        if old == f or old == f'{f} [{units[f]}]':
            return f'{f} ({units[f]})' if units[f] else f
    for f in fields_old:
        for ref in fields_old:
            if old == f'{f}/{ref}_normalized':
                return f'{f} normalized to {ref}' + (f' ({units[f]})' if units[f] else '')
    raise AssertionError(f'unmapped old Data header {old!r}')


def _check_data_pins(old_sheet, new_ws, yfields):
    units = {}
    for c in old_sheet['columns']:
        m = re.fullmatch(r'(.*) \[([^\]]+)\]', c['header'])
        if m and m.group(1) in yfields:
            units[m.group(1)] = m.group(2)
    for f in yfields:
        units.setdefault(f, '')
    headers, rows = _table(new_ws)
    problems = []
    for c in old_sheet['columns']:
        nh = _new_data_header(c['header'], yfields, units)
        if nh not in headers:
            problems.append(f'Data: column {nh!r} (old {c["header"]!r}) missing')
            continue
        vals = [r[nh] for r in rows]
        n, total, digest = _fingerprint(vals)
        if len(vals) != c['n_rows'] or n != c['n'] or digest != c['sha256_12g']:
            problems.append(f'Data {nh!r}: rows {len(vals)}/{c["n_rows"]}, n {n}/{c["n"]}, '
                            f'sum {total}/{c["sum"]}, hash equal {digest == c["sha256_12g"]}')
    return problems


def _check_table_pins(old_name, old_sheet, new_wb):
    targets = SHEET_MAP[old_name]
    nums = _numbers(new_wb, targets)
    texts = _texts(new_wb, targets)
    moved = {h: _numbers(new_wb, t) for (o, h), t in COLUMN_MAP.items() if o == old_name}
    missing = []
    for row in old_sheet['rows']:
        for h, v in zip(old_sheet['headers'], row):
            if _num(v) and h in moved:
                if not _present(moved[h], float(v), max(abs(v) * 1e-12, 1e-300)):
                    missing.append((h, v))
            elif _num(v):
                tol = 0.005 + 1e-9 if h in ROUNDED_2DP else max(abs(v) * 1e-12, 1e-300)
                if not _present(nums, float(v), tol):
                    missing.append((h, v))
            elif isinstance(v, str) and v and h in TEXT_COLUMNS and v not in TEXT_EXCEPTIONS:
                if v.lower() not in texts:
                    missing.append((h, v))
    return [f'{old_name} → {targets}: {len(missing)} pinned values missing, e.g. {missing[:6]}'] if missing else []


# ── 1. before/after pins ─────────────────────────────────────────────────────

@pytest.mark.parametrize('name', list(SCENARIOS))
def test_pinned_numbers_present(exports, name):
    ex = exports(name)
    old = BASELINE['scenarios'][name]
    problems = []
    problems += _check_data_pins(old['data']['Data'], ex['data_wb']['Data'], ex['yfields'])
    problems += _check_data_pins(old['analyzed']['Data'], ex['an_wb']['Data'], ex['yfields'])
    n_old_images = 0
    for sheet_name, sheet in old['analyzed'].items():
        if sheet['kind'] == 'table':
            problems += _check_table_pins(sheet_name, sheet, ex['an_wb'])
        elif sheet['kind'] == 'images':
            n_old_images += sheet['n_images']
    n_new_images = len(ex['an_wb']['Plots']._images) if 'Plots' in ex['an_wb'].sheetnames else 0
    if n_new_images != n_old_images:
        problems.append(f'chart images: {n_new_images} in Plots, {n_old_images} before')
    assert old['n_regressions'] == len(ex['regs'])
    assert not problems, '\n'.join(problems)


# ── 2. strict checker + file names ───────────────────────────────────────────

@pytest.mark.parametrize('name', list(SCENARIOS))
def test_strict_checker(exports, name):
    ex = exports(name)
    for wb in (ex['data_wb'], ex['an_wb']):
        problems = check_workbook(wb, level='strict', wide_sheets=WIDE, summary_sheets=SUMMARY)
        assert not problems, '\n'.join(problems)
    stem = {'MASsoft': 'Example_file_MassSoft_7', 'Quadera': 'Example_file_Quadera',
            'Quadstar': 'Example_file_Quadstar32bit'}[SCENARIOS[name]['label']]
    assert re.fullmatch(rf'mims_{stem}_data_\d{{4}}-\d\d-\d\d_\d{{4}}\.xlsx', ex['data_name']), ex['data_name']
    assert re.fullmatch(rf'mims_{stem}_analyzed_\d{{4}}-\d\d-\d\d_\d{{4}}\.xlsx', ex['an_name']), ex['an_name']
    assert ex['data_wb'].sheetnames == ['Info', 'Data']
    info = {r[0]: r[1] for r in ex['an_wb']['Info'].iter_rows(min_row=2, values_only=True)}
    for key in ('File', 'Instrument / software', 'Signals (unit)', 'Normalisation reference signal',
                'Normalisation time used (min)', 'Pairing rule', 'Sign convention'):
        assert info.get(key) not in (None, ''), key
    assert 'light regression' in info['Pairing rule'].lower()


def test_native_charts(exports):
    """Phase 3: native Excel charts of the rates read the plot-ready sheets."""
    ex = exports('Quadera_multi')
    z = zipfile.ZipFile(io.BytesIO(ex['an_raw']))
    charts = [n for n in z.namelist() if n.startswith('xl/charts/chart')]
    n_sig = len(ex['yfields'])
    assert len(charts) == 2 * n_sig            # one rate chart + one photosynthesis chart per signal
    xml = ''.join(z.read(n).decode('utf-8') for n in charts)
    assert "'Photo_plot'!" in xml and "'Rates_plot'!" in xml


# ── 3. content: xlsx = screen; light-sample rule ─────────────────────────────

def _screen_num(text):
    """'-1.234e-9 umol/L/min' → -1.234e-9; '—' or '' → None."""
    m = re.match(r'^\s*(-?\d+(?:\.\d+)?(?:e[-+]?\d+)?)', text or '')
    return float(m.group(1)) if m else None


def _same(screen_text, value):
    s = _screen_num(screen_text)
    if s is None:
        return value is None or value == 'n.d.'
    return _num(value) and value == pytest.approx(s, rel=6e-4, abs=0)


@pytest.mark.parametrize('name', ['MASsoft_single', 'Quadera_multi', 'Quadstar_photo'])
def test_photosynthesis_sheet_equals_screen(exports, name):
    ex = exports(name)
    _, rows = _table(ex['an_wb']['Photosynthesis'])
    screen = ex['screen']['photo']
    assert len(rows) == len(screen) > 0
    has_cal = len(screen[0]) >= 11 and bool(ex['cal_signals'])
    multi = SCENARIOS[name]['norm'] == 'multi'
    for x, s in zip(rows, screen):
        assert str(x['Signal']) == s[0]
        assert s[1] == (f"#{x['Light #']}" if x['Light #'] is not None else '—')
        assert s[3] == (f"#{x['Dark #']}" if x['Dark #'] is not None else '—')
        cells = [('Net slope', 5), ('Resp. slope', 6), ('Gross slope', 7)]
        k = 8
        if has_cal:
            cells += [('Net (cal.)', 8), ('Resp. (cal.)', 9), ('Gross (cal.)', 10)]
            k = 11
        if SCENARIOS[name]['norm']:
            cells += [('Net per sample factor', k), ('Resp. per sample factor', k + 1), ('Gross per sample factor', k + 2)]
            if multi:
                assert (x['Sample'] or '—') == s[k + 3]
        for col, j in cells:
            assert _same(s[j], x[col]), (col, s, x[col])


@pytest.mark.parametrize('name', ['MASsoft_single', 'Quadera_multi', 'Quadera_plain'])
def test_rates_long_equals_regression_table(exports, name):
    ex = exports(name)
    _, rows = _table(ex['an_wb']['Rates_long'])
    by = {(r['Interval #'], str(r['Signal']), r['Quantity']): r['Value'] for r in rows}
    checked = 0
    for reg in ex['screen']['regs']:
        head, cells = reg['head'], reg['cells']
        sig = re.sub(r' \[[^\]]+\]$', '', cells[0])
        key = (reg['sel'], sig)
        if (key + ('Slope raw',)) not in by:          # signal without any fit: not exported
            assert cells[1] == '—'
            continue
        assert _same(cells[1], by[key + ('Slope raw',)])
        assert _same(cells[3], by[key + ('Slope normalized',)])
        if 'Calibrated rate' in head:
            j = head.index('Calibrated rate')
            if 'no cal.' in cells[j]:
                assert key + ('Calibrated rate',) not in by
            else:
                assert _same(cells[j], by[key + ('Calibrated rate',)])
        pf = [h for h in head if h.startswith('Rate / ')]
        if pf:
            assert _same(cells[head.index(pf[0])], by[key + ('Rate per sample factor',)])
        checked += 1
    assert checked >= 10


def test_light_sample_rule(exports):
    """Light #3 (sample A, factor 2) is paired with dark #4 (sample B, factor 5):
    net, resp and gross per factor all use the light's factor 2."""
    ex = exports('Quadera_multi')
    _, rows = _table(ex['an_wb']['Photosynthesis'])
    _, ivs = _table(ex['an_wb']['Intervals'])
    assert {r['Interval #']: r['Sample'] for r in ivs}[3] == 'A'
    assert {r['Interval #']: r['Sample'] for r in ivs}[4] == 'B'
    regs = {(r['selectionId'], r['signal']): r for r in ex['regs']}
    cal = {ex['cal_signals'][0]: 3.0}

    def base(r):
        return r['slopeNorm'] if isinstance(r['slopeNorm'], (int, float)) else r['slopeRaw']

    checked = 0
    for x in rows:
        if x['Light #'] != 3:
            continue
        assert x['Dark #'] == 4 and x['Sample'] == 'A'
        sig = str(x['Signal'])
        light, dark = regs[(3, sig)], regs[(4, sig)]
        if sig in cal:
            s = cal[sig]
        elif sig == ex['cal_signals'][1]:
            # fitted calibration slope: take it from the Calibration sheet
            _, crow = _table(ex['an_wb']['Calibration'])
            s = [c for c in crow if str(c['Signal']) == sig][0]['Slope a (target unit per signal unit)']
        else:
            s = 1.0
        net, resp = base(light) * s, base(dark) * s
        assert x['Net per sample factor'] == pytest.approx(net / 2.0, rel=1e-9, abs=0)
        assert x['Resp. per sample factor'] == pytest.approx(resp / 2.0, rel=1e-9, abs=0)
        assert x['Gross per sample factor'] == pytest.approx((net - resp) / 2.0, rel=1e-9, abs=0)
        checked += 1
    assert checked == len(ex['yfields'])
    # the dark interval itself is normalised by its own sample (B, factor 5) in Rates_long
    _, rl = _table(ex['an_wb']['Rates_long'])
    sig = str(ex['yfields'][2])
    r4 = [r for r in rl if r['Interval #'] == 4 and str(r['Signal']) == sig and r['Quantity'] == 'Rate per sample factor'][0]
    assert r4['Sample'] == 'B'
    assert r4['Value'] == pytest.approx(base(regs[(4, sig)]) / 5.0, rel=1e-9, abs=0)


# ── 4. layout snapshot ───────────────────────────────────────────────────────

def _layout(wb, raw):
    out = []
    for ws in wb.worksheets:
        if ws.title == 'Info':
            out.append({'sheet': 'Info', 'keys': [r[0] for r in ws.iter_rows(min_row=2, values_only=True)]})
        elif ws._images:
            out.append({'sheet': ws.title, 'images': len(ws._images)})
        elif ws.title == 'Charts':
            z = zipfile.ZipFile(io.BytesIO(raw))
            out.append({'sheet': ws.title, 'charts': len([n for n in z.namelist() if n.startswith('xl/charts/chart')])})
        else:
            rows = list(ws.iter_rows(values_only=True))
            out.append({'sheet': ws.title, 'headers': list(rows[0]), 'rows': len(rows) - 1})
    return out


def test_layout_snapshot(exports):
    current = {}
    for name in SCENARIOS:
        ex = exports(name)
        current[name] = {'data': _layout(ex['data_wb'], ex['data_raw']), 'analyzed': _layout(ex['an_wb'], ex['an_raw'])}
    if os.environ.get('MIMS_UPDATE_LAYOUT') == '1' or not LAYOUT_PATH.exists():
        LAYOUT_PATH.write_text(json.dumps(current, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
    expected = json.loads(LAYOUT_PATH.read_text(encoding='utf-8'))
    assert current == expected
