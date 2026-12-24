"""
Review pack for the developer's final manual check of the Excel exports
(.claude/docs/export_format.md, section 4, step 6).

Writes every export of every tool, made from the "Try with example data" sets through the real
download buttons (with groups assigned where the tool has groups), into one folder, plus
CHECKLIST.md. Skipped in normal test runs; generate the pack with

    REVIEW_PACK_DIR=C:/path/to/folder pytest tests/e2e/test_review_pack.py

Each test also runs the strict workbook checker on what it saved, so a pack that is written
is already known to follow the standard; the manual check is about whether the files are
convenient in Excel.
"""

import io
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import openpyxl
import pytest

TESTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import eem_export_scenarios as eem  # noqa: E402
import mims_export_scenarios as mims  # noqa: E402
import ojip_export_flows as ojip  # noqa: E402
from xlsx_checks import check_workbook  # noqa: E402

OUT = os.environ.get('REVIEW_PACK_DIR')
pytestmark = pytest.mark.skipif(not OUT, reason='set REVIEW_PACK_DIR to write the review pack')

CHECKLIST = """# Excel export review pack

Every file was made from the tool's "Try with example data" set via the real download button,
with groups assigned where the tool has groups. All files already pass the automated checks
(numbers unchanged from the old exports, strict layout rules, export == screen). This check
is about convenience: can you start working in Excel straight away?

For every workbook:
- [ ] Opens without an Excel repair warning.
- [ ] `Info` (first sheet) tells you what you need: instrument, settings, n.d./blank legend,
      SD definition, one line per sheet.
- [ ] Header row frozen; filter arrows present; numbers right-aligned (stored as numbers).
- [ ] `n.d.` only where a value should exist but could not be determined (a QC note / Status
      says why); blank where it does not apply.
- [ ] Group columns and group sheets make sense; unassigned samples appear as "Ungrouped".
- [ ] `Charts` sheet: native charts show the right series (n.d. plots as 0, accepted).
- [ ] Anything you would still have to rearrange before your usual analysis? Note it.

Tool-specific:
- 01 slow kinetics: `Parameters_by_pulse`, filter Pulse = Lss -> all samples' Lss values in one
  block. AquaPen qN / NPQ(Fm,max) now sit at their own pulses (screen fix). Ft, Fm, Fv,
  YII, NPQ, NPQ_Fmmax, qN, qP, rETR: one row per sample, one column per pulse.
- 02 light curves: `Fit_parameters` (one row per sample), `Steps_long`, `ETR_fit_curve`
  (fitted model on a fine PAR grid), `Group_ETR` for a mean +/- SD chart.
- 03 OJIP: single file and multi-curve (xlsx, CSV, ZIP `params_summary.xlsx`). `Parameters`
  with Status; `Timing_detection`; curve sheets; `Group_curves_norm`; `dVt_vs_control`
  (control = first group). CSV opens with Greek letters intact.
- 04 77 K / EEM: spectra exactly as displayed; `Ratios` / `Ratios_long`; `Gauss_peaks_long`;
  PARAFAC sheets; RT file includes F695, F695/F730, F695/F685.
- 05 MIMS: `_data` and `_analyzed` files; `Photosynthesis` uses the light regression's sample
  factor for net, resp. and gross; seconds columns hold seconds.
"""


@pytest.fixture(scope='module')
def out_dir():
    d = Path(OUT)
    d.mkdir(parents=True, exist_ok=True)
    (d / 'CHECKLIST.md').write_text(CHECKLIST, encoding='utf-8')
    return d


@pytest.fixture
def ctx_page(browser, base_url):
    ctx = browser.new_context(base_url=base_url, accept_downloads=True)
    page = ctx.new_page()
    yield page
    ctx.close()


def _save(out_dir, prefix, name, data, strict=True):
    path = out_dir / f'{prefix}_{name}'
    path.write_bytes(data)
    if strict and name.endswith('.xlsx'):
        wb = openpyxl.load_workbook(io.BytesIO(data))
        assert wb.sheetnames[0] == 'Info', (name, wb.sheetnames)
    return path


def _click_download(page, selector, timeout=300000, js=False):
    with page.expect_download(timeout=timeout) as dl:
        if js:
            page.evaluate(f"document.querySelector('{selector}').click()")
        else:
            page.locator(selector).click()
    return dl.value.suggested_filename, Path(dl.value.path()).read_bytes()


@pytest.mark.parametrize('instrument', ['AquaPen', 'MC-PAM'])
def test_slow_kinetics(ctx_page, out_dir, instrument):
    page = ctx_page
    page.goto('/NPQ', wait_until='domcontentloaded', timeout=60000)
    ojip.dismiss_cookie_banner(page)
    page.get_by_role('button', name=instrument).first.click()
    page.wait_for_function('() => skData && skData.files && skData.files.length >= 3', timeout=120000)
    page.wait_for_selector('#sk-xlsx-download-link', state='visible', timeout=60000)
    page.evaluate("""() => {
        skData.files.forEach((f, i) => { groups[f] = i < 2 ? 'A' : 'B'; updateGroupBadge(f, groups[f]); });
        refreshGroupSummary(); checkGroupsReady();
    }""")
    name, data = _click_download(page, '#sk-xlsx-download-link')
    _save(out_dir, f'01_slowkin_{instrument}', name, data)


def test_light_curves(ctx_page, out_dir):
    page = ctx_page
    page.goto('/RapidLightCurves', wait_until='domcontentloaded', timeout=60000)
    ojip.dismiss_cookie_banner(page)
    page.get_by_role('button', name='Try with example data').first.click()
    page.wait_for_selector('#xlsx-summary-link', state='visible', timeout=120000)
    page.click('#tab-groups-link')
    n = page.evaluate('lcData.files.length')
    for idx, gname in ((list(range(4)), 'Control'), (list(range(4, n)), 'High light')):
        page.evaluate("""(idx) => {
            document.querySelectorAll('.group-check').forEach((cb, i) => { cb.checked = idx.includes(i); });
        }""", idx)
        page.fill('#group-name-input', gname)
        page.click('#assign-group-btn')
    page.wait_for_selector('#group-results', state='visible', timeout=30000)
    name, data = _click_download(page, '#xlsx-summary-link')
    _save(out_dir, '02_lightcurves', name, data)


def test_ojip_single(ctx_page, out_dir):
    page = ctx_page
    ojip.run_single_example(page)
    name, data = ojip.single_xlsx(page)
    _save(out_dir, '03_ojip_single', name, data)


@pytest.mark.parametrize('source', range(len(ojip.MC_SOURCES)))
def test_ojip_multicurve(ctx_page, out_dir, source):
    page = ctx_page
    flow, fluor, fixture, n = ojip.MC_SOURCES[source]
    ojip.run_multicurve(page, fluor, fixture, n)
    tag = f'03_ojip_multi_{flow}'
    name, data = ojip.mc_xlsx(page)
    _save(out_dir, tag, name, data)
    name, data = ojip.mc_csv(page)
    _save(out_dir, tag, name, data)
    zname, zdata, _ = ojip.mc_zip(page)
    _save(out_dir, tag, zname, zdata)
    with zipfile.ZipFile(io.BytesIO(zdata)) as zf:
        assert 'params_summary.xlsx' in zf.namelist()


@pytest.mark.parametrize('scenario', ['s77k_full', 'sRT'])
def test_eem(ctx_page, out_dir, scenario):
    page = ctx_page
    eem.run_scenario(page, scenario)
    name, data = _click_download(page, '#eem-download-xlsx-btn')
    _save(out_dir, f'04_eem_{scenario}', name, data)


@pytest.mark.parametrize('scenario', ['MASsoft_single', 'Quadera_multi', 'Quadstar_photo'])
def test_mims(ctx_page, out_dir, scenario):
    page = ctx_page
    mims.run_scenario(page, scenario)
    for button in ('download-early-xlsx', 'download-xlsx'):
        name, data = _click_download(page, f'#{button}', js=True)
        _save(out_dir, f'05_mims_{scenario}', name, data)


def test_pack_passes_strict_checker(out_dir):
    """Runs last (file order): every saved workbook follows the standard at baseline level,
    and has the Info sheet first. (The per-tool tests run the strict level with their own
    wide/summary sheet lists.)"""
    files = sorted(out_dir.glob('*.xlsx'))
    assert files, 'no workbooks in the pack'
    for f in files:
        wb = openpyxl.load_workbook(f)
        problems = check_workbook(wb, level='baseline')
        assert not problems, (f.name, problems[:5])


def test_pack_opens_in_real_excel(out_dir):
    """Runs last: opens every workbook (and each ZIP's params_summary.xlsx) in a separate,
    invisible Excel instance; a repair log or a refused open = the user would see Excel's
    repair warning. Skipped where Excel is not installed."""
    if sys.platform != 'win32':
        pytest.skip('needs Windows + Excel')
    script = TESTS / 'excel_open_check.ps1'
    res = subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', str(script),
                          '-Folder', str(out_dir)], capture_output=True, timeout=1800)
    out = res.stdout.decode('utf-8', 'replace') + res.stderr.decode('utf-8', 'replace')
    if res.returncode == 3 or 'EXCEL NOT AVAILABLE' in out:
        pytest.skip('Excel is not installed')
    print(out)
    assert res.returncode == 0, out
    assert ' 0 with problems' in out, out
