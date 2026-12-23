"""
Tests for the shared Excel export builder (website/xlsx_export.py, Phase 1 of
.claude/docs/export_format.md).

The builder's output must pass the shared checker at level 'strict' (the full export
standard); group statistics are recomputed independently here with the statistics module.
"""

import base64
import io
import math
import os
import re
import statistics
from datetime import datetime

import numpy as np
import openpyxl
import pytest
from PIL import Image

from website import create_app
from website.xlsx_export import (ND, SpecError, build_workbook, clean_sheet_name,
                                 export_filename, group_stats, to_cell)
from xlsx_checks import check_workbook

pytestmark = pytest.mark.infrastructure

UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), '..', 'website', 'static', 'uploads')


def _png_b64(w=120, h=80):
    buf = io.BytesIO()
    Image.new('RGB', (w, h), (0, 184, 148)).save(buf, format='PNG')
    return base64.b64encode(buf.getvalue()).decode()


def _load(buf):
    return openpyxl.load_workbook(io.BytesIO(buf.getvalue()))


# A small slow-kinetics-like dataset: 2 groups × 2 samples × 3 pulses, one n.d. value.
PULSES = [('F0', 'Dark', 0.0, 0), ('L1', 'AL', 20.0, 100), ('Lss', 'AL', 66.95, 100)]
SAMPLES = [('WT', 's1'), ('WT', 's2'), ('mut', 's3'), ('mut', 's4')]


def _by_pulse_rows():
    rng = np.random.default_rng(7)
    rows = []
    for pulse, phase, t, par in PULSES:
        for g, s in SAMPLES:
            npq = None if pulse == 'F0' else float(rng.uniform(0.1, 2.0))   # blank = not applicable
            if (pulse, s) == ('Lss', 's2'):
                npq = float('nan')                                          # → n.d.
            rows.append({'Pulse': pulse, 'Phase': phase, 'Time': t, 'PAR': par, 'Group': g,
                         'Sample': s, 'Ft': float(rng.uniform(200, 400)), 'NPQ': npq,
                         'QC': 'Fm not saturated' if (pulse, s) == ('Lss', 's2') else None})
    return rows


def _spec():
    return {
        'tool': 'slowkin', 'dataset': 'demo', 'exported': '2026-12-23 14:05',
        'info': [['Instrument', 'AquaPen'], ['Protocol', 'NPQ1'], ['Actinic PAR', 100]],
        'sheets': [
            {'name': 'Results', 'description': 'One row per sample',
             'columns': ['Group', 'Sample', {'key': 'fvfm', 'label': 'Fv/Fm', 'fmt': '0.000'}],
             'rows': [{'Group': g, 'Sample': s, 'fvfm': 0.7 + 0.01 * i} for i, (g, s) in enumerate(SAMPLES)]},
            {'name': 'Parameters_by_pulse', 'description': 'One row per sample and pulse',
             'columns': ['Pulse', 'Phase', {'key': 'Time', 'unit': 's'},
                         {'key': 'PAR', 'unit': 'µmol photons m⁻² s⁻¹'}, 'Group', 'Sample',
                         {'key': 'Ft', 'unit': 'r.u.', 'fmt': '0.0'}, {'key': 'NPQ', 'fmt': '0.000'},
                         {'key': 'QC', 'label': 'QC note', 'type': 'text'}],
             'rows': _by_pulse_rows(), 'freeze_cols': 6, 'block_by': 'Pulse'},
            {'name': 'Group_by_pulse', 'kind': 'group_stats', 'source': 'Parameters_by_pulse',
             'by': ['Pulse', 'Phase'], 'carry': ['Time', 'PAR'], 'group': 'Group',
             'params': ['Ft', 'NPQ'], 'stats': ['n', 'mean', 'sd', 'sem']},
            {'name': 'Group_long', 'kind': 'group_stats', 'source': 'Parameters_by_pulse',
             'by': ['Pulse'], 'group': 'Group', 'params': ['Ft', 'NPQ'], 'layout': 'long'},
            {'name': 'Group_NPQ_plot', 'kind': 'group_stats', 'source': 'Parameters_by_pulse',
             'by': ['Pulse'], 'carry': ['Time'], 'group': 'Group', 'params': ['NPQ'],
             'stats': ['mean', 'sd'], 'layout': 'plot'},
            {'name': 'Methods', 'kind': 'text', 'lines': ['Line one.', 'Line two.']},
            {'name': 'Charts', 'kind': 'images', 'images': [{'title': 'NPQ', 'png_b64': _png_b64()}]},
        ],
    }


STRICT = dict(level='strict', wide_sheets=('Group_NPQ_plot',),
              summary_sheets=('Group_by_pulse', 'Group_long'))


# ── standard ─────────────────────────────────────────────────────────────────

def test_output_passes_strict_checker():
    buf, _ = build_workbook(_spec())
    wb = _load(buf)
    problems = check_workbook(wb, **STRICT)
    assert not problems, '\n'.join(problems)
    assert wb.sheetnames == ['Info', 'Results', 'Parameters_by_pulse', 'Group_by_pulse',
                             'Group_long', 'Group_NPQ_plot', 'Methods', 'Charts']


def test_info_sheet():
    wb = _load(build_workbook(_spec())[0])
    info = {r[0]: r[1] for r in wb['Info'].iter_rows(min_row=1, values_only=True)}
    assert info['Key'] == 'Value'
    assert info['Tool'] == 'slowkin'
    assert info['Exported'] == '2026-12-23 14:05'
    assert info['Instrument'] == 'AquaPen'
    assert info['Actinic PAR'] == 100
    assert 'n.d.' in info['Missing values'] and 'blank' in info['Missing values']
    assert 'STDEV.S' in info['SD']
    assert info['Sheet: Results'] == 'One row per sample'
    assert 'Sheet: Charts' in info


def test_headers_units_and_cell_types():
    wb = _load(build_workbook(_spec())[0])
    ws = wb['Parameters_by_pulse']
    header = [c.value for c in ws[1]]
    assert header == ['Pulse', 'Phase', 'Time (s)', 'PAR (µmol photons m⁻² s⁻¹)', 'Group', 'Sample',
                      'Ft (r.u.)', 'NPQ', 'QC note']
    rows = list(ws.iter_rows(min_row=2, values_only=True))
    f0 = [r for r in rows if r[0] == 'F0']
    assert all(r[7] is None for r in f0)                         # not applicable → blank
    lss_s2 = [r for r in rows if r[0] == 'Lss' and r[5] == 's2'][0]
    assert lss_s2[7] == ND and lss_s2[8] == 'Fm not saturated'   # NaN → n.d. + QC note
    assert all(isinstance(r[6], float) for r in rows)


def test_formatting_freeze_filter_formats_shading():
    wb = _load(build_workbook(_spec())[0])
    ws = wb['Parameters_by_pulse']
    assert ws.freeze_panes == 'G2'                               # header + 6 ID columns
    assert ws.auto_filter.ref == f'A1:I{len(PULSES) * len(SAMPLES) + 1}'
    assert ws['G2'].number_format == '0.0'
    assert ws['A1'].font.bold
    fills = [ws.cell(row=r, column=1).fill.fgColor.rgb for r in range(2, ws.max_row + 1)]
    per_block = [set(fills[i:i + len(SAMPLES)]) for i in range(0, len(fills), len(SAMPLES))]
    assert all(len(b) == 1 for b in per_block)                   # one shade per pulse block
    assert per_block[0] != per_block[1] and per_block[0] == per_block[2]   # alternating
    assert wb['Results'].freeze_panes == 'C2'                    # default: leading Group, Sample


def test_text_and_image_sheets():
    wb = _load(build_workbook(_spec())[0])
    assert [r[0] for r in wb['Methods'].iter_rows(values_only=True)] == ['Line one.', 'Line two.']
    assert len(wb['Charts']._images) == 1


# ── group statistics ─────────────────────────────────────────────────────────

def test_group_stats_function():
    vals = [1.0, 2.0, 4.0, ND, None, float('nan'), 'text', True]
    st = group_stats(vals)
    assert st['n'] == 3
    assert st['mean'] == pytest.approx(statistics.mean([1, 2, 4]))
    assert st['sd'] == pytest.approx(statistics.stdev([1, 2, 4]))       # n−1, = STDEV.S
    assert st['sem'] == pytest.approx(statistics.stdev([1, 2, 4]) / math.sqrt(3))
    assert st['cv'] == pytest.approx(100 * statistics.stdev([1, 2, 4]) / statistics.mean([1, 2, 4]))
    assert group_stats([5.0])['sd'] == 0.0
    assert group_stats([ND, None]) == {'n': 0, 'mean': ND, 'sd': ND, 'sem': ND, 'cv': ND}
    # all blank = not applicable → blank statistics, not n.d.
    assert group_stats([None, None]) == {'n': 0, 'mean': None, 'sd': None, 'sem': None, 'cv': None}
    assert group_stats([]) == {'n': 0, 'mean': None, 'sd': None, 'sem': None, 'cv': None}


def _expected(rows, pulse, group, param):
    vals = [r[param] for r in rows if r['Pulse'] == pulse and r['Group'] == group
            and isinstance(r[param], float) and not math.isnan(r[param])]
    return vals


def test_group_stats_sheet_columns_layout():
    spec = _spec()
    src = spec['sheets'][1]['rows']
    wb = _load(build_workbook(spec)[0])
    ws = wb['Group_by_pulse']
    header = [c.value for c in ws[1]]
    assert header[:5] == ['Pulse', 'Phase', 'Time (s)', 'PAR (µmol photons m⁻² s⁻¹)', 'Group']
    assert header[5:] == ['Ft n', 'Ft mean (r.u.)', 'Ft SD (r.u.)', 'Ft SEM (r.u.)',
                          'NPQ n', 'NPQ mean', 'NPQ SD', 'NPQ SEM']
    rows = list(ws.iter_rows(min_row=2, values_only=True))
    assert [(r[0], r[4]) for r in rows] == [(p, g) for p, *_ in PULSES for g in ('WT', 'mut')]
    for r in rows:
        d = dict(zip(header, r))
        for param in ('Ft', 'NPQ'):
            vals = _expected(src, d['Pulse'], d['Group'], param)
            assert d[f'{param} n'] == len(vals)
            if len(vals) == 0:      # in this dataset only F0 NPQ, which is all blank
                assert d[[h for h in header if h.startswith(f'{param} mean')][0]] is None
                continue
            mean_h = [h for h in header if h.startswith(f'{param} mean')][0]
            sd_h = [h for h in header if h.startswith(f'{param} SD')][0]
            assert d[mean_h] == pytest.approx(statistics.mean(vals))
            assert d[sd_h] == pytest.approx(statistics.stdev(vals) if len(vals) > 1 else 0.0)
    # Lss / WT: s2 is n.d. → n = 1, SD 0
    lss_wt = dict(zip(header, [r for r in rows if r[0] == 'Lss' and r[4] == 'WT'][0]))
    assert lss_wt['NPQ n'] == 1 and lss_wt['NPQ SD'] == 0
    # F0: NPQ not applicable for everyone (all blank) → n 0, blank statistics
    f0_wt = dict(zip(header, [r for r in rows if r[0] == 'F0' and r[4] == 'WT'][0]))
    assert f0_wt['NPQ n'] == 0 and f0_wt['NPQ mean'] is None and f0_wt['NPQ SD'] is None


def test_group_stats_sheet_long_layout():
    spec = _spec()
    src = spec['sheets'][1]['rows']
    wb = _load(build_workbook(spec)[0])
    ws = wb['Group_long']
    header = [c.value for c in ws[1]]
    assert header == ['Pulse', 'Group', 'Parameter', 'n', 'Mean', 'SD', 'SEM']
    rows = list(ws.iter_rows(min_row=2, values_only=True))
    assert len(rows) == len(PULSES) * 2 * 2
    for pulse, group, param, n, mean, sd, sem in rows:
        key = 'Ft' if param.startswith('Ft') else 'NPQ'
        vals = _expected(src, pulse, group, key)
        assert n == len(vals)
        if vals:
            assert mean == pytest.approx(statistics.mean(vals))


def test_group_stats_sheet_plot_layout():
    spec = _spec()
    src = spec['sheets'][1]['rows']
    wb = _load(build_workbook(spec)[0])
    ws = wb['Group_NPQ_plot']
    header = [c.value for c in ws[1]]
    assert header == ['Pulse', 'Time (s)', 'WT mean', 'mut mean', 'WT SD', 'mut SD']
    rows = list(ws.iter_rows(min_row=2, values_only=True))
    assert [r[0] for r in rows] == [p for p, *_ in PULSES]
    for r in rows:
        d = dict(zip(header, r))
        for g in ('WT', 'mut'):
            vals = _expected(src, d['Pulse'], g, 'NPQ')
            if vals:
                assert d[f'{g} mean'] == pytest.approx(statistics.mean(vals))
            else:                   # F0 NPQ: all blank → blank
                assert d[f'{g} mean'] is None


# ── values, names ────────────────────────────────────────────────────────────

@pytest.mark.parametrize('raw, col_type, expected', [
    (None, None, None), ('', None, None), ('  ', None, None),
    (float('nan'), None, ND), (float('inf'), None, ND), ('NaN', None, ND), ('n.d.', None, ND),
    ('1.5', None, 1.5), ('42', None, 42), ('-3e-2', None, -0.03),
    ('007', 'text', '007'), (np.float64(0.25), None, 0.25), (np.int64(3), None, 3),
    (True, None, True), ('WT', None, 'WT'),
    ('2026-12-23T14:05:00', 'datetime', datetime(2026, 12, 23, 14, 5)),
])
def test_to_cell(raw, col_type, expected):
    assert to_cell(raw, col_type) == expected


def test_clean_sheet_names():
    used = {'info'}
    assert clean_sheet_name('Fm′/Fm: Y(II)?', used) == 'Fm_Fm_ Y(II)_'
    assert clean_sheet_name('Info', used) == 'Info_2'
    long = 'A' * 40
    a, b = clean_sheet_name(long, used), clean_sheet_name(long, used)
    assert a == 'A' * 31 and b == 'A' * 29 + '_2' and len(b) == 31
    assert clean_sheet_name("'quoted'", used) == 'quoted'
    assert clean_sheet_name('', used) == 'Sheet'


def test_filenames():
    now = datetime(2026, 12, 23, 14, 5)
    assert export_filename({'tool': 'slowkin', 'dataset': 'my data'}, now) == 'slowkin_my_data_2026-12-23_1405.xlsx'
    assert export_filename({'filename': '../../etc/passwd.xlsx'}, now) == 'etc_passwd.xlsx'
    assert export_filename({}, now) == '2026-12-23_1405.xlsx'


@pytest.mark.parametrize('spec, msg', [
    (None, 'JSON object'),
    ({'sheets': []}, 'non-empty'),
    ({'sheets': [{'name': 'x', 'kind': 'pivot'}]}, 'unknown kind'),
    ({'sheets': [{'name': 'x', 'columns': ['a', 'a'], 'rows': []}]}, 'duplicate column'),
    ({'sheets': [{'name': 'x', 'columns': ['a'], 'rows': ['oops']}]}, 'object or a list'),
    ({'sheets': [{'name': 'g', 'kind': 'group_stats', 'source': 'nope', 'params': ['a']}]}, 'unknown source'),
    ({'sheets': [{'name': 'c', 'kind': 'images', 'images': [{'png_b64': base64.b64encode(b'GIF89a...').decode()}]}]},
     'PNG or JPEG'),
    ({'sheets': [{'name': f's{i}', 'columns': ['a'], 'rows': []} for i in range(101)]}, 'too many sheets'),
    ({'sheets': [{'name': 'big', 'columns': ['a', 'b', 'c', 'd', 'e'], 'rows': [[1, 2, 3, 4, 5]] * 1_000_000}]},
     'too large'),   # > 5 M cells incl. header
])
def test_bad_specs_rejected(spec, msg):
    with pytest.raises(SpecError, match=msg):
        build_workbook(spec)


# ── endpoint ─────────────────────────────────────────────────────────────────

def _uploads():
    return set(os.listdir(UPLOAD_FOLDER)) if os.path.isdir(UPLOAD_FOLDER) else set()


def test_endpoint_returns_workbook_and_stores_nothing(client):
    before = _uploads()
    resp = client.post('/api/export_xlsx', json=_spec())
    assert resp.status_code == 200, resp.get_data(as_text=True)[:300]
    assert resp.mimetype == 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    cd = resp.headers['Content-Disposition']
    assert re.search(r'slowkin_demo_\d{4}-\d{2}-\d{2}_\d{4}\.xlsx', cd), cd
    wb = openpyxl.load_workbook(io.BytesIO(resp.data))
    assert not check_workbook(wb, **STRICT)
    assert _uploads() == before


@pytest.mark.parametrize('body, kwargs', [
    (None, {'data': 'not json', 'content_type': 'text/plain'}),
    (None, {'json': {'sheets': 'x'}}),
])
def test_endpoint_bad_request(client, body, kwargs):
    resp = client.post('/api/export_xlsx', **kwargs)
    assert resp.status_code == 400
    assert resp.get_json()['status'] == 'error'


def test_endpoint_is_csrf_exempt():
    app = create_app(testing=True)
    app.config['WTF_CSRF_ENABLED'] = True
    resp = app.test_client().post('/api/export_xlsx', json=_spec())
    assert resp.status_code == 200


# ── native Excel charts (Phase 3) ────────────────────────────────────────────

import zipfile  # noqa: E402


def _chart_spec():
    spec = _spec()
    spec['sheets'].append({'name': 'Plots', 'kind': 'charts', 'charts': [
        {'title': 'NPQ by group', 'type': 'scatter', 'source': 'Group_NPQ_plot', 'x': 'Time (s)',
         'y': ['WT mean', 'mut mean'], 'y_err': ['WT SD', 'mut SD'],
         'x_title': 'Time (s)', 'y_title': 'NPQ'},
        {'title': 'Ft per pulse', 'type': 'line', 'source': 'Group_by_pulse', 'x': 'Pulse',
         'y': ['Ft mean (r.u.)']},
        {'title': 'Log x', 'type': 'scatter', 'source': 'Parameters_by_pulse', 'x': 'Time',
         'y': ['Ft'], 'x_log': True, 'markers_only': True},
    ]})
    return spec


def _chart_xml(buf):
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        names = sorted(n for n in zf.namelist() if n.startswith('xl/charts/chart'))
        return [zf.read(n).decode() for n in names]


def test_native_charts_reference_sheet_ranges():
    buf, _ = build_workbook(_chart_spec())
    xml = _chart_xml(buf)
    assert len(xml) == 3
    npq, ft, logx = xml
    # series values/x values point at the plot-ready sheet; error bars at the SD columns
    assert "'Group_NPQ_plot'!$C$2:$C$4" in npq and "'Group_NPQ_plot'!$D$2:$D$4" in npq
    assert "'Group_NPQ_plot'!$B$2:$B$4" in npq                   # x = Time (s)
    assert npq.count('<errBars>') == 2
    assert "'Group_NPQ_plot'!$E$2:$E$4" in npq and "'Group_NPQ_plot'!$F$2:$F$4" in npq
    assert '<delete val="0"' in npq                            # axes visible
    assert "'Group_by_pulse'!$A$2:$A$7" in ft                    # categories = Pulse
    assert '<logBase val="10"' in logx
    # the workbook still opens and passes the standard
    wb = _load(buf)
    assert 'Plots' in wb.sheetnames
    assert not check_workbook(wb, **STRICT)


@pytest.mark.parametrize('chart, msg', [
    ({'title': 't', 'source': 'nope', 'y': ['x']}, 'unknown source'),
    ({'title': 't', 'source': 'Results', 'y': ['missing']}, 'unknown column'),
    ({'title': 't', 'source': 'Results', 'y': []}, 'no y columns'),
    ({'title': 't', 'source': 'Results', 'y': ['fvfm'], 'type': 'pie'}, 'unknown type'),
    ({'title': 't', 'source': 'Results', 'y': ['fvfm'], 'y_err': ['fvfm', 'fvfm']}, 'y_err must match'),
])
def test_bad_charts_rejected(chart, msg):
    spec = _spec()
    spec['sheets'].append({'name': 'Plots', 'kind': 'charts', 'charts': [chart]})
    with pytest.raises(SpecError, match=msg):
        build_workbook(spec)


def test_lines_only_series_and_image_width():
    spec = _spec()
    spec['sheets'][-1]['images'] = [{'title': 'big', 'png_b64': _png_b64(1200, 600), 'width': 600},
                                    {'title': 'small', 'png_b64': _png_b64(300, 100), 'width': 600}]
    spec['sheets'].append({'name': 'Plots', 'kind': 'charts', 'charts': [
        {'title': 'fit', 'type': 'scatter', 'source': 'Parameters_by_pulse', 'x': 'Time',
         'y': ['Ft', 'NPQ'], 'lines_only': ['NPQ']}]})
    buf, _ = build_workbook(spec)
    xml = _chart_xml(buf)[0]
    # first series (Ft) keeps circle markers, second (NPQ) has none
    assert xml.index('symbol val="circle"') < xml.index('symbol val="none"')
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        drawings = ''.join(zf.read(n).decode() for n in zf.namelist()
                           if n.startswith('xl/drawings/drawing'))
    emu = 9525                                              # EMU per pixel
    assert f'cx="{600 * emu}" cy="{300 * emu}"' in drawings  # scaled, aspect ratio kept
    assert f'cx="{300 * emu}" cy="{100 * emu}"' in drawings  # never scaled up


# ── text that starts with '=' must stay text (Excel repair bug, 2026-12-23) ──
# openpyxl writes any string starting with '=' as a formula; Excel then refuses/repairs the
# file ("Removed records: Formula from /xl/worksheets/sheetN.xml"). Seen in the OJIP Methods
# sheet ('=====' divider line).

def test_text_starting_with_equals_is_stored_as_text():
    spec = {'tool': 't', 'info': [['Note', '= see Methods']], 'sheets': [
        {'name': 'Methods', 'kind': 'text', 'lines': ['Title', '=' * 40, 'body']},
        {'name': 'Results', 'columns': ['Group', 'Sample', {'key': 'x', 'label': '=x'}, 'note'],
         'rows': [['A', '=s1', 1.0, '=SUM(A1:A2)'], ['B', 's2', 2.0, None]]},
        {'name': 'Shaded', 'columns': ['Group', 'Sample', {'key': 'v', 'fmt': '0.0'}],
         'rows': [['=g', 's', 1.5]], 'block_by': 'Group'},
    ]}
    buf, _ = build_workbook(spec)
    with zipfile.ZipFile(io.BytesIO(buf.getvalue())) as zf:
        sheets = {n: zf.read(n).decode() for n in zf.namelist() if n.startswith('xl/worksheets/sheet')}
    formulas = {n: x.count('<f>') for n, x in sheets.items() if '<f>' in x}
    assert not formulas, f'formula cells written: {formulas}'
    wb = _load(buf)
    assert wb['Methods']['A2'].value == '=' * 40 and wb['Methods']['A2'].data_type == 's'
    assert [c.value for c in wb['Results'][1]] == ['Group', 'Sample', '=x', 'note']
    assert wb['Results']['B2'].value == '=s1' and wb['Results']['D2'].value == '=SUM(A1:A2)'
    assert wb['Shaded']['A2'].value == '=g'
    info = {r[0]: r[1] for r in wb['Info'].iter_rows(values_only=True)}
    assert info['Note'] == '= see Methods'
