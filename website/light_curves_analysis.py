from flask import Blueprint, render_template, request, jsonify, redirect, url_for
import os
import base64
import time
import numpy as np
from scipy.optimize import curve_fit
from . import UPLOAD_FOLDER
from .xlsx_export import build_workbook, SpecError
from werkzeug.utils import secure_filename

light_curves_analysis = Blueprint('light_curves_analysis', __name__)

# ── protocol definitions ─────────────────────────────────────────────────────
# To add new protocols: append to LC_PROTOCOLS and add a radio button in the template.
LC_PROTOCOLS = {
    'LC1': {'name': 'LC1', 'n_steps': 6,  'par': [10, 20, 50, 100, 300, 500]},
    'LC2': {'name': 'LC2', 'n_steps': 5,  'par': [100, 200, 300, 500, 1000]},
    'LC3': {'name': 'LC3', 'n_steps': 7,  'par': [10, 20, 50, 100, 300, 500, 1000]},
}


# ── model ────────────────────────────────────────────────────────────────────

def platt_model(x, ETRmPot, alpha, beta):
    """Platt et al. (1980) P–I model. Single source for the fit (lc_process) and the
    exported fitted curve (ETR_fit_curve)."""
    return ETRmPot * (1 - np.exp(-(alpha * x / ETRmPot))) * np.exp(-(beta * x / ETRmPot))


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
    source_files  = {}   # sample → original upload name (for the export's File column)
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
        source_files[fname_no_ext] = os.path.basename(file.filename or '')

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
                platt_model, par_for_fit, etr_for_fit,
                p0=np.array([etrmPot_init, 0.05, 0.05]),
                bounds=((0, 0, 0), (etrmPot_init, 25, 25)),
                maxfev=2000
            )
        except Exception:
            import traceback; traceback.print_exc()
            return jsonify({'status': 'error',
                            'message': f'Curve fitting failed for {fname}.'}), 400

        ETRmPot_fit, alpha, beta = popt   # all ≥ 0 by curve_fit bounds
        fit_etr = platt_model(par_arr, *popt)  # always over full PAR range

        # Goodness of fit on the points actually used in the fit
        resid  = np.asarray(etr_for_fit, dtype=float) - platt_model(par_for_fit, *popt)
        ss_tot = float(np.sum((etr_for_fit - np.mean(etr_for_fit)) ** 2))
        r2     = 1.0 - float(np.sum(resid ** 2)) / ss_tot if ss_tot > 0 else float('nan')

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
            'r2':                 _safe(r2),
            'n_fit_points':       int(len(par_for_fit)),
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
        'source_files':      source_files,
        'etr_max_factor':    etr_max_factor,
        'file_stem':         last_stem,
        'raw_time_us':       raw_time_us,
        'raw_curves':        raw_curves,
        'step_data':         step_data,
        'params':            params_out,
    })


# ── Excel export (shared builder, export_format.md section 3 "Light curves") ──

PAR_UNIT = 'µmol photons m⁻² s⁻¹'
ETR_UNIT = 'µmol e⁻ m⁻² s⁻¹'
ND = 'n.d.'
FIT_CURVE_POINTS = 101          # PAR grid of ETR_fit_curve: 0 … max PAR

NEG_ETR_MODES = {
    'clip_zero':     'negative rETR clipped to 0 before fitting',
    'positive_only': 'steps with rETR ≤ 0 excluded from fitting',
    'keep':          'negative rETR kept as measured for fitting',
}

# Fit_parameters columns after Group | Sample | File (keys = lc_process params keys)
FIT_COLUMNS = [
    {'key': 'alpha',            'label': 'α',               'fmt': '0.0000'},
    {'key': 'alpha_se',         'label': 'SE(α)',           'fmt': '0.0000'},
    {'key': 'beta',             'label': 'β',               'fmt': '0.0000'},
    {'key': 'beta_se',          'label': 'SE(β)',           'fmt': '0.0000'},
    {'key': 'etr_max_measured', 'label': 'ETRmax measured', 'unit': ETR_UNIT, 'fmt': '0.00'},
    {'key': 'etr_max_from_ab',  'label': 'ETRmax α/β',      'unit': ETR_UNIT, 'fmt': '0.00'},
    {'key': 'etr_mpot',         'label': 'ETRmPot',         'unit': ETR_UNIT, 'fmt': '0.00'},
    {'key': 'etr_mpot_se',      'label': 'SE(ETRmPot)',     'unit': ETR_UNIT, 'fmt': '0.00'},
    {'key': 'ik',               'label': 'Ik',              'unit': PAR_UNIT, 'fmt': '0.0'},
    {'key': 'ib',               'label': 'Ib',              'unit': PAR_UNIT, 'fmt': '0.0'},
    {'key': 'r2',               'label': 'R²',              'fmt': '0.0000'},
    {'key': 'n_fit_points',     'label': 'n points'},
]
# Group statistics: the fit parameters the Groups tab shows (SEs excluded: a mean of SEs
# is not meaningful). Same list as PARAM_KEYS in js_light_curves.js.
GROUP_PARAMS = ['alpha', 'beta', 'etr_max_measured', 'etr_max_from_ab', 'etr_mpot', 'ik', 'ib']

# Per-step quantities (keys = lc_process step_data keys): Steps_long column + wide sheet
STEP_COLUMNS = [
    # key,           label,              unit,      fmt,     wide sheet
    ('ft',           'Ft',               'a.u.',    '0',      'Ft'),
    ('fm',           'Fm′',              'a.u.',    '0',      'Fm'),
    ('qy',           'Y(II)',            '',        '0.0000', 'YII'),
    ('etr_measured', 'rETR',             ETR_UNIT,  '0.00',   'ETR_measured'),
    ('etr_for_fit',  'rETR used in fit', ETR_UNIT,  '0.00',   'ETR_used_for_fit'),
    ('etr_fitted',   'rETR fitted',      ETR_UNIT,  '0.00',   'ETR_fitted'),
    ('npq',          'NPQ',              '',        '0.000',  'NPQ'),
    ('qp',           'qP',               '',        '0.000',  'qP'),
    ('qn',           'qN',               '',        '0.000',  'qN'),
]


def _nd(v):
    """A value that should exist: None/NaN (could not be determined) → 'n.d.'."""
    if v is None:
        return ND
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ND
    return f if np.isfinite(f) else ND


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if np.isfinite(f) else None


def _ordered_samples(files, groups):
    """[(group or None, sample)] ordered by group, then sample.

    Group order = order of first appearance in the client's `groups` map (the order the
    Groups tab uses); samples keep the upload order; unassigned samples come last.
    """
    group_order = list(dict.fromkeys(g for f, g in groups.items() if g and f in files))
    out = [(g, f) for g in group_order for f in files if groups.get(f) == g]
    out += [(None, f) for f in files if not groups.get(f)]
    return out


def _fit_qc_flags(p, negative_etr_mode):
    flags = []
    if p.get('no_photoinhibition'):
        flags.append('no photoinhibition (β ≈ 0): ETRmax = ETRmPot, Ib not defined')
    if p.get('beta_warning'):
        flags.append('SE(β) > 50% of β: β poorly constrained')
    if p.get('etr_mpot_at_bound'):
        flags.append('ETRmPot at upper fit bound')
    if p.get('has_negative_qy'):
        n = p.get('negative_qy_count') or 0
        flags.append(f'negative Y(II) at {n} step(s): {NEG_ETR_MODES.get(negative_etr_mode, negative_etr_mode)}')
    if any(_nd(p.get(k)) == ND for k in ('alpha_se', 'beta_se', 'etr_mpot_se')):
        flags.append('standard errors not determinable')
    missing = [c['label'] for c in FIT_COLUMNS
               if c['key'] not in ('alpha_se', 'beta_se', 'etr_mpot_se')
               and _nd(p.get(c['key'])) == ND
               and not (c['key'] == 'ib' and p.get('no_photoinhibition'))]
    if missing:
        flags.append('not determined: ' + ', '.join(missing))
    return '; '.join(flags) or None


def _step_qc_note(measured, negative_etr_mode, values):
    notes = []
    if any(v is None for v in values):
        notes.append('missing Ft/Fm′ value at this step')
    if measured is not None and measured < 0 and negative_etr_mode == 'clip_zero':
        notes.append('rETR < 0 clipped to 0 for the fit')
    elif measured is not None and measured <= 0 and negative_etr_mode == 'positive_only':
        notes.append('excluded from the fit (rETR ≤ 0)')
    elif measured is not None and measured < 0:
        notes.append('rETR < 0 kept for the fit')
    return '; '.join(notes) or None


def fit_curve_grid(light_intensities):
    """PAR grid of the exported fitted curves: FIT_CURVE_POINTS points from 0 to max PAR."""
    par_max = max([float(v) for v in light_intensities] or [0.0])
    return np.linspace(0.0, par_max, FIT_CURVE_POINTS)


def fit_curve_values(params, par_grid):
    """Fitted rETR on par_grid from one sample's (exported) ETRmPot, α, β; n.d. if missing."""
    etr_mpot, alpha, beta = (_num(params.get(k)) for k in ('etr_mpot', 'alpha', 'beta'))
    if etr_mpot is None or alpha is None or beta is None or etr_mpot <= 0:
        return [ND] * len(par_grid)
    with np.errstate(all='ignore'):
        return [_nd(v) for v in platt_model(par_grid, etr_mpot, alpha, beta)]


def build_lc_export_spec(data):
    """Workbook spec (website/xlsx_export.py) from the /api/lc_export payload.

    Payload: lc_process JSON (files, source_files, step_data, params, raw_curves,
    raw_time_us, light_intensities, protocol, fluorometer, negative_etr_mode,
    etr_max_factor, file_stem) + groups {file: group}, charts [{title, data_url}],
    methods_text, filename, exported.
    """
    files      = [str(f) for f in (data.get('files') or [])]
    step_data  = data.get('step_data') or {}
    params     = data.get('params') or {}
    raw_curves = data.get('raw_curves') or {}
    par        = list(data.get('light_intensities') or [])
    raw_time   = list(data.get('raw_time_us') or [])
    groups     = {str(k): (str(v).strip() if v is not None else '')
                  for k, v in (data.get('groups') or {}).items()}
    neg_mode   = data.get('negative_etr_mode') or 'clip_zero'
    src_files  = data.get('source_files')
    src_files  = src_files if isinstance(src_files, dict) else {}
    file_of    = {f: str(src_files.get(f) or f) for f in files}
    order      = _ordered_samples(files, groups)
    samples    = [f for _, f in order]
    n_steps    = len(par)

    id_cols = ['Group', 'Sample', {'key': 'File', 'type': 'text'}]
    sample_key = {f: f's{i}' for i, f in enumerate(samples)}      # wide-sheet column keys
    sample_cols = [{'key': sample_key[f], 'label': f} for f in samples]
    par_col = {'key': 'PAR', 'label': 'PAR', 'unit': PAR_UNIT, 'fmt': '0'}

    # ── Fit_parameters ────────────────────────────────────────────────────────
    fit_rows = []
    for g, f in order:
        p = params.get(f) or {}
        row = {'Group': g, 'Sample': f, 'File': file_of[f],
               'QC flags': _fit_qc_flags(p, neg_mode)}
        for c in FIT_COLUMNS:
            row[c['key']] = _nd(p.get(c['key']))
        fit_rows.append(row)

    # ── Steps_long + wide per-step sheets ─────────────────────────────────────
    def step_val(f, key, i):
        vals = (step_data.get(f) or {}).get(key) or []
        return vals[i] if i < len(vals) else None

    steps_rows = []
    wide = {key: [] for key, *_ in STEP_COLUMNS}
    for i, light in enumerate(par):
        for key in wide:
            wide[key].append({'Step': i + 1, 'PAR': light})
    for g, f in order:
        for i, light in enumerate(par):
            raw_vals = {key: _num(step_val(f, key, i)) for key, *_ in STEP_COLUMNS}
            measured = raw_vals['etr_measured']
            row = {'Group': g, 'Sample': f, 'File': file_of[f], 'Step': i + 1, 'PAR': light}
            for key, *_ in STEP_COLUMNS:
                v = raw_vals[key]
                if key == 'etr_for_fit' and v is None and neg_mode == 'positive_only' \
                        and measured is not None and measured <= 0:
                    v = None                      # excluded from the fit: not applicable
                else:
                    v = _nd(v)
                row[key] = v
                wide[key][i][sample_key[f]] = v
            row['QC note'] = _step_qc_note(measured, neg_mode,
                                           [raw_vals[k] for k in ('ft', 'fm')])
            steps_rows.append(row)

    step_cols = [{'key': key, 'label': label, 'unit': unit, 'fmt': fmt}
                 for key, label, unit, fmt, _ in STEP_COLUMNS]

    # ── fitted model on a fine PAR grid (same function as the fit) ───────────
    grid = fit_curve_grid(par)
    curve_rows = [{'PAR': float(x)} for x in grid]
    for f in samples:
        for r, v in zip(curve_rows, fit_curve_values(params.get(f) or {}, grid)):
            r[sample_key[f]] = v

    # ── raw fluorescence (seconds) ────────────────────────────────────────────
    raw_rows = []
    for i, t in enumerate(raw_time):
        tf = _num(t)
        r = {'time': tf / 1e6 if tf is not None else None}
        for f in samples:
            vals = raw_curves.get(f) or []
            r[sample_key[f]] = _nd(vals[i]) if i < len(vals) else ND
        raw_rows.append(r)

    # ── sheets ────────────────────────────────────────────────────────────────
    sheets = [
        {'name': 'Fit_parameters',
         'description': 'One row per sample: Platt (1980) fit parameters, standard errors (SE), '
                        'R² and number of fitted points, QC flags.',
         'columns': id_cols + FIT_COLUMNS + [{'key': 'QC flags', 'type': 'text'}],
         'rows': fit_rows},
        {'name': 'Steps_long',
         'description': 'One row per sample × light step (long format for pivot tables).',
         'columns': id_cols + ['Step', par_col] + step_cols + [{'key': 'QC note', 'type': 'text'}],
         'rows': steps_rows, 'block_by': 'Sample'},
    ]
    for key, label, unit, fmt, sheet in STEP_COLUMNS:
        sheets.append({
            'name': sheet,
            'description': f'{label}{f" ({unit})" if unit else ""} per light step, '
                           'one column per sample (plot-ready).',
            'columns': ['Step', par_col] + [dict(c, fmt=fmt) for c in sample_cols],
            'rows': wide[key], 'freeze_cols': 2})
    sheets += [
        {'name': 'ETR_fit_curve',
         'description': f'Fitted Platt model rETR ({ETR_UNIT}) on {FIT_CURVE_POINTS} PAR points '
                        '(0 to max PAR), computed from the Fit_parameters values with the same '
                        'model function as the fit; one column per sample (plot-ready).',
         'columns': [par_col] + [dict(c, fmt='0.00') for c in sample_cols],
         'rows': curve_rows, 'freeze_cols': 1},
        {'name': 'Group_ETR', 'kind': 'group_stats', 'source': 'Steps_long',
         'description': 'Group mean and SD of measured rETR per light step (plot-ready: '
                        'mean columns, then SD columns for error bars).',
         'group': 'Group', 'by': ['Step'], 'carry': ['PAR'], 'params': ['etr_measured'],
         'stats': ['mean', 'sd'], 'layout': 'plot'},
        {'name': 'Group_summary', 'kind': 'group_stats', 'source': 'Fit_parameters',
         'description': 'One row per group: n, mean, SD, SEM, CV of the fit parameters.',
         'group': 'Group', 'params': GROUP_PARAMS,
         'stats': ['n', 'mean', 'sd', 'sem', 'cv'], 'layout': 'columns'},
        {'name': 'Raw_fluorescence',
         'description': 'Raw fluorescence signal (a.u.) vs time, one column per sample.',
         'columns': [{'key': 'time', 'label': 'Time', 'unit': 's', 'fmt': '0.000000'}]
                    + sample_cols,
         'rows': raw_rows, 'freeze_cols': 1},
    ]

    methods = str(data.get('methods_text') or '').split('\n')
    sheets.append({'name': 'Methods', 'kind': 'text',
                   'description': 'Methods text for a publication.',
                   'lines': methods if any(l.strip() for l in methods)
                   else ['Methods text not available.']})

    group_names = list(dict.fromkeys(g if g else 'Ungrouped' for g, _ in order))
    charts = [{'title': 'Group mean rETR vs PAR (± SD)', 'type': 'scatter',
               'source': 'Group_ETR', 'x': 'PAR',
               'y': [f'plot|{gi}|mean' for gi in range(len(group_names))],
               'y_err': [f'plot|{gi}|sd' for gi in range(len(group_names))],
               'x_title': f'PAR ({PAR_UNIT})', 'y_title': f'rETR ({ETR_UNIT})'}]
    if samples:
        charts.append({'title': 'Fitted rETR curves (Platt 1980)', 'type': 'scatter',
                       'source': 'ETR_fit_curve', 'x': 'PAR',
                       'y': [sample_key[f] for f in samples], 'lines_only': True,
                       'x_title': f'PAR ({PAR_UNIT})', 'y_title': f'rETR ({ETR_UNIT})'})
    if samples and n_steps:
        sheets.append({'name': 'Charts', 'kind': 'charts',
                       'description': 'Native Excel charts that read the data sheets '
                                      '(n.d. cells plot as 0).',
                       'charts': charts})

    images = []
    for c in data.get('charts') or []:
        url = str((c or {}).get('data_url') or '')
        if ',' in url and url.split(',', 1)[1]:
            images.append({'title': c.get('title') or '', 'png_b64': url, 'width': 700})
    if images:
        sheets.append({'name': 'Chart_images', 'kind': 'images',
                       'description': 'Pictures of the charts as shown in the app.',
                       'images': images})

    factor = data.get('etr_max_factor')
    info = [
        ['Instrument', data.get('fluorometer') or 'AquaPen'],
        ['Protocol', data.get('protocol') or ''],
        [f'PAR steps ({PAR_UNIT})', ', '.join(str(v) for v in par)],
        ['Samples', len(samples)],
        ['Groups', ', '.join(group_names)],
        ['Y(II)', "(Fm′ − Ft) / Fm′; rETR = Y(II) × PAR"],
        ['NPQ, qP, qN', "NPQ = (Fm′max − Fm′)/Fm′; qP = (Fm′ − Ft)/(Fm′ − F0); "
                        "qN = (Fm′max − Fm′)/(Fm′max − F0); Fm′max = highest Fm′ of the curve"],
        ['Model', 'Platt et al. (1980): rETR = ETRmPot·(1 − exp(−α·PAR/ETRmPot))·exp(−β·PAR/ETRmPot); '
                  'non-linear least squares (scipy curve_fit), bounds ETRmPot, α, β ≥ 0'],
        ['Derived parameters', 'ETRmax α/β = ETRmPot·(α/(α+β))·(β/(α+β))^(β/α) (= ETRmPot if β ≈ 0); '
                               'Ik = ETRmax/α; Ib = ETRmPot/β (Ralph & Gademann 2005)'],
        ['ETRmax measured', 'highest measured rETR of the curve'],
        ['Negative-ETR mode', f'{neg_mode}: {NEG_ETR_MODES.get(neg_mode, "")}'.rstrip(': ')],
        ['ETR factor', factor if factor is not None else ''],
        ['ETR factor meaning', 'upper fit bound of ETRmPot = ETR factor × highest rETR used in the fit'],
        ['R²', '1 − SS_res/SS_tot over the points used in the fit'],
        ['Group statistics', 'samples without a group are summarised as "Ungrouped"'],
    ]

    return {
        'tool': 'lightcurves',
        'dataset': secure_filename(str(data.get('file_stem') or 'lc')) or 'lc',
        'filename': data.get('filename') or None,
        'exported': data.get('exported') or None,
        'info': info,
        'sheets': sheets,
    }


@light_curves_analysis.route('/api/lc_export', methods=['POST'])
def lc_export():
    """
    Build the light-curves workbook with the shared builder (website/xlsx_export.py).
    Receives the lc_process JSON + groups, charts, methods_text, filename, exported
    (see build_lc_export_spec).
    Returns:  {status, filename, xlsx_b64}  (workbook built in memory, never written to disk)
    """
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({'status': 'error', 'message': 'Invalid export request.'}), 400
    try:
        buf, fname = build_workbook(build_lc_export_spec(data))
    except SpecError as e:
        return jsonify({'status': 'error', 'message': str(e)}), 400
    except Exception:
        import traceback; traceback.print_exc()
        return jsonify({'status': 'error', 'message': 'An internal server error occurred.'}), 500
    # Privacy: never publish results under static/ — return the bytes inline.
    return jsonify({'status': 'success', 'filename': fname,
                    'xlsx_b64': base64.b64encode(buf.getvalue()).decode('ascii')})
