# cyanospectra in CyanoTools: changes against the original

Upstream: github.com/teridan28/AI-agents, `cyanospectra.zip`, version 0.1.0 (T. Danišová).
Vendored on 2026-12-23 as `website/cyanospectra/`; version string `0.1.0+cyanotools.1`.
Joint DoAB project; no separate licence (the code is part of CyanoTools).

This copy is maintained independently of the original repository (developer decision
2026-12-23); the list below records what differs from the original import.

## Not copied
| File | Reason |
|---|---|
| `agent.py` | Sends the whole pasted table to an LLM. CyanoTools never sends raw data to an external LLM. |
| `classification.py` | sklearn models (PLS-DA, RF, CNN); out of scope. `interpret_ratios` moved to `interpretation.py`. |
| `examples/`, `tests/` | Tests ported to `tests/test_cyanospectra.py` (agent and classification tests left out, the rest unchanged). |

## Security
- `parse_table(source, allow_paths=False)`: a string is parsed as text, never opened as a file
  unless `allow_paths=True`. Upstream read any short string naming an existing path, which made
  `analyze({"spectra": "<path>"})` a file-read primitive in a web context. `pathlib.Path` still works.
- `parse_metadata(..., allow_paths=False)`: same rule; also accepts bytes.
- `ReferenceLibrary.from_json`: a `Path` is read, a string is always JSON text.

## Parsing
- `pick_sheet(raw, kind)` (2026-12-25): in a workbook with one sheet per measurement type, the sheet whose name
  contains a `SHEET_KEYWORDS` word for `kind`; otherwise the first sheet (upstream always read the first).
  `examples.py` (new) builds the page's example workbook in that layout from `data/calibration/`.
- One grid reader (`_from_grid`) for Excel and text: annotation rows above the header become
  per-column metadata; `"10x diluted"` sets `metadata[name]["dilution"]`.
- Empty columns (`EMPTY_COLUMN`, info) and partial columns covering < 50 % of the widest column
  (`PARTIAL_COLUMN`, warning) are dropped instead of failing the whole file. The findings travel in
  `spectra["source"]["findings"]` and `run_qc` reports them.
- Columns named `blank…` go to `spectra["blanks"]`.
- Shimadzu UVProbe-style text: preamble title used as the sample name for a single generic column
  (`Abs.`); comma delimiter detection ignores non-numeric preamble lines; quotes stripped.
- `merge_spectra(list)`: several files onto one grid (one Shimadzu file per sample).
- 2026-12-26: `uvprobe.py` (new) reads Shimadzu UVProbe native `.spc` files (OLE2 compound documents, pure Python,
  no olefile dependency); `parse_uvprobe_spc(bytes, name)`, `is_uvprobe_bytes`. `parse_table` checks for it
  before the `.xls` branch (same magic). Absorbance mode only. Checked against UVProbe's export (3 decimals).
- 2026-12-26: `_build` adds `RANGE_LIMITED` (warning) naming the spectrum that narrows the shared grid.
- 2026-12-26: every deconvolver has `manual(wl, y, params)`: evaluates given parameters (no optimisation) through
  the fit's own `_assemble`, result marked `manual=True`, BOUND_HIT dropped (`manual_baseline`, `_mark_manual`).
  `pipeline.analyze` reads `deconvolution.manual = {sample: {method: params}}` and uses `manual()` for those.
- 2026-12-26: `build_reference`: `agreement()` (statistics shared by `compare()` and the plots), `load_dataset()` also
  returns `extract_conc`, `calibration_points()` / `--points` writes the calibration-plot points
  (`reference_library_synechocystis.calibration_points.json`). `algae.cw2019b_points()` for the algae plot.
- Excel files are read with `header=None` so that the header row is detected, not assumed.

## Grouping
- `group_of(name, mode)`: `trailing` (upstream default, unchanged), `first_number`
  (`LL 1_2` → `LL _2`: names of the form condition, replicate, phase), `none`.
- `suggest_group_mode(names)`.
- `analyze(payload)` accepts `grouping: {"mode": ...}`; the result carries `groups`.

## QC
- `run_qc(..., high_absorbance=None)`: `HIGH_ABSORBANCE` warning between this limit and `saturation`
  (cell suspensions: 1.0; extracts do not use it).
- `extracts.phycobiliproteins(..., chl_correction="none")`: optional Chl a correction (Lauceri et al. 2018),
  `CHL_IN_EXTRACT` warning when A680/A615 > 0.2, `A680/A615` in the result; `analyze_extracts` lists per sample the
  settings that were `assumed`.
- `build_reference --loco`: leave-one-culture-out test with Fisher 95% CI, stored in the validation report.
- `run_qc(..., chl_peak_range=None)`: `PEAK_POSITION` warning when the Chl a red maximum lies
  outside the given range (wavelength shift or misaligned column). Off by default.
- Parse findings are included.

## Mass-specific references
- Records may carry `units: "mass_specific"` (absorbance per µg mL⁻¹ per cm, tabulated). They are
  rendered without area normalisation, so NNLS weights are concentrations (µg mL⁻¹, 1 cm). A
  library must not mix units (`ReferenceLibrary.units` raises).
- NNLS results then carry `pigments[p]["conc"]`, mass ratios and `ratio_basis: "mass"`.
- `GaussianDeconvolver(conc_per_area=...)`: converts band areas to concentrations with
  1/∫ε of the mass-specific references over the fit range (an estimate).
- Named built-in libraries: `get_library("parametric" | "synechocystis" | "green")`; `analyze` takes
  `library: <name>`. Default stays `parametric` (upstream behaviour).
- Pigments: `PIGMENTS` gained `Chlb` (Chl b; generic bands 470 + 650 nm). `PIGMENTATION` (pbs, pbs_pe, chl_car,
  green), `PIGMENTATION_RATIOS`, `default_model_pigments`, `nominal_bands(pigments=None)` (default without Chl b,
  so upstream results are unchanged). `derived`: ratios use total Chl (a + b; b = 0 in cyanobacteria) and add
  `Chl a/b` when Chl b is present.
- Records may carry `calibrated: False` (literature shape with the cyanobacterial transform): the PE record of
  the Synechocystis library and the whole green library (`build_reference --extend`).
- 2026-12-24, algal groups: `PIGMENTS` gained `Chlc`, `Chld`, `Chlf`, `Fuco` (fucoxanthin), `Perid` (peridinin)
  with generic bands (parametric library regenerated; earlier records unchanged). `pigments` now holds
  `COLORS`, `BAND_START`, `ON_REQUEST`, `PIGMENTATION_LIBRARIES` and pigmentations chld, chlf, red, crypto,
  diatom, hapto, dino, euglena, eustig. `default_model_pigments` keeps the cyanobacterial default. `derived`:
  "Chl" = all chlorophylls; new ratios PE/Chl, Chl c/Chl a, Chl d/Chl a, Chl f/Chl a, Fuco/Chl a, Perid/Chl a.
  New module `algae.py` builds the approximate libraries chromista, red, crypto, farred
  (`build_reference --algae`) and checks them against Clementson & Wojtasiewicz 2019 filter-pad spectra with
  HPLC (`--import-cw2019b MMC1 MMC2 MMC3`, `--validate-algae`). Records may carry `template_start`.
- 2026-12-25: the Synechocystis library is calibrated on 400–750 nm (was 450–750; `build_reference.FIT_RANGE`),
  version 2.0.0 (2.1.0 after `--extend`); the algal libraries were rebuilt from it.
- `reference.gauss_template(lib, pigment)`: a reference spectrum as a few Gaussians (deterministic, cached).
- `invivo.py`: in vitro spectra (PhotochemCAD Chl a; Thrane 2015 Gauss-peak carotenoids;
  PC and APC band models fixed by the Bennett & Bogorad cross-terms) and the in vivo transform
  (shift + broadening, integral preserved; Chl a Soret scale; C-PC blue shoulder).
- `build_reference.py`: calibration and cross-validated validation on the Izrael dataset; writes
  `data/reference_library_synechocystis.json` and `.validation.json`.
- `extracts.py`: Zavřel 2015 methanol and Bennett & Bogorad 1973 equations, culture conversion;
  the single source of every extract coefficient.

## Pipeline
- `METHOD_DISAGREEMENT` warning when NNLS and Gaussian ratios differ by > 20 %.
- `analyze(pigmentation=…)`: limits NNLS / Gaussian to the organism's pigments (PE explicitly on/off);
  results carry `pigmentation`, `pigments_model`.
- `deconvolution.ShapeGaussianDeconvolver` (`get_deconvolver("gaussian", band_mode="shapes", library=…)`):
  Gaussian pigment shapes, three parameters per pigment (amplitude, shift, width factor), weak prior towards
  the reference shape. `band_mode="free"` (default of the library API) is the original GaussianDeconvolver.
- `build_reference.evaluate_methods` scores nnls, gaussian (shapes) and gaussian_free.
- `interpret_ratios(..., basis)`: no verdict for mass ratios with the area-ratio default thresholds.

## Preprocessing and figures
- `preprocessing.derivative(sp, order, window)`: Savitzky-Golay derivative spectra (moved out of
  `viz.plot_derivative`, which now calls it); `preprocessing.difference(sp, reference)`.
- `viz`: pigment colours changed to the palette validated for colour-vision deficiency (Car #c98a00,
  APC #a0399b), the same values as the web page. New `plot_curves` (±SD bands, line styles),
  `plot_group_bars` (the caller supplies mean/SD, so figure and table agree) and `figure_bytes`
  (PNG 300 dpi / SVG). Top/right spines removed in the deconvolution figure. `plot_difference` uses
  `preprocessing.difference`.

## Lint
- ruff (repo pre-commit hook) removed unused imports and split `import a, b` lines; no behaviour change.
- 2026-12-27 `package.py` (new): package-effect efficiency Q*(a·d) for randomly oriented spheres (chord average,
  equals the closed form of Duysens 1956 / Morel & Bricaud 1981) and long cylinders (filaments), and
  `composition_factor()` — the cell-size correction f(λ) = Q*(a d, shape) / Q*(a d_ref, sphere) relative to the
  2 µm Synechocystis reference cells, with a(λ) from the fitted composition per µg Chl a × Chl a per cell volume
  (default 15 mg/mL, Zavrel et al. 2019 eLife). `NNLSDeconvolver(package={diameter_um, shape, chl_density_mg_ml})`
  fits A = f(λ)·Σ cᵢεᵢ + baseline by fixed-point iteration (f from the fitted amounts, refit; ≤200 iterations,
  tol 1e-6); `manual()` and `evaluate_curves()` use the same `composition_factor`. Result keys `package`
  (settings, factor_red, factor_440, factor_min, factor curve, iterations, converged) and `model.package`;
  warnings PACKAGE_STRONG (f < 0.5), PACKAGE_NO_CHL, PACKAGE_NOT_CONVERGED. `pipeline.analyze` skips
  METHOD_DISAGREEMENT when the correction is on (the Gaussian fit is not corrected) and adds an info finding
  METHOD_COMPARISON_SKIPPED. `_solve` split into `_solve` + `_solve_matrix`; behaviour without `package` unchanged.

- 2026-12-30 `uncertainty.fit_interval` (new): 95 % range per fitted value from a block residual bootstrap over power-law
  backgrounds, widened by `FIT_WIDEN` = 1.7 (coverage checked by simulation); `_fit_many` solves the NNLS fits in one
  batch. `qc.residual_misfit` (new): systematic residual at 600–700 nm, limit `RESIDUAL_LIMIT` = 0.055.
  `build_reference --intervals` writes the summary to the validation report. `analyze()` itself is unchanged.
  `fisher_ci` moved from `build_reference` to `uncertainty` (also used by the calibration on own extracts of the web page).

- 2026-12-30 `deconvolution.B_STEPS`: the exponent of the power-law background is searched to 0.01 (was steps of 0.25),
  equal to a full grid. All libraries rebuilt with it, same data and settings: *Synechocystis* and green 2.3.0 (2.2.0 before
  `--extend`), algal libraries 1.1.0.

## Data files (provenance)
| File | Source | Licence |
|---|---|---|
| `data/reference_library.json` | upstream parametric placeholders | upstream |
| `data/gps_thrane2015.json` | Thrane et al. 2015 PLoS ONE 10: e0137645, S3 | CC BY 4.0 |
| `data/chla_photochemcad.json` | PhotochemCAD 2 (Du et al. 1998; Dixon et al. 2005), Strain et al. 1963 extinction, via OMLC | freely available spectral database; cite the sources |
| `data/reference_library_synechocystis.json` | built by `build_reference.py` (+ PE via `--extend`) | CyanoTools |
| `data/reference_library_green.json` | built by `build_reference.py --extend` (Thrane 2015 Chl b, lutein, violaxanthin, neoxanthin) | CyanoTools; Thrane data CC BY 4.0 |
| `data/gps_thrane2015.json` (2026-12-24 additions) | Chl c1, Chl c2, fucoxanthin, peridinin, diadinoxanthin, alloxanthin from the same S1 File | CC BY 4.0 |
| `data/chld_chlf_photochemcad.json` | PhotochemCAD (Taniguchi & Lindsey 2021): NCHL024 Chl d and NCHL033 Chl f in methanol; ε from Li et al. 2012 | free download and further use; cite the sources |
| `data/reference_library_{chromista,red,crypto,farred}.json` | built by `algae.build_libraries()` (`build_reference --algae`) | CyanoTools; Thrane data CC BY 4.0 |
| `data/validation_cw2019b.json` | Clementson & Wojtasiewicz 2019, Data in Brief 25: 104020 (mmc1–3), resampled to 1 nm | CC BY 4.0 |
| `data/validation_cw2019b.report.json` | written by `algae.validate_cw2019b()` | CyanoTools |
