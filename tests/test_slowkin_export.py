"""
Slow kinetics .xlsx export regressions (export audit, 2026-12-23).

Bug: the 'qN' and 'NPQ (Fm_max)' sheets labelled their rows with the Fm pulse labels
('Fm', 'Fm_L1', …), because the process route reused proto['fm_labels'] for both
parameters and the export reused param_labels['fm'] for qN. Every other parameter sheet
uses its own prefix (NPQ_L1, QP_L1, QY_L1, …).
"""

import io
import os

import openpyxl
import pytest

from export_test_utils import EXAMPLES, upload_files as _upload_files

pytestmark = pytest.mark.slowkin


@pytest.fixture(scope='module')
def aquapen_result(client):
    d = os.path.join(EXAMPLES, 'slow_kin', 'AquaPen')
    files = [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.endswith('.txt')]
    resp = _upload_files(client, '/api/slow_kin_process', 'NPQ_files', files,
                         extra_fields={'fluorometer': 'AquaPen', 'aquapen_protocol': 'NPQ1'})
    assert resp.status_code == 200
    return resp.get_json()


def _label_column(wb, sheet):
    ws = wb[sheet]
    assert ws['A1'].value == 'Label'
    return [ws.cell(r, 1).value for r in range(2, ws.max_row + 1)]


def test_qn_and_npq_fmmax_have_their_own_pulse_labels(client, aquapen_result):
    labels = aquapen_result['param_labels']
    assert labels['qn'][1] == 'qN_L1'
    assert labels['npq_fmmax'][1] == 'NPQ_Fmmax_L1'
    # pulse identity is preserved: same pulses, same order as the Fm labels
    assert [l.replace('qN', 'Fm', 1) for l in labels['qn']] == labels['fm']
    assert [l.replace('NPQ_Fmmax', 'Fm', 1) for l in labels['npq_fmmax']] == labels['fm']

    resp = client.post('/api/slow_kin_export', json=aquapen_result)
    assert resp.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(resp.data))
    assert all(l.startswith('qN') for l in _label_column(wb, 'qN'))
    assert all(l.startswith('NPQ_Fmmax') for l in _label_column(wb, 'NPQ (Fm_max)'))
