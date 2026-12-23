"""
E2E: every OJIP export after the export redesign (Phase 2 + 3, one layout for all paths).

One module-scoped browser session produces the real downloads:
* single-file mode — "Try with example data" (9 AquaPen files), groups A / B, the
  "Download OJIP analysis (.xlsx)" button;
* multi-curve mode — AquaPen multi-OJIP, HandyPEA, OJIP Imaging: the XLSX and CSV
  buttons and the ZIP ("Export ZIP" → Export) with its params_summary.xlsx member.

Checks: (1) every number pinned from the pre-redesign exports still appears
(tests/golden/ojip_export_baseline.json); (2) the strict workbook checker; (3) Parameters
== the values on screen, group statistics == the screen (calcGroupStats, _sampleSD) and
== an independent recomputation (statistics.mean / stdev), ΔVt recomputed, CSV columns
== Parameters; (4) layout snapshot tests/golden/ojip_export_layout.json
(OJIP_UPDATE_LAYOUT=1 rewrites it).
"""

import io
import json
import math
import os
import re
import statistics
import sys
from bisect import bisect_left
from pathlib import Path

import openpyxl
import pytest

import ojip_export_flows as F

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from xlsx_checks import check_workbook          # noqa: E402

pytestmark = pytest.mark.ojip

GOLDEN = Path(__file__).resolve().parent.parent / 'golden'
BASELINE = GOLDEN / 'ojip_export_baseline.json'
LAYOUT = GOLDEN / 'ojip_export_layout.json'
ND = 'n.d.'
CURVE_SHEETS = {'OJIP_raw', 'OJIP_to_zero', 'OJIP_to_max', 'OJIP_norm', 'OJIP_residuals',
                'OJIP_uncorrected', 'OJIP_reconstructed', 'OJIP_D1', 'OJIP_D2'}
WIDE = CURVE_SHEETS | {'Group_curves_norm', 'dVt_vs_control'}
SUMMARY = {'Group_summary', 'Group_long'}
MC_FLOWS = [f[0] for f in F.MC_SOURCES]

# Pinned numbers that are intentionally gone, with the reason: {path: {sheet: reason}}.
BASELINE_EXCEPTIONS = {}

_SINGLE_SCREEN = """() => {
    const defs = _exportParamDefs(false);
    const st = calcGroupStats();
    return {
        defs, files: ojipData.files, groups: Object.assign({}, groups),
        params: Object.fromEntries(ojipData.files.map(f => [f, Object.fromEntries(
            defs.map(d => [d.key, paramData[f]?.[d.key] ?? null]))])),
        stats: Object.fromEntries(Object.entries(st).map(([g, s]) => [g, {
            params: s.params, dn_means: s.curves.double_norm.means,
            dn_sds: s.curves.double_norm.sds }])),
        dvt: document.getElementById('ojip-dvt-control').value,
    };
}"""

_MC_SCREEN = """() => {
    const defs = _exportParamDefs(MC.refFMActive);
    return {
        defs,
        rows: paramMatrix.filter(Boolean).map(r => ({
            slot: r.slot, name: r.name, error: r.error || null,
            vals: Object.fromEntries(defs.map(d => [d.key, r[d.key] ?? null])),
            line: MC.slotMeta(r.slot)?.line ?? null })),
        dvt: document.getElementById('ojip-dvt-control').value,
    };
}"""


@pytest.fixture(scope='module')
def exports(browser, base_url):
    ctx = browser.new_context(base_url=base_url, accept_downloads=True)
    page = ctx.new_page()
    out = {}
    try:
        F.run_single_example(page)
        screen = page.evaluate(_SINGLE_SCREEN)
        out['single'] = {'xlsx': F.single_xlsx(page), 'screen': screen}
        for flow, fluor, fixture, n in F.MC_SOURCES:
            F.run_multicurve(page, fluor, fixture, n)
            screen = page.evaluate(_MC_SCREEN)
            x = F.mc_xlsx(page)
            c = F.mc_csv(page)
            zname, _, member = F.mc_zip(page)
            out[flow] = {'xlsx': x, 'csv': c, 'zip': (zname, member), 'screen': screen}
    finally:
        ctx.close()
    dump = os.environ.get('OJIP_EXPORT_DUMP')       # e.g. a review-pack folder
    if dump:
        os.makedirs(dump, exist_ok=True)
        for key, val in out.items():
            for kind in ('xlsx', 'csv', 'zip'):
                if kind in val:
                    name = val[kind][0] if kind != 'zip' else 'params_summary.xlsx'
                    Path(dump, f'{key}__{name}').write_bytes(val[kind][1])
    return out


def _wb(data):
    return openpyxl.load_workbook(io.BytesIO(data))


def _workbooks(exports):
    """(id, bytes) of every exported workbook."""
    yield 'single_xlsx', exports['single']['xlsx'][1]
    for flow in MC_FLOWS:
        yield f'{flow}_xlsx', exports[flow]['xlsx'][1]
        yield f'{flow}_zip', exports[flow]['zip'][1]


def _table(ws):
    rows = list(ws.iter_rows(values_only=True))
    header = list(rows[0])
    return header, [dict(zip(header, r)) for r in rows[1:]]


def _header(d):
    return f"{d['label']} ({d['unit']})" if d.get('unit') else d['label']


def _stat(d, stat):
    """Group_summary header of a parameter statistic (builder: '<label> <stat> (<unit>)')."""
    unit = '' if stat == 'n' else d.get('unit')
    lab = f"{d['label']} {stat}"
    return f'{lab} ({unit})' if unit else lab


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


# ── (1) pinned numbers ──────────────────────────────────────────────────────

def _new_numbers(exports, path):
    flow, kind = path.rsplit('_', 1)
    if flow == 'single':
        return [v for vals in F.xlsx_numbers(exports['single']['xlsx'][1]).values() for v in vals]
    if kind == 'csv':
        return F.csv_numbers(exports[flow]['csv'][1])
    data = exports[flow]['xlsx'][1] if kind == 'xlsx' else exports[flow]['zip'][1]
    return [v for vals in F.xlsx_numbers(data).values() for v in vals]


def test_baseline_numbers_still_present(exports):
    golden = json.loads(BASELINE.read_text(encoding='utf-8'))
    missing = []
    for path, sheets in golden.items():
        new = sorted(set(_new_numbers(exports, path)))
        for sheet, pin in sheets.items():
            if sheet in BASELINE_EXCEPTIONS.get(path, {}):
                continue
            tol_abs = 5.0e-7 + 1e-12 if pin['tol'] == 'round6' else 0.0
            for v in pin['values']:
                tol = max(tol_abs, 1e-12 * abs(v), 1e-15)
                i = bisect_left(new, v - tol)
                if not (i < len(new) and new[i] <= v + tol):
                    missing.append((path, sheet, v))
    assert not missing, f'{len(missing)} pinned numbers missing, e.g. {missing[:10]}'


# ── (2) strict checker ──────────────────────────────────────────────────────

def test_strict_checker_on_every_download(exports):
    for wid, data in _workbooks(exports):
        wb = _wb(data)
        problems = check_workbook(wb, level='strict',
                                  wide_sheets=sorted(WIDE & set(wb.sheetnames)),
                                  summary_sheets=sorted(SUMMARY & set(wb.sheetnames)))
        assert problems == [], f'{wid}: {problems}'


def test_file_names_and_sheets(exports):
    stamp = r'\d{4}-\d{2}-\d{2}_\d{4}'
    assert re.fullmatch(rf'ojip_.+_{stamp}\.xlsx', exports['single']['xlsx'][0])
    for flow in MC_FLOWS:
        assert re.fullmatch(rf'ojip_.+_{stamp}\.xlsx', exports[flow]['xlsx'][0])
        assert re.fullmatch(rf'ojip_.+_{stamp}\.csv', exports[flow]['csv'][0])
        assert exports[flow]['zip'][0].endswith('_export.zip')
    for wid, data in _workbooks(exports):
        names = _wb(data).sheetnames
        assert names[:2] == ['Info', 'Parameters'] and 'Timing_detection' in names, wid
        assert 'Methods' in names and 'OJIP_norm' in names, wid
    single = _wb(exports['single']['xlsx'][1])
    for s in ('Group_summary', 'Group_long', 'Group_curves_norm', 'dVt_vs_control',
              'OJIP_reconstructed', 'OJIP_D1', 'OJIP_D2', 'OJIP_residuals', 'Chart_images',
              'Charts'):
        assert s in single.sheetnames, s
    assert single['Charts']._charts, 'native Excel charts missing'
    imaging = _wb(exports['mc_ojipimaging']['xlsx'][1])
    assert {'Group_summary', 'Group_curves_norm', 'dVt_vs_control', 'Charts'} <= set(imaging.sheetnames)
    for flow in ('mc_aquapen', 'mc_handypea'):       # no groups in these sources
        assert 'Group_summary' not in _wb(exports[flow]['xlsx'][1]).sheetnames


# ── (3) content == screen, independent recomputation ─────────────────────────

def _assert_params_equal(row, vals, defs, where):
    for d in defs:
        got, want = row[_header(d)], vals.get(d['key'])
        if want is None or (isinstance(want, float) and not math.isfinite(want)):
            assert got == (ND if d['nd'] else None), f'{where} {d["key"]}: {got!r}'
        else:
            assert got == pytest.approx(want, rel=1e-12, abs=1e-15), f'{where} {d["key"]}'


def test_single_parameters_equal_screen(exports):
    scr = exports['single']['screen']
    _, rows = _table(_wb(exports['single']['xlsx'][1])['Parameters'])
    assert sorted(r['File'] for r in rows) == sorted(scr['files'])
    for r in rows:
        assert r['Group'] == scr['groups'].get(r['File'])
        assert r['Status'].startswith('OK')
        _assert_params_equal(r, scr['params'][r['File']], scr['defs'], r['File'])
    # rows ordered by group, then analysis order
    assert [r['Group'] for r in rows] == sorted(r['Group'] for r in rows)


@pytest.mark.parametrize('flow', MC_FLOWS)
def test_mc_parameters_equal_screen(exports, flow):
    scr = exports[flow]['screen']
    by_slot = {r['slot'] + 1: r for r in scr['rows']}
    # Sample = the screen name; a name repeated on screen gets the curve-column label
    # ('x', 'x (2)', … in curve order #) so each row matches its curve column
    # (developer decision 2026-12-23: export may differ from the screen here).
    label, seen = {}, {}
    for num in sorted(by_slot):
        name = str(by_slot[num]['name'])
        seen[name] = seen.get(name, 0) + 1
        label[num] = name if seen[name] == 1 else f'{name} ({seen[name]})'
    for kind in ('xlsx', 'zip'):
        data = exports[flow][kind][1]
        _, rows = _table(_wb(data)['Parameters'])
        assert sorted(r['#'] for r in rows) == sorted(by_slot)
        for r in rows:
            s = by_slot[r['#']]
            assert str(r['Sample']) == label[r['#']]
            assert r['Group'] == (s['line'] if flow == 'mc_ojipimaging' else None)
            assert r['Status'] == ('ERROR: ' + s['error'] if s['error'] else r['Status'])
            _assert_params_equal(r, s['vals'], scr['defs'], f'{flow}/{kind} #{r["#"]}')


def _groups_of_curves(wb):
    """Curve column header → group. Curve columns follow the analysis order (#) of the
    analysed curves (Status not ERROR); repeated sample names get ' (2)' … in headers."""
    _, rows = _table(wb['Parameters'])
    ok = sorted((r for r in rows if not str(r['Status']).startswith('ERROR')),
                key=lambda r: r['#'])
    hdr = [c.value for c in wb['OJIP_norm'][1]][1:]
    assert len(hdr) == len(ok)
    for h, r in zip(hdr, ok):
        assert str(h) == str(r['Sample']) or str(h).startswith(f"{r['Sample']} (")
    return {str(h): r['Group'] for h, r in zip(hdr, ok)}


def _norm_columns(wb):
    hdr, rows = _table(wb['OJIP_norm'])
    return hdr, rows


@pytest.mark.parametrize('wid', ['single_xlsx', 'mc_ojipimaging_xlsx'])
def test_group_statistics_recomputed_independently(exports, wid):
    data = dict(_workbooks(exports))[wid]
    defs = exports['single' if wid.startswith('single') else 'mc_ojipimaging']['screen']['defs']
    wb = _wb(data)
    _, prow = _table(wb['Parameters'])
    _, summ = _table(wb['Group_summary'])
    assert [r['Group'] for r in summ] == list(dict.fromkeys(r['Group'] for r in prow))
    checked = 0
    for srow in summ:
        for d in defs:
            p = _header(d)
            vals = [r[p] for r in prow if r['Group'] == srow['Group'] and _num(r[p])]
            assert srow[_stat(d, 'n')] == len(vals), (srow['Group'], p)
            if not vals:
                # blank if every value is blank (not applicable, e.g. dip parameters), else n.d.
                members = [r[p] for r in prow if r['Group'] == srow['Group']]
                expected = None if all(v is None for v in members) else ND
                assert srow[_stat(d, 'mean')] == expected, (srow['Group'], p)
                continue
            assert srow[_stat(d, 'mean')] == pytest.approx(statistics.mean(vals), rel=1e-9, abs=1e-12)
            sd = statistics.stdev(vals) if len(vals) > 1 else 0
            assert srow[_stat(d, 'SD')] == pytest.approx(sd, rel=1e-9, abs=1e-12), (srow['Group'], p)
            checked += 1
    assert checked > 50
    # Group_curves_norm from the OJIP_norm columns
    grp = _groups_of_curves(wb)
    nhdr, nrows = _norm_columns(wb)
    _, gc = _table(wb['Group_curves_norm'])
    groups = [h[:-len(' mean')] for h in gc[0] if h.endswith(' mean')]
    assert len(groups) >= 2
    for nr, g_row in zip(nrows, gc):
        assert g_row['time_ms'] == nr['time_ms']
        for g in groups:
            xs = [nr[h] for h in nhdr[1:] if grp.get(str(h)) == g and _num(nr[h])]
            want_m = statistics.mean(xs) if xs else ND
            want_s = (statistics.stdev(xs) if len(xs) > 1 else 0) if xs else ND
            for got, want in ((g_row[f'{g} mean'], want_m), (g_row[f'{g} SD'], want_s)):
                if want == ND:
                    assert got == ND
                else:
                    assert got == pytest.approx(want, rel=1e-9, abs=1e-12)


def test_single_group_statistics_equal_screen(exports):
    """Export (builder group_stats) == screen (calcGroupStats → _sampleSD)."""
    scr = exports['single']['screen']
    wb = _wb(exports['single']['xlsx'][1])
    _, summ = _table(wb['Group_summary'])
    defs = {d['key']: d for d in scr['defs']}
    checked = 0
    for srow in summ:
        st = scr['stats'][srow['Group']]
        for key, s in st['params'].items():
            if key not in defs:
                continue                      # text / non-exported keys
            d = defs[key]
            assert srow[_stat(d, 'n')] == s['n'], (srow['Group'], key)
            assert srow[_stat(d, 'mean')] == pytest.approx(s['mean'], rel=1e-12, abs=1e-15)
            assert srow[_stat(d, 'SD')] == pytest.approx(s['sd'], rel=1e-9, abs=1e-12), (srow['Group'], key)
            checked += 1
    assert checked > 50
    _, gc = _table(wb['Group_curves_norm'])
    for g, st in scr['stats'].items():
        assert len(gc) == len(st['dn_means'])
        for row, m, sd in zip(gc, st['dn_means'], st['dn_sds']):
            assert row[f'{g} mean'] == pytest.approx(m, rel=1e-12, abs=1e-15)
            assert row[f'{g} SD'] == pytest.approx(sd, rel=1e-9, abs=1e-12)


@pytest.mark.parametrize('wid', ['single_xlsx', 'mc_ojipimaging_xlsx', 'mc_ojipimaging_zip'])
def test_dvt_recomputed_independently(exports, wid):
    wb = _wb(dict(_workbooks(exports))[wid])
    info = {r[0]: r[1] for r in wb['Info'].iter_rows(values_only=True)}
    _, prow = _table(wb['Parameters'])
    first = prow[0]['Group']
    flow = 'single' if wid.startswith('single') else 'mc_ojipimaging'
    assert exports[flow]['screen']['dvt'] == first             # default: the first group
    assert info['dVt control group'] == first
    grp = _groups_of_curves(wb)
    nhdr, nrows = _norm_columns(wb)
    dhdr, drows = _table(wb['dVt_vs_control'])
    assert len(dhdr) == len(nhdr)
    controls = [h for h in nhdr[1:] if grp.get(str(h)) == first]
    for nr, dr in zip(nrows, drows):
        xs = [nr[h] for h in controls if _num(nr[h])]
        ref = statistics.mean(xs)
        for h in nhdr[1:]:
            got = dr[f'{h} [{grp[str(h)]}]']
            if _num(nr[h]):
                assert got == pytest.approx(nr[h] - ref, rel=1e-9, abs=1e-12)
            else:
                assert got is None


@pytest.mark.parametrize('flow', MC_FLOWS)
def test_csv_columns_equal_parameters_sheet(exports, flow):
    import csv
    text = exports[flow]['csv'][1]
    assert text.startswith(b'\xef\xbb\xbf')
    rows = list(csv.reader(io.StringIO(text.decode('utf-8-sig'))))
    sheet = [list(r) for r in _wb(exports[flow]['xlsx'][1])['Parameters'].iter_rows(values_only=True)]
    assert rows[0] == sheet[0]
    assert len(rows) == len(sheet)
    for got, want in zip(rows[1:], sheet[1:]):
        for g, w in zip(got, want):
            if _num(w):
                assert float(g) == pytest.approx(w, rel=1e-15)
            elif w is None:
                assert g == ''
            elif hasattr(w, 'isoformat'):
                assert g == w.isoformat(sep=' ')
            else:
                assert g == str(w)


# ── (4) layout snapshot ─────────────────────────────────────────────────────

def _layout(data):
    wb = _wb(data)
    out = {}
    for ws in wb.worksheets:
        first = next(ws.iter_rows(min_row=1, max_row=1, values_only=True), ())
        out[ws.title] = {'header': [v for v in first if v is not None] if ws.title != 'Info' else ['Key', 'Value'],
                         'rows': ws.max_row if ws.title not in ('Chart_images', 'Charts') else None}
    return out


def test_layout_snapshot(exports):
    layout = {wid: _layout(data) for wid, data in _workbooks(exports)}
    if os.environ.get('OJIP_UPDATE_LAYOUT') == '1':
        LAYOUT.write_text(json.dumps(layout, indent=1, ensure_ascii=False), encoding='utf-8')
    assert layout == json.loads(LAYOUT.read_text(encoding='utf-8'))
