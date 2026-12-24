"""
Tests for the shared workbook checker (tests/xlsx_checks.py) and the baseline
guard on the server-built exports of slow kinetics, light curves and OJIP.
"""

import base64
import io
import os

import openpyxl
import pytest

from export_test_utils import EXAMPLES, upload_files as _upload_files
from xlsx_checks import ND, check_workbook

pytestmark = pytest.mark.infrastructure


# ── checker self-tests ──────────────────────────────────────────────────────────

def _good_wb():
    wb = openpyxl.Workbook()
    info = wb.active
    info.title = 'Info'
    for row in (['Key', 'Value'], ['Tool', 'Slow kinetics'], ['SD', 'sample SD (n-1)']):
        info.append(row)
    ws = wb.create_sheet('Parameters_by_pulse')
    ws.append(['Pulse', 'Time (s)', 'Group', 'Sample', 'NPQ', 'QC note'])
    ws.append(['Lss', 66.9, 'WT', 's1', 0.41, None])
    ws.append(['Lss', 66.9, 'WT', 's2', ND, 'Fm′ not saturated'])
    ws.append(['Lss', 66.9, 'mut', 's3', 0.52, None])
    ws.freeze_panes = 'E2'
    ws.auto_filter.ref = ws.dimensions
    plot = wb.create_sheet('NPQ')
    plot.append(['Time (s)', 's1', 's2'])
    plot.append([66.9, 0.41, ND])
    plot.freeze_panes = 'B2'
    plot.auto_filter.ref = plot.dimensions
    return wb


def test_good_workbook_passes_strict():
    assert check_workbook(_good_wb(), 'strict', wide_sheets=('NPQ',)) == []


@pytest.mark.parametrize('mutate, expected', [
    (lambda wb: wb['Parameters_by_pulse'].cell(2, 5, '0.41'), 'numbers stored as text'),
    (lambda wb: wb['Parameters_by_pulse'].cell(2, 5, ''), 'empty-string cells'),
    (lambda wb: wb['Parameters_by_pulse'].cell(2, 5, 'ERROR: fit'), 'text in numeric column'),
    (lambda wb: wb['Parameters_by_pulse'].insert_rows(3), 'blank rows inside table'),
    (lambda wb: wb['Parameters_by_pulse'].merge_cells('A2:A3'), 'merged cells'),
    (lambda wb: wb['Parameters_by_pulse'].cell(2, 1, '====='), 'formula cells'),
    (lambda wb: wb['Parameters_by_pulse'].cell(1, 2, 'Pulse'), 'duplicate headers'),
    (lambda wb: setattr(wb['Parameters_by_pulse'], 'freeze_panes', None), 'not frozen'),
    (lambda wb: wb['Parameters_by_pulse'].delete_cols(3), "missing ID columns ['Group']"),
    (lambda wb: wb.move_sheet('Info', offset=1), "first sheet must be 'Info'"),
    (lambda wb: wb.create_sheet('x' * 32), 'invalid sheet name'),
])
def test_checker_catches_each_defect(mutate, expected):
    wb = _good_wb()
    mutate(wb)
    problems = check_workbook(wb, 'strict', wide_sheets=('NPQ',))
    assert any(expected in p for p in problems), problems


def test_nd_is_allowed_but_numeric_text_is_not_even_in_baseline():
    wb = _good_wb()
    assert check_workbook(wb, 'baseline') == []
    wb['NPQ'].cell(2, 2, '0.41')
    assert any('numbers stored as text' in p for p in check_workbook(wb, 'baseline'))


# ── baseline guard on today's server-built exports ─────────────────────────────

def _slowkin_workbook(client, sub, ext, extra):
    d = os.path.join(EXAMPLES, 'slow_kin', sub)
    files = [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.upper().endswith(ext)]
    proc = _upload_files(client, '/api/slow_kin_process', 'NPQ_files', files, extra_fields=extra)
    assert proc.status_code == 200
    resp = client.post('/api/slow_kin_export', json=proc.get_json())
    assert resp.status_code == 200
    return openpyxl.load_workbook(io.BytesIO(resp.data))


@pytest.mark.slowkin
@pytest.mark.parametrize('sub, ext, extra', [
    ('AquaPen', '.TXT', {'fluorometer': 'AquaPen', 'aquapen_protocol': 'NPQ1'}),
    ('MC-PAM', '.CSV', {'fluorometer': 'MC-PAM', 'mc_pam_file_type': 'parameters'}),
])
def test_slowkin_export_baseline(client, sub, ext, extra):
    wb = _slowkin_workbook(client, sub, ext, extra)
    assert check_workbook(wb, 'baseline') == []


@pytest.mark.lightcurves
def test_light_curves_export_baseline(client):
    d = os.path.join(EXAMPLES, 'light_curves')
    files = sorted(os.path.join(d, f) for f in os.listdir(d) if f.endswith('.txt'))
    proc = _upload_files(client, '/api/lc_process', 'light_curve_files', files,
                         extra_fields={'fluorometer': 'AquaPen', 'protocol': 'LC3',
                                       'etr_max_factor': '10', 'negative_etr_mode': 'clip_zero'})
    assert proc.status_code == 200
    payload = dict(proc.get_json(), methods_text='Methods line')
    j = client.post('/api/lc_export', json=payload).get_json()
    wb = openpyxl.load_workbook(io.BytesIO(base64.b64decode(j['xlsx_b64'])))
    assert check_workbook(wb, 'baseline') == []


@pytest.mark.ojip
def test_ojip_export_baseline(client):
    d = os.path.join(EXAMPLES, 'ojip', 'AquaPen')
    paths = [os.path.join(d, f) for f in sorted(os.listdir(d))]
    proc = _upload_files(client, '/api/ojip_process', 'OJIP_files', paths,
                         extra_fields={'fluorometer': 'Aquapen'})
    assert proc.status_code == 200
    oj = proc.get_json()
    payload = {
        'file_stem': 'baseline', 'charts': [], 'group_export': None, 'methods_text': 'm',
        'params_table': {'header': ['Sample', 'Fv/Fm'],
                         'rows': [[f, 0.8] for f in oj['files']]},
        'curve_data': {k: oj[k] for k in ('time_raw_ms', 'time_log_ms', 'files', 'curves')},
    }
    j = client.post('/api/ojip_add_charts', json=payload).get_json()
    wb = openpyxl.load_workbook(io.BytesIO(base64.b64decode(j['xlsx_b64'])))
    assert check_workbook(wb, 'baseline') == []
