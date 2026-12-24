# CyanoTools (cyano.tools)

Free, no-login web platform for cyanobacteria / microalgae / plant lab data analysis
(PAM fluorometry, spectroscopy, MIMS, microscopy image analysis, metabolic modelling,
statistics, calculators). Raw instrument files in → publication-ready `.xlsx`/plots out.
Deployed on PythonAnywhere at https://www.cyano.tools. Built at DoAB, CzechGlobe (CAS).

## Run / test
- **Dev server:** `python main.py` (reads `.env` via python-dotenv; `debug=True`, auto-reloads).
  Requires `SECRET_KEY` env var or startup raises. `FLASK_DEBUG` not needed — main.py sets debug.
- **Tests:** `pytest tests/` (full suite). **Scoped:** `pytest -m ojip tests/` (one tool),
  `pytest -m "smoke or infrastructure" tests/` (quick gate for non-tool edits).
  See `.claude/rules/testing.md` for the scope mapping — run only relevant tests per change.
- Stack: Flask 2.3+ / SQLAlchemy 2 / numpy / scipy / pandas / matplotlib / opencv-headless / cobra.
  Full pin list in `requirements.txt`.

## The one pattern that matters — every tool is an independent blueprint
Each analysis tool = a self-contained trio, wired together only in `website/__init__.py`:

    website/<tool>.py            # Blueprint: routes + all analysis logic
    website/templates/<tool>.html
    website/static/js_<tool>.js  # heavy client-side logic (Plotly plots, SheetJS export)

**To add a tool:** create the trio, `from .<tool> import <bp>` + `app.register_blueprint(<bp>, url_prefix='/')`
in `create_app()`, and add its GET path to `TRACKED_PATHS` if you want page-view logging.
Tools are otherwise decoupled — work on one without touching the others.
Page layout and clarity rules for tool pages (upload steps, device gallery, settings bar, help text,
css_main traps): `.claude/rules/tool_ui.md`.

## Shared infrastructure (in website/__init__.py unless noted)
- `shared.py` → the single `db` (SQLAlchemy) instance; `models.py` → `User`, `PageView`.
- **CSRF:** `flask_wtf.CSRFProtect` is global. `base.html` wraps `fetch` to add the
  `X-CSRFToken` header to every same-origin non-GET request, so JSON endpoints called from a
  page that extends `base.html` need no exemption (EEM, Sigma, PBR, Absorption rely on this).
  Use `@csrf.exempt` (import `csrf` from the package) only for endpoints called without that
  wrapper — otherwise those POSTs 400.
- **Rate limiting:** global `limiter` (200/min, 2000/hr). Import to override per-route.
- **Uploads:** `UPLOAD_FOLDER = website/static/uploads/`; a daemon thread deletes files >30 min old.
  `MAX_CONTENT_LENGTH = 100 MB` (large OJIP/light-curve batches). Validate any user filename with
  `safe_cache_key()` — never build a path from raw user input (path-traversal guard).
- **Security headers + CSP** are set in `set_security_headers()`. Adding a new CDN host (script/style/
  font/img/connect) REQUIRES editing that CSP string or the browser will block it.
- Prod cookie flags (`SECURE`) key off `app.debug`, so they relax automatically in local dev.

## Never do
- **Never persist user-uploaded scientific data** — "privacy by design" is a headline promise.
  Data is processed in-session; only anonymised `PageView` rows (salted-hashed IP) are stored.
- **Never** add an external host to any page without updating the CSP in `set_security_headers()`.
- **Never** send raw transients/images to an external LLM — only named scalar params (see ojip.md).
- **Never** add a pip/npm dependency without asking the developer first.
- **Never** modify or disable an existing test to make it pass.

## "Try with example data" pattern
Every analysis tool has a **"▶ Try with example data"** button that loads example files
directly into the tool and auto-triggers analysis (no manual download/re-upload).
A small ⬇ fallback download link sits next to it.

- **Pre-extracted static files:** `website/static/files/examples/<tool>/` — multi-file tools
  (OJIP, Slow Kin, EEM, Light Curves, Sigma, MIMS) store extracted example files here.
  Single-image tools (Cell Count, Cell Size, Pixel Profiles, Cell Morphology) serve from
  `website/static/images/`. Statistics serves from `website/static/files/`.
- **JS pattern:** Each tool's JS file has a `loadExampleData(btn)` (or tool-specific name)
  function that fetches files via `fetch()`, injects them using the `DataTransfer` API
  (`new DataTransfer(); dt.items.add(file); input.files = dt.files`), and triggers analysis.
- **Statistics special case:** Fetches `.xlsx`, parses with SheetJS (`XLSX.read()`),
  converts to TSV, injects into the paste textarea, then clicks "Load Data".
- **Multi-instrument tools** (OJIP, Slow Kin, MIMS) offer per-instrument buttons that also
  auto-set the fluorometer/model dropdown before triggering analysis.
- **Reference implementation:** PBR Analysis (`js_pbr_analysis.js`, `pbr_analysis.html`).

## Single source of truth
Never compute the same quantity in two independent code paths. When a value
(FM, FJ, areas, JIP parameters) needs to be computed, it must flow from ONE
function. The FJ/FI timing bug (Oct 2026) was caused by two code paths
computing FJ independently and diverging. Extract shared logic into named
functions; call them everywhere. Key examples:
- `_compute_jip_params()` — all 18 JIP-test parameters (VJ, VI, M0, Fv/Fm, etc.)
- `_validate_timing_signal()` — FJ/FI timing validation + fallback
- `_resolve_fp_timing()` — FP cascade detection

## Task playbooks
- **Bug fix:** reproduce with a failing test first, then fix.
- **Refactoring:** pin current outputs with a golden test first, then refactor.
- **New feature:** write smoke test alongside implementation.

## Per-tool notes (loaded on demand — read only when working that tool)
Most tools are small/self-evident; read `website/<tool>.py` directly. Docs exist only where
there's non-obvious domain logic worth not re-deriving:
- **OJIP / JIP-test** → `.claude/docs/ojip.md`
- **EEM / Fluorescence spectra** → `.claude/docs/ex_em_spectra_analysis.md`
- **Excel exports (all tools; standard, plan, status)** → `.claude/docs/export_format.md`
- **Absorption spectra / pigments (cyanospectra library, references, validation)** → `.claude/docs/absorption_spectra.md`

_(Grow this list reactively: when a session on some tool would clearly have gone faster with
notes, write `.claude/docs/<tool>.md` at the end of it. Likely future candidates: statistics.py,
fluorescence_annotation.py, metabolic_model.py, the MIMS pair.)_

## Testing principles
- **Docs alongside tests:** When writing tool-specific integration tests beyond basic smoke
  tests, first write (or update) `.claude/docs/<tool>.md` documenting the domain logic, valid
  output ranges, and edge cases. Tests without domain understanding are shallow; docs without
  tests are unverified. The two reinforce each other.
- **Test tiers:** (1) Smoke tests — upload fixture → status 200 + basic response shape.
  (2) Golden dataset regression — compare outputs against verified reference values with
  `np.testing.assert_allclose(atol=1e-6)`. (3) Domain assertions — values within physically
  meaningful ranges (e.g. 0 ≤ Fv/Fm ≤ 0.85, NPQ ≥ 0). (4) Infrastructure — CSRF, headers,
  `safe_cache_key()`, rate limiting.
- **Fixture files** live in `tests/fixtures/` (real instrument data). Example files for the
  "Try with example data" buttons are in `website/static/files/examples/<tool>/` and can
  double as test fixtures when no dedicated fixture exists.
