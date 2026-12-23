from flask import Blueprint, render_template, request, jsonify, redirect, url_for, send_file, current_app
import os
import base64
import io
import zipfile
from typing import cast, overload, Optional, Union
import pandas as pd
import numpy as np
from openpyxl.drawing.image import Image
from openpyxl import Workbook
from openpyxl.worksheet.worksheet import Worksheet
from scipy.interpolate import UnivariateSpline, LSQUnivariateSpline, PchipInterpolator
from scipy.ndimage import gaussian_filter1d
from scipy.optimize import curve_fit
from scipy.signal import find_peaks
from . import UPLOAD_FOLDER, csrf, limiter
from werkzeug.utils import secure_filename
from .ojip_interpretation import interpret_ojip, generate_narrative, summarise_findings, compare_ojip_params
import math as _math
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

OJIP_data_analysis = Blueprint('OJIP_data_analysis', __name__)


# np.trapezoid was added in NumPy 2.0, replacing the deprecated np.trapz.
# PythonAnywhere still runs NumPy < 2.0, so fall back to np.trapz.
_trapz = getattr(np, 'trapezoid', None) or np.trapz

# ─── helpers ────────────────────────────────────────────────────────────────

def _sanitise_json(obj):
    """Recursively replace float NaN / Infinity with None for JSON safety.

    Python's ``json.dumps`` emits bare ``NaN`` / ``Infinity`` tokens which are
    invalid JSON and crash ``JSON.parse`` in the browser.
    """
    if isinstance(obj, dict):
        return {k: _sanitise_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitise_json(v) for v in obj]
    if isinstance(obj, float) and (_math.isnan(obj) or _math.isinf(obj)):
        return None
    return obj


def _imin(s: 'pd.Series') -> int:
    """``s.idxmin()`` as int — our DataFrames always have integer index."""
    return s.idxmin()  # type: ignore[return-value]


def _reduce_mcpam(df: pd.DataFrame, time_col: str) -> pd.DataFrame:
    """Three-zone downsample of a MULTI-COLOR-PAM transient.

    MC-PAM records at 0.01 ms resolution (~64 000 pts/file). For OJIP analysis
    0.1 ms in the fast region and ~1 ms in the slow region is ample, so this
    cuts a file to ~840 points (~75×) with every OJIP feature intact:

      0 – 0.5 ms : full 0.01 ms resolution  (~50 pts)  — initial O→J rise intact
      0.5 – 30 ms: every 5th pt → 0.05 ms   (~590 pts) — J phase well sampled
      30 ms+     : ~200 pts                            — I→P slow phase

    The long pre-illumination baseline (t < 0.01 ms) is clipped first.

    Applied **per file, before the outer merge** so the full-resolution
    64 000 × n_files frame never materialises.  Zones and step factors are
    unchanged from the legacy post-merge implementation, so on a set of files
    sharing one time axis the output is identical.
    """
    t = df[time_col]
    F0_i = _imin(t.sub(0.01).abs())
    out = df.iloc[F0_i:].reset_index(drop=True)
    t = out[time_col]
    t05_i  = _imin(t.sub(0.5).abs())
    FI30_i = _imin(t.sub(30).abs())
    n_slow = max(1, len(out) - FI30_i)
    s_factor = max(1, n_slow // 200)
    return pd.concat([out.iloc[:t05_i],
                      out.iloc[t05_i:FI30_i:5],
                      out.iloc[FI30_i::s_factor]]).reset_index(drop=True)


def _ms_factor(fluorometer):
    """Multiplier: native time unit → milliseconds."""
    if fluorometer in ('Aquapen', 'HandyPEA'):
        return 0.001        # µs → ms
    if fluorometer == 'FL6000':
        return 1000.0       # s  → ms
    return 1.0              # MULTI-COLOR-PAM, OJIPImaging, PlantECG already in ms


def _axis_cfg(fluorometer: str) -> tuple[str, str, str, float, set[str], dict[str, tuple[float, float]]]:
    """Return (x_axis_col_name, x_unit_label, y_unit_label, xmin_for_plot, allowed_extensions, search_ranges)."""
    if fluorometer == 'MULTI-COLOR-PAM / Dual PAM (Heinz Walz GmbH)':
        return ('time/ms', 'Time (ms)', 'Fluorescence intensity (V)', 1e-2, {'.csv', '.CSV'},
                dict(FJ=(0.1, 10), FI=(10, 100), FP=(100, 1000)))
    if fluorometer == 'Aquapen':
        return ('time_us', 'Time (μs)', 'Fluorescence intensity (a.u.)', 1e-1, {'.txt'},
                dict(FJ=(100, 10000), FI=(10000, 100000), FP=(100000, 1000000)))
    if fluorometer == 'HandyPEA':
        return ('time_us', 'Time (μs)', 'Fluorescence intensity (a.u.)', 1e-1, {'.han', '.HAN'},
                dict(FJ=(100, 10000), FI=(10000, 100000), FP=(100000, 1000000)))
    if fluorometer == 'FL6000':
        return ('time_s', 'Time (s)', 'Fluorescence intensity (a.u.)', 1e-5, {'.txt'},
                dict(FJ=(1e-4, 0.01), FI=(0.01, 0.1), FP=(0.1, 1.0)))
    if fluorometer == 'OJIPImaging':
        return ('time_ms', 'Time (ms)', 'Fluorescence (norm.)', 1e-2, {'.xlsx'},
                dict(FJ=(0.1, 10), FI=(9, 100), FP=(100, 1000)))
    if fluorometer == 'PlantECG':
        return ('time_ms', 'Time (ms)', 'Fluorescence intensity (a.u.)', 1e-2, {'.csv', '.CSV'},
                dict(FJ=(0.1, 10), FI=(10, 100), FP=(100, 1000)))
    raise ValueError(f'Unknown fluorometer: {fluorometer}')


def _bg_correct(sf, x_col, data_cols, mode='auto', n=1, bckg_map=None):
    """Correct an AquaPen/FluorPen transient for the pre-illumination background.

    The first FluorPen timepoint (~11 µs) is a dark/background reading, not the
    O-step. Taking it as F0 inflates Fv/Fm and drops the F0 marker below the
    visible curve. This subtracts and/or drops the leading point(s) before F0
    is chosen — consistently for both the single-file and batch paths (the old
    hard-coded ``iloc[1:]`` only ever ran on the single-file path, so batch/wide
    FluorPen files kept the 11 µs point as F0).

    mode : 'auto' | 'subtract' | 'drop' | 'keep'
        auto     – subtract the instrument ``Bckg`` (from ``bckg_map``) when
                   available and drop the first point; with no known ``Bckg``,
                   just drop the first point (the historical behaviour).
        subtract – subtract the mean of the first ``n`` points from every point,
                   then drop those ``n`` points.
        drop     – drop the first ``n`` points, no subtraction.
        keep     – return unchanged (the pre-fix behaviour).
    n : int            number of leading background points (subtract / drop).
    bckg_map : dict[str, float] | None   per-column instrument background (auto).

    Returns (sf_corrected, bg_applied). ``bg_applied`` is True when a background
    value was subtracted, so the transient is now in background-subtracted units
    and the caller may substitute the instrument ``Fo`` for F0.
    """
    mode = (mode or 'auto').lower()
    n = max(0, int(n or 0))
    bckg_map = bckg_map or {}
    if mode == 'keep':
        return sf.reset_index(drop=True), False

    bg_applied = False
    if mode == 'subtract':
        k = max(1, n)
        for col in data_cols:
            bg = float(np.nanmean(sf[col].iloc[:k]))
            if np.isfinite(bg):
                sf[col] = sf[col] - bg
                bg_applied = True
        drop = k
    elif mode == 'drop':
        drop = max(1, n)
    else:  # auto
        for col in data_cols:
            bg = bckg_map.get(col)
            if bg is not None and np.isfinite(bg):
                sf[col] = sf[col] - float(bg)
                bg_applied = True
        drop = 1

    sf_out = sf.iloc[drop:].reset_index(drop=True) if drop > 0 else sf.reset_index(drop=True)
    return sf_out, bg_applied


def _basis_correction(values_in, values_out):
    """Describe how the analysis basis differs from the uploaded transient.

    Returns ``(drop, offset)`` such that
    ``values_out == values_in[drop:] - offset`` — i.e. the number of leading
    points removed and the constant background subtracted by ``_bg_correct``.
    Derived from the actual arrays (not from the mode string), so it cannot
    drift from what ``_bg_correct`` really did.

    The batch params pass reports these two scalars per curve so the browser
    can rebuild the exact transient the parameters were computed on (for the
    multi-curve plots and the curve sheets of the batch export) without
    shipping every transient back. Exporting the *uncorrected* upload next to
    background-subtracted FJ/FI/FM made every AquaPen value look off by the
    11 µs ``Bckg`` reading.
    """
    v_in = np.asarray(values_in, dtype=float)
    v_out = np.asarray(values_out, dtype=float)
    drop = max(0, len(v_in) - len(v_out))
    if len(v_out) == 0:
        return drop, 0.0
    diff = v_in[drop:drop + len(v_out)] - v_out
    diff = diff[np.isfinite(diff)]
    offset = float(np.median(diff)) if diff.size else 0.0
    return int(drop), (0.0 if abs(offset) < 1e-12 else offset)


def _fit_start_index(dn: pd.DataFrame, trim_first: int = 0) -> int:
    """First row index to include when fitting.

    Skips the leading row *and* any non-positive (pre-illumination) timepoints:
    MULTI-COLOR-PAM files carry a long baseline at t ≤ 0 ms, and both the
    log10(time) fitters and the geomspace evaluation grid require strictly
    positive time (log10 of ≤ 0 is nan/-inf, which crashes the spline fit and
    blanks the reconstruction). Aquapen/FL6000 loaders already drop t=0, so
    for them the first positive point is index 0 and this reduces to the old
    ``1 + trim_first`` behaviour. The user ``trim_first`` is applied on top.
    """
    t = np.asarray(dn.iloc[:, 0].values, dtype=float)
    pos = np.flatnonzero(t > 0)
    first_pos = int(pos[0]) if pos.size else 1
    return max(0, first_pos) + trim_first


def _fit_splines(double_norm_df: pd.DataFrame, x_col: str, kr: int,
                 trim_first: int = 0, trim_last: int = 0) -> tuple:
    """
    Spline-fit, smooth and compute derivatives for each sample column in double_norm_df.
    Returns (Raw_recon_DF, D1_DF, D2_DF, D3_DF, Resid_DF, Infl_DF, log_time_series).

    Gaussian smoothing sigma is adaptive: proportional to the number of data
    points so that short curves (e.g. 60-pt OJIPImaging) retain per-curve
    derivative structure, while long curves (≥200 pts) keep sigma=20 as before.

    trim_first / trim_last: exclude the first / last N data points from the
    spline fit (useful when the tail of OJIPImaging curves is poorly fitted).
    """
    dn = double_norm_df
    cols = dn.columns          # [time_col, file1, file2, ...]
    n_files = len(cols) - 1
    _t_start = _fit_start_index(dn, trim_first)
    _t_end   = len(dn) - trim_last if trim_last > 0 else len(dn)
    n_pts = _t_end - _t_start  # usable points after trim
    sigma = max(2, min(20, round(n_pts * 0.1)))
    # Adaptive knot reduction: for short curves (e.g. 60-pt OJIPImaging),
    # ensure at least ~12 total knots (~10 interior) so the cubic spline can
    # capture the multi-phase OJIP shape.  Long curves keep the user-chosen kr.
    effective_kr = max(1, min(kr, max(1, n_pts // 12)))

    log_time = pd.Series(
        np.geomspace(dn.iloc[_t_start:_t_start + 1, 0].values.astype(float)[0],
                     dn.iloc[_t_end - 1:_t_end, 0].values.astype(float)[0], num=n_pts),
        name=cols[0])

    Raw_recon_list, D1_list, D2_list, D3_list, Infl_list = [], [], [], [], []

    for i in range(1, n_files + 1):
        fname = cols[i]
        x = dn.iloc[_t_start:_t_end, 0].values
        y = dn.iloc[_t_start:_t_end, i].values
        knots = UnivariateSpline(x, x, s=0).get_knots()[::effective_kr]
        model = LSQUnivariateSpline(x, y, knots[1:-1], k=3)
        model.set_smoothing_factor(0.5)
        recon = gaussian_filter1d(model(log_time.values), sigma)
        d1 = gaussian_filter1d(np.gradient(recon), sigma)
        d2 = gaussian_filter1d(np.gradient(d1), sigma)
        d3 = gaussian_filter1d(np.gradient(d2), sigma)
        # D2 upward zero-crossings (used for visual markers on D2 chart)
        zc = np.where(np.diff(np.sign(d2)) > 0)[0]
        infl = pd.Series(log_time.values[zc]).reset_index(drop=True).rename(fname)
        Raw_recon_list.append(pd.Series(recon, name=fname))
        D1_list.append(pd.Series(d1, name=fname))
        D2_list.append(pd.Series(d2, name=fname))
        D3_list.append(pd.Series(d3, name=fname))
        Infl_list.append(infl)

    def _assemble(series_list, time_series, col_names):
        df = pd.concat([time_series] + series_list, axis=1)
        df.columns = col_names
        return df

    Raw_recon_DF = _assemble(Raw_recon_list, log_time, cols)
    D1_DF = _assemble(D1_list, log_time, cols)
    D2_DF = _assemble(D2_list, log_time, cols)
    D3_DF = _assemble(D3_list, log_time, cols)
    Infl_DF = pd.concat(Infl_list, axis=1)  # columns = sample names

    # Residuals (interpolate reconstructed→raw time axis)
    Resid_list = []
    for i in range(1, n_files + 1):
        interp = np.interp(np.array(dn.iloc[:, 0], dtype=float), np.array(log_time, dtype=float), np.array(Raw_recon_DF.iloc[:, i], dtype=float))
        Resid_list.append(pd.Series(np.array(dn.iloc[:, i], dtype=float) - interp, name=cols[i]))
    Resid_DF = pd.concat([dn.iloc[:, 0].reset_index(drop=True)] + Resid_list, axis=1)
    Resid_DF.columns = cols

    return Raw_recon_DF, D1_DF, D2_DF, D3_DF, Resid_DF, Infl_DF, log_time


def _fit_oj_polynomial(double_norm_df: pd.DataFrame, x_col: str, ms_factor: float,
                       oj_lo_ms: float = 0.5, oj_hi_ms: float = 5.0,
                       n_dense: int = 500, max_degree: int = 9) -> dict:
    """
    Fit a polynomial to the O-J region of double_norm data (0.5–5 ms by default).
    Inflection points = roots of d2 where d3 > 0 (Akinyemi et al. 2023).

    The polynomial degree adapts to the number of data points in the window:
    ``degree = min(max_degree, n_points - 2)`` so that sparse instruments
    (e.g. OJIPImaging with only 8 points in the O-J window) can still produce
    meaningful fits instead of returning empty.

    Returns {fname: {'poly_oj_time_ms': list, 'poly_oj_d2': list, 'poly_infl_ms': list}}.
    """
    dn = double_norm_df
    cols = dn.columns
    n_files = len(cols) - 1

    oj_lo = oj_lo_ms / ms_factor
    oj_hi = oj_hi_ms / ms_factor
    x_all = np.asarray(dn.iloc[:, 0].values, dtype=float)

    result: dict[str, dict] = {}
    for i in range(1, n_files + 1):
        fname = cols[i]
        y_all = np.array(pd.to_numeric(dn.iloc[:, i], errors='coerce'), dtype=float)

        mask  = (x_all >= oj_lo) & (x_all <= oj_hi) & np.isfinite(y_all)
        x_oj  = x_all[mask]
        y_oj  = y_all[mask]

        empty = {'poly_oj_time_ms': [], 'poly_oj_d2': [], 'poly_infl_ms': []}
        # Need at least 5 points for a meaningful polynomial with d2/d3 analysis
        if len(x_oj) < 5:
            result[fname] = empty
            continue

        # Adaptive degree: ensure we never exceed (n_points - 2) to avoid
        # overfitting, and cap at max_degree (default 9).
        degree = min(max_degree, len(x_oj) - 2)

        # Work in ms; normalise to [-1, 1] for numerical stability
        x_ms = x_oj * ms_factor
        xc   = (x_ms[0] + x_ms[-1]) / 2.0
        xs   = max((x_ms[-1] - x_ms[0]) / 2.0, 1e-12)
        x_n  = (x_ms - xc) / xs

        try:
            coeffs = np.polyfit(x_n, y_oj, degree)
        except Exception:
            result[fname] = empty
            continue

        p   = np.poly1d(coeffs)
        pd2 = p.deriv(2)
        pd3 = p.deriv(3)

        # Dense evaluation grid for smooth display
        x_dense_ms = np.linspace(x_ms[0], x_ms[-1], n_dense)
        x_dense_n  = (x_dense_ms - xc) / xs
        d2_dense   = pd2(x_dense_n)
        d3_dense   = pd3(x_dense_n)

        # Inflection points: zero-crossings of d2 where d3 > 0
        zc = np.where(np.diff(np.sign(d2_dense)))[0]
        inflections: list[float] = []
        for idx in zc:
            nxt = min(idx + 1, len(d3_dense) - 1)
            if (d3_dense[idx] + d3_dense[nxt]) / 2 > 0:
                t_infl = float(np.interp(
                    0,
                    [d2_dense[idx], d2_dense[min(idx + 1, len(d2_dense) - 1)]],
                    [x_dense_ms[idx], x_dense_ms[min(idx + 1, len(x_dense_ms) - 1)]],
                ))
                inflections.append(round(t_infl, 6))

        result[fname] = {
            'poly_oj_time_ms': [round(float(v), 6) for v in x_dense_ms],
            'poly_oj_d2':      [_safe(v) for v in d2_dense],
            'poly_infl_ms':    inflections,
        }
    return result


# ─── New FJ/FI detection fitting functions ──────────────────────────────────

def _fit_three_exponential(double_norm_df: pd.DataFrame, x_col: str,
                           ms_factor: float, n_dense: int = 500) -> dict:
    """Fit V(t) = A_OJ*(1-exp(-t/τ_OJ)) + A_JI*(1-exp(-t/τ_JI)) + A_IP*(1-exp(-t/τ_IP)).

    Three saturating exponentials decompose the OJIP rise into O-J, J-I, I-P
    kinetic phases (Boisvert, Joly & Carpentier 2006, FEBS J.).  Phase
    boundaries FJ and FI are identified at the rate-crossover points where
    the derivative of one component falls below the next.

    Returns ``{fname: {...}}`` or ``{fname: None}`` on fit failure.
    """
    dn   = double_norm_df
    cols = dn.columns
    x_all = np.asarray(dn.iloc[:, 0].values, dtype=float)

    def _three_exp(t, a1, tau1, a2, tau2, a3, tau3):
        return (a1 * (1.0 - np.exp(-t / tau1))
                + a2 * (1.0 - np.exp(-t / tau2))
                + a3 * (1.0 - np.exp(-t / tau3)))

    result: dict = {}
    for i in range(1, len(cols)):
        fname = cols[i]
        y_all = np.array(pd.to_numeric(dn.iloc[:, i], errors='coerce'), dtype=float)
        mask  = np.isfinite(y_all) & np.isfinite(x_all) & (x_all > 0)
        x_ms  = x_all[mask] * ms_factor
        y     = y_all[mask]

        if len(x_ms) < 8:
            result[fname] = None
            continue

        # Initial guesses and bounds
        p0 = [0.5, 0.5, 0.3, 5.0, 0.2, 50.0]
        bounds = ([0, 0.01, 0, 0.01, 0, 0.01],
                  [1.5, 500, 1.5, 500, 1.5, 500])
        try:
            popt, _ = curve_fit(_three_exp, x_ms, y, p0=p0, bounds=bounds,
                                maxfev=10000)
            a1, tau1, a2, tau2, a3, tau3 = popt

            # Enforce ordering: τ1 < τ2 < τ3 (swap if needed)
            params = sorted([(tau1, a1), (tau2, a2), (tau3, a3)])
            tau1, a1 = params[0]
            tau2, a2 = params[1]
            tau3, a3 = params[2]

            # Dense evaluation grid
            t_dense = np.geomspace(max(x_ms[0], 0.01), x_ms[-1], n_dense)
            fit_total = _three_exp(t_dense, a1, tau1, a2, tau2, a3, tau3)
            fit_oj = a1 * (1.0 - np.exp(-t_dense / tau1))
            fit_ji = a2 * (1.0 - np.exp(-t_dense / tau2))
            fit_ip = a3 * (1.0 - np.exp(-t_dense / tau3))

            # FJ/FI from rate crossovers: d(component)/dt
            rate_oj = (a1 / tau1) * np.exp(-t_dense / tau1)
            rate_ji = (a2 / tau2) * np.exp(-t_dense / tau2)
            rate_ip = (a3 / tau3) * np.exp(-t_dense / tau3)

            # FJ: where rate_oj falls below rate_ji
            diff_oj_ji = rate_oj - rate_ji
            zc_fj = np.where(np.diff(np.sign(diff_oj_ji)) < 0)[0]
            fj_ms = float(np.interp(0, [diff_oj_ji[zc_fj[0]], diff_oj_ji[zc_fj[0]+1]],
                                    [t_dense[zc_fj[0]], t_dense[zc_fj[0]+1]])) if len(zc_fj) > 0 else None

            # FI: where rate_ji falls below rate_ip
            diff_ji_ip = rate_ji - rate_ip
            zc_fi = np.where(np.diff(np.sign(diff_ji_ip)) < 0)[0]
            fi_ms = float(np.interp(0, [diff_ji_ip[zc_fi[0]], diff_ji_ip[zc_fi[0]+1]],
                                    [t_dense[zc_fi[0]], t_dense[zc_fi[0]+1]])) if len(zc_fi) > 0 else None

            # R² goodness of fit
            y_pred = _three_exp(x_ms, a1, tau1, a2, tau2, a3, tau3)
            ss_res = float(np.sum((y - y_pred)**2))
            ss_tot = float(np.sum((y - np.mean(y))**2))
            r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 0.0

            result[fname] = {
                'A_OJ': round(float(a1), 6), 'A_JI': round(float(a2), 6),
                'A_IP': round(float(a3), 6),
                'tau_OJ_ms': round(float(tau1), 4), 'tau_JI_ms': round(float(tau2), 4),
                'tau_IP_ms': round(float(tau3), 4),
                'fj_ms': round(fj_ms, 4) if fj_ms is not None else None,
                'fi_ms': round(fi_ms, 4) if fi_ms is not None else None,
                'fit_t_ms':  [round(float(v), 6) for v in t_dense],
                'fit_total': [_safe(v) for v in fit_total],
                'fit_oj':    [_safe(v) for v in fit_oj],
                'fit_ji':    [_safe(v) for v in fit_ji],
                'fit_ip':    [_safe(v) for v in fit_ip],
                'r2': round(r2, 6),
            }
        except Exception:
            result[fname] = None
    return result


def _fit_piecewise_linear(double_norm_df: pd.DataFrame, x_col: str,
                          ms_factor: float, n_dense: int = 500) -> dict:
    """Fit a piecewise-linear model to V(log₁₀(t)) with 3 optimised breakpoints.

    The OJIP transient in log-time is approximately piecewise-linear with
    four segments separated at FJ, FI, FP.  Breakpoint positions are
    optimised to minimise total squared residuals; per-segment slopes are
    solved analytically (LSQ) for each candidate breakpoint set.

    Returns ``{fname: {...}}`` or ``{fname: None}`` on failure.
    """
    from scipy.optimize import minimize

    dn   = double_norm_df
    cols = dn.columns
    x_all = np.asarray(dn.iloc[:, 0].values, dtype=float)

    def _pw_residual(breakpoints_log, x_log, y):
        """Sum-of-squares for 4 linear segments defined by 3 sorted breakpoints."""
        bp = np.sort(breakpoints_log)
        edges = np.concatenate([[x_log[0] - 0.01], bp, [x_log[-1] + 0.01]])
        ss = 0.0
        for seg in range(4):
            mask = (x_log >= edges[seg]) & (x_log < edges[seg + 1])
            if seg == 3:  # last segment includes endpoint
                mask = (x_log >= edges[seg]) & (x_log <= edges[seg + 1])
            xs = x_log[mask]
            ys = y[mask]
            if len(xs) < 2:
                ss += 1e6  # penalty for empty segments
                continue
            # Analytic LSQ line fit
            coeffs = np.polyfit(xs, ys, 1)
            ss += float(np.sum((ys - np.polyval(coeffs, xs))**2))
        return ss

    result: dict = {}
    for i in range(1, len(cols)):
        fname = cols[i]
        y_all = np.array(pd.to_numeric(dn.iloc[:, i], errors='coerce'), dtype=float)
        mask  = np.isfinite(y_all) & np.isfinite(x_all) & (x_all > 0)
        x_ms  = x_all[mask] * ms_factor
        y     = y_all[mask]

        if len(x_ms) < 8:
            result[fname] = None
            continue

        x_log = np.log10(np.clip(x_ms, 1e-6, None))

        # Initial breakpoint guesses in log10(ms)
        bp0 = np.array([np.log10(2.0), np.log10(30.0), np.log10(300.0)])
        # Clamp to data range
        bp0 = np.clip(bp0, x_log[1], x_log[-2])

        try:
            res = minimize(_pw_residual, bp0, args=(x_log, y),
                           method='Nelder-Mead',
                           options={'maxiter': 5000, 'xatol': 1e-4, 'fatol': 1e-8})
            bp_opt = np.sort(res.x)
            bp_ms  = 10.0 ** bp_opt  # convert back to ms

            # Compute per-segment slopes on optimal breakpoints
            edges = np.concatenate([[x_log[0] - 0.01], bp_opt, [x_log[-1] + 0.01]])
            slopes = []
            for seg in range(4):
                seg_mask = (x_log >= edges[seg]) & (x_log < edges[seg + 1])
                if seg == 3:
                    seg_mask = (x_log >= edges[seg]) & (x_log <= edges[seg + 1])
                xs = x_log[seg_mask]
                ys = y[seg_mask]
                if len(xs) >= 2:
                    slopes.append(round(float(np.polyfit(xs, ys, 1)[0]), 6))
                else:
                    slopes.append(None)

            # Build fitted piecewise curve on dense grid for plotting
            x_log_dense = np.linspace(x_log[0], x_log[-1], n_dense)
            y_dense = np.zeros(n_dense)
            for seg in range(4):
                seg_mask_d = (x_log_dense >= edges[seg]) & (x_log_dense < edges[seg + 1])
                if seg == 3:
                    seg_mask_d = (x_log_dense >= edges[seg]) & (x_log_dense <= edges[seg + 1])
                seg_mask_data = (x_log >= edges[seg]) & (x_log < edges[seg + 1])
                if seg == 3:
                    seg_mask_data = (x_log >= edges[seg]) & (x_log <= edges[seg + 1])
                xs_d = x_log[seg_mask_data]
                ys_d = y[seg_mask_data]
                if len(xs_d) >= 2:
                    coeffs = np.polyfit(xs_d, ys_d, 1)
                    y_dense[seg_mask_d] = np.polyval(coeffs, x_log_dense[seg_mask_d])

            t_dense_ms = 10.0 ** x_log_dense

            # R² goodness of fit
            y_pred_all = np.zeros_like(y)
            for seg in range(4):
                seg_mask_a = (x_log >= edges[seg]) & (x_log < edges[seg + 1])
                if seg == 3:
                    seg_mask_a = (x_log >= edges[seg]) & (x_log <= edges[seg + 1])
                xs_a = x_log[seg_mask_a]
                ys_a = y[seg_mask_a]
                if len(xs_a) >= 2:
                    y_pred_all[seg_mask_a] = np.polyval(np.polyfit(xs_a, ys_a, 1), xs_a)
            ss_res = float(np.sum((y - y_pred_all)**2))
            ss_tot = float(np.sum((y - np.mean(y))**2))
            r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 0.0

            result[fname] = {
                'breakpoints_ms': [round(float(v), 4) for v in bp_ms],
                'segment_slopes': slopes,
                'fit_t_ms':  [round(float(v), 6) for v in t_dense_ms],
                'fit_y':     [_safe(v) for v in y_dense],
                'r2': round(r2, 6),
            }
        except Exception:
            result[fname] = None
    return result


def _fit_d1_gaussians(D1_DF: pd.DataFrame, x_col: str, ms_factor: float,
                      n_dense: int = 500) -> dict:
    """Decompose D1 = dV/d(log₁₀ t) into 2–3 Gaussian peaks.

    The D1 curve of a typical OJIP transient shows 2–3 peaks corresponding
    to the O-J, J-I, and I-P rate maxima.  Fitting Gaussians in log₁₀(t_ms)
    space produces peak centres, widths, and amplitudes for each phase.  The
    valleys (local minima of the fitted sum) between adjacent peaks give the
    FJ and FI timings.

    Attempts 3 Gaussians first; falls back to 2 if the third is negligible
    (amplitude < 5 % of max) or if the 3-Gaussian fit fails.

    Returns ``{fname: {...}}`` or ``{fname: None}`` on failure.
    """
    t_all = np.asarray(D1_DF.iloc[:, 0].values, dtype=float)

    def _sum_gaussians(x, *params):
        n_g = len(params) // 3
        y = np.zeros_like(x, dtype=float)
        for g in range(n_g):
            a, c, s = params[3*g], params[3*g+1], params[3*g+2]
            y += a * np.exp(-(x - c)**2 / (2 * s**2))
        return y

    result: dict = {}
    for i in range(1, len(D1_DF.columns)):
        fname = D1_DF.columns[i]
        d1 = np.asarray(D1_DF.iloc[:, i].values, dtype=float)
        mask = np.isfinite(d1) & np.isfinite(t_all) & (t_all > 0)
        t_ms = t_all[mask] * ms_factor
        d1v  = d1[mask]

        if len(t_ms) < 8:
            result[fname] = None
            continue

        x_log = np.log10(np.clip(t_ms, 1e-6, None))
        x_dense = np.linspace(x_log[0], x_log[-1], n_dense)

        # Initial guesses: 3 Gaussians at ~O-J, ~J-I, ~I-P in log10(ms)
        d1_max = float(np.nanmax(d1v)) if np.any(d1v > 0) else 1.0
        p0_3 = [d1_max * 0.6, np.log10(0.3), 0.3,   # G1: O-J peak
                d1_max * 0.3, np.log10(3.0), 0.3,    # G2: J-I peak
                d1_max * 0.2, np.log10(30.0), 0.3]   # G3: I-P peak
        lb_3 = [0, x_log[0], 0.05] * 3
        ub_3 = [d1_max * 3, x_log[-1], 2.0] * 3

        fit_ok = False
        n_gaussians = 3

        try:
            popt, _ = curve_fit(_sum_gaussians, x_log, d1v, p0=p0_3,
                                bounds=(lb_3, ub_3), maxfev=10000)
            # Check if 3rd Gaussian is negligible
            amps = [abs(popt[0]), abs(popt[3]), abs(popt[6])]
            if amps[2] < 0.05 * max(amps):
                raise ValueError('Third Gaussian negligible')
            fit_ok = True
        except Exception:
            n_gaussians = 2
            # Fall back to 2 Gaussians
            p0_2 = [d1_max * 0.6, np.log10(0.3), 0.3,
                    d1_max * 0.3, np.log10(10.0), 0.5]
            lb_2 = [0, x_log[0], 0.05] * 2
            ub_2 = [d1_max * 3, x_log[-1], 2.0] * 2
            try:
                popt, _ = curve_fit(_sum_gaussians, x_log, d1v, p0=p0_2,
                                    bounds=(lb_2, ub_2), maxfev=10000)
                fit_ok = True
            except Exception:
                pass

        if not fit_ok:
            result[fname] = None
            continue

        # Sort Gaussians by centre position
        gauss_list = []
        for g in range(n_gaussians):
            gauss_list.append((popt[3*g+1], popt[3*g], popt[3*g+2]))  # (center, amp, sigma)
        gauss_list.sort(key=lambda x: x[0])

        # Dense evaluation
        fit_total = _sum_gaussians(x_dense, *popt)
        fit_components = []
        centers_ms, sigmas, amplitudes = [], [], []
        for center, amp, sigma in gauss_list:
            g_curve = amp * np.exp(-(x_dense - center)**2 / (2 * sigma**2))
            fit_components.append(g_curve)
            centers_ms.append(round(float(10**center), 4))
            sigmas.append(round(float(sigma), 4))
            amplitudes.append(round(float(amp), 6))

        # Find valleys (FJ, FI) as local minima of fitted sum between peaks
        valleys_ms = []
        for v in range(len(gauss_list) - 1):
            c1, c2 = gauss_list[v][0], gauss_list[v + 1][0]
            vmask = (x_dense >= c1) & (x_dense <= c2)
            if vmask.any():
                v_idx = np.argmin(fit_total[vmask])
                valleys_ms.append(round(float(10**x_dense[vmask][v_idx]), 4))

        fj_ms = valleys_ms[0] if len(valleys_ms) >= 1 else None
        fi_ms = valleys_ms[1] if len(valleys_ms) >= 2 else None

        # R²
        y_pred = _sum_gaussians(x_log, *popt)
        ss_res = float(np.sum((d1v - y_pred)**2))
        ss_tot = float(np.sum((d1v - np.mean(d1v))**2))
        r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 0.0

        t_dense_ms = [round(float(10**v), 6) for v in x_dense]
        entry = {
            'n_gaussians': n_gaussians,
            'centers_ms': centers_ms, 'sigmas': sigmas, 'amplitudes': amplitudes,
            'fj_ms': fj_ms, 'fi_ms': fi_ms,
            'fit_t_ms':  t_dense_ms,
            'fit_total': [_safe(v) for v in fit_total],
            'r2': round(r2, 6),
        }
        for g_idx, g_curve in enumerate(fit_components):
            entry[f'fit_g{g_idx+1}'] = [_safe(v) for v in g_curve]
        result[fname] = entry
    return result


def _select_d1_min_pos(d1_values, t_values, expect=None, after=None,
                       prom_frac: float = 0.15):
    """Choose one D1 local minimum (plateau) within a search window.

    D1 = dV/d(log t).  Local minima of D1 correspond to plateaus where the
    fluorescence rise rate is slowest — i.e. the J and I steps.  This is
    complementary to the D2 minimum approach: D2 minimums mark inflection
    points (curvature reversal), while D1 minima mark rate minima (plateaus).

    Uses the same prominence + log-time proximity scoring as
    ``_select_d2_min_pos()``.

    Returns ``(pos, confidence)``: *pos* is the positional index into the
    segment (−1 if unusable); *confidence* ∈ [0, 1].
    """
    d1 = np.asarray(d1_values, dtype=float)
    t  = np.asarray(t_values,  dtype=float)
    if d1.size == 0 or np.all(np.isnan(d1)):
        return -1, 0.0

    troughs, props = find_peaks(-d1, prominence=0)
    if troughs.size == 0:
        return int(np.nanargmin(d1)), 0.0

    proms = props['prominences']
    pmax  = float(proms.max()) or 1.0

    if expect is not None:
        _NOISE_FLOOR = 0.03
        keep  = proms >= _NOISE_FLOOR * pmax
        cand  = troughs[keep]
        cprom = proms[keep]

        if after is not None:
            mask = t[cand] > after
            if mask.any():
                cand, cprom = cand[mask], cprom[mask]

        if cand.size == 0:
            return int(np.nanargmin(d1)), 0.0

        _SIGMA = 0.5
        _ALPHA = 0.3
        log_t   = np.log10(np.clip(t[cand], 1e-12, None))
        log_exp = np.log10(max(float(expect), 1e-12))
        log_dist = np.abs(log_t - log_exp)
        proximity = np.exp(-log_dist**2 / (2 * _SIGMA**2))

        prom_norm = cprom / pmax
        score = _ALPHA * prom_norm + (1 - _ALPHA) * proximity
        j = int(np.argmax(score))

        cand_max = float(cprom.max()) or 1.0
        prom_conf = float(cprom[j] / cand_max)
        confidence = prom_conf * float(proximity[j])
        return int(cand[j]), confidence
    else:
        keep  = proms >= prom_frac * pmax
        cand  = troughs[keep]
        cprom = proms[keep]

        if after is not None:
            mask = t[cand] > after
            if mask.any():
                cand, cprom = cand[mask], cprom[mask]

        if cand.size == 0:
            return int(np.nanargmin(d1)), 0.0

        j = int(np.argmax(cprom))
        cand_max = float(cprom.max()) or 1.0
        return int(cand[j]), float(cprom[j] / cand_max)


def _select_d2_min_pos(d2_values, t_values, expect=None, after=None,
                       prom_frac: float = 0.15):
    """Choose one D2 local minimum (dip) within a search window, per-curve.

    A phase timing (FJ/FI/FP) marks a genuine deceleration dip — D2 declines
    and then rises again. The plain argmin of the window instead returns whatever
    is lowest, which on non-standard transients is often a value on a monotonic
    slope at the window edge, bleeding in from the neighbouring phase (e.g. a fast
    curve whose FP deceleration drags the FI window's minimum out to ~100 ms even
    though a real, shallower FI trough sits near 25 ms).

    Two selection modes:

    **When ``expect`` is given** (FJ, FI): a combined score balances prominence
    and proximity to the expected phase time.  The noise floor is lowered (3 %
    instead of ``prom_frac``) so weak-but-correctly-positioned troughs — e.g. the
    true J step at ~2 ms whose prominence is dwarfed by the nearby K step at
    ~0.3 ms — are not discarded.  A Gaussian proximity kernel in log₁₀-time
    (σ = 0.5 decades ≈ factor of 3) is combined with normalized prominence:

        score = α × prom_norm + (1 − α) × exp(−log_dist² / 2σ²)

    with α = 0.3 (prominence counts 30 %, proximity 70 %).  Confidence is the
    product of the prominence ratio and the proximity factor, so a trough that is
    the sole candidate but far from ``expect`` gets reduced confidence.

    **When ``expect`` is None** (FP): the original logic — prominence floor at
    ``prom_frac``, then the most prominent trough wins.

    In both modes:
      • ``after`` (a time) enforces the biological ordering FJ < FI < FP by
        dropping troughs at/before the previously-assigned phase.
      • Falls back to the plain minimum when the window has no interior trough.

    Returns (pos, confidence): pos is the positional index into the segment (−1
    if unusable); confidence ∈ [0, 1].
    """
    d2 = np.asarray(d2_values, dtype=float)
    t  = np.asarray(t_values,  dtype=float)
    if d2.size == 0 or np.all(np.isnan(d2)):
        return -1, 0.0

    troughs, props = find_peaks(-d2, prominence=0)
    if troughs.size == 0:
        # No interior trough: genuinely monotonic window — fall back to argmin.
        return int(np.nanargmin(d2)), 0.0

    proms = props['prominences']
    pmax  = float(proms.max()) or 1.0

    if expect is not None:
        # ── Weighted scoring: prominence × proximity ──────────────────────
        # Use a low noise floor so weak-but-near-expected troughs survive.
        _NOISE_FLOOR = 0.03
        keep  = proms >= _NOISE_FLOOR * pmax
        cand  = troughs[keep]
        cprom = proms[keep]

        if after is not None:
            mask = t[cand] > after
            if mask.any():
                cand, cprom = cand[mask], cprom[mask]

        if cand.size == 0:
            return int(np.nanargmin(d2)), 0.0

        # Gaussian proximity in log₁₀-time (σ = 0.5 decades).
        _SIGMA = 0.5
        _ALPHA = 0.3   # prominence weight (0.3 prom + 0.7 proximity)
        log_t   = np.log10(np.clip(t[cand], 1e-12, None))
        log_exp = np.log10(max(float(expect), 1e-12))
        log_dist = np.abs(log_t - log_exp)
        proximity = np.exp(-log_dist**2 / (2 * _SIGMA**2))

        prom_norm = cprom / pmax
        score = _ALPHA * prom_norm + (1 - _ALPHA) * proximity
        j = int(np.argmax(score))

        # Confidence: prominence ratio × proximity factor.
        cand_max = float(cprom.max()) or 1.0
        prom_conf = float(cprom[j] / cand_max)
        confidence = prom_conf * float(proximity[j])
        return int(cand[j]), confidence
    else:
        # ── No expected position (FP): most prominent trough wins ─────────
        keep  = proms >= prom_frac * pmax
        cand  = troughs[keep]
        cprom = proms[keep]

        if after is not None:
            mask = t[cand] > after
            if mask.any():
                cand, cprom = cand[mask], cprom[mask]

        if cand.size == 0:
            return int(np.nanargmin(d2)), 0.0

        j = int(np.argmax(cprom))
        cand_max = float(cprom.max()) or 1.0
        return int(cand[j]), float(cprom[j] / cand_max)


_DETECTION_METHODS = frozenset({
    'polynomial', 'd1_minima', 'three_exp', 'piecewise', 'gaussian_d1',
})


def _d2_zero_in_window(Infl_DF, fname, lo_native, hi_native, expect_native=None):
    """D2 zero-crossing (neg→pos) within a search window, closest to expected time.

    Returns the time in **native** units, or *None* if no crossing exists.
    """
    col = Infl_DF.get(fname)
    if col is None:
        return None
    zc = col.dropna().values
    cands = zc[(zc >= lo_native) & (zc <= hi_native)]
    if len(cands) == 0:
        return None
    if expect_native is not None and expect_native > 0 and len(cands) > 1:
        log_cands = np.log10(np.maximum(cands, 1e-12))
        log_exp = np.log10(max(float(expect_native), 1e-12))
        best = cands[int(np.argmin(np.abs(log_cands - log_exp)))]
    else:
        best = cands[0]
    return float(best)


def _d3_crosses_zero_in_window(D3_DF, fname, log_time_vals, lo_native, hi_native):
    """Check if D3 changes sign within [lo, hi], indicating a genuine D2 extremum.

    If D3 stays one-signed throughout the window, D2 is monotonic there and
    any reported "minimum" is just an argmin artefact, not a real inflection.
    """
    col = D3_DF.get(fname)
    if col is None:
        return False
    mask = (log_time_vals >= lo_native) & (log_time_vals <= hi_native)
    d3w = col.values[mask]
    if len(d3w) < 2:
        return False
    return bool(np.any(np.diff(np.sign(d3w)) != 0))


# Default log₁₀ half-width of the acceptance window around the fallback timing.
# At ±0.3 decades a 2 ms fallback accepts crossings in 1.0–4.0 ms;
# a 30 ms fallback accepts 15–60 ms.
_D2Z_MAX_LOG_DIST_DEFAULT = 0.3


def _d2z_near_expected(d2z_native, expected_ms, ms_factor,
                       max_log_dist=_D2Z_MAX_LOG_DIST_DEFAULT):
    """Return True if the D2 zero-crossing is within ±*max_log_dist* decades
    of *expected_ms*.  Returns False when *d2z_native* is None (no crossing)."""
    if d2z_native is None:
        return False
    d2z_ms = float(d2z_native) * ms_factor
    if d2z_ms <= 0 or expected_ms <= 0:
        return False
    return abs(np.log10(d2z_ms) - np.log10(expected_ms)) <= max_log_dist


def _find_fjfifp(D2_DF, D3_DF, x_col, ranges, file_names, Infl_DF,
                 fj_expect=None, fi_expect=None,
                 poly_oj=None, poly_oi=None, ms_factor=1.0,
                 method='d2_min',
                 D1_DF=None,
                 three_exp_results=None,
                 piecewise_results=None,
                 gaussian_d1_results=None,
                 allow_missing=False):
    """
    Identify FJ/FI/FP timings using one of several detection strategies.

    ``method`` selects the detection algorithm:

    - ``'d2_min'`` — prominence-ranked D2 local minima (default; used by
      spline/logspline/pchip).
    - ``'polynomial'`` — polynomial inflection points (Akinyemi et al. 2023).
    - ``'d1_minima'`` — D1 local minima (plateaus in dV/d(log t)).
    - ``'three_exp'`` — pre-computed 3-exponential rate crossovers.
    - ``'piecewise'`` — pre-computed piecewise-linear breakpoints.
    - ``'gaussian_d1'`` — pre-computed Gaussian D1 deconvolution valleys.

    All methods fall back to D2 minimum for FP (and for FJ/FI when the
    primary method fails).

    Returns eight objects: six pd.Series (FJ/FI/FP_deriv and _infl),
    ``conf`` (dict of three pd.Series), and ``method_extras`` (dict of
    per-curve method-specific visualisation data).
    """
    t = D2_DF[x_col]

    def range_idx(lo, hi):
        return _imin(t.sub(lo).abs()), _imin(t.sub(hi).abs())

    windows = {
        'FJ': range_idx(*ranges['FJ']),
        'FI': range_idx(*ranges['FI']),
        'FP': range_idx(*ranges['FP']),
    }
    expect_map = {'FJ': fj_expect, 'FI': fi_expect, 'FP': None}

    # ── Polynomial inflection helper (unchanged) ─────────────────────────
    def _pick_poly_infl(poly_dict, fname, expect_native, ms):
        if poly_dict is None:
            return None, 0.0
        entry = poly_dict.get(fname)
        if not entry:
            return None, 0.0
        infls = entry.get('poly_infl_ms', [])
        if not infls:
            return None, 0.0
        infls = np.array(infls, dtype=float)
        if expect_native is not None and ms > 0:
            expect_ms = float(expect_native) * ms
            log_dist = np.abs(np.log10(np.clip(infls, 1e-12, None))
                              - np.log10(max(expect_ms, 1e-12)))
            j = int(np.argmin(log_dist))
            conf = float(np.exp(-log_dist[j]**2 / (2 * 0.5**2)))
        else:
            j = 0
            conf = 0.5
        native_t = infls[j] / ms
        return native_t, conf

    # ── Helper: read pre-computed FJ/FI from a method results dict ───────
    def _read_precomputed(res_dict, fname, key, ms):
        """Read FJ or FI from a pre-computed results dict.

        Returns (native_time, confidence) or (None, 0.0).
        """
        if res_dict is None:
            return None, 0.0
        entry = res_dict.get(fname)
        if entry is None:
            return None, 0.0
        field = 'fj_ms' if key == 'FJ' else ('fi_ms' if key == 'FI' else None)
        if field is None:
            return None, 0.0
        val_ms = entry.get(field)
        if val_ms is None:
            return None, 0.0
        # Confidence from R² of the fit (rough proxy)
        r2 = entry.get('r2', 0.5)
        conf = max(0.0, min(1.0, float(r2)))
        return float(val_ms) / ms, conf

    def _read_piecewise(res_dict, fname, key, ms):
        """Read FJ/FI/FP from piecewise breakpoints."""
        if res_dict is None:
            return None, 0.0
        entry = res_dict.get(fname)
        if entry is None:
            return None, 0.0
        bp = entry.get('breakpoints_ms', [])
        idx = {'FJ': 0, 'FI': 1, 'FP': 2}.get(key)
        if idx is None or idx >= len(bp):
            return None, 0.0
        r2 = entry.get('r2', 0.5)
        conf = max(0.0, min(1.0, float(r2)))
        return float(bp[idx]) / ms, conf

    # ── D2 minimum fallback ───────────────────────────────────────────────
    def _d2_min_fallback(fname, key, prev_t, d2_col):
        lo, hi = windows[key]
        d2_seg = d2_col.loc[lo:hi]
        t_seg  = t.loc[lo:hi]
        pos, cf = _select_d2_min_pos(d2_seg.values, t_seg.values,
                                     expect=expect_map[key], after=prev_t)
        if pos < 0:
            if allow_missing:
                return float('nan'), 0.0
            raise ValueError(
                'Could not identify phase timing — check data integrity.')
        return float(t_seg.iloc[pos]), cf

    # ── Main loop ────────────────────────────────────────────────────────
    results = {k: [] for k in ('FJ', 'FI', 'FP')}
    confs   = {k: [] for k in ('FJ', 'FI', 'FP')}
    depths  = {k: [] for k in ('FJ', 'FI', 'FP')}
    method_extras: dict = {}

    for i in range(1, len(D2_DF.columns)):
        fname  = D2_DF.columns[i]
        d2_col = D2_DF.iloc[:, i]
        prev_t = None

        for key in ('FJ', 'FI', 'FP'):
            tv, cf = None, 0.0

            # ── Method-specific primary detection ────────────────────────
            if method == 'polynomial':
                poly_src = poly_oj if key == 'FJ' else (poly_oi if key == 'FI' else None)
                tv, cf = _pick_poly_infl(poly_src, fname, expect_map[key], ms_factor)

            elif method == 'd1_minima' and D1_DF is not None and key != 'FP':
                lo, hi = windows[key]
                d1_col = D1_DF.iloc[:, i]
                d1_seg = d1_col.loc[lo:hi]
                t_seg  = t.loc[lo:hi]
                pos, cf = _select_d1_min_pos(d1_seg.values, t_seg.values,
                                             expect=expect_map[key], after=prev_t)
                if pos >= 0:
                    tv = float(t_seg.iloc[pos])

            elif method == 'three_exp' and key != 'FP':
                tv, cf = _read_precomputed(three_exp_results, fname, key, ms_factor)

            elif method == 'piecewise':
                tv, cf = _read_piecewise(piecewise_results, fname, key, ms_factor)

            elif method == 'gaussian_d1' and key != 'FP':
                tv, cf = _read_precomputed(gaussian_d1_results, fname, key, ms_factor)

            # ── Ordering check + D2 minimum fallback ──────────────────────
            if tv is not None and prev_t is not None and tv <= prev_t:
                tv = None  # ordering violated → fall back

            if tv is None:
                tv, cf = _d2_min_fallback(fname, key, prev_t, d2_col)

            results[key].append(tv)
            confs[key].append(cf)
            prev_t = tv

            # D2 depth at the resolved trough time
            if np.isnan(tv):
                depths[key].append(float('nan'))
            else:
                lo_w, hi_w = windows[key]
                d2_seg_w = d2_col.loc[lo_w:hi_w]
                t_seg_w  = t.loc[lo_w:hi_w]
                _nearest = int(np.argmin(np.abs(t_seg_w.values - tv)))
                depths[key].append(float(d2_seg_w.iloc[_nearest]))

        # Store method-specific visualisation data per curve
        if method == 'three_exp' and three_exp_results:
            entry = three_exp_results.get(fname)
            if entry:
                method_extras[fname] = entry
        elif method == 'piecewise' and piecewise_results:
            entry = piecewise_results.get(fname)
            if entry:
                method_extras[fname] = entry
        elif method == 'gaussian_d1' and gaussian_d1_results:
            entry = gaussian_d1_results.get(fname)
            if entry:
                method_extras[fname] = entry

    FJ_deriv = pd.Series(results['FJ'], index=file_names)
    FI_deriv = pd.Series(results['FI'], index=file_names)
    FP_deriv = pd.Series(results['FP'], index=file_names)
    conf = {k: pd.Series(confs[k], index=file_names) for k in ('FJ', 'FI', 'FP')}
    d2_depths = {k: pd.Series(depths[k], index=file_names) for k in ('FJ', 'FI', 'FP')}

    def nearest_inflect(deriv_ser):
        """First D2 upward zero-crossing after the D2 minimum (fallback for FP)."""
        result = {}
        for col, trough_t in deriv_ser.items():
            cands = Infl_DF[col][Infl_DF[col] > trough_t]
            result[col] = float(cands.min()) if not cands.empty else np.nan
        return pd.Series(result)

    def _poly_inflect(poly_dict, expect_native, file_names):
        """Inflection timing from local polynomial fit (Zavrel et al. 2026).

        Uses D2=0 roots with D3>0 from _fit_oj_polynomial(), selecting the
        one closest in log-space to the expected timing.
        """
        result = {}
        for fname in file_names:
            tv, _ = _pick_poly_infl(poly_dict, fname, expect_native, ms_factor)
            result[fname] = tv if tv is not None else np.nan
        return pd.Series(result)

    # FJ/FI inflection: local polynomial (Zavrel et al. 2026 method)
    # FP: D2 zero-crossing only — FP is a peak (local max), not an inflection
    # point, so the D2=0/D3>0 polynomial filter doesn't apply.
    FJ_infl = (_poly_inflect(poly_oj, fj_expect, file_names)
               if poly_oj else nearest_inflect(FJ_deriv))
    FI_infl = (_poly_inflect(poly_oi, fi_expect, file_names)
               if poly_oi else nearest_inflect(FI_deriv))
    FP_infl = nearest_inflect(FP_deriv)

    return (FJ_deriv, FI_deriv, FP_deriv,
            FJ_infl, FI_infl, FP_infl,
            conf, method_extras, d2_depths)


def _compute_jip_params(F0, FM, FK, F50, FJ, FI):
    """Single source of truth for all JIP-test parameters.

    Accepts scalar floats or pd.Series.  NaN inputs propagate naturally:
    if FJ is NaN then VJ, PSIE0, TR0RC etc. are all NaN — intentional when
    landmarks are missing (``allow_missing`` mode).
    """
    FV      = FM - F0
    FVFM    = FV / FM
    M0      = 4 * (FK - F50) / FV
    VJ      = (FJ - F0) / FV
    VI      = (FI - F0) / FV
    OJ      = FJ - F0
    JI      = FI - FJ
    IP      = FM - FI
    PSIE0   = 1 - VJ
    PSIR0   = 1 - VI
    DELTAR0 = PSIR0 / PSIE0
    PHIE0   = FVFM * PSIE0
    PHIR0   = FVFM * PSIR0
    TR0RC   = M0 / VJ
    ABSRC   = TR0RC / FVFM
    ET0RC   = TR0RC * PSIE0
    RE0RC   = TR0RC * PSIR0
    DI0RC   = ABSRC - TR0RC
    return dict(FV=FV, FVFM=FVFM, M0=M0, VJ=VJ, VI=VI,
                OJ=OJ, JI=JI, IP=IP,
                PSIE0=PSIE0, PSIR0=PSIR0, DELTAR0=DELTAR0,
                PHIE0=PHIE0, PHIR0=PHIR0,
                TR0RC=TR0RC, ABSRC=ABSRC, ET0RC=ET0RC,
                RE0RC=RE0RC, DI0RC=DI0RC)


def _calc_areas_fm_timing(Summary_file, data_cols, FJ_idx, FI_idx, ms_factor,
                          F50ms_idx, F100ms_idx, F200ms_idx, F300ms_idx):
    """
    Compute complementary areas (OJ, JI, IP, OP) and FM timing per sample.
    Returns (AREAOJ, AREAJI, AREAIP, AREAOP, FM_timings_series) as pd.Series indexed by data_cols.

    ``FJ_idx`` / ``FI_idx`` may be a single int (same timing for every sample) or
    a dict / ``pd.Series`` keyed by column name (per-sample timings, which is
    what the detection modes produce).

    The complementary-area ceiling is the real FM, i.e. ``y.iloc[:Fm_idx + 1]``.
    It used to be ``y.iloc[:Fm_idx]``, which is end-exclusive and therefore left
    the FM row itself out, putting the ceiling at the highest sample *before* FM.
    That also made these areas disagree with the browser-side ``areaAbove()``
    in js_OJIP.js, which has always used the real FM.
    """
    aoj, aji, aip, aop, fm_t = [], [], [], [], {}

    def _per_col(v, col):
        """Scalar index, or the entry for *col* when a per-sample mapping.
        Returns None when the landmark is missing (allow_missing mode)."""
        if v is None:
            return None
        if isinstance(v, (dict, pd.Series)):
            val = v[col]
            return None if val is None else int(cast(float, val))
        return int(v)

    for i, col in enumerate(data_cols, start=1):
        FJ_i = _per_col(FJ_idx, col)
        FI_i = _per_col(FI_idx, col)
        F50ms_v = Summary_file.iloc[F50ms_idx, i]
        F100ms_v = Summary_file.iloc[F100ms_idx, i]
        F200ms_v = Summary_file.iloc[F200ms_idx, i]
        F300ms_v = Summary_file.iloc[F300ms_idx, i]

        if float(F100ms_v) < float(F50ms_v):
            Fm_val = Summary_file.iloc[F100ms_idx:, i].max()
            Fm_idx = _imin(Summary_file.iloc[F100ms_idx:, i].sub(Fm_val).abs())
            if float(F200ms_v) < float(F100ms_v):
                Fm_val = Summary_file.iloc[F200ms_idx:, i].max()
                Fm_idx = _imin(Summary_file.iloc[F200ms_idx:, i].sub(Fm_val).abs())
                if float(F300ms_v) < float(F200ms_v):
                    Fm_val = Summary_file.iloc[F300ms_idx:, i].max()
                    Fm_idx = _imin(Summary_file.iloc[F300ms_idx:, i].sub(Fm_val).abs())
        else:
            Fm_val = Summary_file.iloc[F50ms_idx:, i].max()
            Fm_idx = _imin(Summary_file.iloc[F50ms_idx:, i].sub(Fm_val).abs())

        fm_t[col] = float(Summary_file.iloc[Fm_idx, 0]) * ms_factor

        x = Summary_file.iloc[:, 0] * ms_factor   # convert to ms so areas are in [ms × F]
        y = Summary_file.iloc[:, i]
        # Ceiling = the real FM: the slice must INCLUDE the FM row (end-inclusive).
        Fm_end = int(Fm_idx) + 1
        FM_raw = y.iloc[:Fm_end].max()

        if FJ_i is not None and FI_i is not None:
            aoj.append(max(x.iloc[:FJ_i]) * FM_raw - _trapz(y.iloc[:FJ_i], x.iloc[:FJ_i]))
            aji.append((max(x.iloc[FJ_i:FI_i]) - min(x.iloc[FJ_i:FI_i])) * FM_raw
                       - _trapz(y.iloc[FJ_i:FI_i], x.iloc[FJ_i:FI_i]))
            aip.append((max(x.iloc[FI_i:Fm_end]) - min(x.iloc[FI_i:Fm_end])) * FM_raw
                       - _trapz(y.iloc[FI_i:Fm_end], x.iloc[FI_i:Fm_end]))
        else:
            aoj.append(float('nan'))
            aji.append(float('nan'))
            aip.append(float('nan'))
        aop.append(max(x.iloc[:Fm_end]) * FM_raw - _trapz(y.iloc[:Fm_end], x.iloc[:Fm_end]))

    return (pd.Series(aoj, index=data_cols), pd.Series(aji, index=data_cols),
            pd.Series(aip, index=data_cols), pd.Series(aop, index=data_cols),
            pd.Series(fm_t))


# ─── O-J densify model fitters ───────────────────────────────────────────
# Each returns (predict_fn, fit_info_dict) or raises RuntimeError/ValueError.

def _fit_oj_exponential(t_oj, y_oj, params):
    """F(t) = A * (1 - exp(-t/tau)).  The p=0 (separate PSII units) case."""
    tau_ms = params.get('tau_ms') if params else None

    def _model(t, A, tau):
        return A * (1.0 - np.exp(-t / tau))

    if tau_ms is not None and tau_ms > 0:
        def _fixed(t, A):
            return A * (1.0 - np.exp(-t / tau_ms))
        popt, _ = curve_fit(_fixed, t_oj, y_oj,
                            p0=[0.5], bounds=([0.01], [2.0]), maxfev=2000)
        A_fit, tau_fit = float(popt[0]), float(tau_ms)
    else:
        popt, _ = curve_fit(_model, t_oj, y_oj, p0=[0.5, 1.0],
                            bounds=([0.01, 0.01], [2.0, 50.0]), maxfev=2000)
        A_fit, tau_fit = float(popt[0]), float(popt[1])

    def predict(t):
        return _model(t, A_fit, tau_fit)

    return predict, {'model': 'exponential',
                     'tau_ms': round(tau_fit, 4), 'A': round(A_fit, 4)}


def _fit_oj_biexponential(t_oj, y_oj, params):
    """F(t) = A1*(1-exp(-t/tau1)) + A2*(1-exp(-t/tau2)).

    Phenomenological two-component O-J rise (fast ~0.3 ms, slow ~2 ms).
    """
    params = params or {}
    tau1_user = params.get('tau1_ms')
    tau2_user = params.get('tau2_ms')

    def _model(t, A1, tau1, A2, tau2):
        return A1 * (1.0 - np.exp(-t / tau1)) + A2 * (1.0 - np.exp(-t / tau2))

    if (tau1_user and tau1_user > 0) and (tau2_user and tau2_user > 0):
        def _fixed(t, A1, A2):
            return _model(t, A1, tau1_user, A2, tau2_user)
        popt, _ = curve_fit(_fixed, t_oj, y_oj, p0=[0.3, 0.3],
                            bounds=([0.001, 0.001], [2.0, 2.0]), maxfev=3000)
        A1_fit, A2_fit = float(popt[0]), float(popt[1])
        tau1_fit, tau2_fit = float(tau1_user), float(tau2_user)
    else:
        popt, _ = curve_fit(_model, t_oj, y_oj, p0=[0.3, 0.3, 0.3, 2.0],
                            bounds=([0.001, 0.01, 0.001, 0.1],
                                    [2.0, 5.0, 2.0, 50.0]), maxfev=5000)
        A1_fit, tau1_fit, A2_fit, tau2_fit = [float(v) for v in popt]

    # Canonical order: tau1 < tau2
    if tau1_fit > tau2_fit:
        A1_fit, tau1_fit, A2_fit, tau2_fit = A2_fit, tau2_fit, A1_fit, tau1_fit

    def predict(t):
        return _model(t, A1_fit, tau1_fit, A2_fit, tau2_fit)

    return predict, {'model': 'biexponential',
                     'A1': round(A1_fit, 4), 'tau1_ms': round(tau1_fit, 4),
                     'A2': round(A2_fit, 4), 'tau2_ms': round(tau2_fit, 4)}


def _fit_oj_connectivity(t_oj, y_oj, params):
    """Joliot connectivity model (exciton-radical-pair equilibrium).

    C(t)     = 1 - exp(-k_L * t)             # fraction closed RCs
    C_eff(t) = C(t) * exp(-k_ox * t)         # with QA⁻ reoxidation
    V(t)     = C_eff*(1-p) / (1 - p*C_eff)   # relative variable fluorescence
    F(t)     = A * V(t)

    Ref: Guo et al. 2024, Plants 13(3):452; Joliot & Joliot 1964.
    When p=0, k_ox=0 this degenerates to the simple exponential.
    k_ox defaults to 0 (fixed) — negligible in the short O-J window.
    """
    params = params or {}
    p_user   = params.get('p')
    kL_user  = params.get('k_L')
    kox_user = params.get('k_ox', 0.0)  # default fixed at 0

    def _vt(t, k_L, p, k_ox):
        C = 1.0 - np.exp(-k_L * t)
        C_eff = C * np.exp(-k_ox * t)
        denom = 1.0 - p * C_eff
        denom = np.where(np.abs(denom) < 1e-12, 1e-12, denom)
        return C_eff * (1.0 - p) / denom

    def _model(t, A, k_L, p, k_ox):
        return A * _vt(t, k_L, p, k_ox)

    # Build free/fixed parameter sets:  [A, k_L, p, k_ox]
    p0_all = [0.5, 2.0, 0.4, 0.0]
    lo_all = [0.01, 0.1, 0.0, 0.0]
    hi_all = [2.0, 50.0, 0.85, 5.0]
    param_names = ['A', 'k_L', 'p', 'k_ox']

    fixed = {}
    if kox_user is not None:
        fixed['k_ox'] = float(kox_user)
    if p_user is not None:
        fixed['p'] = float(p_user)
    if kL_user is not None:
        fixed['k_L'] = float(kL_user)

    free_idx = [i for i, n in enumerate(param_names) if n not in fixed]

    if not free_idx:
        # Everything fixed — just fit A
        free_idx = [0]
        fixed.pop('A', None)

    free_p0 = [p0_all[i] for i in free_idx]
    free_lo = [lo_all[i] for i in free_idx]
    free_hi = [hi_all[i] for i in free_idx]

    def _partial(t, *free_vals):
        vals = list(p0_all)
        for i, fi in enumerate(free_idx):
            vals[fi] = free_vals[i]
        for name, fv in fixed.items():
            vals[param_names.index(name)] = fv
        return _model(t, *vals)

    popt, _ = curve_fit(_partial, t_oj, y_oj, p0=free_p0,
                        bounds=(free_lo, free_hi), maxfev=5000)

    all_vals = list(p0_all)
    for i, fi in enumerate(free_idx):
        all_vals[fi] = float(popt[i])
    for name, fv in fixed.items():
        all_vals[param_names.index(name)] = fv
    A_fit, kL_fit, p_fit, kox_fit = all_vals

    def predict(t):
        return _model(t, A_fit, kL_fit, p_fit, kox_fit)

    return predict, {'model': 'connectivity',
                     'A': round(A_fit, 4), 'k_L': round(kL_fit, 4),
                     'p': round(p_fit, 4), 'k_ox': round(kox_fit, 4)}


def _fit_oj_linear(t_oj, y_oj, params):
    """F(t) = a + b*t.  Simple linear extrapolation through the O-J rise."""
    coeffs = np.polyfit(t_oj, y_oj, 1)  # [slope, intercept]
    slope, intercept = float(coeffs[0]), float(coeffs[1])

    def predict(t):
        return intercept + slope * np.asarray(t, dtype=float)

    return predict, {'model': 'linear',
                     'slope': round(slope, 6), 'intercept': round(intercept, 6)}


_OJ_FITTERS = {
    'exponential':   _fit_oj_exponential,
    'biexponential': _fit_oj_biexponential,
    'connectivity':  _fit_oj_connectivity,
    'linear':        _fit_oj_linear,
}


def _oj_densify(x_log, y, fj_hi_log,
                model='exponential', model_params=None, synth_weight=0.3):
    """Inject model-based synthetic points into sparse O-J gaps.

    Fits the selected model to double-normalised O-J data and generates
    synthetic fill points within any gap > 0.5 decades.  Synthetic points
    are assigned a reduced weight for the downstream LSQ spline fit.

    Models: 'exponential' (default), 'biexponential', 'connectivity', 'linear'.

    Returns
    -------
    (x_aug, y_aug, w_aug, fit_info)
    fit_info is a dict with 'model' key + fitted params, or None.
    """
    GAP_THRESH = 0.5          # decades
    FILL_STEP  = 0.1          # decades between synthetic points

    oj_mask = x_log <= fj_hi_log
    if oj_mask.sum() < 3:
        return x_log, y, np.ones(len(x_log)), None

    oj_x = x_log[oj_mask]
    gaps = np.diff(oj_x)
    big_gaps = np.where(gaps > GAP_THRESH)[0]
    if len(big_gaps) == 0:
        return x_log, y, np.ones(len(x_log)), None

    t_oj = 10.0 ** oj_x
    y_oj = y[oj_mask]
    params = model_params or {}

    fitter = _OJ_FITTERS.get(model, _fit_oj_exponential)
    try:
        predict_fn, fit_info = fitter(t_oj, y_oj, params)
    except (RuntimeError, ValueError):
        # Fallback to exponential if the selected model fails
        if model != 'exponential':
            try:
                predict_fn, fit_info = _fit_oj_exponential(
                    t_oj, y_oj, {'tau_ms': params.get('tau_ms')})
                fit_info['_fallback'] = True
                fit_info['_original_model'] = model
            except (RuntimeError, ValueError):
                return x_log, y, np.ones(len(x_log)), None
        else:
            return x_log, y, np.ones(len(x_log)), None

    # Generate synthetic fill points in each gap
    fill_x_log = []
    for gi in big_gaps:
        lo_g, hi_g = oj_x[gi], oj_x[gi + 1]
        n_fill = max(1, int(np.round((hi_g - lo_g) / FILL_STEP)) - 1)
        fill_x_log.append(np.linspace(lo_g, hi_g, n_fill + 2)[1:-1])
    fill_x_log = np.concatenate(fill_x_log)

    if len(fill_x_log) == 0:
        return x_log, y, np.ones(len(x_log)), fit_info

    fill_t = 10.0 ** fill_x_log
    fill_y = predict_fn(fill_t)

    x_aug = np.concatenate([x_log, fill_x_log])
    y_aug = np.concatenate([y, fill_y])
    w_aug = np.concatenate([np.ones(len(x_log)),
                            np.full(len(fill_x_log), synth_weight)])
    order = np.argsort(x_aug)
    return x_aug[order], y_aug[order], w_aug[order], fit_info


def _balance_knot_density(x_log, knots_log, lo, hi,
                          density_ratio=5.0, min_sep=0.15, max_extra=4):
    """Insert interior knots in intervals with disproportionately high data density.

    After initial placement (uniform/hybrid/quantile), some intervals may contain
    far more data points than others -- especially the first interval on high-
    frequency instruments (HandyPEA: ~1600 points in 0.42 log-decades).
    LSQUnivariateSpline has no interior constraint in such intervals, causing
    overfitting.

    Algorithm:
    1. Build interval boundaries: [lo, knot_1, knot_2, ..., knot_n, hi]
    2. Count data points per interval
    3. Compute average density (points per log-decade)
    4. For intervals with > density_ratio x average: insert 1-2 quantile knots
    5. Respect min_sep from existing knots (Schoenberg-Whitney)
    """
    knots_sorted = np.sort(np.asarray(knots_log, dtype=float))
    boundaries = np.concatenate([[lo], knots_sorted, [hi]])
    counts = np.array([np.sum((x_log >= boundaries[i]) & (x_log < boundaries[i + 1]))
                       for i in range(len(boundaries) - 1)])
    widths = np.diff(boundaries)
    widths[widths <= 0] = 1e-9
    densities = counts / widths
    avg_density = len(x_log) / (hi - lo) if hi > lo else 1.0

    extra = []
    for i in range(len(densities)):
        if densities[i] > density_ratio * avg_density and counts[i] > 20:
            mask = (x_log >= boundaries[i]) & (x_log < boundaries[i + 1])
            if np.sum(mask) > 10:
                qs = np.quantile(x_log[mask], [0.33, 0.67])
                for q in qs:
                    all_k = np.concatenate([knots_sorted, extra]) if extra else knots_sorted
                    if len(all_k) == 0 or np.min(np.abs(all_k - q)) >= min_sep:
                        extra.append(q)
                    if len(extra) >= max_extra:
                        break
        if len(extra) >= max_extra:
            break

    if extra:
        return np.sort(np.concatenate([knots_sorted, extra]))
    return knots_sorted


@overload
def _extend_boundary(x, y, n_ext: int = ..., w: None = ...) -> tuple[np.ndarray, np.ndarray]: ...
@overload
def _extend_boundary(x, y, n_ext: int = ..., *, w: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]: ...
def _extend_boundary(x, y, n_ext=2, w=None):
    """Add virtual points at both boundaries via linear extrapolation.

    Pushes the spline boundary knots beyond the real data range so that
    derivatives evaluated within the original range are interior values,
    free from boundary knot instability (quintic k=5 multiplicity-6).
    """
    dx_lo = x[1] - x[0]
    slope_lo = (y[1] - y[0]) / dx_lo if dx_lo != 0 else 0.0
    x_lo = x[0] - np.arange(n_ext, 0, -1) * dx_lo
    y_lo = y[0] - slope_lo * np.arange(n_ext, 0, -1) * dx_lo

    dx_hi = x[-1] - x[-2]
    slope_hi = (y[-1] - y[-2]) / dx_hi if dx_hi != 0 else 0.0
    x_hi = x[-1] + np.arange(1, n_ext + 1) * dx_hi
    y_hi = y[-1] + slope_hi * np.arange(1, n_ext + 1) * dx_hi

    x_ext = np.concatenate([x_lo, x, x_hi])
    y_ext = np.concatenate([y_lo, y, y_hi])

    if w is not None:
        w_ext = np.concatenate([np.ones(n_ext), w, np.ones(n_ext)])
        return x_ext, y_ext, w_ext

    return x_ext, y_ext


def _refine_knots_adaptive(x_data, y_data, knots_log, k, w=None,
                           min_run=4, bias_frac=0.005,
                           max_extra=4, min_sep=0.15):
    """Two-pass adaptive knot refinement for LSQ splines.

    Fits an initial spline, then detects regions where the fit
    systematically misses the data (runs of consecutive same-sign
    residuals exceeding a bias threshold).  Additional knots are
    inserted at the centres of the worst bias regions and the spline
    is refit.

    Parameters
    ----------
    x_data, y_data : array-like
        Data coordinates (log10-time and double-normalised fluorescence).
    knots_log : array-like
        Initial interior knots in log10 space.
    k : int
        Spline degree (5 for quintic).
    w : array-like or None
        Optional weights (e.g. from oj_densify).
    min_run : int
        Minimum consecutive same-sign residuals to qualify as a bias run.
    bias_frac : float
        Minimum mean |residual| of a run as a fraction of the y-span.
    max_extra : int
        Maximum number of additional knots to insert.
    min_sep : float
        Minimum separation (decades) between a new knot and any
        existing knot or the data boundaries.

    Returns
    -------
    model : LSQUnivariateSpline
        The (possibly refined) spline.
    knots_used : ndarray
        Interior knots actually used.
    refined : bool
        True if refinement was applied.
    """
    knots_log = np.asarray(knots_log, dtype=float)
    x_data = np.asarray(x_data, dtype=float)
    y_data = np.asarray(y_data, dtype=float)

    if w is not None:
        model = LSQUnivariateSpline(x_data, y_data, knots_log, k=k, w=w)
    else:
        model = LSQUnivariateSpline(x_data, y_data, knots_log, k=k)

    # --- residual analysis at real data points only ---
    # When weights are provided (oj_densify), restrict the analysis to
    # points with full weight (w >= 1.0).  Synthetic fill points have
    # reduced weight and model-predicted values; including them would
    # misread the O-J fill as systematic bias and cause overfitting.
    if w is not None:
        w_arr = np.asarray(w, dtype=float)
        real_mask = w_arr >= 1.0
        x_real = x_data[real_mask]
        y_real = y_data[real_mask]
    else:
        x_real = x_data
        y_real = y_data
    resid = y_real - model(x_real)
    y_span = float(np.ptp(y_real)) or 1.0
    threshold = bias_frac * y_span

    # Detect runs of consecutive same-sign residuals
    signs = np.sign(resid)
    candidates = []  # (mean_abs_resid, median_x)
    run_start = 0
    for j in range(1, len(signs) + 1):
        if j == len(signs) or signs[j] != signs[run_start]:
            run_len = j - run_start
            if run_len >= min_run:
                run_resid = resid[run_start:j]
                mean_abs = float(np.mean(np.abs(run_resid)))
                if mean_abs >= threshold:
                    median_x = float(np.median(x_real[run_start:j]))
                    candidates.append((mean_abs, median_x))
            if j < len(signs):
                run_start = j

    if not candidates:
        return model, knots_log, False

    # Sort by severity (worst bias first), take up to max_extra
    candidates.sort(key=lambda c: c[0], reverse=True)

    lo = float(x_data[0])
    hi = float(x_data[-1])
    all_knots = sorted(knots_log.tolist())
    new_knots = []

    for _, cx in candidates:
        if len(new_knots) >= max_extra:
            break
        # Boundary check
        if cx - lo < min_sep or hi - cx < min_sep:
            continue
        # Separation check against existing + already-added knots
        combined = all_knots + new_knots
        if any(abs(cx - ek) < min_sep for ek in combined):
            continue
        # Schoenberg-Whitney: total interior knots < n_data - k
        if len(knots_log) + len(new_knots) + 1 >= len(x_data) - k:
            break
        new_knots.append(cx)

    if not new_knots:
        return model, knots_log, False

    augmented = np.sort(np.concatenate([knots_log, np.array(new_knots)]))
    if w is not None:
        model_ref = LSQUnivariateSpline(x_data, y_data, augmented, k=k, w=w)
    else:
        model_ref = LSQUnivariateSpline(x_data, y_data, augmented, k=k)
    return model_ref, augmented, True


def _fit_splines_log(double_norm_df: pd.DataFrame, x_col: str,
                     n_interior_knots: int = 10,
                     trim_first: int = 0, trim_last: int = 0,
                     knot_placement: str = 'hybrid',
                     oj_densify: bool = False,
                     oj_model: str = 'exponential',
                     oj_model_params: 'dict | None' = None) -> tuple:
    """
    Like _fit_splines but fits in log10(time) space.

    Knots are placed uniformly in log10 space so that each OJIP phase
    (O-J, J-I, I-P, P-decline) receives equal spline flexibility regardless
    of the linear-time density of the data points.  This greatly improves
    reconstruction quality for logarithmically-sampled instruments such as
    OJIPImaging (60 points over 0.1–2900 ms).

    A QUINTIC (k=5) spline is used so the analytic 2nd derivative is a smooth
    cubic and the 3rd derivative a smooth quadratic.  A cubic (k=3) spline would
    give a piecewise-LINEAR D2 and a piecewise-CONSTANT D3 — the latter renders
    as a visible staircase no matter how dense the evaluation grid, because the
    underlying function really is a step function.

    Two numerical safeguards keep the high-order derivatives realistic,
    especially in the tail used for FP detection:
      1. Interior knots are spread across the FULL log range (not pushed up
         against the first/last data point), so the boundary intervals stay wide
         and their derivatives don't explode.
      2. Derivatives are evaluated STRICTLY INSIDE the boundary knots.  Those
         knots sit at the data extremes with multiplicity k+1, and evaluating a
         high-order derivative exactly on them yields a huge numerical spike
         (order 1e13) that would otherwise hijack the FP D2-minimum search.

    trim_first / trim_last: exclude the first / last N data points from the
    spline fit (useful when the tail of OJIPImaging curves is poorly fitted).

    Returns an 8-tuple: the same 7 elements as _fit_splines, plus
    densify_info (dict mapping fname → fit_info when oj_densify is used).
    """
    dn = double_norm_df
    cols = dn.columns
    n_files = len(cols) - 1
    _t_start = _fit_start_index(dn, trim_first)
    _t_end   = len(dn) - trim_last if trim_last > 0 else len(dn)
    n_fit = _t_end - _t_start

    # Quintic where enough points support it; degrade for very short curves so
    # LSQUnivariateSpline always has k+1 points and valid derivative orders.
    k = 5 if n_fit >= 12 else (3 if n_fit >= 5 else max(1, n_fit - 2))
    # Cap interior knots so every knot interval keeps data (Schoenberg-Whitney).
    n_knots = max(1, min(n_interior_knots, n_fit // (k + 2)))

    x_fit = dn.iloc[_t_start:_t_end, 0].values.astype(float)
    x_log = np.log10(x_fit)
    lo, hi = float(x_log[0]), float(x_log[-1])

    # Interior knot placement (safeguard 1).
    HYBRID_GAP = 0.3   # decades — gap threshold triggering hybrid crossover

    if knot_placement == 'uniform':
        # Evenly spread across the full log range.
        knots_log = np.linspace(lo, hi, n_knots + 2)[1:-1]
    elif knot_placement == 'hybrid':
        # Auto-detect crossover: right edge of last big gap.  Below the
        # crossover, quantile knots cluster where sparse data exists; above,
        # uniform knots give even coverage for the well-sampled I-P tail.
        # On data with no large gap (AquaPen, MC-PAM), falls back to uniform.
        diffs = np.diff(x_log)
        big = np.where(diffs > HYBRID_GAP)[0]
        if len(big) == 0:
            knots_log = np.linspace(lo, hi, n_knots + 2)[1:-1]
        else:
            x_cross = float(x_log[big[-1] + 1])
            frac_below = (x_cross - lo) / (hi - lo)
            n_below = max(1, round(n_knots * frac_below))
            n_above = n_knots - n_below

            # Below crossover: quantile on sparse data
            mask_lo = x_log <= x_cross
            min_sep = (hi - lo) / (n_knots + 2) * 0.1
            if mask_lo.sum() >= 2 and n_below >= 1:
                raw_q = np.quantile(x_log[mask_lo],
                                    np.linspace(0, 1, n_below + 2)[1:-1])
                q_knots = [raw_q[0]]
                for kv in raw_q[1:]:
                    if kv - q_knots[-1] >= min_sep:
                        q_knots.append(kv)
            else:
                q_knots = []

            # Above crossover: uniform in well-sampled tail
            if n_above >= 1:
                u_knots = np.linspace(x_cross, hi,
                                      n_above + 2)[1:-1].tolist()
            else:
                u_knots = []

            merged = sorted(set(q_knots + u_knots))
            knots_log = (np.array(merged) if merged
                         else np.linspace(lo, hi, 3)[1:2])
    else:
        # 'quantile': place at data quantiles — for well-sampled instruments
        # whose data is ~uniform in log-space this ≈ np.linspace; for sparse
        # TOMI-3 data, knots cluster where data exists and avoid the
        # 0.1→0.5 ms gap where an unconstrained knot causes oscillation.
        raw_knots = np.quantile(x_log, np.linspace(0, 1, n_knots + 2)[1:-1])
        # Deduplicate: ensure minimum separation so LSQUnivariateSpline
        # doesn't get coincident knots (can happen with repeated timepoints).
        min_sep = (hi - lo) / (n_knots + 2) * 0.1
        knots_log = [raw_knots[0]]
        for kv in raw_knots[1:]:
            if kv - knots_log[-1] >= min_sep:
                knots_log.append(kv)
        knots_log = np.array(knots_log)

    # Balance data density: insert extra knots in intervals with
    # disproportionately many data points (prevents overfitting on
    # high-frequency instruments like HandyPEA).
    knots_log = _balance_knot_density(x_log, knots_log, lo, hi)

    # Dense grid for smooth chart lines and fine zero-crossing resolution, and
    # kept strictly inside the boundary knots (safeguard 2): small epsilon
    # offsets from the data extremes avoid derivative spikes at boundary knots
    # while covering almost the full fitted range — including the O-J region
    # needed for FJ detection on sparse TOMI-3 data.
    n_eval = max(600, n_fit)
    eps_lo = (float(x_log[1]) - float(x_log[0])) * 0.05
    eps_hi = (float(x_log[-1]) - float(x_log[-2])) * 0.05
    log_time = pd.Series(
        np.geomspace(10**(lo + eps_lo), 10**(hi - eps_hi), num=n_eval),
        name=cols[0])
    x_eval = np.log10(log_time.values.astype(float))

    Raw_recon_list, D1_list, D2_list, D3_list, Infl_list = [], [], [], [], []
    densify_info = {}

    for i in range(1, n_files + 1):
        fname = cols[i]
        y     = dn.iloc[_t_start:_t_end, i].values.astype(float)

        if oj_densify:
            fj_hi_log = np.log10(10.0)   # 10 ms — covers FJ for all instruments
            x_aug, y_aug, w_aug, fit_info = _oj_densify(
                x_log, y, fj_hi_log,
                model=oj_model, model_params=oj_model_params)
            x_aug, y_aug, w_aug = _extend_boundary(x_aug, y_aug, n_ext=2, w=w_aug)
            model, _, _ = _refine_knots_adaptive(
                x_aug, y_aug, knots_log, k, w=w_aug)
            if fit_info is not None:
                densify_info[fname] = fit_info
        else:
            x_ext, y_ext = _extend_boundary(x_log, y, n_ext=2)
            model, _, _ = _refine_knots_adaptive(x_ext, y_ext, knots_log, k)

        recon  = model(x_eval)
        # Analytic derivatives of the spline in log10(t) space.
        # Using model.derivative() avoids the compounding numerical noise of
        # np.gradient on a sparse grid, giving reliable D2 zero-crossing detection.
        # Guard the order for degraded (very short curve) fits where k < 2/3.
        d1 = model.derivative(1)(x_eval) if k >= 1 else np.zeros_like(x_eval)
        d2 = model.derivative(2)(x_eval) if k >= 2 else np.zeros_like(x_eval)
        d3 = model.derivative(3)(x_eval) if k >= 3 else np.zeros_like(x_eval)
        # D2 upward zero-crossings (used for visual markers on D2 chart)
        zc = np.where(np.diff(np.sign(d2)) > 0)[0]
        infl = pd.Series(log_time.values[zc]).reset_index(drop=True).rename(fname)

        Raw_recon_list.append(pd.Series(recon, name=fname))
        D1_list.append(pd.Series(d1,    name=fname))
        D2_list.append(pd.Series(d2,    name=fname))
        D3_list.append(pd.Series(d3,    name=fname))
        Infl_list.append(infl)

    def _assemble(series_list, time_series, col_names):
        df = pd.concat([time_series] + series_list, axis=1)
        df.columns = col_names
        return df

    Raw_recon_DF = _assemble(Raw_recon_list, log_time, cols)
    D1_DF        = _assemble(D1_list,        log_time, cols)
    D2_DF        = _assemble(D2_list,        log_time, cols)
    D3_DF        = _assemble(D3_list,        log_time, cols)
    Infl_DF      = pd.concat(Infl_list, axis=1)

    Resid_list = []
    for i in range(1, n_files + 1):
        interp = np.interp(
            np.array(dn.iloc[:, 0], dtype=float),
            np.array(log_time, dtype=float),
            np.array(Raw_recon_DF.iloc[:, i], dtype=float))
        Resid_list.append(pd.Series(
            np.array(dn.iloc[:, i], dtype=float) - interp, name=cols[i]))
    Resid_DF = pd.concat([dn.iloc[:, 0].reset_index(drop=True)] + Resid_list, axis=1)
    Resid_DF.columns = cols

    return Raw_recon_DF, D1_DF, D2_DF, D3_DF, Resid_DF, Infl_DF, log_time, densify_info


def _fit_splines_pchip(double_norm_df: pd.DataFrame, x_col: str,
                       trim_first: int = 0, trim_last: int = 0) -> tuple:
    """
    Monotone PCHIP interpolation in log10(time) space.

    PchipInterpolator passes through every data point and preserves
    monotonicity between points.  Its analytic derivatives are used
    directly for detection (inflection points, FJ/FI/FP).  For display,
    D2 and D3 are additionally smoothed with a light Gaussian filter
    (sigma=3) because PCHIP is only C¹ and its higher derivatives are
    inherently discontinuous.  Residuals are trivially zero by construction.

    trim_first / trim_last: exclude the first / last N data points from the
    interpolation (useful when the tail of OJIPImaging curves is unreliable).

    Returns an 8-tuple: the same 7 as _fit_splines, plus D2_smooth_DF.
    The 8th element (D2_smooth_DF) is also a DataFrame; callers that
    unpack only 7 values (the _fit_curves dispatcher) will need updating.
    """
    dn = double_norm_df
    cols = dn.columns
    n_files = len(cols) - 1
    _t_start = _fit_start_index(dn, trim_first)
    _t_end   = len(dn) - trim_last if trim_last > 0 else len(dn)
    n_fit = _t_end - _t_start

    # Dense evaluation grid matching the logspline approach (≥ 600 points)
    n_eval = max(600, n_fit)
    log_time = pd.Series(
        np.geomspace(dn.iloc[_t_start:_t_start + 1, 0].values.astype(float)[0],
                     dn.iloc[_t_end - 1:_t_end, 0].values.astype(float)[0],
                     num=n_eval),
        name=cols[0])

    Raw_recon_list, D1_list, D2_list, D3_list, Infl_list = [], [], [], [], []
    D2_smooth_list, D3_smooth_list = [], []

    for i in range(1, n_files + 1):
        fname = cols[i]
        x_raw = dn.iloc[_t_start:_t_end, 0].values.astype(float)
        y     = dn.iloc[_t_start:_t_end, i].values.astype(float)
        x_log = np.log10(x_raw)

        interp_fn = PchipInterpolator(x_log, y)
        x_eval = np.log10(log_time.values.astype(float))

        recon = interp_fn(x_eval)
        d1    = interp_fn.derivative(1)(x_eval)
        d2    = interp_fn.derivative(2)(x_eval)
        d3    = interp_fn.derivative(3)(x_eval)

        # Gaussian-smoothed D2/D3 for display (detection uses raw d2/d3)
        d2_smooth = gaussian_filter1d(d2, sigma=3)
        d3_smooth = gaussian_filter1d(d3, sigma=3)

        # D2 upward zero-crossings (used for visual markers on D2 chart)
        zc = np.where(np.diff(np.sign(d2)) > 0)[0]
        infl = pd.Series(log_time.values[zc]).reset_index(drop=True).rename(fname)

        Raw_recon_list.append(pd.Series(recon, name=fname))
        D1_list.append(pd.Series(d1,    name=fname))
        D2_list.append(pd.Series(d2,    name=fname))
        D3_list.append(pd.Series(d3,    name=fname))
        D2_smooth_list.append(pd.Series(d2_smooth, name=fname))
        D3_smooth_list.append(pd.Series(d3_smooth, name=fname))
        Infl_list.append(infl)

    def _assemble(series_list, time_series, col_names):
        df = pd.concat([time_series] + series_list, axis=1)
        df.columns = col_names
        return df

    Raw_recon_DF = _assemble(Raw_recon_list, log_time, cols)
    D1_DF        = _assemble(D1_list,        log_time, cols)
    D2_DF        = _assemble(D2_list,        log_time, cols)
    D3_DF        = _assemble(D3_list,        log_time, cols)
    D2_smooth_DF = _assemble(D2_smooth_list, log_time, cols)
    D3_smooth_DF = _assemble(D3_smooth_list, log_time, cols)
    Infl_DF      = pd.concat(Infl_list, axis=1)

    # PCHIP passes through all points — residuals at raw time axis are ~0 by construction
    Resid_list = []
    for i in range(1, n_files + 1):
        interp_vals = np.interp(
            np.array(dn.iloc[:, 0], dtype=float),
            np.array(log_time, dtype=float),
            np.array(Raw_recon_DF.iloc[:, i], dtype=float))
        Resid_list.append(pd.Series(
            np.array(dn.iloc[:, i], dtype=float) - interp_vals, name=cols[i]))
    Resid_DF = pd.concat([dn.iloc[:, 0].reset_index(drop=True)] + Resid_list, axis=1)
    Resid_DF.columns = cols

    return Raw_recon_DF, D1_DF, D2_DF, D3_DF, Resid_DF, Infl_DF, log_time, D2_smooth_DF, D3_smooth_DF


def _fit_curves(double_norm_df: pd.DataFrame, x_col: str, kr: int,
                method: str = 'spline',
                trim_first: int = 0, trim_last: int = 0,
                knot_placement: str = 'quantile',
                oj_densify: bool = False,
                oj_model: str = 'exponential',
                oj_model_params: 'dict | None' = None) -> tuple:
    """Dispatcher: route to the requested fitting method.

    Always returns a 10-tuple:
      Raw_recon_DF, D1_DF, D2_DF, D3_DF, Resid_DF, Infl_DF, log_time,
      D2_smooth_DF, D3_smooth_DF, densify_info
    D2_smooth_DF / D3_smooth_DF are None for non-PCHIP methods.
    densify_info is {} unless logspline + oj_densify produced results.
    """
    if method == 'logspline':
        result = _fit_splines_log(double_norm_df, x_col,
                                  n_interior_knots=kr,
                                  trim_first=trim_first, trim_last=trim_last,
                                  knot_placement=knot_placement,
                                  oj_densify=oj_densify,
                                  oj_model=oj_model,
                                  oj_model_params=oj_model_params)
        # result is 8-tuple: 7 + densify_info
        return result[:-1] + (None, None, result[-1])
    if method == 'pchip':
        return _fit_splines_pchip(double_norm_df, x_col,
                                  trim_first=trim_first, trim_last=trim_last) + ({},)
    result = _fit_splines(double_norm_df, x_col, kr,
                          trim_first=trim_first, trim_last=trim_last)
    return result + (None, None, {})


def _safe(v):
    """Convert to float, returning None for NaN/None."""
    try:
        f = float(v)
        return None if np.isnan(f) else round(f, 12)
    except Exception:
        return None


def _fscalar(v):
    """Plain float from a single Series element.

    Deliberately untyped: indexing a pandas Series is typed by the stubs as a
    ``Series | scalar`` union, so a bare ``float(series[key])`` trips the type
    checker even though the value is always scalar at runtime. Routing through
    an untyped param launders that union (same trick as ``_safe``)."""
    return float(v)


def _fit_quality(y_raw: np.ndarray, y_recon_at_raw: np.ndarray,
                 d2: np.ndarray, method: str = 'spline') -> dict:
    """
    Per-curve fit quality metric.

    For spline / logspline: the 'poor' flag is driven by R² — the fraction of the
    transient's variance the reconstruction explains. R² is scale-, grid- and
    noise-level-independent and matches visual "does the fit follow the data"
    judgement: a smooth spline over noisy data still scores R² ≈ 0.99+ because the
    noise variance is tiny next to the O-J-I-P dynamic range, while a spline that
    misses real structure drops R² visibly. Flag 'poor' when R² < ``FIT_R2_POOR``.

    History of this flag: (1) fixed nRMSE > 3 % — mass-flagged noisy-but-good
    curves (smooth spline doesn't chase noise, so residual ≈ noise ≈ >3 % on
    per-pixel OJIPImaging). (2) noise-adaptive misfit_ratio = rmse / sigma_noise
    with sigma_noise from 2nd differences — but that high-pass estimator assumes
    WHITE noise; OJIPImaging residuals are smooth/correlated, so sigma_noise
    collapsed and misfit_ratio blew up to ~10 on every curve (nRMSE stayed ~2 %),
    mass-flagging again. nRMSE, R², sigma_noise and misfit_ratio are all still
    returned as diagnostics, but only R² drives the flag now.

    For pchip: residuals are trivially 0 by construction, so instead
    the *derivative roughness* (normalised RMS of diff(d2)) is computed.
    High roughness means noisy data propagates into timing detection.
    A 'poor' flag is raised when roughness > 0.15.
    """
    if method == 'pchip':
        dd2    = np.diff(d2)
        denom  = float(np.max(np.abs(d2))) or 1.0
        roughness = float(np.sqrt(np.mean(dd2 ** 2))) / denom
        flag   = 'poor' if roughness > 0.15 else 'good'
        return {
            'fit_nrmse':     None,
            'fit_r2':        None,
            'fit_roughness': round(roughness, 6),
            'fit_flag':      flag,
            'fit_method':    method,
        }
    res    = y_raw - y_recon_at_raw
    ss_res = float(np.sum(res ** 2))
    ss_tot = float(np.sum((y_raw - float(y_raw.mean())) ** 2))
    rmse   = float(np.sqrt(np.mean(res ** 2)))
    span   = float(y_raw.max() - y_raw.min()) or 1.0
    nrmse  = rmse / span
    r2     = 1.0 - ss_res / ss_tot if ss_tot > 0 else 1.0

    # Robust per-curve noise floor from 2nd differences (cancels the smooth
    # signal's slope; the median resists the few high-curvature OJIP steps):
    #   for white noise σ, std(2nd diff) = √6·σ and MAD ≈ 0.6745·std,
    #   so σ ≈ median|2nd diff| · 1.4826 / √6.
    if y_raw.size >= 3:
        sigma_noise = float(np.median(np.abs(np.diff(y_raw, n=2)))) * 1.4826 / np.sqrt(6.0)
    else:
        sigma_noise = 0.0
    # Ratio of residual to the noise floor: ≈1 when the fit is as good as the
    # noise allows, ≫1 when the spline systematically misses real structure.
    misfit_ratio = rmse / sigma_noise if sigma_noise > 1e-9 else float('inf')

    # Flag on R² alone: it explains-variance, so it is robust to the noise level
    # and grid non-uniformity that broke the nRMSE and misfit_ratio approaches.
    # Threshold is generous (a good fit is ≈0.99+); it fires only on fits that
    # visibly miss the transient. misfit_ratio/nRMSE are kept for diagnostics.
    # Kept LOCAL (not a module global) so the flag never depends on module
    # load/reload order — raise toward 0.98 to make the flag more sensitive.
    FIT_R2_POOR = 0.95
    flag = 'poor' if (r2 is not None and r2 < FIT_R2_POOR) else 'good'
    return {
        'fit_nrmse':        round(nrmse, 6),
        'fit_r2':           round(r2, 6),
        'fit_noise':        round(sigma_noise / span, 6),
        'fit_misfit_ratio': (round(misfit_ratio, 3) if np.isfinite(misfit_ratio) else None),
        'fit_roughness':    None,
        'fit_flag':         flag,
        'fit_method':       method,
    }


def _t_safe(v, ms_factor):
    """Convert native-unit time value to ms, None on NaN."""
    try:
        f = float(v)
        return None if np.isnan(f) else f * ms_factor
    except Exception:
        return None


_VALUE_READOUTS = ('interp', 'nearest', 'reconstructed')

_VALUE_READOUT_LABELS = {
    'interp':        'Measured curve — interpolated at t',
    'nearest':       'Measured curve — nearest sample',
    'reconstructed': 'Reconstructed (spline) curve',
}


def _read_value_at(mode, t_native, x_native, y_raw,
                   recon_v=None, log_time_native=None, f0=None, fv=None):
    """Fluorescence at *t_native*, read according to the selected mode.

    ``'nearest'``
        The measured sample closest in time.  Quantised to the sampling grid —
        on sparse instruments (OJIP Imaging, ~60 points) the nearest sample can
        sit a long way from the requested time.
    ``'interp'`` (default)
        Linear interpolation between the two bracketing measured samples,
        evaluated exactly at *t_native*.  Still a purely measured quantity, but
        free of the grid-quantisation error above.
    ``'reconstructed'``
        The spline reconstruction at *t_native*, back-transformed to raw
        fluorescence units.  The spline is fitted to V = (F − F0)/FV, and
        FV == FMFORNORM by construction, so ``F = F0 + V·FV`` is exact.
        Noise-averaged and perfectly self-consistent with the timing (which was
        derived from that same spline's derivatives) — but it is a model value,
        so a poor fit yields a poor reading.

    Falls back to ``'interp'`` when *mode* is unknown, and when
    ``'reconstructed'`` is requested but the reconstruction is unavailable.
    """
    x = np.asarray(x_native, dtype=float)
    y = np.asarray(y_raw, dtype=float)
    t = float(t_native)

    if mode == 'nearest':
        return float(y[int(np.argmin(np.abs(x - t)))])

    if mode == 'reconstructed' and recon_v is not None and log_time_native is not None:
        lt = np.asarray(log_time_native, dtype=float)
        rv = np.asarray(recon_v, dtype=float)
        if lt.size and rv.size and f0 is not None and fv is not None:
            return float(f0) + float(np.interp(t, lt, rv)) * float(fv)

    return float(np.interp(t, x, y))


def _resolve_fp_timing(p_point_mode, fp_localmax_val, fp_deriv_native,
                       recon_vals, log_time, ms, ranges, Infl_DF, fname,
                       allow_missing=False):
    """Resolve FP timing with cascading fallback.

    Returns (fp_t_ms, fp_ref_mode_str).
    When *allow_missing* is True, returns (NaN, 'missing') instead of
    falling back to global_max when all detection methods fail.
    """
    fp_t = None
    ref_mode = p_point_mode

    def _global_max_fallback(label):
        if allow_missing:
            return float('nan'), 'missing'
        _idx = int(np.argmax(recon_vals))
        return float(log_time.iloc[_idx]) * ms, label

    if p_point_mode == 'local_max':
        fp_t = fp_localmax_val
        if fp_t is None:
            fp_t = _t_safe(fp_deriv_native, ms)
            if fp_t is not None:
                ref_mode = 'local_max\u2192d2_min'
        if fp_t is None:
            fp_t, ref_mode = _global_max_fallback('local_max\u2192global_max')
    elif p_point_mode == 'd2_zero':
        _d2z = _d2_zero_in_window(Infl_DF, fname, ranges['FP'][0], ranges['FP'][1])
        if _d2z is not None:
            fp_t = float(_d2z) * ms
        if fp_t is None:
            fp_t = fp_localmax_val
            if fp_t is not None:
                ref_mode = 'd2_zero\u2192local_max'
        if fp_t is None:
            fp_t, ref_mode = _global_max_fallback('d2_zero\u2192global_max')
    elif p_point_mode == 'global_max':
        _idx = int(np.argmax(recon_vals))
        fp_t = float(log_time.iloc[_idx]) * ms
    else:  # 'd2_min' (default)
        fp_t = _t_safe(fp_deriv_native, ms)
        if fp_t is None:
            fp_t = fp_localmax_val
            if fp_t is not None:
                ref_mode = 'd2_min\u2192local_max'
        if fp_t is None:
            fp_t, ref_mode = _global_max_fallback('d2_min\u2192global_max')
    return fp_t, ref_mode


def _resolve_user_timing(mode, d2z_native, deriv_native, infl_native,
                         fixed_ms, ms):
    """Select user-facing FJ or FI timing based on detection mode.

    Returns timing_ms (always non-None: falls back to *fixed_ms*).
    """
    if mode == 'poly_inflect':
        t = _t_safe(infl_native, ms)
    elif mode == 'd2_min':
        t = _t_safe(deriv_native, ms)
    elif mode == 'fixed':
        t = fixed_ms
    else:  # 'd2_zero' default
        t = float(d2z_native) * ms if d2z_native is not None else _t_safe(infl_native, ms)
    return t or fixed_ms


def _validate_timing_signal(mode, user_ms, d2z_native, fallback_ms, ms,
                            D3_DF, fname, log_time_native, range_lo, range_hi,
                            max_log_dist=_D2Z_MAX_LOG_DIST_DEFAULT,
                            allow_missing=False):
    """Validate FJ/FI signal; apply fallback if unreliable.

    Returns (validated_ms, detect_status).
    When *allow_missing* is True, failed detection returns (NaN, 'missing')
    instead of falling back to fixed timing.
    """
    if mode == 'fixed':
        return user_ms, 'fixed'
    status = 'detected'
    if mode in ('d2_zero', 'poly_inflect') and not _d2z_near_expected(
            d2z_native, fallback_ms, ms, max_log_dist=max_log_dist):
        if allow_missing:
            return float('nan'), 'missing'
        return fallback_ms, 'fallback'
    if mode == 'd2_min' and not _d3_crosses_zero_in_window(
            D3_DF, fname, log_time_native, range_lo, range_hi):
        if allow_missing:
            return float('nan'), 'missing'
        return fallback_ms, 'fallback'
    return user_ms, status


_FJFI_METHOD_LABELS = {
    'fixed': 'Fixed timing',
    'd2_zero': 'D2 zero-crossing',
    'poly_inflect': 'Polynomial inflection',
    'd2_min': 'D3 zero-crossing (D2 minimum)',
}


def _build_ref_label(mode: str, detect_status: str, user_ms, fallback_ms) -> str:
    """Build a human-readable detection-method label for FJ_ref / FI_ref."""
    if detect_status == 'missing':
        return _FJFI_METHOD_LABELS.get(mode, mode) + ' \u2192 not detected'
    label: str = _FJFI_METHOD_LABELS.get(mode, mode)
    if detect_status == 'fallback':
        label += ' \u2192 fallback ({:.1f} ms)'.format(fallback_ms)
    elif mode != 'fixed' and user_ms == fallback_ms:
        label += ' \u2192 fixed (fallback)'
    return label


def _compute_phase_slope(f_end, f_start, t_end, t_start):
    """Compute fluorescence rise slope (r.u./ms) for one phase."""
    dt = t_end - t_start
    if dt <= 0 or not np.isfinite(dt):
        return np.nan
    return (f_end - f_start) / dt


def _detect_fi_fp_dip(d1_vals, recon_vals, lt_ms, fi_t_ms, fp_t_ms):
    """Detect FI-FP dip from D1 minimum between FI and FP.

    Returns (present, time_ms, amplitude, d1_min_val).
    """
    ip_mask = (lt_ms >= fi_t_ms) & (lt_ms <= fp_t_ms)
    if not np.any(ip_mask):
        return False, None, None, None
    d1_ip = d1_vals[ip_mask]
    t_ip  = lt_ms[ip_mask]
    r_ip  = recon_vals[ip_mask]
    d1_min_idx = np.argmin(d1_ip)
    d1_min_val = float(d1_ip[d1_min_idx])
    if d1_min_val >= 0:
        return False, None, None, None
    dip_time = float(t_ip[d1_min_idx])
    fi_recon = float(np.interp(fi_t_ms, lt_ms, recon_vals))
    fp_recon = float(np.interp(fp_t_ms, lt_ms, recon_vals))
    dt_total = fp_t_ms - fi_t_ms
    dip_amp = None
    if dt_total > 0:
        frac = (dip_time - fi_t_ms) / dt_total
        line_val = fi_recon + frac * (fp_recon - fi_recon)
        dip_amp = line_val - float(r_ip[d1_min_idx])
    return True, dip_time, dip_amp, d1_min_val


def _detect_pq_transition(recon_vals, log_time_native, ms_factor,
                          fp_time_ms, fm_time_ms, fm_raw, f0_raw,
                          min_post_p_ms=200.0, s_point_mode='inflection',
                          d2_vals=None,
                          fq_expected_ms=1500.0, fq_logdec=0.3):
    """Detect the Q point and compute early-S parameters after the P peak.

    The **Q point** (Fratamico et al. 2016, *Photosynth Res* 128:271-285)
    is the first notable inflection or minimum after the P peak, typically
    at ~1-2 s.  It marks the transition between fast photochemical
    quenching (alternative electron transport / Mehler reaction) and
    slower NPQ build-up.  This is *not* the classical S level, which
    occurs at ~15-60 s — beyond most OJIP recording windows.

    The **early S** proxy is always the last measured data point.

    Uses the spline-reconstructed curve (double-normalised, already
    smoothed by the knot density ``kr``) for Q-point timing detection.
    Output values are converted back to **raw fluorescence units**.

    Q detection modes:

    1. **D2 minimum** (``d2_min``): deepest D2 local minimum in
       the post-P decline — the "elbow" where decline curvature is
       most pronounced.  ``FQ_ref = 'D2 minimum'``.
    2. **D2 zero-crossing** (``d2_zero``): first D2 neg→pos crossing
       after the deepest D2 minimum — the true inflection point
       (consistent with FJ/FI definition).  ``FQ_ref = 'D2 zero-crossing'``.
    3. **Auto** (``auto``): tries D1 zero-crossing (true minimum of F)
       first, falls back to D2 minimum.  ``FQ_ref = 'Q minimum'``.
    4. **Local minimum** (``local_min``): lowest F value in post-P
       window, falls back to D2 minimum.  ``FQ_ref = 'Q local min'``.

    When the D2 is monotonic in the Q window (no interior local minimum),
    falls back to the D2 argmin — the most negative D2 value in the window.
    ``FQ_ref = 'D2 minimum (monotonic → argmin)'``.  This mirrors the
    argmin fallback in ``_select_d2_min_pos`` used by FJ/FI/FP.

    When none is found (e.g. insufficient post-P data, no D2 available),
    FQ / FQ_time_ms are ``None`` and ``FQ_ref`` contains a descriptive
    non-detection reason string (e.g. ``'Q not detected (no P reference)'``).
    Early-S parameters are always computed.

    The search starts after FP time (not FM time) to correctly skip the
    J-I dip when FM coincides with the early J step.

    Parameters
    ----------
    recon_vals : array-like
        Reconstructed fluorescence on the log-time grid (double-norm).
    log_time_native : array-like
        Log-time grid in native instrument units.
    ms_factor : float
        Multiplier to convert native time units to milliseconds.
    fp_time_ms : float or None
        Detected FP timing in ms (end of I-P rise).
    fm_time_ms : float or None
        Time of FM (global fluorescence maximum) in ms.
    fm_raw, f0_raw : float
        FM and F0 fluorescence values in **raw** (instrument) units.
    min_post_p_ms : float
        Minimum data span (ms) after the search start required to
        attempt detection.
    s_point_mode : str
        ``'d2_min'`` (default): deepest D2 local minimum in post-P.
        ``'d2_zero'``: D2 zero-crossing after deepest D2 minimum.
        ``'auto'``: try D1 zero-crossing (minimum), then D2 minimum.
        ``'local_min'``: lowest F value after P, then D2 minimum.
    d2_vals : array-like or None
        Second-derivative values from the spline (D2_DF column), same
        length as *recon_vals*.

    Returns
    -------
    dict — Q point and early-S parameters in raw fluorescence units.
    PQ_rel / P_earlyS_rel are normalised to FV (FM − F0).
    """
    null_result: dict[str, Optional[Union[float, str]]] = {
        'FQ': None, 'FQ_time_ms': None,
        'slope_PQ': None, 'PQ_amplitude': None, 'PQ_rel': None,
        'FQ_ref': None,
        'F_earlyS': None, 'F_earlyS_time_ms': None,
        'slope_P_earlyS': None, 'P_earlyS_amplitude': None, 'P_earlyS_rel': None,
        'slope_Q_earlyS': None, 'Q_earlyS_amplitude': None, 'Q_earlyS_rel': None,
    }

    # Determine search start: FP if available, else FM
    search_start = fp_time_ms if fp_time_ms and np.isfinite(fp_time_ms) else fm_time_ms
    if search_start is None or not np.isfinite(search_start):
        null_result['FQ_ref'] = 'Q not detected (no P reference)'
        return null_result

    t_ms = np.asarray(log_time_native, dtype=float) * ms_factor
    y = np.asarray(recon_vals, dtype=float)

    post_mask = t_ms > search_start
    if not np.any(post_mask):
        null_result['FQ_ref'] = 'Q not detected (no post-P data)'
        return null_result

    t_post = t_ms[post_mask]
    if float(t_post[-1]) - search_start < min_post_p_ms:
        null_result['FQ_ref'] = 'Q not detected (insufficient post-P span)'
        return null_result

    y_post = y[post_mask]

    # Treat legacy values (backward compat)
    if s_point_mode == 'end':
        s_point_mode = 'auto'
    if s_point_mode == 'inflection':
        s_point_mode = 'd2_min'

    # ── Q search window ───────────────────────────────────────────────
    # Restrict Q candidates to ± fq_logdec decades around fq_expected_ms.
    # This prevents the D2 feature of the P peak (which bleeds past
    # search_start on the dense reconstruction grid) from being
    # misidentified as Q.
    fq_lo_ms = fq_expected_ms / (10 ** fq_logdec)
    fq_hi_ms = fq_expected_ms * (10 ** fq_logdec)

    # ── Tier 0: Direct fluorescence local minimum ─────────────────────
    # Finds the argmin of the reconstructed curve in the post-P window
    # within the Q search window.
    fq_dn = None           # Q point value in double-norm
    fq_time_ms = None
    fq_ref_label = None    # None = Q not detected
    if s_point_mode == 'local_min':
        q_valid = np.where((t_post >= fq_lo_ms) & (t_post <= fq_hi_ms))[0]
        if len(q_valid) > 0:
            q_min_local = int(q_valid[np.argmin(y_post[q_valid])])
            if q_min_local < len(y_post) - 1:  # not at endpoint
                fq_dn = float(y_post[q_min_local])
                fq_time_ms = float(t_post[q_min_local])
                fq_ref_label = 'Q local min'
        # else: fall through to D2 minimum below

    # ── Tier 1: Q point via D1 zero-crossing (neg → pos) ──────────────
    # A true local minimum: the decline reverses and fluorescence rises.
    # Attempted in 'auto' mode only.
    dy = np.diff(y_post)
    if fq_dn is None and s_point_mode == 'auto':
        neg_then_pos = np.where((dy[:-1] < 0) & (dy[1:] >= 0))[0]
        if len(neg_then_pos) > 0:
            # Filter to crossings within the Q window
            q_cand = neg_then_pos[
                (t_post[neg_then_pos + 1] >= fq_lo_ms) &
                (t_post[neg_then_pos + 1] <= fq_hi_ms)
            ]
            if len(q_cand) > 0:
                q_idx = q_cand[0] + 1
                fq_dn = float(y_post[q_idx])
                fq_time_ms = float(t_post[q_idx])
                fq_ref_label = 'Q minimum'

    # ── Helper: find deepest D2 local minimum in post-P region ────────
    # Used by both d2_min and d2_zero modes.  Finds ALL D2 local minima
    # (where D2 transitions from decreasing to increasing) and selects
    # the deepest (most negative D2 value) within the Q search window.
    _d2_min_idx = None      # index into y_post / t_post of deepest D2 dip
    if fq_dn is None and s_point_mode in ('auto', 'd2_min', 'd2_zero',
                                           'local_min') and len(y_post) >= 3:
        if d2_vals is not None:
            d2_arr = np.asarray(d2_vals, dtype=float)
            d2_post = d2_arr[post_mask]
            dd2 = np.diff(d2_post)
            min_locs = np.where((dd2[:-1] <= 0) & (dd2[1:] > 0))[0] + 1
            if len(min_locs) > 0:
                # Filter to candidates within Q window
                in_win = (t_post[min_locs] >= fq_lo_ms) & (t_post[min_locs] <= fq_hi_ms)
                min_locs = min_locs[in_win]
            if len(min_locs) > 0:
                # Select the deepest (most negative D2) among all local minima
                _d2_min_idx = int(min_locs[np.argmin(d2_post[min_locs])])
        if _d2_min_idx is None:
            # Fallback: second differences of reconstruction (no spline D2)
            d2y = np.diff(dy)
            dd2y = np.diff(d2y)
            min_locs_fb = np.where((dd2y[:-1] <= 0) & (dd2y[1:] > 0))[0] + 1
            if len(min_locs_fb) > 0:
                in_win_fb = (t_post[min_locs_fb] >= fq_lo_ms) & (t_post[min_locs_fb] <= fq_hi_ms)
                min_locs_fb = min_locs_fb[in_win_fb]
            if len(min_locs_fb) > 0:
                _d2_min_idx = int(min_locs_fb[np.argmin(d2y[min_locs_fb])])

    # ── Fallback: D2 argmin when window is monotonic ──────────────────
    # Mirrors the argmin fallback in _select_d2_min_pos (used by FJ/FI/FP).
    # When D2 has no interior trough in the Q window, take the most negative
    # D2 value there (the elbow of the decline).  Labelled distinctly so
    # downstream consumers can separate confident from fallback detections.
    _d2_monotonic_fallback = False
    if _d2_min_idx is None and fq_dn is None and len(y_post) >= 3:
        if d2_vals is not None:
            d2_arr_fb = np.asarray(d2_vals, dtype=float)[post_mask]
            win_mask = (t_post >= fq_lo_ms) & (t_post <= fq_hi_ms)
            if np.any(win_mask):
                win_idx = np.where(win_mask)[0]
                _d2_min_idx = int(win_idx[np.argmin(d2_arr_fb[win_idx])])
                _d2_monotonic_fallback = True

    # ── Tier 2: D2 zero-crossing (true inflection = D1 minimum) ──────
    # Finds the first D2 neg→pos crossing AFTER the deepest D2 local
    # minimum.  This is the true inflection point of the decline where
    # D1 reaches a local minimum (decline decelerates most).  Consistent
    # with how "inflection" is defined for FJ/FI detection (D2 = 0).
    if fq_dn is None and s_point_mode == 'd2_zero' and _d2_min_idx is not None:
        if d2_vals is not None:
            d2_post_arr = np.asarray(d2_vals, dtype=float)[post_mask]
            # Find D2 neg→pos crossings after the deepest D2 minimum
            d2_after = d2_post_arr[_d2_min_idx:]
            zc = np.where((d2_after[:-1] < 0) & (d2_after[1:] >= 0))[0]
            if len(zc) > 0:
                q_idx = _d2_min_idx + zc[0] + 1
                fq_dn = float(y_post[q_idx])
                fq_time_ms = float(t_post[q_idx])
                fq_ref_label = 'D2 zero-crossing'
        # If no D2 zero-crossing found, fall through to D2 minimum below

    # ── Tier 3: D2 minimum (deepest D2 local minimum) ────────────────
    # The "elbow" of the post-P decline: where the decline curvature is
    # most pronounced.  Primary method for 'd2_min', fallback for
    # 'auto', 'local_min', and 'd2_zero'.
    if fq_dn is None and _d2_min_idx is not None:
        fq_dn = float(y_post[_d2_min_idx])
        fq_time_ms = float(t_post[_d2_min_idx])
        fq_ref_label = ('D2 minimum (monotonic \u2192 argmin)'
                        if _d2_monotonic_fallback else 'D2 minimum')

    # ── Convert double-norm → raw ─────────────────────────────────────
    fv_raw = fm_raw - f0_raw
    fm_t_ref = fm_time_ms if fm_time_ms and np.isfinite(fm_time_ms) else search_start

    # ── Q point slope / amplitude (only when Q detected) ──────────────
    fq_raw = None
    slope_pq = None
    pq_amplitude = None
    pq_rel = None
    if fq_dn is not None:
        fq_raw = fq_dn * fv_raw + f0_raw
        dt_q = fq_time_ms - fm_t_ref
        pq_amplitude = fq_raw - fm_raw
        slope_pq = pq_amplitude / dt_q if dt_q > 0 and np.isfinite(dt_q) else np.nan
        pq_rel = pq_amplitude / fv_raw if fv_raw != 0 and np.isfinite(fv_raw) else np.nan

    # ── Early S (always = last measured point) ────────────────────────
    end_dn = float(y_post[-1])
    end_time = float(t_post[-1])
    end_raw = end_dn * fv_raw + f0_raw
    dt_es = end_time - fm_t_ref
    earlyS_amplitude = end_raw - fm_raw
    earlyS_slope = earlyS_amplitude / dt_es if dt_es > 0 and np.isfinite(dt_es) else np.nan
    earlyS_rel = earlyS_amplitude / fv_raw if fv_raw != 0 and np.isfinite(fv_raw) else np.nan

    # ── Q → early S slope / amplitude (only when Q detected) ────────
    q_earlyS_slope = None
    q_earlyS_amplitude = None
    q_earlyS_rel = None
    if fq_dn is not None and fq_raw is not None and fq_time_ms is not None:
        q_earlyS_amplitude = end_raw - fq_raw
        dt_qes = end_time - fq_time_ms
        q_earlyS_slope = q_earlyS_amplitude / dt_qes if dt_qes > 0 and np.isfinite(dt_qes) else np.nan
        q_earlyS_rel = q_earlyS_amplitude / fv_raw if fv_raw != 0 and np.isfinite(fv_raw) else np.nan

    return {
        'FQ': _safe(fq_raw) if fq_raw is not None else None,
        'FQ_time_ms': _safe(fq_time_ms) if fq_time_ms is not None else None,
        'slope_PQ': _safe(slope_pq) if slope_pq is not None else None,
        'PQ_amplitude': _safe(pq_amplitude) if pq_amplitude is not None else None,
        'PQ_rel': _safe(pq_rel) if pq_rel is not None else None,
        'FQ_ref': fq_ref_label,
        'F_earlyS': _safe(end_raw),
        'F_earlyS_time_ms': _safe(end_time),
        'slope_P_earlyS': _safe(earlyS_slope),
        'P_earlyS_amplitude': _safe(earlyS_amplitude),
        'P_earlyS_rel': _safe(earlyS_rel),
        'slope_Q_earlyS': _safe(q_earlyS_slope) if q_earlyS_slope is not None else None,
        'Q_earlyS_amplitude': _safe(q_earlyS_amplitude) if q_earlyS_amplitude is not None else None,
        'Q_earlyS_rel': _safe(q_earlyS_rel) if q_earlyS_rel is not None else None,
    }


def analyze_one_curve(time_native, values, fname, fluorometer, fj_time_ms, fi_time_ms, kr,
                      include_curves=False, fit_method='logspline',
                      trim_first: int = 0, trim_last: int = 0,
                      background_mode='auto', background_n=1,
                      f0_source='instrument',
                      bckg: 'float | None' = None, fo_footer: 'float | None' = None,
                      knot_placement: str = 'hybrid',
                      oj_densify: bool = False,
                      oj_model: str = 'exponential',
                      oj_model_params: 'dict | None' = None,
                      f0_time_ms: 'float | None' = None,
                      use_deriv_timing: 'bool | None' = None,
                      s_point_mode: str = 'd2_min',
                      p_point_mode: str = 'd2_min',
                      fjfi_detect_mode: str = 'd2_zero',
                      fj_detect_mode: 'str | None' = None,
                      fi_detect_mode: 'str | None' = None,
                      fj_fallback_ms: float = 2.0,
                      fi_fallback_ms: float = 30.0,
                      fj_logdec: float = _D2Z_MAX_LOG_DIST_DEFAULT,
                      fi_logdec: float = _D2Z_MAX_LOG_DIST_DEFAULT,
                      fp_expected_ms: float = 316.0,
                      fp_logdec: float = 0.5,
                      fq_expected_ms: float = 1500.0,
                      fq_logdec: float = 0.3,
                      value_readout: str = 'interp',
                      allow_missing: bool = False):
    """
    Full OJIP analysis pipeline for a single curve.

    Reuses the exact same normalisation, spline-fitting, derivative, polynomial
    inflection-point, JIP-parameter and complementary-area logic as the
    multi-file ``ojip_process`` route, but wrapped so it can be called per-curve
    from the batch endpoint.

    Parameters
    ----------
    time_native : array-like
        Time axis in native units (µs for AquaPen, ms for MC-PAM, s for FL6000).
    values : array-like
        Fluorescence intensity values (same length as *time_native*).
    fname : str
        Curve name / label (used as the DataFrame column name).
    fluorometer : str
        Fluorometer type string (one of the values accepted by ``_axis_cfg``).
    fj_time_ms, fi_time_ms : float
        User-specified FJ / FI step times in milliseconds.
    kr : int
        Knot-reduction factor for the LSQ univariate spline.
    include_curves : bool
        If *True*, append full transient arrays (4 normalisation modes,
        reconstructed spline, 1st/2nd derivatives, residuals, polynomial
        fits) to the returned dict.  Set to *False* for the fast params-only
        batch pass.
    value_readout : {'interp', 'nearest', 'reconstructed'}
        How F50 / FK / FJ / FI / FM / FP / FQ are read once their timings are resolved —
        see ``_read_value_at()``.

    Returns
    -------
    dict
        Always contains scalar JIP parameters and key timing values.
        When *include_curves* is True, also contains ``time_raw_ms``,
        ``time_log_ms`` and a ``curves`` sub-dict.
    """
    ms    = _ms_factor(fluorometer)
    x_col = _axis_cfg(fluorometer)[0]
    ranges = _axis_cfg(fluorometer)[5]
    # Override FP range with user-configurable window
    _fp_lo_ms = fp_expected_ms / (10 ** fp_logdec)
    _fp_hi_ms = fp_expected_ms * (10 ** fp_logdec)
    ranges['FP'] = (_fp_lo_ms / ms, _fp_hi_ms / ms)

    # Build 2-column DataFrame — identical structure to Summary_file with 1 col
    sf = pd.DataFrame({
        x_col: np.asarray(time_native, dtype=float),
        fname: np.asarray(values, dtype=float),
    })
    data_cols = [fname]
    FJ_time = fj_time_ms / ms
    FI_time = fi_time_ms / ms

    # ── background / first-point correction (AquaPen/FluorPen only) ───────────
    bg_applied = False
    if fluorometer == 'Aquapen':
        bckg_map = {fname: bckg} if bckg is not None else None
        sf, bg_applied = _bg_correct(sf, x_col, data_cols,
                                     background_mode, background_n, bckg_map)
    basis_drop, basis_offset = _basis_correction(values, sf[fname].values)

    # ── normalise (mirrors ojip_process lines 419-440) ────────────────────────
    # Always auto-detect F0 first (value at the instrument's reference point).
    if fluorometer == 'MULTI-COLOR-PAM / Dual PAM (Heinz Walz GmbH)':
        F0_index = _imin(sf[x_col].sub(0.01).abs())
    elif fluorometer == 'HandyPEA':
        F0_index = _imin(sf[x_col].sub(20).abs())   # F0 at 20 µs (Strasser convention)
    else:
        F0_index = _imin(sf[x_col].sub(0).abs())
    F0 = sf[data_cols].loc[F0_index].copy()

    # When the transient is background-subtracted, F0 may be set from the
    # instrument's own reported Fo (footer) so the result matches the FluorPen
    # readout; otherwise F0 stays the first measured point after the background.
    # Skip when user explicitly overrides F0 timing.
    if (f0_time_ms is None and f0_source == 'instrument' and bg_applied
            and fo_footer is not None and np.isfinite(fo_footer)):
        F0[fname] = float(fo_footer)

    # F0 time override: move ONLY the F0 data point to the user-specified time.
    # All other time points stay at their original positions.  This changes
    # the gap between F0 and the next point but preserves the rest of the
    # time axis, so spline fitting and derivatives reflect the corrected
    # F0 position without distorting the remainder of the curve.
    if f0_time_ms is not None:
        f0_native_target = f0_time_ms / ms
        sf.loc[F0_index, x_col] = f0_native_target
    # _f0_time_native is set after F50us_idx is computed (see below)
    _f0_time_user_override = f0_time_ms is not None
    FM = sf[data_cols].max()

    shifted_zero_df = pd.concat([
        sf.iloc[:, 0],
        sf[data_cols].subtract(F0, axis=1),
    ], axis=1)
    shifted_max_df = pd.concat([
        sf.iloc[:, 0],
        sf[data_cols].add(abs(FM - FM.max()), axis=1),
    ], axis=1)
    FMFORNORM = shifted_zero_df[data_cols].max()
    dn_df = pd.concat([
        sf.iloc[:, 0],
        shifted_zero_df[data_cols].div(FMFORNORM, axis=1),
    ], axis=1)

    # ── spline fitting ────────────────────────────────────────────────────────
    _spline_method = 'logspline' if fit_method in _DETECTION_METHODS else fit_method
    Raw_recon_DF, D1_DF, D2_DF, D3_DF, Resid_DF, Infl_DF, log_time, \
        D2_smooth_DF, D3_smooth_DF, densify_info = \
        _fit_curves(dn_df, x_col, kr, method=_spline_method,
                    trim_first=trim_first, trim_last=trim_last,
                    knot_placement=knot_placement,
                    oj_densify=oj_densify,
                    oj_model=oj_model,
                    oj_model_params=oj_model_params)

    poly_oj = _fit_oj_polynomial(dn_df, x_col, ms)
    poly_oi = _fit_oj_polynomial(dn_df, x_col, ms,
                                  oj_lo_ms=9.0, oj_hi_ms=100.0)

    # ── method-specific fits ─────────────────────────────────────────────────
    three_exp_res = _fit_three_exponential(dn_df, x_col, ms) if fit_method == 'three_exp' else None
    piecewise_res = _fit_piecewise_linear(dn_df, x_col, ms)  if fit_method == 'piecewise' else None
    gauss_d1_res  = _fit_d1_gaussians(D1_DF, x_col, ms)      if fit_method == 'gaussian_d1' else None

    # ── find FJ / FI / FP ────────────────────────────────────────────────────
    _use_poly = (fit_method == 'polynomial')
    _fjfi_method = fit_method if fit_method in _DETECTION_METHODS else 'd2_min'
    FJ_deriv, FI_deriv, FP_deriv, FJ_infl, FI_infl, FP_infl, fjifp_conf, method_extras, d2_depths = \
        _find_fjfifp(D2_DF, D3_DF, x_col, ranges, data_cols, Infl_DF,
                     fj_expect=FJ_time, fi_expect=FI_time,
                     poly_oj=poly_oj,
                     poly_oi=poly_oi,
                     ms_factor=ms,
                     method=_fjfi_method,
                     D1_DF=D1_DF,
                     three_exp_results=three_exp_res,
                     piecewise_results=piecewise_res,
                     gaussian_d1_results=gauss_d1_res,
                     allow_missing=allow_missing)

    # ── D2 zero-crossing times for FJ / FI ──────────────────────────────────
    _fj_d2z = _d2_zero_in_window(Infl_DF, fname, ranges['FJ'][0], ranges['FJ'][1],
                                  expect_native=fj_time_ms / ms)
    _fi_d2z = _d2_zero_in_window(Infl_DF, fname, ranges['FI'][0], ranges['FI'][1],
                                  expect_native=fi_time_ms / ms)

    # ── FP local maximum in user-configurable window ────────────────────────
    fp_localmax = {}
    _lt_ms_fp = log_time.values.astype(float) * ms
    for _col_fp in data_cols:
        _recon_fp = Raw_recon_DF[_col_fp].values.astype(float)
        _mask_fp = (_lt_ms_fp >= _fp_lo_ms) & (_lt_ms_fp <= _fp_hi_ms)
        if np.any(_mask_fp):
            _idx_fp = int(np.argmax(_recon_fp[_mask_fp]))
            fp_localmax[_col_fp] = float(_lt_ms_fp[_mask_fp][_idx_fp])
        else:
            fp_localmax[_col_fp] = None

    # ── reference time indexes ────────────────────────────────────────────────
    def tidx(t: float) -> int:
        return _imin(sf[x_col].sub(t).abs())

    if fluorometer == 'MULTI-COLOR-PAM / Dual PAM (Heinz Walz GmbH)':
        F50us_idx  = tidx(0.05);   FK_idx     = tidx(0.3)
        F50ms_idx  = tidx(50);     F100ms_idx = tidx(100)
        F200ms_idx = tidx(200);    F300ms_idx = tidx(300)
    elif fluorometer in ('Aquapen', 'HandyPEA'):
        F50us_idx  = tidx(50);     FK_idx     = tidx(300)
        F50ms_idx  = tidx(50000);  F100ms_idx = tidx(100000)
        F200ms_idx = tidx(200000); F300ms_idx = tidx(300000)
    elif fluorometer == 'FL6000':
        F50us_idx  = tidx(5e-5);   FK_idx     = tidx(3e-4)
        F50ms_idx  = tidx(0.05);   F100ms_idx = tidx(0.1)
        F200ms_idx = tidx(0.2);    F300ms_idx = tidx(0.3)
    elif fluorometer in ('OJIPImaging', 'PlantECG'):
        F50us_idx  = tidx(0.05);   FK_idx     = tidx(0.3)
        F50ms_idx  = tidx(50);     F100ms_idx = tidx(100)
        F200ms_idx = tidx(200);    F300ms_idx = tidx(300)
    else:
        raise ValueError(f'Unknown fluorometer: {fluorometer}')

    # ── F0 reference time for the O marker ──────────────────────────────────
    # Must match the time at which the F0 VALUE is defined so the O marker,
    # the normalisation zero, and the reported F0 all refer to the same point.
    #   HandyPEA  → 20 µs (Strasser convention, = F0_index)
    #   AquaPen   → 40 µs (instrument firmware; manual rounds to "50 µs"
    #                but Fo = Raw(40 µs) − Bckg, verified from data files)
    #   Others    → F50us_idx (~50 µs, Strasser convention)
    # A user-supplied f0_time_ms override always takes priority.
    if _f0_time_user_override:
        _f0_time_native = float(sf[x_col].iloc[F0_index])   # reflects line 2709 override
    elif fluorometer in ('HandyPEA', 'PlantECG'):
        _f0_time_native = float(sf[x_col].iloc[F0_index])   # 20 µs / 10 µs (first point)
    elif fluorometer == 'Aquapen':
        _f0_time_native = float(sf[x_col].iloc[tidx(40)])   # 40 µs → 41 µs data point
    else:
        _f0_time_native = float(sf[x_col].iloc[int(F50us_idx)])  # ~50 µs

    # Guard: if F50us and FK resolve to the same index (time axis lacks
    # sub-ms resolution, common for imaging-PAM), widen the interval so M₀
    # reflects the actual initial slope over the nearest available time points.
    if F50us_idx == FK_idx:
        FK_idx = min(int(F50us_idx) + 2, len(sf) - 1)
        if FK_idx == F50us_idx:          # only 1-2 data points total
            FK_idx = len(sf) - 1

    # ── resolve the FJ / FI timings — SINGLE source of truth ─────────────────
    # These timings are used for BOTH the reported t(FJ)/t(FI) and the FJ/FI
    # value lookup below.  They used to be resolved twice, independently: the
    # value path read `FJ_deriv` (the D2 *minimum*) unconditionally while the
    # reported path ran `_resolve_user_timing()` (the D2 *zero-crossing* in the
    # default mode).  The minimum always precedes the crossing, so the reported
    # t(FJ) and the FJ value referred to different points on the curve — the
    # bug Sylvain Poque reported (FJ read 3-4 rows before t(FJ)).  Curves that
    # hit the fallback agreed only by accident, both paths collapsing onto
    # `fj_fallback_ms`.
    _fj_mode = fj_detect_mode or fjfi_detect_mode
    _fi_mode = fi_detect_mode or fjfi_detect_mode
    # Legacy kill-switch. The detect modes are now the only control ('fixed'
    # means "don't detect"), and the UI's use_deriv_timing was already just
    # `fj_mode != 'fixed' or fi_mode != 'fixed'`.  None (the default) means
    # "defer to the modes"; an explicit False still forces detection off, so
    # older API callers keep their semantics.
    if use_deriv_timing is False:
        _fj_mode = _fi_mode = 'fixed'
    _lt_native = log_time.values.astype(float)

    _fj_user = _resolve_user_timing(
        _fj_mode, _fj_d2z, FJ_deriv.get(fname), FJ_infl.get(fname), fj_time_ms, ms)
    _fi_user = _resolve_user_timing(
        _fi_mode, _fi_d2z, FI_deriv.get(fname), FI_infl.get(fname), fi_time_ms, ms)

    _fj_user, _fj_detect_status = _validate_timing_signal(
        _fj_mode, _fj_user, _fj_d2z, fj_fallback_ms, ms,
        D3_DF, fname, _lt_native, ranges['FJ'][0], ranges['FJ'][1],
        max_log_dist=fj_logdec, allow_missing=allow_missing)
    _fi_user, _fi_detect_status = _validate_timing_signal(
        _fi_mode, _fi_user, _fi_d2z, fi_fallback_ms, ms,
        D3_DF, fname, _lt_native, ranges['FI'][0], ranges['FI'][1],
        max_log_dist=fi_logdec, allow_missing=allow_missing)

    # Biological ordering FJ < FI.  Previously enforced by restoring the
    # caller's fixed times; the fallback timings are the better target because
    # they are what the detection modes already fall back to individually.
    # When allow_missing produces NaN, skip the guard (NaN means "not found").
    _fj_nan = np.isnan(_fj_user) if isinstance(_fj_user, float) else False
    _fi_nan = np.isnan(_fi_user) if isinstance(_fi_user, float) else False
    if not _fj_nan and not _fi_nan and not (_fj_user < _fi_user):
        _fj_user, _fi_user = fj_fallback_ms, fi_fallback_ms
        _fj_detect_status = _fi_detect_status = 'fallback'

    fj_time_ms, fi_time_ms = _fj_user, _fi_user
    FJ_time = fj_time_ms / ms if not _fj_nan else float('nan')
    FI_time = fi_time_ms / ms if not _fi_nan else float('nan')
    _deriv_timing_used = (_fj_mode != 'fixed') or (_fi_mode != 'fixed')

    FJ_idx = tidx(FJ_time) if not _fj_nan else None
    FI_idx = tidx(FI_time) if not _fi_nan else None

    # ── read the fluorescence values at those timings ────────────────────────
    # `value_readout` selects nearest-sample / interpolated / reconstructed.
    # Applied uniformly to every "value at a specified time" lookup (F50, FK,
    # FJ, FI, FM, FP, FQ).  F0 is an anchor at a defined index and stays
    # as-is.  The _fv_scalar used for reconstructed back-transform is always
    # the RAW FM − F0 (the spline normalisation ceiling) — not the readout FM.
    _vr = value_readout if value_readout in _VALUE_READOUTS else 'interp'
    _x_native = sf[x_col].values.astype(float)
    _recon_v  = Raw_recon_DF[fname].values.astype(float)
    _f0_scalar = _fscalar(F0[fname])
    _fv_scalar = _fscalar(FM[fname]) - _f0_scalar

    def _read(t_native):
        return _read_value_at(_vr, t_native, _x_native,
                              sf[fname].values.astype(float),
                              recon_v=_recon_v, log_time_native=_lt_native,
                              f0=_f0_scalar, fv=_fv_scalar)

    F50 = pd.Series({fname: _read(float(sf[x_col].iloc[int(F50us_idx)]))})
    FK  = pd.Series({fname: _read(float(sf[x_col].iloc[int(FK_idx)]))})
    FJ  = pd.Series({fname: _read(FJ_time) if not _fj_nan else float('nan')})
    FI  = pd.Series({fname: _read(FI_time) if not _fi_nan else float('nan')})

    # ── JIP parameters ────────────────────────────────────────────────────────
    _jip = _compute_jip_params(F0, FM, FK, F50, FJ, FI)
    FV, FVFM, M0 = _jip['FV'], _jip['FVFM'], _jip['M0']
    VJ, VI = _jip['VJ'], _jip['VI']
    OJ, JI, IP = _jip['OJ'], _jip['JI'], _jip['IP']
    PSIE0, PSIR0, DELTAR0 = _jip['PSIE0'], _jip['PSIR0'], _jip['DELTAR0']
    PHIE0, PHIR0 = _jip['PHIE0'], _jip['PHIR0']
    TR0RC, ABSRC = _jip['TR0RC'], _jip['ABSRC']
    ET0RC, RE0RC, DI0RC = _jip['ET0RC'], _jip['RE0RC'], _jip['DI0RC']

    # ── phase slopes (fluorescence rise rate between O-J, J-I, I-P) ──────────
    # Same resolved timings as the FJ/FI values, so the slopes cannot reference
    # a third, different set of J/I positions.
    _fj_t = _fj_user
    _fi_t = _fi_user
    _fp_t, _fp_ref_mode = _resolve_fp_timing(
        p_point_mode, fp_localmax.get(fname), FP_deriv.get(fname),
        Raw_recon_DF[fname].values, log_time, ms, ranges, Infl_DF, fname,
        allow_missing=allow_missing)
    _f0_t = float(sf[x_col].iloc[int(F50us_idx)]) * ms
    _f0_v = _fscalar(F0[fname])
    _fj_v = _fscalar(FJ[fname])
    _fi_v = _fscalar(FI[fname])
    _fm_v = _fscalar(FM[fname])

    slope_OJ = pd.Series([_compute_phase_slope(_fj_v, _f0_v, _fj_t, _f0_t)], index=[fname], name=fname)
    slope_JI = pd.Series([_compute_phase_slope(_fi_v, _fj_v, _fi_t, _fj_t)], index=[fname], name=fname)
    slope_IP = pd.Series([_compute_phase_slope(_fm_v, _fi_v, _fp_t if _fp_t else _fi_t + 100,
                                               _fi_t)], index=[fname], name=fname)

    # ── FI-FP dip detection ────────────────────────────────────────────────────
    _lt_ms = log_time.values.astype(float) * ms
    dip_IP_present, dip_IP_time_ms_val, dip_IP_amplitude_val, dip_IP_d1_min_val = \
        _detect_fi_fp_dip(
            np.array(D1_DF[fname].values, dtype=float),
            np.array(Raw_recon_DF[fname].values, dtype=float),
            _lt_ms, _fi_t if _fi_t else fi_time_ms,
            _fp_t if _fp_t else float(_lt_ms[-1]))

    # ── areas + FM timing ─────────────────────────────────────────────────────
    AREAOJ, AREAJI, AREAIP, AREAOP, FM_timings = _calc_areas_fm_timing(
        sf, data_cols, FJ_idx, FI_idx, ms,
        F50ms_idx, F100ms_idx, F200ms_idx, F300ms_idx)
    SM    = AREAOP / FV
    N_val = SM * M0 * (1 / VJ)

    # ── Q point / early-S detection ───────────────────────────────────────────
    # Pass raw FM/F0 so output values are in raw fluorescence units
    _pq = _detect_pq_transition(
        Raw_recon_DF[fname].values, log_time.values, ms,
        _fp_t, _safe(FM_timings.get(fname)), _fm_v, _f0_v,
        s_point_mode=s_point_mode,
        d2_vals=D2_DF[fname].values,
        fq_expected_ms=fq_expected_ms, fq_logdec=fq_logdec)

    # ── Apply value_readout to FP, FQ (NOT FM) ──────────────────────────────
    # FM is a measured maximum — never re-read through value_readout.
    # FP and FQ timings can fall between samples.
    _fm_time_ms = FM_timings.get(fname)
    FP_val = _read(float(_fp_t) / ms) if (_fp_t is not None and np.isfinite(_fp_t)) else None
    if _pq['FQ_time_ms'] is not None:
        _pq['FQ'] = _read(float(_pq['FQ_time_ms']) / ms)
        _fm_ref_t = float(_fm_time_ms) if (_fm_time_ms is not None
                                            and np.isfinite(float(_fm_time_ms))) else _fp_t
        if _fm_ref_t is not None:
            _dt_pq = _pq['FQ_time_ms'] - _fm_ref_t
            _pq_fq = float(_pq['FQ'])
            _pq_fm = _fscalar(FM[fname])
            _pq['PQ_amplitude'] = _pq_fq - _pq_fm
            _pq['slope_PQ'] = (_pq_fq - _pq_fm) / _dt_pq if _dt_pq > 0 else None
            _fv_pq = _pq_fm - _fscalar(F0[fname])
            _pq['PQ_rel'] = (_pq_fq - _pq_fm) / _fv_pq if _fv_pq != 0 else None

    # SM and N depend on areas (computed above) + JIP params (already computed)
    _fm_v   = _fscalar(FM[fname])
    slope_IP = pd.Series([_compute_phase_slope(_fm_v, _fi_v,
                          _fp_t if _fp_t else _fi_t + 100, _fi_t)],
                         index=[fname], name=fname)
    SM      = AREAOP / FV
    N_val   = SM * M0 * (1 / VJ)

    # ── fit quality (evaluated on fitted / non-trimmed region only) ───────────
    _y_raw_dn      = np.array(dn_df[fname].values, dtype=float)
    _y_recon_at_raw = _y_raw_dn - np.array(Resid_DF[fname].values, dtype=float)
    _d2_vals       = np.array(D2_DF[fname].values, dtype=float)
    _q_start = _fit_start_index(dn_df, trim_first)
    _q_end   = len(_y_raw_dn) - trim_last if trim_last > 0 else len(_y_raw_dn)
    fq = _fit_quality(_y_raw_dn[_q_start:_q_end],
                      _y_recon_at_raw[_q_start:_q_end],
                      _d2_vals, method=fit_method)

    # ── detection method label (for table display) ─────────────────────────
    _fj_ref_label = _build_ref_label(_fj_mode, _fj_detect_status, _fj_user, fj_fallback_ms)
    _fi_ref_label = _build_ref_label(_fi_mode, _fi_detect_status, _fi_user, fi_fallback_ms)

    # ── build result dict ─────────────────────────────────────────────────────
    result = {
        'F0':  _safe(F0[fname]),  'FM': _safe(FM[fname]),
        'FK':  _safe(FK[fname]),  'F50': _safe(F50[fname]),
        'FJ':  _safe(FJ[fname]),  'FI':  _safe(FI[fname]),
        'FP':  _safe(FP_val),
        'FV':  _safe(FV[fname]),
        'FJ_time_user_ms':    _safe(_fj_user),
        'FI_time_user_ms':    _safe(_fi_user),
        'FJ_ref': _fj_ref_label,
        'FI_ref': _fi_ref_label,
        'FJ_detect_status':   _fj_detect_status,
        'FI_detect_status':   _fi_detect_status,
        'FJ_time_deriv_ms':   _t_safe(FJ_deriv.get(fname), ms),
        'FI_time_deriv_ms':   _t_safe(FI_deriv.get(fname), ms),
        'FP_time_deriv_ms':   _t_safe(FP_deriv.get(fname), ms),
        'FJ_time_inflect_ms': _t_safe(FJ_infl.get(fname),  ms),
        'FI_time_inflect_ms': _t_safe(FI_infl.get(fname),  ms),
        'FP_time_inflect_ms': _t_safe(FP_infl.get(fname),  ms),
        'FJ_time_d2zero_ms':  float(_fj_d2z) * ms if _fj_d2z is not None else None,
        'FI_time_d2zero_ms':  float(_fi_d2z) * ms if _fi_d2z is not None else None,
        'FJ_conf': _safe(fjifp_conf['FJ'].get(fname)),
        'FI_conf': _safe(fjifp_conf['FI'].get(fname)),
        'FP_conf': _safe(fjifp_conf['FP'].get(fname)),
        'FJ_d2_depth': _safe(d2_depths['FJ'].get(fname)),
        'FI_d2_depth': _safe(d2_depths['FI'].get(fname)),
        'FP_d2_depth': _safe(d2_depths['FP'].get(fname)),
        'FP_time_localmax_ms': fp_localmax.get(fname),
        'FP_time_user_ms': _safe(_fp_t),
        'FP_ref': {'d2_min': 'D2 minimum', 'local_max': 'Local max',
                   'd2_zero': 'D2 zero-crossing',
                   'global_max': 'Global max (FM)',
                   'missing': 'Not detected',
                   'local_max→d2_min': 'Local max \u2192 D2 min (fallback)',
                   'local_max→global_max': 'Local max \u2192 FM (fallback)',
                   'd2_min→local_max': 'D2 min \u2192 Local max (fallback)',
                   'd2_min→global_max': 'D2 min \u2192 FM (fallback)',
                   'd2_zero→local_max': 'D2 zero \u2192 Local max (fallback)',
                   'd2_zero→global_max': 'D2 zero \u2192 FM (fallback)',
                   }.get(_fp_ref_mode, _fp_ref_mode),
        'F0_time_ms':  _safe(_f0_time_native * ms),
        'FM_time_ms':  _safe(FM_timings.get(fname)),
        'Area_OJ': _safe(AREAOJ[fname]),  'Area_JI': _safe(AREAJI[fname]),
        'Area_IP': _safe(AREAIP[fname]),  'Area_OP': _safe(AREAOP[fname]),
        'poly_infl_ms':    poly_oj[fname]['poly_infl_ms'],
        'poly_fi_infl_ms': poly_oi[fname]['poly_infl_ms'],
        # JIP computed parameters
        'FVFM': _safe(FVFM[fname]),    'VJ': _safe(VJ[fname]),
        'VI': _safe(VI[fname]),        'M0': _safe(M0[fname]),
        'PSIE0': _safe(PSIE0[fname]),  'PSIR0': _safe(PSIR0[fname]),
        'DELTAR0': _safe(DELTAR0[fname]),
        'PHIE0': _safe(PHIE0[fname]),  'PHIR0': _safe(PHIR0[fname]),
        'ABSRC': _safe(ABSRC[fname]),  'TR0RC': _safe(TR0RC[fname]),
        'ET0RC': _safe(ET0RC[fname]),  'RE0RC': _safe(RE0RC[fname]),
        'DI0RC': _safe(DI0RC[fname]),
        'OJ': _safe(OJ[fname]),  'JI': _safe(JI[fname]),  'IP': _safe(IP[fname]),
        'SM': _safe(SM[fname]),  'N':  _safe(N_val[fname]),
        # Phase slopes (fluorescence rise rate, r.u. / ms)
        'slope_OJ': _safe(slope_OJ[fname]),
        'slope_JI': _safe(slope_JI[fname]),
        'slope_IP': _safe(slope_IP[fname]),
        # FI-FP dip detection
        'dip_IP_present':   dip_IP_present,
        'dip_IP_time_ms':   _safe(dip_IP_time_ms_val) if dip_IP_time_ms_val is not None else None,
        'dip_IP_amplitude': _safe(dip_IP_amplitude_val) if dip_IP_amplitude_val is not None else None,
        'dip_IP_d1_min':    _safe(dip_IP_d1_min_val) if dip_IP_d1_min_val is not None else None,
        # Q point / early S (post-P decline)
        'FQ': _pq['FQ'], 'FQ_time_ms': _pq['FQ_time_ms'],
        'slope_PQ': _pq['slope_PQ'], 'PQ_amplitude': _pq['PQ_amplitude'],
        'PQ_rel': _pq['PQ_rel'], 'FQ_ref': _pq['FQ_ref'],
        'F_earlyS': _pq['F_earlyS'], 'F_earlyS_time_ms': _pq['F_earlyS_time_ms'],
        'slope_P_earlyS': _pq['slope_P_earlyS'], 'P_earlyS_amplitude': _pq['P_earlyS_amplitude'],
        'P_earlyS_rel': _pq['P_earlyS_rel'],
        'slope_Q_earlyS': _pq['slope_Q_earlyS'], 'Q_earlyS_amplitude': _pq['Q_earlyS_amplitude'],
        'Q_earlyS_rel': _pq['Q_earlyS_rel'],
        'deriv_timing_used': _deriv_timing_used,
        'value_readout': _vr,
        # How the analysis basis differs from the uploaded values — see
        # _basis_correction(). JS rebuilds plotted/exported curves from these.
        'basis_drop': basis_drop,
        'basis_offset': _safe(basis_offset),
        **fq,
    }

    if include_curves:
        # Drop the non-positive pre-illumination baseline from the raw-axis
        # display arrays (see ojip_process for the full rationale): a t ≤ 0 point
        # makes the log-axis charts fall back to a ~10 ms floor and hide the rise.
        _t_disp = np.asarray(sf[x_col].values, dtype=float)
        _disp0  = int(np.argmax(_t_disp > 0)) if (_t_disp > 0).any() else 0
        result['time_raw_ms'] = (sf[x_col].iloc[_disp0:].astype(float) * ms).tolist()
        result['time_log_ms'] = (log_time.astype(float) * ms).tolist()
        result['curves'] = {
            'raw':           [_safe(v) for v in sf[fname].iloc[_disp0:]],
            'shifted_F0':    [_safe(v) for v in shifted_zero_df[fname].iloc[_disp0:]],
            'shifted_FM':    [_safe(v) for v in shifted_max_df[fname].iloc[_disp0:]],
            'double_norm':   [_safe(v) for v in dn_df[fname].iloc[_disp0:]],
            'residuals':     [_safe(v) for v in Resid_DF[fname].iloc[_disp0:]],
            'reconstructed': [_safe(v) for v in Raw_recon_DF[fname]],
            'd1':            [_safe(v) for v in D1_DF[fname]],
            'd2':            [_safe(v) for v in D2_DF[fname]],
            'd3':            [_safe(v) for v in D3_DF[fname]],
            'd2_smooth':     [_safe(v) for v in D2_smooth_DF[fname]] if D2_smooth_DF is not None else None,
            'd3_smooth':     [_safe(v) for v in D3_smooth_DF[fname]] if D3_smooth_DF is not None else None,
            'poly_oj_time_ms': poly_oj[fname]['poly_oj_time_ms'],
            'poly_oj_d2':      poly_oj[fname]['poly_oj_d2'],
            'poly_oi_time_ms': poly_oi[fname]['poly_oj_time_ms'],
            'poly_oi_d2':      poly_oi[fname]['poly_oj_d2'],
        }
        if fname in method_extras:
            result['curves']['method_fit'] = method_extras[fname]

    if densify_info:
        result['densify_info'] = densify_info

    # Method-specific key_values (analyze_one_curve result is flat, not nested by fname)
    _me = method_extras.get(fname)
    if _me and fit_method == 'three_exp':
        for k in ('A_OJ', 'A_JI', 'A_IP', 'tau_OJ_ms', 'tau_JI_ms', 'tau_IP_ms'):
            result[k] = _me.get(k)
    elif _me and fit_method == 'gaussian_d1':
        for g in range(_me.get('n_gaussians', 0)):
            result[f'gauss_center_{g+1}_ms'] = _me['centers_ms'][g] if g < len(_me.get('centers_ms', [])) else None
            result[f'gauss_sigma_{g+1}']     = _me['sigmas'][g]     if g < len(_me.get('sigmas', []))     else None
            result[f'gauss_amp_{g+1}']       = _me['amplitudes'][g] if g < len(_me.get('amplitudes', [])) else None

    return result


# ─── routes ─────────────────────────────────────────────────────────────────

@OJIP_data_analysis.route('/OJIP', methods=['GET'])
def ojip_page():
    return render_template('OJIP_analysis.html')

@OJIP_data_analysis.route('/OJIP_data_analysis', methods=['GET'])
def ojip_page_redirect():
    return redirect(url_for('OJIP_data_analysis.ojip_page'), 301)


@OJIP_data_analysis.route('/api/ojip_process', methods=['POST'])
# No state is mutated and nothing is persisted — this endpoint is pure
# computation over posted data — so exemption carries no CSRF risk, and it
# removes the failure mode where base.html's meta CSRF token expires
# (WTF_CSRF_TIME_LIMIT, 1 h) on a long-open page and every POST from JS
# then 400s with an HTML error page the caller cannot parse as JSON.
@csrf.exempt
def ojip_process():
    upload_folder = UPLOAD_FOLDER
    if not os.path.isdir(upload_folder):
        os.mkdir(upload_folder)

    if 'OJIP_files' not in request.files:
        return jsonify({'status': 'error', 'message': 'No files received.'}), 400

    files = request.files.getlist('OJIP_files')
    if not files or secure_filename(files[0].filename or '') == '':
        return jsonify({'status': 'error', 'message': 'Please select one or more files.'}), 400

    fluorometer = request.form.get('fluorometer', '')
    kr = int(request.form.get('knots_reduction_factor', 10))
    fit_method_proc = request.form.get('fit_method', 'logspline')
    trim_first_proc = int(request.form.get('trim_first', 0))
    trim_last_proc  = int(request.form.get('trim_last',  0))
    background_mode = request.form.get('background_mode', 'auto')
    background_n    = int(request.form.get('background_n', 1) or 1)
    f0_source       = request.form.get('f0_source', 'instrument')
    knot_placement  = request.form.get('knot_placement', 'quantile')
    _f0_raw_proc    = request.form.get('f0_time_ms', None)
    f0_time_ms_proc = float(_f0_raw_proc) if _f0_raw_proc not in (None, '') else None
    reduce_size = request.form.get('checkbox_reduce_file_size') == 'checked'
    # Tri-state: absent → None (defer to the detect modes), 'false' → legacy
    # kill-switch that forces both FJ/FI modes to 'fixed'.
    _udt_raw_proc = request.form.get('use_deriv_timing', None)
    use_deriv_timing_proc = (None if _udt_raw_proc in (None, '')
                             else _udt_raw_proc == 'true')
    p_point_mode_proc = request.form.get('p_point_mode', 'd2_min')
    s_point_mode_proc = request.form.get('s_point_mode', 'd2_min')
    fjfi_detect_mode_proc = request.form.get('fjfi_detect_mode', 'd2_zero')
    fj_detect_mode_proc = request.form.get('fj_detect_mode') or fjfi_detect_mode_proc
    fi_detect_mode_proc = request.form.get('fi_detect_mode') or fjfi_detect_mode_proc
    fj_fallback_ms_proc = float(request.form.get('fj_fallback_ms', 2.0))
    fi_fallback_ms_proc = float(request.form.get('fi_fallback_ms', 30.0))
    fj_logdec_proc = float(request.form.get('fj_logdec', _D2Z_MAX_LOG_DIST_DEFAULT))
    fi_logdec_proc = float(request.form.get('fi_logdec', _D2Z_MAX_LOG_DIST_DEFAULT))
    fp_expected_ms_proc = float(request.form.get('fp_expected_ms', 316.0))
    fp_logdec_proc = float(request.form.get('fp_logdec', 0.5))
    fq_expected_ms_proc = float(request.form.get('fq_expected_ms', 1500.0))
    fq_logdec_proc = float(request.form.get('fq_logdec', 0.3))
    value_readout_proc = request.form.get('value_readout', 'interp')
    allow_missing_proc = request.form.get('allow_missing') == 'checked'
    FJ_time_ms = float(request.form.get('FJ_time', 2.0))
    FI_time_ms = float(request.form.get('FI_time', 30.0))

    if FJ_time_ms >= FI_time_ms:
        return jsonify({'status': 'error', 'message': 'FJ time must be less than FI time.'}), 400
    if len(files) > 100:
        return jsonify({'status': 'error', 'message': 'Maximum 100 files allowed.'}), 400

    try:
        x_col, x_unit, y_unit, _, allowed_ext, ranges = _axis_cfg(fluorometer)
    except ValueError:
        import traceback; traceback.print_exc()
        return jsonify({'status': 'error', 'message': 'An internal server error occurred.'}), 400

    ms = _ms_factor(fluorometer)
    # Override FP range with user-configurable window
    _fp_lo_ms_proc = fp_expected_ms_proc / (10 ** fp_logdec_proc)
    _fp_hi_ms_proc = fp_expected_ms_proc * (10 ** fp_logdec_proc)
    ranges['FP'] = (_fp_lo_ms_proc / ms, _fp_hi_ms_proc / ms)

    FJ_time = FJ_time_ms / ms   # native units
    FI_time = FI_time_ms / ms

    # ── parse files ──────────────────────────────────────────────────────────
    Summary_file = pd.DataFrame()
    file_names_list = []
    last_fname = 'ojip'

    for file_number, file in enumerate(files):
        fname_no_ext = str.lower(os.path.splitext(file.filename or '')[0])
        ext = str.lower(os.path.splitext(file.filename or '')[1])
        fname_full = secure_filename(file.filename or '')
        last_fname = fname_no_ext

        if fname_no_ext in file_names_list:
            return jsonify({'status': 'error',
                            'message': f'Duplicate filename: "{fname_no_ext}" — '
                                       f'please rename files so each has a unique name.'}), 400

        if ext not in allowed_ext:
            return jsonify({'status': 'error',
                            'message': f'Wrong file type for {fname_full}. Expected: {allowed_ext}. '
                                       f'Please select the appropriate fluorometer type.'}), 400

        if fluorometer == 'MULTI-COLOR-PAM / Dual PAM (Heinz Walz GmbH)':
            # pandas' default C parser — ~9× faster than engine='python' on the
            # ~64 000-row MC-PAM exports. usecols drops the empty trailing column
            # created by the line-terminating ';'.
            df = pd.read_csv(file.stream, sep=';', usecols=[0, 1])
            if str(df.columns[0]) != 'time/ms':
                return jsonify({'status': 'error',
                                'message': f'{fname_full}: first column must be "time/ms".'}), 400
            tmp = df.iloc[:, 0:2].rename(columns={df.columns[1]: fname_no_ext})
            # Downsample per file, BEFORE the outer merge: keeps the 64 000 × N
            # intermediate (and the sort/interpolate chain over it) from ever
            # materialising.  Identical zones to the legacy post-merge block.
            if reduce_size:
                tmp = _reduce_mcpam(tmp, 'time/ms')
            if file_number == 0:
                Summary_file = tmp
            else:
                Summary_file = pd.merge(Summary_file, tmp, on='time/ms', how='outer')

        elif fluorometer in ('Aquapen', 'FL6000'):
            raw = file.read().decode('utf-8', errors='replace').splitlines(keepends=True)
            df = pd.DataFrame(raw)
            df = df[0].str.split('\t', expand=True).iloc[:, :2]

            if fluorometer == 'Aquapen':
                if not df[0].astype(str).str.strip().str.contains('FluorPen|AquaPen', case=False).any():
                    return jsonify({'status': 'error',
                                    'message': f'{fname_full}: not a valid AquaPen/FluorPen file.'}), 400
                if df.shape[1] < 2:
                    return jsonify({'status': 'error',
                                    'message': f'{fname_full}: file contains no measurement data (empty recording).'}), 400
                # Strip header rows and convert types before merging to avoid Cartesian product
                good = df[0].astype(str).str.isnumeric()
                df_clean = df[good].rename(columns={df.columns[0]: 'time_us', df.columns[1]: fname_no_ext}).copy()
                df_clean['time_us'] = df_clean['time_us'].astype(int)
                df_clean[fname_no_ext] = pd.to_numeric(df_clean[fname_no_ext], errors='coerce')
                # NB: the first ~11 µs point is a background reading; dropping /
                # subtracting it is now handled uniformly by _bg_correct() in the
                # normalize block below (was a hard-coded iloc[1:] here, which
                # never reached the batch/wide FluorPen path).
                if file_number == 0:
                    Summary_file = df_clean
                else:
                    Summary_file = pd.merge(Summary_file, df_clean[['time_us', fname_no_ext]], on='time_us', how='outer')
            else:  # FL6000
                if not df[0].astype(str).str.strip().str.contains('Fluorometer', case=False).any():
                    return jsonify({'status': 'error',
                                    'message': f'{fname_full}: not a valid FL6000 file.'}), 400
                start = df[df[0].str.strip() == 'Time'].index[0] + 1
                df = df.iloc[start:].reset_index(drop=True)
                if file_number == 0:
                    Summary_file = df.rename(columns={df.columns[0]: 'time_s', df.columns[1]: fname_no_ext})
                else:
                    tmp = df.rename(columns={df.columns[0]: 'time_s', df.columns[1]: fname_no_ext})
                    Summary_file = pd.merge(Summary_file, tmp[['time_s', fname_no_ext]], on='time_s', how='outer')

        file_names_list.append(fname_no_ext)

    # ── clean data ───────────────────────────────────────────────────────────
    # (Aquapen: header stripping and type conversion done per-file inside the loop above)
    if fluorometer == 'FL6000':
        Summary_file = Summary_file.rename(columns={Summary_file.columns[0]: 'time_s'})
        for col in Summary_file.columns:
            Summary_file[col] = pd.to_numeric(Summary_file[col], errors='coerce')
        Summary_file = Summary_file.dropna(subset=['time_s'])

    # Sort by time and interpolate any NaN values introduced by outer-join merging
    # of files with different time axes.
    # - interpolate(method='index'): fills interior gaps using actual time values as weights
    # - ffill/bfill: fills trailing/leading NaN (beyond a file's measurement range)
    #   with the last/first real value so spline fitting never receives NaN inputs.
    time_col_name = Summary_file.columns[0]
    Summary_file = (Summary_file
                    .sort_values(time_col_name)
                    .set_index(time_col_name)
                    .interpolate(method='index')
                    .ffill()
                    .bfill()
                    .reset_index()
                    .reset_index(drop=True))

    data_cols = list(Summary_file.columns[1:])
    n_files = len(data_cols)

    # Background / first-point correction (AquaPen/FluorPen only). Single-file
    # uploads carry no Bckg/Fo footer (the loader keeps only numeric rows), so
    # 'auto' here means "drop the first point" — identical to the old iloc[1:].
    if fluorometer == 'Aquapen':
        Summary_file, _ = _bg_correct(Summary_file, x_col, data_cols,
                                      background_mode, background_n, None)

    # ── normalize ────────────────────────────────────────────────────────────
    # Always auto-detect F0 first.
    if fluorometer == 'MULTI-COLOR-PAM / Dual PAM (Heinz Walz GmbH)':
        F0_index = _imin(Summary_file[x_col].sub(0.01).abs())
    elif fluorometer == 'HandyPEA':
        F0_index = _imin(Summary_file[x_col].sub(20).abs())
    else:
        F0_index = _imin(Summary_file[x_col].sub(0).abs())
    F0 = Summary_file[data_cols].loc[F0_index]

    # F0 time override: move only the F0 data point to the user-specified time.
    if f0_time_ms_proc is not None:
        f0_native_target = f0_time_ms_proc / ms
        Summary_file.loc[F0_index, x_col] = f0_native_target
    FM = Summary_file[data_cols].max()

    OJIP_shifted_to_zero = pd.concat([
        Summary_file.iloc[:, 0],
        Summary_file[data_cols].subtract(F0, axis=1)
    ], axis=1)
    OJIP_shifted_to_max = pd.concat([
        Summary_file.iloc[:, 0],
        Summary_file[data_cols].add(abs(FM - FM.max()), axis=1)
    ], axis=1)
    FMFORNORM = OJIP_shifted_to_zero[data_cols].max()
    OJIP_double_normalized = pd.concat([
        Summary_file.iloc[:, 0],
        OJIP_shifted_to_zero[data_cols].div(FMFORNORM, axis=1)
    ], axis=1)

    # ── spline fitting ───────────────────────────────────────────────────────
    _spline_method_proc = 'logspline' if fit_method_proc in _DETECTION_METHODS else fit_method_proc
    try:
        Raw_recon_DF, D1_DF, D2_DF, D3_DF, Resid_DF, Infl_DF, log_time, \
            D2_smooth_DF, D3_smooth_DF, _densify = _fit_curves(
            OJIP_double_normalized, x_col, kr, method=_spline_method_proc,
            trim_first=trim_first_proc, trim_last=trim_last_proc,
            knot_placement=knot_placement)
    except Exception:
        import traceback; traceback.print_exc()
        return jsonify({'status': 'error', 'message': 'Spline fitting failed.'}), 400

    poly_oj = _fit_oj_polynomial(OJIP_double_normalized, x_col, ms)                          # FJ window 0.5–5 ms
    poly_oi = _fit_oj_polynomial(OJIP_double_normalized, x_col, ms, oj_lo_ms=9.0, oj_hi_ms=100.0)   # FI window 9–100 ms

    # ── method-specific fits ─────────────────────────────────────────────────
    three_exp_res_proc = _fit_three_exponential(OJIP_double_normalized, x_col, ms) if fit_method_proc == 'three_exp' else None
    piecewise_res_proc = _fit_piecewise_linear(OJIP_double_normalized, x_col, ms)  if fit_method_proc == 'piecewise' else None
    gauss_d1_res_proc  = _fit_d1_gaussians(D1_DF, x_col, ms)                      if fit_method_proc == 'gaussian_d1' else None

    # ── find FJ/FI/FP ────────────────────────────────────────────────────────
    _use_poly_proc = (fit_method_proc == 'polynomial')
    _fjfi_method_proc = fit_method_proc if fit_method_proc in _DETECTION_METHODS else 'd2_min'
    try:
        FJ_deriv, FI_deriv, FP_deriv, FJ_infl, FI_infl, FP_infl, fjifp_conf, method_extras_proc, d2_depths_proc = _find_fjfifp(
            D2_DF, D3_DF, x_col, ranges, data_cols, Infl_DF,
            fj_expect=FJ_time, fi_expect=FI_time,
            poly_oj=poly_oj,
            poly_oi=poly_oi,
            ms_factor=ms,
            method=_fjfi_method_proc,
            D1_DF=D1_DF,
            three_exp_results=three_exp_res_proc,
            piecewise_results=piecewise_res_proc,
            gaussian_d1_results=gauss_d1_res_proc,
            allow_missing=allow_missing_proc)
    except ValueError:
        import traceback; traceback.print_exc()
        return jsonify({'status': 'error', 'message': 'An internal server error occurred.'}), 400

    # ── FP local maximum in user-configurable window ────────────────────────
    fp_localmax_proc = {}
    _lt_ms_fp_proc = log_time.values.astype(float) * ms
    for _col_fp in data_cols:
        _recon_fp = Raw_recon_DF[_col_fp].values.astype(float)
        _mask_fp = (_lt_ms_fp_proc >= _fp_lo_ms_proc) & (_lt_ms_fp_proc <= _fp_hi_ms_proc)
        if np.any(_mask_fp):
            _idx_fp = int(np.argmax(_recon_fp[_mask_fp]))
            fp_localmax_proc[_col_fp] = float(_lt_ms_fp_proc[_mask_fp][_idx_fp])
        else:
            fp_localmax_proc[_col_fp] = None

    # ── reference time indexes ───────────────────────────────────────────────
    def tidx(t: float) -> int: return _imin(Summary_file[x_col].sub(t).abs())

    if fluorometer == 'MULTI-COLOR-PAM / Dual PAM (Heinz Walz GmbH)':
        F50us_idx  = tidx(0.05);  FK_idx     = tidx(0.3)
        F50ms_idx  = tidx(50);    F100ms_idx = tidx(100)
        F200ms_idx = tidx(200);   F300ms_idx = tidx(300)
    elif fluorometer in ('Aquapen', 'HandyPEA'):
        F50us_idx  = tidx(50);    FK_idx     = tidx(300)
        F50ms_idx  = tidx(50000); F100ms_idx = tidx(100000)
        F200ms_idx = tidx(200000);F300ms_idx = tidx(300000)
    elif fluorometer == 'FL6000':
        F50us_idx  = tidx(5e-5);  FK_idx     = tidx(3e-4)
        F50ms_idx  = tidx(0.05);  F100ms_idx = tidx(0.1)
        F200ms_idx = tidx(0.2);   F300ms_idx = tidx(0.3)
    elif fluorometer in ('OJIPImaging', 'PlantECG'):
        F50us_idx  = tidx(0.05);  FK_idx     = tidx(0.3)
        F50ms_idx  = tidx(50);    F100ms_idx = tidx(100)
        F200ms_idx = tidx(200);   F300ms_idx = tidx(300)
    else:
        raise ValueError(f'Unknown fluorometer: {fluorometer}')

    if F50us_idx == FK_idx:
        FK_idx = min(int(F50us_idx) + 2, len(Summary_file) - 1)
        if FK_idx == F50us_idx:
            FK_idx = len(Summary_file) - 1

    # ── resolve FJ / FI timings PER CURVE — single source of truth ───────────
    # These feed both the reported t(FJ)/t(FI) and the FJ/FI value lookup.
    # Previously the value path derived one shared FJ_idx/FI_idx from the FIRST
    # column's D2 minimum and applied it to every curve in the upload, while
    # each curve reported its own `_resolve_user_timing()` result — so the
    # tabulated FJ/FI did not correspond to the tabulated t(FJ)/t(FI).
    if use_deriv_timing_proc is False:      # legacy kill-switch, see analyze_one_curve
        fj_detect_mode_proc = fi_detect_mode_proc = 'fixed'
    _lt_native_proc = log_time.values.astype(float)
    _vr_proc = value_readout_proc if value_readout_proc in _VALUE_READOUTS else 'interp'
    _x_native_proc = Summary_file[x_col].values.astype(float)

    _fj_user_map, _fi_user_map = {}, {}
    _fj_status_map, _fi_status_map = {}, {}
    _fj_d2z_map, _fi_d2z_map = {}, {}
    FJ_idx, FI_idx = {}, {}
    F50_v, FK_v, FJ_v, FI_v = {}, {}, {}, {}

    for _col in data_cols:
        _fj_d2z_c = _d2_zero_in_window(Infl_DF, _col, ranges['FJ'][0], ranges['FJ'][1],
                                       expect_native=FJ_time_ms / ms)
        _fi_d2z_c = _d2_zero_in_window(Infl_DF, _col, ranges['FI'][0], ranges['FI'][1],
                                       expect_native=FI_time_ms / ms)
        _fj_d2z_map[_col], _fi_d2z_map[_col] = _fj_d2z_c, _fi_d2z_c

        _fj_u = _resolve_user_timing(fj_detect_mode_proc, _fj_d2z_c,
                                     FJ_deriv.get(_col), FJ_infl.get(_col),
                                     FJ_time_ms, ms)
        _fi_u = _resolve_user_timing(fi_detect_mode_proc, _fi_d2z_c,
                                     FI_deriv.get(_col), FI_infl.get(_col),
                                     FI_time_ms, ms)
        _fj_u, _fj_st = _validate_timing_signal(
            fj_detect_mode_proc, _fj_u, _fj_d2z_c, fj_fallback_ms_proc, ms,
            D3_DF, _col, _lt_native_proc, ranges['FJ'][0], ranges['FJ'][1],
            max_log_dist=fj_logdec_proc, allow_missing=allow_missing_proc)
        _fi_u, _fi_st = _validate_timing_signal(
            fi_detect_mode_proc, _fi_u, _fi_d2z_c, fi_fallback_ms_proc, ms,
            D3_DF, _col, _lt_native_proc, ranges['FI'][0], ranges['FI'][1],
            max_log_dist=fi_logdec_proc, allow_missing=allow_missing_proc)
        _fj_nan_c = np.isnan(_fj_u) if isinstance(_fj_u, float) else False
        _fi_nan_c = np.isnan(_fi_u) if isinstance(_fi_u, float) else False
        if not _fj_nan_c and not _fi_nan_c and not (_fj_u < _fi_u):
            _fj_u, _fi_u = fj_fallback_ms_proc, fi_fallback_ms_proc
            _fj_st = _fi_st = 'fallback'

        _fj_user_map[_col], _fi_user_map[_col] = _fj_u, _fi_u
        _fj_status_map[_col], _fi_status_map[_col] = _fj_st, _fi_st

        _fj_native = _fj_u / ms if not _fj_nan_c else float('nan')
        _fi_native = _fi_u / ms if not _fi_nan_c else float('nan')
        FJ_idx[_col] = tidx(_fj_native) if not _fj_nan_c else None
        FI_idx[_col] = tidx(_fi_native) if not _fi_nan_c else None

        _y_col    = Summary_file[_col].values.astype(float)
        _recon_c  = Raw_recon_DF[_col].values.astype(float)
        _f0_c     = _fscalar(F0[_col])
        _fv_c     = _fscalar(FM[_col]) - _f0_c

        def _read_c(t_native, _y=_y_col, _r=_recon_c, _f0=_f0_c, _fv=_fv_c):
            return _read_value_at(_vr_proc, t_native, _x_native_proc, _y,
                                  recon_v=_r, log_time_native=_lt_native_proc,
                                  f0=_f0, fv=_fv)

        F50_v[_col] = _read_c(float(Summary_file[x_col].iloc[int(F50us_idx)]))
        FK_v[_col]  = _read_c(float(Summary_file[x_col].iloc[int(FK_idx)]))
        FJ_v[_col]  = _read_c(_fj_native) if not _fj_nan_c else float('nan')
        FI_v[_col]  = _read_c(_fi_native) if not _fi_nan_c else float('nan')

    _deriv_timing_used_proc = (fj_detect_mode_proc != 'fixed'
                               or fi_detect_mode_proc != 'fixed')

    F50 = pd.Series(F50_v)[data_cols]
    FK  = pd.Series(FK_v)[data_cols]
    FJ  = pd.Series(FJ_v)[data_cols]
    FI  = pd.Series(FI_v)[data_cols]

    # ── JIP parameters ───────────────────────────────────────────────────────
    _jip = _compute_jip_params(F0, FM, FK, F50, FJ, FI)
    FV, FVFM, M0 = _jip['FV'], _jip['FVFM'], _jip['M0']
    VJ, VI = _jip['VJ'], _jip['VI']
    OJ, JI, IP = _jip['OJ'], _jip['JI'], _jip['IP']
    PSIE0, PSIR0, DELTAR0 = _jip['PSIE0'], _jip['PSIR0'], _jip['DELTAR0']
    PHIE0, PHIR0 = _jip['PHIE0'], _jip['PHIR0']
    TR0RC, ABSRC = _jip['TR0RC'], _jip['ABSRC']
    ET0RC, RE0RC, DI0RC = _jip['ET0RC'], _jip['RE0RC'], _jip['DI0RC']

    # ── areas + FM timing ────────────────────────────────────────────────────
    AREAOJ, AREAJI, AREAIP, AREAOP, FM_timings_series = _calc_areas_fm_timing(
        Summary_file, data_cols, FJ_idx, FI_idx, ms,
        F50ms_idx, F100ms_idx, F200ms_idx, F300ms_idx)
    SM = AREAOP / FV
    N  = SM * M0 * (1 / VJ)

    # ── build xlsx ───────────────────────────────────────────────────────────
    params_to_concat = [
        F0, FK, FJ, FI, FM, OJ, JI, IP, VJ, VI, M0, PSIE0, PSIR0, DELTAR0, FVFM,
        PHIE0, PHIR0, ABSRC, TR0RC, ET0RC, RE0RC, DI0RC,
        pd.Series(AREAOJ), pd.Series(AREAJI), pd.Series(AREAIP), pd.Series(AREAOP),
        SM, N, FJ_infl, FI_infl, FP_infl, FM_timings_series, FJ_deriv, FI_deriv, FP_deriv
    ]
    OJIP_param_all = pd.concat(params_to_concat, axis=1)
    OJIP_param_all.columns = [
        'Fin', 'FK', 'FJ', 'FI', 'Fmax', 'Amplitude(0-J)', 'Amplitude(J-I)', 'Amplitude(I-P)',
        'VJ', 'VI', 'M0', 'ψE0', 'ψR0', 'δR0', 'ψP0 (Fv/Fm)', 'φE0', 'φR0',
        'ABS/RC', 'TR0/RC', 'ET0/RC', 'RE0/RC', 'DI0/RC',
        'Complementary area O-J', 'Complementary area J-I',
        'Complementary area I-P', 'Complementary area (O-P)',
        'Normalized complementary area Sm', 'N (turn-over number QA)',
        'Time FJ', 'Time FI', 'Time FP', 'Time FM',
        'Time Min 2nd Deriv Pre-FJ', 'Time Min 2nd Deriv Pre-FI', 'Time Min 2nd Deriv Pre-FP'
    ]

    # ── build JSON payload ───────────────────────────────────────────────────
    # Ensure all data-column labels are plain Python strings so JSON serialises
    # them as strings (not numbers). Pandas may carry numpy scalar column names
    # when filenames consist of digits only, causing the JS to receive numeric
    # file identifiers and breaking curve_id hashing in the annotation tool.
    data_cols = [str(c) for c in data_cols]
    new_cols = [Summary_file.columns[0]] + data_cols   # preserve time-axis name
    Summary_file.columns = new_cols

    # Display arrays are plotted on a LOG time axis, which cannot render the
    # non-positive pre-illumination baseline (MC-PAM records t ≤ 0 ms before the
    # light pulse). A single x ≤ 0 point makes Chart.js abandon data-driven
    # auto-scaling and fall back to its default ~10 ms floor, hiding the whole
    # O–J rise. Drop the leading non-positive samples from the raw-axis display
    # arrays so every log chart auto-scales from the first real timepoint.
    # (Reconstructed / derivative arrays live on the already-positive log_time
    # grid and are left untouched. Analysis/JIP params are computed above from
    # the full Summary_file and are unaffected.)
    _t_disp = np.asarray(Summary_file.iloc[:, 0].values, dtype=float)
    _disp0  = int(np.argmax(_t_disp > 0)) if (_t_disp > 0).any() else 0

    time_raw_ms = (Summary_file.iloc[_disp0:, 0].astype(float) * ms).tolist()
    time_log_ms = (log_time.astype(float) * ms).tolist()

    curves = {}
    for i, fname in enumerate(data_cols, start=1):
        curves[fname] = {
            'raw':          [_safe(v) for v in Summary_file.iloc[_disp0:, i]],
            'shifted_F0':   [_safe(v) for v in OJIP_shifted_to_zero.iloc[_disp0:, i]],
            'shifted_FM':   [_safe(v) for v in OJIP_shifted_to_max.iloc[_disp0:, i]],
            'double_norm':  [_safe(v) for v in OJIP_double_normalized.iloc[_disp0:, i]],
            'residuals':    [_safe(v) for v in Resid_DF.iloc[_disp0:, i]],
            'reconstructed':[_safe(v) for v in Raw_recon_DF.iloc[:, i]],
            'd1':              [_safe(v) for v in D1_DF.iloc[:, i]],
            'd2':              [_safe(v) for v in D2_DF.iloc[:, i]],
            'd3':              [_safe(v) for v in D3_DF.iloc[:, i]],
            'd2_smooth':       [_safe(v) for v in D2_smooth_DF.iloc[:, i]] if D2_smooth_DF is not None else None,
            'd3_smooth':       [_safe(v) for v in D3_smooth_DF.iloc[:, i]] if D3_smooth_DF is not None else None,
            'poly_oj_time_ms': poly_oj[fname]['poly_oj_time_ms'],
            'poly_oj_d2':      poly_oj[fname]['poly_oj_d2'],
            'poly_oi_time_ms': poly_oi[fname]['poly_oj_time_ms'],
            'poly_oi_d2':      poly_oi[fname]['poly_oj_d2'],
        }
        if fname in method_extras_proc:
            curves[fname]['method_fit'] = method_extras_proc[fname]

    # Pre-compute log-time grid in ms for slope/dip calculations
    _lt_ms_multi = log_time.values.astype(float) * ms

    key_values = {}
    for i, fname in enumerate(data_cols, start=1):
        _y_raw_p      = np.array(OJIP_double_normalized[fname].values, dtype=float)
        _y_recon_p    = _y_raw_p - np.array(Resid_DF[fname].values, dtype=float)
        _d2_p         = np.array(D2_DF.iloc[:, i].values, dtype=float)
        _qp_start = _fit_start_index(OJIP_double_normalized, trim_first_proc)
        _qp_end   = len(_y_raw_p) - trim_last_proc if trim_last_proc > 0 else len(_y_raw_p)
        fq_p = _fit_quality(_y_raw_p[_qp_start:_qp_end],
                            _y_recon_p[_qp_start:_qp_end],
                            _d2_p, method=fit_method_proc)

        # ── per-file slopes ───────────────────────────────────────────────
        # Same resolved timings as the FJ/FI values — not a third set.
        _fj_t_p = _fj_user_map[fname]
        _fi_t_p = _fi_user_map[fname]
        _fp_t_p, _fp_ref_mode_p = _resolve_fp_timing(
            p_point_mode_proc, fp_localmax_proc.get(fname), FP_deriv.get(fname),
            Raw_recon_DF[fname].values, log_time, ms, ranges, Infl_DF, fname,
            allow_missing=allow_missing_proc)
        _f0_t_p = float(Summary_file[x_col].iloc[int(F50us_idx)]) * ms
        _f0_v_p = float(F0[fname]); _fj_v_p = float(FJ[fname])  # type: ignore[arg-type]
        _fi_v_p = float(FI[fname]); _fm_v_p = float(FM[fname])  # type: ignore[arg-type]
        _sl_oj = _compute_phase_slope(_fj_v_p, _f0_v_p, _fj_t_p, _f0_t_p)
        _sl_ji = _compute_phase_slope(_fi_v_p, _fj_v_p, _fi_t_p, _fj_t_p)
        _sl_ip = _compute_phase_slope(_fm_v_p, _fi_v_p,
                                      _fp_t_p if _fp_t_p else _fi_t_p + 100, _fi_t_p)

        # ── per-file dip detection (FI-FP) ────────────────────────────────
        _recon_p = np.array(Raw_recon_DF.iloc[:, i].values, dtype=float)
        _dip_present, _dip_time, _dip_amp, _dip_d1 = _detect_fi_fp_dip(
            np.array(D1_DF.iloc[:, i].values, dtype=float), _recon_p,
            _lt_ms_multi, _fi_t_p if _fi_t_p else FI_time_ms,
            _fp_t_p if _fp_t_p else float(_lt_ms_multi[-1]))

        # ── per-file Q point / early-S detection ───────────────────────────
        _pq_p = _detect_pq_transition(
            _recon_p, log_time.values, ms,
            _fp_t_p, _safe(FM_timings_series.get(fname)), _fm_v_p, _f0_v_p,
            s_point_mode=s_point_mode_proc,
            d2_vals=D2_DF.iloc[:, i].values,
            fq_expected_ms=fq_expected_ms_proc, fq_logdec=fq_logdec_proc)

        # ── Apply value_readout to FP, FQ ─────────────────────────────────
        _y_col_p2 = Summary_file[fname].values.astype(float)
        _recon_c_p2 = Raw_recon_DF[fname].values.astype(float)
        _f0_c_p2 = _fscalar(F0[fname])
        _fv_c_p2 = _fscalar(FM[fname]) - _f0_c_p2

        def _read_p(t_native, _y=_y_col_p2, _r=_recon_c_p2, _f0=_f0_c_p2, _fv=_fv_c_p2):
            return _read_value_at(_vr_proc, t_native, _x_native_proc, _y,
                                  recon_v=_r, log_time_native=_lt_native_proc,
                                  f0=_f0, fv=_fv)

        _fp_val_p = _read_p(float(_fp_t_p) / ms) if (_fp_t_p is not None
                                                       and np.isfinite(_fp_t_p)) else None
        if _pq_p['FQ_time_ms'] is not None:
            _pq_p['FQ'] = _read_p(float(_pq_p['FQ_time_ms']) / ms)
            _fm_ref_t_p = FM_timings_series.get(fname)
            _fm_ref_t_p = float(_fm_ref_t_p) if (_fm_ref_t_p is not None
                                                   and np.isfinite(float(_fm_ref_t_p))) else _fp_t_p
            if _fm_ref_t_p is not None:
                _dt_pq_p = _pq_p['FQ_time_ms'] - _fm_ref_t_p
                _pq_fq_p = float(_pq_p['FQ'])
                _pq_fm_p = _fscalar(FM[fname])
                _pq_p['PQ_amplitude'] = _pq_fq_p - _pq_fm_p
                _pq_p['slope_PQ'] = (_pq_fq_p - _pq_fm_p) / _dt_pq_p if _dt_pq_p > 0 else None
                _fv_pq_p = _pq_fm_p - _f0_c_p2
                _pq_p['PQ_rel'] = (_pq_fq_p - _pq_fm_p) / _fv_pq_p if _fv_pq_p != 0 else None

        # Update slope_IP with readout-adjusted FM
        _fm_v_p = _fscalar(FM[fname])
        _sl_ip = _compute_phase_slope(_fm_v_p, _fi_v_p,
                                      _fp_t_p if _fp_t_p else _fi_t_p + 100, _fi_t_p)

        # ── FJ/FI timings: reuse the SAME values the FJ/FI readings used ──
        # (resolved per curve above, next to the value lookup — re-deriving
        # them here is exactly how the two drifted apart in the first place)
        _fj_d2z_p, _fi_d2z_p = _fj_d2z_map[fname], _fi_d2z_map[fname]
        _fj_user_p, _fi_user_p = _fj_user_map[fname], _fi_user_map[fname]
        _fj_ds_p,  _fi_ds_p  = _fj_status_map[fname], _fi_status_map[fname]

        key_values[fname] = {
            'F0':  _safe(F0[fname]),  'FM': _safe(FM[fname]),
            'FK':  _safe(FK[fname]),  'F50': _safe(F50[fname]),
            'FJ':  _safe(FJ[fname]),  'FI':  _safe(FI[fname]),
            'FP':  _safe(_fp_val_p),
            'FV':  _safe(FV[fname]),
            'FJ_time_user_ms':    _fj_user_p,
            'FI_time_user_ms':    _fi_user_p,
            'FJ_ref': _build_ref_label(fj_detect_mode_proc, _fj_ds_p, _fj_user_p, fj_fallback_ms_proc),
            'FI_ref': _build_ref_label(fi_detect_mode_proc, _fi_ds_p, _fi_user_p, fi_fallback_ms_proc),
            'FJ_detect_status':   _fj_ds_p,
            'FI_detect_status':   _fi_ds_p,
            'FJ_time_deriv_ms':   _t_safe(FJ_deriv.get(fname), ms),
            'FI_time_deriv_ms':   _t_safe(FI_deriv.get(fname), ms),
            'FP_time_deriv_ms':   _t_safe(FP_deriv.get(fname), ms),
            'FJ_time_inflect_ms': _t_safe(FJ_infl.get(fname),  ms),
            'FI_time_inflect_ms': _t_safe(FI_infl.get(fname),  ms),
            'FP_time_inflect_ms': _t_safe(FP_infl.get(fname),  ms),
            'FJ_time_d2zero_ms':  float(_fj_d2z_p) * ms if _fj_d2z_p is not None else None,
            'FI_time_d2zero_ms':  float(_fi_d2z_p) * ms if _fi_d2z_p is not None else None,
            'FJ_conf': _safe(fjifp_conf['FJ'].get(fname)),
            'FI_conf': _safe(fjifp_conf['FI'].get(fname)),
            'FP_conf': _safe(fjifp_conf['FP'].get(fname)),
            'FJ_d2_depth': _safe(d2_depths_proc['FJ'].get(fname)),
            'FI_d2_depth': _safe(d2_depths_proc['FI'].get(fname)),
            'FP_d2_depth': _safe(d2_depths_proc['FP'].get(fname)),
            'FP_time_localmax_ms': fp_localmax_proc.get(fname),
            'FP_time_user_ms': _safe(_fp_t_p),
            'FP_ref': {'d2_min': 'D2 minimum', 'local_max': 'Local max',
                       'd2_zero': 'D2 zero-crossing',
                       'global_max': 'Global max (FM)',
                       'missing': 'Not detected',
                       'local_max→d2_min': 'Local max \u2192 D2 min (fallback)',
                       'local_max→global_max': 'Local max \u2192 FM (fallback)',
                       'd2_min→local_max': 'D2 min \u2192 Local max (fallback)',
                       'd2_min→global_max': 'D2 min \u2192 FM (fallback)',
                       'd2_zero→local_max': 'D2 zero \u2192 Local max (fallback)',
                       'd2_zero→global_max': 'D2 zero \u2192 FM (fallback)',
                       }.get(_fp_ref_mode_p, _fp_ref_mode_p),
            'deriv_timing_used': _deriv_timing_used_proc,
            'value_readout': _vr_proc,
            'FM_time_ms':  _safe(FM_timings_series.get(fname)),
            'Area_OJ': _safe(AREAOJ[fname]), 'Area_JI': _safe(AREAJI[fname]),
            'Area_IP': _safe(AREAIP[fname]), 'Area_OP': _safe(AREAOP[fname]),
            'poly_infl_ms':    poly_oj[fname]['poly_infl_ms'],
            'poly_fi_infl_ms': poly_oi[fname]['poly_infl_ms'],
            # Phase slopes
            'slope_OJ': _safe(_sl_oj), 'slope_JI': _safe(_sl_ji), 'slope_IP': _safe(_sl_ip),
            # FI-FP dip
            'dip_IP_present': _dip_present,
            'dip_IP_time_ms': _safe(_dip_time) if _dip_time is not None else None,
            'dip_IP_amplitude': _safe(_dip_amp) if _dip_amp is not None else None,
            'dip_IP_d1_min': _safe(_dip_d1) if _dip_d1 is not None else None,
            # Q point / early S (post-P decline)
            'FQ': _pq_p['FQ'], 'FQ_time_ms': _pq_p['FQ_time_ms'],
            'slope_PQ': _pq_p['slope_PQ'], 'PQ_amplitude': _pq_p['PQ_amplitude'],
            'PQ_rel': _pq_p['PQ_rel'], 'FQ_ref': _pq_p['FQ_ref'],
            'F_earlyS': _pq_p['F_earlyS'], 'F_earlyS_time_ms': _pq_p['F_earlyS_time_ms'],
            'slope_P_earlyS': _pq_p['slope_P_earlyS'], 'P_earlyS_amplitude': _pq_p['P_earlyS_amplitude'],
            'P_earlyS_rel': _pq_p['P_earlyS_rel'],
            'slope_Q_earlyS': _pq_p['slope_Q_earlyS'], 'Q_earlyS_amplitude': _pq_p['Q_earlyS_amplitude'],
            'Q_earlyS_rel': _pq_p['Q_earlyS_rel'],
            **fq_p,
        }
        # Method-specific parameters
        _me_proc = method_extras_proc.get(fname)
        if _me_proc and fit_method_proc == 'three_exp':
            for k in ('A_OJ', 'A_JI', 'A_IP', 'tau_OJ_ms', 'tau_JI_ms', 'tau_IP_ms'):
                key_values[fname][k] = _me_proc.get(k)
        elif _me_proc and fit_method_proc == 'gaussian_d1':
            for g in range(_me_proc.get('n_gaussians', 0)):
                key_values[fname][f'gauss_center_{g+1}_ms'] = _me_proc['centers_ms'][g] if g < len(_me_proc.get('centers_ms', [])) else None
                key_values[fname][f'gauss_sigma_{g+1}']     = _me_proc['sigmas'][g]     if g < len(_me_proc.get('sigmas', []))     else None
                key_values[fname][f'gauss_amp_{g+1}']       = _me_proc['amplitudes'][g] if g < len(_me_proc.get('amplitudes', [])) else None

    return jsonify(_sanitise_json({
        'status':      'success',
        'fluorometer': fluorometer,
        'kr':          kr,
        'fj_time_ms':  FJ_time_ms,
        'fi_time_ms':  FI_time_ms,
        'files':       data_cols,
        'file_stem':   last_fname,
        'time_raw_ms': time_raw_ms,
        'time_log_ms': time_log_ms,
        'curves':      curves,
        'key_values':  key_values,
    }))


@OJIP_data_analysis.route('/api/ojip_refit', methods=['POST'])
# No state is mutated and nothing is persisted — this endpoint is pure
# computation over posted data — so exemption carries no CSRF risk, and it
# removes the failure mode where base.html's meta CSRF token expires
# (WTF_CSRF_TIME_LIMIT, 1 h) on a long-open page and every POST from JS
# then 400s with an HTML error page the caller cannot parse as JSON.
@csrf.exempt
def ojip_refit():
    """
    Re-fit splines with a new kr value.
    Receives JSON: {fluorometer, kr, fj_time_ms, fi_time_ms, time_raw_ms, double_norm: {file:[...]}}
    Returns: {curves: {file:{reconstructed,d1,d2}}, key_timings: {file:{...}}}
    """
    data = request.get_json(force=True)
    fluorometer = data.get('fluorometer', '')
    kr = int(data.get('kr', 10))
    fit_method_refit = data.get('fit_method', 'logspline')
    trim_first_refit = int(data.get('trim_first', 0))
    trim_last_refit  = int(data.get('trim_last',  0))
    knot_placement_refit = data.get('knot_placement', 'quantile')
    oj_densify_refit = bool(data.get('oj_densify', False))
    oj_model_refit = data.get('oj_model', 'exponential')
    oj_model_params_refit = data.get('oj_model_params', None)
    # Legacy compat: old payloads send oj_tau_ms directly
    if oj_model_params_refit is None:
        _tau_raw = data.get('oj_tau_ms', None)
        if _tau_raw is not None and _tau_raw != '':
            oj_model_params_refit = {'tau_ms': float(_tau_raw)}
    FJ_time_ms = float(data.get('fj_time_ms', 2.0))
    FI_time_ms = float(data.get('fi_time_ms', 30.0))
    s_point_mode_refit = data.get('s_point_mode', 'd2_min')
    p_point_mode_refit = data.get('p_point_mode', 'd2_min')
    fjfi_detect_mode_refit = data.get('fjfi_detect_mode', 'd2_zero')
    fj_detect_mode_refit = data.get('fj_detect_mode') or fjfi_detect_mode_refit
    fi_detect_mode_refit = data.get('fi_detect_mode') or fjfi_detect_mode_refit
    fj_fallback_ms_refit = float(data.get('fj_fallback_ms', 2.0))
    fi_fallback_ms_refit = float(data.get('fi_fallback_ms', 30.0))
    fj_logdec_refit = float(data.get('fj_logdec', _D2Z_MAX_LOG_DIST_DEFAULT))
    fi_logdec_refit = float(data.get('fi_logdec', _D2Z_MAX_LOG_DIST_DEFAULT))
    fp_expected_ms_refit = float(data.get('fp_expected_ms', 316.0))
    fp_logdec_refit = float(data.get('fp_logdec', 0.5))
    fq_expected_ms_refit = float(data.get('fq_expected_ms', 1500.0))
    fq_logdec_refit = float(data.get('fq_logdec', 0.3))
    _vr_raw_refit = data.get('value_readout', 'interp')
    value_readout_refit = _vr_raw_refit if _vr_raw_refit in _VALUE_READOUTS else 'interp'
    allow_missing_refit = bool(data.get('allow_missing', False))
    raw_fm_f0 = data.get('raw_fm_f0', {})   # {file: {FM: ..., F0: ...}}
    time_raw_ms = data['time_raw_ms']
    double_norm_dict = data['double_norm']  # {file: [y values]}
    file_names = list(double_norm_dict.keys())

    try:
        x_col, _, _, _, _, ranges = _axis_cfg(fluorometer)
    except ValueError:
        import traceback; traceback.print_exc()
        return jsonify({'status': 'error', 'message': 'An internal server error occurred.'}), 400

    ms = _ms_factor(fluorometer)
    # Override FP range with user-configurable window
    _fp_lo_ms_refit = fp_expected_ms_refit / (10 ** fp_logdec_refit)
    _fp_hi_ms_refit = fp_expected_ms_refit * (10 ** fp_logdec_refit)
    ranges['FP'] = (_fp_lo_ms_refit / ms, _fp_hi_ms_refit / ms)

    time_native = [t / ms for t in time_raw_ms]

    # Reconstruct double_norm DataFrame in native time units
    dn_df = pd.DataFrame({x_col: time_native})
    for fname, vals in double_norm_dict.items():
        dn_df[fname] = vals

    _spline_method_refit = 'logspline' if fit_method_refit in _DETECTION_METHODS else fit_method_refit
    try:
        Raw_recon_DF, D1_DF, D2_DF, D3_DF, Resid_DF, Infl_DF, log_time, \
            D2_smooth_DF, D3_smooth_DF, densify_info = \
            _fit_curves(dn_df, x_col, kr, method=_spline_method_refit,
                        trim_first=trim_first_refit, trim_last=trim_last_refit,
                        knot_placement=knot_placement_refit,
                        oj_densify=oj_densify_refit,
                        oj_model=oj_model_refit,
                        oj_model_params=oj_model_params_refit)
    except Exception:
        import traceback; traceback.print_exc()
        return jsonify({'status': 'error', 'message': 'Refit failed.'}), 400

    poly_oj = _fit_oj_polynomial(dn_df, x_col, ms)
    poly_oi = _fit_oj_polynomial(dn_df, x_col, ms, oj_lo_ms=9.0, oj_hi_ms=100.0)

    # ── method-specific fits ─────────────────────────────────────────────────
    three_exp_res_r = _fit_three_exponential(dn_df, x_col, ms) if fit_method_refit == 'three_exp' else None
    piecewise_res_r = _fit_piecewise_linear(dn_df, x_col, ms)  if fit_method_refit == 'piecewise' else None
    gauss_d1_res_r  = _fit_d1_gaussians(D1_DF, x_col, ms)      if fit_method_refit == 'gaussian_d1' else None

    _use_poly_refit = (fit_method_refit == 'polynomial')
    _fjfi_method_refit = fit_method_refit if fit_method_refit in _DETECTION_METHODS else 'd2_min'
    try:
        FJ_deriv, FI_deriv, FP_deriv, FJ_infl, FI_infl, FP_infl, fjifp_conf, method_extras_r, d2_depths_r = _find_fjfifp(
            D2_DF, D3_DF, x_col, ranges, file_names, Infl_DF,
            fj_expect=FJ_time_ms / ms, fi_expect=FI_time_ms / ms,
            poly_oj=poly_oj,
            poly_oi=poly_oi,
            ms_factor=ms,
            method=_fjfi_method_refit,
            D1_DF=D1_DF,
            three_exp_results=three_exp_res_r,
            piecewise_results=piecewise_res_r,
            gaussian_d1_results=gauss_d1_res_r,
            allow_missing=allow_missing_refit)
    except ValueError:
        import traceback; traceback.print_exc()
        return jsonify({'status': 'error', 'message': 'An internal server error occurred.'}), 400

    time_log_ms = (log_time.astype(float) * ms).tolist()
    updated_curves = {}
    for i, fname in enumerate(file_names, start=1):
        curve_entry = {
            'reconstructed': [_safe(v) for v in Raw_recon_DF.iloc[:, i]],
            'd1':            [_safe(v) for v in D1_DF.iloc[:, i]],
            'd2':            [_safe(v) for v in D2_DF.iloc[:, i]],
            'd3':            [_safe(v) for v in D3_DF.iloc[:, i]],
            'd2_smooth':     [_safe(v) for v in D2_smooth_DF.iloc[:, i]] if D2_smooth_DF is not None else None,
            'd3_smooth':     [_safe(v) for v in D3_smooth_DF.iloc[:, i]] if D3_smooth_DF is not None else None,
            'residuals':       [_safe(v) for v in Resid_DF.iloc[:, i]],
            'poly_oj_time_ms': poly_oj[fname]['poly_oj_time_ms'],
            'poly_oj_d2':      poly_oj[fname]['poly_oj_d2'],
            'poly_oi_time_ms': poly_oi[fname]['poly_oj_time_ms'],
            'poly_oi_d2':      poly_oi[fname]['poly_oj_d2'],
        }
        # Method-specific visualisation data
        if fname in method_extras_r:
            curve_entry['method_fit'] = method_extras_r[fname]
        updated_curves[fname] = curve_entry

    # ── FP local maximum in user-configurable window ────────────────────────
    fp_localmax_r = {}
    _lt_ms_fp_r = log_time.values.astype(float) * ms
    for _col_fp in file_names:
        _recon_fp = Raw_recon_DF[_col_fp].values.astype(float)
        _mask_fp = (_lt_ms_fp_r >= _fp_lo_ms_refit) & (_lt_ms_fp_r <= _fp_hi_ms_refit)
        if np.any(_mask_fp):
            _idx_fp = int(np.argmax(_recon_fp[_mask_fp]))
            fp_localmax_r[_col_fp] = float(_lt_ms_fp_r[_mask_fp][_idx_fp])
        else:
            fp_localmax_r[_col_fp] = None

    key_timings = {}
    for i, fname in enumerate(file_names, start=1):
        _y_raw_dn_r      = np.array(dn_df[fname].values, dtype=float)
        _y_recon_at_raw_r = _y_raw_dn_r - np.array(Resid_DF[fname].values, dtype=float)
        _d2_vals_r       = np.array(D2_DF.iloc[:, i].values, dtype=float)
        _qr_start = 1 + trim_first_refit
        _qr_end   = len(_y_raw_dn_r) - trim_last_refit if trim_last_refit > 0 else len(_y_raw_dn_r)
        fq_r = _fit_quality(_y_raw_dn_r[_qr_start:_qr_end],
                            _y_recon_at_raw_r[_qr_start:_qr_end],
                            _d2_vals_r, method=fit_method_refit)
        # ── P-point mode dispatch with cascading fallback ──────────────────
        _recon_r = np.array(Raw_recon_DF.iloc[:, i].values, dtype=float)
        _fp_t_r, _fp_ref_mode_r = _resolve_fp_timing(
            p_point_mode_refit, fp_localmax_r.get(fname), FP_deriv.get(fname),
            _recon_r, log_time, ms, ranges, Infl_DF, fname,
            allow_missing=allow_missing_refit)

        # ── D2 zero-crossing times for FJ / FI ──────────────────────────
        _fj_d2z_r = _d2_zero_in_window(Infl_DF, fname, ranges['FJ'][0], ranges['FJ'][1],
                                        expect_native=FJ_time_ms / ms)
        _fi_d2z_r = _d2_zero_in_window(Infl_DF, fname, ranges['FI'][0], ranges['FI'][1],
                                        expect_native=FI_time_ms / ms)

        # ── FJ/FI user timing + signal-based fallback ─────────────────────
        _lt_native_r = log_time.values.astype(float)
        _fj_user_r = _resolve_user_timing(
            fj_detect_mode_refit, _fj_d2z_r, FJ_deriv.get(fname),
            FJ_infl.get(fname), FJ_time_ms, ms)
        _fi_user_r = _resolve_user_timing(
            fi_detect_mode_refit, _fi_d2z_r, FI_deriv.get(fname),
            FI_infl.get(fname), FI_time_ms, ms)
        _fj_user_r, _fj_ds_r = _validate_timing_signal(
            fj_detect_mode_refit, _fj_user_r, _fj_d2z_r, fj_fallback_ms_refit, ms,
            D3_DF, fname, _lt_native_r, ranges['FJ'][0], ranges['FJ'][1],
            max_log_dist=fj_logdec_refit, allow_missing=allow_missing_refit)
        _fi_user_r, _fi_ds_r = _validate_timing_signal(
            fi_detect_mode_refit, _fi_user_r, _fi_d2z_r, fi_fallback_ms_refit, ms,
            D3_DF, fname, _lt_native_r, ranges['FI'][0], ranges['FI'][1],
            max_log_dist=fi_logdec_refit, allow_missing=allow_missing_refit)

        # Biological ordering FJ < FI (same guard as analyze_one_curve)
        _fj_nan_r = np.isnan(_fj_user_r) if isinstance(_fj_user_r, float) else False
        _fi_nan_r = np.isnan(_fi_user_r) if isinstance(_fi_user_r, float) else False
        if not _fj_nan_r and not _fi_nan_r and not (_fj_user_r < _fi_user_r):
            _fj_user_r, _fi_user_r = fj_fallback_ms_refit, fi_fallback_ms_refit
            _fj_ds_r = _fi_ds_r = 'fallback'

        kt_entry = {
            'value_readout':      value_readout_refit,
            'FJ_time_user_ms':    _fj_user_r,
            'FI_time_user_ms':    _fi_user_r,
            'FJ_ref': _build_ref_label(fj_detect_mode_refit, _fj_ds_r, _fj_user_r, fj_fallback_ms_refit),
            'FI_ref': _build_ref_label(fi_detect_mode_refit, _fi_ds_r, _fi_user_r, fi_fallback_ms_refit),
            'FJ_detect_status':   _fj_ds_r,
            'FI_detect_status':   _fi_ds_r,
            'FJ_time_deriv_ms':   _t_safe(FJ_deriv.get(fname), ms),
            'FI_time_deriv_ms':   _t_safe(FI_deriv.get(fname), ms),
            'FP_time_deriv_ms':   _t_safe(FP_deriv.get(fname), ms),
            'FJ_time_inflect_ms': _t_safe(FJ_infl.get(fname),  ms),
            'FI_time_inflect_ms': _t_safe(FI_infl.get(fname),  ms),
            'FP_time_inflect_ms': _t_safe(FP_infl.get(fname),  ms),
            'FJ_time_d2zero_ms':  float(_fj_d2z_r) * ms if _fj_d2z_r is not None else None,
            'FI_time_d2zero_ms':  float(_fi_d2z_r) * ms if _fi_d2z_r is not None else None,
            'FJ_conf': _safe(fjifp_conf['FJ'].get(fname)),
            'FI_conf': _safe(fjifp_conf['FI'].get(fname)),
            'FP_conf': _safe(fjifp_conf['FP'].get(fname)),
            'FJ_d2_depth': _safe(d2_depths_r['FJ'].get(fname)),
            'FI_d2_depth': _safe(d2_depths_r['FI'].get(fname)),
            'FP_d2_depth': _safe(d2_depths_r['FP'].get(fname)),
            'FP_time_localmax_ms': fp_localmax_r.get(fname),
            'FP_time_user_ms': _safe(_fp_t_r),
            'FP_ref': {'d2_min': 'D2 minimum', 'local_max': 'Local max',
                       'd2_zero': 'D2 zero-crossing',
                       'global_max': 'Global max (FM)',
                       'missing': 'Not detected',
                       'local_max→d2_min': 'Local max \u2192 D2 min (fallback)',
                       'local_max→global_max': 'Local max \u2192 FM (fallback)',
                       'd2_min→local_max': 'D2 min \u2192 Local max (fallback)',
                       'd2_min→global_max': 'D2 min \u2192 FM (fallback)',
                       'd2_zero→local_max': 'D2 zero \u2192 Local max (fallback)',
                       'd2_zero→global_max': 'D2 zero \u2192 FM (fallback)',
                       }.get(_fp_ref_mode_r, _fp_ref_mode_r),
            'poly_infl_ms':    poly_oj[fname]['poly_infl_ms'],
            'poly_fi_infl_ms': poly_oi[fname]['poly_infl_ms'],
            **fq_r,
        }
        # Method-specific parameters
        me = method_extras_r.get(fname)
        if me and fit_method_refit == 'three_exp':
            for k in ('A_OJ', 'A_JI', 'A_IP', 'tau_OJ_ms', 'tau_JI_ms', 'tau_IP_ms'):
                kt_entry[k] = me.get(k)
        elif me and fit_method_refit == 'gaussian_d1':
            for g in range(me.get('n_gaussians', 0)):
                kt_entry[f'gauss_center_{g+1}_ms'] = me['centers_ms'][g] if g < len(me.get('centers_ms', [])) else None
                kt_entry[f'gauss_sigma_{g+1}']     = me['sigmas'][g]     if g < len(me.get('sigmas', []))     else None
                kt_entry[f'gauss_amp_{g+1}']       = me['amplitudes'][g] if g < len(me.get('amplitudes', [])) else None
        # ── Q point / early-S (recompute on refit so params stay current) ─
        # Raw FM / F0 / FM timing measured at upload, passed back by the client
        # (for converting double-norm → raw units, and as the P reference).
        _raw_vals = raw_fm_f0.get(fname, {})
        _fm_v_r = float(_raw_vals.get('FM', np.max(_recon_r)))

        # FM time: keep the upload's measured value when the client sent it, so
        # FM and FM_time mean the same thing before and after a refit.  Only
        # when it is absent (older clients) fall back to the reconstruction's
        # peak — and then restricted to ≥50 ms, because a bare argmax over the
        # FULL grid lets a spline overshoot in the O-J region win, which put
        # FM_time at ~1.7 ms on AquaPen data whose real FM is at ~272 ms.
        _fm_t_client = _raw_vals.get('FM_time_ms')
        if _fm_t_client is not None and np.isfinite(float(_fm_t_client)):
            _fm_t_r = float(_fm_t_client)
        else:
            _lt_ms_r = log_time.values.astype(float) * ms
            _fm_search_r = np.flatnonzero(_lt_ms_r >= 50.0)
            if _fm_search_r.size:
                _fm_idx_r = int(_fm_search_r[int(np.argmax(_recon_r[_fm_search_r]))])
            else:                  # recording shorter than 50 ms — use all of it
                _fm_idx_r = int(np.argmax(_recon_r))
            _fm_t_r = float(log_time.iloc[_fm_idx_r]) * ms
        _f0_v_r = float(_raw_vals.get('F0', dn_df[fname].iloc[0]))
        _pq_r = _detect_pq_transition(
            _recon_r, log_time.values, ms,
            _fp_t_r, _fm_t_r, _fm_v_r, _f0_v_r,
            s_point_mode=s_point_mode_refit,
            d2_vals=D2_DF.iloc[:, i].values,
            fq_expected_ms=fq_expected_ms_refit, fq_logdec=fq_logdec_refit)
        kt_entry['FQ'] = _pq_r['FQ']
        kt_entry['FQ_time_ms'] = _pq_r['FQ_time_ms']
        kt_entry['slope_PQ'] = _pq_r['slope_PQ']
        kt_entry['PQ_amplitude'] = _pq_r['PQ_amplitude']
        kt_entry['PQ_rel'] = _pq_r['PQ_rel']
        kt_entry['FQ_ref'] = _pq_r['FQ_ref']
        kt_entry['F_earlyS'] = _pq_r['F_earlyS']
        kt_entry['F_earlyS_time_ms'] = _pq_r['F_earlyS_time_ms']
        kt_entry['slope_P_earlyS'] = _pq_r['slope_P_earlyS']
        kt_entry['P_earlyS_amplitude'] = _pq_r['P_earlyS_amplitude']
        kt_entry['P_earlyS_rel'] = _pq_r['P_earlyS_rel']
        kt_entry['slope_Q_earlyS'] = _pq_r['slope_Q_earlyS']
        kt_entry['Q_earlyS_amplitude'] = _pq_r['Q_earlyS_amplitude']
        kt_entry['Q_earlyS_rel'] = _pq_r['Q_earlyS_rel']

        # ── Apply value_readout to FP, FQ (NOT FM) ────────────────────────
        # FM is a *maximum*, not a value-at-a-time: re-reading it anywhere
        # else can only be wrong, and with 'reconstructed' the spline can
        # overshoot so FM would exceed the measured maximum. It is also the
        # normaliser for FV / Fv/Fm / VJ / VI / PI_abs / Sm, so letting a refit
        # move it makes those silently depend on whether Re-fit was pressed.
        # FM therefore stays exactly what the upload measured, passed in via
        # `raw_fm_f0` and echoed back unchanged.
        _x_native_r = np.array(time_native, dtype=float)
        _fv_v_r = _fm_v_r - _f0_v_r
        # Back-transform measured DN curve to raw fluorescence for interp/nearest
        _y_raw_r = _f0_v_r + np.array(dn_df[fname].values, dtype=float) * _fv_v_r

        def _read_r(t_ms, _xn=_x_native_r, _yr=_y_raw_r,
                     _rc=_recon_r, _lt=_lt_native_r,
                     _f0=_f0_v_r, _fv=_fv_v_r):
            return _read_value_at(
                value_readout_refit, float(t_ms) / ms,
                _xn, _yr, recon_v=_rc, log_time_native=_lt,
                f0=_f0, fv=_fv)

        _fm_read_r = _fm_v_r          # measured maximum, never re-read
        _fp_val_r = _read_r(_fp_t_r) if (_fp_t_r is not None
                                          and np.isfinite(_fp_t_r)) else None
        if _pq_r['FQ_time_ms'] is not None:
            _fq_read_r = _read_r(_pq_r['FQ_time_ms'])
            kt_entry['FQ'] = _safe(_fq_read_r)
            # Recompute PQ slopes with readout-adjusted FM and FQ
            _dt_pq_r = _pq_r['FQ_time_ms'] - _fm_t_r
            _pq_amp_r = _fq_read_r - _fm_read_r
            kt_entry['PQ_amplitude'] = _safe(_pq_amp_r)
            kt_entry['slope_PQ'] = _safe(
                _pq_amp_r / _dt_pq_r if _dt_pq_r > 0 else None)
            _fv_pq_r = _fm_read_r - _f0_v_r
            kt_entry['PQ_rel'] = _safe(
                _pq_amp_r / _fv_pq_r if _fv_pq_r != 0 else None)

        kt_entry['FM'] = _safe(_fm_read_r)
        kt_entry['FM_time_ms'] = _safe(_fm_t_r)
        kt_entry['FP'] = _safe(_fp_val_r)

        key_timings[fname] = kt_entry

    resp = {
        'status':       'success',
        'time_log_ms':  time_log_ms,
        'curves':       updated_curves,
        'key_timings':  key_timings,
    }
    if densify_info:
        resp['densify_info'] = densify_info
    return jsonify(_sanitise_json(resp))


@OJIP_data_analysis.route('/api/ojip_add_charts', methods=['POST'])
# No state is mutated and nothing is persisted — this endpoint is pure
# computation over posted data — so exemption carries no CSRF risk, and it
# removes the failure mode where base.html's meta CSRF token expires
# (WTF_CSRF_TIME_LIMIT, 1 h) on a long-open page and every POST from JS
# then 400s with an HTML error page the caller cannot parse as JSON.
@csrf.exempt
def ojip_add_charts():
    """
    Create a compact summary xlsx: Parameters + Charts + Group Statistics.
    All data is received from the client — no server-side xlsx file is read.
    """
    data         = request.get_json(force=True)
    charts       = data.get('charts', [])
    file_stem    = secure_filename(data.get('file_stem', 'ojip'))
    group_export = data.get('group_export')
    params_table = data.get('params_table')   # {header: [...], rows: [[...]]}

    summary_fname  = f'{file_stem}_analysis.xlsx'

    try:
        wb = Workbook()

        # ── 1. Parameters sheet (data passed from client) ─────────────────────
        ws_params = wb.worksheets[0]
        ws_params.title = 'Parameters'
        if params_table:
            ws_params.append(params_table.get('header', []))
            for r in params_table.get('rows', []):
                ws_params.append(r)

        # ── 2. Charts sheet ────────────────────────────────────────────────────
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
                xl_img.width  = TARGET_W                      # type: ignore[attr-defined]
                xl_img.height = round(orig_h * scale)         # type: ignore[attr-defined]
            else:
                xl_img.width, xl_img.height = TARGET_W, 400  # type: ignore[attr-defined]

            title = c.get('title', '')
            if title:
                ws_charts.cell(row=row, column=1, value=title)
                row += 1

            xl_img.anchor = f'A{row}'
            ws_charts.add_image(xl_img)
            row += round(xl_img.height / 20) + 2  # type: ignore[attr-defined]

        # ── 3. Group statistics sheets ─────────────────────────────────────────
        if group_export:
            grp_stats    = group_export.get('stats', {})
            samples      = group_export.get('samples', [])
            param_order  = group_export.get('param_order', [])
            param_labels = group_export.get('param_labels', {})
            grp_names    = list(grp_stats.keys())

            if grp_stats and param_order:
                ws_st = wb.create_sheet('Group_Statistics')
                hdr = ['Parameter']
                for g in grp_names:
                    hdr += [f'{g} mean', f'{g} SD', f'{g} N']
                ws_st.append(hdr)
                for p in param_order:
                    # Text parameters (FJ_ref, …) and parameters without any valid value
                    # have no group statistics — don't write empty rows for them.
                    if not any(grp_stats.get(g, {}).get('params', {}).get(p) for g in grp_names):
                        continue
                    stat_row = [param_labels.get(p, p)]
                    for g in grp_names:
                        s = grp_stats.get(g, {}).get('params', {}).get(p)
                        if s:
                            m, sd = s['mean'], s['sd']
                            stat_row += [
                                round(m, 6) if isinstance(m, (int, float)) else m,
                                round(sd, 6) if isinstance(sd, (int, float)) else sd,
                                s.get('n'),
                            ]
                        else:
                            stat_row += [None, None, None]
                    ws_st.append(stat_row)

            if samples and param_order:
                ws_sp = wb.create_sheet('Group_Samples')
                ws_sp.append(['Sample', 'Group'] + [param_labels.get(p, p) for p in param_order])
                for sr in samples:
                    sample_row = [sr.get('sample'), sr.get('group')]
                    for p in param_order:
                        v = sr.get(p)
                        if v is None:
                            sample_row.append(None)
                        elif isinstance(v, (int, float)):
                            sample_row.append(round(v, 6))
                        else:
                            sample_row.append(v)
                    ws_sp.append(sample_row)

        # ── 4. Raw curve data sheets ───────────────────────────────────────────
        curve_data = data.get('curve_data')
        if curve_data:
            time_raw = curve_data.get('time_raw_ms', [])
            time_log = curve_data.get('time_log_ms', [])
            cd_files = curve_data.get('files', [])
            curves   = curve_data.get('curves', {})

            def make_curve_sheet(sheet_name, time_arr, key):
                ws = wb.create_sheet(sheet_name)
                ws.append(['time_ms'] + cd_files)
                for i, t in enumerate(time_arr):
                    row = [t]
                    for f in cd_files:
                        arr = curves.get(f, {}).get(key)
                        row.append(arr[i] if arr and i < len(arr) else None)
                    ws.append(row)

            make_curve_sheet('OJIP_raw',           time_raw, 'raw')
            make_curve_sheet('OJIP_to_zero',       time_raw, 'shifted_F0')
            make_curve_sheet('OJIP_to_max',        time_raw, 'shifted_FM')
            make_curve_sheet('OJIP_norm',          time_raw, 'double_norm')
            make_curve_sheet('OJIP_reconstructed', time_log, 'reconstructed')
            make_curve_sheet('1st_derivatives',    time_log, 'd1')
            make_curve_sheet('2nd_derivatives',    time_log, 'd2')
            make_curve_sheet('Residuals',          time_raw, 'residuals')

        # ── 5. Methods sheet ───────────────────────────────────────────────────
        methods_text = data.get('methods_text', '')
        if methods_text:
            ws_meth = wb.create_sheet('Methods')
            ws_meth.column_dimensions['A'].width = 120
            for line in methods_text.split('\n'):
                ws_meth.append([line])

        # Privacy: never publish results under static/ — return the bytes inline.
        buf = io.BytesIO()
        wb.save(buf)
        return jsonify({'status': 'success', 'filename': summary_fname,
                        'xlsx_b64': base64.b64encode(buf.getvalue()).decode('ascii')})
    except Exception:
        import traceback; traceback.print_exc()
        return jsonify({'status': 'error', 'message': 'An internal server error occurred.'}), 500


@OJIP_data_analysis.route('/api/ojip_interpret', methods=['POST'])
@csrf.exempt
def ojip_interpret():
    """
    Biological interpretation of JIP-test parameters for one sample.

    Receives JSON:
      {
        "params":          { FVFM, VJ, VI, M0, PSIE0, … F0, FM, FK, FJ, FI, … },
        "organism_class":  "cyanobacteria"|"green_alga"|"plant"|"unknown"|null,
        "reference":       { same keys as params } | null,
        "measurement": {
          "instrument":           "aquapen"|"fl6000"|"multicolor_pam"|…,
          "uses_measuring_light": bool,
          "sp_intensity_umol":    float,
          "culture_density":      float,
          "acclimation":          "dark"|"light"|"partial_dark",
          "dcmu":                 bool,
          "fj_timing_ms":         float
        }
      }

    Returns JSON:
      {
        "status":    "success",
        "findings":  { … structured interpret_ojip output … },
        "narrative": "Plain-language text (LLM or template fallback)"
      }

    Only named scalar parameter values are sent to any LLM; raw transient
    data is never transmitted.
    """
    data = request.get_json(force=True) or {}
    params        = data.get('params', {}) or {}
    organism_class = data.get('organism_class')
    reference     = data.get('reference')
    measurement   = data.get('measurement', {}) or {}

    if not params:
        return jsonify({'status': 'error', 'message': 'No params supplied.'}), 400

    try:
        # Sample interpretation (standalone — no reference for its own assessment)
        sample_findings = interpret_ojip(
            params,
            organism_class=organism_class,
            reference=None,
            measurement=measurement,
        )
        # Comparative interpretation (sample vs reference, when reference is present)
        comparison_findings = interpret_ojip(
            params,
            organism_class=organism_class,
            reference=reference,
            measurement=measurement,
        )
        # suppress "no reference provided" sentence in standalone cards when comparison IS present
        _standalone = reference is not None
        sample_narrative = summarise_findings(sample_findings, suppress_no_ref_caveat=_standalone)

        # Reference interpretation standalone (only when reference is present)
        ref_findings = None
        ref_narrative = None
        comparison_paragraph = None
        if reference:
            ref_findings = interpret_ojip(
                reference,
                organism_class=organism_class,
                reference=None,
                measurement=measurement,
            )
            ref_narrative = summarise_findings(ref_findings, suppress_no_ref_caveat=True)
            comparison_paragraph = compare_ojip_params(params, reference, organism_class)

        narrative = generate_narrative(comparison_findings, params, reference)
        if narrative is None:
            narrative = summarise_findings(comparison_findings)

        return jsonify(_sanitise_json({
            'status':               'success',
            'findings':             comparison_findings,   # backward-compat: comparison context embedded
            'sample_findings':      sample_findings,
            'sample_narrative':     sample_narrative,
            'ref_findings':         ref_findings,
            'ref_narrative':        ref_narrative,
            'narrative':            narrative,
            'has_reference':        reference is not None,
            'comparison_paragraph': comparison_paragraph,
        }))
    except Exception:
        import traceback; traceback.print_exc()
        return jsonify({'status': 'error', 'message': 'An internal server error occurred.'}), 500


@OJIP_data_analysis.route('/api/ojip_process_batch', methods=['POST'])
@csrf.exempt
@limiter.limit("10 per second; 600 per minute")
def ojip_process_batch():
    """
    Batch-process multiple OJIP curves (params-only or full detail).

    Designed for the multi-curve orchestrator: the client fans batches of
    ~30 curves here with ``include_curves=false`` for the fast params pass,
    then fetches individual curves with ``include_curves=true`` on demand.

    Receives JSON::

        {
          "fluorometer":            str,
          "time_native":            [float, ...],
          "curves":                 [
            {"slot": int, "name": str, "values": [float, ...]}, ...
          ],
          "FJ_time":                float,          // ms
          "FI_time":                float,          // ms
          "knots_reduction_factor": int,
          "include_curves":         bool            // false = params only (fast)
        }

    Returns JSON::

        {
          "status":  "success",
          "results": [
            {slot, name, F0, FM, FVFM, VJ, ...},
            {slot, name, "error": "reason"},
            ...
          ]
        }

    One bad curve never fails the whole batch.
    """
    payload = request.get_json(force=True)
    fluorometer  = payload.get('fluorometer', '')
    time_native  = payload.get('time_native', [])
    curves       = payload.get('curves', [])
    fj_time_ms   = float(payload.get('FJ_time', 2.0))
    fi_time_ms   = float(payload.get('FI_time', 30.0))
    kr           = int(payload.get('knots_reduction_factor', 10))
    include      = bool(payload.get('include_curves', False))
    fit_method   = payload.get('fit_method', 'logspline')
    trim_first   = int(payload.get('trim_first', 0))
    trim_last    = int(payload.get('trim_last',  0))
    background_mode = payload.get('background_mode', 'auto')
    background_n    = int(payload.get('background_n', 1) or 1)
    f0_source       = payload.get('f0_source', 'instrument')
    knot_placement  = payload.get('knot_placement', 'quantile')
    oj_densify      = bool(payload.get('oj_densify', False))
    oj_model        = payload.get('oj_model', 'exponential')
    oj_model_params = payload.get('oj_model_params', None)
    # Legacy compat: old payloads send oj_tau_ms directly
    if oj_model_params is None:
        _tau_raw_b = payload.get('oj_tau_ms', None)
        if _tau_raw_b is not None and _tau_raw_b != '':
            oj_model_params = {'tau_ms': float(_tau_raw_b)}
    f0_raw          = payload.get('f0_time_ms', None)
    f0_time_ms      = float(f0_raw) if f0_raw is not None and f0_raw != '' else None
    _udt_raw = payload.get('use_deriv_timing', None)
    use_deriv_timing = None if _udt_raw is None else bool(_udt_raw)
    s_point_mode     = payload.get('s_point_mode', 'd2_min')
    p_point_mode     = payload.get('p_point_mode', 'd2_min')
    fjfi_detect_mode = payload.get('fjfi_detect_mode', 'd2_zero')
    fj_detect_mode   = payload.get('fj_detect_mode') or fjfi_detect_mode
    fi_detect_mode   = payload.get('fi_detect_mode') or fjfi_detect_mode
    fj_fallback_ms   = float(payload.get('fj_fallback_ms', 2.0))
    fi_fallback_ms   = float(payload.get('fi_fallback_ms', 30.0))
    fj_logdec        = float(payload.get('fj_logdec', _D2Z_MAX_LOG_DIST_DEFAULT))
    fi_logdec        = float(payload.get('fi_logdec', _D2Z_MAX_LOG_DIST_DEFAULT))
    fp_expected_ms   = float(payload.get('fp_expected_ms', 316.0))
    fp_logdec        = float(payload.get('fp_logdec', 0.5))
    fq_expected_ms   = float(payload.get('fq_expected_ms', 1500.0))
    fq_logdec        = float(payload.get('fq_logdec', 0.3))
    value_readout    = payload.get('value_readout', 'interp')
    allow_missing    = bool(payload.get('allow_missing', False))

    if not time_native or not curves:
        return jsonify({'status': 'error',
                        'message': 'Missing time_native or curves.'}), 400
    if fj_time_ms >= fi_time_ms:
        return jsonify({'status': 'error',
                        'message': 'FJ time must be less than FI time.'}), 400
    try:
        _axis_cfg(fluorometer)
    except ValueError:
        return jsonify({'status': 'error',
                        'message': f'Unknown fluorometer: {fluorometer}'}), 400

    time_arr = np.asarray(time_native, dtype=float)
    current_app.logger.info(
        'ojip_process_batch: fluorometer=%s, n_time=%d, n_curves=%d, '
        'detect=%s, readout=%s, fit=%s',
        fluorometer, len(time_arr), len(curves),
        fj_detect_mode, value_readout, fit_method)
    results  = []
    for c in curves:
        slot = c.get('slot', 0)
        name = c.get('name', '')
        vals = c.get('values', [])
        bckg = c.get('bckg', None)
        fo_footer = c.get('fo_footer', None)
        _common_kw = dict(
            include_curves=include,
            fit_method=fit_method,
            trim_first=trim_first,
            trim_last=trim_last,
            background_mode=background_mode,
            background_n=background_n,
            f0_source=f0_source,
            bckg=bckg,
            fo_footer=fo_footer,
            knot_placement=knot_placement,
            oj_densify=oj_densify,
            oj_model=oj_model,
            oj_model_params=oj_model_params,
            f0_time_ms=f0_time_ms,
            use_deriv_timing=use_deriv_timing,
            s_point_mode=s_point_mode,
            p_point_mode=p_point_mode,
            fjfi_detect_mode=fjfi_detect_mode,
            fj_detect_mode=fj_detect_mode,
            fi_detect_mode=fi_detect_mode,
            fj_fallback_ms=fj_fallback_ms,
            fi_fallback_ms=fi_fallback_ms,
            fj_logdec=fj_logdec,
            fi_logdec=fi_logdec,
            fp_expected_ms=fp_expected_ms,
            fp_logdec=fp_logdec,
            fq_expected_ms=fq_expected_ms,
            fq_logdec=fq_logdec,
            value_readout=value_readout,
        )
        try:
            r = analyze_one_curve(
                time_arr, vals, name, fluorometer,
                fj_time_ms, fi_time_ms, kr,
                allow_missing=allow_missing,
                **_common_kw,
            )
            r['slot'] = slot
            r['name'] = name
            results.append(r)
        except Exception as exc:
            if not allow_missing:
                # Retry once with allow_missing=True so timing failures
                # produce NaN instead of killing the curve entirely.
                try:
                    r = analyze_one_curve(
                        time_arr, vals, name, fluorometer,
                        fj_time_ms, fi_time_ms, kr,
                        allow_missing=True,
                        **_common_kw,
                    )
                    r['slot'] = slot
                    r['name'] = name
                    r['allow_missing_recovered'] = True
                    results.append(r)
                    continue
                except Exception:
                    pass   # fall through to original error
            import traceback
            current_app.logger.error(
                'ojip_process_batch: curve %s (slot %d) failed:\n%s',
                name, slot, traceback.format_exc())
            results.append({'slot': slot, 'name': name,
                            'error': str(exc)})

    return jsonify({'status': 'success', 'results': _sanitise_json(results)})


# ─── Handy PEA .HAN parser endpoint ──────────────────────────────────────
@OJIP_data_analysis.route('/api/ojip_parse_han', methods=['POST'])
@csrf.exempt
def ojip_parse_han():
    """Parse one or more Hansatech Handy PEA .HAN files and return JSON curves.

    The binary .HAN format cannot be parsed client-side, so this endpoint
    reads the raw bytes, extracts all records via :func:`handy_pea_han.parse_han`,
    and returns the time axis + per-record curves in the same shape the
    multi-curve JS module (MC) expects.

    Returns JSON::

        {
          "status":      "success",
          "fluorometer": "HandyPEA",
          "time_native": [10, 20, ...],          // µs
          "curves": [
            {"slot": 0, "name": "...", "values": [...],
             "meta": {"rec_no": ..., "light": ..., "timestamp": ..., "label": ...}},
            ...
          ],
          "warnings": [...]
        }
    """
    from .handy_pea_han import parse_han, HanParseError

    files = request.files.getlist('han_file')
    if not files:
        return jsonify({'status': 'error',
                        'message': 'No .HAN file uploaded.'}), 400

    all_curves = []
    all_warnings = []
    common_time = None
    slot = 0

    for f in files:
        fname_full = f.filename or 'unknown.HAN'
        stem = os.path.splitext(fname_full)[0]
        try:
            raw = f.read()
            parsed = parse_han(raw)
        except HanParseError as exc:
            return jsonify({'status': 'error',
                            'message': f'{fname_full}: {exc}'}), 400

        all_warnings.extend(
            f'{fname_full}: {w}' for w in parsed['warnings'])

        # Use the first file's time axis as the common one.
        # If files differ in N_points, the batch endpoint's outer-join
        # merge will handle it (same as mixed-length uploads).
        if common_time is None:
            common_time = parsed['time_us']

        file_slot_offset = slot      # map file-local pos → global slot
        for rec in parsed['records']:
            label_part = f'_{rec["label"]}' if rec['label'] else ''
            name = f'{stem}_pos{rec["pos"]}_rec{rec["rec_no"]}{label_part}'
            dup = rec.get('duplicate_of')
            all_curves.append({
                'slot':   slot,
                'name':   name,
                'values': rec['values'],
                'duplicate_of': (file_slot_offset + dup) if dup is not None else None,
                'meta': {
                    'rec_no':    rec['rec_no'],
                    'light':     rec['light'],
                    'timestamp': rec['timestamp'],
                    'label':     rec['label'],
                    'inst_fo':   rec['inst_fo'],
                    'inst_fm':   rec['inst_fm'],
                },
            })
            slot += 1

    return jsonify({
        'status':      'success',
        'fluorometer': 'HandyPEA',
        'time_native': common_time,
        'curves':      all_curves,
        'warnings':    all_warnings,
    })


# ─── PlantECG CSV parser endpoint ────────────────────────────────────────
@OJIP_data_analysis.route('/api/ojip_parse_plantecg', methods=['POST'])
@csrf.exempt
def ojip_parse_plantecg():
    """Parse one or more PlantECG .csv files and return JSON curves.

    PlantECG exports headerless CSV files where:
      - Row 1: 118 comma-separated time values in milliseconds
      - Rows 2+: 118 fluorescence values + 4 trailing metadata fields
        (battery voltage, temp1, temp2, instrument-reported Fo)

    Returns JSON::

        {
          "status":      "success",
          "fluorometer": "PlantECG",
          "time_native": [0.01, 0.02, ...],     // ms
          "curves": [
            {"slot": 0, "name": "...", "values": [...],
             "meta": {"voltage": ..., "temp1": ..., "temp2": ..., "inst_fo": ...}},
            ...
          ],
          "warnings": [...]
        }
    """
    files = request.files.getlist('plantecg_file')
    if not files:
        return jsonify({'status': 'error',
                        'message': 'No PlantECG CSV file uploaded.'}), 400

    all_curves = []
    all_warnings = []
    common_time = None
    slot = 0
    N_META = 4  # trailing metadata columns per curve row

    for f in files:
        fname_full = f.filename or 'unknown.csv'
        stem = os.path.splitext(fname_full)[0]
        try:
            raw = f.read().decode('utf-8', errors='replace')
        except Exception as exc:
            return jsonify({'status': 'error',
                            'message': f'{fname_full}: could not read file — {exc}'}), 400

        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        if len(lines) < 2:
            return jsonify({'status': 'error',
                            'message': f'{fname_full}: file must have at least 2 rows '
                                       f'(time axis + one curve).'}), 400

        # Row 1 → time axis
        try:
            time_vals = [float(v) for v in lines[0].split(',') if v.strip()]
        except ValueError:
            return jsonify({'status': 'error',
                            'message': f'{fname_full}: first row must be comma-separated '
                                       f'time values in ms.'}), 400

        n_time = len(time_vals)
        if n_time < 10:
            return jsonify({'status': 'error',
                            'message': f'{fname_full}: time axis has only {n_time} points '
                                       f'(expected ~118).'}), 400

        if common_time is None:
            common_time = time_vals

        # Rows 2+ → curves
        for row_idx, line in enumerate(lines[1:], start=1):
            parts = line.split(',')
            # Accept rows with n_time values (no metadata) or n_time + N_META
            if len(parts) < n_time:
                all_warnings.append(
                    f'{fname_full} row {row_idx + 1}: expected {n_time} values, '
                    f'got {len(parts)} — skipped.')
                continue

            try:
                fluor_vals = [float(v) for v in parts[:n_time]]
            except ValueError:
                all_warnings.append(
                    f'{fname_full} row {row_idx + 1}: non-numeric fluorescence '
                    f'values — skipped.')
                continue

            # Extract metadata if present
            meta = {}
            if len(parts) >= n_time + N_META:
                try:
                    meta['voltage'] = float(parts[n_time])
                    meta['temp1']   = float(parts[n_time + 1])
                    meta['temp2']   = float(parts[n_time + 2])
                    meta['inst_fo'] = float(parts[n_time + 3])
                except (ValueError, IndexError):
                    pass  # metadata is optional; keep going

            curve_num = row_idx  # 1-indexed curve number within the file
            name = f'{stem} #{curve_num}'

            all_curves.append({
                'slot':   slot,
                'name':   name,
                'values': fluor_vals,
                'meta':   meta,
            })
            slot += 1

    if not all_curves:
        return jsonify({'status': 'error',
                        'message': 'No valid curves found in the uploaded file(s).'}), 400

    return jsonify({
        'status':      'success',
        'fluorometer': 'PlantECG',
        'time_native': common_time,
        'curves':      all_curves,
        'warnings':    all_warnings,
    })


# ─── batch ZIP export ──────────────────────────────────────────────────────
@OJIP_data_analysis.route('/api/ojip_export_batch', methods=['POST'])
@csrf.exempt
def ojip_export_batch():
    """
    Build a ZIP archive containing the batch analysis results.

    Receives JSON::

        {
          "params_header": [str, ...],        // column names
          "params_rows":   [[val, ...], ...],  // one row per curve
          "charts":        {canvasId: dataURL, ...},  // base64 PNGs
          "stem":          str,                // base filename
          "include_plots": {                   // per-plot-type flags
            "raw": bool, "shifted_F0": bool, "shifted_FM": bool,
            "double_norm": bool, "reconstructed": bool,
            "d2": bool, "d3": bool, "residuals": bool
          },
          "curve_data":    {name: {time_raw_ms, time_log_ms, curves, key_values}, ...}
        }

    Returns a ZIP file as a binary download.
    """
    payload = request.get_json(force=True)
    params_header = payload.get('params_header', [])
    params_rows   = payload.get('params_rows', [])
    charts        = payload.get('charts', {})
    stem          = payload.get('stem', 'ojip_batch')
    curve_data    = payload.get('curve_data', {})

    # Granular plot flags (with backwards compat for old include_curves/include_diag)
    inc = payload.get('include_plots', {})
    if not inc:
        # Legacy fallback
        ic = payload.get('include_curves', False)
        id_ = payload.get('include_diag', False)
        inc = {
            'raw': ic, 'shifted_F0': ic, 'shifted_FM': ic, 'double_norm': ic,
            'reconstructed': id_, 'd2': id_, 'd3': id_, 'residuals': id_,
        }

    try:
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, 'w', zipfile.ZIP_DEFLATED) as zf:

            # ── 1. Parameters XLSX ────────────────────────────────────────
            xlsx_buf = io.BytesIO()
            wb = Workbook()
            ws = cast(Worksheet, wb.active)  # a new Workbook always has an active sheet
            ws.title = 'Parameters'
            if params_header:
                ws.append(params_header)
            for row in params_rows:
                ws.append(row)
            wb.save(xlsx_buf)
            xlsx_buf.seek(0)
            zf.writestr('params_summary.xlsx', xlsx_buf.getvalue())

            # ── 2. Summary chart PNGs (captured from client canvases) ─────
            # Dynamic chart keys: param-FVFM, mc-panel-WT, mc-compare-chart, etc.
            for cid, data_url in charts.items():
                if not data_url or ',' not in data_url:
                    continue
                b64 = data_url.split(',', 1)[1]
                try:
                    img_bytes = base64.b64decode(b64)
                except Exception:
                    continue
                # Route each chart type to an appropriate subdirectory
                if cid.startswith('param-'):
                    fname = f'parameters/{cid[6:]}.png'
                elif cid.startswith('mc-panel-'):
                    fname = f'panels/{cid[9:]}.png'
                elif cid == 'mc-compare-chart':
                    fname = 'compare.png'
                elif cid == 'mc-aggregate-chart':
                    fname = 'aggregate_curves.png'
                else:
                    fname = f'{cid}.png'
                zf.writestr(f'summary_plots/{fname}', img_bytes)

            # ── 3+4. Individual per-curve plots (flat folder per type) ─────
            if curve_data:
                _render_per_curve(zf, curve_data, inc)

        zip_buf.seek(0)
        dl_name = stem.replace(' ', '_') + '_export.zip'
        return send_file(zip_buf, mimetype='application/zip',
                         as_attachment=True, download_name=dl_name)
    except Exception:
        import traceback; traceback.print_exc()
        return jsonify({'status': 'error',
                        'message': 'An internal error occurred during export.'}), 500




# ─── helpers for batch ZIP export ──────────────────────────────────────────

def _render_per_curve(zf, curve_data, inc):
    """Render per-curve PNGs and write them into *zf* (a ZipFile).

    Folder layout is flat per plot type:
        raw/<name>.png, shifted_F0/<name>.png, …
        reconstructed/<name>.png, d2/<name>.png, d3/<name>.png, residuals/<name>.png

    Returns the number of PNGs added.
    """
    added = 0
    curve_types = [
        ('raw',         'Raw',              'Raw'),
        ('shifted_F0',  'Shifted F0',       'ShiftF0'),
        ('shifted_FM',  'Shifted FM',       'ShiftFM'),
        ('double_norm', 'Double normalised', 'DblNorm'),
    ]

    for name, cd in curve_data.items():
        safe = _safe_zip_name(name)
        time_raw = cd.get('time_raw_ms', [])
        time_log = cd.get('time_log_ms', [])
        curves_d = cd.get('curves', {})
        kv       = cd.get('key_values', {})

        # Curve plots  →  raw/<name>_Raw.png  etc.
        for norm_key, label, suffix in curve_types:
            if not inc.get(norm_key):
                continue
            y_data = curves_d.get(norm_key)
            if y_data and time_raw:
                png = _make_curve_png(time_raw, y_data, name, label, kv)
                zf.writestr(f'{norm_key}/{safe}_{suffix}.png', png)
                added += 1

        # Reconstructed  →  reconstructed/<name>.png
        if inc.get('reconstructed'):
            recon = curves_d.get('reconstructed')
            dnorm = curves_d.get('double_norm')
            if recon and time_log:
                png = _make_diag_png(time_log, recon, name,
                                     'Reconstructed', time_raw, dnorm, kv)
                zf.writestr(f'reconstructed/{safe}_Recon.png', png)
                added += 1

        # D2  →  d2/<name>.png
        if inc.get('d2'):
            d2 = curves_d.get('d2_smooth') or curves_d.get('d2')
            if d2 and time_log:
                png = _make_deriv_png(time_log, d2, name,
                                     'D2 (2nd derivative)', kv)
                zf.writestr(f'd2/{safe}_D2.png', png)
                added += 1

        # D3  →  d3/<name>.png
        if inc.get('d3'):
            d3 = curves_d.get('d3_smooth') or curves_d.get('d3')
            if d3 and time_log:
                png = _make_deriv_png(time_log, d3, name,
                                     'D3 (3rd derivative)', kv)
                zf.writestr(f'd3/{safe}_D3.png', png)
                added += 1

        # Residuals  →  residuals/<name>.png
        if inc.get('residuals'):
            resid = curves_d.get('residuals')
            if resid and time_raw:
                png = _make_deriv_png(time_raw, resid, name, 'Residuals', kv)
                zf.writestr(f'residuals/{safe}_Residuals.png', png)
                added += 1

    return added




def _safe_zip_name(name: str) -> str:
    """Sanitise a curve name for use as a ZIP path component."""
    import re
    s = re.sub(r'[<>:"/\\|?*]', '_', str(name))
    return s.strip().strip('.') or 'unnamed'


def _make_curve_png(time_ms, y_data, title, norm_label, kv=None):
    """Render one OJIP curve plot as a PNG byte string (log x-axis)."""

    t = np.asarray(time_ms, dtype=float)
    y = np.asarray(y_data, dtype=float)
    # Only plot positive times for log scale
    mask = t > 0
    t, y = t[mask], y[mask]

    fig, ax = plt.subplots(figsize=(5, 3))
    ax.semilogx(t, y, 'b-', linewidth=1)
    ax.set_xlabel('Time (ms)')
    ax.set_ylabel('Fluorescence')
    ax.set_title(f'{title} — {norm_label}')

    # Mark FJ, FI, FP, FS — interpolated onto the curve so Y is correct
    # regardless of normalisation (raw / shifted / double-norm)
    _add_phase_markers(ax, t, y, kv)
    if kv:
        ax.legend(fontsize=8)

    buf = io.BytesIO()
    fig.savefig(buf, format='png', dpi=72, bbox_inches='tight')
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()


def _make_diag_png(time_log, recon, title, label,
                   time_raw=None, raw_data=None, kv=None):
    """Render a reconstructed-vs-raw diagnostic plot with FJ/FI/FP markers."""

    fig, ax = plt.subplots(figsize=(5, 3))
    tl = np.asarray(time_log, dtype=float)
    yr = np.asarray(recon, dtype=float)

    # Raw data (measured)
    if raw_data and time_raw:
        tr = np.asarray(time_raw, dtype=float)
        yd = np.asarray(raw_data, dtype=float)
        mask = tr > 0
        ax.semilogx(tr[mask], yd[mask], 'b.', markersize=2, alpha=0.5,
                     label='Measured')

    # Reconstructed (fitted) curve
    ax.semilogx(tl, yr, 'r-', linewidth=1.2, label='Fitted')

    # FJ/FI/FP/FS markers (interpolated onto the reconstructed curve)
    _add_phase_markers(ax, tl, yr, kv)

    ax.set_xlabel('Time (ms)')
    ax.set_ylabel('Fluorescence (double norm.)')
    ax.set_title(title)
    ax.legend(fontsize=8, loc='lower right')
    buf = io.BytesIO()
    fig.savefig(buf, format='png', dpi=72, bbox_inches='tight')
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()


def _make_deriv_png(time_arr, y_data, title, label, kv=None):
    """Render a derivative or residual plot with FJ/FI/FP markers."""

    fig, ax = plt.subplots(figsize=(5, 3))
    t = np.asarray(time_arr, dtype=float)
    y = np.asarray(y_data, dtype=float)
    mask = t > 0
    ax.semilogx(t[mask], y[mask], 'g-', linewidth=1)
    ax.axhline(0, color='grey', linewidth=0.5, linestyle='--')

    # FJ/FI/FP markers (interpolated onto this derivative curve)
    _add_phase_markers(ax, t[mask], y[mask], kv)

    ax.set_xlabel('Time (ms)')
    ax.set_ylabel(label)
    ax.set_title(title)
    if kv:
        ax.legend(fontsize=8)
    buf = io.BytesIO()
    fig.savefig(buf, format='png', dpi=72, bbox_inches='tight')
    plt.close(fig)
    buf.seek(0)
    return buf.getvalue()


def _add_phase_markers(ax, t_arr, y_arr, kv):
    """Add FJ / FI / FP / Q / eS markers to an axes, interpolated onto (t_arr, y_arr)."""
    if not kv:
        return
    t_np = np.asarray(t_arr, dtype=float)
    y_np = np.asarray(y_arr, dtype=float)
    for phase, marker, colour, label in [
        ('FJ', '^', '#e6550d', 'J'),
        ('FI', 'D', '#31a354', 'I'),
        ('FP', 's', '#756bb1', 'P'),
    ]:
        tv = kv.get(f'{phase}_time_deriv_ms')
        if tv is None:
            continue
        # Linear interpolation onto the curve
        yv = float(np.interp(tv, t_np, y_np))
        ax.plot(tv, yv, marker=marker, color=colour, markersize=8,
                label=label, zorder=5, linestyle='none')
    # Q marker (circle, red) — only when Q was detected
    fq_t = kv.get('FQ_time_ms')
    fq_ref = kv.get('FQ_ref')
    if fq_t is not None and fq_ref:
        yv = float(np.interp(fq_t, t_np, y_np))
        ax.plot(fq_t, yv, marker='o', color='#d62728', markersize=8,
                label='Q', zorder=5, linestyle='none')
    # Early S marker (star, teal) — always shown when available
    es_t = kv.get('F_earlyS_time_ms')
    if es_t is not None:
        yv = float(np.interp(es_t, t_np, y_np))
        ax.plot(es_t, yv, marker='*', color='#17becf', markersize=10,
                label='eS', zorder=5, linestyle='none')

    