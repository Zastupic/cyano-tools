"""
OJIP / JIP-test exports: ONE workbook layout for every export path.

The browser collects what the user sees (JIP parameters as displayed, curve data,
groups, settings, chart images) into an "export model" and posts it to
/api/ojip_add_charts. This module turns the model into a spec for the shared builder
(website/xlsx_export.py, standard in .claude/docs/export_format.md) or into the CSV,
which has exactly the columns of the Parameters sheet. Nothing is written to disk.

Export model (JSON)
-------------------
{
  "mode": "single" | "multi",
  "dataset": "my_run", "filename": "ojip_my_run_2026-12-23_1405.xlsx", "exported": "...",
  "info": [[key, value], ...],                    # instrument metadata + analysis settings
  "group_definition": "...",                      # how the Group column was assigned
  "params":  [{"key", "label", "unit", "nd"}],    # numeric parameter columns, fixed order
  "quality": [{"key", "label", "unit", "nd"}],    # fit quality (min conf, R², nRMSE %)
  "timing":  [{"key", "label"}],                  # text *_ref columns → Timing_detection
  "samples": [{"Group", "Sample", "File", "#", "Timestamp", "Line", "Day", "Hour",
               "Plant", "Tray", "values": {key: v}, "timing": {key: text},
               "error": "...", "qc": ["FJ not detected", ...]}],
  # curves: either the single-file arrays (server grid, curves per file) …
  "curve_data": {"time_raw_ms", "time_log_ms", "files", "curves": {file: {raw, …}}},
  # … or ready sheets (multi-curve: MC.buildCurveSheets, analysis basis)
  "curve_sheets": [{"name", "aoa": [["time_ms", name…], [t, v…], …]}],
  "curve_groups": [group of each curve column],  # aligned with the curve columns
  "dvt_control": "WT" | "" ,                      # control group for dVt_vs_control
  "images": [{"title", "data_url"}],               # chart pictures (PNG/JPEG)
  "methods_text": "..."
}

Values: a number, null (blank = not applicable) or 'n.d.'. A missing value of a column
with "nd": true becomes 'n.d.' (should exist but could not be determined; the reason is
in Status); every parameter of a failed curve is 'n.d.'.
"""

import csv
import io
import math

from .xlsx_export import ND, SpecError, build_workbook, group_stats, normalize_columns, to_cell

TOOL = 'ojip'
META_COLS = ('Line', 'Day', 'Hour', 'Plant', 'Tray')
TIME_COL = 'time_ms'          # kept for the curve sheets (tests/e2e/test_ojip_batch_export.py)
NORM_SHEET = 'OJIP_norm'
KEY_CHART_PARAMS = ('FVFM', 'VJ', 'VI', 'PSIE0', 'PHIE0', 'ABSRC', 'DI0RC')

# Single-file curve arrays (server grids) → sheet name, description
RAW_GRID = [
    ('raw', 'OJIP_raw', 'Fluorescence F as analysed (raw time grid)'),
    ('shifted_F0', 'OJIP_to_zero', 'F − F0 (curves shifted to zero)'),
    ('shifted_FM', 'OJIP_to_max', None),          # definition differs per mode (see _TO_MAX)
    ('double_norm', 'OJIP_norm', 'Vt = (F − F0)/(FM − F0) (double-normalised)'),
    ('residuals', 'OJIP_residuals', 'Fit residuals: Vt − reconstructed Vt (raw time grid)'),
]
LOG_GRID = [
    ('reconstructed', 'OJIP_reconstructed', 'Reconstructed (fitted) Vt on the log-time grid'),
    ('d1', 'OJIP_D1', '1st derivative of the reconstruction (log-time grid)'),
    ('d2', 'OJIP_D2', '2nd derivative of the reconstruction (log-time grid)'),
]
_TO_MAX = {
    'single': 'F + (highest FM − own FM): curves shifted so that all peaks equal the highest FM',
    'multi': 'F − FM (curves shifted so that each peak is 0)',
}
_MC_SHEET_DESC = {
    'OJIP_raw': 'Fluorescence F on the analysis basis (background-corrected where applicable)',
    'OJIP_to_zero': 'F − F0 (curves shifted to zero)',
    'OJIP_to_max': _TO_MAX['multi'],
    'OJIP_norm': 'Vt = (F − F0)/(FM − F0) (double-normalised)',
    'OJIP_uncorrected': 'Fluorescence as uploaded, before background correction',
}


# ── helpers ─────────────────────────────────────────────────────────────────

def _blank(v):
    return v is None or (isinstance(v, str) and v.strip() == '')


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _value(v, nd_if_missing, failed):
    """Cell value of one parameter: number, 'n.d.' or None (blank = not applicable)."""
    if failed:
        return ND
    c = to_cell(v)
    if c is None:
        return ND if nd_if_missing else None
    if isinstance(c, bool):
        return int(c)
    return c


def _defs(items):
    out = []
    for d in items or []:
        if isinstance(d, str):
            d = {'key': d}
        if not isinstance(d, dict) or not d.get('key'):
            raise SpecError(f'bad column definition: {d!r}')
        out.append(d)
    return out


def _groups_in_order(samples):
    """Distinct non-blank groups in order of first appearance."""
    out = []
    for s in samples:
        g = s.get('Group')
        if not _blank(g) and g not in out:
            out.append(g)
    return out


def _unique_sample_labels(samples):
    """Repeated Sample names get the curve-column labels ('x', 'x (2)' …), assigned in
    curve order (#) exactly as _unique_names() heads the curve sheets."""
    named = [s for s in samples if not _blank(s.get('Sample'))]
    names = [str(s['Sample']) for s in named]
    if len(set(names)) == len(names):
        return
    num = lambda s: s.get('#') if isinstance(s.get('#'), (int, float)) else math.inf
    in_curve_order = sorted(named, key=num)          # stable: no '#' → list order
    for s, label in zip(in_curve_order, _unique_names([s['Sample'] for s in in_curve_order])):
        s['Sample'] = label


def ordered_samples(ex):
    """Samples ordered by group (first appearance; ungrouped last), then analysis order."""
    samples = [dict(s) for s in (ex.get('samples') or []) if isinstance(s, dict)]
    _unique_sample_labels(samples)
    order = {g: i for i, g in enumerate(_groups_in_order(samples))}
    return sorted(samples, key=lambda s: order.get(s.get('Group'), len(order)))


def _status(s):
    if s.get('error'):
        return f"ERROR: {s['error']}"
    qc = [str(q) for q in (s.get('qc') or []) if q]
    return 'OK' if not qc else 'OK; ' + '; '.join(qc)


# ── the parameter table (Parameters sheet = CSV) ─────────────────────────────

def parameter_table(ex):
    """(columns, rows) of the Parameters sheet; the CSV has exactly these columns."""
    samples = ordered_samples(ex)
    params, quality = _defs(ex.get('params')), _defs(ex.get('quality'))
    cols = [{'key': 'Group'}, {'key': 'Sample'}, {'key': 'File'}, {'key': '#'}]
    if any(not _blank(s.get('Timestamp')) for s in samples):
        cols.append({'key': 'Timestamp', 'type': 'datetime'})
    cols += [{'key': m} for m in META_COLS if any(not _blank(s.get(m)) for s in samples)]
    for d in params + quality:
        cols.append({'key': 'p:' + d['key'], 'label': d.get('label') or d['key'],
                     'unit': d.get('unit') or '', 'fmt': d.get('fmt')})
    cols.append({'key': 'Status', 'type': 'text'})

    rows = []
    for s in samples:
        failed = bool(s.get('error'))
        vals = s.get('values') or {}
        row = {c['key']: s.get(c['key']) for c in cols[:len(cols) - len(params) - len(quality) - 1]}
        for d in params + quality:
            row['p:' + d['key']] = _value(vals.get(d['key']), d.get('nd', True), failed)
        row['Status'] = _status(s)
        rows.append(row)
    return cols, rows


def _timing_table(ex, samples):
    timing = _defs(ex.get('timing'))
    if not timing:
        return None
    cols = [{'key': 'Group'}, {'key': 'Sample'}, {'key': 'File'}]
    cols += [{'key': 't:' + d['key'], 'label': d.get('label') or d['key'], 'type': 'text'}
             for d in timing]
    rows = []
    for s in samples:
        t = s.get('timing') or {}
        row = {k: s.get(k) for k in ('Group', 'Sample', 'File')}
        for d in timing:
            v = t.get(d['key'])
            row['t:' + d['key']] = ND if (s.get('error') or _blank(v)) else str(v)
        rows.append(row)
    return {'name': 'Timing_detection', 'kind': 'table', 'columns': cols, 'rows': rows,
            'description': 'How FJ, FI, P and Q were located for each curve (text; moved out '
                           'of the numeric Parameters table)'}


# ── curve sheets ────────────────────────────────────────────────────────────

def _unique_names(names):
    """Curve-column headers must be unique: a repeated name gets ' (2)', ' (3)' …"""
    names = [str(n) for n in names]
    used, out = set(names), []
    taken = set()
    for n in names:
        cand, k = n, 1
        while cand in taken or (cand != n and cand in used):
            k += 1
            cand = f'{n} ({k})'
        taken.add(cand)
        out.append(cand)
    return out


def _curve_sheet(name, desc, names, rows):
    cols = [{'key': TIME_COL}] + [{'key': f'c{j}', 'label': n}
                                  for j, n in enumerate(_unique_names(names))]
    return {'name': name, 'kind': 'table', 'columns': cols, 'rows': rows,
            'freeze_cols': 1, 'description': desc}


def _single_curve_sheets(cd, mode, sample_of):
    """Curve sheets from the single-file arrays (one shared time grid per sheet group).

    Columns are headed by the sample name (the file name as a fallback)."""
    files = [str(f) for f in cd.get('files') or []]
    names = _unique_names(str(sample_of.get(f) or f) for f in files)
    curves = cd.get('curves') or {}
    out = []
    for grid, time_key in ((RAW_GRID, 'time_raw_ms'), (LOG_GRID, 'time_log_ms')):
        t = cd.get(time_key) or []
        for key, name, desc in grid:
            arrs = [(curves.get(f) or {}).get(key) for f in files]
            if not t or not any(arrs):
                continue
            rows = [[ti] + [(a[i] if a and i < len(a) else None) for a in arrs]
                    for i, ti in enumerate(t)]
            out.append(_curve_sheet(name, desc or _TO_MAX.get(mode, _TO_MAX['single']),
                                    names, rows))
    return out, files, names


def _aoa_curve_sheets(sheets):
    out, names = [], None
    for sh in sheets or []:
        aoa = sh.get('aoa') or []
        if not aoa:
            continue
        header, rows = list(aoa[0]), [list(r) for r in aoa[1:]]
        names = _unique_names(header[1:]) if names is None else names
        name = str(sh.get('name'))
        out.append(_curve_sheet(name, sh.get('description') or _MC_SHEET_DESC.get(name, ''),
                                header[1:], rows))
    return out, names or []


def _group_curves(norm, col_groups, groups):
    """Group_curves_norm: mean and SD of Vt per time and group (builder group_stats)."""
    idx = {g: [j for j, cg in enumerate(col_groups) if cg == g] for g in groups}
    groups = [g for g in groups if idx[g]]
    if not groups:
        return None, {}
    cols = [{'key': TIME_COL}]
    cols += [{'key': f'm{k}', 'label': f'{g} mean'} for k, g in enumerate(groups)]
    cols += [{'key': f's{k}', 'label': f'{g} SD'} for k, g in enumerate(groups)]
    rows, means = [], {g: [] for g in groups}
    for r in norm['rows']:
        vals = r[1:]
        st = {g: group_stats([vals[j] for j in idx[g] if j < len(vals)]) for g in groups}
        for g in groups:
            means[g].append(st[g]['mean'])
        rows.append([r[0]] + [st[g]['mean'] for g in groups] + [st[g]['sd'] for g in groups])
    sheet = {'name': 'Group_curves_norm', 'kind': 'table', 'columns': cols, 'rows': rows,
             'freeze_cols': 1,
             'description': 'Mean and SD (n−1) of Vt per time point and group (plot-ready: '
                            'means, then SDs)'}
    return sheet, means


def _dvt_sheet(norm, names, col_groups, groups, control, control_mean):
    order = [j for g in groups for j, cg in enumerate(col_groups) if cg == g]
    cols = [{'key': TIME_COL}] + [{'key': f'c{j}', 'label': f'{n} [{col_groups[j]}]'}
                                  for j, n in zip(order, [names[j] for j in order])]
    rows = []
    for i, r in enumerate(norm['rows']):
        vals, ref = r[1:], control_mean[i]
        out = [r[0]]
        for j in order:
            v = vals[j] if j < len(vals) else None
            if not _is_num(v):
                out.append(None if _blank(v) else ND)
            else:
                out.append(v - ref if _is_num(ref) else ND)
        rows.append(out)
    return {'name': 'dVt_vs_control', 'kind': 'table', 'columns': cols, 'rows': rows,
            'freeze_cols': 1,
            'description': f'ΔVt = Vt of each sample − mean Vt of the control group '
                           f'"{control}" at the same time point; columns "sample [group]"'}


# ── the workbook spec ───────────────────────────────────────────────────────

def _images(items):
    out = []
    for c in items or []:
        url = str((c or {}).get('data_url') or '')
        if url.startswith(('data:image/png;base64,', 'data:image/jpeg;base64,')) \
                and len(url.split(',', 1)[1]) > 16:
            out.append({'title': c.get('title') or '', 'png_b64': url})
    return out


def build_spec(ex):
    """The builder spec of an OJIP export model (see module docstring)."""
    if not isinstance(ex, dict):
        raise SpecError('export model must be a JSON object')
    mode = ex.get('mode') if ex.get('mode') in ('single', 'multi') else 'single'
    cols, rows = parameter_table(ex)
    samples = ordered_samples(ex)
    groups = _groups_in_order(samples)
    params = _defs(ex.get('params'))

    sheets = [{'name': 'Parameters', 'kind': 'table', 'columns': cols, 'rows': rows,
               'description': 'One row per curve: IDs, JIP-test parameters as shown in the app, '
                              'fit quality and Status (n.d. = could not be determined)'}]
    timing = _timing_table(ex, samples)
    if timing:
        sheets.append(timing)
    if groups and params:
        keys = ['p:' + d['key'] for d in params]
        sheets.append({'name': 'Group_summary', 'kind': 'group_stats', 'source': 'Parameters',
                       'group': 'Group', 'params': keys, 'stats': ['n', 'mean', 'sd', 'sem'],
                       'layout': 'columns',
                       'description': 'Per group: n, mean, SD (n−1), SEM of every parameter'})
        sheets.append({'name': 'Group_long', 'kind': 'group_stats', 'source': 'Parameters',
                       'group': 'Group', 'params': keys,
                       'stats': ['n', 'mean', 'sd', 'sem', 'cv'], 'layout': 'long',
                       'description': 'Group statistics, one row per group × parameter (for pivots)'})

    # curves
    if ex.get('curve_sheets'):
        curve_sheets, names = _aoa_curve_sheets(ex['curve_sheets'])
        col_groups = list(ex.get('curve_groups') or [])
    elif isinstance(ex.get('curve_data'), dict):
        sample_of = {str(s.get('File')): s.get('Sample') for s in samples}
        curve_sheets, files, names = _single_curve_sheets(ex['curve_data'], mode, sample_of)
        grp_of = {str(s.get('File')): s.get('Group') for s in samples}
        col_groups = [grp_of.get(f) for f in files]
    else:
        curve_sheets, names, col_groups = [], [], []
    col_groups = [None if _blank(g) else g for g in col_groups]
    col_groups += [None] * (len(names) - len(col_groups))
    sheets += curve_sheets

    control, charts = None, []
    norm = next((s for s in curve_sheets if s['name'] == NORM_SHEET), None)
    if norm and groups:
        gc, means = _group_curves(norm, col_groups, groups)
        if gc:
            sheets.append(gc)
            want = ex.get('dvt_control')
            if not _blank(want) and want in means:
                control = want
                sheets.append(_dvt_sheet(norm, [str(n) for n in names], col_groups,
                                         [g for g in groups if g in means], control, means[control]))
            k = len(means)
            charts.append({'title': 'Mean Vt per group (± SD)', 'type': 'scatter',
                           'source': 'Group_curves_norm', 'x': TIME_COL,
                           'y': [f'm{i}' for i in range(k)], 'y_err': [f's{i}' for i in range(k)],
                           'x_log': True, 'x_title': 'Time (ms)',
                           'y_title': 'Vt = (F − F0)/(FM − F0)'})

    if groups:
        labels = {d['key']: d.get('label') or d['key'] for d in params}
        for p in KEY_CHART_PARAMS:
            if p in labels:
                charts.append({'title': f'{labels[p]}: group mean ± SD', 'type': 'bar',
                               'source': 'Group_summary', 'x': 'Group',
                               'y': [f'p:{p}|mean'], 'y_err': [f'p:{p}|sd'],
                               'x_title': 'Group', 'y_title': labels[p], 'height': 8})

    methods = str(ex.get('methods_text') or '').strip('\n')
    if methods:
        sheets.append({'name': 'Methods', 'kind': 'text', 'lines': methods.split('\n'),
                       'description': 'Methods text and analysis settings'})
    images = _images(ex.get('images'))
    if images:
        sheets.append({'name': 'Chart_images', 'kind': 'images', 'images': images,
                       'description': 'Pictures of the charts shown in the app'})
    if charts:
        sheets.append({'name': 'Charts', 'kind': 'charts', 'charts': charts,
                       'description': 'Native Excel charts (they read the cells of '
                                      'Group_curves_norm and Group_summary)'})

    info = [list(kv) for kv in (ex.get('info') or []) if isinstance(kv, (list, tuple)) and len(kv) == 2]
    info.append(['Curves exported', len(samples)])
    info.append(['Groups', ', '.join(str(g) for g in groups) if groups else 'none'])
    if groups:
        info.append(['Group definition', ex.get('group_definition') or 'Groups assigned in the app'])
    info.append(['Vt', 'Vt = (F − F0)/(FM − F0), the double-normalised curve (OJIP_norm)'])
    if norm and groups:
        info.append(['dVt control group', control if control else 'not exported'])
    info.append(['n.d. in Parameters', 'curve failed (Status = ERROR) or landmark not detected '
                                       '(Status names it); blank = not applicable'])

    spec = {'tool': TOOL, 'dataset': ex.get('dataset') or 'ojip', 'info': info, 'sheets': sheets}
    for k in ('filename', 'exported'):
        if ex.get(k):
            spec[k] = ex[k]
    return spec


def build_xlsx(ex):
    """(BytesIO, filename) of the workbook for an export model."""
    return build_workbook(build_spec(ex))


def build_csv(ex):
    """(text, filename): the Parameters table as CSV (UTF-8 BOM, every text field quoted)."""
    cols, rows = parameter_table(ex)
    norm = normalize_columns(cols)
    buf = io.StringIO()
    w = csv.writer(buf, quoting=csv.QUOTE_NONNUMERIC, lineterminator='\r\n')
    w.writerow([c['header'] for c in norm])
    for r in rows:
        out = []
        for c in norm:
            v = to_cell(r.get(c['key']), c['type'])
            if v is None:
                out.append('')
            elif isinstance(v, bool):
                out.append(int(v))
            elif isinstance(v, (int, float)):
                out.append(v)
            elif hasattr(v, 'isoformat'):
                out.append(v.isoformat(sep=' '))
            else:
                out.append(str(v))
        w.writerow(out)
    fname = ex.get('filename') or f"{TOOL}_{ex.get('dataset') or 'ojip'}.xlsx"
    fname = (fname[:-5] if fname.lower().endswith('.xlsx') else fname) + '.csv'
    return '\ufeff' + buf.getvalue(), fname


# ── the pre-redesign request shape (params_table / group_export / curve_data) ──

def legacy_to_export(data):
    """Map the old /api/ojip_add_charts payload onto the export model."""
    data = data if isinstance(data, dict) else {}
    pt = data.get('params_table') or {}
    header = list(pt.get('header') or [])
    trows = [list(r) for r in (pt.get('rows') or []) if isinstance(r, (list, tuple))]
    ge = data.get('group_export') or {}
    grp_of = {str(s.get('sample')): s.get('group') for s in (ge.get('samples') or [])
              if isinstance(s, dict)}

    params, timing = [], []
    for j, h in enumerate(header[1:], start=1):
        vals = [to_cell(r[j]) for r in trows if j < len(r)]
        text = any(isinstance(v, str) and v != ND for v in vals)
        (timing if text else params).append({'key': f'c{j}', 'label': str(h), 'nd': False})

    samples = []
    for i, r in enumerate(trows):
        name = str(r[0]) if r else ''
        vals = {f'c{j}': (r[j] if j < len(r) else None) for j in range(1, len(header))}
        samples.append({'Group': grp_of.get(name), 'Sample': name, 'File': name, '#': i + 1,
                        'values': vals, 'timing': vals})

    cd = data.get('curve_data')
    if not isinstance(cd, dict) and isinstance(data.get('curves'), dict):
        cd = {k: data.get(k) for k in ('time_raw_ms', 'time_log_ms', 'files', 'curves')}
    if not samples and isinstance(cd, dict):
        samples = [{'Sample': str(f), 'File': str(f), '#': i + 1}
                   for i, f in enumerate(cd.get('files') or [])]
    if not samples:
        samples = [{'Sample': '', 'File': '', '#': None, 'error': 'no data'}]

    return {'mode': 'single', 'dataset': data.get('file_stem') or 'ojip',
            'params': params, 'timing': timing, 'samples': samples,
            'curve_data': cd if isinstance(cd, dict) else None,
            'images': data.get('charts') or [], 'methods_text': data.get('methods_text') or '',
            'group_definition': 'Groups assigned in the app' if grp_of else None}
