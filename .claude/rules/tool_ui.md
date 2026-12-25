---
paths:
  - "website/templates/*.html"
  - "website/static/js_*.js"
---
# Tool page UI rules (clarity checklist)

Source: the developer's review of the Absorption Spectra page (2026-12-23) and the audit that followed.
Reference implementations: `ex_em_spectra_analysis.html` (device gallery, settings bar) and
`absorption_spectra.html` (all rules below applied). Use this list for every new or reworked tool page.

## 1. Page skeleton (fixed order)
1. Banner (`#banner-content`, desktop + mobile image), as on the other tool pages.
2. Title `h2` with icon + one-line subtitle, then the **At a glance** alert: what goes in, what comes out,
   "processed in memory and never stored".
3. A short **science intro paragraph** (3–5 sentences): what the measurement shows and why it is useful.
4. Accordion, first item **How to use this tool** (numbered steps, one per tab), then *How the analysis
   works*, *Input format*, *References / validation / limitations*.
5. Upload card → results: summary alert → warning banners → **settings bar** → tabs.

## 2. Upload card: what the user must decide before the analysis
- **Step 1 = instrument / file format** as a `<select>` with a hint line, plus a **device gallery**
  (`gallery_6_img`, 150 px tiles, image links to the manufacturer's page). A device without a photo still
  gets a tile (placeholder box, "image coming"); generic formats get a tile too (`images/excel_icon.png`,
  paste). Clicking a tile selects the format. Unverified readers say so in the option text. Tiles have
  **no frame or border** (not on the tile, the image or the placeholder); the selected one is marked by a
  bold caption only.
- **Step 2 = files** (drop zone) or the paste box, depending on the format; not both at once.
- **Step 3 = what was measured / sample type** as a `<select>`, never a button row. If the type can be
  recognised from the data, default to **"Detect automatically (recommended)"** and say that it can be
  changed after the analysis.
- Then *Analyze*, **▶ Try with example data** and the small ⬇ link; describe the example data in one line
  (organism, conditions, naming, credit).
- Anything that runs longer than ~2 s shows a progress text next to the button (what is happening and how
  long it takes), and disables the controls that would start a second run.

## 3. Decisions that change the analysis go AFTER the first run, in the settings bar
- Pre-upload, ask only what is needed to read the file. The measurement type sits in a dark **settings
  bar** above the tabs (EEM `#eem-global-settings-bar` pattern: uppercase labels, segmented
  `ojip-seg-ctrl` for 2–3 options, `<select>` for more). Changing it **re-runs automatically**.
- **Fitting / deconvolution is its own tab and step** (EEM 77 K pattern), never part of the upload: upload
  only reads the data. The tab has a green *Batch* panel holding everything the fit depends on. It opens with
  the **organism choice** (the decision biologists make: typical organisms in italics + what is approximate;
  developer, 2026-12-25), then method, constraints `1× / 2× / 3× / 5× / free`, fit range, baseline, the band chips with
  centre input + μ/σ lock + remove + add/reset, and one **Fit all samples** button that turns into
  **Refit all samples**, with progress (`k / n`) while it runs. Changing a batch setting marks the results
  stale (note: "click Refit all") instead of refitting silently. A technical choice that follows from the organism (absorption:
  the reference spectra set) sits small in the panel it explains (the reference-spectra card header). Results: flagged-samples alert,
  collapsible *Fit details* table (R² badge, status, *Adjust*), a thumbnail per sample (click = inspect),
  and a detail card with an **Adjust this sample** band editor + *Refit this sample* ("adjusted" badge).
  Tabs that need the fit show an empty state with a link to the fitting tab.
- **Review flags follow fit quality only** (R² threshold, failed fit). A parameter at its constraint limit is
  shown as a separate neutral badge with one explanatory line; it must not mark every sample "to check".
- Advanced numeric settings (ranges, corrections) go in a **"Fit settings"** collapsible opened from the
  bar, with one *Apply and re-analyse* button.
- Defaults must give a correct analysis without touching anything. The default method is a scientific
  decision: ask the developer (absorption: fit with reference spectra, 2026-12-24; was Gaussian).
- Controls that do not apply to the current mode are hidden; tabs that do not apply are hidden too.

## 3b. Groups are never automatic
- Replicates are averaged only in groups the **user assigned** in a **Groups tab** (OJIP / RLC / 77 K
  pattern): checkbox table, *Sort A→Z / Z→A*, *Auto-detect groups* (a proposal the user clicks, with a
  line saying which naming rule it used), group name + *Assign selected*, per-row remove, *Clear all*,
  summary badges (`name (n = k)`).
- Without groups every sample is shown on its own; "Group means ± SD" controls are disabled with a tooltip
  pointing to the Groups tab. Exports summarise unassigned samples as group "Ungrouped".
- Every place a group appears (tables, legends) reads from the same explicit assignment.

## 4. Every control explains itself
- Label in plain words; the technical name in parentheses or a tooltip ("Reference-spectrum unmixing
  (NNLS)", not "NNLS"). No bare acronyms (NNLS, BIC, PBS) in labels without explanation somewhere visible.
- One `small.text-muted` sentence under each setting: what it does, and when to change it.
- Units in the input-group add-on (`450 to 750 nm`), not only in the label.
- **Same concept, same name in every mode.** If a correction exists in all modes but works differently
  (turbidity: A720 subtraction in extracts vs a fitted scattering curve in whole cells), show it under the
  same label in each mode and explain the difference. Never let it silently disappear in one mode.
- Table headers that are not self-evident get a `title` tooltip (+ `fa-question-circle-o`).
- Per-sample inputs get a **"Set for all samples"** row.
- QC findings: plain-language message first, the code small and secondary.

## 5. Check the user's choices against the data
- Where the data can contradict a choice (e.g. measurement type from band positions), warn in a banner
  above the bar with a **one-click fix** ("Analyse as Methanol extract"). Do not block.
- Confidence labels name their basis and the method they belong to (cross-validated vs in-sample).

## 5b. Plots
- Normalised curves (max = 1): y axis to at least **1.2** (`suggestedMax`), also in the PNG/SVG figure.
- Other y axes: a small headroom (`grace: '5%'`, bars 10 %) so the highest point or error bar never
  touches the frame; absorbance / concentration axes start at 0.
- X axis exactly on the data range (`min/max` = first/last wavelength), not rounded out to the next tick;
  charts of the same spectra (fit, residuals, reference) share that range.
- Residual axes symmetric about 0. Observed-vs-predicted scatter: same range on both axes (1:1 diagonal).
- **Colours as in OJIP / light curves:** every sample its own hue (`sampleColor`: hue = i/n · 320°,
  `hsl(h,70%,42%)`), groups the 7 fixed hues `[210,30,120,270,60,180,330]` (spread over 320° when more),
  replicates of a group = shades of its hue (`subGroupColor`, lightness 28–60 %). A **colour-scheme select**
  (Default / Colour-blind safe (Okabe-Ito) / Paired / Greyscale) applies to screen and figures and is saved
  in localStorage. Never grey by default; any curve without a style still gets a hue by its index.
- **Side legend** (`buildScrollLegend` pattern) for curve charts: scrollable list right of the chart, click a
  name = hide/show it together with its SD band / replicates, "all · none" links, hidden state kept across
  redraws. Not Chart.js's legend (it does not scale past ~12 entries).
- **Display mode** for curves with groups: *Individual / Group means ± SD / Means ± SD + replicates*
  (replicates thin and faint, toggled with their mean). Group options disabled until groups exist.
- `grace` pads both ends: pin `y.min = 0` when the data are non-negative.
- More than ~12 series: hide the legend and say so next to the chart ("hover a line to see its name").
- Display numerical zeros (|v| < 1e-9) as 0, not `4e-16`; exports keep the value.

## 5c. Figures, tables, methods (shared across tools)
- **Figure style & export** modal from a *Style* button next to every *Figure: PNG / SVG* group (OJIP
  `ojip_grp_pub` pattern): width (85 / 120 / 175 mm), aspect, DPI (150 / 300 / 600), font (sans / serif) and
  size, legend position, grid, line width, SD opacity; localStorage, *Reset to defaults*, "custom" badge.
  The settings must really drive the output (OJIP's DPI / width only resize the preview: do not copy that).
  Server-rendered figures: whitelist + clamp the style server-side; SVG with editable text.
- **Copy table** (TSV, "Copied!" for 1.5 s) above every results table; **Methods text** modal with *Copy*,
  generated by the same function as the Excel *Methods* sheet (single source).

## 6. CSS traps in css_main.css (check every new control)
- `.form-control { min-width:120px; font-size:16px; padding:.5rem }` breaks `-sm` controls and input
  groups. Override per page (`input.form-control-sm { min-width:0; … }`) and give input-group inputs a
  fixed width.
- `.input-group-prepend { width:80px }` pulls an input group apart. Reset it to `width:auto` in the group.
- Do not put Bootstrap `.d-flex` (it is `!important`) on an element you show/hide with `style.display`.
  Give the class its own `display:flex`, or hide with a class `{display:none !important}` (absorption:
  `.abs-hide`). Custom checkboxes (`custom-control-input`) are clicked via their `<label>` in e2e tests.
- Verify alignment in the browser (screenshot) and pin it in an e2e test (bounding boxes on one row).

## 7. Tests that come with the UI
- E2E per new control: default value, visibility per mode, the re-run it triggers, auto-detection, the
  one-click fix, alignment of grouped inputs, the "set for all" row, no automatic grouping, batch fit →
  refit all → adjust one, plot headroom (`chart.scales.y.max`). No console errors (`no_errors`).
- If a UI change makes an existing selector obsolete, update the helper that uses it and say so in the
  report. Never relax an assertion.
