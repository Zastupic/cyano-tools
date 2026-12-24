"""
E2E: OJIP multi-curve "CSV" export (export audit, 2026-12-23).

Bugs:
* no UTF-8 BOM → Excel shows φP₀, ψE₀, M₀ … as mojibake;
* names were wrapped in quotes without escaping embedded quotes;
* error rows wrote the unquoted message into the first parameter (Fv/Fm) column, so a
  comma in the message shifted columns and text landed in a numeric column.

Contract after the fix: BOM, every row has exactly as many fields as the header, and
the outcome of each curve is in a final 'status' column ('OK' or 'ERROR: …') while
parameter columns stay numeric/blank.

Export redesign (Phase 2): the CSV has exactly the columns of the xlsx Parameters sheet
(Group | Sample | File | # | … | Status), and a failed curve's parameters are 'n.d.'
(should exist but could not be determined) instead of blank.
"""

import csv
import io
from pathlib import Path

import pytest

from conftest import FIXTURES

pytestmark = pytest.mark.ojip


def _run_multicurve(page, fixture, n):
    page.select_option('#fluorometer', 'Aquapen')
    page.locator('#ojip-files').set_input_files(str(FIXTURES / fixture))
    page.locator('#analyze-btn').click()
    page.wait_for_selector('#mc-selection-modal', state='visible', timeout=60000)
    page.evaluate("""(n) => {
        document.querySelectorAll('.mc-curve-cb').forEach((cb, i) => { cb.checked = i < n; });
        MC._updateSelCount();
    }""", n)
    page.locator('#mc-analyze-btn').click()
    # count real entries: Array.prototype.every() skips holes of a pre-sized array
    page.wait_for_function(
        '(n) => Array.isArray(paramMatrix) && paramMatrix.filter(Boolean).length === n',
        arg=n, timeout=120000)


def test_mc_csv_bom_quoting_and_status_column(ojip_page):
    page = ojip_page
    _run_multicurve(page, 'aquapen_example_multi_OJIP.txt', n=3)
    # add a curve whose name needs escaping and a failed curve with a comma in its message
    page.evaluate("""() => {
        paramMatrix[0].name = 'leaf "A", tray 1';
        paramMatrix.push({ slot: paramMatrix.length, name: 'bad, curve', error: 'fit failed, retry' });
    }""")
    with page.expect_download(timeout=60000) as dl:
        page.evaluate('MC.downloadParamsCSV()')
    raw = Path(dl.value.path()).read_bytes()

    assert raw.startswith(b'\xef\xbb\xbf'), 'missing UTF-8 BOM'
    rows = list(csv.reader(io.StringIO(raw.decode('utf-8-sig'))))
    header, data = rows[0], rows[1:]
    assert header[-1] == 'Status'
    assert all(len(r) == len(header) for r in data), [len(r) for r in data]
    assert 'φP₀' in ' '.join(header) or 'Fv/Fm' in ' '.join(header)

    by_name = {r[1]: r for r in data}
    assert 'leaf "A", tray 1' in by_name
    assert by_name['leaf "A", tray 1'][-1] == 'OK'
    bad = by_name['bad, curve']
    assert bad[-1] == 'ERROR: fit failed, retry'
    first_param = header.index('Fv/Fm (φP₀)')
    assert all(v == 'n.d.' for v in bad[first_param:-1]), \
        'parameter columns of a failed curve must be n.d. (never the error text)'
    for r in data:
        if r[-1] == 'OK':
            float(r[first_param])   # first parameter column is numeric
