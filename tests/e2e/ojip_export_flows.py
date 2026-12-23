"""
Browser flows that produce every OJIP export (shared by the export tests and by the
baseline pinning in test_ojip_export.py).

Each flow drives the real page: "Try with example data" (single-file mode) or a
multi-curve upload, then clicks the real download buttons and returns the bytes.
"""

import io
import zipfile
from pathlib import Path

from conftest import FIXTURES

# (flow id, fluorometer, fixture, curves kept) — the multi-curve sources the tool offers
MC_SOURCES = [
    ('mc_aquapen', 'Aquapen', 'aquapen_example_multi_OJIP.txt', 5),
    ('mc_handypea', 'HandyPEA', 'handypea_example.HAN', 5),
    ('mc_ojipimaging', 'OJIPImaging', 'ojipimaging_example.xlsx', 12),
]


def dismiss_cookie_banner(page):
    banner = page.locator('#cookie-consent-banner')
    if banner.count() and banner.is_visible():
        page.locator('#cookie-got-it-btn').click()


def download(page, action, timeout=180000):
    """Run action() (clicks a button) and return (suggested file name, bytes)."""
    with page.expect_download(timeout=timeout) as dl:
        action()
    return dl.value.suggested_filename, Path(dl.value.path()).read_bytes()


def run_single_example(page, assign_groups=True):
    """'Try with example data' (9 AquaPen files); groups A (first 5) and B (rest)."""
    page.goto('/OJIP', wait_until='domcontentloaded', timeout=60000)
    page.wait_for_selector('#analyze-btn', state='visible', timeout=15000)
    dismiss_cookie_banner(page)
    page.get_by_role('button', name='Try with example data').first.click()
    page.wait_for_selector('#xlsx-download-link', state='visible', timeout=120000)
    if assign_groups:
        page.evaluate("""() => {
            ojipData.files.forEach((f, i) => { groups[f] = i < 5 ? 'A' : 'B'; updateGroupBadge(f, groups[f]); });
            refreshGroupSummary(); checkGroupsReady();
        }""")


def run_multicurve(page, fluorometer, fixture, n, timeout=240000):
    """Upload a multi-curve file, keep the first n curves, run the batch pass."""
    page.goto('/OJIP', wait_until='domcontentloaded', timeout=60000)
    page.wait_for_selector('#analyze-btn', state='visible', timeout=15000)
    dismiss_cookie_banner(page)
    page.select_option('#fluorometer', fluorometer)
    page.locator('#ojip-files').set_input_files(str(FIXTURES / fixture))
    page.locator('#analyze-btn').click()
    page.wait_for_selector('#mc-selection-modal', state='visible', timeout=120000)
    page.evaluate("""(n) => {
        document.querySelectorAll('.mc-curve-cb').forEach((cb, i) => { cb.checked = i < n; });
        MC._updateSelCount();
    }""", n)
    page.locator('#mc-analyze-btn').click()
    page.wait_for_function(
        """(n) => Array.isArray(paramMatrix) && paramMatrix.length === n
                  && paramMatrix.filter(Boolean).length === n""",
        arg=n, timeout=timeout)
    # the overview (time series, groups, export options) is rendered after the batch pass
    page.wait_for_function(
        "() => document.getElementById('results-summary').textContent.includes('analysis complete')",
        timeout=120000)
    page.wait_for_selector('#mc-xlsx-btn', state='visible', timeout=120000)


def single_xlsx(page):
    return download(page, lambda: page.locator('#xlsx-download-link').click())


def mc_xlsx(page):
    return download(page, lambda: page.locator('#mc-xlsx-btn').click())


def mc_csv(page):
    return download(page, lambda: page.locator('#mc-csv-btn').click())


def mc_zip(page):
    """ZIP via the batch-export modal; returns (zip name, zip bytes, params_summary.xlsx bytes)."""
    page.locator('#mc-batch-export-btn').click()
    page.wait_for_selector('#batchExportModal', state='visible', timeout=10000)
    name, data = download(page, lambda: page.locator('#be-start-btn').click())
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        member = zf.read('params_summary.xlsx')
    page.wait_for_selector('#batchExportModal', state='hidden', timeout=15000)
    return name, data, member


# ── number extraction (baseline pins) ────────────────────────────────────────

def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def xlsx_numbers(data):
    """{sheet name: sorted unique numbers} of a workbook (cell values, no formulas)."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    out = {}
    for ws in wb.worksheets:
        vals = {float(v) for row in ws.iter_rows(values_only=True) for v in row if _is_num(v)}
        out[ws.title] = sorted(vals)
    return out


def csv_numbers(data):
    """Sorted unique numbers of a CSV export (every field that parses as a float)."""
    import csv
    vals = set()
    for row in csv.reader(io.StringIO(data.decode('utf-8-sig'))):
        for f in row:
            try:
                x = float(f)
            except ValueError:
                continue
            if x == x and abs(x) != float('inf'):
                vals.add(x)
    return sorted(vals)
