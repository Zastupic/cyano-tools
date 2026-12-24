"""
Before/after pins for the slow-kinetics export redesign (export_format.md, section 4.3).

tests/golden/slowkin_export_baseline.json holds every numeric cell of the export as it
was before the redesign (commit 9f2ac47), for the AquaPen and MC-PAM example data. Every
pinned number must still appear in the new workbook, in the sheet that took over the old
sheet's content. The old export stored full precision (no number formats), so values are
compared at full precision (relative 1e-9).
"""

import bisect
import io
import json
import os

import openpyxl
import pytest

from export_test_utils import EXAMPLES, ROOT, upload_files

pytestmark = pytest.mark.slowkin

BASELINE = os.path.join(ROOT, 'tests', 'golden', 'slowkin_export_baseline.json')

# old sheet → new sheet(s) holding the same numbers
# The parameter sheets hold one row per sample (developer request 2026-12-24); the pulse
# times and PAR of the old sheets are in Parameters_by_pulse.
PB = 'Parameters_by_pulse'
SHEET_MAP = {
    'Ft': ['Ft', PB], 'Fm′': ['Fm', PB], 'Fv': ['Fv', PB], 'NPQ (Fm)': ['NPQ', PB],
    'NPQ (Fm_max)': ['NPQ_Fmmax', PB], 'qN': ['qN', PB], 'qP': ['qP', PB], 'Y(II)': ['YII', PB],
    'ETR': ['rETR', PB],
    'Summary': ['Results'], 'State Transitions': ['State_transitions'],
}
RAW_SHEET = {'AquaPen': ['Raw_traces'],
             # MC-PAM parameter mode: the old raw sheet was the Ft values (Raw_traces dropped)
             'MC-PAM': ['Ft', PB]}

# Intended exceptions: (instrument, old sheet, value) → reason
EXCEPTIONS = {
    ('MC-PAM', sheet, 960): 'MC-PAM end-of-record lines (t = 960 s, no measured values) are '
                            'omitted from the per-pulse sheets'
    for sheet in ('Raw fluorescence', 'Ft', 'Fm′', 'Fv', 'NPQ (Fm)', 'NPQ (Fm_max)',
                  'qN', 'qP', 'Y(II)', 'ETR')
}

INSTRUMENTS = {
    'AquaPen': ('.TXT', {'fluorometer': 'AquaPen', 'aquapen_protocol': 'NPQ1'}),
    'MC-PAM': ('.CSV', {'fluorometer': 'MC-PAM', 'mc_pam_file_type': 'parameters'}),
}


def _new_workbook(client, instrument):
    ext, extra = INSTRUMENTS[instrument]
    d = os.path.join(EXAMPLES, 'slow_kin', instrument)
    files = [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.upper().endswith(ext)]
    proc = upload_files(client, '/api/slow_kin_process', 'NPQ_files', files, extra_fields=extra)
    assert proc.status_code == 200
    resp = client.post('/api/slow_kin_export', json=proc.get_json())
    assert resp.status_code == 200
    return openpyxl.load_workbook(io.BytesIO(resp.data))


def _numbers(ws):
    return sorted(v for row in ws.iter_rows(values_only=True) for v in row
                  if isinstance(v, (int, float)) and not isinstance(v, bool))


def _contains(sorted_vals, v):
    tol = 1e-9 * max(1.0, abs(v))
    i = bisect.bisect_left(sorted_vals, v - tol)
    return i < len(sorted_vals) and sorted_vals[i] <= v + tol


@pytest.mark.parametrize('instrument', list(INSTRUMENTS))
def test_every_pinned_number_is_still_exported(client, instrument):
    baseline = json.load(open(BASELINE, encoding='utf-8'))[instrument]
    wb = _new_workbook(client, instrument)
    missing, excepted = [], set()
    for old_sheet, cells in baseline.items():
        targets = RAW_SHEET[instrument] if old_sheet == 'Raw fluorescence' else SHEET_MAP[old_sheet]
        vals = sorted(v for t in targets for v in _numbers(wb[t]))
        for coord, v in cells:
            if _contains(vals, v):
                continue
            if (instrument, old_sheet, v) in EXCEPTIONS:
                excepted.add((instrument, old_sheet, v))
                continue
            missing.append((old_sheet, coord, v))
    assert not missing, f'{len(missing)} pinned numbers missing, e.g. {missing[:10]}'
    # every listed exception is still needed (keeps the list honest)
    listed = {k for k in EXCEPTIONS if k[0] == instrument}
    assert excepted == listed
