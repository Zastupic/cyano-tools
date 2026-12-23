from flask import Blueprint, render_template, request, jsonify, redirect, url_for
import os
import base64
import io
import time
import numpy as np
from openpyxl import Workbook
from openpyxl.drawing.image import Image
from scipy.optimize import curve_fit
from . import UPLOAD_FOLDER
from werkzeug.utils import secure_filename

light_curves_analysis = Blueprint('light_curves_analysis', __name__)

# ── protocol definitions ─────────────────────────────────────────────────────
# To add new protocols: append to LC_PROTOCOLS and add a radio button in the template.
LC_PROTOCOLS = {
    'LC1': {'name': 'LC1', 'n_steps': 6,  'par': [10, 20, 50, 100, 300, 500]},
    'LC2': {'name': 'LC2', 'n_steps': 5,  'par': [100, 200, 300, 500, 1000]},
    'LC3': {'name': 'LC3', 'n_steps': 7,  'par': [10, 20, 50, 100, 300, 500, 1000]},
}


# ── helpers ──────────────────────────────────────────────────────────────────

def _safe(v):
    """Convert to float, returning None for NaN/inf. Rounds to 8 decimal places."""
    try:
        f = float(v)
        if np.isnan(f) or np.isinf(f):
            return None
        return round(f, 8)
    except Exception:
        return None


def _cleanup_old_files(upload_folder, max_age_s=1200):
    """Delete files older than max_age_s seconds from upload_folder."""
    try:
        current_time = time.time()
        for fname in os.listdir(upload_folder):
            fpath = os.path.join(upload_folder, fname).replace('\\', '/')
            try:
                if os.stat(fpath).st_mtime < current_time - max_age_s:
                    os.remove(fpath)
            except Exception:
                pass
    except Exception:
        pass


# ── routes ───────────────────────────────────────────────────────────────────

@light_curves_analysis.route('/RapidLightCurves', methods=['GET'])
def analyze_light_curves():
    return render_template('light_curves_analysis.html')

@light_curves_analysis.route('/light_curves_analysis', methods=['GET'])
def light_curves_redirect():
    return redirect(url_for('light_curves_analysis.analyze_light_curves'), 301)


@light_curves_analysis.route('/api/lc_process', methods=['POST'])
def lc_process():
    upload_folder = UPLOAD_FOLDER
    if not os.path.isdir(upload_folder):
        os.mkdir(upload_folder)

    if 'light_curve_files' not in request.files:
        return jsonify({'status': 'error', 'message': 'No files received.'}), 400

    files = request.files.getlist('light_curve_files')
    if not files or secure_filename(files[0].filename or '') == '':
        return jsonify({'status': 'error', 'message': 'Please select one or more files.'}), 400

    fluorometer       = request.form.get('fluorometer', 'AquaPen')
    protocol_key      = request.form.get('protocol', 'LC3')
    etr_max_factor    = int(request.form.get('etr_max_factor', 10))
    negative_etr_mode = request.form.get('negative_etr_mode', 'clip_zero')

    if negative_etr_mode not in ('keep', 'clip_zero', 'positive_only'):
        return jsonify({'status': 'error',
                        'message': f'Invalid negative_etr_mode: {negative_etr_mode}'}), 400

    if len(files) > 100:
        return jsonify({'status': 'error', 'message': 'Maximum 100 files allowed.'}), 400

    if protocol_key not in LC_PROTOCOLS:
        return jsonify({'status': 'error', 'message': f'Unknown protocol: {protocol_key}'}), 400

    protocol     = LC_PROTOCOLS[protocol_key]
    n_steps      = protocol['n_steps']
    PAR          = protocol['par']

    # ── parse files ───────────────────────────────────────────────────────────
    # Merged dataframe structure:
    #   rows: all rows from first file (time_us column + fluorescence column)
    #   additional columns: fluorescence from subsequent files

    import pandas as pd

    Summary_file  = pd.DataFrame()
    file_names    = []
    last_stem     = 'lc'

    for file_number, file in enumerate(files):
        fname_no_ext  = str.lower(os.path.splitext(file.filename or '')[0])
        ext           = str.lower(os.path.splitext(file.filename or '')[1])
        fname_full    = secure_filename(file.filename or '')
        last_stem     = fname_no_ext

        if ext != '.txt':
            return jsonify({'status': 'error',
                            'message': f'Wrong file type for {fname_full}. Expected .txt'}), 400

        raw = file.read().decode('utf-8', errors='replace').splitlines(keepends=True)
        df  = pd.DataFrame(raw)
        df  = df[0].str.split('\t', expand=True).iloc[:, :2]

        # Validate AquaPen/FluorPen file
        if not df[0].astype(str).str.strip().str.contains('FluorPen|AquaPen', case=False).any():
            return jsonify({'status': 'error',
                            'message': f'{fname_full}: not a valid AquaPen/FluorPen file.'}), 400

        if file_number == 0:
            Summary_file = df.rename(columns={df.columns[0]: 'time_us', df.columns[1]: fname_no_ext})
        else:
            Summary_file[fname_no_ext] = df.iloc[:, 1].values

        file_names.append(fname_no_ext)

    if Summary_file.empty:
        return jsonify({'status': 'error', 'message': 'No valid data found in uploaded files.'}), 400

    # ── validate protocol ─────────────────────────────────────────────────────
    # Count Fm_L* rows to determine actual n_steps in the data
    fm_rows = Summary_file['time_us'].astype(str).str.strip().str.match(r'^Fm_L\d+$').sum()
    if fm_rows != n_steps:
        return jsonify({
            'status': 'error',
            'message': (f'Protocol mismatch: found {fm_rows} Fm_L* rows in the data, '
                        f'but protocol {protocol_key} expects {n_steps}. '
                        f'Please select the correct protocol.')
        }), 400

    # Check Fo row present (parameter export)
    if not Summary_file['time_us'].astype(str).str.strip().str.contains('^Fo$', regex=True).any():
        return jsonify({'status': 'error',
                        'message': 'File does not contain exported parameters (Fo row missing). '
                                   'Please export with parameters from AquaPen/FluorPen software.'}), 400

    # ── extract F values ──────────────────────────────────────────────────────
    def _row(label_regex):
        """Return numeric row matching label_regex as DataFrame with file columns."""
        mask = Summary_file['time_us'].astype(str).str.strip().str.match(label_regex)
        return Summary_file[mask].iloc[:, 1:].apply(pd.to_numeric, errors='coerce')

    F0_df  = _row(r'^Fo$').reset_index(drop=True)   # shape (1, n_files)
    FM_df  = _row(r'^Fm$').reset_index(drop=True)   # shape (1, n_files)  — max FM overall

    # Ft_L1..Ft_Ln and Fm_L1..Fm_Ln
    ft_rows, fm_rows_list = [], []
    for k in range(1, n_steps + 1):
        ft_rows.append(_row(rf'^Ft_L{k}$').reset_index(drop=True))
        fm_rows_list.append(_row(rf'^Fm_L{k}$').reset_index(drop=True))

    FTALL = pd.concat(ft_rows, ignore_index=True)   # shape (n_steps, n_files)
    FMALL = pd.concat(fm_rows_list, ignore_index=True)

    # ── raw fluorescence signal (numeric rows only) ───────────────────────────
    good = Summary_file['time_us'].astype(str).str.isnumeric()
    raw_df = Summary_file[good].astype(int).reset_index(drop=True)
    raw_time_us  = raw_df['time_us'].tolist()
    raw_curves   = {fname: raw_df[fname].tolist() for fname in file_names}

    # ── calculate derived parameters ─────────────────────────────────────────
    F0_row   = F0_df.iloc[0]   # Series indexed by file names
    FM_row   = FM_df.iloc[0]   # overall Fm (first Fm row = pre-LC max)

    FMMAX    = FMALL.max()     # max Fm' across steps per file
    FMMAX_df = pd.DataFrame(
        np.repeat(np.asarray(FMMAX.values, dtype=float).reshape(1, -1), n_steps, axis=0), columns=FMALL.columns)
    F0_df2   = pd.DataFrame(
        np.repeat(np.asarray(F0_row.values, dtype=float).reshape(1, -1), n_steps, axis=0), columns=FTALL.columns)

    # Ensure column names are consistent
    FTALL.columns = file_names
    FMALL.columns = file_names
    FMMAX_df.columns = file_names
    F0_df2.columns   = file_names

    QYALL   = (FMALL - FTALL) / FMALL                        # QY = (FM' - Ft) / FM'
    NPQALL  = (FMMAX_df - FMALL) / FMALL                     # NPQ = (FMmax - FM') / FM'
    QP      = (FMALL - FTALL) / (FMALL - F0_df2)             # qP = (FM' - Ft) / (FM' - F0)
    QN      = (FMMAX_df - FMALL) / (FMMAX_df - F0_df2)       # qN = (FMmax - FM') / (FMmax - F0)
    ETRALL  = QYALL.mul(pd.Series(PAR), axis=0)              # rETR = QY * PAR

    # ── fit Platt curves ──────────────────────────────────────────────────────
    BETA_ZERO_THRESHOLD = 1e-6   # below this, β is indistinguishable from zero

    def model_platt(x, ETRmPot, alpha, beta):
        return ETRmPot * (1 - np.exp(-(alpha * x / ETRmPot))) * np.exp(-(beta * x / ETRmPot))

    ETRMAX_measured = ETRALL.max()   # max measured ETR per file

    # Check for unfittable data (mode-aware)
    unfittable = []
    for fname in file_names:
        etr_vals = ETRALL[fname].values.astype(float)
        if negative_etr_mode == 'positive_only':
            if int(np.sum(etr_vals > 0)) < 3:
                unfittable.append(fname)
        else:
            if float(ETRALL[fname].max()) <= 0:
                unfittable.append(fname)

    if unfittable:
        return jsonify({
            'status': 'error',
            'message': (f'The following files cannot be fitted with the selected '
                        f'negative ETR mode ("{negative_etr_mode}"): {unfittable}. '
                        f'Please check the data or try a different mode.')
        }), 400

    step_data = {fname: {
        'ft': [], 'fm': [], 'qy': [], 'etr_measured': [],
        'etr_for_fit': [], 'etr_fitted': [], 'npq': [], 'qp': [], 'qn': []
    } for fname in file_names}

    params_out = {}
    par_arr    = np.array(PAR, dtype=float)

    for fname in file_names:
        etr_measured = ETRALL[fname].values.astype(float)

        # Per-file negative QY diagnostics (always from original data)
        has_negative_qy   = bool(np.any(etr_measured < 0))
        negative_qy_count = int(np.sum(etr_measured < 0))

        # Prepare fitting arrays based on negative_etr_mode
        if negative_etr_mode == 'clip_zero':
            etr_for_fit = np.clip(etr_measured, 0, None)
            par_for_fit = par_arr
        elif negative_etr_mode == 'positive_only':
            mask = etr_measured > 0
            etr_for_fit = etr_measured[mask]
            par_for_fit = par_arr[mask]
        else:  # 'keep'
            etr_for_fit = etr_measured
            par_for_fit = par_arr

        # Upper bound from fitting data (not raw measured, which may be negative)
        etr_max_obs_fit = float(np.max(etr_for_fit)) if len(etr_for_fit) > 0 else 1.0
        if etr_max_obs_fit <= 0:
            etr_max_obs_fit = 1.0  # safety fallback
        etrmPot_init = etr_max_factor * etr_max_obs_fit

        try:
            popt, pcov = curve_fit(
                model_platt, par_for_fit, etr_for_fit,
                p0=np.array([etrmPot_init, 0.05, 0.05]),
                bounds=((0, 0, 0), (etrmPot_init, 25, 25)),
                maxfev=2000
            )
        except Exception:
            import traceback; traceback.print_exc()
            return jsonify({'status': 'error',
                            'message': f'Curve fitting failed for {fname}.'}), 400

        ETRmPot_fit, alpha, beta = popt   # all ≥ 0 by curve_fit bounds
        fit_etr = model_platt(par_arr, *popt)  # always over full PAR range

        # Standard errors from covariance matrix (handle inf/NaN)
        if pcov is not None and np.isfinite(pcov).all():
            se = np.sqrt(np.diag(pcov))
            etr_mpot_se, alpha_se, beta_se = se
        else:
            etr_mpot_se = alpha_se = beta_se = float('nan')

        # ETRmax, Ik, Ib from Platt 1980 (α, β ≥ 0 by curve_fit bounds)
        no_photoinhibition = bool(beta < BETA_ZERO_THRESHOLD)
        if no_photoinhibition:
            # β→0 limit: ETRmax = ETRmPot (Ralph & Gademann 2005, Eq. 6)
            etr_max_from_ab = ETRmPot_fit
            Ik = ETRmPot_fit / alpha if alpha > 0 else float('nan')
            Ib = float('nan')
        elif alpha > 0 and beta > 0:
            etr_max_from_ab = ETRmPot_fit * (alpha / (alpha + beta)) * (beta / (alpha + beta)) ** (beta / alpha)
            Ik = etr_max_from_ab / alpha
            Ib = ETRmPot_fit / beta   # Platt et al. 1980: Ib = Ps / β
        else:
            etr_max_from_ab = float('nan')
            Ik = float('nan')
            Ib = float('nan')

        # Warning flags
        beta_warning = bool(
            not no_photoinhibition
            and not np.isnan(beta_se) and beta > 0
            and beta_se / beta > 0.5
        )
        etr_mpot_at_bound = bool(abs(ETRmPot_fit - etrmPot_init) < 1e-6 * etrmPot_init)

        # etr_max_measured always from original data (may be negative)
        etr_max_obs_orig = float(np.max(etr_measured))

        params_out[fname] = {
            'alpha':              _safe(alpha),
            'beta':               _safe(beta),
            'etr_max_measured':   _safe(etr_max_obs_orig),
            'etr_max_from_ab':    _safe(etr_max_from_ab),
            'etr_mpot':           _safe(ETRmPot_fit),
            'ik':                 _safe(Ik),
            'ib':                 _safe(Ib),
            'alpha_se':           _safe(alpha_se),
            'beta_se':            _safe(beta_se),
            'etr_mpot_se':        _safe(etr_mpot_se),
            'beta_warning':       beta_warning,
            'etr_mpot_at_bound':  etr_mpot_at_bound,
            'no_photoinhibition': no_photoinhibition,
            'has_negative_qy':    has_negative_qy,
            'negative_qy_count':  negative_qy_count,
        }

        # Build full-length etr_for_fit (None where point was excluded)
        if negative_etr_mode == 'positive_only':
            etr_for_fit_full = [_safe(v) if v > 0 else None
                                for v in etr_measured]
        else:
            etr_for_fit_full = [_safe(v) for v in etr_for_fit]

        step_data[fname] = {
            'ft':           [_safe(v) for v in FTALL[fname].values],
            'fm':           [_safe(v) for v in FMALL[fname].values],
            'qy':           [_safe(v) for v in QYALL[fname].values],
            'etr_measured': [_safe(v) for v in etr_measured],
            'etr_for_fit':  etr_for_fit_full,
            'etr_fitted':   [_safe(v) for v in fit_etr],
            'npq':          [_safe(v) for v in NPQALL[fname].values],
            'qp':           [_safe(v) for v in QP[fname].values],
            'qn':           [_safe(v) for v in QN[fname].values],
        }

    _cleanup_old_files(upload_folder)

    return jsonify({
        'status':            'success',
        'fluorometer':       fluorometer,
        'protocol':          protocol_key,
        'negative_etr_mode': negative_etr_mode,
        'light_intensities': PAR,
        'files':             file_names,
        'file_stem':         last_stem,
        'raw_time_us':       raw_time_us,
        'raw_curves':        raw_curves,
        'step_data':         step_data,
        'params':            params_out,
    })


@light_curves_analysis.route('/api/lc_export', methods=['POST'])
def lc_export():
    """
    Build summary xlsx from client-supplied JSON.
    Receives: {files, step_data, params, raw_curves, light_intensities,
               raw_time_us, file_stem, group_export, charts}
    Returns:  {status, filename, xlsx_b64}  (workbook built in memory, never written to disk)
    """
    data             = request.get_json(force=True)
    files            = data.get('files', [])
    step_data        = data.get('step_data', {})
    params           = data.get('params', {})
    raw_curves       = data.get('raw_curves', {})
    light_intensities = data.get('light_intensities', [])
    raw_time_us      = data.get('raw_time_us', [])
    file_stem        = secure_filename(data.get('file_stem', 'lc') or 'lc')
    group_export     = data.get('group_export')
    charts           = data.get('charts', [])

    if not file_stem:
        file_stem = 'lc'

    out_fname  = f'{file_stem}_analysis.xlsx'

    try:
        wb = Workbook()

        # ── Parameters sheet ──────────────────────────────────────────────────
        ws_params = wb.worksheets[0]
        ws_params.title = 'Parameters'
        param_keys    = ['alpha', 'alpha_se', 'beta', 'beta_se',
                         'etr_max_measured', 'etr_max_from_ab',
                         'etr_mpot', 'etr_mpot_se', 'ik', 'ib']
        param_labels  = {
            'alpha': 'Alpha', 'alpha_se': 'Alpha SE',
            'beta': 'Beta', 'beta_se': 'Beta SE',
            'etr_max_measured': 'ETRmax (measured)',
            'etr_max_from_ab':  'ETRmax (alpha/beta)',
            'etr_mpot':         'ETRmPot', 'etr_mpot_se': 'ETRmPot SE',
            'ik':               'Ik', 'ib': 'Ib',
        }
        ws_params.append(['Sample'] + [param_labels.get(k, k) for k in param_keys])
        for fname in files:
            p = params.get(fname, {})
            row = [fname]
            for k in param_keys:
                v = p.get(k)
                if k == 'ib' and v is None:
                    row.append('n.d.')
                else:
                    row.append(v)
            ws_params.append(row)

        # ── Step-data sheets ──────────────────────────────────────────────────
        metric_sheets = [
            ('ETR_measured',      'etr_measured'),
            ('ETR_used_for_fit',  'etr_for_fit'),
            ('ETR_fitted',        'etr_fitted'),
            ('Ft',                'ft'),
            ('Fm',                'fm'),
            ('QY',                'qy'),
            ('NPQ',              'npq'),
            ('qP',               'qp'),
            ('qN',               'qn'),
        ]
        for sheet_name, key in metric_sheets:
            ws = wb.create_sheet(sheet_name)
            ws.append(['Light_intensity'] + files)
            n_steps = len(light_intensities)
            for i, par in enumerate(light_intensities):
                row = [par]
                for fname in files:
                    vals = (step_data.get(fname) or {}).get(key, [])
                    row.append(vals[i] if i < len(vals) else None)
                ws.append(row)

        # ── Raw fluorescence sheet ────────────────────────────────────────────
        ws_raw = wb.create_sheet('Raw_fluorescence')
        ws_raw.append(['time_us'] + files)
        for i, t in enumerate(raw_time_us):
            row = [t]
            for fname in files:
                vals = raw_curves.get(fname, [])
                row.append(vals[i] if i < len(vals) else None)
            ws_raw.append(row)

        # ── Charts sheet ──────────────────────────────────────────────────────
        ws_charts = wb.create_sheet('Charts')
        row = 1
        for c in charts:
            url = c.get('data_url', '')
            if not url or ',' not in url:
                continue
            b64 = url.split(',', 1)[1]
            if not b64:
                continue
            try:
                img_bytes = base64.b64decode(b64)
            except Exception:
                continue
            if len(img_bytes) < 8:
                continue
            img_buf = io.BytesIO(img_bytes)
            try:
                xl_img = Image(img_buf)
            except Exception:
                continue
            img_buf.seek(0)
            TARGET_W = 700
            orig_w, orig_h = xl_img.width, xl_img.height  # type: ignore[attr-defined]
            if orig_w > 0:
                scale = TARGET_W / orig_w
                xl_img.width  = TARGET_W                  # type: ignore[attr-defined]
                xl_img.height = round(orig_h * scale)     # type: ignore[attr-defined]
            else:
                xl_img.width, xl_img.height = TARGET_W, 400  # type: ignore[attr-defined]
            title = c.get('title', '')
            if title:
                ws_charts.cell(row=row, column=1, value=title)
                row += 1
            xl_img.anchor = f'A{row}'
            ws_charts.add_image(xl_img)
            row += round(xl_img.height / 20) + 2  # type: ignore[attr-defined]

        # ── Group statistics sheets ───────────────────────────────────────────
        if group_export:
            grp_stats    = group_export.get('stats', {})
            samples      = group_export.get('samples', [])
            param_order  = group_export.get('param_order', param_keys)
            stats_order  = group_export.get('stats_order', param_order)
            grp_labels   = group_export.get('param_labels', param_labels)
            grp_names    = list(grp_stats.keys())

            if grp_stats and stats_order:
                ws_st = wb.create_sheet('Group_Statistics')
                hdr   = ['Parameter']
                for g in grp_names:
                    hdr += [f'{g} mean', f'{g} SD', f'{g} N']
                ws_st.append(hdr)
                for p in stats_order:
                    stat_row = [grp_labels.get(p, p)]
                    for g in grp_names:
                        s = (grp_stats.get(g) or {}).get('params', {}).get(p)
                        if s:
                            stat_row += [round(s['mean'], 6), round(s['sd'], 6), s.get('n')]
                        else:
                            stat_row += [None, None, None]
                    ws_st.append(stat_row)

            if samples and param_order:
                ws_sp = wb.create_sheet('Group_Samples')
                ws_sp.append(['Sample', 'Group'] + [grp_labels.get(p, p) for p in param_order])
                for sr in samples:
                    sample_row = [sr.get('sample'), sr.get('group')]
                    for p in param_order:
                        v = sr.get(p)
                        sample_row.append(round(v, 6) if v is not None else None)
                    ws_sp.append(sample_row)

        # ── Methods sheet ─────────────────────────────────────────────────────
        methods_text = data.get('methods_text', '')
        if methods_text:
            ws_meth = wb.create_sheet('Methods')
            ws_meth.column_dimensions['A'].width = 120
            for line in methods_text.split('\n'):
                ws_meth.append([line])

        # Privacy: never publish results under static/ — return the bytes inline.
        buf = io.BytesIO()
        wb.save(buf)
        return jsonify({'status': 'success', 'filename': out_fname,
                        'xlsx_b64': base64.b64encode(buf.getvalue()).decode('ascii')})

    except Exception:
        import traceback; traceback.print_exc()
        return jsonify({'status': 'error', 'message': 'An internal server error occurred.'}), 500
