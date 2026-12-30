"""Two deconvolution methods behind one interface: Gaussian decomposition and NNLS unmixing."""
from __future__ import annotations
import itertools
import math
from abc import ABC, abstractmethod
import numpy as np
from scipy.optimize import least_squares, nnls
from ._utils import K_FWHM, gaussian, gaussian_area, trapz
from .derived import pigment_ratios
from .pigments import PIGMENTS, OPTIONAL_BANDS, nominal_bands, default_model_pigments
from .preprocessing import REF_WL
from .reference import default_library
from . import package as _package

B_RANGE = (0.5, 4.0)
PACKAGE_MAX_ITER, PACKAGE_TOL = 200, 1e-6   # cell-size correction: fixed-point iterations


def fit_stats(y, fitted, k):
    n = y.size
    rss = float(np.sum((y - fitted) ** 2))
    tss = float(np.sum((y - y.mean()) ** 2))
    ll = n * math.log(max(rss / n, 1e-30))
    return {"r2": 1 - rss / tss if tss > 0 else float("nan"), "rmse": math.sqrt(rss / n), "rss": rss,
            "aic": ll + 2 * k, "bic": ll + k * math.log(n), "n_params": int(k), "n_points": int(n)}


# search for the scattering exponent of the reference-spectra fit, coarse to fine (CyanoTools, 2026-12-30). Equal to a full
# search in steps of 0.01 (one minimum per spectrum); steps of 0.25 alone shifted APC/PC by up to 9 %, Car/Chl by up to 4 %.
B_STEPS = (0.25, 0.05, 0.01)

# manual parameters (CyanoTools, 2026-12-26): the page's sliders set them; results are assembled by the same
# _assemble as a fit, so fit statistics, concentrations and ratios come from one code path
MANUAL_LIMITS = {"shift": 60.0, "width": (0.1, 5.0)}
_INF = float("inf")


def manual_baseline(kind: str, wl, params: dict):
    """(column, weight, exponent) of a manually set scattering baseline; column None for 'none'."""
    params = params or {}
    if kind == "power_law":
        b = float(np.clip(float(params.get("b", 2.0)), *B_RANGE))
        return (wl / REF_WL) ** (-b), max(float(params.get("a500", 0.0)), 0.0), b
    if kind == "offset":
        return np.ones_like(wl), float(params.get("offset", 0.0)), None
    return None, 0.0, None


def _mark_manual(res: dict) -> dict:
    res["manual"] = True
    res["warnings"] = [w for w in res.get("warnings", []) if w.get("code") != "BOUND_HIT"]
    return res


class Deconvolver(ABC):
    """Common interface: fit() returns a JSON-friendly result dict; refit() is used for uncertainty;
    manual() assembles a result from parameters set by hand (no optimisation)."""
    name = "base"

    @abstractmethod
    def fit(self, wl, y) -> dict: ...

    @abstractmethod
    def refit(self, wl, y, reference_result) -> dict: ...


# ---------------------------------------------------------------- Gaussian decomposition
class GaussianDeconvolver(Deconvolver):
    name = "gaussian"

    def __init__(self, baseline="none", max_shift=5.0, fwhm_range=(0.6, 1.6), include_pe="auto",
                 select_model=True, criterion="bic", bands=None, max_nfev=300, conc_per_area=None):
        """conc_per_area: optional {pigment: (ug/mL) per (absorbance x nm)}, e.g. 1 / integral of a
        mass-specific reference spectrum over the fit range. When given, concentrations and mass
        ratios are reported (an estimate: Gaussian bands do not carry every minor band of a pigment)."""
        self.conc_per_area = dict(conc_per_area) if conc_per_area else None
        if baseline not in ("none", "offset", "power_law"):
            raise ValueError("baseline must be 'none', 'offset' or 'power_law'")
        self.baseline, self.max_shift, self.fwhm_range = baseline, float(max_shift), fwhm_range
        self.include_pe, self.select_model, self.criterion = include_pe, select_model, criterion
        self.bands = [dict(b) for b in (bands or nominal_bands())]
        self.max_nfev = max_nfev

    def _candidates(self):
        names = [b["name"] for b in self.bands]
        pe = {b["name"] for b in self.bands if b["pigment"] == "PE"}
        if not self.select_model:
            return [[n for n in names if not (n in pe and self.include_pe is not True)]]
        optional = {b["name"] for b in self.bands if b.get("optional", b["name"] in OPTIONAL_BANDS)}
        opt = [n for n in names if n in optional and not (n in pe and self.include_pe != "auto")]
        fixed = [n for n in names if n not in opt and not (n in pe and self.include_pe is False)]
        cands = []
        for r in range(len(opt) + 1):
            for sub in itertools.combinations(opt, r):
                keep = set(fixed) | set(sub)
                cands.append([n for n in names if n in keep])
        return sorted(cands, key=len)

    # -- core least-squares fit
    def _fit(self, wl, y, bands, start=None):
        n, ymax = len(bands), max(float(y.max()), 1e-3)
        c0 = np.array([b["centre"] for b in bands]); f0 = np.array([b["fwhm"] for b in bands])
        nb = {"none": 0, "offset": 1, "power_law": 2}[self.baseline]
        # per-band constraints (CyanoTools): "max_shift" (nm) and "fwhm_range" (factors) override the
        # deconvolver's; 0 shift / (1, 1) range lock the centre / width at the given value
        lock = 1e-6
        sh = np.array([max(float(b.get("max_shift", self.max_shift)), lock) for b in bands])
        fr = [b.get("fwhm_range", self.fwhm_range) for b in bands]
        flo = np.array([min(float(r[0]), 1 - lock) for r in fr]); fhi = np.array([max(float(r[1]), 1 + lock) for r in fr])
        lbs = np.concatenate([np.zeros(n), c0 - sh, f0 * flo])
        ubs = np.concatenate([np.full(n, 2 * ymax), c0 + sh, f0 * fhi])
        if start is None:
            x0 = np.concatenate([np.clip(np.interp(c0, wl, y) * 0.5, 1e-4, ymax), c0, f0])
            tail = float(np.mean(y[-10:]))
            b0 = [] if nb == 0 else ([0.0] if nb == 1 else [max(tail, 1e-3) * (wl[-10:].mean() / REF_WL) ** 1.5, 1.5])
        else:
            x0 = np.concatenate([start["h"], start["c"], start["f"]]); b0 = start["base"]
        if self.baseline == "offset":
            lbs, ubs = np.append(lbs, -ymax), np.append(ubs, ymax)
        elif self.baseline == "power_law":
            lbs, ubs = np.concatenate([lbs, [0.0, B_RANGE[0]]]), np.concatenate([ubs, [5 * ymax + 0.5, B_RANGE[1]]])
        x0 = np.concatenate([x0, b0]) if nb else x0
        eps = 1e-7
        x0 = np.clip(x0, lbs + eps, ubs - eps)
        k = K_FWHM

        def parts(p):
            h, c, f = p[:n], p[n:2 * n], p[2 * n:3 * n]
            s = f / k
            G = h[:, None] * np.exp(-((wl[None, :] - c[:, None]) ** 2) / (2 * s[:, None] ** 2))
            return h, c, f, s, G

        def curve(p):
            if self.baseline == "offset":
                return np.full_like(wl, p[3 * n])
            if self.baseline == "power_law":
                return p[3 * n] * (wl / REF_WL) ** (-p[3 * n + 1])
            return np.zeros_like(wl)

        def resid(p):
            return y - (parts(p)[4].sum(0) + curve(p))

        def jac(p):
            h, c, f, s, G = parts(p)
            d = wl[None, :] - c[:, None]
            J = np.zeros((wl.size, 3 * n + nb))
            J[:, :n] = (G / np.where(h > 0, h, 1)[:, None]).T if np.all(h > 0) else \
                np.exp(-(d ** 2) / (2 * s[:, None] ** 2)).T
            J[:, n:2 * n] = (G * d / s[:, None] ** 2).T
            J[:, 2 * n:3 * n] = (G * d ** 2 / s[:, None] ** 3 / k).T
            if self.baseline == "offset":
                J[:, 3 * n] = 1.0
            elif self.baseline == "power_law":
                u = (wl / REF_WL) ** (-p[3 * n + 1])
                J[:, 3 * n] = u
                J[:, 3 * n + 1] = -p[3 * n] * u * np.log(wl / REF_WL)
            return -J

        r = least_squares(resid, x0, jac=jac, bounds=(lbs, ubs), x_scale="jac", max_nfev=self.max_nfev)
        p = r.x
        return {"h": p[:n], "c": p[n:2 * n], "f": p[2 * n:3 * n], "base": p[3 * n:], "fitted": y - r.fun,
                "lb": lbs, "ub": ubs, "p": p}

    def _assemble(self, wl, y, bands, fit, selection=None):
        n = len(bands)
        sig = fit["f"] / K_FWHM
        out_bands, comps, warns = [], {}, []
        for i, b in enumerate(bands):
            area = gaussian_area(fit["h"][i], sig[i])
            out_bands.append({"name": b["name"], "pigment": b["pigment"], "centre": float(fit["c"][i]),
                              "fwhm": float(fit["f"][i]), "height": float(fit["h"][i]), "area": float(area)})
            comps[b["name"]] = gaussian(wl, fit["h"][i], fit["c"][i], sig[i])
            for what, v, j in (("centre", fit["c"][i], n + i), ("fwhm", fit["f"][i], 2 * n + i)):
                locked = fit["ub"][j] - fit["lb"][j] < 1e-3  # held on purpose, not a bound problem
                if not locked and (abs(v - fit["lb"][j]) < 1e-3 * max(1, abs(v)) or abs(v - fit["ub"][j]) < 1e-3 * max(1, abs(v))):
                    warns.append({"code": "BOUND_HIT", "message": f"{b['name']}: {what} at its bound ({v:.1f})"})
        total = sum(b["area"] for b in out_bands) or float("nan")
        for b in out_bands:
            b["share"] = b["area"] / total
        areas = {p: sum(b["area"] for b in out_bands if b["pigment"] == p) for p in PIGMENTS}
        tot_p = sum(areas.values()) or float("nan")
        base_curve = fit["fitted"] - sum(comps.values())
        bp = {}
        if self.baseline == "offset":
            bp = {"offset": float(fit["base"][0])}
        elif self.baseline == "power_law":
            bp = {"a500": float(fit["base"][0]), "b": float(fit["base"][1])}
        k = 3 * n + len(fit["base"])
        if self.conc_per_area:
            conc = {p: areas[p] * self.conc_per_area.get(p, 0.0) for p in PIGMENTS}
            tot_c = sum(conc.values()) or float("nan")
            pig = {p: {"area": areas[p], "share": conc[p] / tot_c, "conc": conc[p]} for p in PIGMENTS}
            ratios, basis = pigment_ratios(conc), "mass"
        else:
            pig = {p: {"area": areas[p], "share": areas[p] / tot_p} for p in PIGMENTS}
            ratios, basis = pigment_ratios(areas), "area"
        res = {"method": "gaussian", "wavelength": wl, "observed": y, "fitted": fit["fitted"],
               "residual": y - fit["fitted"], "baseline": base_curve, "baseline_params": bp,
               "components": comps, "bands": out_bands,
               "pigments": pig, "ratios": ratios, "ratio_basis": basis, "fit": fit_stats(y, fit["fitted"], k),
               "model": {"bands": [b["name"] for b in bands], "baseline": self.baseline},
               "model_selection": selection or [], "warnings": warns}
        return res

    def fit(self, wl, y):
        wl, y = np.asarray(wl, float), np.asarray(y, float)
        trials = []
        for names in self._candidates():
            bands = [b for b in self.bands if b["name"] in names]
            f = self._fit(wl, y, bands)
            trials.append((names, bands, f, fit_stats(y, f["fitted"], 3 * len(bands) + len(f["base"]))))
        best = min(range(len(trials)), key=lambda i: trials[i][3][self.criterion])
        sel = [{"model": "+".join(t[0]), "n_bands": len(t[0]), "aic": t[3]["aic"], "bic": t[3]["bic"],
                "rss": t[3]["rss"], "selected": i == best} for i, t in enumerate(trials)]
        return self._assemble(wl, y, trials[best][1], trials[best][2], sel)

    def refit(self, wl, y, ref):
        wl, y = np.asarray(wl, float), np.asarray(y, float)
        names = ref["model"]["bands"]
        bands = [next(b for b in self.bands if b["name"] == nm) for nm in names]
        by = {b["name"]: b for b in ref["bands"]}
        base = [] if self.baseline == "none" else list(ref["baseline_params"].values())
        start = {"h": np.array([by[nm]["height"] for nm in names]), "c": np.array([by[nm]["centre"] for nm in names]),
                 "f": np.array([by[nm]["fwhm"] for nm in names]), "base": np.array(base)}
        return self._assemble(wl, y, bands, self._fit(wl, y, bands, start))

    def manual(self, wl, y, params: dict) -> dict:
        """params: {"bands": [{name, pigment, centre, fwhm, height}], "baseline": {...}}."""
        wl, y = np.asarray(wl, float), np.asarray(y, float)
        given = [b for b in (params.get("bands") or []) if b.get("pigment") in PIGMENTS]
        if not given:
            raise ValueError("no bands given")
        bands = [{"name": b["name"], "pigment": b["pigment"]} for b in given]
        h = np.array([max(float(b["height"]), 0.0) for b in given])
        c = np.array([float(b["centre"]) for b in given])
        f = np.array([max(float(b["fwhm"]), 1.0) for b in given])
        col, bw, bexp = manual_baseline(self.baseline, wl, params.get("baseline"))
        base = [] if col is None else ([bw] if bexp is None else [bw, bexp])
        fitted = sum((gaussian(wl, h[i], c[i], f[i] / K_FWHM) for i in range(len(given))), np.zeros_like(wl))
        if col is not None:
            fitted = fitted + bw * col
        nb = len(base)
        fit = {"h": h, "c": c, "f": f, "base": np.array(base, float), "fitted": fitted,
               "lb": np.full(3 * len(given) + nb, -_INF), "ub": np.full(3 * len(given) + nb, _INF)}
        return _mark_manual(self._assemble(wl, y, bands, fit))


# ---------------------------------------------------------------- NNLS unmixing
class NNLSDeconvolver(Deconvolver):
    name = "nnls"

    def __init__(self, library=None, pigments=None, reference_ids=None, baseline="none", include_pe="auto",
                 select_model=True, criterion="bic", package=None):
        if baseline not in ("none", "offset", "power_law"):
            raise ValueError("baseline must be 'none', 'offset' or 'power_law'")
        self.lib = library or default_library()
        self.pigments = list(pigments or default_model_pigments(self.lib.pigments()))
        self.ids, self.baseline = reference_ids or {}, baseline
        self.include_pe, self.select_model, self.criterion = include_pe, select_model, criterion
        # cell-size (package effect) correction relative to the reference cells (package.py); mass-specific
        # libraries only, since it needs absorbance per µg Chl a
        self.package = _package.clean_config(package) if self.lib.mass_specific else None

    def _package_factor(self, A_ref, w, pigs):
        return _package.composition_factor(A_ref, w, pigs.index("Chl") if "Chl" in pigs else None, self.package)

    def _solve(self, wl, y, pigs):
        A_ref = self.lib.matrix(wl, pigs, self.ids)
        if not self.package:
            return self._solve_matrix(wl, y, A_ref)
        # the correction depends on the composition: fit, recompute f from the fitted amounts, refit (fixed point)
        f = np.ones(wl.size)
        for it in range(1, PACKAGE_MAX_ITER + 1):
            s = self._solve_matrix(wl, y, A_ref * f[:, None])
            f_new = self._package_factor(A_ref, s["w"], pigs)
            done = float(np.max(np.abs(f_new - f))) < PACKAGE_TOL
            f = f_new
            if done:
                break
        s = self._solve_matrix(wl, y, A_ref * f[:, None])
        s["package"] = {"factor": f, "iterations": it, "converged": done}
        return s

    def _solve_matrix(self, wl, y, A):
        """Non-negative fit; with a power law, the exponent with the smallest residual (to B_STEPS[-1])."""
        def solve(b, col):
            M = A if col is None else np.column_stack([A, col])
            R = np.linalg.qr(np.column_stack([M, y]), mode="r")      # same least-squares problem in a few rows
            w, rn = nnls(R[:, :-1], R[:, -1])
            return {"w": w[:A.shape[1]], "base_w": float(w[-1]) if col is not None else 0.0, "b": b, "rss": rn ** 2, "col": col, "M": M, "x": w}
        if self.baseline == "power_law":
            best, tried = None, np.arange(B_RANGE[0], B_RANGE[1] + 1e-9, B_STEPS[0])
            for i, step in enumerate(B_STEPS):
                if i:
                    n = int(round(B_STEPS[i - 1] / step)) - 1
                    tried = best["b"] + step * np.arange(-n, n + 1)
                for b in tried[(tried >= B_RANGE[0] - 1e-9) & (tried <= B_RANGE[1] + 1e-9)]:
                    b = round(float(b), 6)
                    s = solve(b, (wl / REF_WL) ** (-b))
                    if best is None or s["rss"] < best["rss"]:
                        best = s
        elif self.baseline == "offset":
            best = solve(None, np.ones_like(wl))
        else:
            best = solve(None, None)
        fit = best.pop("M") @ best.pop("x")
        return {**best, "fitted": fit, "rss": float(np.sum((y - fit) ** 2)), "A": A}

    def _assemble(self, wl, y, pigs, s, selection=None):
        comps = {p: s["w"][i] * s["A"][:, i] for i, p in enumerate(pigs)}
        mass = self.lib.mass_specific
        if mass:
            # weights are concentrations (ug/mL, 1 cm); areas are the integrated contributions
            conc = {p: (float(s["w"][pigs.index(p)]) if p in pigs else 0.0) for p in PIGMENTS}
            areas = {p: (trapz(comps[p], wl) if p in pigs else 0.0) for p in PIGMENTS}
        else:
            conc = None
            areas = {p: (float(s["w"][pigs.index(p)]) if p in pigs else 0.0) for p in PIGMENTS}
        basis = conc if mass else areas
        tot = sum(basis.values()) or float("nan")
        base = s["base_w"] * s["col"] if s["col"] is not None else np.zeros_like(wl)
        bp = {}
        if self.baseline == "offset":
            bp = {"offset": s["base_w"]}
        elif self.baseline == "power_law":
            bp = {"a500": s["base_w"], "b": float(s["b"])}
        k = int(np.sum(s["w"] > 1e-12)) + (0 if self.baseline == "none" else len(bp) if self.baseline == "power_law" else 1)
        res = {"method": "nnls", "wavelength": wl, "observed": y, "fitted": s["fitted"],
               "residual": y - s["fitted"], "baseline": base, "baseline_params": bp, "components": comps,
               "bands": [], "pigments": {p: {"area": areas[p], "share": basis[p] / tot,
                                             **({"conc": conc[p]} if mass else {})} for p in PIGMENTS},
               "ratios": pigment_ratios(basis), "ratio_basis": "mass" if mass else "area",
               "fit": fit_stats(y, s["fitted"], k),
               "model": {"pigments": list(pigs), "baseline": self.baseline, "library_version": self.lib.version,
                         "library_units": self.lib.units},
               "model_selection": selection or [], "warnings": []}
        if self.package:
            pk = s.get("package") or {}
            f = pk.get("factor", np.ones(wl.size))
            res["model"]["package"] = dict(self.package)
            res["package"] = {**self.package, **_package.summary(wl, f), "factor": f,
                              "iterations": pk.get("iterations", 0), "converged": pk.get("converged", True)}
            if "Chl" not in pigs or not conc or conc.get("Chl", 0) <= 1e-12:
                res["warnings"].append({"code": "PACKAGE_NO_CHL", "message": "Cell-size correction not applied: no Chl a in the fit"})
            elif float(np.min(f)) < _package.STRONG:
                res["warnings"].append({"code": "PACKAGE_STRONG", "message": f"Cell-size correction above 2x (absorption "
                                        f"x{float(np.min(f)):.2f} at its strongest): check the cell diameter and "
                                        "the Chl a content per cell volume"})
            if not pk.get("converged", True):
                res["warnings"].append({"code": "PACKAGE_NOT_CONVERGED", "message": "Cell-size correction did not converge"})
        return res

    def _candidates(self):
        base = [p for p in self.pigments if not (p == "PE" and self.include_pe is False)]
        if "PE" in base and self.include_pe == "auto" and self.select_model:
            return [[p for p in base if p != "PE"], base]
        if "PE" in base and self.include_pe == "auto":
            return [[p for p in base if p != "PE"]]
        return [base]

    def fit(self, wl, y):
        wl, y = np.asarray(wl, float), np.asarray(y, float)
        trials = []
        for pigs in self._candidates():
            s = self._solve(wl, y, pigs)
            k = int(np.sum(s["w"] > 1e-12)) + (0 if self.baseline == "none" else 1)
            trials.append((pigs, s, fit_stats(y, s["fitted"], k)))
        best = min(range(len(trials)), key=lambda i: trials[i][2][self.criterion])
        sel = [{"model": "+".join(t[0]), "n_bands": len(t[0]), "aic": t[2]["aic"], "bic": t[2]["bic"],
                "rss": t[2]["rss"], "selected": i == best} for i, t in enumerate(trials)]
        return self._assemble(wl, y, trials[best][0], trials[best][1], sel)

    def refit(self, wl, y, ref):
        wl, y = np.asarray(wl, float), np.asarray(y, float)
        pigs = ref["model"]["pigments"]
        return self._assemble(wl, y, pigs, self._solve(wl, y, pigs))

    def manual(self, wl, y, params: dict) -> dict:
        """params: {"amounts": {pigment: weight}, "baseline": {...}}; the weight is the concentration
        (mass-specific library) or the area (unit-area library), as in a fit."""
        wl, y = np.asarray(wl, float), np.asarray(y, float)
        amounts = params.get("amounts") or {}
        pigs = [p for p in self.pigments if p in amounts and not (p == "PE" and self.include_pe is False)]
        if not pigs:
            raise ValueError("no pigment amounts given")
        A = self.lib.matrix(wl, pigs, self.ids)
        w = np.array([max(float(amounts[p]), 0.0) for p in pigs])
        pk = None
        if self.package:   # the same cell-size correction as a fit, for the amounts set by hand
            f = self._package_factor(A, w, pigs)
            A, pk = A * f[:, None], {"factor": f, "iterations": 0, "converged": True}
        col, bw, bexp = manual_baseline(self.baseline, wl, params.get("baseline"))
        fitted = A @ w + (bw * col if col is not None else 0.0)
        s = {"w": w, "base_w": bw, "b": bexp, "fitted": fitted, "rss": float(np.sum((y - fitted) ** 2)),
             "A": A, "col": col, "package": pk}
        return _mark_manual(self._assemble(wl, y, pigs, s))


# ---------------------------------------------------------------- Gaussian pigment shapes (CyanoTools)
class ShapeGaussianDeconvolver(Deconvolver):
    """Gaussian fit with tied bands: every pigment is its reference spectrum written as a few Gaussians
    (``reference.gauss_template``), and only three numbers per pigment are fitted: an amplitude, a
    common shift of all its bands and a common width factor. The components therefore keep the shape
    of the pigment (as the reference spectra do) but may move and broaden a little, which the fixed
    reference spectra of the NNLS fit cannot.

    For a mass-specific library the template heights are per ug/mL, so concentration = amplitude x
    width factor (broadening preserves the integrated absorption, as in the in vivo transform).

    A weak prior keeps each shift near 0 nm (SD ``prior_shift``) and each width factor near 1 (SD
    ``prior_width``), weighted by the noise of the unshifted fit: it costs as much as one data point off
    by one residual SD, so it only decides where the data cannot (e.g. the overlapping PC/APC pair)."""
    name = "gaussian"
    prior_shift, prior_width = 2.0, 0.05

    def __init__(self, library=None, pigments=None, baseline="power_law", max_shift=5.0, width_range=(0.8, 1.25),
                 include_pe="auto", select_model=True, criterion="bic", max_nfev=400):
        if baseline not in ("none", "offset", "power_law"):
            raise ValueError("baseline must be 'none', 'offset' or 'power_law'")
        from .reference import gauss_template
        self.lib = library or default_library()
        self.pigments = [p for p in (pigments or default_model_pigments(self.lib.pigments())) if p in self.lib.pigments()]
        self.baseline, self.max_shift = baseline, float(max_shift)
        self.width_range = (float(width_range[0]), float(width_range[1]))
        self.include_pe, self.select_model, self.criterion = include_pe, select_model, criterion
        self.max_nfev = max_nfev
        self.templates = {p: gauss_template(self.lib, p)["bands"] for p in self.pigments}

    def _candidates(self):
        base = [p for p in self.pigments if not (p == "PE" and self.include_pe is False)]
        if "PE" in base and self.include_pe == "auto":
            return [[p for p in base if p != "PE"], base] if self.select_model else [[p for p in base if p != "PE"]]
        return [base]

    def _comp(self, wl, pig, a, d, w):
        y = np.zeros_like(wl)
        for b in self.templates[pig]:
            y += gaussian(wl, a * b["height"], b["centre"] + d, w * b["fwhm"] / K_FWHM)
        return y

    def _base_curve(self, wl, base):
        if self.baseline == "offset":
            return baseline_curve(wl, {"offset": base[0]})
        if self.baseline == "power_law":
            return baseline_curve(wl, {"a500": base[0], "b": base[1]})
        return np.zeros_like(wl)

    def _start(self, wl, y, pigs):
        """Linear start: non-negative amplitudes (and baseline) with unshifted, unbroadened shapes."""
        A = np.column_stack([self._comp(wl, p, 1.0, 0.0, 1.0) for p in pigs])
        opts = ([(b, (wl / REF_WL) ** (-b)) for b in np.arange(B_RANGE[0], B_RANGE[1] + 1e-9, 0.25)]
                if self.baseline == "power_law" else [(None, np.ones_like(wl))] if self.baseline == "offset"
                else [(None, None)])
        best = None
        for b, col in opts:
            M = A if col is None else np.column_stack([A, col])
            w, rn = nnls(M, y)
            if best is None or rn < best[0]:
                base = [] if col is None else ([w[-1]] if b is None else [w[-1], b])
                best = (rn, w[:len(pigs)], base)
        return best[1], np.asarray(best[2], float), best[0] / math.sqrt(max(y.size, 1))

    def _fit(self, wl, y, pigs, start=None):
        n = len(pigs)
        a_lin, b_lin, rms = self._start(wl, y, pigs)
        if start is None:
            a0, b0, d0, w0 = a_lin, b_lin, np.zeros(n), np.ones(n)
        else:
            a0, d0, w0, b0 = start
        ymax = max(float(np.max(np.abs(y))), 1e-3)
        pw = max(rms, 1e-9) * np.r_[np.full(n, 1.0 / self.prior_shift), np.full(n, 1.0 / self.prior_width)]
        lock = 1e-6
        sh = max(self.max_shift, lock)
        wlo, whi = min(self.width_range[0], 1 - lock), max(self.width_range[1], 1 + lock)
        lb = np.r_[np.zeros(n), np.full(n, -sh), np.full(n, wlo)]
        ub = np.r_[np.full(n, np.inf), np.full(n, sh), np.full(n, whi)]
        nb = {"none": 0, "offset": 1, "power_law": 2}[self.baseline]
        if self.baseline == "offset":
            lb, ub = np.r_[lb, -ymax], np.r_[ub, ymax]
        elif self.baseline == "power_law":
            lb, ub = np.r_[lb, 0.0, B_RANGE[0]], np.r_[ub, 5 * ymax + 0.5, B_RANGE[1]]
        x0 = np.clip(np.r_[a0, d0, w0, b0], lb + 1e-9, np.where(np.isfinite(ub), ub - 1e-9, np.inf))
        # all template bands at once: owner pigment index, height, centre, width (vectorised model + Jacobian)
        idx = np.concatenate([np.full(len(self.templates[p]), i) for i, p in enumerate(pigs)])
        h = np.concatenate([[b["height"] for b in self.templates[p]] for p in pigs])
        c = np.concatenate([[b["centre"] for b in self.templates[p]] for p in pigs])
        s0 = np.concatenate([[b["fwhm"] for b in self.templates[p]] for p in pigs]) / K_FWHM
        owner = np.zeros((idx.size, n))
        owner[np.arange(idx.size), idx] = 1.0
        x_ = wl[None, :]

        def bands(x):
            a, d, w = x[:n][idx], x[n:2 * n][idx], x[2 * n:3 * n][idx]
            s = w * s0
            u = x_ - (c + d)[:, None]
            E = h[:, None] * np.exp(-u ** 2 / (2 * s[:, None] ** 2))      # band shape at amplitude 1
            return a, w, s, u, E

        def model(x):
            a, _, _, _, E = bands(x)
            return (a[:, None] * E).sum(0) + self._base_curve(wl, x[3 * n:])

        def jac(x):
            a, w, s, u, E = bands(x)
            G = a[:, None] * E
            J = np.empty((wl.size, 3 * n + nb))
            J[:, :n] = E.T @ owner
            J[:, n:2 * n] = (G * u / s[:, None] ** 2).T @ owner
            J[:, 2 * n:3 * n] = (G * u ** 2 / (s[:, None] ** 2 * w[:, None])).T @ owner
            if self.baseline == "offset":
                J[:, 3 * n] = 1.0
            elif self.baseline == "power_law":
                q = (wl / REF_WL) ** (-x[3 * n + 1])
                J[:, 3 * n] = q
                J[:, 3 * n + 1] = -x[3 * n] * q * np.log(wl / REF_WL)
            P = np.zeros((2 * n, 3 * n + nb))
            P[np.arange(2 * n), n + np.arange(2 * n)] = pw
            return np.vstack([J, P])

        def resid(x):
            return np.r_[model(x) - y, pw * (x[n:3 * n] - np.r_[np.zeros(n), np.ones(n)])]

        r = least_squares(resid, x0, jac=jac, bounds=(lb, ub), x_scale="jac", max_nfev=self.max_nfev)
        x = r.x
        return {"a": x[:n], "d": x[n:2 * n], "w": x[2 * n:3 * n], "base": x[3 * n:], "fitted": model(x),
                "lb": lb, "ub": ub}

    def _assemble(self, wl, y, pigs, f, selection=None):
        n = len(pigs)
        mass = self.lib.mass_specific
        comps, bands, warns, conc, areas = {}, [], [], {}, {}
        for i, p in enumerate(pigs):
            a, d, w = float(f["a"][i]), float(f["d"][i]), float(f["w"][i])
            comps[p] = self._comp(wl, p, a, d, w)
            full = sum(gaussian_area(a * b["height"], w * b["fwhm"] / K_FWHM) for b in self.templates[p])
            conc[p] = a * w if mass else full
            areas[p] = trapz(comps[p], wl)
            for b in self.templates[p]:
                bands.append({"name": f"{p}_{int(round(b['centre'] + d))}", "pigment": p,
                              "centre": b["centre"] + d, "fwhm": w * b["fwhm"], "height": a * b["height"],
                              "area": float(gaussian_area(a * b["height"], w * b["fwhm"] / K_FWHM))})
            for what, v, j in (("shift", d, n + i), ("width factor", w, 2 * n + i)):
                if f["ub"][j] - f["lb"][j] > 1e-3 and min(abs(v - f["lb"][j]), abs(v - f["ub"][j])) < 1e-3:
                    warns.append({"code": "BOUND_HIT", "message": f"{p}: {what} at its limit ({v:.2f})"})
        for p in PIGMENTS:
            conc.setdefault(p, 0.0); areas.setdefault(p, 0.0)
        basis = conc
        tot = sum(basis.values()) or float("nan")
        pig = {p: {"area": areas[p], "share": basis[p] / tot, **({"conc": conc[p]} if mass else {})} for p in PIGMENTS}
        bp = {}
        if self.baseline == "offset":
            bp = {"offset": float(f["base"][0])}
        elif self.baseline == "power_law":
            bp = {"a500": float(f["base"][0]), "b": float(f["base"][1])}
        k = 3 * n + len(f["base"])
        tot_b = sum(b["area"] for b in bands) or float("nan")
        for b in bands:
            b["share"] = b["area"] / tot_b
        return {"method": "gaussian", "wavelength": wl, "observed": y, "fitted": f["fitted"],
                "residual": y - f["fitted"], "baseline": self._base_curve(wl, f["base"]), "baseline_params": bp,
                "components": comps, "bands": sorted(bands, key=lambda b: b["centre"]), "pigments": pig,
                "ratios": pigment_ratios(basis), "ratio_basis": "mass" if mass else "area",
                "fit": fit_stats(y, f["fitted"], k),
                "shape_params": {p: {"amplitude": float(f["a"][i]), "shift": float(f["d"][i]),
                                     "width": float(f["w"][i])} for i, p in enumerate(pigs)},
                "model": {"pigments": list(pigs), "band_mode": "shapes", "baseline": self.baseline,
                          "library_version": self.lib.version, "library_units": self.lib.units},
                "model_selection": selection or [], "warnings": warns}

    def fit(self, wl, y):
        wl, y = np.asarray(wl, float), np.asarray(y, float)
        trials = []
        for pigs in self._candidates():
            f = self._fit(wl, y, pigs)
            trials.append((pigs, f, fit_stats(y, f["fitted"], 3 * len(pigs) + len(f["base"]))))
        best = min(range(len(trials)), key=lambda i: trials[i][2][self.criterion])
        sel = [{"model": "+".join(t[0]), "n_bands": len(t[0]), "aic": t[2]["aic"], "bic": t[2]["bic"],
                "rss": t[2]["rss"], "selected": i == best} for i, t in enumerate(trials)]
        return self._assemble(wl, y, trials[best][0], trials[best][1], sel)

    def refit(self, wl, y, ref):
        wl, y = np.asarray(wl, float), np.asarray(y, float)
        pigs = ref["model"]["pigments"]
        sp = ref["shape_params"]
        base = [] if self.baseline == "none" else list(ref["baseline_params"].values())
        start = (np.array([sp[p]["amplitude"] for p in pigs]), np.array([sp[p]["shift"] for p in pigs]),
                 np.array([sp[p]["width"] for p in pigs]), np.array(base, float))
        return self._assemble(wl, y, pigs, self._fit(wl, y, pigs, start))

    def manual(self, wl, y, params: dict) -> dict:
        """params: {"shapes": {pigment: {amplitude, shift, width}}, "baseline": {...}}."""
        wl, y = np.asarray(wl, float), np.asarray(y, float)
        shapes = params.get("shapes") or {}
        pigs = [p for p in self.pigments if p in shapes and not (p == "PE" and self.include_pe is False)]
        if not pigs:
            raise ValueError("no pigment shapes given")
        a = np.array([max(float(shapes[p].get("amplitude", 0.0)), 0.0) for p in pigs])
        d = np.array([float(np.clip(float(shapes[p].get("shift", 0.0)), -MANUAL_LIMITS["shift"], MANUAL_LIMITS["shift"]))
                      for p in pigs])
        w = np.array([float(np.clip(float(shapes[p].get("width", 1.0)), *MANUAL_LIMITS["width"])) for p in pigs])
        col, bw, bexp = manual_baseline(self.baseline, wl, params.get("baseline"))
        base = [] if col is None else ([bw] if bexp is None else [bw, bexp])
        fitted = sum((self._comp(wl, p, a[i], d[i], w[i]) for i, p in enumerate(pigs)), np.zeros_like(wl))
        fitted = fitted + self._base_curve(wl, base)
        n, nb = len(pigs), len(base)
        f = {"a": a, "d": d, "w": w, "base": np.array(base, float), "fitted": fitted,
             "lb": np.full(3 * n + nb, -_INF), "ub": np.full(3 * n + nb, _INF)}
        return _mark_manual(self._assemble(wl, y, pigs, f))


def baseline_curve(wl, params: dict) -> np.ndarray:
    """Scattering baseline of a result (``baseline_params``) on any wavelength grid."""
    wl = np.asarray(wl, float)
    if "a500" in params:
        return params["a500"] * (wl / REF_WL) ** (-params["b"])
    if "offset" in params:
        return np.full_like(wl, params["offset"])
    return np.zeros_like(wl)


def evaluate_curves(result: dict, wl, library=None) -> dict:
    """The fitted model of ``result`` on another wavelength grid (e.g. to show a fit beyond its fit range):
    {'components': {name: array}, 'baseline': array, 'fitted': array}. Same component keys as the fit."""
    wl = np.asarray(wl, float)
    lib = library or default_library()
    if result["method"] == "nnls":
        # the NNLS weight of a pigment is its concentration (mass-specific library) or its area (unit-area)
        comps = {p: (v["conc"] if "conc" in v else v["area"]) * lib.render(wl, p)
                 for p, v in result["pigments"].items() if p in result["components"]}
        cfg = (result.get("model") or {}).get("package")
        if cfg and comps:   # cell-size correction: recomputed on this grid from the same amounts
            pigs = list(comps)
            A_ref = np.column_stack([lib.render(wl, p) for p in pigs])
            w = np.array([result["pigments"][p]["conc"] for p in pigs])
            f = _package.composition_factor(A_ref, w, pigs.index("Chl") if "Chl" in pigs else None, cfg)
            comps = {p: c * f for p, c in comps.items()}
    elif result.get("shape_params"):
        dec = ShapeGaussianDeconvolver(library=lib, pigments=list(result["shape_params"]))
        comps = {p: dec._comp(wl, p, v["amplitude"], v["shift"], v["width"]) for p, v in result["shape_params"].items()}
    else:
        comps = {b["name"]: gaussian(wl, b["height"], b["centre"], b["fwhm"] / K_FWHM) for b in result["bands"]}
    base = baseline_curve(wl, result.get("baseline_params") or {})
    return {"components": comps, "baseline": base, "fitted": base + sum(comps.values(), np.zeros_like(wl))}


METHODS = {"gaussian": GaussianDeconvolver, "nnls": NNLSDeconvolver}


def get_deconvolver(method="gaussian", **options) -> Deconvolver:
    """method 'gaussian' with band_mode='shapes' -> ShapeGaussianDeconvolver (tied pigment shapes);
    band_mode='free' (default) -> GaussianDeconvolver (independent bands)."""
    if method not in METHODS:
        raise ValueError(f"unknown method '{method}', choose from {sorted(METHODS)}")
    mode = options.pop("band_mode", "free")
    if method == "gaussian" and mode == "shapes":
        keep = ("library", "pigments", "baseline", "max_shift", "width_range", "include_pe", "select_model",
                "criterion", "max_nfev")
        return ShapeGaussianDeconvolver(**{k: v for k, v in options.items() if k in keep})
    for k in ("library", "pigments", "width_range") if method == "gaussian" else ("width_range",):
        options.pop(k, None)
    return METHODS[method](**options)


def deconvolve(wl, y, method="gaussian", uncertainty=None, **options) -> dict:
    """Fit one spectrum. uncertainty={'method': 'bootstrap'|'monte_carlo', 'n': 50, 'seed': 0}."""
    from .uncertainty import estimate_uncertainty
    dec = get_deconvolver(method, **options)
    wl, y = np.asarray(wl, float), np.asarray(y, float)
    res = dec.fit(wl, y)
    if uncertainty and uncertainty.get("n", 0) > 0:
        res["uncertainty"] = estimate_uncertainty(dec, wl, y, res, **uncertainty)
    return res
