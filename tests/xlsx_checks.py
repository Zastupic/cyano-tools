"""
Shared "Excel-friendliness" checker for every exported workbook.

See .claude/docs/export_format.md. One set of rules is applied to every tool's export:

* level='baseline' — rules the current exports must already satisfy (regression guard
  during the migration).
* level='strict'   — the full export standard; switched on per tool as it migrates
  (Phase 2).

Usage:
    from xlsx_checks import check_workbook
    problems = check_workbook(wb, level='baseline')
    assert not problems, '\n'.join(problems)

From tests/e2e add tests/ to sys.path first (see test_export_downloads.py).
"""

import re

ND = 'n.d.'                                  # "should exist but could not be determined"
_BAD_SHEET_CHARS = re.compile(r'[\[\]:*?/\\]')
_NUMERIC_TEXT = re.compile(r'^\s*[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?\s*$')
ID_COLUMNS = ('Group', 'Sample')


def _is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _sheet_kind(ws):
    """'images' (chart pictures), 'text' (one-column prose such as Methods) or 'table'."""
    if getattr(ws, '_images', None):
        return 'images'
    if ws.max_column <= 1:
        return 'text'
    return 'table'


def _header(ws):
    return [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]


def _columns(ws):
    """Data columns (below the header) as lists of values."""
    return [list(col) for col in ws.iter_cols(min_row=2, values_only=True)]


def check_workbook(wb, level='baseline', wide_sheets=(), summary_sheets=()):
    """Return a list of human-readable problems (empty list = OK).

    wide_sheets: names of plot-ready sheets (samples/groups as columns) that are exempt
    from the Group/Sample ID-column rule.
    summary_sheets: names of group-summary sheets (one row per group): they need a
    'Group' column but no 'Sample' column.
    """
    assert level in ('baseline', 'strict')
    problems = []

    # ── workbook-level ─────────────────────────────────────────────────────────
    names = wb.sheetnames
    if len({n.lower() for n in names}) != len(names):
        problems.append(f'duplicate sheet names: {names}')
    for n in names:
        if len(n) > 31 or _BAD_SHEET_CHARS.search(n):
            problems.append(f'invalid sheet name: {n!r}')

    if level == 'strict':
        if not names or names[0] != 'Info':
            problems.append("first sheet must be 'Info'")
        else:
            info = wb['Info']
            if _header(info)[:2] != ['Key', 'Value']:
                problems.append("Info sheet must start with header 'Key | Value'")

    # ── sheet-level ────────────────────────────────────────────────────────────
    for ws in wb.worksheets:
        kind = _sheet_kind(ws)
        where = f'[{ws.title}]'
        if ws.merged_cells.ranges:
            problems.append(f'{where} merged cells: {list(ws.merged_cells.ranges)[:3]}')
        # exports hold static values only; text starting with '=' written as a formula makes
        # Excel repair the file. (Needs a workbook loaded without data_only=True.)
        formulas = [c.coordinate for row in ws.iter_rows() for c in row if c.data_type == 'f']
        if formulas:
            problems.append(f'{where} formula cells (exports must hold static values): {formulas[:5]}')
        if kind != 'table':
            continue

        header = _header(ws)
        while header and header[-1] is None:
            header.pop()
        if any(h is None or str(h).strip() == '' for h in header):
            problems.append(f'{where} empty header cell in row 1: {header}')
        if len(set(header)) != len(header):
            problems.append(f'{where} duplicate headers: {header}')

        # blank rows inside the table = stacked tables / spacer rows
        rows = list(ws.iter_rows(min_row=2, values_only=True))
        blank = [i + 2 for i, r in enumerate(rows) if all(v is None for v in r)]
        last_data = max((i + 2 for i, r in enumerate(rows) if any(v is not None for v in r)),
                        default=1)
        inner_blank = [r for r in blank if r < last_data]
        if inner_blank:
            problems.append(f'{where} blank rows inside table: {inner_blank[:5]}')

        for ci, col in enumerate(_columns(ws)):
            name = header[ci] if ci < len(header) else f'col {ci + 1}'
            values = [v for v in col if v is not None]
            numeric_text = [v for v in values if isinstance(v, str) and _NUMERIC_TEXT.match(v)]
            if numeric_text:
                problems.append(f'{where} {name!r}: numbers stored as text, e.g. {numeric_text[:3]}')
            if any(isinstance(v, str) and v == '' for v in col):
                problems.append(f"{where} {name!r}: empty-string cells (must be true blanks)")
            if level == 'strict' and ws.title != 'Info':   # Info 'Value' mixes text and numbers
                nums = sum(1 for v in values if _is_number(v))
                stray = [v for v in values
                         if not _is_number(v) and v != ND and not (isinstance(v, str) and _NUMERIC_TEXT.match(v))]
                if nums and stray and nums >= len(stray):
                    problems.append(f"{where} {name!r}: text in numeric column "
                                    f"(only numbers, blanks and '{ND}' allowed), e.g. {stray[:3]}")

        if level == 'strict' and ws.title != 'Info':
            if not ws.freeze_panes:
                problems.append(f'{where} header row not frozen')
            if not ws.auto_filter.ref:
                problems.append(f'{where} no autofilter')
            required = ('Group',) if ws.title in summary_sheets else ID_COLUMNS
            missing = [c for c in required if c not in header]
            if missing and ws.title not in wide_sheets:
                problems.append(f'{where} missing ID columns {missing}')

    return problems
