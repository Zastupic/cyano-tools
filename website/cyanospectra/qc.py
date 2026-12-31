"""Quality control: structured findings (code, severity, message), never printed warnings."""
from __future__ import annotations
import numpy as np
from ._utils import as_spectra, estimate_noise_sd, group_of


def _f(code, severity, message, sample=None, value=None):
    return {"code": code, "severity": severity, "message": message, "sample": sample, "value": value}


RESIDUAL_LIMIT = 0.055       # fraction of the signal, see residual_misfit
RESIDUAL_REGION = (600.0, 700.0)


def residual_misfit(wl, observed, residual, window=9) -> float:
    """Systematic misfit at 600-700 nm: RMS of the smoothed residual, random noise subtracted, relative to the signal
    range there. Reference-spectra fit with a power-law background, 32 Synechocystis spectra: at most 0.041 (0.048 with
    6x noise added), without APC in the model at least 0.077, 20 algae fitted as cyanobacteria at least 0.064.
    Not usable with the algal libraries: correct choices give 0.08-0.31, their reference spectra are approximate."""
    wl = np.asarray(wl, float)
    m = (wl >= RESIDUAL_REGION[0]) & (wl <= RESIDUAL_REGION[1])
    if m.sum() < 3 * window:
        return float("nan")
    smooth = lambda v: np.convolve(np.pad(np.asarray(v, float), window // 2, mode="edge"), np.ones(window) / window, "valid")  # noqa: E731
    y, r = smooth(observed)[m], smooth(residual)[m]
    signal = float(y.max() - y.min())
    noise = estimate_noise_sd(observed) / np.sqrt(window)
    return float(np.sqrt(max(np.mean(r ** 2) - noise ** 2, 0.0)) / signal) if signal > 0 else float("nan")


def run_qc(spectra, saturation=1.5, noise_warn=0.005, min_span=200.0, groups=None, outlier_factor=3.0,
           chl_peak_range=None, high_absorbance=None) -> list:
    """Structured QC findings. ``groups`` maps sample -> replicate group (default: ``group_of``).

    chl_peak_range: optional (lo, hi) nm; warns when the Chl a red maximum (searched 640-720 nm) lies
    outside it - a sign of a wavelength-calibration error or a shifted spreadsheet column
    (in vivo cyanobacteria ~675-682 nm; extracts in organic solvents ~661-665 nm).
    high_absorbance: optional limit below ``saturation`` for cell suspensions, whose absorbance stops following
    the pigment content earlier than that of clear solutions (Solovchenko et al. 2011: above 10 mg/L Chl a in the strong bands)."""
    sp = as_spectra(spectra)
    wl, S = sp["wavelength"], sp["samples"]
    # findings raised while parsing (empty / partial columns) come first
    out = [dict(f) for f in (sp.get("source") or {}).get("findings", [])]
    span = float(wl.max() - wl.min())
    if span < min_span:
        out.append(_f("NARROW_RANGE", "error", f"Wavelength span {span:.0f} nm is below {min_span:.0f} nm; "
                      "deconvolution is not meaningful.", value=span))
    elif wl.min() > 420 or wl.max() < 700:
        out.append(_f("NARROW_RANGE", "warning", f"Range {wl.min():.0f}-{wl.max():.0f} nm does not cover "
                      "400-700 nm; some pigment bands are missing.", value=[float(wl.min()), float(wl.max())]))
    if wl.max() < 730:
        out.append(_f("NO_NIR_BASELINE", "warning", "Spectrum ends below 730 nm: scattering cannot be "
                      "estimated from the near-infrared region; use baseline='power_law' in the fit."))
    for n, y in S.items():
        if not np.all(np.isfinite(y)):
            out.append(_f("NAN_VALUES", "error", f"{n}: contains non-finite values.", n))
            continue
        if y.max() > saturation:
            out.append(_f("SATURATION", "error", f"{n}: maximum absorbance {y.max():.2f} exceeds {saturation}; "
                          "detector may be saturated, dilute the sample.", n, float(y.max())))
        elif high_absorbance is not None and y.max() > high_absorbance:
            out.append(_f("HIGH_ABSORBANCE", "warning", f"{n}: maximum absorbance {y.max():.2f} exceeds "
                          f"{high_absorbance:g}; the absorbance of a cell suspension may no longer be proportional to "
                          "its pigment content. Dilute the sample and measure it again.", n, float(y.max())))
        if y.min() < -0.01:
            out.append(_f("NEGATIVE_VALUES", "warning", f"{n}: negative absorbance (min {y.min():.3f}); "
                          "check the blank.", n, float(y.min())))
        sd = estimate_noise_sd(y)
        if sd > noise_warn:
            out.append(_f("NOISE_LEVEL", "warning", f"{n}: noise sd ~{sd:.4f} exceeds {noise_warn}.", n, sd))
        if chl_peak_range is not None:
            m = (wl >= 640) & (wl <= 720)
            if m.sum() >= 10:
                pk = float(wl[m][int(np.argmax(y[m]))])
                if not (chl_peak_range[0] <= pk <= chl_peak_range[1]):
                    out.append(_f("PEAK_POSITION", "warning", f"{n}: Chl a red maximum at {pk:.0f} nm, expected "
                                  f"{chl_peak_range[0]:.0f}-{chl_peak_range[1]:.0f} nm; check the wavelength "
                                  "calibration or the column alignment in the file.", n, pk))
        if y.max() - np.median(y[-10:]) < 0.02:
            out.append(_f("LOW_SIGNAL", "warning", f"{n}: peak-to-baseline difference below 0.02; "
                          "culture too dilute.", n, float(y.max() - np.median(y[-10:]))))
    # replicates
    names = list(S)
    grp = {}
    for n in names:
        g = (groups or {}).get(n) if isinstance(groups, dict) else None
        grp.setdefault(g or group_of(n), []).append(n)
    for g, members in grp.items():
        if len(members) < 2 or not all(np.all(np.isfinite(S[m])) for m in members):
            continue
        Y = np.array([S[m] for m in members])
        level = float(np.mean(np.abs(Y)))
        floor = max(0.01, 0.05 * level)
        if len(members) == 2:
            d = float(np.sqrt(np.mean((Y[0] - Y[1]) ** 2)))
            if d > max(floor, 0.15 * level):
                out.append(_f("REPLICATE_MISMATCH", "warning", f"Replicates of '{g}' differ (RMS {d:.3f}).",
                              None, d))
            continue
        gmed = np.median(Y, axis=0)  # pointwise group median: robust to one outlier when n >= 3
        dist = [float(np.sqrt(np.mean((Y[i] - gmed) ** 2))) for i in range(len(members))]
        med = float(np.median(dist))
        for m, d in zip(members, dist):
            if d > max(outlier_factor * med, floor):
                out.append(_f("OUTLIER_REPLICATE", "warning", f"{m}: deviates from its replicates "
                              f"(RMS {d:.3f} vs median {med:.3f}).", m, d))
    return out


def has_errors(findings) -> bool:
    return any(f["severity"] == "error" for f in findings)


MEASUREMENT_LABELS = {"whole": "whole cells", "chl_car": "an extract in an organic solvent (Chl/Car)",
                      "pbs": "a PBS (phycobiliprotein) extract"}


def guess_measurement_one(wl, y):
    """Measurement type of one spectrum from its band positions, or None if unclear.

    - PBS extract: highest band at 600-640 nm (PC) and no Chl a band (A678 < A652, the APC band).
    - Whole cells: red Chl a maximum at 670-705 nm (in vivo Qy; 705 tolerates red-shifted data).
    - Extract in an organic solvent: red Chl a maximum at 655-670 nm (Qy at 661-665 nm; the solvents cannot be told apart)."""
    wl = np.asarray(wl, float); y = np.asarray(y, float)
    ok = np.isfinite(y)
    if ok.sum() < 20 or wl[ok].min() > 600 or wl[ok].max() < 700:
        return None
    w, v = wl[ok], y[ok]
    at = lambda x: float(np.interp(x, w, v))
    vis = (w >= 550) & (w <= 720)
    peak_vis = float(w[vis][np.argmax(v[vis])])
    red = (w >= 640) & (w <= 720)
    peak_red = float(w[red][np.argmax(v[red])])
    if 600 <= peak_vis <= 640 and at(678) < at(652):
        return "pbs"
    if 670 <= peak_red <= 705:
        return "whole"
    if 655 <= peak_red < 670:
        return "chl_car"
    return None


def guess_measurement(spectra) -> dict:
    """Majority vote over samples: {kind, share, votes}. kind is None when no type has >= 60 %."""
    sp = as_spectra(spectra)
    votes = {}
    for y in sp["samples"].values():
        k = guess_measurement_one(sp["wavelength"], y)
        votes[k] = votes.get(k, 0) + 1
    n = sum(votes.values())
    best = max((k for k in votes if k), key=lambda k: votes[k], default=None)
    share = votes.get(best, 0) / n if n else 0.0
    return {"kind": best if share >= 0.6 else None, "share": share, "votes": votes}
