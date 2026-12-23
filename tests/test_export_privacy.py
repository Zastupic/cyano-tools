"""
Privacy regression tests for server-built result workbooks.

Bug (export audit, 2026-12-23): /api/lc_export and /api/ojip_add_charts saved the
user's result workbook to the public folder static/uploads/<stem>_*.xlsx and returned
that path. The file was reachable at a guessable URL until the cleanup thread removed it
(up to ~2.5 h), and two users with the same file stem overwrote each other's results.

Contract after the fix: the workbook is built in memory and returned inside the JSON
response (`xlsx_b64` + `filename`). Nothing is written to UPLOAD_FOLDER and no
`xlsx_path` is returned.
"""

import base64
import io
import os

import openpyxl
import pytest

from export_test_utils import EXAMPLES, upload_files as _upload_files
from website import UPLOAD_FOLDER

pytestmark = pytest.mark.infrastructure


def _xlsx_files():
    if not os.path.isdir(UPLOAD_FOLDER):
        return set()
    return {f for f in os.listdir(UPLOAD_FOLDER) if f.lower().endswith('.xlsx')}


def _assert_inline_workbook(resp):
    assert resp.status_code == 200, resp.data[:300]
    j = resp.get_json()
    assert j['status'] == 'success'
    assert 'xlsx_path' not in j, 'result workbook must not be published under static/'
    assert j.get('filename', '').endswith('.xlsx')
    wb = openpyxl.load_workbook(io.BytesIO(base64.b64decode(j['xlsx_b64'])))
    return wb


@pytest.mark.lightcurves
def test_lc_export_returns_workbook_inline_and_writes_nothing(client):
    lc_dir = os.path.join(EXAMPLES, 'light_curves')
    files = sorted(os.path.join(lc_dir, f) for f in os.listdir(lc_dir) if f.endswith('.txt'))
    proc = _upload_files(client, '/api/lc_process', 'light_curve_files', files[:3],
                         extra_fields={'fluorometer': 'AquaPen', 'protocol': 'LC3',
                                       'etr_max_factor': '10',
                                       'negative_etr_mode': 'clip_zero'})
    assert proc.status_code == 200
    payload = proc.get_json()
    payload['file_stem'] = 'privacy_probe_lc'

    before = _xlsx_files()
    wb = _assert_inline_workbook(client.post('/api/lc_export', json=payload))
    assert 'Fit_parameters' in wb.sheetnames          # shared-builder layout (Phase 2)
    assert _xlsx_files() == before, 'lc_export wrote a file to UPLOAD_FOLDER'


@pytest.mark.ojip
def test_ojip_add_charts_returns_workbook_inline_and_writes_nothing(client):
    payload = {
        'file_stem': 'privacy_probe_ojip',
        'charts': [],
        'params_table': {'header': ['Sample', 'Fv/Fm'], 'rows': [['a', 0.8], ['b', 0.7]]},
        'group_export': None,
        'curve_data': None,
        'methods_text': 'm',
    }
    before = _xlsx_files()
    wb = _assert_inline_workbook(client.post('/api/ojip_add_charts', json=payload))
    # ID columns (Group | Sample | File | #) come first since the export redesign
    header = [c.value for c in wb['Parameters'][1]]
    assert wb['Parameters'].cell(row=2, column=header.index('Fv/Fm') + 1).value == 0.8
    assert _xlsx_files() == before, 'ojip_add_charts wrote a file to UPLOAD_FOLDER'
