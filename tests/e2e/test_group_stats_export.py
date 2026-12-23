"""
E2E: group statistics in exported workbooks (export audit, 2026-12-23).

Bugs:
* Light curves 'Group_Statistics' listed the SE parameters (SE α, SE β, SE ETRmPot) as
  rows, but group stats were only computed for the fit parameters, so those rows were
  always empty.
* Group SD was the population SD (÷n) in light curves, slow kinetics and OJIP
  (single-file mode). The standard is the sample SD (÷(n−1)) = Excel STDEV.S, and the
  OJIP multi-curve views already used it.

The tests assign groups in the browser, click the real "Download .xlsx" button and
recompute every SD independently from the per-sample sheet with statistics.stdev.
"""

import io
import math
import statistics
from pathlib import Path

import openpyxl
import pytest

pytestmark = pytest.mark.infrastructure


def _download(page, link_selector):
    with page.expect_download(timeout=180000) as dl:
        page.locator(link_selector).click()
    return openpyxl.load_workbook(io.BytesIO(Path(dl.value.path()).read_bytes()))


def _assert_group_stats_match_samples(wb, stats_sheet, samples_sheet):
    st = wb[stats_sheet]
    hdr = [c.value for c in st[1]]
    groups = [h[:-len(' mean')] for h in hdr if h and h.endswith(' mean')]
    assert len(groups) >= 2, hdr

    sp = wb[samples_sheet]
    sp_hdr = [c.value for c in sp[1]]
    sample_rows = [dict(zip(sp_hdr, r)) for r in sp.iter_rows(min_row=2, values_only=True)]

    checked = 0
    for row in st.iter_rows(min_row=2, values_only=True):
        param = row[0]
        cells = dict(zip(hdr, row))
        # no fully empty statistic rows
        assert any(cells[f'{g} mean'] is not None for g in groups), f'empty row: {param}'
        for g in groups:
            vals = [r[param] for r in sample_rows
                    if r['Group'] == g and isinstance(r.get(param), (int, float))
                    and math.isfinite(r[param])]
            if len(vals) < 2 or cells[f'{g} SD'] is None:
                continue
            assert cells[f'{g} N'] == len(vals)
            assert cells[f'{g} SD'] == pytest.approx(statistics.stdev(vals), rel=1e-4, abs=1e-6), \
                f'{param} / {g}: SD is not the sample SD (n-1)'
            checked += 1
    assert checked > 0


def _assert_group_summary_matches_parameters(wb):
    """Builder layout (OJIP since the export redesign): one Group_summary row per group
    with '<param> n / mean / SD' columns; per-sample values in the Parameters sheet."""
    st = wb['Group_summary']
    hdr = [c.value for c in st[1]]
    params = [h[:-len(' SD')] for h in hdr if h and h.endswith(' SD')]
    sp = wb['Parameters']
    sp_hdr = [c.value for c in sp[1]]
    sample_rows = [dict(zip(sp_hdr, r)) for r in sp.iter_rows(min_row=2, values_only=True)]

    rows = [dict(zip(hdr, r)) for r in st.iter_rows(min_row=2, values_only=True)]
    assert len(rows) >= 2, [r['Group'] for r in rows]
    checked = 0
    for cells in rows:
        g = cells['Group']
        # no fully empty statistic rows
        assert any(isinstance(cells[f'{p} mean'], (int, float)) for p in params), f'empty row: {g}'
        for p in params:
            vals = [r[p] for r in sample_rows
                    if r['Group'] == g and isinstance(r.get(p), (int, float))
                    and math.isfinite(r[p])]
            assert cells[f'{p} n'] == len(vals)
            if len(vals) < 2:
                continue
            assert cells[f'{p} SD'] == pytest.approx(statistics.stdev(vals), rel=1e-4, abs=1e-6), \
                f'{p} / {g}: SD is not the sample SD (n-1)'
            checked += 1
    assert checked > 0


@pytest.mark.lightcurves
def test_light_curves_group_statistics_rows_and_sample_sd(page):
    page.goto('/light_curves_analysis', wait_until='domcontentloaded', timeout=60000)
    page.get_by_role('button', name='Try with example data').first.click()
    page.wait_for_selector('#xlsx-summary-link', state='visible', timeout=120000)
    page.evaluate("""() => {
        lcData.files.forEach((f, i) => { groups[f] = i < 4 ? 'A' : 'B'; });
    }""")
    wb = _download(page, '#xlsx-summary-link')
    # Shared-builder layout (Phase 2): Group_Statistics → Group_summary (one row per group,
    # '<param> n | mean | SD | …' columns), Group_Samples → Fit_parameters.
    _assert_group_summary_matches_samples(wb, 'Group_summary', 'Fit_parameters')


def _assert_group_summary_matches_samples(wb, summary_sheet, samples_sheet):
    """Builder layout 'columns': no empty statistic columns, n and SD (n−1) recomputed."""
    st = wb[summary_sheet]
    hdr = [c.value for c in st[1]]
    summary = [dict(zip(hdr, r)) for r in st.iter_rows(min_row=2, values_only=True)]
    assert len(summary) >= 2, summary
    sp = wb[samples_sheet]
    sp_hdr = [c.value for c in sp[1]]
    sample_rows = [dict(zip(sp_hdr, r)) for r in sp.iter_rows(min_row=2, values_only=True)]

    params = [h[:-len(' n')] for h in hdr if h and h.endswith(' n')]
    assert params, hdr
    checked = 0
    for param in params:
        mean_col = next(h for h in hdr if h.startswith(f'{param} mean'))
        sd_col = next(h for h in hdr if h.startswith(f'{param} SD'))
        src_col = next(h for h in sp_hdr if h == param or (h or '').startswith(param + ' ('))
        # no fully empty statistic columns
        assert any(isinstance(r[mean_col], (int, float)) for r in summary), f'empty: {param}'
        for r in summary:
            vals = [s[src_col] for s in sample_rows
                    if s['Group'] == r['Group'] and isinstance(s.get(src_col), (int, float))
                    and math.isfinite(s[src_col])]
            assert r[f'{param} n'] == len(vals)
            if len(vals) < 2:
                continue
            assert r[sd_col] == pytest.approx(statistics.stdev(vals), rel=1e-4, abs=1e-6), \
                f'{param} / {r["Group"]}: SD is not the sample SD (n-1)'
            checked += 1
    assert checked > 0


@pytest.mark.ojip
def test_ojip_group_statistics_rows_and_sample_sd(page):
    page.goto('/OJIP', wait_until='domcontentloaded', timeout=60000)
    page.get_by_role('button', name='Try with example data').first.click()
    page.wait_for_selector('#xlsx-download-link', state='visible', timeout=120000)
    page.evaluate("""() => {
        // same path as the UI's assignGroup(): badges, summary, group charts
        ojipData.files.forEach((f, i) => { groups[f] = i < 5 ? 'A' : 'B'; updateGroupBadge(f, groups[f]); });
        refreshGroupSummary(); checkGroupsReady();
    }""")
    wb = _download(page, '#xlsx-download-link')
    # export redesign: Group_Statistics / Group_Samples → Group_summary / Parameters
    _assert_group_summary_matches_parameters(wb)


@pytest.mark.slowkin
def test_slowkin_group_sd_is_sample_sd(page):
    """Slow kinetics has no group sheet yet (Phase 2); its group SDs feed the charts.
    Check the page's own stat functions against statistics.stdev."""
    page.goto('/slow_kin_data_analysis', wait_until='domcontentloaded', timeout=60000)
    page.get_by_role('button', name='MC-PAM').first.click()
    page.wait_for_function('() => skData && skData.files && skData.files.length >= 4', timeout=120000)
    res = page.evaluate("""() => {
        skData.files.forEach((f, i) => { groups[f] = i < 3 ? 'A' : 'B'; });
        const g = skData.files.slice(0, 3);
        return {
            derived: calcGroupDerivedStats('npq').stats.A.sds,
            trace:   calcGroupTraceStats().A.sds,
            summary: calcGroupSummaryStats().A.params,
            npq:     g.map(f => skData.params[f].npq),
            raw:     g.map(f => skData.raw_traces[f]),
            sumvals: g.map(f => skData.summary[f]),
        };
    }""")

    def sd_at(arrs, j):
        vals = [a[j] for a in arrs if a[j] is not None and math.isfinite(a[j])]
        return statistics.stdev(vals) if len(vals) >= 2 else 0

    checked = 0
    for key, arrs in (('derived', res['npq']), ('trace', res['raw'])):
        for j, got in enumerate(res[key]):
            if got is None:
                continue
            assert got == pytest.approx(sd_at(arrs, j), rel=1e-9, abs=1e-12), f'{key}[{j}]'
            checked += 1
    for k, s in res['summary'].items():
        vals = [v[k] for v in res['sumvals'] if isinstance(v.get(k), (int, float))]
        assert s['sd'] == pytest.approx(statistics.stdev(vals), rel=1e-9, abs=1e-12), k
        checked += 1
    assert checked > 10
