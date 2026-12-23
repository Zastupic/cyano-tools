"""
Light-curves Excel export on the shared builder (export redesign, Phase 2 + Phase 3 extras).

Layout: .claude/docs/export_format.md, section 3 "Light curves". The workbook is built
in memory by /api/lc_export (build_lc_export_spec → xlsx_export.build_workbook).

* Pins: every number of the pre-redesign export (tests/golden/lightcurves_export_baseline.json,
  downloaded from the real UI with groups A/B) must still be in the new workbook.
* Layout snapshot: sheet names, headers and row counts (tests/golden/lightcurves_export_layout.json).
  Regenerate after an intended layout change with UPDATE_GOLDEN=1.
* Content: xlsx == API values; group statistics recomputed with `statistics`;
  ETR_fit_curve == the Platt model evaluated (independently, here) with the exported
  parameters; 'n.d.' vs blank; strict workbook checker.
"""

import base64
import copy
import io
import json
import math
import os
import re
import statistics
import zipfile

import numpy as np
import openpyxl
import pytest

from export_test_utils import EXAMPLES, upload_files
from xlsx_checks import ND, check_workbook

pytestmark = pytest.mark.lightcurves

GOLDEN = os.path.join(os.path.dirname(__file__), 'golden')
BASELINE = os.path.join(GOLDEN, 'lightcurves_export_baseline.json')
LAYOUT = os.path.join(GOLDEN, 'lightcurves_export_layout.json')

WIDE_SHEETS = ['Ft', 'Fm', 'YII', 'ETR_measured', 'ETR_used_for_fit', 'ETR_fitted', 'NPQ',
               'qP', 'qN', 'ETR_fit_curve', 'Group_ETR', 'Raw_fluorescence']
SUMMARY_SHEETS = ['Group_summary']
FIT_KEYS = {  # Fit_parameters header → lc_process params key
    'α': 'alpha', 'SE(α)': 'alpha_se', 'β': 'beta', 'SE(β)': 'beta_se',
    'ETRmax measured (µmol e⁻ m⁻² s⁻¹)': 'etr_max_measured',
    'ETRmax α/β (µmol e⁻ m⁻² s⁻¹)': 'etr_max_from_ab',
    'ETRmPot (µmol e⁻ m⁻² s⁻¹)': 'etr_mpot', 'SE(ETRmPot) (µmol e⁻ m⁻² s⁻¹)': 'etr_mpot_se',
    'Ik (µmol photons m⁻² s⁻¹)': 'ik', 'Ib (µmol photons m⁻² s⁻¹)': 'ib',
    'R²': 'r2', 'n points': 'n_fit_points',
}
STEP_KEYS = {  # Steps_long header → lc_process step_data key
    'Ft (a.u.)': 'ft', 'Fm′ (a.u.)': 'fm', 'Y(II)': 'qy',
    'rETR (µmol e⁻ m⁻² s⁻¹)': 'etr_measured',
    'rETR used in fit (µmol e⁻ m⁻² s⁻¹)': 'etr_for_fit',
    'rETR fitted (µmol e⁻ m⁻² s⁻¹)': 'etr_fitted',
    'NPQ': 'npq', 'qP': 'qp', 'qN': 'qn',
}
GROUP_PARAM_LABELS = ['α', 'β', 'ETRmax measured', 'ETRmax α/β', 'ETRmPot', 'Ik', 'Ib']


# ── helpers ─────────────────────────────────────────────────────────────────────

@pytest.fixture(scope='module')
def processed(client):
    d = os.path.join(EXAMPLES, 'light_curves')
    files = sorted(os.path.join(d, f) for f in os.listdir(d) if f.endswith('.txt'))
    proc = upload_files(client, '/api/lc_process', 'light_curve_files', files,
                        extra_fields={'fluorometer': 'AquaPen', 'protocol': 'LC3',
                                      'etr_max_factor': '10', 'negative_etr_mode': 'clip_zero'})
    assert proc.status_code == 200, proc.data[:300]
    return proc.get_json()


def _grouped(payload):
    """Same grouping as the baseline download: first 4 files 'A', the rest 'B'."""
    p = copy.deepcopy(payload)
    p['groups'] = {f: ('A' if i < 4 else 'B') for i, f in enumerate(p['files'])}
    p['methods_text'] = 'Methods paragraph one.\n\nMethods paragraph two.'
    return p


def _export(client, payload):
    resp = client.post('/api/lc_export', json=payload)
    assert resp.status_code == 200, resp.data[:300]
    j = resp.get_json()
    assert j['status'] == 'success' and 'xlsx_path' not in j
    raw = base64.b64decode(j['xlsx_b64'])
    return j['filename'], openpyxl.load_workbook(io.BytesIO(raw)), raw


def _records(ws):
    rows = list(ws.iter_rows(values_only=True))
    return [dict(zip(rows[0], r)) for r in rows[1:]]


@pytest.fixture(scope='module')
def grouped_export(client, processed):
    payload = _grouped(processed)
    name, wb, raw = _export(client, payload)
    return payload, name, wb, raw


def _close(a, b, tol=1e-9):
    if isinstance(b, str) or isinstance(a, str):
        return a == b
    return a == pytest.approx(b, rel=tol, abs=tol)


# ── 1. pins: every number of the old export is still there ──────────────────────

# old sheet → new sheet holding the same numbers
SHEET_MAP = {
    'Parameters': 'Fit_parameters', 'Group_Samples': 'Fit_parameters',
    'Group_Statistics': 'Group_summary',
    'ETR_measured': 'ETR_measured', 'ETR_used_for_fit': 'ETR_used_for_fit',
    'ETR_fitted': 'ETR_fitted', 'Ft': 'Ft', 'Fm': 'Fm', 'QY': 'YII', 'NPQ': 'NPQ',
    'qP': 'qP', 'qN': 'qN', 'Raw_fluorescence': 'Raw_fluorescence',
}
# The old group sheets rounded to 6 decimals; every other value was stored as computed.
SHEET_TOL = {'Group_Statistics': 6e-7, 'Group_Samples': 6e-7}
# Intended changes, with the reason:
#   Raw_fluorescence column A held time in µs; the new sheet holds seconds (plan: "Raw_fluorescence
#   in seconds") → the pinned value / 1e6 must be in the Time (s) column.
SCALED_COLUMNS = {('Raw_fluorescence', 'A'): 1e-6}


def _numbers(ws):
    return np.array(sorted(v for row in ws.iter_rows(values_only=True) for v in row
                           if isinstance(v, (int, float)) and not isinstance(v, bool)))


def _present(arr, v, tol):
    i = np.searchsorted(arr, v)
    near = [arr[j] for j in (i - 1, i) if 0 <= j < len(arr)]
    return any(abs(x - v) <= tol + 1e-12 * abs(v) for x in near)


def test_every_pinned_number_survives(grouped_export):
    _, _, wb, _ = grouped_export
    base = json.load(open(BASELINE, encoding='utf-8'))
    assert set(base['numbers']) <= set(SHEET_MAP), set(base['numbers']) - set(SHEET_MAP)
    cache = {}
    missing, checked = [], 0
    for old_sheet, cells in base['numbers'].items():
        new_sheet = SHEET_MAP[old_sheet]
        arr = cache.setdefault(new_sheet, _numbers(wb[new_sheet]))
        tol = SHEET_TOL.get(old_sheet, 1e-12)
        for coord, v in cells.items():
            col = re.match(r'[A-Z]+', coord).group()
            v = v * SCALED_COLUMNS.get((old_sheet, col), 1)
            checked += 1
            if not _present(arr, v, tol):
                missing.append(f'{old_sheet}!{coord}={v} not in {new_sheet}')
    assert checked == 1094
    assert not missing, '\n'.join(missing[:20])


# ── 2. layout snapshot ─────────────────────────────────────────────────────────

def _layout(wb):
    out = []
    for ws in wb.worksheets:
        header = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))] if ws.max_row else []
        out.append({'sheet': ws.title, 'header': header, 'rows': ws.max_row})
    return out


def test_layout_snapshot(grouped_export):
    _, _, wb, _ = grouped_export
    got = _layout(wb)
    if os.environ.get('UPDATE_GOLDEN') == '1':
        with open(LAYOUT, 'w', encoding='utf-8') as fh:
            json.dump({'_about': 'Light-curves export layout (example data, groups A/B, no chart '
                                 'images). Regenerate with UPDATE_GOLDEN=1 after an intended change.',
                       'layout': got}, fh, indent=1, ensure_ascii=False)
    want = json.load(open(LAYOUT, encoding='utf-8'))['layout']
    assert [s['sheet'] for s in got] == [s['sheet'] for s in want]
    for g, w in zip(got, want):
        assert g == w, f"layout of sheet {g['sheet']} changed"


# ── 3. standard + file name ────────────────────────────────────────────────────

def test_strict_checker_grouped(grouped_export):
    _, name, wb, _ = grouped_export
    problems = check_workbook(wb, level='strict', wide_sheets=WIDE_SHEETS,
                              summary_sheets=SUMMARY_SHEETS)
    assert not problems, '\n'.join(problems)
    assert wb.sheetnames == ['Info', 'Fit_parameters', 'Steps_long', 'Ft', 'Fm', 'YII',
                             'ETR_measured', 'ETR_used_for_fit', 'ETR_fitted', 'NPQ', 'qP', 'qN',
                             'ETR_fit_curve', 'Group_ETR', 'Group_summary', 'Raw_fluorescence',
                             'Methods', 'Charts']
    assert re.fullmatch(r'lightcurves_lc3_white_light_999_ue_m-2_s-1_\d{4}-\d{2}-\d{2}_\d{4}\.xlsx',
                        name), name


def test_strict_checker_without_groups(client, processed):
    _, wb, _ = _export(client, processed)
    problems = check_workbook(wb, level='strict', wide_sheets=WIDE_SHEETS,
                              summary_sheets=SUMMARY_SHEETS)
    assert not problems, '\n'.join(problems)
    fit = _records(wb['Fit_parameters'])
    assert all(r['Group'] is None for r in fit)
    summary = _records(wb['Group_summary'])
    assert [r['Group'] for r in summary] == ['Ungrouped']
    assert summary[0]['α n'] == len(processed['files'])


def test_client_file_name_and_export_time_are_used(client, processed):
    p = dict(processed, filename='lightcurves_my run_2026-01-02_0304.xlsx',
             exported='2026-01-02 03:04')
    name, wb, _ = _export(client, p)
    assert name == 'lightcurves_my_run_2026-01-02_0304.xlsx'
    info = {r[0]: r[1] for r in wb['Info'].iter_rows(values_only=True)}
    assert info['Exported'] == '2026-01-02 03:04'
    assert info['Tool'] == 'lightcurves' and info['Protocol'] == 'LC3'
    assert info['Negative-ETR mode'].startswith('clip_zero')
    assert info['ETR factor'] == 10


# ── 4. content: xlsx == API values ──────────────────────────────────────────────

def test_fit_parameters_equal_api(grouped_export):
    payload, _, wb, _ = grouped_export
    rows = _records(wb['Fit_parameters'])
    groups = payload['groups']
    want_order = [f for f in payload['files'] if groups[f] == 'A'] + \
                 [f for f in payload['files'] if groups[f] == 'B']
    assert [r['Sample'] for r in rows] == want_order
    for r in rows:
        p = payload['params'][r['Sample']]
        assert r['Group'] == groups[r['Sample']]
        assert r['File'].lower().startswith(r['Sample']) and r['File'].endswith('.txt')
        for header, key in FIT_KEYS.items():
            want = p[key] if p[key] is not None else ND
            assert _close(r[header], want), (r['Sample'], header)
        assert 0 < r['R²'] <= 1
        assert r['n points'] == len(payload['light_intensities'])


def test_steps_long_and_wide_sheets_equal_api(grouped_export):
    payload, _, wb, _ = grouped_export
    rows = _records(wb['Steps_long'])
    par = payload['light_intensities']
    assert len(rows) == len(payload['files']) * len(par)
    for r in rows:
        sd = payload['step_data'][r['Sample']]
        i = r['Step'] - 1
        assert r['PAR (µmol photons m⁻² s⁻¹)'] == par[i]
        for header, key in STEP_KEYS.items():
            assert _close(r[header], sd[key][i]), (r['Sample'], r['Step'], header)
        if sd['etr_measured'][i] < 0:
            assert 'clipped' in r['QC note']
    # plot-ready sheets carry the same values
    for sheet, key in (('ETR_measured', 'etr_measured'), ('YII', 'qy'), ('Fm', 'fm'), ('qN', 'qn')):
        for r in _records(wb[sheet]):
            for f in payload['files']:
                assert _close(r[f], payload['step_data'][f][key][r['Step'] - 1]), (sheet, f)


def test_raw_fluorescence_in_seconds(grouped_export):
    payload, _, wb, _ = grouped_export
    rows = _records(wb['Raw_fluorescence'])
    assert [r['Time (s)'] for r in rows] == pytest.approx([t / 1e6 for t in payload['raw_time_us']])
    f = payload['files'][0]
    assert [r[f] for r in rows] == payload['raw_curves'][f]


# ── 5. group statistics recomputed independently ───────────────────────────────

def test_group_summary_recomputed(grouped_export):
    _, _, wb, _ = grouped_export
    fit = _records(wb['Fit_parameters'])
    summary = _records(wb['Group_summary'])
    assert [r['Group'] for r in summary] == ['A', 'B']
    checked = 0
    for row in summary:
        members = [r for r in fit if r['Group'] == row['Group']]
        for label in GROUP_PARAM_LABELS:
            col = next(h for h in fit[0] if h == label or h.startswith(label + ' ('))
            unit = col[len(label):]
            vals = [r[col] for r in members if isinstance(r[col], (int, float))]
            assert row[f'{label} n'] == len(vals)
            assert row[f'{label} mean{unit}'] == pytest.approx(statistics.mean(vals), rel=1e-12)
            assert row[f'{label} SD{unit}'] == pytest.approx(statistics.stdev(vals), rel=1e-12)
            assert row[f'{label} SEM{unit}'] == pytest.approx(
                statistics.stdev(vals) / math.sqrt(len(vals)), rel=1e-12)
            checked += 1
    assert checked == 2 * len(GROUP_PARAM_LABELS)


def test_group_etr_recomputed(grouped_export):
    _, _, wb, _ = grouped_export
    steps = _records(wb['Steps_long'])
    etr = 'rETR (µmol e⁻ m⁻² s⁻¹)'
    for row in _records(wb['Group_ETR']):
        for g in ('A', 'B'):
            vals = [r[etr] for r in steps if r['Group'] == g and r['Step'] == row['Step']]
            assert row[f'{g} mean {etr[5:]}'] == pytest.approx(statistics.mean(vals), rel=1e-12)
            assert row[f'{g} SD {etr[5:]}'] == pytest.approx(statistics.stdev(vals), rel=1e-12)


# ── 6. ETR_fit_curve == model with the exported parameters ──────────────────────

def _platt(par, etr_mpot, alpha, beta):          # independent of website/light_curves_analysis.py
    par = np.asarray(par, dtype=float)
    return etr_mpot * (1 - np.exp(-alpha * par / etr_mpot)) * np.exp(-beta * par / etr_mpot)


def test_fit_curve_is_model_with_exported_parameters(grouped_export):
    payload, _, wb, _ = grouped_export
    fit = {r['Sample']: r for r in _records(wb['Fit_parameters'])}
    curve = _records(wb['ETR_fit_curve'])
    par = [r['PAR (µmol photons m⁻² s⁻¹)'] for r in curve]
    assert len(par) == 101 and par[0] == 0 and par[-1] == max(payload['light_intensities'])
    for f, p in fit.items():
        want = _platt(par, p['ETRmPot (µmol e⁻ m⁻² s⁻¹)'], p['α'], p['β'])
        np.testing.assert_allclose([r[f] for r in curve], want, rtol=1e-12, atol=1e-12)
        # at the measured PAR steps the curve is the fitted rETR of Steps_long
        fitted = payload['step_data'][f]['etr_fitted']
        at_steps = _platt(payload['light_intensities'], p['ETRmPot (µmol e⁻ m⁻² s⁻¹)'], p['α'], p['β'])
        np.testing.assert_allclose(at_steps, fitted, rtol=1e-6, atol=1e-6)


# ── 7. native charts ───────────────────────────────────────────────────────────

def test_native_charts(grouped_export):
    _, _, _, raw = grouped_export
    z = zipfile.ZipFile(io.BytesIO(raw))
    charts = sorted(n for n in z.namelist() if re.fullmatch(r'xl/charts/chart\d+\.xml', n))
    assert len(charts) == 2
    group_chart = z.read(charts[0]).decode('utf-8')
    assert 'errBars' in group_chart and "'Group_ETR'!" in group_chart
    n_series = lambda xml: len(re.findall(r'<(?:c:)?ser>', xml))
    assert n_series(group_chart) == 2                              # groups A and B
    fit_chart = z.read(charts[1]).decode('utf-8')
    assert "'ETR_fit_curve'!" in fit_chart and n_series(fit_chart) == 7


def test_chart_images_are_kept(client, processed):
    png = ('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk'
           '+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==')
    _, wb, _ = _export(client, dict(processed, charts=[{'title': 'ETR Curves', 'data_url': png}]))
    assert wb.sheetnames[-1] == 'Chart_images'
    assert len(wb['Chart_images']._images) == 1


# ── 8. n.d. vs blank ───────────────────────────────────────────────────────────

def test_nd_and_blank_rules(client, processed):
    p = copy.deepcopy(processed)
    f0, f1 = p['files'][0], p['files'][1]
    # β ≈ 0: Ib undefined; SEs not determinable (singular covariance → None from the API)
    p['params'][f0].update(ib=None, beta_se=None, no_photoinhibition=True)
    # a step whose Fm′ could not be read
    for k in ('fm', 'qy', 'etr_measured', 'etr_for_fit', 'npq', 'qp', 'qn'):
        p['step_data'][f1][k][2] = None
    _, wb, _ = _export(client, p)
    assert not check_workbook(wb, level='strict', wide_sheets=WIDE_SHEETS,
                              summary_sheets=SUMMARY_SHEETS)
    fit = {r['Sample']: r for r in _records(wb['Fit_parameters'])}
    assert fit[f0]['Ib (µmol photons m⁻² s⁻¹)'] == ND and fit[f0]['SE(β)'] == ND
    assert 'no photoinhibition' in fit[f0]['QC flags']
    assert 'standard errors not determinable' in fit[f0]['QC flags']
    step = next(r for r in _records(wb['Steps_long']) if r['Sample'] == f1 and r['Step'] == 3)
    assert step['Fm′ (a.u.)'] == ND and step['NPQ'] == ND
    assert 'missing' in step['QC note']
    assert next(r for r in _records(wb['Fm']) if r['Step'] == 3)[f1] == ND


def test_positive_only_excluded_steps_are_blank(client):
    d = os.path.join(EXAMPLES, 'light_curves')
    files = sorted(os.path.join(d, f) for f in os.listdir(d) if f.endswith('.txt'))
    proc = upload_files(client, '/api/lc_process', 'light_curve_files', files,
                        extra_fields={'fluorometer': 'AquaPen', 'protocol': 'LC3',
                                      'etr_max_factor': '10', 'negative_etr_mode': 'positive_only'})
    assert proc.status_code == 200
    payload = proc.get_json()
    _, wb, _ = _export(client, payload)
    assert not check_workbook(wb, level='strict', wide_sheets=WIDE_SHEETS,
                              summary_sheets=SUMMARY_SHEETS)
    excluded = [r for r in _records(wb['Steps_long']) if r['rETR (µmol e⁻ m⁻² s⁻¹)'] <= 0]
    assert excluded, 'example data has no rETR ≤ 0 step'
    for r in excluded:
        assert r['rETR used in fit (µmol e⁻ m⁻² s⁻¹)'] is None          # not applicable
        assert 'excluded' in r['QC note']
    fit = {r['Sample']: r for r in _records(wb['Fit_parameters'])}
    for f in payload['files']:
        n_used = sum(1 for v in payload['step_data'][f]['etr_measured'] if v > 0)
        assert fit[f]['n points'] == n_used
