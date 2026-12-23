"""
OJIP export layout (website/ojip_export.py) — server side, no browser.

The browser tests (tests/e2e/test_ojip_export.py) check the real downloads; these tests
pin the rules of the layout on small hand-made export models:
n.d. vs blank, Status, group statistics (independent recomputation), ΔVt, CSV == the
Parameters sheet, the pre-redesign request shape, and that nothing is written to disk.
"""

import base64
import csv
import io
import math
import os
import statistics
import sys

import openpyxl
import pytest

sys.path.insert(0, os.path.dirname(__file__))
from xlsx_checks import check_workbook          # noqa: E402

from website import UPLOAD_FOLDER               # noqa: E402
from website.ojip_export import build_csv, build_spec, build_xlsx, legacy_to_export  # noqa: E402

pytestmark = pytest.mark.ojip

ND = 'n.d.'
TIME = [0.01, 0.1, 1.0, 10.0, 100.0]


def _model(**over):
    vt = {
        's1': [0.0, 0.10, 0.40, 0.70, 1.0],
        's2': [0.0, 0.12, 0.44, 0.72, 1.0],
        's3': [0.0, 0.20, 0.50, None, 1.0],
        's4': [0.0, 0.30, 0.60, 0.90, 1.0],
    }
    names = list(vt)
    model = {
        'mode': 'multi', 'dataset': 'unit',
        'info': [['Instrument', 'Aquapen']],
        'group_definition': 'test groups',
        'params': [{'key': 'FVFM', 'label': 'Fv/Fm (φP₀)', 'nd': True},
                   {'key': 'FJ_time_user_ms', 'label': 't(FJ)', 'unit': 'ms', 'nd': True},
                   {'key': 'dip_IP_amplitude', 'label': 'Dip I-P amplitude', 'nd': False}],
        'quality': [{'key': 'fit_r2', 'label': 'R²', 'nd': False}],
        'timing': [{'key': 'FJ_ref', 'label': 'FJ detection'}],
        'samples': [
            {'Group': 'WT', 'Sample': 's1', 'File': 'f.txt', '#': 1,
             'values': {'FVFM': 0.80, 'FJ_time_user_ms': 2.0, 'dip_IP_amplitude': None,
                        'fit_r2': 0.99}, 'timing': {'FJ_ref': 'D2 zero'}},
            {'Group': 'mut', 'Sample': 's3', 'File': 'f.txt', '#': 3,
             'values': {'FVFM': 0.70, 'FJ_time_user_ms': None, 'dip_IP_amplitude': 0.01,
                        'fit_r2': 0.98}, 'timing': {'FJ_ref': 'not detected'},
             'qc': ['FJ not detected']},
            {'Group': 'WT', 'Sample': 's2', 'File': 'f.txt', '#': 2,
             'values': {'FVFM': 0.84, 'FJ_time_user_ms': 2.5, 'dip_IP_amplitude': None,
                        'fit_r2': None}, 'timing': {'FJ_ref': 'D2 zero'}},
            {'Group': 'mut', 'Sample': 's4', 'File': 'f.txt', '#': 4,
             'values': {'FVFM': 0.66, 'FJ_time_user_ms': 3.0, 'fit_r2': 0.97},
             'timing': {'FJ_ref': 'fixed'}},
            {'Group': 'mut', 'Sample': 'bad', 'File': 'f.txt', '#': 5, 'error': 'fit failed, retry'},
        ],
        'curve_sheets': [{'name': 'OJIP_norm', 'aoa': [['time_ms'] + names] + [
            [t] + [('' if vt[n][i] is None else vt[n][i]) for n in names]
            for i, t in enumerate(TIME)]}],
        'curve_groups': ['WT', 'WT', 'mut', 'mut'],
        'dvt_control': 'WT',
        'methods_text': 'line 1\nline 2',
    }
    model.update(over)
    return model, vt


def _wb(model):
    buf, name = build_xlsx(model)
    return openpyxl.load_workbook(buf), name


def _table(ws):
    rows = list(ws.iter_rows(values_only=True))
    return list(rows[0]), [dict(zip(rows[0], r)) for r in rows[1:]]


def test_layout_passes_strict_checker():
    model, _ = _model()
    wb, name = _wb(model)
    assert name.startswith('ojip_unit_') and name.endswith('.xlsx')
    assert wb.sheetnames == ['Info', 'Parameters', 'Timing_detection', 'Group_summary',
                             'Group_long', 'OJIP_norm', 'Group_curves_norm', 'dVt_vs_control',
                             'Methods', 'Charts']
    problems = check_workbook(wb, level='strict',
                              wide_sheets=['OJIP_norm', 'Group_curves_norm', 'dVt_vs_control'],
                              summary_sheets=['Group_summary', 'Group_long'])
    assert problems == []


def test_parameters_ids_first_nd_blank_and_status():
    model, _ = _model()
    wb, _ = _wb(model)
    hdr, rows = _table(wb['Parameters'])
    assert hdr == ['Group', 'Sample', 'File', '#', 'Fv/Fm (φP₀)', 't(FJ) (ms)',
                   'Dip I-P amplitude', 'R²', 'Status']
    # ordered by group (first appearance), then analysis order
    assert [r['Sample'] for r in rows] == ['s1', 's2', 's3', 's4', 'bad']
    by = {r['Sample']: r for r in rows}
    assert by['s3']['t(FJ) (ms)'] == ND                     # should exist → n.d.
    assert by['s3']['Status'] == 'OK; FJ not detected'      # … with the reason
    assert by['s1']['Dip I-P amplitude'] is None            # not applicable → blank
    assert by['s2']['R²'] is None                           # nd: False → blank
    assert by['s1']['Status'] == 'OK'
    bad = by['bad']
    assert bad['Status'] == 'ERROR: fit failed, retry'
    assert all(bad[h] == ND for h in hdr[4:-1])             # failed curve: every value n.d.
    hdr_t, rows_t = _table(wb['Timing_detection'])
    assert hdr_t == ['Group', 'Sample', 'File', 'FJ detection']
    assert [r['FJ detection'] for r in rows_t] == ['D2 zero', 'D2 zero', 'not detected', 'fixed', ND]


def test_group_summary_recomputed_independently():
    model, _ = _model()
    wb, _ = _wb(model)
    _, params = _table(wb['Parameters'])
    _, summ = _table(wb['Group_summary'])
    for row in summ:
        vals = [r['Fv/Fm (φP₀)'] for r in params
                if r['Group'] == row['Group'] and isinstance(r['Fv/Fm (φP₀)'], float)]
        assert row['Fv/Fm (φP₀) n'] == len(vals)
        assert row['Fv/Fm (φP₀) mean'] == pytest.approx(statistics.mean(vals), rel=1e-12)
        assert row['Fv/Fm (φP₀) SD'] == pytest.approx(statistics.stdev(vals), rel=1e-12)
    _, long_rows = _table(wb['Group_long'])
    wt = next(r for r in long_rows if r['Group'] == 'WT' and r['Parameter'] == 't(FJ) (ms)')
    assert wt['n'] == 2 and wt['Mean'] == pytest.approx(2.25)


def test_group_curves_and_dvt_recomputed_independently():
    model, vt = _model()
    wb, _ = _wb(model)
    _, gc = _table(wb['Group_curves_norm'])
    _, dvt = _table(wb['dVt_vs_control'])
    groups = {'WT': ['s1', 's2'], 'mut': ['s3', 's4']}
    for i, t in enumerate(TIME):
        assert gc[i]['time_ms'] == t and dvt[i]['time_ms'] == t
        means = {}
        for g, members in groups.items():
            xs = [vt[s][i] for s in members if vt[s][i] is not None]
            means[g] = statistics.mean(xs)
            assert gc[i][f'{g} mean'] == pytest.approx(means[g], rel=1e-12, abs=1e-15)
            assert gc[i][f'{g} SD'] == pytest.approx(statistics.stdev(xs) if len(xs) > 1 else 0,
                                                     rel=1e-12, abs=1e-15)
        for g, members in groups.items():
            for s in members:
                got = dvt[i][f'{s} [{g}]']
                if vt[s][i] is None:
                    assert got is None
                else:
                    assert got == pytest.approx(vt[s][i] - means['WT'], abs=1e-15)
    info = {r[0]: r[1] for r in wb['Info'].iter_rows(values_only=True)}
    assert info['dVt control group'] == 'WT'


def test_no_dvt_without_control_and_no_group_sheets_without_groups():
    model, _ = _model(dvt_control='')
    wb, _ = _wb(model)
    assert 'dVt_vs_control' not in wb.sheetnames and 'Group_curves_norm' in wb.sheetnames
    model, _ = _model()
    for s in model['samples']:
        s['Group'] = None
    model['curve_groups'] = [None] * 4
    wb, _ = _wb(model)
    assert not [n for n in wb.sheetnames if n.startswith(('Group', 'dVt', 'Charts'))]


def test_native_charts():
    model, _ = _model()
    wb, _ = _wb(model)
    charts = wb['Charts']._charts
    assert len(charts) == 2       # mean Vt curve (log x, SD bars) + Fv/Fm bar chart
    curve = charts[0]
    assert curve.x_axis.scaling.logBase == 10
    assert all(s.errBars is not None for s in curve.series)


def test_csv_has_the_parameters_columns():
    model, _ = _model()
    text, name = build_csv(model)
    assert text.startswith('\ufeff') and name.endswith('.csv')
    rows = list(csv.reader(io.StringIO(text[1:])))
    wb, _ = _wb(model)
    sheet = [list(r) for r in wb['Parameters'].iter_rows(values_only=True)]
    assert rows[0] == sheet[0]
    for got, want in zip(rows[1:], sheet[1:]):
        assert len(got) == len(want)
        for g, w in zip(got, want):
            if isinstance(w, (int, float)):
                assert float(g) == w
            else:
                assert g == ('' if w is None else w)
    assert '"OK; FJ not detected"' in text            # text fields are quoted


def test_repeated_sample_names_match_the_curve_columns():
    """Two curves with the same name (OJIP Imaging: same line, two wells): the curve
    sheets head them 'x' and 'x (2)' in curve order (#). Parameters, Timing_detection
    and the CSV must use the same labels, so every row can be matched to its column."""
    model, _ = _model()
    for s, name in zip(model['samples'], ['dup', 'dup', 's2', 's4']):   # #1, #3, #2, #4
        s['Sample'] = name
    model['curve_sheets'][0]['aoa'][0] = ['time_ms', 'dup', 's2', 'dup', 's4']
    wb, _ = _wb(model)
    _, params = _table(wb['Parameters'])
    by_num = {r['#']: r['Sample'] for r in params}
    assert by_num[1] == 'dup' and by_num[3] == 'dup (2)'
    curve_hdr = [c.value for c in next(wb['OJIP_norm'].iter_rows(max_row=1))][1:]
    assert set(by_num[n] for n in (1, 2, 3, 4)) == set(curve_hdr)
    _, timing = _table(wb['Timing_detection'])
    assert [r['Sample'] for r in timing] == [r['Sample'] for r in params]
    text, _ = build_csv(model)
    assert '"dup (2)"' in text


def test_legacy_payload_is_mapped():
    payload = {
        'file_stem': 'old', 'charts': [],
        'params_table': {'header': ['Sample', 'Fv/Fm', 'FJ detection'],
                         'rows': [['a.csv', 0.78, 'D2 min'], ['b.csv', 0.81, 'fixed 2.0 ms']]},
        'group_export': {'samples': [{'sample': 'a.csv', 'group': 'WT'},
                                     {'sample': 'b.csv', 'group': 'Mut'}]},
    }
    wb, _ = _wb(legacy_to_export(payload))
    hdr, rows = _table(wb['Parameters'])
    assert hdr == ['Group', 'Sample', 'File', '#', 'Fv/Fm', 'Status']
    assert [r['Fv/Fm'] for r in rows] == [0.78, 0.81]
    assert 'FJ detection' in _table(wb['Timing_detection'])[0]
    assert 'Group_summary' in wb.sheetnames


def test_endpoint_returns_inline_and_writes_nothing(client):
    model, _ = _model()
    before = set(os.listdir(UPLOAD_FOLDER)) if os.path.isdir(UPLOAD_FOLDER) else set()
    j = client.post('/api/ojip_add_charts', json={'export': model}).get_json()
    assert j['status'] == 'success' and 'xlsx_path' not in j
    wb = openpyxl.load_workbook(io.BytesIO(base64.b64decode(j['xlsx_b64'])))
    assert 'Parameters' in wb.sheetnames
    c = client.post('/api/ojip_add_charts', json={'export': model, 'format': 'csv'}).get_json()
    assert c['status'] == 'success' and c['filename'].endswith('.csv')
    after = set(os.listdir(UPLOAD_FOLDER)) if os.path.isdir(UPLOAD_FOLDER) else set()
    assert after == before


def test_bad_model_is_a_400(client):
    resp = client.post('/api/ojip_add_charts', json={'export': {'params': ['x', 'x'],
                                                                 'samples': [{'Sample': 'a'}]}})
    assert resp.status_code == 400 and resp.get_json()['status'] == 'error'


def test_dead_batch_endpoint_is_gone(client):
    assert client.post('/api/ojip_export_batch', json={}).status_code == 404


def test_build_spec_keeps_full_precision():
    model, _ = _model()
    model['samples'][0]['values']['FVFM'] = 0.123456789012345
    spec = build_spec(model)
    params = next(s for s in spec['sheets'] if s['name'] == 'Parameters')
    assert any(math.isclose(r.get('p:FVFM') or 0, 0.123456789012345, rel_tol=0, abs_tol=0)
               for r in params['rows'] if isinstance(r.get('p:FVFM'), float))
