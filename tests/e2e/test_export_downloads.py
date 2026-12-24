"""
E2E: the real "Download .xlsx" buttons of Light Curves and OJIP (single-file mode).

Since the privacy fix (2026-12-23) the server returns the workbook inline (base64 in
JSON) and the browser saves it from a Blob. These tests click the actual buttons after
"Try with example data" and check that a valid workbook is downloaded and that the
browser never fetches anything from /static/uploads/.
"""

import io
from pathlib import Path

import openpyxl
import pytest

pytestmark = pytest.mark.infrastructure


def _download_after_example(page, url, ready_selector, link_selector):
    upload_hits = []
    page.on('request', lambda r: upload_hits.append(r.url) if '/static/uploads/' in r.url else None)
    page.goto(url, wait_until='domcontentloaded', timeout=60000)
    page.get_by_role('button', name='Try with example data').first.click()
    page.wait_for_selector(ready_selector, state='visible', timeout=120000)
    with page.expect_download(timeout=180000) as dl:
        page.locator(link_selector).click()
    path = dl.value.path()
    wb = openpyxl.load_workbook(io.BytesIO(Path(path).read_bytes()))
    return dl.value.suggested_filename, wb, upload_hits


@pytest.mark.lightcurves
def test_light_curves_xlsx_button_downloads_inline_workbook(page):
    name, wb, hits = _download_after_example(
        page, '/light_curves_analysis', '#xlsx-summary-link', '#xlsx-summary-link')
    assert name.endswith('.xlsx')
    # shared-builder layout (Phase 2): Parameters → Fit_parameters
    assert 'Fit_parameters' in wb.sheetnames and 'ETR_measured' in wb.sheetnames
    assert wb['Fit_parameters'].max_row >= 2
    assert hits == []


@pytest.mark.ojip
def test_ojip_xlsx_button_downloads_inline_workbook(page):
    name, wb, hits = _download_after_example(
        page, '/OJIP', '#xlsx-download-link', '#xlsx-download-link')
    assert name.endswith('.xlsx')
    assert 'Parameters' in wb.sheetnames and 'OJIP_raw' in wb.sheetnames
    assert wb['Parameters'].max_row >= 2
    assert hits == []


def test_sigma_xlsx_button_downloads_named_inline_workbook(page):
    """SigmaII (2026-12-24): the download was named '<random hex>_sigma_summary.xlsx' and
    fetched from /static/uploads/. Now: inline workbook, sigma_<first file>_<date>.xlsx."""
    import re
    name, wb, hits = _download_after_example(
        page, '/sigma_analysis', '#sigma-xlsx-download-link', '#sigma-xlsx-download-link')
    assert re.fullmatch(r'sigma_SigmaII_[\w.-]+_\d{4}-\d{2}-\d{2}_\d{4}\.xlsx', name), name
    assert 'Sigma(II) Summary' in wb.sheetnames and wb['Sigma(II) Summary'].max_row >= 2
    assert hits == []
