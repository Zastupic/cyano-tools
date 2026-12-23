"""
E2E: the light-curves "Download .xlsx" button after "Try with example data"
(export redesign Phase 2, shared builder; layout in .claude/docs/export_format.md §3).

Groups are assigned through the real Groups-tab controls. The downloaded workbook must
pass the strict checker, carry the API values, and its group statistics (computed by the
shared builder) must equal the values the page shows (calcGroupStats / _sampleSD, which
feed the group charts) and an independent recomputation with `statistics`.
"""

import io
import math
import os
import re
import statistics
import sys
import zipfile
from pathlib import Path

import openpyxl
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from xlsx_checks import check_workbook  # noqa: E402

pytestmark = pytest.mark.lightcurves

WIDE_SHEETS = ['Ft', 'Fm', 'YII', 'ETR_measured', 'ETR_used_for_fit', 'ETR_fitted', 'NPQ',
               'qP', 'qN', 'ETR_fit_curve', 'Group_ETR', 'Raw_fluorescence']
SUMMARY_SHEETS = ['Group_summary']
ETR_UNIT = '(µmol e⁻ m⁻² s⁻¹)'
# Group_summary label → (JS params key, unit suffix)
GROUP_PARAMS = {
    'α': ('alpha', ''), 'β': ('beta', ''),
    'ETRmax measured': ('etr_max_measured', ' ' + ETR_UNIT),
    'ETRmax α/β': ('etr_max_from_ab', ' ' + ETR_UNIT),
    'ETRmPot': ('etr_mpot', ' ' + ETR_UNIT),
    'Ik': ('ik', ' (µmol photons m⁻² s⁻¹)'), 'Ib': ('ib', ' (µmol photons m⁻² s⁻¹)'),
}


def _records(ws):
    rows = list(ws.iter_rows(values_only=True))
    return [dict(zip(rows[0], r)) for r in rows[1:]]


def _assign(page, indices, name):
    page.evaluate("""(idx) => {
        document.querySelectorAll('.group-check').forEach((cb, i) => { cb.checked = idx.includes(i); });
    }""", indices)
    page.fill('#group-name-input', name)
    page.click('#assign-group-btn')


@pytest.fixture(scope='module')
def lc_download(browser, base_url):
    ctx = browser.new_context(base_url=base_url, accept_downloads=True)
    page = ctx.new_page()
    uploads = []
    page.on('request', lambda r: uploads.append(r.url) if '/static/uploads/' in r.url else None)
    page.goto('/RapidLightCurves', wait_until='domcontentloaded', timeout=60000)
    page.get_by_role('button', name='Try with example data').first.click()
    page.wait_for_selector('#xlsx-summary-link', state='visible', timeout=120000)
    page.click('#tab-groups-link')
    n = page.evaluate('lcData.files.length')
    _assign(page, list(range(4)), 'Control')
    _assign(page, list(range(4, n)), 'High light')
    page.wait_for_selector('#group-results', state='visible', timeout=30000)
    with page.expect_download(timeout=180000) as dl:
        page.locator('#xlsx-summary-link').click()
    raw = Path(dl.value.path()).read_bytes()
    screen = page.evaluate("""() => ({
        data: lcData, groups: groups, stats: calcGroupStats(),
        alphaChart: chartInst['group-params-alpha-chart'].data.datasets.map(
            d => ({label: d.label, y: d.data[0].y, sd: d.data[0].yMax - d.data[0].y})),
    })""")
    yield {'name': dl.value.suggested_filename, 'raw': raw, 'uploads': uploads,
           'wb': openpyxl.load_workbook(io.BytesIO(raw)), **screen}
    ctx.close()


def test_download_passes_strict_checker(lc_download):
    wb = lc_download['wb']
    problems = check_workbook(wb, level='strict', wide_sheets=WIDE_SHEETS,
                              summary_sheets=SUMMARY_SHEETS)
    assert not problems, '\n'.join(problems)
    assert wb.sheetnames[:3] == ['Info', 'Fit_parameters', 'Steps_long']
    assert wb.sheetnames[-3:] == ['Methods', 'Charts', 'Chart_images']
    assert re.fullmatch(r'lightcurves_lc3_white_light_999_ue_m-2_s-1_\d{4}-\d{2}-\d{2}_\d{4}\.xlsx',
                        lc_download['name']), lc_download['name']
    assert lc_download['uploads'] == []


def test_download_values_equal_screen(lc_download):
    wb, data, groups = lc_download['wb'], lc_download['data'], lc_download['groups']
    fit = _records(wb['Fit_parameters'])
    assert [r['Group'] for r in fit] == ['Control'] * 4 + ['High light'] * (len(fit) - 4)
    for r in fit:
        p = data['params'][r['Sample']]
        assert r['Group'] == groups[r['Sample']]
        assert r['α'] == pytest.approx(p['alpha'], rel=1e-12)
        assert r['ETRmPot ' + ETR_UNIT] == pytest.approx(p['etr_mpot'], rel=1e-12)
        assert r['R²'] == pytest.approx(p['r2'], rel=1e-12)
    for r in _records(wb['Steps_long']):
        sd = data['step_data'][r['Sample']]
        assert r['rETR ' + ETR_UNIT] == pytest.approx(sd['etr_measured'][r['Step'] - 1], rel=1e-12)


def test_group_summary_equals_screen_and_statistics(lc_download):
    wb, stats = lc_download['wb'], lc_download['stats']
    fit = _records(wb['Fit_parameters'])
    summary = {r['Group']: r for r in _records(wb['Group_summary'])}
    assert list(summary) == list(stats)                    # same groups, same order
    checked = 0
    for g, row in summary.items():
        for label, (key, unit) in GROUP_PARAMS.items():
            scr = stats[g]['params'][key]
            col = label + unit
            vals = [r[col] for r in fit if r['Group'] == g and isinstance(r[col], (int, float))
                    and math.isfinite(r[col])]
            # export == screen
            assert row[f'{label} n'] == scr['n']
            assert row[f'{label} mean{unit}'] == pytest.approx(scr['mean'], rel=1e-9, abs=1e-12)
            assert row[f'{label} SD{unit}'] == pytest.approx(scr['sd'], rel=1e-9, abs=1e-12)
            # == independent recomputation (sample SD, n−1)
            assert row[f'{label} mean{unit}'] == pytest.approx(statistics.mean(vals), rel=1e-12)
            assert row[f'{label} SD{unit}'] == pytest.approx(statistics.stdev(vals), rel=1e-12)
            checked += 1
    assert checked == len(summary) * len(GROUP_PARAMS)
    # the group α chart on screen shows the same mean ± SD
    for d in lc_download['alphaChart']:
        assert summary[d['label']]['α mean'] == pytest.approx(d['y'], rel=1e-9)
        assert summary[d['label']]['α SD'] == pytest.approx(d['sd'], rel=1e-9, abs=1e-12)


def test_group_etr_equals_screen_and_statistics(lc_download):
    wb, stats = lc_download['wb'], lc_download['stats']
    steps = _records(wb['Steps_long'])
    rows = _records(wb['Group_ETR'])
    assert len(rows) == len(lc_download['data']['light_intensities'])
    for j, row in enumerate(rows):
        for g in stats:
            mean, sd = row[f'{g} mean {ETR_UNIT}'], row[f'{g} SD {ETR_UNIT}']
            assert mean == pytest.approx(stats[g]['etr']['means'][j], rel=1e-9, abs=1e-12)
            assert sd == pytest.approx(stats[g]['etr']['sds'][j], rel=1e-9, abs=1e-12)
            vals = [r['rETR ' + ETR_UNIT] for r in steps if r['Group'] == g and r['Step'] == j + 1]
            assert mean == pytest.approx(statistics.mean(vals), rel=1e-12)
            assert sd == pytest.approx(statistics.stdev(vals), rel=1e-12)


def test_native_charts_and_images(lc_download):
    z = zipfile.ZipFile(io.BytesIO(lc_download['raw']))
    charts = [n for n in z.namelist() if re.fullmatch(r'xl/charts/chart\d+\.xml', n)]
    assert len(charts) == 2
    assert any('errBars' in z.read(c).decode('utf-8') for c in charts)
    assert len(lc_download['wb']['Chart_images']._images) >= 5
