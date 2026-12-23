"""
E2E test for the shared browser export helper (website/static/js_export_common.js)
and the shared builder endpoint POST /api/export_xlsx (Phase 1 of
.claude/docs/export_format.md).

The helper is not on any tool page yet (Phase 2 migrates the tools), so it is injected
into a page here; the page's CSP must still allow it and the fetch.
"""

import io
import os
import re
import sys
from pathlib import Path

import openpyxl
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from xlsx_checks import ND, check_workbook  # noqa: E402

pytestmark = pytest.mark.infrastructure

SPEC = """
() => CyanoExport.download({
  tool: 'demo tool', dataset: 'run 1.txt',
  info: [['Instrument', 'AquaPen'], ['Bad value', NaN]],
  sheets: [
    { name: 'Results', description: 'One row per sample',
      columns: ['Group', 'Sample', {key: 'fvfm', label: 'Fv/Fm', fmt: '0.000'},
                {key: 'npq', label: 'NPQ'}],
      rows: [ {Group: 'WT', Sample: 's1', fvfm: 0.71, npq: 1.2},
              {Group: 'WT', Sample: 's2', fvfm: NaN, npq: undefined},
              {Group: 'mut', Sample: 's3', fvfm: 0.65, npq: Infinity} ] },
    { name: 'Group_summary', kind: 'group_stats', source: 'Results', group: 'Group',
      params: ['fvfm'], stats: ['n', 'mean', 'sd'] }
  ]
})
"""


def test_helper_downloads_builder_workbook(page):
    page.goto('/light_curves_analysis', wait_until='domcontentloaded', timeout=60000)
    page.add_script_tag(url='/static/js_export_common.js')
    page.wait_for_function("typeof CyanoExport === 'object'")
    requests = []
    page.on('request', lambda r: requests.append(r.url))
    with page.expect_download(timeout=60000) as dl:
        fname = page.evaluate(SPEC)
    assert re.fullmatch(r'demo_tool_run_1_\d{4}-\d{2}-\d{2}_\d{4}\.xlsx', fname), fname
    assert dl.value.suggested_filename == fname
    assert any(u.endswith('/api/export_xlsx') for u in requests)
    assert not any('/static/uploads/' in u for u in requests)

    wb = openpyxl.load_workbook(io.BytesIO(Path(dl.value.path()).read_bytes()))
    problems = check_workbook(wb, level='strict', summary_sheets=('Group_summary',))
    assert not problems, '\n'.join(problems)

    rows = list(wb['Results'].iter_rows(min_row=2, values_only=True))
    assert rows[0] == ('WT', 's1', 0.71, 1.2)
    assert rows[1] == ('WT', 's2', ND, None)          # NaN → n.d., undefined → blank
    assert rows[2] == ('mut', 's3', 0.65, ND)         # Infinity → n.d.
    info = {r[0]: r[1] for r in wb['Info'].iter_rows(values_only=True)}
    assert info['Bad value'] == ND
    assert re.fullmatch(r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}', info['Exported'])
    g = {r[0]: r for r in wb['Group_summary'].iter_rows(min_row=2, values_only=True)}
    assert g['WT'][1:] == (1, 0.71, 0)                # s2 is n.d. → n = 1
    assert g['mut'][1:] == (1, 0.65, 0)


def test_helper_reports_server_errors(page):
    page.goto('/light_curves_analysis', wait_until='domcontentloaded', timeout=60000)
    page.add_script_tag(url='/static/js_export_common.js')
    msg = page.evaluate("""() => CyanoExport.download({sheets: [{name: 'x', kind: 'pivot'}]})
                               .then(() => 'no error', e => e.message)""")
    assert 'unknown kind' in msg


def test_build_returns_blob_without_saving(page):
    page.goto('/light_curves_analysis', wait_until='domcontentloaded', timeout=60000)
    page.add_script_tag(url='/static/js_export_common.js')
    downloads = []
    page.on('download', lambda d: downloads.append(d))
    res = page.evaluate("""() => CyanoExport.build({tool: 'zip', dataset: 'x',
        sheets: [{name: 'Results', columns: ['Group', 'Sample'], rows: [['A', 's1']]}]})
        .then(r => r.blob.arrayBuffer().then(b => ({size: b.byteLength, name: r.filename,
                     magic: Array.from(new Uint8Array(b.slice(0, 2)))})))""")
    assert res['size'] > 1000 and res['magic'] == [0x50, 0x4B]      # 'PK' = xlsx zip
    assert res['name'].startswith('zip_x_') and res['name'].endswith('.xlsx')
    page.wait_for_timeout(500)
    assert downloads == []
