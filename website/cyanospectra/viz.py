"""Figures. Every function returns a matplotlib Figure; none calls show() or savefig()."""
from __future__ import annotations
import numpy as np
from matplotlib.figure import Figure
import io
from ._utils import as_spectra
from .preprocessing import derivative as _derivative, difference as _difference
from .pigments import LABELS, COLORS  # noqa: F401  (COLORS re-exported; also sent to the page)


def _pick(sp, samples):
    sp = as_spectra(sp)
    names = samples or list(sp["samples"])
    return sp["wavelength"], {n: sp["samples"][n] for n in names}


def plot_spectra(spectra, samples=None, title="Absorption spectra") -> Figure:
    wl, S = _pick(spectra, samples)
    fig = Figure(figsize=(7, 4)); ax = fig.subplots()
    for n, y in S.items():
        ax.plot(wl, y, lw=1.2, label=n)
    ax.set(xlabel="Wavelength (nm)", ylabel="Absorbance", title=title)
    if len(S) <= 12:
        ax.legend(fontsize=7)
    fig.tight_layout()
    return fig


def plot_overlay(curves: dict, title="Overlay") -> Figure:
    """curves: {label: (wavelength, values)} e.g. raw vs corrected."""
    fig = Figure(figsize=(7, 4)); ax = fig.subplots()
    for k, (x, y) in curves.items():
        ax.plot(x, y, lw=1.2, label=k)
    ax.set(xlabel="Wavelength (nm)", ylabel="Absorbance", title=title); ax.legend(fontsize=8)
    fig.tight_layout()
    return fig


def plot_difference(spectra, sample_a, sample_b) -> Figure:
    sp = as_spectra(spectra)
    d = _difference({**sp, "samples": {n: sp["samples"][n] for n in (sample_a, sample_b)}}, sample_b)
    fig = Figure(figsize=(7, 3.5)); ax = fig.subplots()
    ax.plot(d["wavelength"], d["samples"][sample_a], lw=1.2)
    ax.axhline(0, color="k", lw=0.6)
    ax.set(xlabel="Wavelength (nm)", ylabel="\u0394 absorbance", title=f"{sample_a} \u2212 {sample_b}")
    fig.tight_layout()
    return fig


def plot_derivative(spectra, order=2, window=15, samples=None) -> Figure:
    """2nd / 4th derivative spectra (Savitzky-Golay) to reveal hidden overlapping bands."""
    wl, S = _pick(spectra, samples)
    D = _derivative({"wavelength": wl, "samples": S}, order, window)["samples"]
    fig = Figure(figsize=(7, 4)); ax = fig.subplots()
    for n, y in D.items():
        ax.plot(wl, y, lw=1.1, label=n)
    ax.axhline(0, color="k", lw=0.5)
    ax.set(xlabel="Wavelength (nm)", ylabel=f"d{order}A/d\u03bb{order}", title=f"Derivative spectra (order {order})")
    if len(S) <= 12:
        ax.legend(fontsize=7)
    fig.tight_layout()
    return fig


def plot_deconvolution(result: dict, title=None) -> Figure:
    """Observed, fit, individual contributions and baseline (top); residual (bottom)."""
    wl = np.asarray(result["wavelength"]); y = np.asarray(result["observed"])
    fig = Figure(figsize=(7.5, 5.5))
    ax, ar = fig.subplots(2, 1, sharex=True, gridspec_kw={"height_ratios": [3, 1]})
    base = np.asarray(result["baseline"])
    ax.plot(wl, y, "k-", lw=1.2, label="observed")
    ax.plot(wl, result["fitted"], "k--", lw=1.0, label="fit")
    if np.any(base):
        ax.plot(wl, base, color="grey", lw=1, ls=":", label="scattering/baseline")
    done = set()
    for name, comp in result["components"].items():
        pig = name.split("_")[0]
        ax.fill_between(wl, base, base + np.asarray(comp), color=COLORS.get(pig, "grey"), alpha=0.35,
                        label=LABELS.get(pig, pig) if pig not in done else None)
        done.add(pig)
    ax.set(ylabel="Absorbance", title=title or f"{result['method']} deconvolution  (R\u00b2={result['fit']['r2']:.4f})")
    ax.legend(fontsize=7, ncol=2)
    ar.plot(wl, result["residual"], color="#c0392b", lw=0.9); ar.axhline(0, color="k", lw=0.5)
    ar.set(xlabel="Wavelength (nm)", ylabel="Residual")
    fr = result.get("fit_range")  # CyanoTools: wavelengths shown but not fitted -> grey band
    if fr and fr[0] > wl[0]:
        for a in (ax, ar):
            a.axvspan(wl[0], fr[0], color="#8a94a0", alpha=0.14, lw=0)
        ax.text((wl[0] + fr[0]) / 2, 0.98, "not fitted", transform=ax.get_xaxis_transform(), ha="center", va="top",
                fontsize=7, color="#6c757d")
    _style(ax); _style(ar)
    fig.tight_layout()
    return fig


def plot_benchmark(bench: dict) -> Figure:
    fig = Figure(figsize=(11, 3.6)); axes = fig.subplots(1, 3)
    keys = {"noise": "noise_sd", "overlap": "overlap_scale", "scatter": "scatter_mode"}
    for ax, (sw, key) in zip(axes, keys.items()):
        conds = bench["sweeps"][sw]
        x = np.arange(len(conds))
        for m in conds[0]["methods"]:
            ax.plot(x, [c["methods"][m]["median_rel_error"] for c in conds], "o-", label=m)
        ax.set_xticks(x); ax.set_xticklabels([str(c[key]) for c in conds], rotation=30, fontsize=7)
        ax.set(title=f"vs {sw}", ylabel="median relative error"); ax.axhline(0.25, color="grey", ls=":", lw=0.8)
    axes[0].legend(fontsize=8)
    fig.tight_layout()
    return fig


LINESTYLES = ["-", "--", ":", "-."]


def _style(ax):
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.tick_params(direction="out", length=3)


def plot_curves(wavelength, curves, x_label="Wavelength (nm)", y_label="Absorbance", title=None,
                zero_line=False, figsize=(7, 4), y_max=None, line_width=1.3, sd_alpha=0.18,
                legend="best") -> Figure:
    """Publication line plot. curves: [{label, y, color?, sd?, dash?}]; sd draws a shaded +-SD band,
    dash (0-3) picks the line style (composite encoding when there are more groups than hues).
    y_max: top of the y axis (normalised spectra: 1.2, so the maximum is not glued to the frame);
    raised to the data if a curve goes higher. legend: best | right | top | bottom | none
    (right/bottom place it outside the axes)."""
    wl = np.asarray(wavelength, float)
    fig = Figure(figsize=figsize); ax = fig.subplots()
    for c in curves:
        y = np.asarray(c["y"], float)
        thin = bool(c.get("thin"))  # replicate drawn under its group mean: faint, not in the legend
        line, = ax.plot(wl, y, lw=line_width * (0.5 if thin else 1), color=c.get("color"),
                        label=None if thin else c.get("label"), alpha=0.55 if thin else 1, zorder=1 if thin else 2,
                        ls=LINESTYLES[int(c.get("dash") or 0) % len(LINESTYLES)])
        if c.get("sd") is not None:
            sd = np.asarray(c["sd"], float)
            ax.fill_between(wl, y - sd, y + sd, color=line.get_color(), alpha=sd_alpha, lw=0)
    if zero_line:
        ax.axhline(0, color="0.4", lw=0.6)
    ax.set(xlabel=x_label, ylabel=y_label)
    if title:
        ax.set_title(title, fontsize=10)
    ax.set_xlim(wl.min(), wl.max())
    if y_max is not None:
        top = max([float(y_max)] + [float(np.nanmax(np.asarray(c["y"], float) + (np.asarray(c["sd"], float) if c.get("sd") is not None else 0)))
                                    * 1.05 for c in curves if np.isfinite(np.asarray(c["y"], float)).any()])
        ax.set_ylim(top=top)
    named = [c for c in curves if c.get("label") and not c.get("thin")]
    if legend != "none" and 1 < len(named) <= 40:
        ncol = 1 if len(named) <= 14 else 2
        if legend == "right":
            ax.legend(fontsize="small", frameon=False, loc="upper left", bbox_to_anchor=(1.01, 1), ncol=ncol)
        elif legend == "bottom":
            ax.legend(fontsize="small", frameon=False, loc="upper center", bbox_to_anchor=(0.5, -0.18), ncol=min(6, len(named)))
        elif legend == "top":
            ax.legend(fontsize="small", frameon=False, loc="lower center", bbox_to_anchor=(0.5, 1.01), ncol=min(6, len(named)))
        elif len(named) <= 12:
            ax.legend(fontsize="small", frameon=False)
    _style(ax)
    fig.tight_layout()
    return fig


def plot_group_bars(labels, means, sds, points=None, y_label="", color="#3b7dd8", title=None) -> Figure:
    """Group means as bars with +-SD whiskers and the replicates as dots. The caller computes the
    statistics, so the figure shows exactly the numbers of the table it accompanies."""
    x = np.arange(len(labels))
    fig = Figure(figsize=(max(3.5, 0.6 * len(labels) + 1.5), 4)); ax = fig.subplots()
    m = np.asarray([np.nan if v is None else v for v in means], float)
    e = np.asarray([np.nan if v is None else v for v in sds], float)     # no SD (n < 2): no whisker
    ax.bar(x, m, width=0.62, color=color, alpha=0.6, edgecolor=color, lw=0.8)  # color: one, or one per bar
    has_sd = np.isfinite(e) & np.isfinite(m)
    if has_sd.any():
        ax.errorbar(x[has_sd], m[has_sd], yerr=e[has_sd], fmt="none", ecolor="0.1", elinewidth=0.9, capsize=3)
    for i, pts in enumerate(points or []):
        pts = [p for p in pts if p is not None and np.isfinite(p)]
        if pts:
            jitter = np.linspace(-0.12, 0.12, len(pts)) if len(pts) > 1 else [0.0]
            ax.scatter(i + np.asarray(jitter), pts, s=14, color="0.1", edgecolor="white", lw=0.6, zorder=3)
    ax.set_xticks(x); ax.set_xticklabels(labels, rotation=45 if len(labels) > 6 else 0,
                                         ha="right" if len(labels) > 6 else "center", fontsize=8)
    ax.set_ylabel(y_label)
    ax.set_ylim(bottom=min(0.0, float(np.nanmin(m - np.nan_to_num(e))) if np.isfinite(m).any() else 0.0))
    if title:
        ax.set_title(title, fontsize=10)
    _style(ax)
    fig.tight_layout()
    return fig


def figure_bytes(fig: Figure, fmt="png", dpi=300) -> bytes:
    """Render a Figure to PNG (``dpi``) or SVG bytes."""
    if fmt not in ("png", "svg"):
        raise ValueError("format must be png or svg")
    buf = io.BytesIO()
    fig.savefig(buf, format=fmt, dpi=dpi, bbox_inches="tight")
    return buf.getvalue()
