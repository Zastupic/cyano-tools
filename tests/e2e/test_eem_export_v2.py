"""
E2E: the EEM / 77 K spectra Excel export on the shared builder (export redesign,
Phase 2 + Phase 3 extras; .claude/docs/export_format.md section 3 "77 K / EEM spectra").

Every test works on the REAL download: "Try with example data" (scenarios in
tests/eem_export_scenarios.py) → "Download .xlsx" → POST /api/export_xlsx → file.

* pins      : every number of the pre-migration export (tests/golden/eem_export_baseline.json)
              is still in the new workbook, in the sheet that took over its content.
* strict    : tests/xlsx_checks.py at level 'strict' with explicit wide/summary sheet lists.
* content   : exported spectra == the plotted Chart.js datasets; ratios == the screen tables;
              group statistics recomputed independently (statistics.mean / stdev) and
              compared with the on-screen group table.
* layout    : sheet names + headers + row counts == tests/golden/eem_export_layout.json
              (regenerate with EEM_UPDATE_LAYOUT=1 after an intended layout change).
"""

import bisect
import io
import json
import math
import os
import re
import statistics
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pytest

TESTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TESTS))
import eem_export_scenarios as sc  # noqa: E402
from xlsx_checks import ND, check_workbook  # noqa: E402

pytestmark = pytest.mark.eem

BASELINE = TESTS / 'golden' / 'eem_export_baseline.json'
LAYOUT = TESTS / 'golden' / 'eem_export_layout.json'
FILENAME_RE = re.compile(r'^eem_77k_spectra_example_file_\d{4}-\d{2}-\d{2}_\d{4}\.xlsx$')

EM_77K = ['Em_Ex360', 'Em_Ex440', 'Em_Ex560', 'Em_Ex620']
EX_77K = ['Ex_Em662', 'Ex_Em689', 'Ex_Em724']
EM_RT = ['Em_Ex440', 'Em_Ex620']
EX_RT = ['Ex_Em657', 'Ex_Em685', 'Ex_Em705', 'Ex_Em730']

# Explicit sheet lists for the strict checker (plot-ready sheets have no Group/Sample).
WIDE_SHEETS = {
    's77k_default': EM_77K + EX_77K,
    's77k_full': EM_77K + EX_77K + ['Group_' + n for n in EM_77K + EX_77K] + ['PARAFAC_loadings'],
    'sRT': EM_RT + EX_RT,
}
SUMMARY_SHEETS = {'s77k_default': [], 's77k_full': ['Group_summary'], 'sRT': []}

# Old sheet → new sheets that must contain all of its numbers.
#   Params - Fixed WL        → Ratios
#   Params - Gauss Deconv    → Gauss_fits (R², family sums), Gauss_peaks_long (areas), Ratios
#   Deconv Ex440 / Ex620     → Gauss_fits, Gauss_peaks_long
#   Params - PARAFAC         → Info (components, variance, RMSE), PARAFAC_scores, Ratios
#   Em@ExNNN / Ex@EmNNN      → Em_spectra_long / Ex_spectra_long (raw columns)
#   NormEm@ExNNN / NormEx@…  → Em_ExNNN / Ex_EmNNN, exported with the 'Ref. λ' display mode
# Intended exception: the old NormEm/NormEx sheets always held the reference-λ
# normalisation, whatever the page displayed. The new spectra sheets hold the spectra
# AS DISPLAYED (single shared function getSpectrumData), so those numbers are checked
# with the page switched to 'Ref. λ' — the mode in which the page shows them.


def _new_sheets_for(old):
    if old == 'Params - Fixed WL':
        return ['Ratios']
    if old == 'Params - Gauss Deconv':
        return ['Gauss_fits', 'Gauss_peaks_long', 'Ratios']
    if old.startswith('Deconv Ex'):
        return ['Gauss_fits', 'Gauss_peaks_long']
    if old == 'Params - PARAFAC':
        return ['Info', 'PARAFAC_scores', 'Ratios']
    m = re.fullmatch(r'(Norm)?(Em|Ex)@(Ex|Em)(\d+)', old)
    assert m, f'no mapping for old sheet {old!r}'
    norm, kind, fixed, wl = m.groups()
    if norm:
        return [f'{kind}_{fixed}{wl}']
    return [f'{kind}_spectra_long']


# ── fixtures / helpers ──────────────────────────────────────────────────────

def _download(page, selector='#eem-download-xlsx-btn'):
    with page.expect_download(timeout=300000) as dl:
        page.locator(selector).click()
    data = Path(dl.value.path()).read_bytes()
    return dl.value.suggested_filename, data


def _wb(data):
    return openpyxl.load_workbook(io.BytesIO(data))


@pytest.fixture(scope='module')
def eem(browser, base_url):
    """get(name) → page state + downloaded workbook for one scenario (cached per module)."""
    cache = {}

    def get(name):
        if name not in cache:
            ctx = browser.new_context(base_url=base_url, accept_downloads=True)
            page = ctx.new_page()
            errors, requests = [], []
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.on('dialog', lambda d: (errors.append('dialog: ' + d.message), d.dismiss()))
            page.on('request', lambda r: requests.append(r.url))
            sc.run_scenario(page, name)
            fname, data = _download(page)
            cache[name] = SimpleNamespace(ctx=ctx, page=page, filename=fname, data=data,
                                          wb=_wb(data), errors=errors, requests=requests)
        return cache[name]

    yield get
    for c in cache.values():
        c.ctx.close()


def _rows(ws):
    it = ws.iter_rows(values_only=True)
    header = list(next(it))
    return header, [dict(zip(header, r)) for r in it]


def _numbers(ws):
    out = []
    for row in ws.iter_rows(values_only=True):
        for v in row:
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                out.append(float(v))
    return sorted(out)


def _contains(sorted_vals, x):
    """x is in sorted_vals up to the 12-significant-digit pin precision."""
    tol = max(abs(x) * 1e-10, 1e-12)
    i = bisect.bisect_left(sorted_vals, x - tol)
    return i < len(sorted_vals) and sorted_vals[i] <= x + tol


def _isnum(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _close(a, b, rel=1e-9, abs_=1e-12):
    return a == pytest.approx(b, rel=rel, abs=abs_)


def _set_norm(page, mode):
    page.locator('#eem-spectra-tab').click()               # the buttons sit on the Spectra tab
    page.locator(f'#spectra-norm-btns [data-norm="{mode}"]').click()
    page.wait_for_function('(m) => normMode === m', arg=mode)


# ── 1. file name, order, privacy ────────────────────────────────────────────

@pytest.mark.parametrize('scenario', sc.SCENARIOS)
def test_download_name_order_and_privacy(eem, scenario):
    r = eem(scenario)
    assert FILENAME_RE.match(r.filename), r.filename
    assert not r.errors, r.errors
    names = r.wb.sheetnames
    assert names[:3] == ['Info', 'Ratios', 'Ratios_long'], names
    assert names[-1] == 'Charts' and names[-2] == 'Methods', names
    assert any(u.endswith('/api/export_xlsx') for u in r.requests)
    assert not [u for u in r.requests if '/static/uploads/' in u]


# ── 2. strict checker ──────────────────────────────────────────────────────

@pytest.mark.parametrize('scenario', sc.SCENARIOS)
def test_strict_checker(eem, scenario):
    wb = eem(scenario).wb
    for n in WIDE_SHEETS[scenario] + SUMMARY_SHEETS[scenario]:
        assert n in wb.sheetnames, n
    problems = check_workbook(wb, level='strict', wide_sheets=WIDE_SHEETS[scenario],
                              summary_sheets=SUMMARY_SHEETS[scenario])
    assert not problems, '\n'.join(problems)


# ── 3. before/after pins ────────────────────────────────────────────────────

@pytest.mark.parametrize('scenario', sc.SCENARIOS)
def test_pinned_numbers_survive_migration(eem, scenario):
    base = json.loads(BASELINE.read_text(encoding='utf-8'))['scenarios']
    pins = {}
    for old, vals in base[scenario].items():
        if isinstance(vals, str):                       # 'same as <scenario>'
            vals = base[vals.split()[-1]][old]
        pins[old] = vals

    r = eem(scenario)
    page = r.page
    wbs = {'default': r.wb}
    if any(o.startswith('Norm') for o in pins):
        _set_norm(page, 'ref')
        try:
            wbs['ref'] = _wb(_download(page)[1])
        finally:
            _set_norm(page, 'peak')

    cache = {}
    missing = []
    for old, vals in pins.items():
        wb = wbs['ref' if old.startswith('Norm') else 'default']
        targets = _new_sheets_for(old)
        pool = []
        for t in targets:
            assert t in wb.sheetnames, (old, t, wb.sheetnames)
            key = (id(wb), t)
            if key not in cache:
                cache[key] = _numbers(wb[t])
            pool.append(cache[key])
        for x in vals:
            if not any(_contains(p, x) for p in pool):
                missing.append((old, x))
    assert not missing, f'{len(missing)} pinned numbers lost, e.g. {missing[:10]}'


# ── 4. content: spectra as displayed ────────────────────────────────────────

_PLOTTED = """() => {
    renderSpectraTab();
    const out = {};
    Object.keys(chartInst).forEach(k => {
        if (!/^(em-ex|ex-em)-/.test(k) || !chartInst[k]) return;
        out[k] = chartInst[k].data.datasets.map(d => ({label: d.label,
            x: d.data.map(p => p.x), y: d.data.map(p => p.y)}));
    });
    return out;
}"""


def _assert_spectra_equal_plotted(page, wb):
    plotted = page.evaluate(_PLOTTED)
    assert plotted
    for key, datasets in plotted.items():
        kind, fixed, wl = ('Em', 'Ex', key[6:]) if key.startswith('em-ex') else ('Ex', 'Em', key[6:])
        header, rows = _rows(wb[f'{kind}_{fixed}{wl}'])
        axis = f'{kind} (nm)'
        for ds in datasets:
            assert ds['label'] in header, (key, ds['label'])
            col = [row[ds['label']] for row in rows]
            assert [row[axis] for row in rows] == ds['x']
            for a, b in zip(col, ds['y']):
                assert _close(a, b), (key, ds['label'], a, b)
        # the long sheet carries the same displayed values
        lh, lrows = _rows(wb[f'{kind}_spectra_long'])
        dcol = next(h for h in lh if h.startswith(f'{fixed} {wl} nm (') and 'raw' not in h)
        for ds in datasets[:2]:
            vals = [row[dcol] for row in lrows if row['Sample'] == ds['label']]
            xs = [row[axis] for row in lrows if row['Sample'] == ds['label']]
            got = dict(zip(xs, vals))
            for x, y in zip(ds['x'], ds['y']):
                assert _close(got[x], y), (key, ds['label'], x)


@pytest.mark.parametrize('scenario', sc.SCENARIOS)
def test_exported_spectra_equal_plotted(eem, scenario):
    r = eem(scenario)
    _assert_spectra_equal_plotted(r.page, r.wb)


def test_exported_spectra_follow_display_normalisation(eem):
    """Area normalisation on screen → area-normalised spectra in the workbook."""
    r = eem('s77k_default')
    _set_norm(r.page, 'area')
    try:
        wb = _wb(_download(r.page)[1])
        _assert_spectra_equal_plotted(r.page, wb)
        header, rows = _rows(wb['Em_Ex440'])
        col = [row[header[1]] for row in rows]
        assert sum(col) == pytest.approx(1.0, rel=1e-9)
        info = {row[0]: row[1] for row in wb['Info'].iter_rows(values_only=True)}
        assert info['Spectra unit'] == 'rel., sum = 1'
    finally:
        _set_norm(r.page, 'peak')


# ── 5. content: ratios == screen ────────────────────────────────────────────

_SCREEN_PARAMS = """() => {
    renderDerivedTab();
    const t = document.getElementById('params-data-table');
    const head = Array.from(t.querySelectorAll('thead th')).map(th => th.textContent.trim());
    const rows = Array.from(t.querySelectorAll('tbody tr')).map(tr =>
        Array.from(tr.cells).map(td => td.textContent.trim()));
    return {head, rows};
}"""

_SCREEN_COMPARISON = """() => {
    renderComparisonTab();
    const groups = eemData.analysis_mode === 'RT' ? RT_COMPARISON_GROUPS : COMPARISON_GROUPS;
    const out = [];
    groups.forEach(g => {
        const t = document.querySelector('#comparison-table-' + g.id + ' table');
        if (!t) return;
        const nSub = t.querySelectorAll('thead tr:last-child th').length - 1;
        const per = nSub / g.params.length;
        t.querySelectorAll('tbody tr').forEach(tr => {
            const cells = Array.from(tr.cells);
            const fname = cells[0].getAttribute('title');
            g.params.forEach((p, i) => {
                const c = cells.slice(1 + i * per, 1 + (i + 1) * per).map(td => td.textContent.trim());
                out.push({fname, label: p.label, fixed: c[0], gauss: c[1], parafac: per > 2 ? c[2] : null});
            });
        });
    });
    return out;
}"""


def _screen_num(text):
    return None if text in ('—', '', None) else float(text)


@pytest.mark.parametrize('scenario', sc.SCENARIOS)
def test_ratios_equal_screen_tables(eem, scenario):
    r = eem(scenario)
    header, rows = _rows(r.wb['Ratios'])
    by_sample = {row['Sample']: row for row in rows}
    screen = r.page.evaluate(_SCREEN_PARAMS)
    checked = 0
    for srow in screen['rows']:
        fname = srow[0]
        for label, text in zip(screen['head'][1:], srow[1:]):
            assert label in header, (label, header)
            got = by_sample[fname][label]
            want = _screen_num(text)
            if want is None:
                assert got == ND, (fname, label, got)
            else:
                assert _isnum(got) and round(got, 4) == pytest.approx(want, abs=1e-9), \
                    (fname, label, got, text)
                checked += 1
    assert checked >= len(screen['rows']) * 3

    # Comparison tab (Fixed WL | Gaussian | PARAFAC) == Ratios_long
    _, long_rows = _rows(r.wb['Ratios_long'])
    long = {(x['Sample'], x['Ratio'], x['Method']): x['Value'] for x in long_rows}
    cmp_rows = r.page.evaluate(_SCREEN_COMPARISON)
    assert cmp_rows
    n_methods = set()
    for c in cmp_rows:
        for method, text in (('Fixed WL', c['fixed']), ('Gauss', c['gauss']), ('PARAFAC', c['parafac'])):
            if text is None:
                continue
            want = _screen_num(text)
            got = long.get((c['fname'], c['label'], method))
            if want is None:
                assert got in (None, ND), (c, method, got)
            else:
                assert _isnum(got) and round(got, 3) == pytest.approx(want, abs=1e-9), (c, method, got)
                n_methods.add(method)
    if scenario == 's77k_full':
        assert n_methods == {'Fixed WL', 'Gauss', 'PARAFAC'}, n_methods


def test_gauss_and_parafac_ratios_come_from_the_app_functions(eem):
    r = eem('s77k_full')
    gp, pp = r.page.evaluate('() => [computeGaussianParamsFromBatch(), computeParafacParams()]')
    header, rows = _rows(r.wb['Ratios'])
    gauss_cols = [h for h in header if h.startswith('Gauss ')]
    pf_cols = [h for h in header if h.startswith('PARAFAC ')]
    assert len(gauss_cols) == 8 and len(pf_cols) == 8, header      # Ex 440 + Ex 620 presets
    defs = r.page.evaluate('() => [GAUSS_RATIO_DEFS, PARAFAC_RATIO_DEFS]')
    label_to_key = {'Gauss ' + d['label']: d['key'] for d in defs[0]}
    label_to_key.update({'PARAFAC ' + d['label']: d['key'] for d in defs[1]})
    n = 0
    for row in rows:
        for col in gauss_cols + pf_cols:
            src = gp if col.startswith('Gauss') else pp
            v = (src.get(row['Sample']) or {}).get(label_to_key[col])
            if v is None:
                assert row[col] in (None, ND), (row['Sample'], col, row[col])
            else:
                assert _close(row[col], v), (row['Sample'], col)
                n += 1
    assert n > 50


# ── 6. group statistics ────────────────────────────────────────────────────

_SCREEN_GROUPS = """() => {
    renderGroupsTab();
    const t = document.querySelector('#group-table-container table');
    const head = Array.from(t.querySelectorAll('thead th')).map(th => th.textContent.trim());
    const rows = Array.from(t.querySelectorAll('tbody tr')).map(tr =>
        Array.from(tr.cells).map(td => td.textContent.trim()));
    return {head, rows};
}"""


def test_group_summary_recomputed_and_equal_to_screen(eem):
    r = eem('s77k_full')
    wb = r.wb
    rheader, rrows = _rows(wb['Ratios'])
    _, grows = _rows(wb['Group_summary'])
    stats = {(g['Group'], g['Parameter']): g for g in grows}
    params = [h for h in rheader if h not in ('Group', 'Sample', 'File', 'QC note')]

    def empty_stat(g, p):
        # no valid value: blank if every value is blank (not applicable), else n.d.
        return None if all(x[p] is None for x in rrows if x['Group'] == g) else ND

    checked = 0
    for g in ('A', 'B', 'C'):
        for p in params:
            vals = [x[p] for x in rrows if x['Group'] == g and isinstance(x[p], (int, float))]
            st = stats[(g, p)]
            assert st['n'] == len(vals), (g, p)
            if not vals:
                assert st['Mean'] == empty_stat(g, p), (g, p)
                continue
            assert _close(st['Mean'], statistics.mean(vals), rel=1e-12, abs_=1e-15)
            sd = statistics.stdev(vals) if len(vals) > 1 else 0.0
            assert _close(st['SD'], sd, rel=1e-9, abs_=1e-15), (g, p)
            assert _close(st['SEM'], sd / math.sqrt(len(vals)), rel=1e-9, abs_=1e-15)
            checked += 1
    assert checked > 60

    # Export == screen (the Groups tab shows mean, SD and n to 4 decimals)
    screen = r.page.evaluate(_SCREEN_GROUPS)
    head = screen['head']
    seen = 0
    for srow in screen['rows']:
        label = srow[0]
        for gi, g in enumerate(('A', 'B', 'C')):
            i = head.index(f'{g} mean')
            mean_txt, sd_txt, n_txt = srow[i], srow[i + 1], srow[i + 2]
            st = stats[(g, label)]
            assert st['n'] == int(n_txt), (label, g)
            if mean_txt == '—':
                assert st['Mean'] == empty_stat(g, label), (label, g)
                continue
            assert round(st['Mean'], 4) == pytest.approx(float(mean_txt), abs=1e-9), (label, g)
            assert round(st['SD'], 4) == pytest.approx(float(sd_txt), abs=1e-9), (label, g)
            seen += 1
    assert seen >= 20


@pytest.mark.parametrize('sheet', ['Em_Ex440', 'Ex_Em689'])
def test_group_spectra_recomputed(eem, sheet):
    wb = eem('s77k_full').wb
    kind, rest = sheet.split('_')
    fixed, wl = rest[:2], rest[2:]
    lh, lrows = _rows(wb[f'{kind}_spectra_long'])
    dcol = next(h for h in lh if h.startswith(f'{fixed} {wl} nm (') and 'raw' not in h)
    unit = dcol[dcol.index('('):]
    axis = f'{kind} (nm)'
    gh, grows = _rows(wb[f'Group_{sheet}'])
    assert gh == [axis] + [f'{g} mean {unit}' for g in 'ABC'] + [f'{g} SD {unit}' for g in 'ABC']
    by = {}
    for x in lrows:
        by.setdefault((x[axis], x['Group']), []).append(x[dcol])
    for row in grows:
        for g in 'ABC':
            vals = by[(row[axis], g)]
            assert _close(row[f'{g} mean {unit}'], statistics.mean(vals), rel=1e-12, abs_=1e-15)
            assert _close(row[f'{g} SD {unit}'], statistics.stdev(vals), rel=1e-9, abs_=1e-15)
    assert len(grows) == len({x[axis] for x in lrows})


# ── 7. native charts ───────────────────────────────────────────────────────

@pytest.mark.parametrize('scenario,source,err_bars', [
    ('s77k_full', 'Group_Em_Ex', True), ('s77k_default', 'Em_Ex', False)])
def test_native_emission_charts(eem, scenario, source, err_bars):
    z = zipfile.ZipFile(io.BytesIO(eem(scenario).data))
    charts = sorted(n for n in z.namelist() if re.match(r'xl/charts/chart\d+\.xml$', n))
    assert len(charts) == 4, charts                       # Ex 360, 440, 560, 620
    for n in charts:
        xml = z.read(n).decode('utf-8')
        assert f"'{source}" in xml or f'{source}' in xml, n
        assert ('errBars' in xml) == err_bars, n


# ── 8. layout snapshot ─────────────────────────────────────────────────────

def _layout(data):
    wb = _wb(data)
    z = zipfile.ZipFile(io.BytesIO(data))
    out = {}
    for ws in wb.worksheets:
        if ws.title == 'Charts':
            out[ws.title] = {'charts': sum(1 for n in z.namelist() if re.match(r'xl/charts/chart\d+\.xml$', n))}
            continue
        rows = list(ws.iter_rows(values_only=True))
        if ws.title in ('Methods', 'Info'):
            out[ws.title] = {'rows': len(rows),
                             'keys': [r[0] for r in rows] if ws.title == 'Info' and rows else None}
            if ws.title == 'Info':
                out[ws.title]['keys'] = [k for k in out[ws.title]['keys'] if k != 'Exported']
            continue
        out[ws.title] = {'header': list(rows[0]) if rows else [], 'rows': len(rows) - 1}
    return out


def test_layout_snapshot(eem):
    got = {name: _layout(eem(name).data) for name in sc.SCENARIOS}
    if os.environ.get('EEM_UPDATE_LAYOUT') == '1':
        LAYOUT.write_text(json.dumps(got, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')
    want = json.loads(LAYOUT.read_text(encoding='utf-8'))
    assert got == want


# ── 9. optional EEM matrices ───────────────────────────────────────────────

def test_eem_matrices_export_option(eem):
    r = eem('s77k_default')
    page = r.page
    assert page.locator('#eem-export-matrices-wrap').is_visible()
    page.locator('#eem-export-matrices').check()
    try:
        data = _download(page)[1]
    finally:
        page.locator('#eem-export-matrices').uncheck()
    wb = _wb(data)
    names = [n for n in wb.sheetnames if n.startswith('EEM_')]
    files = page.evaluate('eemData.files')
    assert len(names) == len(files) == 9, names
    assert wb.sheetnames.index(names[-1]) < wb.sheetnames.index('Methods')
    problems = check_workbook(wb, level='strict', wide_sheets=WIDE_SHEETS['s77k_default'] + names)
    assert not problems, '\n'.join(problems)
    m = page.evaluate('(f) => eemData.maps[f]', files[3])
    ws = wb[names[3]]
    rows = list(ws.iter_rows(values_only=True))
    assert len(rows) == len(m['ex_wl']) + 1 and len(rows[0]) == len(m['em_wl']) + 1
    assert rows[0][0] == 'Ex \\ Em (nm)'
    assert [float(h) for h in rows[0][1:]] == m['em_wl']
    for xi in (0, len(m['ex_wl']) // 2, len(m['ex_wl']) - 1):
        assert rows[xi + 1][0] == m['ex_wl'][xi]
        for j in (0, 123, len(m['em_wl']) - 1):
            assert _close(rows[xi + 1][j + 1], m['intensity'][j][xi])
    info = {row[0]: row[1] for row in wb['Info'].iter_rows(values_only=True)}
    assert info['EEM matrices'].startswith('included')


# ── 10. n.d. vs blank ──────────────────────────────────────────────────────

def test_nd_versus_blank_in_gauss_columns(eem):
    """Fit missing → 'n.d.' + QC note; peak family absent from the model → blank."""
    r = eem('s77k_default')
    page = r.page
    files = page.evaluate('eemData.files')
    page.evaluate(
        """(files) => {
            deconvBatchResults = { ex440: {}, ex620: {}, ex560: {} };
            deconvBatchResults.ex440[files[0]] = { fitParams: [20, 685, 5, 30, 695, 4], r2: 0.95,
                                                   exWl: 440, peakLabels: ['CP43', 'CP47'] };
            deconvBatchResults.ex440[files[1]] = { fitParams: [20, 685, 5, 30, 695, 4, 40, 720, 9],
                                                   r2: 0.97, exWl: 440, peakLabels: ['CP43', 'CP47', 'PSI'] };
        }""", files)
    try:
        wb = _wb(_download(page)[1])
    finally:
        page.evaluate("deconvBatchResults = { ex440: {}, ex620: {}, ex560: {} }")
    _, rows = _rows(wb['Ratios'])
    by = {x['Sample']: x for x in rows}
    col = 'Gauss PSII:PSI (Ex 440)'
    assert by[files[0]][col] is None                       # model has no PSI peak
    assert by[files[0]]['Gauss CP43/CP47 (Ex 440)'] == pytest.approx((20 * 5) / (30 * 4))
    assert _isnum(by[files[1]][col])
    assert by[files[2]][col] == ND
    assert 'no Ex 440 fit' in by[files[2]]['QC note']
    _, fits = _rows(wb['Gauss_fits'])
    fit = {x['Sample']: x for x in fits}
    assert fit[files[2]]['R²'] == ND and 'no fit' in fit[files[2]]['QC note']
    assert fit[files[0]]['PSI area sum (a.u.)'] is None
    assert fit[files[1]]['PSI area sum (a.u.)'] == pytest.approx(40 * 9 * math.sqrt(2 * math.pi))
    _, longr = _rows(wb['Ratios_long'])
    gl = [x for x in longr if x['Method'] == 'Gauss' and x['Ratio'] == 'PSII : PSI']
    assert {x['Sample'] for x in gl} == set(files) - {files[0]}  # not applicable → no row
    assert all(x['Value'] == ND and x['QC note'] for x in gl if x['Sample'] not in files[:2])


# ── 11. RT F695 parameters ─────────────────────────────────────────────────

def test_rt_ratios_include_f695_parameters(eem):
    r = eem('sRT')
    header, rows = _rows(r.wb['Ratios'])
    f695, r730, r685 = 'F695 – CP47 (a.u.)', 'F695 / F730  (Ex440)', 'F695 / F685  (Ex440)'
    assert {f695, r730, r685} <= set(header), header
    lh, lrows = _rows(r.wb['Em_spectra_long'])
    raw = {(x['Sample'], x['Em (nm)']): x['Ex 440 nm raw (a.u.)'] for x in lrows}
    for x in rows:
        s = x['Sample']
        assert _close(x[f695], raw[(s, 695.0)])
        assert _close(x[r730], raw[(s, 695.0)] / raw[(s, 730.0)])
        assert _close(x[r685], raw[(s, 695.0)] / raw[(s, 685.0)])
    screen = r.page.evaluate(_SCREEN_PARAMS)
    assert f695 in screen['head'] and r730 in screen['head']


# ── 12. ZIP bundle ─────────────────────────────────────────────────────────

def test_zip_bundles_server_workbook_and_settings(eem):
    r = eem('s77k_default')
    with r.page.expect_download(timeout=300000) as dl:
        r.page.locator("button[onclick='downloadZIP(this)']").click()
    z = zipfile.ZipFile(io.BytesIO(Path(dl.value.path()).read_bytes()))
    xl = [n for n in z.namelist() if n.endswith('.xlsx')]
    assert len(xl) == 1 and FILENAME_RE.match(xl[0]), xl
    assert _wb(z.read(xl[0])).sheetnames == r.wb.sheetnames
    settings = json.loads(z.read('settings.json'))
    for k in ('analysis_mode', 'pigmentation', 'normalization', 'ref_norm_mode', 'ex_wavelengths',
              'em_wavelengths', 'norm_ex', 'norm_em', 'color_palette', 'rayleigh_enabled',
              'rayleigh_width', 'files'):
        assert k in settings, k
    info = {row[0]: row[1] for row in r.wb['Info'].iter_rows(values_only=True)}
    assert info['Reference λ for emission spectra (nm)'] == settings['norm_em']
    assert info['Reference λ for excitation spectra (nm)'] == settings['norm_ex']
    assert info['Files'] == ', '.join(settings['files'])
