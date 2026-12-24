"""
Slow kinetics .xlsx export (export audit + redesign, 2026-12-23).

Bug (Phase 0): the 'qN' and 'NPQ (Fm_max)' sheets labelled their rows with the Fm pulse
labels ('Fm', 'Fm_L1', …), because the process route reused proto['fm_labels'] for both
parameters and the export reused param_labels['fm'] for qN. Every other parameter sheet
uses its own prefix (NPQ_L1, QP_L1, QY_L1, …).

Phase 2: the export is built by the shared builder (website/xlsx_export.py). The tests
below check the layout (.claude/docs/export_format.md, section 3 "Slow kinetics") on the
example data of both instruments: values equal the API JSON, the same quantity agrees
across sheets, group statistics recomputed independently with `statistics` match, and the
sheet names / headers / row counts match tests/golden/slowkin_export_layout.json.
Regenerate that snapshot (after an intended layout change only) with
    UPDATE_SLOWKIN_LAYOUT=1 pytest tests/test_slowkin_export.py
"""

import io
import json
import math
import os
import statistics

import openpyxl
import pytest

from export_test_utils import EXAMPLES, ROOT, upload_files as _upload_files
from website import UPLOAD_FOLDER
from xlsx_checks import ND, check_workbook

pytestmark = pytest.mark.slowkin

LAYOUT = os.path.join(ROOT, 'tests', 'golden', 'slowkin_export_layout.json')
INSTRUMENTS = {
    'AquaPen': ('.TXT', {'fluorometer': 'AquaPen', 'aquapen_protocol': 'NPQ1'}),
    'MC-PAM': ('.CSV', {'fluorometer': 'MC-PAM', 'mc_pam_file_type': 'parameters'}),
}
WIDE = ['Ft', 'Fm', 'Fv', 'YII', 'NPQ', 'NPQ_Fmmax', 'qN', 'qP', 'rETR',
        'Raw_traces', 'Group_NPQ', 'Group_YII']
SUMMARY = ['Group_by_pulse', 'Group_summary']
# API key → (Parameters_by_pulse header, plot-ready sheet)
PULSE = {'ft': ('Ft (a.u.)', 'Ft'), 'fm': ('Fm′ (a.u.)', 'Fm'), 'fv': ('Fv′ (a.u.)', 'Fv'),
         'qy': ('Y(II)', 'YII'), 'npq': ('NPQ', 'NPQ'), 'npq_fmmax': ('NPQ(Fm,max)', 'NPQ_Fmmax'),
         'qn': ('qN', 'qN'), 'qp': ('qP', 'qP'), 'etr': ('rETR', 'rETR')}
SCALARS = {'fv_fm': 'Fv/Fm', 'rfd': 'Rfd', 'npq_max': 'NPQ max',
           'actinic_intensity': 'Actinic (µmol m⁻² s⁻¹)'}
AQUAPEN_PULSES = ['Dark', 'L1', 'L2', 'L3', 'L4', 'Lss', 'D1', 'D2', 'D3']


def _process(client, instrument):
    ext, extra = INSTRUMENTS[instrument]
    d = os.path.join(EXAMPLES, 'slow_kin', instrument)
    files = [os.path.join(d, f) for f in sorted(os.listdir(d)) if f.upper().endswith(ext)]
    resp = _upload_files(client, '/api/slow_kin_process', 'NPQ_files', files, extra_fields=extra)
    assert resp.status_code == 200
    return resp.get_json()


@pytest.fixture(scope='module')
def aquapen_result(client):
    return _process(client, 'AquaPen')


@pytest.fixture(scope='module', params=list(INSTRUMENTS))
def export(request, client):
    """(instrument, API payload incl. groups, workbook) — last file(s) in group B."""
    data = _process(client, request.param)
    data['groups'] = {f: ('WT' if i < 2 else 'mut') for i, f in enumerate(data['files'])}
    data['methods_text'] = 'Methods line 1\nMethods line 2'
    resp = client.post('/api/slow_kin_export', json=data)
    assert resp.status_code == 200, resp.data[:300]
    assert resp.mimetype == 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    return request.param, data, openpyxl.load_workbook(io.BytesIO(resp.data)), resp


def _rows(ws):
    hdr = [c.value for c in ws[1]]
    return hdr, [dict(zip(hdr, r)) for r in ws.iter_rows(min_row=2, values_only=True)]


def _close(a, b):
    return isinstance(a, (int, float)) and a == pytest.approx(b, rel=1e-12, abs=1e-12)


def _times(data, key):
    """Time axis of an API parameter array (AquaPen NPQ/qP start at the first light pulse)."""
    if data['fluorometer'] == 'AquaPen' and key in ('npq', 'qp'):
        return data['param_time_npq']
    return data['param_time']


# ── Phase 0 regression ──────────────────────────────────────────────────────────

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
    # Pulse names (shared by every parameter) instead of per-parameter 'Label' prefixes.
    # qN and NPQ(Fm,max) have the same pulses, in the same order, as Fm′ (no Fm labels, no
    # shift). Since 2026-12-24 the pulses are the columns (one row per sample).
    for sheet in ('qN', 'NPQ_Fmmax', 'Fm'):
        hdr = [c.value for c in wb[sheet][1]]
        assert hdr == ['Group', 'Sample', 'File'] + AQUAPEN_PULSES


# ── Phase 2 layout ──────────────────────────────────────────────────────────────

def test_strict_checker_and_file_name(export):
    instrument, _, wb, resp = export
    problems = check_workbook(wb, 'strict', wide_sheets=WIDE, summary_sheets=SUMMARY)
    assert problems == [], '\n'.join(problems)
    cd = resp.headers['Content-Disposition']
    assert 'filename=slowkin_' in cd and cd.endswith('.xlsx'), cd


def test_info_sheet(export):
    instrument, data, wb, _ = export
    info = {r[0]: r[1] for r in wb['Info'].iter_rows(min_row=2, values_only=True)}
    assert info['Tool'] == 'slowkin'
    assert info['Instrument'] == instrument
    assert 'STDEV.S' in info['SD'] and 'n.d.' in info['Missing values']
    assert info['Groups'].startswith('WT (n = 2), mut')
    for name in wb.sheetnames[1:]:
        assert f'Sheet: {name}' in info


def test_parameters_by_pulse_equals_api(export):
    instrument, data, wb, _ = export
    hdr, rows = _rows(wb['Parameters_by_pulse'])
    assert hdr[:6] == ['Pulse', 'Phase', 'Time (s)', 'PAR (µmol m⁻² s⁻¹)', 'Group', 'Sample']
    assert hdr[-1] == 'QC note'
    assert wb['Parameters_by_pulse'].freeze_panes == 'G2'
    by = {(r['Sample'], r['Time (s)']): r for r in rows}
    checked = 0
    for key, (col, _) in PULSE.items():
        t = _times(data, key)
        for f in data['files']:
            for j, v in enumerate(data['params'][f][key]):
                row = by.get((f, t[j]))
                if row is None:      # omitted pulse: no value in any file at this pulse
                    assert all(data['params'][g][key][j] is None for g in data['files'])
                    continue
                assert row['Group'] == data['groups'][f]
                if v is None:
                    assert row[col] == ND
                    assert row['QC note']
                else:
                    assert _close(row[col], v), (key, f, j, row[col], v)
                checked += 1
    assert checked >= 9 * 9 * len(data['files']) - 2 * len(data['files'])


def test_parameters_by_pulse_sorted_pulse_group_sample(export):
    instrument, data, wb, _ = export
    _, rows = _rows(wb['Parameters_by_pulse'])
    pulses = list(dict.fromkeys(r['Pulse'] for r in rows))
    # each pulse is one contiguous block (filter Pulse = Lss → all samples)
    blocks = [r['Pulse'] for r in rows]
    assert blocks == [p for p in pulses for _ in range(len(data['files']))]
    order = sorted(data['files'], key=lambda f: ['WT', 'mut'].index(data['groups'][f]))
    for p in pulses:
        assert [r['Sample'] for r in rows if r['Pulse'] == p] == order
    if instrument == 'AquaPen':
        assert pulses == AQUAPEN_PULSES
        assert [r['Phase'] for r in rows[::3]] == ['Dark-adapted'] + ['AL1'] * 5 + ['D1'] * 3
        lss = [r for r in rows if r['Pulse'] == 'Lss']
        assert all(r['PAR (µmol m⁻² s⁻¹)'] == data['summary'][r['Sample']]['actinic_intensity']
                   for r in lss)
        assert all(r['PAR (µmol m⁻² s⁻¹)'] == 0 for r in rows if r['Pulse'] in ('Dark', 'D1'))
    else:
        assert pulses[0] == 'P01' and all(p.startswith('P') for p in pulses)
        assert {r['Phase'] for r in rows} >= {'D1', 'AL1', 'D2'}


def test_blank_versus_nd(export):
    """Blank = not applicable (AquaPen NPQ/qP at the dark pulse); n.d. = pulse missing."""
    instrument, data, wb, _ = export
    _, rows = _rows(wb['Parameters_by_pulse'])
    if instrument == 'AquaPen':
        dark = [r for r in rows if r['Pulse'] == 'Dark']
        assert all(r['NPQ'] is None and r['qP'] is None for r in dark)
        assert all(r['QC note'] is None for r in rows)
        _, npq = _rows(wb['NPQ'])
        assert len(npq) == len(data['files']) and all(r['Dark'] is None for r in npq)
    else:
        missing = [r for r in rows if r['QC note']]
        assert missing, 'MC-PAM example has files with fewer pulses'
        for r in missing:
            assert r['QC note'] == 'Pulse missing in this file'
            assert all(r[col] == ND for col, _ in PULSE.values())
        # end-of-record lines (no values in any file) are not pulses
        assert max(r['Time (s)'] for r in rows) < 960


def test_parameter_sheets_equal_long_table(export):
    """One sheet per parameter, one row per sample (like Results and the light-curve
    Parameters): Group | Sample | File | one column per pulse, in pulse order. Developer
    request 2026-12-24 (was pulses as rows, samples as columns)."""
    instrument, data, wb, _ = export
    _, rows = _rows(wb['Parameters_by_pulse'])
    by = {(r['Pulse'], r['Sample']): r for r in rows}
    pulses = list(dict.fromkeys(r['Pulse'] for r in rows))
    samples = list(dict.fromkeys((r['Group'], r['Sample']) for r in rows))
    _, results = _rows(wb['Results']) if 'Results' in wb.sheetnames else (None, None)
    for key, (col, sheet) in PULSE.items():
        hdr, table = _rows(wb[sheet])
        assert hdr == ['Group', 'Sample', 'File'] + pulses        # same layout for both instruments
        assert [(r['Group'], r['Sample']) for r in table] == samples
        for r in table:
            for p in pulses:
                assert r[p] == by[(p, r['Sample'])][col]
        if results:
            assert [r['File'] for r in table] == [r['File'] for r in results]


def _check_group_stats(stat_rows, src_rows, key_cols, params):
    checked = 0
    for s in stat_rows:
        members = [r for r in src_rows if r['Group'] == s['Group']
                   and all(r[k] == s[k] for k in key_cols)]
        assert members
        for p in params:
            base, unit = (p.split(' (', 1) + [''])[:2]
            unit = f' ({unit}' if unit else ''
            vals = [r[p] for r in members if isinstance(r[p], (int, float)) and math.isfinite(r[p])]
            assert s[f'{base} n'] == len(vals)
            if not vals:
                # all blank = not applicable (e.g. AquaPen NPQ at Dark) → blank; else n.d.
                expected = None if all(r[p] is None for r in members) else ND
                assert s[f'{base} mean{unit}'] == expected
                assert s[f'{base} SD{unit}'] == expected
                continue
            sd = statistics.stdev(vals) if len(vals) > 1 else 0
            assert s[f'{base} mean{unit}'] == pytest.approx(statistics.mean(vals), rel=1e-9, abs=1e-12)
            assert s[f'{base} SD{unit}'] == pytest.approx(sd, rel=1e-9, abs=1e-12)
            assert s[f'{base} SEM{unit}'] == pytest.approx(sd / math.sqrt(len(vals)), rel=1e-9, abs=1e-12)
            checked += 1
    return checked


def test_group_by_pulse_recomputed_independently(export):
    instrument, data, wb, _ = export
    _, src = _rows(wb['Parameters_by_pulse'])
    hdr, stats = _rows(wb['Group_by_pulse'])
    assert hdr[:5] == ['Pulse', 'Phase', 'Time (s)', 'PAR (µmol m⁻² s⁻¹)', 'Group']
    assert len(stats) == 2 * len({r['Pulse'] for r in src})
    assert _check_group_stats(stats, src, ['Pulse'], [c for c, _ in PULSE.values()]) > 100


def test_results_and_group_summary(export):
    instrument, data, wb, _ = export
    hdr, res = _rows(wb['Results'])
    assert hdr == ['Group', 'Sample', 'File'] + list(SCALARS.values())
    for r in res:
        assert r['Group'] == data['groups'][r['Sample']]
        assert r['File'] == data['file_names'][r['Sample']]
        for k, col in SCALARS.items():
            assert _close(r[col], data['summary'][r['Sample']][k])
    _, gs = _rows(wb['Group_summary'])
    assert [g['Group'] for g in gs] == ['WT', 'mut']
    assert _check_group_stats(gs, res, [], list(SCALARS.values())) == 8


def test_group_plot_sheets_and_native_charts(export):
    instrument, data, wb, _ = export
    _, by_pulse = _rows(wb['Group_by_pulse'])
    for sheet, col in (('Group_NPQ', 'NPQ'), ('Group_YII', 'Y(II)')):
        hdr, rows = _rows(wb[sheet])
        assert hdr == ['Pulse', 'Time (s)', 'WT mean', 'mut mean', 'WT SD', 'mut SD']
        for r in rows:
            for g in ('WT', 'mut'):
                ref = next(x for x in by_pulse if x['Pulse'] == r['Pulse'] and x['Group'] == g)
                assert r[f'{g} mean'] == ref[f'{col} mean'] and r[f'{g} SD'] == ref[f'{col} SD']
    charts = wb['Charts']._charts
    # group mean ± SD of NPQ and Y(II) on a true time axis; the per-sample charts were
    # dropped with the sample-per-row parameter sheets (developer request 2026-12-24)
    assert len(charts) == 2


def test_state_transitions_equal_api(export):
    instrument, data, wb, _ = export
    hdr, rows = _rows(wb['State_transitions'])
    assert hdr[:3] == ['Group', 'Sample', 'File']
    api = [(f, ph) for f in sorted(data['files'], key=lambda f: ['WT', 'mut'].index(data['groups'][f]))
           for ph in data['state_transitions'][f]]
    assert len(rows) == len(api)
    for r, (f, ph) in zip(rows, api):
        assert (r['Sample'], r['Phase'], r['Phase type']) == (f, ph['label'], ph['type'])
        assert r['n points'] == ph['n_points']
        for col, k in (('ΔFm′ (a.u.)', 'delta_abs'), ('ΔFm′ (%)', 'delta_pct')):
            assert r[col] == ND if ph[k] is None else _close(r[col], ph[k])
        for col, k in (('A (a.u.)', 'A'), ('k (1/s)', 'k'), ('C (a.u.)', 'C'),
                       ('τ (s)', 'tau'), ('t½ (s)', 'half_time'), ('R²', 'r_sq')):
            if ph['fit_ok'] and ph[k] is not None:
                assert _close(r[col], ph[k]), (col, f, ph['label'])
            else:
                assert r[col] == ND
        if not ph['fit_ok']:
            assert r['QC note']
        assert _close(r['t_start (s)'], ph['t_vals'][0]) and _close(r['t_end (s)'], ph['t_vals'][-1])
        if ph['fit_ok']:   # the fitted curve is A·exp(−k·(t − t_start)) + C
            assert _close(ph['fit_y'][0], ph['A'] + ph['C'])


def test_raw_traces_only_when_not_duplicating_ft(export):
    instrument, data, wb, _ = export
    if instrument == 'MC-PAM':
        assert 'Raw_traces' not in wb.sheetnames
        return
    hdr, rows = _rows(wb['Raw_traces'])
    assert len(rows) == len(data['raw_time'])
    for f in data['files']:
        assert [r[f] for r in rows] == data['raw_traces'][f]


def test_export_writes_nothing_to_uploads(client, aquapen_result):
    def xlsx():
        return {f for f in os.listdir(UPLOAD_FOLDER) if f.lower().endswith('.xlsx')} \
            if os.path.isdir(UPLOAD_FOLDER) else set()
    before = xlsx()
    assert client.post('/api/slow_kin_export', json=aquapen_result).status_code == 200
    assert xlsx() == before


def _layout(wb):
    out = []
    for ws in wb.worksheets:
        hdr = [c.value for c in ws[1]] if ws.max_row else []
        while hdr and hdr[-1] is None:
            hdr.pop()
        out.append({'sheet': ws.title, 'rows': ws.max_row, 'header': hdr})
    return out


def test_layout_snapshot(export):
    instrument, _, wb, _ = export
    got = _layout(wb)
    if os.environ.get('UPDATE_SLOWKIN_LAYOUT'):
        snap = json.load(open(LAYOUT, encoding='utf-8')) if os.path.exists(LAYOUT) else {}
        snap[instrument] = got
        json.dump(snap, open(LAYOUT, 'w', encoding='utf-8'), indent=1, ensure_ascii=False)
    snap = json.load(open(LAYOUT, encoding='utf-8'))
    # Info rows include the export time but not a varying number of rows
    assert got == snap[instrument]
