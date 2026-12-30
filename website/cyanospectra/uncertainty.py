"""Parameter uncertainty by residual bootstrap or Monte Carlo noise perturbation (seeded)."""
from __future__ import annotations
import numpy as np
from scipy.optimize import nnls
from ._utils import estimate_noise_sd
from .derived import flatten_metrics, pigment_ratios
from .preprocessing import REF_WL


def estimate_uncertainty(deconvolver, wl, y, result, method="bootstrap", n=50, seed=0, noise_sd=None) -> dict:
    """Refit n perturbed spectra (model structure fixed to the selected one).

    bootstrap:   y* = fitted + residuals resampled with replacement (i.i.d.; understates the error
                 when the residual contains systematic misfit).
    monte_carlo: y* = y + N(0, noise_sd); noise_sd defaults to a robust estimate from the data.
    """
    rng = np.random.default_rng(seed)
    wl, y = np.asarray(wl, float), np.asarray(y, float)
    fitted, res = np.asarray(result["fitted"]), np.asarray(result["residual"])
    sd = noise_sd if noise_sd is not None else estimate_noise_sd(y)
    draws, failed = {}, 0
    for _ in range(int(n)):
        if method == "bootstrap":
            ys = fitted + rng.choice(res, size=res.size, replace=True)
        elif method == "monte_carlo":
            ys = y + rng.normal(0.0, sd, y.size)
        else:
            raise ValueError("method must be 'bootstrap' or 'monte_carlo'")
        try:
            m = flatten_metrics(deconvolver.refit(wl, ys, result))
        except Exception:
            failed += 1
            continue
        for k, v in m.items():
            draws.setdefault(k, []).append(v)
    stats = {}
    for k, v in draws.items():
        a = np.array(v, float)
        a = a[np.isfinite(a)]
        if a.size >= 3:
            stats[k] = {"mean": float(a.mean()), "sd": float(a.std(ddof=1)),
                        "ci95": [float(np.percentile(a, 2.5)), float(np.percentile(a, 97.5))], "n": int(a.size)}
    return {"method": method, "n": int(n), "failed": failed, "seed": seed, "metrics": stats}


# ---------------------------------------------------------------- fit uncertainty of the reference-spectra fit
# (CyanoTools, 2026-12-30.) Scattering backgrounds: power law with a free exponent, with and without an added constant.
# Every perturbed spectrum chooses its own exponent, so only exponents that fit about equally well contribute.
FIT_B = np.arange(0.5, 4.0001, 0.1)
FIT_BLOCK_NM = 25.0      # residuals are correlated between neighbouring wavelengths: resampled in blocks of this length
# Without a factor, nominal 95% ranges held the true value in only 70-90% of simulated spectra (few independent residuals).
# With 1.7: 97-100% (white noise, resampled real residuals, background with a constant, AR(1) 0.85) and 93-97% for
# strongly correlated noise (AR(1) 0.93); 300 simulated Synechocystis spectra per scenario (library 2.3.0).
FIT_WIDEN = 1.7


def fisher_ci(r: float, n: int, z: float = 1.96) -> list | None:
    """95 % confidence interval of a Pearson r (Fisher transformation; assumes n independent points)."""
    if n < 4 or not np.isfinite(r) or abs(r) >= 1:
        return None
    return [float(np.tanh(np.arctanh(r) + s * z / np.sqrt(n - 3))) for s in (-1, 1)]


def effective_n(r, max_lag=40) -> float:
    """Number of independent points in an autocorrelated residual."""
    x = np.asarray(r, float) - np.mean(r)
    s = float(x @ x)
    if s <= 0:
        return float(x.size)
    c = np.array([x[k:] @ x[:x.size - k] for k in range(1, min(max_lag, x.size - 1))]) / s
    cut = int(np.argmax(c < 0)) if (c < 0).any() else c.size
    return x.size / (1.0 + 2.0 * float(c[:cut].sum()))


def _fit_many(designs, Y):
    """Non-negative least squares of every column of Y for every design (Q, R of X = QR); the best design per column.
    -> (weights, index of the design)."""
    total = (Y ** 2).sum(0)
    best = np.full(Y.shape[1], np.inf)
    W, which = np.zeros((designs[0][1].shape[1], Y.shape[1])), np.zeros(Y.shape[1], int)
    bounded = []                                     # designs whose unconstrained solution has a negative weight
    for i, (Q, R) in enumerate(designs):
        z = Q.T @ Y                                  # all that the fit needs to know of Y
        w = np.linalg.solve(R, z)
        rss = total - (z ** 2).sum(0)
        neg = (w < 0).any(0)
        bounded += [(rss[j], i, j, z[:, j]) for j in np.where(neg)[0]]
        u = ~neg & (rss < best)
        best[u], which[u] = rss[u], i
        W[:, u] = w[:, u]
    for low, i, j, z in sorted(bounded, key=lambda x: x[0]):     # low: lower bound of the constrained RSS
        if low < best[j]:
            w, q = nnls(designs[i][1], z)
            if low + q * q < best[j]:
                best[j], which[j] = low + q * q, i
                W[:, j] = w
    return W, which


def fit_interval(A, wl, y, pigments, result, n=100, seed=0, widen=None) -> dict:
    """95% range of the ratios and concentrations of a reference-spectra fit with a power-law background:
    {'ratio:Car/Chl': [low, high], 'conc:Chl': [low, high], ..}.

    Covers the noise and misfit of the spectrum and the choice of the scattering background. It does not cover errors
    that leave no trace in the residual: the absorption coefficients and shapes of the reference spectra, cell size, and
    the measurement geometry. A: absorbance per unit amount, one column per pigment (as used by the fit)."""
    wl, y = np.asarray(wl, float), np.asarray(y, float)
    widen = FIT_WIDEN if widen is None else widen
    rng = np.random.default_rng(seed)
    N, draws = y.size, []
    L = max(int(round(FIT_BLOCK_NM / float(np.median(np.diff(wl))))), 1)
    for const in (False, True):
        extra = [np.ones(N)] if const else []
        designs = []
        for b in FIT_B:
            designs.append(np.linalg.qr(np.column_stack([A, (wl / REF_WL) ** (-b), *extra])))
        w, i = _fit_many(designs, y[:, None])
        Q, R = designs[int(i[0])]
        fitted = Q @ (R @ w[:, 0])
        r, k = y - fitted, R.shape[1] + 1
        ne = min(max(effective_n(r), 3.0 * k), N)
        r = r * np.sqrt(ne / (ne - k))                # the fit absorbs part of the noise
        start = rng.integers(0, N, (n, -(-N // L)))
        idx = ((start[:, :, None] + np.arange(L)) % N).reshape(n, -1)[:, :N]
        E = r[idx] * rng.choice([-1.0, 1.0], (n, 1))
        draws.append(_fit_many(designs, fitted[:, None] + E.T)[0][:len(pigments)])
    metrics = {}
    for w in np.concatenate(draws, axis=1).T:
        amounts = dict(zip(pigments, w))
        for key, v in [(f"conc:{p}", v) for p, v in amounts.items()] + [(f"ratio:{q}", v) for q, v in pigment_ratios(amounts).items()]:
            metrics.setdefault(key, []).append(v)
    out = {}
    for key, v in metrics.items():
        kind, name = key.split(":", 1)
        est = result["ratios"].get(name) if kind == "ratio" else (result["pigments"].get(name) or {}).get("conc")
        a = np.asarray(v, float)
        a = a[np.isfinite(a)]
        if est is None or not np.isfinite(est) or a.size < 0.9 * 2 * n:     # e.g. a ratio to a pigment that is absent
            continue
        lo, hi = np.percentile(a, [2.5, 97.5])
        if hi <= 0:                                    # pigment not in the model
            continue
        out[key] = [max(float(est - widen * max(est - lo, 0.0)), 0.0), float(est + widen * max(hi - est, 0.0))]
    return out
