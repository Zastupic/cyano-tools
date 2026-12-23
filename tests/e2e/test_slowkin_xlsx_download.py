"""
E2E: slow-kinetics Excel export through the real UI (export redesign, Phase 2).

For each "Try with example data" instrument (AquaPen, MC-PAM): load the example, assign
groups in the page, click the real "Download .xlsx" button and check the file with the
strict workbook checker, against the page's data (skData) and against the group
statistics the page shows (calcGroupDerivedStats / calcGroupSummaryStats).

Bug (found while migrating): for AquaPen the screen plotted qN and NPQ(Fm,max) against
param_time_npq (8 pulses) although both have one value per pulse (9, incl. the
dark-adapted pulse), so every value was drawn one pulse late and the last one dropped.
"""

import io
import math
import sys
from pathlib import Path

import openpyxl
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from xlsx_checks import ND, check_workbook  # noqa: E402

pytestmark = pytest.mark.slowkin

WIDE = ['Ft', 'Fm', 'Fv', 'YII', 'NPQ', 'NPQ_Fmmax', 'qN', 'qP', 'rETR',
        'Raw_traces', 'Group_NPQ', 'Group_YII']
SUMMARY = ['Group_by_pulse', 'Group_summary']
PULSE_KEYS = ['ft', 'fm', 'fv', 'qy', 'npq', 'npq_fmmax', 'qn', 'qp', 'etr']
PULSE_HEADERS = {'ft': 'Ft (a.u.)', 'fm': 'Fm′ (a.u.)', 'fv': 'Fv′ (a.u.)', 'qy': 'Y(II)',
                 'npq': 'NPQ', 'npq_fmmax': 'NPQ(Fm,max)', 'qn': 'qN', 'qp': 'qP', 'etr': 'rETR'}
SUMMARY_HEADERS = {'fv_fm': 'Fv/Fm', 'rfd': 'Rfd', 'npq_max': 'NPQ max',
                   'actinic_intensity': 'Actinic (µmol m⁻² s⁻¹)'}


def _load_example(page, instrument):
    page.goto('/NPQ', wait_until='domcontentloaded', timeout=60000)
    page.get_by_role('button', name=instrument).first.click()
    page.wait_for_function('() => skData && skData.files && skData.files.length >= 3', timeout=120000)
    page.wait_for_selector('#sk-xlsx-download-link', state='visible', timeout=60000)


def _assign_groups(page):
    page.evaluate("""() => {
        skData.files.forEach((f, i) => { groups[f] = i < 2 ? 'A' : 'B'; updateGroupBadge(f, groups[f]); });
        refreshGroupSummary(); checkGroupsReady();
    }""")


def _rows(ws):
    hdr = [c.value for c in ws[1]]
    return hdr, [dict(zip(hdr, r)) for r in ws.iter_rows(min_row=2, values_only=True)]


def _close(a, b):
    return a == pytest.approx(b, rel=1e-9, abs=1e-12)


def test_aquapen_qn_and_npq_fmmax_are_drawn_at_their_own_pulses(page):
    _load_example(page, 'AquaPen')
    res = page.evaluate("""() => ({
        param_time: skData.param_time,
        qn:   calcGroupDerivedStats('qn').t,
        fmax: calcGroupDerivedStats('npq_fmmax').t,
        npq:  calcGroupDerivedStats('npq').t,
        n_qn: skData.params[skData.files[0]].qn.length,
        n_npq: skData.params[skData.files[0]].npq.length,
    })""")
    assert res['n_qn'] == len(res['param_time'])
    assert res['qn'] == res['param_time']
    assert res['fmax'] == res['param_time']
    assert len(res['npq']) == res['n_npq'] == len(res['param_time']) - 1


@pytest.mark.parametrize('instrument', ['AquaPen', 'MC-PAM'])
def test_download_is_strict_and_matches_screen(page, instrument):
    _load_example(page, instrument)
    _assign_groups(page)
    screen = page.evaluate("""() => {
        const out = {files: skData.files, params: skData.params, summary: skData.summary,
                     groups: groups, derived: {}, summaryStats: calcGroupSummaryStats()};
        ['ft','fm','fv','qy','npq','npq_fmmax','qn','qp','etr'].forEach(m => {
            out.derived[m] = calcGroupDerivedStats(m);
        });
        return out;
    }""")
    hits = []
    page.on('request', lambda r: hits.append(r.url) if '/static/uploads/' in r.url else None)
    with page.expect_download(timeout=180000) as dl:
        page.locator('#sk-xlsx-download-link').click()
    name = dl.value.suggested_filename
    wb = openpyxl.load_workbook(io.BytesIO(Path(dl.value.path()).read_bytes()))

    # file name and no stored files
    assert name.startswith('slowkin_') and name.endswith('.xlsx'), name
    assert hits == []

    # 1. strict checker
    assert 'Raw_traces' in wb.sheetnames or instrument == 'MC-PAM'
    problems = check_workbook(wb, 'strict', wide_sheets=WIDE, summary_sheets=SUMMARY)
    assert problems == [], '\n'.join(problems)
    assert 'Chart_images' in wb.sheetnames            # pictures of the app charts are kept
    assert wb['Charts']._charts                        # native charts

    # 2. Parameters_by_pulse == page data (skData)
    _, prow = _rows(wb['Parameters_by_pulse'])
    by = {(r['Sample'], r['Time (s)']): r for r in prow}
    checked = 0
    for m in PULSE_KEYS:
        t = screen['derived'][m]['t']
        for f in screen['files']:
            arr = screen['params'][f][m]
            for j, v in enumerate(arr):
                row = by.get((f, t[j]))
                if row is None:                        # omitted pulse: no value in any file
                    assert all(screen['params'][g][m][j] is None for g in screen['files'])
                    continue
                assert row['Group'] == screen['groups'][f]
                if v is None:
                    assert row[PULSE_HEADERS[m]] == ND
                else:
                    assert _close(row[PULSE_HEADERS[m]], v), (m, f, j)
                checked += 1
    assert checked > 50

    # 3. export group statistics == screen group statistics (mean and SD per pulse)
    _, grows = _rows(wb['Group_by_pulse'])
    gby = {(r['Group'], r['Time (s)']): r for r in grows}
    checked = 0
    for m in PULSE_KEYS:
        d = screen['derived'][m]
        for g, st in d['stats'].items():
            for j, mu in enumerate(st['means']):
                if mu is None:
                    continue
                row = gby[(g, d['t'][j])]
                label = PULSE_HEADERS[m].replace(' (a.u.)', '')
                unit = ' (a.u.)' if '(a.u.)' in PULSE_HEADERS[m] else ''
                assert _close(row[f'{label} mean{unit}'], mu), (m, g, j)
                assert _close(row[f'{label} SD{unit}'], st['sds'][j]), (m, g, j)
                checked += 1
    assert checked > 50

    _, srows = _rows(wb['Group_summary'])
    sby = {r['Group']: r for r in srows}
    for g, st in screen['summaryStats'].items():
        for k, s in st['params'].items():
            label = SUMMARY_HEADERS[k]
            base, unit = (label.split(' (', 1) + [''])[:2]
            unit = f' ({unit}' if unit else ''
            assert sby[g][f'{base} n'] == s['n']
            assert _close(sby[g][f'{base} mean{unit}'], s['mean'])
            assert _close(sby[g][f'{base} SD{unit}'], s['sd'])

    # Results == skData.summary
    _, rrows = _rows(wb['Results'])
    assert [r['Sample'] for r in rrows] == sorted(screen['files'], key=lambda f: screen['groups'][f])
    for r in rrows:
        for k, h in SUMMARY_HEADERS.items():
            v = screen['summary'][r['Sample']][k]
            assert (r[h] == ND) if v is None else _close(r[h], v)
    assert not any(isinstance(v, float) and math.isnan(v) for r in prow for v in r.values())
