"""
Shared Excel export builder for all analysis tools.

The standard every export follows is in .claude/docs/export_format.md. A tool (server
code or browser JS) describes its workbook as a JSON "spec"; this module turns the spec
into a formatted .xlsx in memory. Nothing is written to disk (privacy by design).

Spec
----
{
  "tool":     "slowkin",                     # used in the default file name
  "dataset":  "my_experiment",               # used in the default file name
  "filename": "...xlsx",                     # optional; default <tool>_<dataset>_<YYYY-MM-DD_HHMM>.xlsx
  "exported": "2026-12-23 14:05",            # optional; the user's local time (default: server time)
  "info":     [["Instrument", "AquaPen"], ...],
  "sheets": [
    {"name": "Results", "kind": "table",     # table (default) | text | images | group_stats
     "description": "One row per sample",    # listed on the Info sheet
     "columns": ["Group", "Sample", {"key": "fvfm", "label": "Fv/Fm", "unit": "", "fmt": "0.000"}],
     "rows": [{"Group": "WT", "Sample": "s1", "fvfm": 0.71}, ...],   # dicts by key, or lists
     "freeze_cols": 2,                       # optional; default = leading ID columns
     "block_by": "Pulse"},                   # optional alternating shading per block
    {"name": "Methods", "kind": "text", "lines": ["...", "..."]},
    {"name": "Charts", "kind": "images", "images": [{"title": "...", "png_b64": "...", "width": 700}]},
    {"name": "Group_summary", "kind": "group_stats", "source": "Results",
     "group": "Group", "by": [], "carry": [], "params": ["fvfm"],
     "stats": ["n", "mean", "sd", "sem"], "layout": "columns"}   # columns | long | plot
  ]
}

Cell values: numbers stay numbers; NaN/±inf and the string 'n.d.' become 'n.d.'
("should exist but could not be determined"); None or '' become a true blank ("not
applicable"); numeric strings are stored as numbers unless the column has "type": "text".

Group statistics (group_stats) are computed here, in one place: n counts valid numbers
only, SD is the sample SD (n−1, = Excel STDEV.S; 0 when n < 2), SEM = SD/√n,
CV % = 100·SD/|mean|. A group with no valid value gets blank statistics if all its values
are blank (not applicable), otherwise 'n.d.'.
"""

import base64
import binascii
import io
from copy import copy
import math
import re
import statistics
from datetime import date, datetime

from flask import Blueprint, jsonify, request, send_file
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.chart import BarChart, LineChart, Reference, ScatterChart, Series
from openpyxl.chart.data_source import NumDataSource, NumRef
from openpyxl.chart.error_bar import ErrorBars
from openpyxl.drawing.image import Image as XlImage
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from werkzeug.utils import secure_filename

from . import csrf, limiter

xlsx_export = Blueprint('xlsx_export', __name__)

XLSX_MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
ND = 'n.d.'
ID_KEYS = ('Group', 'Sample', 'File', 'Replicate')
ND_LEGEND = ("n.d. = should have been measured or calculated but could not be "
             "(see the QC note / Status column); blank = not applicable")
SD_DEFINITION = ("Sample standard deviation (n-1), identical to Excel STDEV.S; 0 when n < 2. "
                 "SEM = SD/sqrt(n). n counts valid values only (n.d. excluded).")

# Limits that keep one request from exhausting server memory.
MAX_SHEETS = 100
MAX_CELLS = 5_000_000
MAX_CHARTS = 60
MAX_IMAGES = 60
MAX_IMAGE_BYTES = 20 * 1024 * 1024

_NUMERIC_TEXT = re.compile(r'^\s*[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?\s*$')
_SHEET_BAD = re.compile(r'[\[\]:*?/\\]')
_SHEET_PLAIN = str.maketrans({'′': '', '″': '', '†': '', '‡': '', '→': '-', '–': '-', '—': '-'})

_HEADER_FONT = Font(bold=True)
_HEADER_FILL = PatternFill('solid', fgColor='E7E6E6')
_BLOCK_FILL = PatternFill('solid', fgColor='F2F2F2')
_STAT_LABELS = {'n': 'n', 'mean': 'mean', 'sd': 'SD', 'sem': 'SEM', 'cv': 'CV (%)'}


class SpecError(ValueError):
    """The export spec is malformed; the message is safe to show to the user."""


# ── values ──────────────────────────────────────────────────────────────────

def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def to_cell(v, col_type=None):
    """Convert one spec value to what is stored in the cell (see module docstring)."""
    t = type(v)
    if t is float:                                   # fast path: most cells are plain numbers
        return v if math.isfinite(v) else ND
    if v is None or t is int or t is bool:
        return v
    if isinstance(v, bool):
        return v
    if hasattr(v, 'item') and not isinstance(v, (str, bytes)):   # numpy scalar
        v = v.item()
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else ND
    if isinstance(v, (datetime, date)):
        return v
    if isinstance(v, str):
        s = v.strip()
        if s == '':
            return None
        if s == ND:
            return ND
        if col_type == 'text':
            return v
        if col_type in ('date', 'datetime'):
            try:
                return datetime.fromisoformat(s.replace('Z', '+00:00')).replace(tzinfo=None)
            except ValueError:
                return v
        if _NUMERIC_TEXT.match(s):
            f = float(s)
            if f.is_integer() and re.fullmatch(r'[-+]?\d+', s) and abs(f) < 2 ** 53:
                return int(f)
            return f
        if s.lower() in ('nan', 'inf', '-inf', 'infinity', '-infinity'):
            return ND
        return v
    return str(v)


def group_stats(values):
    """n, mean, SD (n−1), SEM, CV % of the valid numbers in values.

    Non-numbers ('n.d.', None, text) and non-finite numbers are excluded from n.
    With n == 0 the statistics are blank (None) when every value is blank (not applicable,
    e.g. NPQ at the dark pulse), otherwise 'n.d.' (values should exist but none could be
    determined).
    """
    values = list(values)
    xs = [float(v) for v in values if _is_num(v) and math.isfinite(v)]
    n = len(xs)
    if n == 0:
        fill = None if all(v is None for v in values) else ND
        return {'n': 0, 'mean': fill, 'sd': fill, 'sem': fill, 'cv': fill}
    mean = math.fsum(xs) / n
    sd = statistics.stdev(xs) if n > 1 else 0.0
    return {'n': n, 'mean': mean, 'sd': sd, 'sem': sd / math.sqrt(n),
            'cv': (100.0 * sd / abs(mean)) if mean != 0 else ND}


# ── names ───────────────────────────────────────────────────────────────────

def clean_sheet_name(name, used):
    """Excel-safe, plain, unique (case-insensitive) sheet name of ≤ 31 characters."""
    s = _SHEET_BAD.sub('_', str(name or '').translate(_SHEET_PLAIN)).strip().strip("'").strip()
    s = (s or 'Sheet')[:31]
    base, i = s, 2
    while s.lower() in used:
        suffix = f'_{i}'
        s = base[:31 - len(suffix)] + suffix
        i += 1
    used.add(s.lower())
    return s


def export_filename(spec, now=None):
    """<tool>_<dataset>_<YYYY-MM-DD_HHMM>.xlsx, or the spec's own (sanitised) filename."""
    given = spec.get('filename')
    if given:
        stem = secure_filename(str(given))
        if stem.lower().endswith('.xlsx'):
            stem = stem[:-5]
    else:
        stamp = (now or datetime.now()).strftime('%Y-%m-%d_%H%M')
        parts = [secure_filename(str(spec.get(k) or '')) for k in ('tool', 'dataset')]
        stem = '_'.join([p for p in parts if p] + [stamp])
    return (stem[:150] or 'export') + '.xlsx'


# ── columns ─────────────────────────────────────────────────────────────────

def _norm_columns(columns):
    out = []
    for c in columns or []:
        if isinstance(c, str):
            c = {'key': c}
        if not isinstance(c, dict) or 'key' not in c:
            raise SpecError(f'bad column definition: {c!r}')
        key = str(c['key'])
        label = str(c.get('label') or key)
        unit = c.get('unit')
        header = f'{label} ({unit})' if unit else label
        out.append({'key': key, 'label': label, 'unit': unit or '', 'header': header,
                    'fmt': c.get('fmt'), 'type': c.get('type'), 'id': bool(c.get('id'))})
    headers = [c['header'] for c in out]
    if len(set(headers)) != len(headers):
        raise SpecError(f'duplicate column headers: {headers}')
    return out


def normalize_columns(columns):
    """Public: column specs as the builder sees them, dicts with key, label, unit, header
    ('label (unit)'), fmt, type and id. For code that writes the same table elsewhere
    (e.g. the OJIP CSV), so headers never differ from the workbook."""
    return _norm_columns(columns)


def _row_values(row, cols):
    if isinstance(row, dict):
        return [row.get(c['key']) for c in cols]
    if isinstance(row, (list, tuple)):
        vals = list(row)[:len(cols)]
        return vals + [None] * (len(cols) - len(vals))
    raise SpecError('each row must be an object or a list')


# ── group statistics sheets ─────────────────────────────────────────────────

def _group_stats_sheet(sh, tables):
    """Turn a kind='group_stats' sheet into a plain table (columns + rows)."""
    src_name = sh.get('source')
    if src_name not in tables:
        raise SpecError(f"group_stats sheet {sh.get('name')!r}: unknown source sheet {src_name!r}")
    src_cols, src_rows = tables[src_name]
    by_key = {c['key']: c for c in src_cols}
    group = sh.get('group', 'Group')
    by = list(sh.get('by') or [])
    carry = list(sh.get('carry') or [])
    params = list(sh.get('params') or [])
    stats = list(sh.get('stats') or ['n', 'mean', 'sd', 'sem'])
    layout = sh.get('layout', 'columns')
    for k in by + carry + params + ([group] if group else []):
        if k not in by_key:
            raise SpecError(f"group_stats sheet {sh.get('name')!r}: unknown column {k!r}")
    bad = [s for s in stats if s not in _STAT_LABELS]
    if bad or layout not in ('columns', 'long', 'plot'):
        raise SpecError(f"group_stats sheet {sh.get('name')!r}: bad stats {bad} or layout {layout!r}")
    if not params:
        raise SpecError(f"group_stats sheet {sh.get('name')!r}: no params")

    idx = {c['key']: i for i, c in enumerate(src_cols)}
    blocks = {}                     # (by values…, group) → rows, in order of first appearance
    for r in src_rows:
        g = r[idx[group]] if group else None
        g = 'Ungrouped' if g is None else g
        blocks.setdefault(tuple(r[idx[k]] for k in by) + (g,), []).append(r)
    groups = list(dict.fromkeys(k[-1] for k in blocks))

    def col(key, **kw):
        base = dict(by_key[key])
        base.update(kw)
        return base

    def stat_col(p, s, label_prefix=None):
        pc = by_key[p]
        label = f'{label_prefix or pc["label"]} {_STAT_LABELS[s]}'
        unit = '' if s in ('n', 'cv') else pc['unit']
        return {'key': f'{p}|{s}', 'label': label, 'unit': unit,
                'header': f'{label} ({unit})' if unit else label,
                'fmt': None if s in ('n', 'cv') else pc['fmt'], 'type': None, 'id': False}

    if layout == 'plot':
        if len(params) != 1:
            raise SpecError(f"group_stats sheet {sh.get('name')!r}: layout 'plot' needs exactly one param")
        p = params[0]
        cols = [col(k) for k in by + carry]
        pos = {}                              # (group, stat) → column index
        for s in stats:                       # contiguous blocks: all means, then all SDs …
            if s == 'n':
                continue
            for gi, g in enumerate(groups):
                c = stat_col(p, s, label_prefix=str(g))
                c['key'] = f'plot|{gi}|{s}'
                pos[(g, s)] = len(cols)
                cols.append(c)
        rows, by_x = [], {}
        for key, rs in blocks.items():
            xkey, g = key[:-1], key[-1]
            if xkey not in by_x:
                by_x[xkey] = list(xkey) + [rs[0][idx[k]] for k in carry] + [None] * (len(cols) - len(by) - len(carry))
                rows.append(by_x[xkey])
            st = group_stats([r[idx[p]] for r in rs])
            for s in stats:
                if (g, s) in pos:
                    by_x[xkey][pos[(g, s)]] = st[s]
        return cols, rows

    # Pulse | Phase | Time | PAR | Group | … : block keys, carried columns, then the group
    head = [col(k) for k in by + carry] + ([col(group, id=True)] if group else [])
    rows = []
    if layout == 'columns':
        cols = head + [stat_col(p, s) for p in params for s in stats]
        for key, rs in blocks.items():
            row = list(key[:-1]) + [rs[0][idx[k]] for k in carry] + ([key[-1]] if group else [])
            for p in params:
                st = group_stats([r[idx[p]] for r in rs])
                row += [st[s] for s in stats]
            rows.append(row)
    else:  # long
        cols = head + [{'key': 'Parameter', 'label': 'Parameter', 'unit': '', 'header': 'Parameter',
                        'fmt': None, 'type': 'text', 'id': False}]
        cols += [{'key': s, 'label': _STAT_LABELS[s], 'unit': '',
                  'header': {'mean': 'Mean'}.get(s, _STAT_LABELS[s]),
                  'fmt': None, 'type': None, 'id': False} for s in stats]
        for key, rs in blocks.items():
            for p in params:
                st = group_stats([r[idx[p]] for r in rs])
                rows.append(list(key[:-1]) + [rs[0][idx[k]] for k in carry]
                            + ([key[-1]] if group else [])
                            + [by_key[p]['header']] + [st[s] for s in stats])
    return cols, rows


# ── sheet writers (write-only workbook: low memory for large exports) ──────────

def _is_eq_text(v):
    return type(v) is str and v[:1] == '='


def _text_cell(ws, v):
    """Text starting with '=' as a text cell: openpyxl would write it as a formula, which Excel
    rejects ("Removed records: Formula from /xl/worksheets/sheetN.xml"). Other values unchanged."""
    if not _is_eq_text(v):
        return v
    c = WriteOnlyCell(ws, value=v)
    c.data_type = 's'
    return c


def _styled(ws, value, font=None, fill=None, fmt=None, align=None):
    c = WriteOnlyCell(ws, value=value)
    if _is_eq_text(value):
        c.data_type = 's'
    if font is not None:
        c.font = font
    if fill is not None:
        c.fill = fill
    if fmt:
        c.number_format = fmt
    if align is not None:
        c.alignment = align
    return c


def _widths(cols, rows):
    out = []
    for j, c in enumerate(cols):
        lens = [len(str(c['header']))]
        for r in rows[:200]:
            v = r[j]
            if v is not None:
                lens.append(len(f'{v:.6g}') if isinstance(v, float) else len(str(v)))
        out.append(max(8, min(max(lens) + 2, 50)))
    return out


def _write_table(ws, cols, rows, freeze_cols=None, block_by=None):
    for j, w in enumerate(_widths(cols, rows), start=1):
        ws.column_dimensions[get_column_letter(j)].width = w
    if freeze_cols is None:
        freeze_cols = 0
        for c in cols:
            if c['id'] or c['key'] in ID_KEYS:
                freeze_cols += 1
            else:
                break
    ws.freeze_panes = f'{get_column_letter(int(freeze_cols) + 1)}2'
    ws.auto_filter.ref = f'A1:{get_column_letter(max(1, len(cols)))}{max(1, len(rows) + 1)}'

    head_align = Alignment(vertical='top', wrap_text=True)
    ws.append([_styled(ws, c['header'], _HEADER_FONT, _HEADER_FILL, align=head_align) for c in cols])
    fmts = [c['fmt'] or ('yyyy-mm-dd hh:mm:ss' if c['type'] in ('date', 'datetime') else None)
            for c in cols]
    block_idx = next((j for j, c in enumerate(cols) if c['key'] == block_by), None) if block_by else None
    shade, last_block, first = True, None, True     # first block unshaded, then alternate
    plain = (block_idx is None and not any(fmts)
             and not any(_is_eq_text(v) for r in rows for v in r))
    # Registering a style per cell is slow (~80 µs); style one template cell per
    # (number format, fill) pair and copy its style array onto each value's cell.
    styles = {}

    def styled(v, fmt, fill):
        key = (fmt, fill is not None)
        if key not in styles:
            styles[key] = _styled(ws, None, fill=fill, fmt=fmt)._style
        c = WriteOnlyCell(ws, value=v)
        c._style = copy(styles[key])
        if _is_eq_text(v):
            c.data_type = 's'
        return c

    for r in rows:
        if plain:
            ws.append(r)
            continue
        if block_idx is not None and (first or r[block_idx] != last_block):
            shade, last_block, first = not shade, r[block_idx], False
        fill = _BLOCK_FILL if (block_idx is not None and shade) else None
        out = []
        for v, fmt in zip(r, fmts):
            fmt_v = fmt if (fmt and (_is_num(v) or isinstance(v, (datetime, date)))) else None
            out.append(styled(v, fmt_v, fill) if (fill or fmt_v) else _text_cell(ws, v))
        ws.append(out)


def _write_text(ws, lines):
    ws.column_dimensions['A'].width = 120
    for line in lines or []:
        ws.append([_text_cell(ws, to_cell(str(line), 'text'))])


def _decode_image(b64):
    s = str(b64 or '')
    if s.startswith('data:'):
        s = s.split(',', 1)[-1]
    try:
        raw = base64.b64decode(s, validate=False)
    except (binascii.Error, ValueError):
        raise SpecError('image is not valid base64')
    if len(raw) > MAX_IMAGE_BYTES:
        raise SpecError('image too large')
    if not (raw.startswith(b'\x89PNG\r\n\x1a\n') or raw.startswith(b'\xff\xd8\xff')):
        raise SpecError('images must be PNG or JPEG')
    return raw


def _write_images(ws, images):
    """Images stacked vertically, each under an optional bold title row."""
    written = 0                      # rows appended so far (write-only sheets append in order)
    row = 1                          # next free row
    for title, raw, width in images:
        img = XlImage(io.BytesIO(raw))
        if width and img.width and float(width) < img.width:      # scale down, keep aspect ratio
            img.height = int(round(img.height * float(width) / img.width))
            img.width = int(round(float(width)))
        if title:
            for _ in range(row - 1 - written):
                ws.append([None])
            ws.append([_styled(ws, str(title), _HEADER_FONT)])
            written = row
            row += 1
        ws.add_image(img, f'A{row}')
        row += int(math.ceil((img.height or 400) / 20.0)) + 2


def _write_info(ws, spec, sheet_list, now):
    ws.column_dimensions['A'].width = 32
    ws.column_dimensions['B'].width = 90
    ws.append([_styled(ws, 'Key', _HEADER_FONT, _HEADER_FILL),
               _styled(ws, 'Value', _HEADER_FONT, _HEADER_FILL)])
    rows = []
    if spec.get('tool'):
        rows.append(['Tool', str(spec['tool'])])
    rows.append(['Exported', str(spec.get('exported') or now.strftime('%Y-%m-%d %H:%M'))])
    for kv in spec.get('info') or []:
        if not isinstance(kv, (list, tuple)) or len(kv) != 2:
            raise SpecError(f'info entries must be [key, value] pairs: {kv!r}')
        rows.append([str(kv[0]), to_cell(kv[1])])
    rows.append(['Missing values', ND_LEGEND])
    rows.append(['SD', SD_DEFINITION])
    for name, desc in sheet_list:
        rows.append([f'Sheet: {name}', desc or ''])
    wrap = Alignment(wrap_text=True, vertical='top')
    for k, v in rows:
        ws.append([_text_cell(ws, k), _styled(ws, v if v != '' else None, align=wrap)])


# ── native Excel charts ─────────────────────────────────────────────────────

def _col_index(cols, ref, chart_title):
    for j, c in enumerate(cols):
        if ref in (c['header'], c['key']):
            return j + 1
    raise SpecError(f'chart {chart_title!r}: unknown column {ref!r}')


def _build_chart(ch, tables):
    """One native chart from a {type, source, x, y: [...], y_err: [...]} definition."""
    title = str(ch.get('title') or '')
    src = ch.get('source')
    if src not in tables:
        raise SpecError(f'chart {title!r}: unknown source sheet {src!r}')
    ws_name, cols, n_rows = tables[src]
    if n_rows == 0:
        raise SpecError(f'chart {title!r}: source sheet {src!r} is empty')
    ctype = ch.get('type', 'scatter')
    ys = ch.get('y') or []
    if isinstance(ys, str):
        ys = [ys]
    if not ys:
        raise SpecError(f'chart {title!r}: no y columns')
    errs = ch.get('y_err') or []
    if isinstance(errs, str):
        errs = [errs]
    if errs and len(errs) != len(ys):
        raise SpecError(f'chart {title!r}: y_err must match y')
    last = n_rows + 1

    def ref(j, with_header=False):
        return Reference(_SheetRef(ws_name), min_col=j, max_col=j,
                         min_row=1 if with_header else 2, max_row=last)

    if ctype == 'scatter':
        chart = ScatterChart()
        chart.style = 13
        xj = _col_index(cols, ch['x'], title) if ch.get('x') else None
        for k, y in enumerate(ys):
            yj = _col_index(cols, y, title)
            series = Series(ref(yj, True), ref(xj) if xj else None, title_from_data=True)
            lines_only = ch.get('lines_only') is True or (
                isinstance(ch.get('lines_only'), list) and y in ch['lines_only'])
            series.marker.symbol = 'none' if lines_only else 'circle'
            series.smooth = False
            if ch.get('markers_only') and not lines_only:
                series.graphicalProperties.line.noFill = True
            if errs:
                series.errBars = _err_bars(ref(_col_index(cols, errs[k], title)))
            chart.series.append(series)
        if ch.get('x_log'):
            chart.x_axis.scaling.logBase = 10
    elif ctype in ('line', 'bar'):
        chart = LineChart() if ctype == 'line' else BarChart()
        for k, y in enumerate(ys):
            yj = _col_index(cols, y, title)
            chart.add_data(ref(yj, True), titles_from_data=True)
            if errs:
                chart.series[-1].errBars = _err_bars(ref(_col_index(cols, errs[k], title)))
        if ch.get('x'):
            chart.set_categories(ref(_col_index(cols, ch['x'], title)))
    else:
        raise SpecError(f'chart {title!r}: unknown type {ctype!r}')

    chart.title = title or None
    chart.x_axis.title = ch.get('x_title')
    chart.y_axis.title = ch.get('y_title')
    chart.x_axis.delete = False          # openpyxl ≥ 3.1 hides axes unless told otherwise
    chart.y_axis.delete = False
    chart.width = float(ch.get('width', 18))
    chart.height = float(ch.get('height', 9))
    return chart


class _SheetRef:
    """Reference() only needs the sheet title; write-only sheets of other names work too."""
    def __init__(self, title):
        self.title = title


def _err_bars(r):
    src = NumDataSource(numRef=NumRef(f=str(r)))
    return ErrorBars(errDir='y', errBarType='both', errValType='cust', plus=src, minus=src)


def _write_charts(ws, charts):
    """Pre-built charts in a two-column grid; each block is ~ 20 rows × 10 columns."""
    for i, chart in enumerate(charts):
        row = 1 + (i // 2) * 20
        col = 1 + (i % 2) * 11
        ws.add_chart(chart, f'{get_column_letter(col)}{row}')


# ── workbook ────────────────────────────────────────────────────────────────

def build_workbook(spec, now=None):
    """Build the workbook described by spec; returns (BytesIO, filename)."""
    if not isinstance(spec, dict):
        raise SpecError('spec must be a JSON object')
    sheets = spec.get('sheets')
    if not isinstance(sheets, list) or not sheets:
        raise SpecError('spec needs a non-empty "sheets" list')
    if len(sheets) > MAX_SHEETS:
        raise SpecError(f'too many sheets (max {MAX_SHEETS})')
    now = now or datetime.now()

    used = {'info'}
    tables = {}                     # spec name → (cols, converted rows), for group_stats sources
    chart_src = {}                  # spec name → (clean name, cols, n rows), for charts
    plan = []                       # (clean name, sheet spec, kind, payload)
    cells = n_images = n_charts = 0
    for sh in sheets:
        if not isinstance(sh, dict):
            raise SpecError('each sheet must be an object')
        kind = sh.get('kind', 'table')
        name = clean_sheet_name(sh.get('name'), used)
        if kind in ('table', 'group_stats'):
            if kind == 'table':
                cols = _norm_columns(sh.get('columns'))
                if not cols:
                    raise SpecError(f'sheet {name!r} has no columns')
                raw_rows = sh.get('rows') or []
                if not isinstance(raw_rows, list):
                    raise SpecError(f'sheet {name!r}: rows must be a list')
                cells += len(cols) * (len(raw_rows) + 1)
                if cells > MAX_CELLS:
                    raise SpecError('workbook too large')
                rows = [[to_cell(v, c['type']) for v, c in zip(_row_values(r, cols), cols)]
                        for r in raw_rows]
            else:
                cols, rows = _group_stats_sheet(sh, tables)
                cells += len(cols) * (len(rows) + 1)
            tables[sh.get('name')] = (cols, rows)
            chart_src[sh.get('name')] = (name, cols, len(rows))
            plan.append((name, sh, 'table', (cols, rows)))
        elif kind == 'text':
            lines = sh.get('lines') or []
            if not isinstance(lines, list):
                raise SpecError(f'sheet {name!r}: lines must be a list')
            cells += len(lines)
            plan.append((name, sh, kind, lines))
        elif kind == 'images':
            images = sh.get('images') or []
            n_images += len(images)
            if n_images > MAX_IMAGES:
                raise SpecError(f'too many images (max {MAX_IMAGES})')
            decoded = []
            for im in images:
                if not isinstance(im, dict):
                    raise SpecError('each image must be an object')
                decoded.append((im.get('title'), _decode_image(im.get('png_b64')), im.get('width')))
            plan.append((name, sh, kind, decoded))
        elif kind == 'charts':
            charts = sh.get('charts') or []
            if not isinstance(charts, list):
                raise SpecError(f'sheet {name!r}: charts must be a list')
            n_charts += len(charts)
            if n_charts > MAX_CHARTS:
                raise SpecError(f'too many charts (max {MAX_CHARTS})')
            plan.append((name, sh, kind, charts))     # built below, once all sources are known
        else:
            raise SpecError(f'sheet {name!r}: unknown kind {kind!r}')
        if cells > MAX_CELLS:
            raise SpecError('workbook too large')

    # Charts may reference any table sheet. Build (= validate) them all before writing starts:
    # a write-only workbook cannot be abandoned half-written.
    for i, (name, sh, kind, payload) in enumerate(plan):
        if kind == 'charts':
            built = []
            for ch in payload:
                if not isinstance(ch, dict):
                    raise SpecError('each chart must be an object')
                built.append(_build_chart(ch, chart_src))
            plan[i] = (name, sh, kind, built)

    wb = Workbook(write_only=True)
    _write_info(wb.create_sheet('Info'), spec,
                [(n, sh.get('description')) for n, sh, _, _ in plan], now)
    for name, sh, kind, payload in plan:
        ws = wb.create_sheet(title=name)
        if kind == 'table':
            cols, rows = payload
            _write_table(ws, cols, rows, sh.get('freeze_cols'), sh.get('block_by'))
        elif kind == 'text':
            _write_text(ws, payload)
        elif kind == 'images':
            _write_images(ws, payload)
        else:
            _write_charts(ws, payload)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf, export_filename(spec, now)


# ── endpoint ────────────────────────────────────────────────────────────────

@xlsx_export.route('/api/export_xlsx', methods=['POST'])
@csrf.exempt
@limiter.limit("30 per minute")
def export_xlsx():
    """Build a workbook from a JSON spec and return it as a download. Nothing is stored."""
    spec = request.get_json(silent=True)
    try:
        buf, fname = build_workbook(spec)
    except SpecError as e:
        return jsonify({'status': 'error', 'message': str(e)}), 400
    except Exception:
        import traceback
        traceback.print_exc()
        return jsonify({'status': 'error', 'message': 'An internal server error occurred.'}), 500
    return send_file(buf, mimetype=XLSX_MIME, as_attachment=True, download_name=fname)
