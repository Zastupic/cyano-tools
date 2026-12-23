"""
Pin the numbers of the OJIP exports (run once, BEFORE the export redesign changed them).

    OJIP_PIN_BASELINE=1 E2E_PORT=5103 pytest tests/e2e/pin_ojip_export_baseline.py -p no:cacheprovider

Writes tests/golden/ojip_export_baseline.json: for every export path (single-file xlsx,
multi-curve xlsx / CSV / ZIP member, for each multi-curve source) the unique numbers of
each sheet. tests/e2e/test_ojip_export.py checks that they all still appear in the new
workbooks. Not collected by a normal test run (file name does not start with test_).
"""

import json
import os
from pathlib import Path

import pytest

import ojip_export_flows as F

pytestmark = pytest.mark.ojip

GOLDEN = Path(__file__).resolve().parent.parent / 'golden' / 'ojip_export_baseline.json'
# Sheets whose numbers were rounded to 6 decimals by the old server export.
ROUNDED6 = {'Group_Statistics', 'Group_Samples'}


def _sheets(numbers):
    return {name: {'tol': 'round6' if name in ROUNDED6 else 'exact', 'values': vals}
            for name, vals in numbers.items() if vals}


def test_pin_baseline(page):
    # The pins were taken from the pre-redesign code (commit 41e5546); re-pinning from
    # newer code would silently accept whatever it exports now.
    assert os.environ.get('OJIP_PIN_BASELINE') == '1', 'set OJIP_PIN_BASELINE=1 to overwrite the pins'
    out = {}
    F.run_single_example(page)
    _, data = F.single_xlsx(page)
    out['single_xlsx'] = _sheets(F.xlsx_numbers(data))
    for flow, fluor, fixture, n in F.MC_SOURCES:
        F.run_multicurve(page, fluor, fixture, n)
        _, data = F.mc_xlsx(page)
        out[f'{flow}_xlsx'] = _sheets(F.xlsx_numbers(data))
        _, data = F.mc_csv(page)
        out[f'{flow}_csv'] = {'CSV': {'tol': 'exact', 'values': F.csv_numbers(data)}}
        _, _, member = F.mc_zip(page)
        out[f'{flow}_zip'] = _sheets(F.xlsx_numbers(member))
    GOLDEN.parent.mkdir(exist_ok=True)
    GOLDEN.write_text(json.dumps(out, indent=0), encoding='utf-8')
    assert all(out.values())
