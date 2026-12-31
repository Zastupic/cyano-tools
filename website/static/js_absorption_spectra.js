/* Absorption Spectra & Pigments – client logic.
 * Server: /api/absorption_process (multipart), /api/absorption_analyze (JSON re-run),
 *         /api/absorption_spectra_view (Spectra tab), /api/absorption_figure (PNG/SVG),
 *         /api/absorption_validate (JSON). CSRF header added by the fetch wrapper in base.html.
 * Charts: Chart.js 4.4.7 (+ chartjs-chart-error-bars). Export: spec in the CyanoTools export
 * format (.claude/docs/export_format.md), built by the shared builder via CyanoExport (js_export_common.js).
 */
'use strict';
const ABS = (() => {
  // pigment order, labels, colours (domain convention) and band starts: single source cyanospectra.pigments (server payload)
  const PIGS = window.ABS_PIGMENTS || {
    order: ['Chl', 'Chlb', 'Car', 'PE', 'PC', 'APC'],
    labels: { Chl: 'Chl a', Chlb: 'Chl b', Car: 'Carotenoids', PC: 'Phycocyanin', APC: 'Allophycocyanin', PE: 'Phycoerythrin' },
    colors: { Chl: '#2e8b57', Chlb: '#7a9a01', Car: '#c98a00', PC: '#3b7dd8', APC: '#a0399b', PE: '#d6455d' },
    band_start: { Chl: 680, Chlb: 650, Car: 480, PC: 620, APC: 650, PE: 565 } };
  const COLORS = PIGS.colors;
  const PIG_ORDER = PIGS.order;
  const byPig = (a, b) => (PIG_ORDER.indexOf(a.split('_')[0]) - PIG_ORDER.indexOf(b.split('_')[0])) || a.localeCompare(b, undefined, { numeric: true });
  const LABELS = PIGS.labels;
  // categorical slots (fixed order, never cycled); more groups -> neutral lines
  const SERIES = ['#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17', '#6a4ce2', '#ec4647'];
  const NEUTRAL = '#8a94a0';
  // composite encoding for > 8 groups named "<condition> <phase>": hue = condition, dash/marker = phase
  const DASHES = [[], [6, 3], [2, 2], [8, 3, 2, 3]];
  const MARKERS = ['circle', 'triangle', 'rect', 'rectRot'];
  // ratios compared with extracts (Validate tab); the ratios shown per fit follow the pigmentation (res.ratio_keys)
  const RATIOS = ['Car/Chl', 'PC/Chl', 'APC/PC', 'PBS/Chl'];
  const PIGM = () => window.ABS_PIGMENTATION || { pbs: { pigments: ['Chl', 'Car', 'PC', 'APC'], ratios: RATIOS, libraries: ['synechocystis', 'parametric'] } };
  const LIB_LABEL = Object.fromEntries((window.ABS_LIBRARY_NAMES || [['synechocystis', '', 'Synechocystis PCC 6803'],
    ['green', '', 'green algae / plants (approximate)'], ['parametric', '', 'Generic bands']]).map(o => [o[0], o[2]]));
  const MODE_HINT = {
    auto: 'Recognised from the band positions (red chlorophyll maximum at 670–705 nm: whole cells; at 655–670 nm: '
      + 'extract in an organic solvent; maximum at 600–640 nm: PBS extract). The type and the solvent (methanol unless selected) can be changed after the analysis.',
    whole: 'Spectra of cell suspensions, ideally measured with an integrating sphere, about 400–750 nm. '
      + 'The spectra are split into pigment contributions.',
    pbs: 'Aqueous phycobiliprotein extracts: phycocyanin from A615 and allophycocyanin from A652, turbidity corrected at A720.',
  };
  const FORMAT_HINT = {
    table: 'Wavelength (nm) in the first column, one column per sample with its name in the header row. '
      + 'Excel, CSV or text; several files can be combined. See “Input format” above.',
    shimadzu: 'Spectrum files as saved by UVProbe (.spc), one file per sample, absorbance mode. Each sample is named after '
      + 'its file, so rename the files (e.g. “WT_1.spc”) before uploading. UVProbe text exports (.txt) are read too. '
      + 'Checked on UV-2600 and UV-2400PC files (UVProbe 2.42).',
    paste: 'Copy the block from your spreadsheet (wavelength column plus sample columns, including the header row) and paste it below.',
  };
  const TABLE_ACCEPT = '.xlsx,.xls,.xlsm,.csv,.txt,.tsv,.dat,.asc,.spc';
  const SHIMADZU_ACCEPT = '.spc,.txt';
  const MODE_LABEL = { whole: 'Whole cells', chl_car: 'Solvent extract (Chl, Car)', pbs: 'PBS extract (PC, APC)' };
  const METHOD_LABEL = { nnls: 'Reference spectra', gaussian: 'Gaussian bands' };
  // the Gaussian label names its band model (pigment shapes / free bands)
  function methodLabel(m, res) {
    if (m !== 'gaussian') return METHOD_LABEL[m] || m;
    const bm = ((res || {}).settings || {}).band_mode || (res || {}).band_mode;
    return bm === 'free' ? 'Gaussian bands (free)' : 'Gaussian pigment shapes';
  }
  const ND = 'n.d.';

  const st = {
    mode: 'whole', files: [], results: {}, spectra: {}, include: {}, groups: {}, sampleSettings: {},
    charts: {}, busy: false, view: {}, viewSeq: 0, stopReq: false, fitCtl: null, notFitted: new Set(), refPreview: null,
    bands: null, adjBands: {}, adjSet: {}, manual: {}, manPreview: null, manReq: null, fitSel: null, fitStale: false, gOrder: 1, hiddenSeries: {},
    figStyle: null, displayTouched: false, lastVal: null, calib: null, calibNew: null, gview: {}, gSeq: 0, gNorm: 'none',
  };
  // results of a fit are flagged for review below this R² (whole-cell fits are typically > 0.99)
  const R2_FLAG = 0.97;
  const FIT_QC = new Set(['FIT_FAILED', 'METHOD_DISAGREEMENT', 'RESIDUAL_PATTERN']);
  const clone = x => JSON.parse(JSON.stringify(x));
  const $ = id => document.getElementById(id);
  const esc = s => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const isNum = v => typeof v === 'number' && isFinite(v);
  // display only: |v| < 1e-9 is a numerical zero (e.g. an unused APC band, 4e-16) and is shown as 0; exports keep the value
  const fmt = (v, d = 3) => isNum(v) ? (Math.abs(v) < 1e-9 ? '0' : Math.abs(v) >= 1000 ? v.toFixed(0) : Number(v.toPrecision(d + 1)).toString()) : '—';

  // ──────────────────────────────────────────────────────────── statistics (sample SD, n−1)
  function groupStats(values) {
    const v = values.filter(isNum);
    const n = v.length;
    if (!n) return { n: 0, mean: NaN, sd: NaN, sem: NaN };
    const mean = v.reduce((a, b) => a + b, 0) / n;
    const sd = n > 1 ? Math.sqrt(v.reduce((a, b) => a + (b - mean) ** 2, 0) / (n - 1)) : NaN;      // one value has no SD
    return { n, mean, sd, sem: n > 1 ? sd / Math.sqrt(n) : NaN, cv: mean ? 100 * sd / mean : NaN };
  }

  // ──────────────────────────────────────────────────────────── settings
  // grouping: 'none' - the page never groups on its own; groups travel as metadata.group (Groups tab)
  function settings() {
    return {
      library: $('abs-library').value, method: $('abs-method').value, baseline: $('abs-baseline').value,
      pigmentation: $('abs-pigmentation').value, band_mode: $('abs-band-mode').value,
      range: [parseFloat($('abs-range-lo').value), parseFloat($('abs-range-hi').value)],
      grouping: 'none', blank: $('abs-blank').value || null, solvent: solvent(),
      turbidity: $('abs-turbidity').value, include_pe: $('abs-include-pe').checked,
      freedom: parseInt($('abs-freedom').value, 10), bands: st.bands,
      cell_shape: $('abs-cell-shape').value, cell_diameter: parseFloat($('abs-cell-diameter').value),
      chl_density: parseFloat($('abs-chl-density').value),
      geometry: geometry(), chl_correction: $('abs-include-pe').checked ? 'none' : $('abs-chl-corr').value,
    };
  }

  // solvent of the Chl a / carotenoid extracts: one setting, three menus (upload, settings bar, Validate tab)
  const SOLVENTS = window.ABS_SOLVENTS || {};
  const solvent = () => $('abs-solvent').value;
  const solventOf = res => SOLVENTS[((res || {}).settings || {}).solvent] || {};
  function setSolvent(v) {
    if (!SOLVENTS[v]) v = 'methanol';
    document.querySelectorAll('.abs-solvent').forEach(s => { s.value = v; });
    onUploadModeChange();
  }
  // the loaded extracts are recalculated at once, and so is a comparison with the whole cells
  async function solventChanged(v) {
    setSolvent(v);
    if (!st.spectra.chl_car) return;
    await rerun('chl_car');
    const used = ((st.results.chl_car || {}).settings || {}).solvent;
    if (used && used !== solvent()) { setSolvent(used); return; }       // request failed: the menus show what the results use
    if (st.lastVal && st.results.whole && st.results.whole.fitted) await runValidation();
  }

  // optical geometry of the whole-cell measurement: stated by the user, changes no number
  function geometry() { return $('abs-geometry').value; }
  const GEOMETRY = {
    unknown: { short: 'not stated', text: 'Integrating sphere: not stated. The validation applies to spectra measured with an integrating sphere.', method: 'The optical geometry (integrating sphere) was not stated.' },
    none: { short: 'no integrating sphere', warn: true,
      text: 'Measured without an integrating sphere: light scattered out of the beam by the cells is recorded as absorption. The fitted scattering background corrects this only in part, and the validation does not apply to these spectra.',
      method: 'The spectra were measured without an integrating sphere; light scattered by the cells was accounted for only by the fitted scattering background, and the validation against extracts does not apply.' },
    outside: { short: 'integrating sphere, cuvette in front of it',
      text: 'Cuvette in front of the integrating sphere: part of the scattered light does not reach the detector; this residual scattering is described by the fitted background.',
      method: 'The spectra were measured with the cuvette in front of an integrating sphere.' },
    inside: { short: 'integrating sphere, cuvette inside',
      text: 'Cuvette inside the integrating sphere: scattering losses are eliminated, but the absorbance is distorted, because absorption changes the distribution of the optical path lengths of the detected light.',
      method: 'The spectra were measured with the cuvette inside an integrating sphere.' },
  };

  // whole cells: dilution and path length per sample (entered, otherwise the dilution noted in the file, otherwise 1).
  // They scale the concentrations only; the fit and the ratios do not depend on them.
  function cellSettings(n) {
    const ss = (st.sampleSettings.whole || {})[n] || {};
    const meta = (((st.spectra.whole || {}).metadata || {})[n]) || {};
    return { dilution: ss.dilution ?? meta.dilution ?? 1, path_cm: ss.path_cm ?? 1,
      given: ss.dilution !== undefined || ss.path_cm !== undefined || !!meta.dilution };
  }
  // dilution and path length both known (entered, or the dilution noted in the file), none of them assumed
  function cellEntered(n) {
    const ss = (st.sampleSettings.whole || {})[n] || {};
    const meta = (((st.spectra.whole || {}).metadata || {})[n]) || {};
    return (ss.dilution !== undefined || !!meta.dilution) && ss.path_cm !== undefined;
  }
  function cellFactor(n) { const s = cellSettings(n); return s.dilution / s.path_cm; }
  // what the whole-cell concentrations refer to (units note, Methods text, Excel: one sentence)
  function cellBasis(res) {
    const ns = sampleNames(res); const k = ns.filter(n => cellSettings(n).given).length;
    if (!k) return 'the measured suspension (no dilution, path length 1 cm)';
    return 'the culture (fitted concentration × dilution / path length' + (k < ns.length ? `, entered for ${k} of ${ns.length} samples; no dilution and 1 cm assumed for the others)` : ')');
  }
  let cellTimer = null;
  function cellSettingsChanged() {           // "set for all samples" sends one event per sample: redraw once
    clearTimeout(cellTimer); st.calibNew = null;
    cellTimer = setTimeout(() => { const res = st.results.whole; if (!res || st.mode !== 'whole') return;
      renderParamSelect('whole'); renderOwnCalibration(); if (res.fitted) { renderPigments('whole'); renderGroupResults('whole'); } }, 0);
  }

  // Chl a correction of buffer extracts is not defined together with PE
  function syncChlCorr() { $('abs-chl-corr').disabled = $('abs-include-pe').checked; }

  // cell-size (package effect) correction: the numbers apply only when a shape is chosen
  function syncCellInputs() {
    const off = $('abs-cell-shape').value === 'none';
    $('abs-cell-diameter').disabled = off; $('abs-chl-density').disabled = off;
  }
  const SHAPE_WORD = { sphere: 'cells', cylinder: 'filaments' };
  // one sentence for the summary line and the Methods text: what was corrected and by how much
  function packageText(res, long) {
    const s = (res || {}).settings || {};
    if (!s.cell_shape || s.cell_shape === 'none') return '';
    const f = Object.values(res.samples || {}).map(by => ((by.nnls || {}).package || {}).factor_red).filter(v => v != null);
    if (!f.length) return '';
    const lo = Math.min(...f), hi = Math.max(...f);
    const rng = lo.toFixed(2) === hi.toFixed(2) ? lo.toFixed(2) : `${lo.toFixed(2)}–${hi.toFixed(2)}`;
    if (!long) return ` · cell-size correction: ${s.cell_diameter} µm ${SHAPE_WORD[s.cell_shape]} (Chl a red peak ×${rng})`;
    return `The reference spectra were corrected for the package effect of ${s.cell_diameter} µm ${s.cell_shape === 'cylinder' ? 'filaments (randomly oriented long cylinders)' : 'cells (spheres)'} relative to the 2 µm Synechocystis cells they were derived from, with the absorption efficiency of Duysens (1956) and Morel & Bricaud (1981) averaged over all paths through the cell and a Chl a content of ${s.chl_density} mg per mL of cell volume (Synechocystis: 13–18 mg mL⁻¹, Zavřel et al. 2019, doi:10.7554/eLife.42508); the correction multiplied the absorption at the Chl a red peak by ${rng}.`;
  }

  // measurement type chosen for the next upload (step 3); 'auto' = detected by the server
  function uploadMode() { return $('abs-mode-select').value; }
  function onUploadModeChange() {
    const m = uploadMode();
    const e = SOLVENTS[solvent()] || { formulas: [], note: '' };
    $('abs-solvent-up-wrap').style.display = m === 'chl_car' ? '' : 'none';
    $('abs-mode-hint').textContent = m === 'chl_car' ? `${e.formulas.join('; ')} (µg mL⁻¹). ${e.note}` : MODE_HINT[m];   // each example button has its own download link
  }
  function setFormat(fmt) {
    $('abs-format').value = fmt;
    $('abs-format-hint').textContent = FORMAT_HINT[fmt];
    $('abs-files-step').style.display = fmt === 'paste' ? 'none' : '';
    $('abs-paste-step').style.display = fmt === 'paste' ? '' : 'none';
    $('abs-files-label').innerHTML = '<span class="badge badge-primary mr-1">2</span> ' +
      (fmt === 'shimadzu' ? 'Select the .spc files (one per sample)' : 'Select files (.xlsx, .xls, .csv, .txt)');
    $('abs-files').accept = fmt === 'shimadzu' ? SHIMADZU_ACCEPT : TABLE_ACCEPT;
    document.querySelectorAll('.abs-tile').forEach(t => t.classList.toggle('selected', t.dataset.format === fmt));
    updateAnalyzeBtn();
  }

  // two methods; the other one is always computed too (cross-check). 'both' (removed 2026-12-25: it ran the same
  // as 'nnls') may still come from saved settings
  function setMethod(m) {
    if (m !== 'nnls' && m !== 'gaussian') m = 'nnls';
    $('abs-method').value = m;
    document.querySelectorAll('#abs-method-btns .btn').forEach(b => {
      const on = b.dataset.method === m;
      b.classList.toggle('btn-primary', on); b.classList.toggle('btn-outline-primary', !on);
      b.setAttribute('aria-pressed', on);
    });
    syncGaussOnly();
  }

  // pigments in the organism (77 K tool pattern): limits the fit's pigments and the libraries offered
  function setPigmentation(p) {
    const def = PIGM()[p]; if (!def) return;
    $('abs-pigmentation').value = p;
    // typical organisms (*genus* in italics) and what is approximate for this group
    $('abs-pigm-hint').innerHTML = (def.examples ? '<span class="text-muted">Typical organisms:</span> ' +
      esc(def.examples).replace(/\*([^*]+)\*/g, '<em>$1</em>') : '') +
      (def.note ? ` <span class="badge badge-warning text-dark font-weight-normal ml-1" title="Not calibrated on cells of this group: amounts are indicative">${esc(def.note)}</span>`
        : ' <span class="badge badge-success font-weight-normal ml-1" title="Reference spectra calibrated on whole cells and extracts of Synechocystis sp. PCC 6803">calibrated spectra</span>');
    renderPigmCheck(def);
    const lib = $('abs-library');
    Array.from(lib.options).forEach(o => { o.disabled = !def.libraries.includes(o.value); });
    if (!def.libraries.includes(lib.value)) lib.value = def.libraries[0];
    syncBandPigments();
  }
  // agreement with HPLC on cultures of this group (Clementson & Wojtasiewicz 2019), shown next to the pigmentation
  function renderPigmCheck(def) {
    const box = $('abs-pigm-check'); if (!box) return;
    const chk = (def.check || []).filter(c => !c.quantity.startsWith('Chl a ('));
    if (!chk.length) { box.innerHTML = ''; return; }
    const word = { ok: 'agrees', poor: 'not reliable', few: 'too few cultures' };
    const cls = { ok: 'text-success', poor: 'text-danger', few: 'text-muted' };
    const n = Math.max(...(def.check || []).map(c => c.n));
    if (chk.every(c => c.status === 'few')) {
      box.innerHTML = `<span class="text-muted">Not checked: only ${n} culture${n > 1 ? 's' : ''} of this group in the test dataset (${cite('clementson2019')}).</span>`;
      return;
    }
    box.innerHTML = `<span class="text-muted" title="Fit with reference spectra (450–750 nm) of filter-pad spectra of cultures, compared with HPLC. Difference of the medians, whole-cell estimate against HPLC; r = Pearson correlation.">Checked on ${n} culture${n > 1 ? 's' : ''} (${cite('clementson2019')}):</span> ` +
      chk.map(c => `<span class="${cls[c.status]}" title="whole-cell estimate against HPLC ${pct(100 * (c.ratio - 1))}${c.r == null ? '' : ', r ' + fmt(c.r, 2)}, n ${c.n}">${esc(c.quantity)} ${word[c.status]}</span>`).join(' · ');
  }
  // the add-band pigment list follows the pigmentation
  function syncBandPigments() {
    const pigs = (PIGM()[$('abs-pigmentation').value] || {}).pigments || [];
    const sel = $('abs-band-pigment');
    Array.from(sel.options).forEach(o => { o.hidden = o.disabled = !pigs.includes(o.value); });
    if (sel.selectedOptions[0] && sel.selectedOptions[0].disabled) sel.value = pigs[0];
  }
  // reference spectra shown before / between fits: the library and pigmentation chosen now
  async function refreshReferencePreview() {
    const name = $('abs-library').value;
    try {
      const r = await fetch(`/api/absorption_reference?library=${encodeURIComponent(name)}`);
      const j = await r.json();
      if (j.status === 'ok') { st.refPreview = j.reference; renderReferencePanel(); }
    } catch (e) { /* the panel keeps the last reference */ }
  }

  // settings bar: loaded datasets first; an unloaded type re-analyses the current spectra as that type
  function fillModeBar(mode) {
    $('abs-mode-bar').innerHTML = Object.keys(MODE_LABEL).map(m => {
      const sp = st.spectra[m];
      const tail = sp ? ` (${Object.keys(sp.samples).length} samples)` : ' – analyse these spectra as';
      return `<option value="${m}">${esc(MODE_LABEL[m] + tail)}</option>`;
    }).join('');
    $('abs-mode-bar').value = mode;
  }

  async function reanalyseAs(mode) {
    const from = st.mode;
    if (!st.spectra[from] || from === mode) return;
    st.spectra[mode] = st.spectra[from]; st.include[mode] = st.include[from];
    st.groups[mode] = st.groups[from] || {}; st.sampleSettings[mode] = {};
    delete st.spectra[from]; delete st.results[from]; delete st.include[from]; delete st.groups[from]; delete st.sampleSettings[from];
    st.mode = mode;
    await rerun(mode);
    setMode(mode);
  }

  function renderMismatch(res) {
    const c = res.measurement_check || {};
    const box = $('abs-mismatch');
    if (!c.mismatch || !c.guess) { box.style.setProperty('display', 'none', 'important'); return; }
    $('abs-mismatch-text').innerHTML = `<i class="fa fa-exclamation-triangle mr-1"></i>These spectra look like <strong>${esc(MODE_LABEL[c.guess])}</strong> ` +
      `(${Math.round(100 * c.share)} % of samples, from the band positions), but were analysed as <strong>${esc(MODE_LABEL[st.mode])}</strong>.`;
    $('abs-mismatch-btn').textContent = `Analyse as ${MODE_LABEL[c.guess]}`;
    $('abs-mismatch-btn').dataset.mode = c.guess;
    box.style.setProperty('display', 'flex', 'important');
  }

  function setMode(mode) {
    st.mode = mode;
    fillModeBar(mode);
    document.querySelectorAll('.abs-extract-only').forEach(el => { el.style.display = mode === 'whole' ? 'none' : ''; });
    $('abs-pe-wrap').style.display = mode === 'pbs' ? '' : 'none';
    $('abs-solvent-wrap').style.display = mode === 'chl_car' ? '' : 'none';
    if (st.results[mode]) render(mode);
    else $('abs-results').style.display = Object.keys(st.results).length ? '' : 'none';
    if (Object.keys(st.results).length && !st.results[mode]) {
      $('abs-summary').className = 'alert alert-secondary mb-3 py-2';
      $('abs-summary').textContent = `No ${MODE_LABEL[mode]} data analysed yet. Results of other modes are kept for the Validate tab.`;
    }
  }

  // ──────────────────────────────────────────────────────────── upload
  function setFiles(list) {
    st.files = Array.from(list || []);
    // .spc files picked under another format: they are Shimadzu UVProbe files, show that format's help
    if (st.files.length && st.files.every(f => /\.spc$/i.test(f.name)) && $('abs-format').value !== 'shimadzu') setFormat('shimadzu');
    $('abs-file-label').textContent = st.files.length ? `${st.files.length} file(s): ${st.files.map(f => f.name).join(', ')}` : 'No files selected';
    updateAnalyzeBtn();
  }
  function updateAnalyzeBtn() {
    const paste = $('abs-format').value === 'paste';
    $('abs-analyze').disabled = st.busy || (paste ? !$('abs-paste').value.trim() : !st.files.length);
  }

  function showError(msg) { const e = $('abs-error'); e.textContent = msg || ''; e.style.display = msg ? '' : 'none'; }
  function busy(on, msg) {
    st.busy = on; $('abs-spinner').style.display = on ? '' : 'none';
    $('abs-busy-msg').textContent = on ? (msg || 'Analysing…') : '';
    ['abs-apply', 'abs-rerun', 'abs-mode-bar', 'abs-fit-all', 'abs-adj-refit', 'abs-val-run', 'abs-g-assign'].forEach(id => { if ($(id)) $(id).disabled = on; });
    document.querySelectorAll('#abs-method-btns .btn').forEach(b => { b.disabled = on; });
    document.querySelectorAll('.abs-solvent').forEach(s => { s.disabled = on; });
    updateAnalyzeBtn();
  }
  // whole-cell fits take ~0.2 s per spectrum (Gaussian band selection dominates)
  const FIT_MSG = 'Fitting the spectra… whole-cell deconvolution takes a few seconds (about 6 s for 30 spectra).';
  const LOAD_MSG = 'Reading the spectra…';

  async function postForm(mode, files, text) {
    const fd = new FormData();
    files.forEach(f => fd.append('files', f, f.name));
    if (text) fd.append('text', text);
    fd.append('mode', mode);
    fd.append('fit', 'false');
    fd.append('settings', JSON.stringify(settings()));
    const r = await fetch('/api/absorption_process', { method: 'POST', body: fd });
    const j = await r.json().catch(() => ({ error: r.status === 429 ? RATE_MSG : `Server error (${r.status})` }));
    if (!r.ok || j.status !== 'ok') throw new Error(j.error || `Server error (${r.status})`);
    return j;
  }

  async function analyze() {
    const paste = $('abs-format').value === 'paste';
    const m = uploadMode();
    showError(''); busy(true, LOAD_MSG);
    try {
      const res = await postForm(m, paste ? [] : st.files, paste ? $('abs-paste').value : '');
      acceptUpload(res);
    } catch (e) { showError(e.message); } finally { busy(false); }
  }

  // a fresh upload is stored under the type the server analysed it as (auto-detection included)
  function acceptUpload(res) {
    const mode = res.mode;
    st.mode = mode;
    accept(mode, res, true);
    setMode(mode);
  }

  function accept(mode, res, fresh) {
    st.results[mode] = res;
    if (res.spectra) st.spectra[mode] = res.spectra;
    calibrationDataChanged(mode, fresh);
    if (fresh) {
      st.include[mode] = new Set(Object.keys(st.spectra[mode].samples));
      st.groups[mode] = {};
      st.sampleSettings[mode] = {};
      if (mode === 'whole') { st.adjBands = {}; st.adjSet = {}; st.manual = {}; st.manPreview = null; st.fitSel = null; st.fitStale = false; }
    }
    if (mode === st.mode) { render(mode); fillModeBar(mode); }
    updateValidationStatus();
  }

  // spectra + include list as posted back to the server (group edits travel as metadata.group)
  function specBody(mode) {
    const sp = st.spectra[mode];
    const meta = JSON.parse(JSON.stringify(sp.metadata || {}));
    Object.entries(st.groups[mode] || {}).forEach(([n, g]) => { (meta[n] = meta[n] || {}).group = g; });
    return { mode, settings: settings(), include: Array.from(st.include[mode] || []), spectra: { ...sp, metadata: meta } };
  }

  const RATE_MSG = 'Too many requests in one minute (server limit): please wait a moment and try again.';
  async function postJSON(url, body, signal) {
    const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal });
    const j = await r.json().catch(() => ({ error: r.status === 429 ? RATE_MSG : `Server error (${r.status})` }));
    if (!r.ok || j.status !== 'ok') throw new Error(j.error || `Server error (${r.status})`);
    return j;
  }

  async function rerun(mode = st.mode) {
    if (!st.spectra[mode]) return;
    showError(''); busy(true, 'Analysing…');
    try {
      const j = await postJSON('/api/absorption_analyze', { ...specBody(mode), fit: false, sample_settings: st.sampleSettings[mode] || {} });
      if (mode === 'whole' && st.results.whole && st.results.whole.fitted) st.fitStale = true;
      accept(mode, j, false);
    } catch (e) { showError(e.message); } finally { busy(false); }
  }

  // the example workbook (one sheet per method; the server reads the sheet of the posted mode), as a File
  async function fetchExample() {
    const url = window.ABS_EXAMPLE_FILE;
    const resp = await fetch(url);
    if (!resp.ok) throw new Error('Could not load the example file.');
    const blob = await resp.blob();
    return [new File([blob], decodeURIComponent(url.split('/').pop()), { type: blob.type })];
  }

  // one example button per method: it sets step 3 ("What did you measure?") and loads that method's example file
  async function loadExampleData(btn) {
    if (btn) btn.disabled = true;
    const m = (btn && btn.dataset.example) || (uploadMode() === 'auto' ? 'whole' : uploadMode());
    if (uploadMode() !== m) { $('abs-mode-select').value = m; onUploadModeChange(); }
    if (m === 'chl_car') setSolvent('methanol');         // solvent of the example extracts
    showError(''); busy(true, LOAD_MSG);
    try {
      setFormat('table');
      const files = await fetchExample();
      const dt = new DataTransfer(); files.forEach(f => dt.items.add(f)); $('abs-files').files = dt.files;
      setFiles(dt.files);
      const res = await postForm(m, files, '');
      acceptUpload(res);
    } catch (e) { showError(e.message); } finally { busy(false); if (btn) btn.disabled = false; }
  }

  // ──────────────────────────────────────────────────────────── per-sample values
  function methodOf(res) { return res.default_method || (res.methods || ['nnls'])[0]; }
  function massBasis(res) { return res.ratio_basis === 'mass'; }

  const CELL_UNIT = 'µg mL⁻¹, uncalibrated estimate';
  // axis title of a parameter; the long unit of the whole-cell concentrations goes on a second line
  const axisLabel = p => !p.unit ? p.label : p.unit === CELL_UNIT ? `${p.label}\n(${p.unit})` : `${p.label} (${p.unit})`;
  function params(mode, res) {
    if (mode === 'whole') {
      const mass = massBasis(res);
      // pigments and ratios of the model that was fitted (pigmentation); older results: the cyanobacterial set
      const pigs = res.pigments_model || ['Chl', 'Car', 'PC', 'APC'];
      // ratios first: they do not depend on dilution, path length and the overall scale of the absorption coefficients
      const p = (res.ratio_keys || RATIOS).map(r => ({ key: `ratio:${r}`, label: r, unit: mass ? 'µg µg⁻¹' : 'area ratio' }));
      pigs.forEach(k => p.push({
        key: `${mass ? 'conc' : 'area'}:${k}`, label: mass ? `${LABELS[k] || k}` : `${LABELS[k] || k} area`,
        unit: mass ? CELL_UNIT : 'A·nm', color: COLORS[k],
      }));
      p.push({ key: 'fit:r2', label: 'R²', unit: '' });
      const cal = calibOf(res);
      if (!cal) return p;
      // calibrated values next to the original ones, only where the calibration brought them closer to the extracts
      return p.flatMap(x => {
        const [kind, k] = [x.key.slice(0, x.key.indexOf(':')), x.key.slice(x.key.indexOf(':') + 1)];
        const c = kind === 'conc' ? cal.pigments[k] : kind === 'ratio' ? cal.ratios[k] : null;
        return c && c.improves ? [x, { key: `${kind === 'conc' ? 'calconc' : 'calratio'}:${k}`, label: `${x.label}, calibrated`,
          unit: kind === 'conc' ? 'µg mL⁻¹ culture' : 'µg µg⁻¹', color: x.color }] : [x];
      });
    }
    if (mode === 'chl_car') return [
      { key: 'culture:Chl a', label: 'Chl a', unit: 'µg mL⁻¹ culture', color: COLORS.Chl },
      { key: 'culture:Car', label: 'Carotenoids', unit: 'µg mL⁻¹ culture', color: COLORS.Car },
      { key: 'val:Car/Chl', label: 'Car/Chl', unit: 'µg µg⁻¹' },
      { key: 'val:Chl a', label: 'Chl a (extract)', unit: 'µg mL⁻¹ extract', color: COLORS.Chl },
      { key: 'val:Car', label: 'Carotenoids (extract)', unit: 'µg mL⁻¹ extract', color: COLORS.Car },
    ].filter(p => solventOf(res).has_car !== false || !p.key.includes('Car'));       // 90% acetone: Chl a only
    const p = [
      { key: 'culture:PC', label: 'Phycocyanin', unit: 'µg mL⁻¹ culture', color: COLORS.PC },
      { key: 'culture:APC', label: 'Allophycocyanin', unit: 'µg mL⁻¹ culture', color: COLORS.APC },
      { key: 'culture:PBS', label: 'PC + APC', unit: 'µg mL⁻¹ culture' },
      { key: 'val:APC/PC', label: 'APC/PC', unit: 'µg µg⁻¹' },
      { key: 'val:PC', label: 'Phycocyanin (extract)', unit: 'µg mL⁻¹ extract', color: COLORS.PC },
      { key: 'val:APC', label: 'Allophycocyanin (extract)', unit: 'µg mL⁻¹ extract', color: COLORS.APC },
    ];
    if ((res.settings || {}).include_pe) p.splice(2, 0, { key: 'culture:PE', label: 'Phycoerythrin', unit: 'µg mL⁻¹ culture', color: COLORS.PE });
    return p;
  }

  function value(mode, res, name, key, method) {
    const s = res.samples[name];
    if (!s) return NaN;
    const [kind, k] = [key.slice(0, key.indexOf(':')), key.slice(key.indexOf(':') + 1)];
    if (mode === 'whole') {
      const r = s[method || methodOf(res)];
      if (!r) return NaN;
      if (kind === 'conc') { const c = (r.pigments[k] || {}).conc; return isNum(c) ? c * cellFactor(name) : c; }
      if (kind === 'area') return (r.pigments[k] || {}).area;
      if (kind === 'ratio') return r.ratios[k];
      if (kind === 'fit') return r.fit[k];
      if (kind.startsWith('cal')) return calibrated(res, name, kind, k, method || methodOf(res));
      return NaN;
    }
    if (kind === 'culture') return (s.culture || {})[k];
    return s[k];
  }

  // whole cells: 95% range of a fitted value (noise and choice of the scattering background), or null
  function fitRange(mode, res, name, key, method) {
    if (mode !== 'whole') return null;
    const iv = (((res.samples[name] || {})[method || methodOf(res)] || {}).interval || {})[key];
    if (!iv) return null;
    const f = key.startsWith('conc:') ? cellFactor(name) : 1;
    return iv.map(x => x * f);
  }
  const showRange = () => $('abs-show-range').checked;
  const rangeHTML = iv => (iv ? ` <span class="abs-ci">${fmt(iv[0], 2)}–${fmt(iv[1], 2)}</span>` : '');
  function hasRanges(res) { return sampleNames(res).some(n => ((res.samples[n] || {})[methodOf(res)] || {}).interval); }

  function sampleNames(res) { return Object.keys(res.samples); }
  // explicit groups only (Groups tab); '' = ungrouped. A plotting "unit" is a group, or an ungrouped sample.
  function groupOf(mode, res, n) { return (st.groups[mode] || {})[n] || ''; }
  function unitOf(mode, res, n) { return groupOf(mode, res, n) || n; }
  function hasGroups(mode) { return Object.values(st.groups[mode] || {}).some(Boolean); }
  function qcNote(res, n) {
    return (res.qc || []).filter(f => f.sample === n && f.severity !== 'info').map(f => f.code).join(', ');
  }

  // ──────────────────────────────────────────────────────────── render
  function render(mode) {
    const res = st.results[mode];
    $('abs-results').style.display = '';
    const n = sampleNames(res).length;
    const nErr = (res.qc || []).filter(f => f.severity === 'error').length;
    const nWarn = (res.qc || []).filter(f => f.severity === 'warning').length;
    $('abs-summary').className = `alert ${nErr ? 'alert-warning' : 'alert-success'} mb-3 py-2`;
    let lib = '';
    if (mode === 'whole') lib = ` · reference spectra: ${LIB_LABEL[res.library.name] || res.library.name} (${massBasis(res) ? 'µg mL⁻¹, mass ratios' : 'band areas, area ratios'}) · fit ${res.settings.range[0]}–${res.settings.range[1]} nm${packageText(res)}`;
    const c = res.measurement_check || {};
    const how = c.auto ? (c.guess ? ' (type detected automatically)' : ' (type could not be detected; analysed as whole cells, change it below if wrong)') : '';
    if (mode === 'chl_car' && res.equation_info) lib = ` · solvent: ${res.equation_info.solvent_label} (${res.equation_info.formulas.join('; ')})`;
    $('abs-summary').innerHTML = `<strong>${esc(MODE_LABEL[mode])}</strong>${esc(how)}: ${n} sample(s) analysed${esc(lib)}. ` +
      `QC: ${nErr} error(s), ${nWarn} warning(s).`;
    renderMismatch(res);
    document.querySelectorAll('.abs-whole-only').forEach(el => { el.style.display = mode === 'whole' ? '' : 'none'; });
    document.querySelectorAll('.abs-extract-only').forEach(el => { el.style.display = mode === 'whole' ? 'none' : ''; });
    fillBlankSelect(mode);
    renderRaw(mode); renderQC(res); renderSampleTable(mode); renderGroupsTab(mode);
    if (mode === 'whole') renderDeconvolution();
    renderParamSelect(mode); renderPigments(mode);
    $('abs-validation-note').textContent = '';
    delete st.view[mode]; destroy('view');
    fillReferenceSelect(mode);
    if (isActive('tab-spectra')) scheduleView(0);
    // a whole-cell-only tab left open while switching to an extract mode: fall back to Data & QC
    if (mode !== 'whole' && isActive('tab-fit') && window.jQuery) jQuery('a[href="#tab-data"]').tab('show');
  }

  function fillBlankSelect(mode) {
    const sp = st.spectra[mode]; const sel = $('abs-blank');
    const cur = (st.results[mode].settings || {}).blank || '';
    const blanks = Object.keys(sp.blanks || {});
    sel.innerHTML = '<option value="">Do not subtract</option>' + blanks.map(b => `<option>${esc(b)}</option>`).join('');
    sel.value = blanks.includes(cur) ? cur : '';
  }

  function destroy(id) { if (st.charts[id]) { st.charts[id].destroy(); delete st.charts[id]; } }

  function baseOptions(xTitle, yTitle) {
    return {
      responsive: true, maintainAspectRatio: false, animation: false, parsing: false, normalized: true,
      interaction: { mode: 'nearest', intersect: false, axis: 'x' },
      plugins: { legend: { labels: { boxWidth: 12, font: { size: 11 } } },
                 tooltip: { callbacks: { label: c => `${c.dataset.label}: ${fmt(c.parsed.y, 4)}` } } },
      scales: {
        x: { type: 'linear', title: { display: true, text: xTitle }, grid: { color: '#eef0f2' } },
        y: { title: { display: true, text: yTitle }, grid: { color: '#eef0f2' }, grace: '5%' },
      },
      elements: { point: { radius: 0, hitRadius: 6 }, line: { borderWidth: 1.5 } },
    };
  }

  // legend glyphs as short lines that keep each dataset's colour and dash (Chart.js takes point-style
  // legend items from the point element, which has no dash)
  // grey band + "not fitted" over wavelengths shown but outside the fit range (fits are drawn from 400 nm)
  function fitRangeShade(range, label = true) {
    return { id: 'absFitRange', beforeDatasetsDraw(chart) {
      if (!range) return;
      const { ctx, chartArea: a, scales: { x } } = chart;
      const x0 = Math.max(a.left, x.getPixelForValue(x.min)), x1 = Math.min(a.right, x.getPixelForValue(range[0]));
      if (!(x1 > x0 + 1)) return;
      ctx.save(); ctx.fillStyle = 'rgba(138,148,160,0.14)'; ctx.fillRect(x0, a.top, x1 - x0, a.bottom - a.top);
      if (label) { ctx.fillStyle = '#6c757d'; ctx.font = '11px sans-serif'; ctx.textAlign = 'center'; ctx.fillText('not fitted', (x0 + x1) / 2, a.top + 12); }
      ctx.restore();
    } };
  }

  // x axis exactly on the data (Chart.js otherwise rounds out to the next tick, e.g. 400-800)
  function xExtent(opt, wl) { if (wl && wl.length) { opt.scales.x.min = wl[0]; opt.scales.x.max = wl[wl.length - 1]; } }
  // normalised spectra: room above 1 so the maximum does not touch the frame (data above 1.2 still fits)
  function normalisedY(opt) { opt.scales.y.suggestedMax = 1.2; opt.scales.y.grace = 0; }

  // scrollable side legend (light-curve / 77 K buildScrollLegend): click = hide/show a sample with its SD band;
  // hidden samples stay hidden across redraws (st.hiddenSeries[canvasId])
  function scrollLegend(key, canvasId) {
    const chart = st.charts[key]; const el = $(canvasId + '-legend'); if (!chart || !el) return;
    const hidden = (st.hiddenSeries[canvasId] = st.hiddenSeries[canvasId] || new Set());
    const rows = []; let cur = null;
    chart.data.datasets.forEach((d, i) => {
      if (!d._band) { cur = { label: d.label, color: d.borderColor, idx: [i] }; rows.push(cur); } else if (cur && d.label !== 'zero') cur.idx.push(i);
    });
    const apply = r => r.idx.forEach(i => { chart.getDatasetMeta(i).hidden = hidden.has(r.label); });
    rows.forEach(apply); chart.update('none');
    el.innerHTML = `<div class="abs-ll-head"><a href="#" data-all="1">all</a> · <a href="#" data-all="0">none</a></div>`;
    rows.forEach(r => {
      const row = document.createElement('div');
      row.className = 'abs-ll-row' + (hidden.has(r.label) ? ' abs-ll-hidden' : ''); row.title = r.label + ' (click to hide / show)';
      row.innerHTML = `<span class="abs-ll-box" style="background:${r.color}"></span><span class="abs-ll-txt">${esc(r.label)}</span>`;
      row.addEventListener('click', () => {
        hidden.has(r.label) ? hidden.delete(r.label) : hidden.add(r.label);
        row.classList.toggle('abs-ll-hidden', hidden.has(r.label)); apply(r); chart.update('none');
      });
      el.appendChild(row);
    });
    el.querySelectorAll('[data-all]').forEach(a => a.addEventListener('click', e => {
      e.preventDefault(); const show = a.dataset.all === '1';
      rows.forEach(r => { show ? hidden.delete(r.label) : hidden.add(r.label); apply(r); });
      el.querySelectorAll('.abs-ll-row').forEach(x => x.classList.toggle('abs-ll-hidden', !show)); chart.update('none');
    }));
  }

  function lineLegend(opt) {
    const gen = Chart.defaults.plugins.legend.labels.generateLabels;
    Object.assign(opt.plugins.legend.labels, {
      usePointStyle: true, pointStyle: 'line', pointStyleWidth: 26,
      generateLabels: chart => gen(chart).map(it => {
        const d = chart.data.datasets[it.datasetIndex] || {};
        return { ...it, lineDash: d.borderDash || [], strokeStyle: d.borderColor, lineWidth: 2 };
      }),
    });
  }

  function renderRaw(mode) {
    const sp = st.spectra[mode]; const res = st.results[mode];
    const norm = $('abs-raw-norm').checked;
    const names = Object.keys(sp.samples);
    const ds = names.map(n => {
      const y = sp.samples[n]; const mx = Math.max(...y.filter(isNum));
      const sty = sampleStyle(mode, n);
      return {
        label: n, data: sp.wavelength.map((w, i) => ({ x: w, y: isNum(y[i]) ? (norm ? y[i] / mx : y[i]) : null })),
        borderColor: sty.color, backgroundColor: sty.color, borderDash: DASHES[sty.dash], borderWidth: st.figStyle.line_width,
        hidden: !(st.include[mode] || new Set(names)).has(n),
      };
    });
    destroy('raw');
    const opt = baseOptions('Wavelength (nm)', norm ? 'Absorbance (normalised)' : 'Absorbance');
    opt.plugins.legend.display = false;  // side legend (scrollLegend)
    $('abs-raw-note').textContent = `${names.length} spectra · click a name in the legend to hide / show it` +
      (hasGroups(mode) ? ' · samples of a group share its colour in lighter and darker shades' : '');
    lineLegend(opt); xExtent(opt, sp.wavelength);
    // grace pads both ends: keep the bottom at 0 unless a spectrum really goes below it
    if (Math.min(...ds.flatMap(d => d.data.map(p => p.y)).filter(isNum)) >= 0) opt.scales.y.min = 0;
    if (norm) normalisedY(opt);
    opt.interaction = { mode: 'nearest', intersect: false };
    opt.plugins.tooltip.callbacks.label = c => { const g = groupOf(mode, res, c.dataset.label);
      return `${c.dataset.label}${g ? ' (' + g + ')' : ''}: ${fmt(c.parsed.y, 4)} at ${c.parsed.x} nm`; };
    st.charts.raw = new Chart($('abs-raw-chart'), { type: 'line', data: { datasets: ds }, options: opt });
    scrollLegend('raw', 'abs-raw-chart');
  }

  function renderQC(res) {
    const qc = res.qc || [];
    if (!qc.length) { $('abs-qc').innerHTML = '<p class="text-muted">No findings.</p>'; return; }
    const icon = { error: 'fa-times-circle', warning: 'fa-exclamation-triangle', info: 'fa-info-circle' };
    $('abs-qc').innerHTML = '<ul class="list-unstyled mb-0">' + qc.map(f =>
      `<li class="qc-${esc(f.severity)} mb-1"><i class="fa ${icon[f.severity] || 'fa-info-circle'} mr-1" aria-hidden="true"></i>` +
      `<span class="sr-only">${esc(f.severity)}: </span>${esc(f.message)} <code class="small text-muted" title="Finding code (also in the QC sheet of the export)">${esc(f.code)}</code></li>`).join('') + '</ul>';
  }

  function renderSampleTable(mode) {
    const res = st.results[mode]; const sp = st.spectra[mode];
    const names = Object.keys(sp.samples);
    const inc = st.include[mode];
    const ext = mode !== 'whole';
    const SS = !ext ? { dilution: ['Dilution', 'How many times the cell suspension was diluted before measuring (1 = undiluted). Read from notes such as “10x diluted” above the column. Scales the concentrations; the ratios do not depend on it.'],
      path_cm: ['Path (cm)', 'Optical path length of the cuvette. Scales the concentrations; the ratios do not depend on it.'] } : { dilution: ['Dilution', 'How many times the extract was diluted before measuring (1 = undiluted). Read from notes such as “10x diluted” above the column.'],
      solvent_ml: ['Solvent (mL)', 'Volume of solvent or buffer the pellet was extracted into.'],
      culture_ml: ['Culture (mL)', 'Volume of culture that was harvested for the extraction.'],
      path_cm: ['Path (cm)', 'Optical path length of the cuvette.'] };
    let h = '<thead><tr><th title="Include in the analysis"><input type="checkbox" id="abs-inc-all" aria-label="Include all" checked></th>' +
      '<th>Sample</th><th title="File the spectrum was read from">File</th>' +
      '<th title="Set in the Groups tab">Group</th>';
    h += Object.values(SS).map(([l, t]) => `<th title="${esc(t)}">${esc(l)} <i class="fa fa-question-circle-o text-muted" aria-hidden="true"></i></th>`).join('');
    h += '<th title="Quality findings for this sample (details in the list above)">QC</th></tr>';
    h += '<tr class="table-light"><td></td><td colspan="3" class="small text-muted text-right">Set for all samples:</td>' +
      Object.keys(SS).map(k => `<td><input type="number" min="0" step="any" class="form-control form-control-sm abs-ss-all" data-k="${k}" style="width:5.5rem" placeholder="all" aria-label="${esc(SS[k][0])} for all samples"></td>`).join('') + '<td></td></tr>';
    h += '</thead><tbody>';
    names.forEach(n => {
      const s = (res.samples[n] || {}).settings || {};
      const ss = (st.sampleSettings[mode] || {})[n] || {};
      const v = k => ss[k] ?? s[k] ?? ((sp.metadata[n] || {})[k]) ?? 1;
      h += `<tr data-name="${esc(n)}"><td><input type="checkbox" class="abs-inc" ${inc.has(n) ? 'checked' : ''} aria-label="Include ${esc(n)}"></td>` +
        `<td>${esc(n)}</td><td class="text-muted"${(sp.metadata[n] || {}).annotation ? ` title="${esc(sp.metadata[n].annotation)}"` : ''}>${esc((sp.files || {})[n] || '')}</td>` +
        `<td>${groupOf(mode, res, n) ? `<span class="badge badge-info">${esc(groupOf(mode, res, n))}</span>` : '<span class="text-muted">—</span>'}</td>`;
      Object.keys(SS).forEach(k => {
        const given = ss[k] !== undefined || (k === 'dilution' && (sp.metadata[n] || {}).dilution);
        h += `<td><input type="number" min="0" step="any" class="form-control form-control-sm abs-ss${given ? '' : ' abs-assumed'}" data-k="${k}" style="width:5.5rem" value="${esc(v(k))}" aria-label="${k} of ${esc(n)}"${given ? '' : ' title="Assumed: not entered"'}></td>`;
      });
      h += `<td class="small">${esc(qcNote(res, n))}</td></tr>`;
    });
    $('abs-sample-table').innerHTML = h + '</tbody>';
    $('abs-sample-table').querySelectorAll('tr[data-name]').forEach(tr => {
      const n = tr.dataset.name;
      tr.querySelector('.abs-inc').addEventListener('change', e => { e.target.checked ? inc.add(n) : inc.delete(n); if (isActive('tab-spectra')) scheduleView(400); });
      tr.querySelectorAll('.abs-ss').forEach(inp => inp.addEventListener('change', e => {
        const x = parseFloat(e.target.value);
        if (!(isFinite(x) && x > 0)) return;
        ((st.sampleSettings[mode] = st.sampleSettings[mode] || {})[n] = st.sampleSettings[mode][n] || {})[inp.dataset.k] = x;
        inp.classList.remove('abs-assumed'); inp.removeAttribute('title');
        if (!ext) cellSettingsChanged();
      }));
    });
    $('abs-sample-table').querySelectorAll('.abs-ss-all').forEach(inp => inp.addEventListener('change', e => {
      const x = parseFloat(e.target.value);
      if (!(isFinite(x) && x > 0)) return;
      $('abs-sample-table').querySelectorAll(`tr[data-name] .abs-ss[data-k="${inp.dataset.k}"]`).forEach(cell => {
        cell.value = x; cell.dispatchEvent(new Event('change'));
      });
      e.target.value = '';
    }));
    $('abs-inc-all').addEventListener('change', e => {
      $('abs-sample-table').querySelectorAll('.abs-inc').forEach(cb => { cb.checked = e.target.checked; cb.dispatchEvent(new Event('change')); });
    });
  }

  // ──────────────────────────────────────────────────────────── deconvolution tab
  function renderFitControls(res) {
    const sel = $('abs-fit-sample'); const cur = sel.value;
    const names = sampleNames(res);
    sel.innerHTML = names.map(n => `<option>${esc(n)}</option>`).join('');
    sel.value = names.includes(cur) ? cur : names[0];
    const ms = $('abs-fit-method'); const mcur = ms.value;
    ms.innerHTML = res.methods.map(m => `<option value="${m}">${esc(methodLabel(m, res))}</option>`).join('');
    ms.value = res.methods.includes(mcur) ? mcur : methodOf(res);
    st.refPreview = null;  // after a fit the panel shows the spectra that fit used
    renderFit(); renderReferencePanel();
  }

  // opts.preview: redraw with the manual-slider preview, keep the sliders (they are being dragged)
  function renderFit(opts = {}) {
    const res = st.results.whole; if (!res) return;
    const n = $('abs-fit-sample').value; const m = $('abs-fit-method').value;
    const pv = st.manPreview && st.manPreview.n === n && st.manPreview.m === m ? st.manPreview.r : null;
    const r = pv || (res.samples[n] || {})[m];
    if (!opts.preview && (st.fitSel !== n || st.adjMethod !== m)) st.manPreview = null;
    st.fitSel = n; st.adjMethod = m;
    document.querySelectorAll('.abs-thumb').forEach(t => t.classList.toggle('active', t.dataset.name === n));
    if (!opts.preview) renderAdjust(n, m);
    destroy('fit'); destroy('resid');
    if (!r) { st.manHandles = []; $('abs-fit-stats').textContent = 'No fit for this sample.'; $('abs-fit-table').innerHTML = ''; return; }
    const wl = res.wavelength;
    const pts = y => wl.map((w, i) => ({ x: w, y: y[i] }));
    const base = r.baseline;
    const ds = [];
    // each pigment drawn on its own from the scattering baseline (not stacked), so every coloured shape is
    // the pigment's scaled reference spectrum; the areas overlap and add up to the dashed fit
    // (as in the thumbnails and the PNG/SVG figure)
    ds.push({ label: 'Measured', data: pts(r.observed), borderColor: '#1d1d1f', borderWidth: 2, order: 0 });
    ds.push({ label: 'Fit', data: pts(r.fitted), borderColor: '#1d1d1f', borderDash: [6, 3], borderWidth: 2, order: 1 });
    ds.push({ label: 'Scattering baseline', data: pts(base), borderColor: NEUTRAL, borderDash: [4, 3], borderWidth: 1.5, order: 2 });
    const BASE_IDX = 2;
    Object.entries(r.components).sort((a, b) => byPig(a[0], b[0])).forEach(([k, y]) => {
      const pig = k.split('_')[0]; const c = COLORS[pig] || NEUTRAL;
      ds.push({ label: `${LABELS[pig] || pig}${k.includes('_') ? ' ' + k.split('_')[1] + ' nm' : ''}`,
        data: pts(base.map((b, i) => b + y[i])), borderColor: c, borderWidth: 1.5, backgroundColor: c + '4d',
        fill: BASE_IDX, order: 3, _lower: base });
    });
    const opt = baseOptions('Wavelength (nm)', 'Absorbance');
    xExtent(opt, wl); opt.scales.y.beginAtZero = true;
    // while adjusting, the y range stays put: a handle stays under the pointer when the curves are redrawn
    if (st.manOn) {
      if (!opts.preview || !st.manYMax) st.manYMax = 1.25 * Math.max(1e-3, ...r.observed.filter(isNum), ...r.fitted.filter(isNum));
      opt.scales.y.max = +st.manYMax.toPrecision(3);
      opt.plugins.tooltip.enabled = !st.manDrag;
    }
    opt.plugins.tooltip.callbacks.label = c => {
      const d = c.dataset;
      if (d._lower) return `${d.label}: ${fmt(c.parsed.y - d._lower[c.dataIndex], 4)}`;
      return `${d.label}: ${fmt(c.parsed.y, 4)}`;
    };
    st.manHandles = st.manOn ? manHandles(r, m, res) : [];
    $('abs-fit-chart').classList.toggle('abs-man-on', !!st.manOn);
    st.charts.fit = new Chart($('abs-fit-chart'), { type: 'line', data: { datasets: ds }, options: opt, plugins: [fitRangeShade(res.fit_range), MAN_PLUGIN] });
    const ro = baseOptions('Wavelength (nm)', 'Residual');
    ro.plugins.legend.display = false; xExtent(ro, wl);
    const rmax = Math.max(1e-4, ...r.residual.filter(isNum).map(Math.abs)) * 1.15;  // symmetric about 0
    ro.scales.y.min = -rmax; ro.scales.y.max = rmax; ro.scales.y.grace = 0;
    st.charts.resid = new Chart($('abs-resid-chart'), { type: 'line', data: { datasets: [
      { label: 'Residual', data: pts(r.residual), borderColor: '#c0392b', borderWidth: 1.5 },
      { label: 'zero', data: [{ x: wl[0], y: 0 }, { x: wl[wl.length - 1], y: 0 }], borderColor: '#adb5bd', borderWidth: 1 }] }, options: ro, plugins: [fitRangeShade(res.fit_range, false)] });
    const f = r.fit;
    const bp = r.baseline_params;
    const fr = res.fit_range;
    $('abs-fit-stats').textContent = (pv ? 'PREVIEW (not applied) · ' : r.manual ? 'MANUAL values · ' : '') +
      (fr ? `fit ${fr[0]}–${fr[1]} nm · ` : '') + `R² ${fmt(f.r2, 5)} · RMSE ${fmt(f.rmse, 3)} · ${f.n_params} parameters` +
      (bp.a500 !== undefined ? ` · scattering a500 ${fmt(bp.a500, 3)}, b ${fmt(bp.b, 3)}` : '');
    const mass = r.ratio_basis === 'mass';
    const ivText = k => { const v = (r.interval || {})[k]; return v ? `${fmt(v[0], 2)}–${fmt(v[1], 2)}` : '—'; };
    let t = '<table class="table table-sm abs-table"><thead><tr><th>Pigment</th>' + (mass ? '<th title="Of the measured suspension, path length 1 cm">µg mL⁻¹ as measured<br><span class="font-weight-normal">uncalibrated estimate</span></th>' + (r.interval ? '<th>95% range</th>' : '') : '') +
      '<th>Area (A·nm)</th><th>Share</th></tr></thead><tbody>';
    Object.entries(r.pigments).sort((a, b) => byPig(a[0], b[0])).forEach(([p, v]) => {
      if (!(v.area > 0) && !(v.conc > 0)) return;
      t += `<tr><td><span class="abs-legend-dot" style="background:${COLORS[p]}"></span>${esc(LABELS[p] || p)}</td>` +
        (mass ? `<td>${fmt(v.conc)}</td>` + (r.interval ? `<td class="text-muted">${ivText(`conc:${p}`)}</td>` : '') : '') + `<td>${fmt(v.area)}</td><td>${fmt(100 * v.share, 2)} %</td></tr>`;
    });
    t += '</tbody></table><table class="table table-sm abs-table"><tbody>' +
      ((res.ratio_keys || Object.keys(r.ratios)).filter(k => k in r.ratios)).map(k => `<tr><td>${esc(k)} ${validBadge('whole', res, `ratio:${k}`)}</td><td>${fmt(r.ratios[k])}</td>${r.interval ? `<td class="text-muted">${ivText(`ratio:${k}`)}</td>` : ''}</tr>`).join('') + '</tbody></table>';
    if (r.shape_params) {
      t += '<table class="table table-sm abs-table"><thead><tr><th>Pigment shape</th><th title="Shift of all bands of the pigment relative to its reference spectrum">Shift (nm)</th>' +
        '<th title="Width of the bands relative to the reference spectrum (1 = as in the reference)">Width factor</th></tr></thead><tbody>' +
        Object.entries(r.shape_params).sort((a, b) => byPig(a[0], b[0])).map(([p, v]) => `<tr><td><span class="abs-legend-dot" style="background:${COLORS[p] || NEUTRAL}"></span>${esc(LABELS[p] || p)}</td><td>${fmt(v.shift, 2)}</td><td>${fmt(v.width, 3)}</td></tr>`).join('') + '</tbody></table>';
    } else if (r.bands && r.bands.length) {
      t += '<table class="table table-sm abs-table"><thead><tr><th>Band</th><th>Centre (nm)</th><th>FWHM (nm)</th><th>Area</th></tr></thead><tbody>' +
        r.bands.map(b => `<tr><td>${esc(b.name)}</td><td>${fmt(b.centre, 4)}</td><td>${fmt(b.fwhm, 3)}</td><td>${fmt(b.area)}</td></tr>`).join('') + '</tbody></table>';
    }
    if (r.warnings && r.warnings.length) t += '<div class="small qc-warning">' + r.warnings.map(w => esc(w.message)).join('<br>') + '</div>';
    $('abs-fit-table').innerHTML = t;
    $('abs-fit-shape-note').innerHTML = m === 'nnls'
      ? 'Each coloured area is the reference spectrum of one pigment (panel above), scaled to the fitted concentration and drawn from the scattering baseline. The areas overlap; their sum plus the baseline is the fit (dashed).'
      : r.shape_params ? 'Each coloured area is one pigment, drawn from the scattering baseline: its reference spectrum written as Gaussian bands, scaled, shifted and broadened together (table). The areas overlap; their sum plus the baseline is the fit (dashed).'
        : 'Each coloured area is one free Gaussian band, drawn from the scattering baseline; band areas are converted to µg mL⁻¹ with the reference spectra. The areas overlap; their sum plus the baseline is the fit (dashed).';
  }

  // ── calibration plots ("Method, accuracy and interpretation", part 4): Chl a of all cultures in one plot (algae
  // against HPLC, Synechocystis against extracts) and marker pigments. Shipped data only (/api/absorption_calibration);
  // every statistic shown is computed on the server with the function that wrote the validation report.
  const CAL_GROUP = { dino: ['Dinoflagellates', SERIES[0]], diatom: ['Diatoms', SERIES[1]], hapto: ['Haptophytes', SERIES[2]],
    green: ['Green algae', SERIES[5]], red: ['Red alga', SERIES[7]], eustig: ['Eustigmatophyte', SERIES[3]],
    pbs_pe: ['Cyanobacterium (Synechococcus)', SERIES[6]] };
  const CAL_MARKER = { Perid: 'Peridinin', Fuco: 'Fucoxanthins', Chlb: 'Chl b' };
  // Synechocystis: growth phase 1 only (developer, 2026-12-27), the same cultures as the example data
  const CAL_PHASE_SHOWN = '1';
  const calSynPoints = cal => ((cal.synechocystis || {}).points || []).filter(p => p.phase === CAL_PHASE_SHOWN);
  const ugL = v => (isNum(v) ? v * 1000 : null);     // µg mL⁻¹ → µg L⁻¹, the unit of the HPLC data
  // text below the plots; counts from the data shown
  function calCaption(nHplc, nUv) {
    return '<p class="mb-1"><strong>Presentation.</strong> Each symbol represents one culture: concentration estimated from the whole-cell ' +
        'absorption spectrum against the concentration measured after pigment extraction. Solid line, identity (1:1); dotted lines, relative deviation of ' +
        '−50% and +100%.</p>' +
      `<p class="mb-1"><strong>Circles, HPLC.</strong> ${nHplc} cultures of other species, comprising six algal groups and one cyanobacterium ` +
        `(${cite('clementson2019')}); absorption was measured on filters. The data were not used for the development of the method and constitute an ` +
        'independent test.</p>' +
      `<p class="mb-1"><strong>Triangles, UV-Vis.</strong> ${nUv} cultures of <em>Synechocystis</em> sp. PCC 6803 ` +
        `(${cite('zavrel2021')}, growth phase 1); Chl a was determined spectrophotometrically in methanol. The dilution of the cell suspensions was not ` +
        'recorded. These data therefore <strong>cannot calibrate absolute concentrations</strong>, their distance from the identity line is not a measure of ' +
        'accuracy, and they are excluded from the HPLC statistics. The reference spectra were calibrated on growth phase 2 of the same cultures; the ' +
        'comparison is thus not independent.</p>' +
      '<p class="mb-0"><strong>Marker pigments.</strong> Mass ratio of the group-specific marker pigment to Chl a: peridinin (dinoflagellates), ' +
        'fucoxanthins (diatoms, haptophytes) or Chl b (green algae). Cultures without a marker pigment are omitted.</p>';
  }
  function calChart(canvas, sets, o) {
    const all = sets.flatMap(d => d.pts);
    const xs = all.map(p => p.x), ys = all.map(p => p.y);
    // log axes start on 1, 2 or 5 × 10^k below the data
    const loNice = v => { const e = 10 ** Math.floor(Math.log10(v)); return [5, 2, 1].map(m => m * e).find(m => m <= v); };
    const lo = o.log ? loNice(Math.min(...xs, ...ys) / 1.3) : 0;
    // linear axes end on a round number (1, 2, 2.5, 5 × 10^k)
    const nice = v => { if (!(v > 0)) return v; const e = 10 ** Math.floor(Math.log10(v)); return (o.log ? [1, 2, 5, 10] : [1, 2, 2.5, 5, 10]).map(m => m * e).find(m => m >= v); };
    const hiX = nice(Math.max(...xs) * (o.log ? 1.3 : 1.05)), hiY = nice(Math.max(...ys) * (o.log ? 1.3 : 1.05));
    const hi = Math.max(hiX, hiY);           // same units on both axes: one range, 1:1 diagonal
    const ds = sets.map(d => ({ type: 'scatter', label: d.label, data: d.pts, backgroundColor: d.color + 'cc', borderColor: '#fff',
      borderWidth: 1, pointStyle: d.marker || 'circle', pointRadius: d.marker ? 6 : 4.5, pointHoverRadius: 7 }));
    const line = (pts, label, color, dash, width = 1.2) => ({ type: 'line', label, data: pts, borderColor: color, borderDash: dash,
      borderWidth: width, pointStyle: 'line', pointRadius: 0, pointHitRadius: 0, _guide: true });
    ds.push(line([{ x: lo, y: lo }, { x: hi, y: hi }], '1:1', '#adb5bd', []));
    if (o.factor2) {
      ds.push(line([{ x: lo, y: 2 * lo }, { x: hi / 2, y: hi }], '−50% / +100%', '#ced4da', [2, 3]));
      ds.push(line([{ x: 2 * lo, y: lo }, { x: hi, y: hi / 2 }], '', '#ced4da', [2, 3]));
    }
    const ax = (t, max) => ({ type: o.log ? 'logarithmic' : 'linear', min: o.log ? lo : 0, max, title: { display: true, text: t },
      grid: { color: '#eef0f2' }, ticks: { maxTicksLimit: 6 } });
    return new Chart(canvas, { data: { datasets: ds }, options: {
      responsive: true, maintainAspectRatio: false, animation: false, parsing: false,
      interaction: { mode: 'nearest', intersect: true },
      scales: { x: ax(o.xTitle, hi), y: ax(o.yTitle, hi) },
      plugins: { legend: { labels: { usePointStyle: true, boxWidth: 10, font: { size: 10 }, filter: it => it.text !== '' } },
        tooltip: { filter: c => !c.dataset._guide, callbacks: { label: c => `${c.raw.name}: ${fmt(c.raw.x, 3)} measured (${c.raw.by || 'HPLC'}), ${fmt(c.raw.y, 3)} from whole cells` } } } } });
  }
    // signed percent: -26 → −26%, 105 → +105%
  const pct = v => `${v < 0 ? '−' : '+'}${Math.abs(v).toFixed(0)}%`;
  const calR = st => (st && isNum(st.pearson_r) ? st.pearson_r.toFixed(2) : '—');
  function calCards(cards) {
    Object.values(st.calCharts || {}).forEach(c => c.destroy());
    st.calCharts = {};
    $('abs-cal-grid').innerHTML = cards.map((c, i) => `<div class="abs-cal-card"><div class="t">${c.title}</div><div class="s">${c.stats}</div>` +
      `<div class="c"><canvas id="abs-cal-c${i}" role="img" aria-label="${esc(c.aria)}"></canvas></div></div>`).join('');
    cards.forEach((c, i) => { st.calCharts[i] = calChart($(`abs-cal-c${i}`), c.sets, c.opt); });
  }
  function renderCalibration() {
    const cal = st.calibration; if (!cal) return;
    
    const al = cal.algae || {}, ap = al.points || [], S = al.stats || {};
    
    const groups = (get, keep) => Object.entries(CAL_GROUP).map(([g, [label, color]]) => ({ label, color,
      pts: ap.filter(p => p.pigmentation === g && keep(p)).map(p => ({ name: `${p.name} (${p.class})`, ...get(p) })) })).filter(d => d.pts.length);
    const synSet = { label: 'Synechocystis (UV-Vis)', color: '#15455c', marker: 'triangle',
      pts: calSynPoints(cal).map(p => ({ name: `Synechocystis ${p.sample}`, by: 'UV-Vis', x: ugL(p.extract.Chl), y: ugL(p.whole.Chl) })).filter(q => q.x > 0 && q.y > 0) };
    // errors in percent, from the server (same numbers as the page text)
    const E = cal.percent || {};
    const vs = (e, s, by) => (e ? `${by}: relative deviation ${e.median_abs.toFixed(0)}% (median of absolute values), from ${pct(e.min)} to ${pct(e.max)}; r = ${calR(s)} (n = ${e.n})` : '');
    calCards([
      { title: 'Chl a: whole-cell spectrum against pigment extraction', aria: 'Chl a estimated from whole-cell spectra against Chl a measured by HPLC or UV-Vis, all cultures',
        stats: `${vs(E.chl, S.chl, 'Circles, HPLC')}.<br>Triangles, UV-Vis: ${E.syn_chl ? pct(E.syn_chl.median) : '—'} (median, n = ${(E.syn_chl || {}).n || 0}); dilution of the cells not recorded.`,
        sets: [...groups(p => ({ x: p.chl[1], y: p.chl[0] }), p => !!p.chl), synSet].filter(d => d.pts.length),
        opt: { xTitle: 'Chl a measured by HPLC or UV-Vis (µg L⁻¹)', yTitle: 'Chl a from the whole-cell spectrum (µg L⁻¹)', log: true, factor2: true } },
      { title: 'Marker pigment per Chl a: whole-cell spectrum against HPLC', aria: 'Marker pigment to Chl a ratio estimated from whole-cell spectra against HPLC',
        stats: `${vs(E.marker_ratio, S.marker_ratio, 'HPLC')}.`,
        sets: groups(p => ({ x: p.marker_ratio[1], y: p.marker_ratio[0], name: `${p.name} (${p.class}), ${CAL_MARKER[p.marker] || p.marker}` }), p => !!p.marker_ratio),
        opt: { xTitle: 'Marker / Chl a measured by HPLC (µg/µg)', yTitle: 'Marker / Chl a from the whole-cell spectrum (µg/µg)', factor2: true } },
    ]);
    $('abs-cal-caption').innerHTML = calCaption((S.chl || {}).n || 0, synSet.pts.length);
  }
  async function showCalibration() {
    const box = $('abs-cal-box');
    if (box.style.display !== 'none' && st.calibration) { box.style.display = 'none'; $('abs-cal-btn').innerHTML = '<i class="fa fa-line-chart mr-1"></i>Show calibration plots'; return; }
    box.style.display = '';
    $('abs-cal-btn').innerHTML = '<i class="fa fa-line-chart mr-1"></i>Hide calibration plots';
    if (!st.calibration) {
      $('abs-cal-grid').innerHTML = '<span class="small text-muted">Loading…</span>';
      try {
        const r = await fetch('/api/absorption_calibration'); const j = await r.json();
        if (j.status !== 'ok') throw new Error(j.error || 'not available');
        st.calibration = j;
      } catch (e) { $('abs-cal-grid').innerHTML = `<span class="small text-danger">Calibration data not available (${esc(e.message)}).</span>`; return; }
    }
    renderCalibration();
  }
  function calibrationCSV() {
    const cal = st.calibration; if (!cal) return;
    const q = v => (v === null || v === undefined ? '' : /[",\n]/.test(String(v)) ? `"${String(v).replace(/"/g, '""')}"` : v);
    const name = 'absorption_calibration_points.csv';
    const rows = [['culture', 'class', 'group', 'measured by', 'Chl a from whole-cell spectrum (ug/L)', 'Chl a measured (ug/L)', 'R2 of the fit', 'marker',
      'marker/Chl a from whole-cell spectrum', 'marker/Chl a measured by HPLC', 'note']]
      .concat(((cal.algae || {}).points || []).map(p => [p.name, p.class, p.pigmentation, 'HPLC', ...(p.chl || ['', '']), p.r2, p.marker || '',
        ...(p.marker_ratio || ['', '']), '']))
      .concat(calSynPoints(cal).map(p => [`Synechocystis sp. PCC 6803 ${p.sample}`, 'Cyanophyceae', 'pbs', 'UV-Vis of methanol extract',
        ugL(p.whole.Chl), ugL(p.extract.Chl), '', '', '', '', 'whole-cell dilution not recorded']));
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([rows.map(r => r.map(q).join(',')).join('\n')], { type: 'text/csv' }));
    a.download = name; document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }
  function wireCalibration() {
    $('abs-cal-btn').addEventListener('click', showCalibration);
    $('abs-cal-csv').addEventListener('click', calibrationCSV);
    // "calibration plots" link in part 5 (method details): open part 4 (evidence) with the plots shown
    document.querySelectorAll('.abs-cal-link').forEach(a => a.addEventListener('click', e => {
      e.preventDefault();
      if (window.jQuery) jQuery('#cRef').collapse('show');
      if ($('abs-cal-box').style.display === 'none' || !st.calibration) showCalibration();
      setTimeout(() => $('abs-cal').scrollIntoView({ behavior: 'smooth', block: 'start' }), 350);
    }));
  }

  // Reference spectra panel (Deconvolution tab): spectra of the pigments in the model, with sources and status
  function renderReferencePanel() {
    const res = st.results.whole;
    const ref = st.refPreview || (res && res.reference); if (!ref) return;
    const pigm = st.refPreview || !res ? $('abs-pigmentation').value : ((res.settings || {}).pigmentation || 'pbs');
    const allowed = (PIGM()[pigm] || {}).pigments || Object.keys(ref.spectra);
    const used = Object.keys(ref.spectra).filter(p => allowed.includes(p)).sort(byPig);
    const mass = ref.units === 'mass_specific';
    $('abs-ref-banner').textContent = (mass ? 'per µg mL⁻¹, 1 cm' : 'unit area (relative)') +
      (st.refPreview && res && res.fitted ? ' · used at the next fit' : '');
    $('abs-ref-banner').title = `${ref.label || ref.name}, version ${ref.version}: ` +
      (mass ? 'absorbance per µg mL⁻¹ in 1 cm, so the fitted weights are concentrations' : 'each spectrum has unit area, so the fitted weights are relative band areas');
    const cal = ref.calibrated || {};
    const status = p => ref.name === 'parametric' ? '<span class="badge badge-light border">generic band</span>'
      : cal[p] ? '<span class="badge badge-success" title="In vivo shape calibrated on whole-cell spectra and extracts of Synechocystis sp. PCC 6803">calibrated</span>'
        : '<span class="badge badge-warning text-dark" title="Literature shape moved to its in vivo position; not calibrated on cells of this kind">approximate</span>';
    $('abs-ref-table').innerHTML = '<thead><tr><th>Pigment</th><th>Status</th><th>Source</th></tr></thead><tbody>' +
      used.map(p => `<tr><td class="text-nowrap"><span class="abs-legend-dot" style="background:${COLORS[p] || NEUTRAL}"></span>${esc(LABELS[p] || p)}</td>` +
        `<td>${status(p)}</td><td class="abs-src">${sourceCell(((ref.sources_short || {})[p]) || '', (ref.sources || {})[p] || '')}</td></tr>`).join('') + '</tbody>';
    $('abs-ref-note').innerHTML = ref.note || '';  // server text (LIBRARY_NOTES), trusted markup
    renderReference(ref, used);
  }
  // compact source: the citations, with the full text (and its DOI links) behind "details"
  function sourceCell(short, full) {
    if (!full) return '';
    if (!short) return `<details><summary>generic band · details</summary><div>${citeText(full)}</div></details>`;
    return `${citeText(short, true)} <details><summary>details</summary><div>${citeText(full)}</div></details>`;
  }
  // in-text citation from the page's reference registry (_REFS in absorption_spectra.py): "Authors year" linked to the study
  const REFS = window.ABS_REFS || {};
  const cite = (key, text) => (REFS[key] ? `<a class="abs-cite" href="${REFS[key].url}" target="_blank" rel="noopener">${esc(text || REFS[key].short)}</a>` : '');
  // citations named in a source string -> links; the DOI and journal behind a name are dropped (they are in the References
  // list). Library files spell names without diacritics; canonical: show the spelling of the registry
  const fold = s => s.normalize('NFD').replace(/[\u0300-\u036f]/g, '');
  function citeText(t, canonical = false) {
    let h = fold(esc(t || ''));
    const reEsc = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    Object.entries(REFS).forEach(([key, r]) => {
      const name = fold(esc(r.short));
      if (key === 'dixon2005') { h = h.replace(/PhotochemCAD 2/g, `PhotochemCAD 2 (${name})`).replace(`(${name}) (`, `(${name}; `); }
      if (!h.includes(name)) return;
      const doi = reEsc(esc(r.doi));
      h = h.replace(new RegExp(` \\(doi:${doi}\\)`, 'gi'), '').replace(new RegExp(`\\(doi:${doi}[,;] `, 'gi'), '(')
        .replace(new RegExp(`,? doi:${doi}`, 'gi'), '');
      h = h.replace(new RegExp(reEsc(name) + '(?: (?:Bio-protocol|PLoS ONE)|, (?:Methods Enzymol|J Biol Chem) [\\d:-]+)?', 'g'), () => cite(key, canonical ? r.short : name.replace(/&amp;/g, '&')));
    });
    return h;
  }

  function renderReference(ref, used) {
    destroy('ref');
    const norm = $('abs-ref-norm').checked;
    const ds = Object.entries(ref.spectra).filter(([p]) => !used || used.includes(p)).sort((a, b) => byPig(a[0], b[0])).map(([p, y]) => {
      const k = norm ? 1 / (Math.max(...y.filter(isNum)) || 1) : 1;
      return { label: LABELS[p] || p, data: ref.wavelength.map((w, i) => ({ x: w, y: y[i] * k })), borderColor: COLORS[p] || NEUTRAL, borderWidth: 2 };
    });
    const opt = baseOptions('Wavelength (nm)', norm ? 'Normalised absorbance' : ref.units === 'mass_specific' ? 'Specific absorbance ((µg mL⁻¹)⁻¹ cm⁻¹)' : 'Unit-area spectrum (nm⁻¹)');
    const wl = (st.results.whole || {}).wavelength;  // same x range as the fit plots (from 400 nm)
    xExtent(opt, wl && wl.length ? wl : [400, parseFloat($('abs-range-hi').value) || 750]);
    lineLegend(opt); opt.scales.y.min = 0;  // spectra are non-negative: no grace below 0
    if (norm) normalisedY(opt);
    st.charts.ref = new Chart($('abs-ref-chart'), { type: 'line', data: { datasets: ds }, options: opt,
      plugins: [fitRangeShade((st.results.whole || {}).fit_range || [parseFloat($('abs-range-lo').value) || 400, 750])] });
  }

  // ──────────────────────────────────────────────────────────── groups tab (explicit, as in the 77 K / OJIP tools)
  function renderGroupsTab(mode) {
    const res = st.results[mode]; if (!res) return;
    const sp = st.spectra[mode];
    const names = sampleNames(res).slice().sort((a, b) => st.gOrder * natural(a, b));
    let h = '<thead class="thead-light"><tr><th style="width:2rem"><input type="checkbox" id="abs-g-all" aria-label="Select all"></th>' +
      '<th>Sample</th><th>File</th><th>Group</th><th style="width:2rem"></th></tr></thead><tbody>';
    names.forEach(n => {
      const g = groupOf(mode, res, n);
      h += `<tr data-name="${esc(n)}"><td><input type="checkbox" class="abs-g-check" aria-label="Select ${esc(n)}"></td><td>${esc(n)}</td>` +
        `<td class="text-muted">${esc((sp.files || {})[n] || '')}</td>` +
        `<td>${g ? `<span class="badge badge-info">${esc(g)}</span>` : '<span class="text-muted">—</span>'}</td>` +
        `<td>${g ? `<button class="btn btn-sm p-0 px-1 btn-outline-danger abs-g-remove" title="Remove from group" aria-label="Remove ${esc(n)} from its group"><i class="fa fa-times"></i></button>` : ''}</td></tr>`;
    });
    $('abs-g-table').innerHTML = h + '</tbody>';
    $('abs-g-all').addEventListener('change', e => document.querySelectorAll('.abs-g-check').forEach(c => { c.checked = e.target.checked; }));
    $('abs-g-table').querySelectorAll('.abs-g-remove').forEach(b => b.addEventListener('click', () => {
      delete st.groups[mode][b.closest('tr').dataset.name]; groupsChanged();
    }));
    const tally = {};
    Object.values(st.groups[mode] || {}).filter(Boolean).forEach(g => { tally[g] = (tally[g] || 0) + 1; });
    const gs = Object.keys(tally).sort(natural);
    const nUn = names.filter(n => !groupOf(mode, res, n)).length;
    renderGroupResults(mode);
    $('abs-g-summary').innerHTML = gs.length
      ? `<strong>${gs.length} group(s):</strong> ` + gs.map(g => `<span class="badge badge-secondary mr-1">${esc(g)} (n = ${tally[g]})</span>`).join('') +
        (nUn ? ` <span class="small text-muted">· ${nUn} sample(s) ungrouped</span>` : '') +
        (gs.some(g => tally[g] < 2) ? '<div class="small text-muted mt-1">A group with one sample has no SD.</div>' : '')
      : '<small class="text-muted">No groups yet: every sample is shown on its own. Select samples and assign a group name, or use Auto-detect.</small>';
    const sg = res.suggested_groups || {};
    const rule = { first_number: 'dropping the replicate number (LL 1_2 → LL _2)', trailing: 'dropping the trailing number (WT_rep2 → WT)', none: '' }[sg.mode];
    $('abs-g-auto-hint').textContent = rule ? `Auto-detect proposes groups by ${rule}.` : 'Auto-detect found no replicate pattern in the sample names.';
  }

  // ── group results in the Groups tab (OJIP / light curves): spectra mean ± SD, parameter bars, table ──
  function groupUnits(mode) { return groupsOrdered(mode, st.results[mode]).filter(u => u[2]); }
  function renderGroupResults(mode) {
    const res = st.results[mode]; if (!res) return;
    const units = groupUnits(mode);
    $('abs-g-results').style.display = units.length ? '' : 'none';
    $('abs-g-results-empty').style.display = units.length ? 'none' : '';
    if (!units.length) { destroy('gspec'); Object.keys(st.charts).filter(k => k.startsWith('gp:')).forEach(destroy); return; }
    const small = units.filter(u => u[1].length < 2).length;
    $('abs-g-res-note').textContent = `${units.length} group(s)` + (units.length < 2 ? ' · assign a second group to compare' : '') +
      (small ? ` · ${small} group(s) with one sample (no SD)` : '');
    renderGroupParams(mode, units);
    if (isActive('tab-groups')) refreshGroupSpectra(mode);
  }

  function renderGroupParams(mode, units) {
    const res = st.results[mode];
    const box = $('abs-g-params');
    Object.keys(st.charts).filter(k => k.startsWith('gp:')).forEach(destroy);
    const empty = mode === 'whole' && !res.fitted;
    $('abs-g-params-empty').style.display = empty ? '' : 'none';
    $('abs-g-params-empty').innerHTML = empty ? '<i class="fa fa-info-circle mr-1"></i>Pigments and ratios appear after the deconvolution: ' +
      '<a href="#tab-fit" class="abs-goto" data-tab="#abs-fit-link">Deconvolution tab</a> → Fit all samples.' : '';
    if (empty) { box.innerHTML = ''; $('abs-g-stats-table').innerHTML = ''; return; }
    const ps = params(mode, res).filter(p => !p.key.startsWith('fit:'));
    const colors = units.map(([g]) => groupStyle(mode, g).color);
    box.innerHTML = ps.map((p, i) => `<div class="col-md-6 col-lg-4 mb-3"><div class="d-flex align-items-center small">
        <strong>${esc(p.label)}</strong>${p.unit ? `<span class="text-muted ml-1">(${esc(p.unit.split(', ')[0])})</span>` : ''}<span class="ml-1">${validBadge(mode, res, p.key)}</span>
        <span class="ml-auto text-nowrap"><button class="btn btn-sm btn-outline-secondary py-0 abs-fig" data-fig="gparam" data-key="${esc(p.key)}" data-fmt="png">PNG</button>
        <button class="btn btn-sm btn-outline-secondary py-0 abs-fig" data-fig="gparam" data-key="${esc(p.key)}" data-fmt="svg">SVG</button></span></div>
        <div class="abs-gp-chart"><canvas id="abs-gp-${i}" aria-label="${esc(p.label)} per group, mean and standard deviation" role="img"></canvas></div></div>`).join('');
    ps.forEach((p, i) => {
      const stats = units.map(([g, ns]) => ({ g, ns, ...groupStats(ns.map(n => value(mode, res, n, p.key))) }));
      barChart('gp:' + p.key, $('abs-gp-' + i), mode, p, stats, colors, $('abs-g-points').checked);
    });
    box.querySelectorAll('.abs-fig').forEach(b => b.addEventListener('click', () => downloadFigure(b)));
    $('abs-g-stats-table').innerHTML = groupTableHTML(mode, ps, units);
  }

  // group spectra: the same server averaging as the Spectra tab (average_replicates), no other corrections
  async function refreshGroupSpectra(mode) {
    const units = groupUnits(mode); if (!units.length) return;
    const norm = st.gNorm || 'none'; const indiv = $('abs-g-indiv').checked;
    const key = JSON.stringify([st.groups[mode], [...(st.include[mode] || [])], norm, indiv, $('abs-blank').value, st.sampleSettings[mode]]);
    const cached = st.gview[mode];
    if (cached && cached.key === key) { drawGroupSpectra(mode, cached.j); return; }
    const seq = ++st.gSeq;
    $('abs-g-spec-note').textContent = 'Updating…';
    const vo = { scattering: 'none', smoothing: 0, normalise: norm, normalise_nm: 680, derivative: 0, deriv_window: 15, average: true, reference: null };
    try {
      const j = await postJSON('/api/absorption_spectra_view', { ...specBody(mode), view: vo });
      if (indiv) j.replicates = (await postJSON('/api/absorption_spectra_view', { ...specBody(mode), view: { ...vo, average: false } })).curves;
      if (seq !== st.gSeq || mode !== st.mode) return;
      st.gview[mode] = { key, j };
      drawGroupSpectra(mode, j);
    } catch (e) { if (seq === st.gSeq) { $('abs-g-spec-note').textContent = e.message; destroy('gspec'); } }
  }
  function drawGroupSpectra(mode, j) {
    const only = new Set(groupUnits(mode).map(u => u[0]));
    const ds = curveDatasets(mode, j, only);
    destroy('gspec');
    st.charts.gspec = new Chart($('abs-g-spec-chart'), { type: 'line', data: { datasets: ds }, options: curveOptions(j, ds) });
    scrollLegend('gspec', 'abs-g-spec-chart');
    $('abs-g-spec-note').textContent = `${only.size} group mean(s) ± SD` + (j.replicates ? ', replicates drawn thin' : '') +
      ({ none: '', max: ' · each spectrum normalised to its maximum before averaging', chl_peak: ' · each spectrum normalised to its Chl a red peak before averaging' }[j.view.normalise] || '') +
      (j.blank ? ` · blank ${j.blank} subtracted` : '') + ' · more corrections (scattering, derivatives, difference spectra) in the Spectra tab';
  }

  function assignSelected() {
    const mode = st.mode; const name = $('abs-g-name').value.trim().slice(0, 60);
    const sel = [...document.querySelectorAll('.abs-g-check:checked')].map(c => c.closest('tr').dataset.name);
    if (!name) { showError('Enter a group name first.'); return; }
    if (!sel.length) { showError('Select at least one sample (tick its box).'); return; }
    showError('');
    st.groups[mode] = st.groups[mode] || {};
    sel.forEach(n => { st.groups[mode][n] = name; });
    $('abs-g-name').value = '';
    groupsChanged();
  }

  function autoGroups() {
    const mode = st.mode; const res = st.results[mode];
    const sg = (res.suggested_groups || {}).groups || {};
    st.groups[mode] = {};
    sampleNames(res).forEach(n => { if (sg[n] && sg[n] !== n) st.groups[mode][n] = sg[n]; });
    groupsChanged();
  }

  // groups feed the plots, the tables, the export and the replicate QC
  function groupsChanged() {
    st.calibNew = null; renderOwnCalibration();     // groups decide which samples are left out together
    const mode = st.mode; const res = st.results[mode];
    renderGroupsTab(mode); renderSampleTable(mode); renderRaw(mode); renderPigments(mode);
    fillReferenceSelect(mode); delete st.view[mode];
    if (isActive('tab-spectra')) scheduleView(0);
    if (mode === 'whole' && res.fitted) renderFitSummary();
    refreshQC(mode);
  }

  // replicate QC (REPLICATE_MISMATCH, OUTLIER_REPLICATE) depends on the groups: recompute without refitting
  async function refreshQC(mode) {
    if (!st.spectra[mode]) return;
    try {
      const j = await postJSON('/api/absorption_analyze', { ...specBody(mode), fit: false, sample_settings: st.sampleSettings[mode] || {} });
      const res = st.results[mode];
      const fitQc = (res.qc || []).filter(f => FIT_QC.has(f.code));
      res.qc = [...(j.qc || []).filter(f => !FIT_QC.has(f.code)), ...fitQc];
      if (mode === st.mode) { renderQC(res); renderSampleTable(mode); }
    } catch (e) { /* QC refresh is best effort; the groups are already applied */ }
  }

  // ──────────────────────────────────────────────────────────── deconvolution step (whole cells)
  const BAND_START = PIGS.band_start;
  function batchBands() { if (!st.bands) st.bands = clone(window.ABS_DEFAULT_BANDS || []); return st.bands; }
  function gaussianOn() { return $('abs-method').value !== 'nnls'; }
  // class, not style.display: several of these rows are Bootstrap .d-flex (display:flex !important)
  function freeBandsOn() { return gaussianOn() && $('abs-band-mode').value === 'free'; }
  function syncGaussOnly() {
    document.querySelectorAll('.abs-gauss-only').forEach(el => el.classList.toggle('abs-hide', !gaussianOn()));
    document.querySelectorAll('.abs-free-only').forEach(el => el.classList.toggle('abs-hide', !freeBandsOn()));
  }
  // band chips: only the bands of the chosen pigmentation are sent and shown (the others are kept)
  function pigmBands(bands) { const pigs = (PIGM()[$('abs-pigmentation').value] || {}).pigments; return pigs ? bands.filter(b => pigs.includes(b.pigment)) : bands; }

  // band chips: pigment · centre · μ lock · σ lock · remove (77 K tool pattern)
  function bandChips(box, bands, onChange) {
    box.innerHTML = '';
    bands.forEach((b, i) => {
      const chip = document.createElement('span');
      chip.className = 'abs-band';
      chip.title = `${LABELS[b.pigment] || b.pigment} band, start ${b.centre} nm, FWHM ${b.fwhm} nm` + (b.optional ? ' (kept only if it improves the fit, BIC)' : '');
      chip.innerHTML = `<span class="dot" style="background:${COLORS[b.pigment] || NEUTRAL}"></span>` +
        `<small class="text-muted">${esc(b.pigment)}${b.optional ? '?' : ''}</small>` +
        `<input type="number" step="1" min="350" max="800" value="${esc(Math.round(b.centre))}" aria-label="${esc(b.pigment)} band centre (nm)">` +
        `<button type="button" class="lk${b.lock_centre ? ' on' : ''}" style="color:${b.lock_centre ? '#999' : '#27ae60'}" title="${b.lock_centre ? 'Centre locked (click to free)' : 'Centre varies (click to lock)'}">μ</button>` +
        `<button type="button" class="lk${b.lock_width ? ' on' : ''}" style="color:${b.lock_width ? '#999' : '#2e86c1'}" title="${b.lock_width ? 'Width locked (click to free)' : 'Width varies (click to lock)'}">σ</button>` +
        `<button type="button" class="lk text-danger" title="Remove band" aria-label="Remove ${esc(b.pigment)} band"><i class="fa fa-times"></i></button>`;
      const [inp] = chip.getElementsByTagName('input');
      const [mu, sg, rm] = chip.getElementsByTagName('button');
      inp.addEventListener('change', () => { const x = parseFloat(inp.value); if (isFinite(x)) { b.centre = x; onChange(); } });
      mu.addEventListener('click', () => { b.lock_centre = !b.lock_centre; onChange(true); });
      sg.addEventListener('click', () => { b.lock_width = !b.lock_width; onChange(true); });
      rm.addEventListener('click', () => { if (bands.length > 1) { bands.splice(i, 1); onChange(true); } });
      box.appendChild(chip);
    });
  }
  function renderBatchBands() {
    const all = batchBands(); const shown = pigmBands(all);
    bandChips($('abs-bands'), shown, redraw => {
      // a removed chip leaves `shown`: drop it from the full list too
      st.bands = all.filter(b => shown.includes(b) || !pigmBands([b]).length);
      if (redraw) renderBatchBands(); markStale();
    });
  }

  function markStale() {
    const res = st.results.whole;
    syncGaussOnly();
    if (res && res.fitted) { st.fitStale = true; renderFitSummary(); }
  }

  // review flag = fit quality only (as in the 77 K tool); a band at its constraint limit is common at 1x and is shown apart
  function flagOf(r, n) {
    if (!r) return n !== undefined && st.notFitted.has(n) ? 'unfitted' : 'failed';
    return r.fit.r2 >= R2_FLAG ? 'ok' : 'check';
  }
  function atLimit(r) { return !!r && (r.warnings || []).some(w => w.code === 'BOUND_HIT'); }

  function renderDeconvolution() {
    const res = st.results.whole; if (!res) return;
    syncGaussOnly();
    if (!res.fitted) renderReferencePanel();
    $('abs-fit-empty').style.display = res.fitted ? 'none' : '';
    $('abs-fit-results').style.display = res.fitted ? '' : 'none';
    if (!res.fitted) { if (!st.notFitted.size) $('abs-fit-progress').textContent = ''; return; }
    renderFitSummary();
    renderFitControls(res);
    if (isActive('tab-fit')) drawThumbs(); else buildThumbs();
  }

  // chunked batch fit (progress per chunk); adjusted samples keep their own bands
  async function fitAll() {
    const res = st.results.whole; if (!res || st.busy) return;
    const names = sampleNames(res).filter(n => (st.include.whole || new Set()).has(n));
    if (!names.length) { showError('No samples selected.'); return; }
    showError(''); busy(true, FIT_MSG);
    const btn = $('abs-fit-all'); const prog = $('abs-fit-progress'); const stop = $('abs-fit-stop');
    st.stopReq = false; st.fitCtl = window.AbortController ? new AbortController() : null;
    stop.classList.remove('abs-hide'); stop.disabled = false;
    const adjOn = freeBandsOn();  // per-sample bands are free bands: used only with that model
    const own = n => (adjOn && st.adjBands[n]) || st.adjSet[n];
    const plain = names.filter(n => !own(n)), adjusted = names.filter(own);
    // at most 4 requests per batch (progress in quarters): /api/absorption_analyze allows 60 per minute,
    // so a user can refit ~15 times a minute while trying constraints
    const size = Math.max(2, Math.ceil(plain.length / 4));
    const jobs = [];
    for (let i = 0; i < plain.length; i += size) jobs.push({ include: plain.slice(i, i + size), bands: null });
    adjusted.forEach(n => jobs.push({ include: [n], bands: adjOn ? st.adjBands[n] || null : null, override: st.adjSet[n] || null }));
    let done = 0;
    const fitted = new Set();
    try {
      for (const job of jobs) {
        if (st.stopReq) break;
        btn.innerHTML = `<i class="fa fa-spinner fa-spin mr-1"></i>${done} / ${names.length}`;
        prog.textContent = job.include.join(', ');
        await fitChunk(job.include, job.bands, st.fitCtl && st.fitCtl.signal, job.override);
        job.include.forEach(n => fitted.add(n));
        done += job.include.length;
      }
      // manual values survive a refit: re-evaluated with the current settings
      for (const n of names.filter(x => st.manual[x])) {
        if (st.stopReq) break;
        prog.textContent = `${n} (manual values)`;
        await reapplyManual(n);
      }
      if (st.stopReq) throw new DOMException('stopped', 'AbortError');
      res.fitted = true; st.fitStale = false; st.notFitted = new Set(); st.calibNew = null;
      const nf = names.filter(n => flagOf((res.samples[n] || {})[methodOf(res)]) !== 'ok').length;
      prog.textContent = `Done: ${names.length} fitted${nf ? `, ${nf} to check` : ''}.`;
    } catch (e) {
      if (e.name === 'AbortError' || st.stopReq) {
        // keep what was fitted; the other samples keep an earlier fit, if any
        st.notFitted = new Set(names.filter(n => !fitted.has(n) && !Object.keys(res.samples[n] || {}).length));
        if (fitted.size || Object.values(res.samples).some(x => Object.keys(x || {}).length)) res.fitted = true;
        st.fitStale = fitted.size < names.length;
        prog.textContent = `Stopped: ${fitted.size} of ${names.length} fitted in this run.`;
      } else { showError(`Deconvolution stopped: ${e.message}`); prog.textContent = ''; }
    } finally {
      btn.innerHTML = '<i class="fa fa-play-circle mr-1"></i>Refit all samples';
      stop.classList.add('abs-hide'); st.fitCtl = null; st.stopReq = false;
      busy(false);
      render('whole'); updateValidationStatus();
    }
  }
  function stopFit() {
    st.stopReq = true; $('abs-fit-stop').disabled = true;
    $('abs-fit-progress').textContent = 'Stopping…';
    if (st.fitCtl) st.fitCtl.abort();
  }

  async function fitChunk(include, bands, signal, override) {
    const body = { ...specBody('whole'), include, fit: true };
    if (body.settings.band_mode === 'free' && st.bands) body.settings.bands = pigmBands(st.bands);
    else delete body.settings.bands;
    if (bands) body.settings = { ...body.settings, bands: pigmBands(bands), band_mode: 'free' };
    if (override) body.settings = { ...body.settings, ...override };
    const j = await postJSON('/api/absorption_analyze', body, signal);
    const res = st.results.whole;
    include.forEach(n => { if (j.samples[n]) res.samples[n] = j.samples[n]; else res.samples[n] = {}; st.notFitted.delete(n); });
    // a refit with one sample's own settings must not become the batch settings (Methods text, export)
    if (!override || !res.settings) {
      ['methods', 'default_method', 'wavelength', 'fit_range', 'library', 'ratio_basis', 'reference', 'pigmentation', 'pigments_model', 'ratio_keys', 'band_mode'].forEach(k => { res[k] = j[k]; });
      res.settings = { ...j.settings, bands: st.bands, band_mode: $('abs-band-mode').value, pigments: null };
    }
    const these = new Set(include);
    res.qc = [...(res.qc || []).filter(f => !(FIT_QC.has(f.code) && these.has(f.sample))),
              ...(j.qc || []).filter(f => FIT_QC.has(f.code) && these.has(f.sample))];
    return j;
  }

  async function refitSample(n) {
    const res = st.results.whole; if (!res || !n || st.busy) return;
    showError(''); busy(true, `Refitting ${n}…`);
    $('abs-adj-msg').textContent = 'Fitting…';
    try {
      delete (st.manual[n] || {})[$('abs-fit-method').value];
      if (st.manual[n] && !Object.keys(st.manual[n]).length) delete st.manual[n];
      st.manPreview = null;
      await fitChunk([n], freeBandsOn() ? st.adjBands[n] || null : null, undefined, st.adjSet[n] || null);
      if (st.manual[n]) await reapplyManual(n);   // the other method's manual values stay
      $('abs-adj-msg').textContent = ownSettings(n) ? 'Refitted with the settings of this sample.' : 'Refitted with the batch settings.';
    } catch (e) { showError(e.message); $('abs-adj-msg').textContent = ''; }
    finally { busy(false); afterSampleChange(); }
  }
  function afterSampleChange() { renderFitSummary(); renderFit(); drawThumbs(); renderParamSelect('whole'); renderPigments('whole'); }
  function ownSettings(n) { return !!(st.adjSet[n] || (freeBandsOn() && st.adjBands[n])); }

  // ── Adjust panel, part 1: refit with own settings (pigments, baseline, constraints, free bands)
  function renderAdjust(n, m) {
    const res = st.results.whole; if (!res) return;
    const r = (res.samples[n] || {})[m];
    const pigm = (res.settings || {}).pigmentation || $('abs-pigmentation').value;
    const cand = ((PIGM()[pigm] || {}).pigments || res.pigments_model || []).slice().sort(byPig);
    const own = st.adjSet[n] || {};
    const on = new Set(own.pigments || res.pigments_model || cand);
    const setOwn = (k, v, batch) => {
      const o = { ...(st.adjSet[n] || {}) };
      if (v === batch || (Array.isArray(v) && JSON.stringify(v) === JSON.stringify(batch))) delete o[k]; else o[k] = v;
      if (Object.keys(o).length) st.adjSet[n] = o; else delete st.adjSet[n];
      $('abs-adj-msg').textContent = 'Changed: click Refit this sample.';
      adjState(n, m);
    };
    const box = $('abs-adj-pigs');
    box.innerHTML = cand.map(p => `<label class="mb-0 small d-inline-flex align-items-center" style="gap:3px"><input type="checkbox" class="abs-adj-pig" value="${esc(p)}"${on.has(p) ? ' checked' : ''}>` +
      `<span class="abs-legend-dot" style="background:${COLORS[p] || NEUTRAL}"></span>${esc(LABELS[p] || p)}</label>`).join('');
    const batchPigs = (res.pigments_model || cand).slice().sort(byPig);
    box.querySelectorAll('.abs-adj-pig').forEach(cb => cb.addEventListener('change', () => {
      const sel = [...box.querySelectorAll('.abs-adj-pig:checked')].map(x => x.value).sort(byPig);
      if (!sel.length) { cb.checked = true; return; }
      setOwn('pigments', sel, batchPigs);
    }));
    const bs = (res.settings || {}).baseline || $('abs-baseline').value;
    $('abs-adj-baseline').value = own.baseline || bs;
    $('abs-adj-baseline').onchange = e => setOwn('baseline', e.target.value, bs);
    const fz = String((res.settings || {}).freedom ?? $('abs-freedom').value);
    $('abs-adj-freedom').value = own.freedom !== undefined ? String(own.freedom) : fz;
    $('abs-adj-freedom').onchange = e => setOwn('freedom', parseInt(e.target.value, 10), parseInt(fz, 10));
    // constraints and free bands act on the Gaussian fit: shown when that method is on display
    $('abs-adj-freedom-wrap').classList.toggle('abs-hide', m !== 'gaussian');
    $('abs-adj-bandrow').classList.toggle('abs-hide', !(m === 'gaussian' && freeBandsOn()));
    const bands = st.adjBands[n] || clone(pigmBands(batchBands()));
    bandChips($('abs-adj-bands'), bands, () => { st.adjBands[n] = bands; renderAdjust(n, m); $('abs-adj-msg').textContent = 'Changed: click Refit this sample.'; });
    $('abs-adj-msg').textContent = '';
    adjState(n, m);
    buildManual(n, m, r);
  }
  function adjState(n, m) {
    const res = st.results.whole; const r = ((res && res.samples[n]) || {})[m];
    const tags = [];
    if (r && r.manual) tags.push('<span class="badge badge-dark" title="Values set with the sliders, not a least-squares fit">manual</span>');
    if (ownSettings(n)) tags.push('<span class="badge badge-info" title="Fitted with its own settings">adjusted</span>');
    $('abs-adj-state').innerHTML = tags.join(' ') || '<span class="text-muted">uses the batch settings</span>';
    $('abs-adj-reset').style.display = ownSettings(n) || (st.manual[n] && Object.keys(st.manual[n]).length) ? '' : 'none';
    $('abs-man-clear').style.display = r && r.manual ? '' : 'none';
    $('abs-man-state').innerHTML = r && r.manual ? '<span class="badge badge-dark">manual</span> values applied to this sample'
      : 'drag handles on the plot or move the sliders; <em>Apply</em> keeps the values';
  }

  // ── Adjust panel, part 2: manual sliders. Every value is evaluated on the server (/api/absorption_manual,
  // Deconvolver.manual -> the fit's own _assemble), so curves, R², concentrations and ratios have one source.
  const MAN = { amount: 3, shift: 20, widthLo: 0.5, widthHi: 2 };
  function manAmount(v) { return v.conc !== undefined ? v.conc : v.area; }
  // server clamps (absorption_spectra.MANUAL_LIMITS, BAND_LIMITS): a drag never asks for more
  const MAN_LIM = { amt: [0, 1e4], amp: [0, 1e4], sh: [-60, 60], wd: [0.1, 5], bh: [0, 20], bc: [350, 800], bf: [4, 150],
    a500: [0, 20], b: [0.5, 4], offset: [-5, 5] };
  const manLimOf = k => MAN_LIM[k.split(':')[0]] || [-Infinity, Infinity];
  // step "any": the start value is the fitted value exactly (a stepped range would round it)
  function manCell(key, val, lo, hi, unit, label) {
    return `<div class="abs-man-cell"><input type="range" class="custom-range abs-man" data-k="${esc(key)}" data-u="${unit}" min="${lo}" max="${hi}" step="any" value="${val}" aria-label="${esc(label)}">` +
      `<span class="v" data-v="${esc(key)}">${manFmt(val, unit)}</span></div>`;
  }
  const manFmt = (v, unit) => (unit === ' nm' ? (+v).toFixed(1) : fmt(+v, 3)) + (unit || '');
  function manLine(row, label, color, cells) {
    return `<div class="abs-man-line" data-row="${esc(row)}" style="--nc:${cells.length}"><span class="abs-man-lbl" title="${esc(label)}">` +
      `${color ? `<span class="abs-legend-dot" style="background:${color}"></span>` : ''}${esc(label)}</span>${cells.join('')}</div>`;
  }
  const manHdr = cols => `<div class="abs-man-line hdr" style="--nc:${cols.length}"><span></span>${cols.map(c => `<span>${c}</span>`).join('')}</div>`;
  function buildManual(n, m, r) {
    const box = $('abs-man-sliders');
    st.manBase = null;
    $('abs-man-apply').disabled = true; $('abs-man-discard').disabled = true;
    $('abs-man-r2').textContent = '—'; $('abs-man-msg').textContent = '';
    document.querySelectorAll('.abs-man-gauss-hint').forEach(el => { el.style.display = m === 'nnls' ? 'none' : ''; });
    if (!r) { box.innerHTML = '<span class="small text-muted">Fit this sample first.</span>'; return; }
    const mass = r.ratio_basis === 'mass';
    let h = '';
    const pigs = Object.keys(r.components || {});
    if (m === 'nnls') {
      h += `<div class="abs-man-line hdr"><span>Pigment amounts ${mass ? '(µg mL⁻¹, 1 cm)' : '(band area, A·nm)'}</span></div><div class="abs-man-tbl cols">`;
      pigs.sort(byPig).forEach(p => {
        const v = manAmount(r.pigments[p] || {}) || 0;
        const max = Math.max(v * MAN.amount, ...pigs.map(q => manAmount(r.pigments[q] || {}) || 0)) || 1;
        h += manLine(`p:${p}`, LABELS[p] || p, COLORS[p], [manCell(`amt:${p}`, v, 0, +max.toPrecision(3), '', `${LABELS[p] || p} amount`)]);
      });
      h += '</div>';
    } else if (r.shape_params) {
      h += '<div class="abs-man-tbl">' + manHdr(['amount', 'shift (nm)', 'width factor']);
      const ampTop = Math.max(1e-3, ...Object.values(r.shape_params).map(v => v.amplitude || 0));
      Object.entries(r.shape_params).sort((a, b) => byPig(a[0], b[0])).forEach(([p, v]) => {
        const L = LABELS[p] || p;
        h += manLine(`p:${p}`, L, COLORS[p] || NEUTRAL, [
          manCell(`amp:${p}`, v.amplitude, 0, +(v.amplitude > 0 ? v.amplitude * MAN.amount : ampTop).toPrecision(3), '', `${L} amount`),
          manCell(`sh:${p}`, v.shift, -MAN.shift, MAN.shift, ' nm', `${L} shift`),
          manCell(`wd:${p}`, v.width, MAN.widthLo, MAN.widthHi, '', `${L} width factor`)]);
      });
      h += '</div>';
    } else {
      h += '<div class="abs-man-tbl">' + manHdr(['height', 'centre (nm)', 'FWHM (nm)']);
      const hTop = Math.max(1e-3, ...(r.bands || []).map(b => b.height || 0));
      (r.bands || []).forEach((b, i) => {
        h += manLine(`b:${i}`, b.name, COLORS[b.pigment] || NEUTRAL, [
          manCell(`bh:${i}`, b.height, 0, +(b.height > 0 ? b.height * MAN.amount : hTop).toPrecision(3), '', `${b.name} height`),
          manCell(`bc:${i}`, b.centre, Math.round(b.centre - 30), Math.round(b.centre + 30), ' nm', `${b.name} centre`),
          manCell(`bf:${i}`, b.fwhm, +Math.max(4, b.fwhm * 0.3).toFixed(1), +(b.fwhm * 3).toFixed(1), ' nm', `${b.name} FWHM`)]);
      });
      h += '</div>';
    }
    const bp = r.baseline_params || {};
    if (bp.a500 !== undefined) {
      h += '<div class="abs-man-tbl mt-1">' + manHdr(['a·(λ/500)^−b: a at 500 nm', 'exponent b']) +
        manLine('base', 'Baseline', NEUTRAL, [
          manCell('a500', bp.a500, 0, +(Math.max(bp.a500 * 3, 0.05)).toPrecision(3), '', 'baseline a at 500 nm'),
          manCell('b', bp.b, 0.5, 4, '', 'baseline exponent b')]) + '</div>';
    } else if (bp.offset !== undefined) {
      const o = Math.max(Math.abs(bp.offset) * 3, 0.05);
      h += '<div class="abs-man-tbl mt-1">' + manLine('base', 'Baseline offset', NEUTRAL,
        [manCell('offset', bp.offset, +(-o).toPrecision(3), +o.toPrecision(3), '', 'baseline offset')]) + '</div>';
    }
    box.innerHTML = h;
    box.querySelectorAll('.abs-man').forEach(inp => {
      inp.addEventListener('input', () => {
        manLabel(inp);
        $('abs-man-discard').disabled = false;
        manHot(inp.closest('.abs-man-line').dataset.row);
        scheduleManual(n, m);
      });
      inp.addEventListener('focus', () => manHot(inp.closest('.abs-man-line').dataset.row));
    });
    box.querySelectorAll('.abs-man-line[data-row]').forEach(line => {
      line.addEventListener('mouseenter', () => manHot(line.dataset.row));
      line.addEventListener('mouseleave', () => manHot(null));
    });
  }
  function manLabel(inp) { $('abs-man-sliders').querySelector(`[data-v="${CSS.escape(inp.dataset.k)}"]`).textContent = manFmt(inp.value, inp.dataset.u); }
  const manSlider = k => $('abs-man-sliders').querySelector(`.abs-man[data-k="${CSS.escape(k)}"]`);
  // a drag on the plot moves the slider (the slider is the one store of the manual values); the range grows if needed
  function setManSlider(k, v) {
    const el = manSlider(k); if (!el || !isFinite(v)) return;
    const [lo, hi] = manLimOf(k);
    v = Math.min(hi, Math.max(lo, v));
    if (v > +el.max) el.max = String(Math.min(hi, +(v * 1.5 || 1).toPrecision(3)));
    if (v < +el.min) el.min = String(Math.max(lo, v < 0 ? +(v * 1.5).toPrecision(3) : 0));
    el.value = String(v); manLabel(el);
  }
  // one pigment / band highlighted on the plot and in the slider table
  function manHot(row) {
    if (st.manHotRow === row) return;
    st.manHotRow = row;
    $('abs-man-sliders').querySelectorAll('.abs-man-line[data-row]').forEach(l => l.classList.toggle('hot', l.dataset.row === row));
    if (st.charts.fit) st.charts.fit.draw();
  }

  // ── handles on the fit plot (77 K tool pattern): peak handle = amount (up/down) and position (sideways, Gaussian
  // models); side handles at half height = width; grey = scattering baseline. Positions come from the curves the
  // server returned; a drag converts the pointer position to parameter values and moves the sliders.
  function manHandles(r, m, res) {
    const wl = res.wavelength, base = r.baseline, H = [];
    const fr = res.fit_range || [wl[0], wl[wl.length - 1]];
    const inR = i => wl[i] >= fr[0] && wl[i] <= fr[1];
    const argmax = (y, from) => { let k = -1, v = 0; y.forEach((q, i) => { if (inR(i) && wl[i] >= from && q > v) { v = q; k = i; } }); return k; };
    // a pigment with a strong red band (Chl a Qy) gets its handle there, away from the crowded blue region
    const peakOf = (y, single) => { const k = argmax(y, -Infinity); if (single || k < 0) return k; const kr = argmax(y, 550); return kr >= 0 && y[kr] >= 0.3 * y[k] ? kr : k; };
    const halfAt = (y, k, dir) => {
      const hv = y[k] / 2;
      for (let i = k + dir; i >= 0 && i < wl.length; i += dir) {
        if (y[i] <= hv) { const j = i - dir; const t = (y[j] - hv) / ((y[j] - y[i]) || 1); return { x: wl[j] + t * (wl[i] - wl[j]), i }; }
      }
      return null;
    };
    const add = (row, y, color, keys, single, centre) => {
      let k = y ? peakOf(y, single) : -1;
      if (k < 0 || !(y[k] > 1e-6)) {
        // a free band at zero height: its handle sits on the baseline at the band centre, ready to be pulled up
        if (centre === undefined) return;
        k = wl.reduce((bi, w, i) => (Math.abs(w - centre) < Math.abs(wl[bi] - centre) ? i : bi), 0);
        H.push({ id: `${row}|apex`, row, type: 'apex', x: wl[k], y: base[k], b: base[k], color, keys });
        return;
      }
      H.push({ id: `${row}|apex`, row, type: 'apex', x: wl[k], y: base[k] + y[k], b: base[k], color, keys });
      if (keys.width) [-1, 1].forEach(d => { const s = halfAt(y, k, d); if (s) H.push({ id: `${row}|side${d}`, row, type: 'side', x: s.x, y: base[s.i] + y[k] / 2, xc: wl[k], color, keys }); });
    };
    if (m === 'nnls') Object.keys(r.components).forEach(p => add(`p:${p}`, r.components[p], COLORS[p] || NEUTRAL, { amp: `amt:${p}` }));
    else if (r.shape_params) Object.keys(r.shape_params).forEach(p => add(`p:${p}`, r.components[p], COLORS[p] || NEUTRAL, { amp: `amp:${p}`, shift: `sh:${p}`, width: `wd:${p}` }));
    else (r.bands || []).forEach((b, i) => add(`b:${i}`, r.components[b.name], COLORS[b.pigment] || NEUTRAL, { amp: `bh:${i}`, shift: `bc:${i}`, width: `bf:${i}`, height: true }, true, b.centre));
    const bp = r.baseline_params || {};
    const at = x => { const i = wl.findIndex(w => w >= x); return i < 0 ? wl.length - 1 : i; };
    if (bp.a500 !== undefined) {
      const i = at(Math.max(500, fr[0])), j = at(Math.min(720, fr[1]));
      H.push({ id: 'base|a500', row: 'base', type: 'a500', x: wl[i], y: base[i], color: NEUTRAL });
      if (wl[j] > wl[i] + 50) H.push({ id: 'base|bexp', row: 'base', type: 'bexp', x: wl[j], y: base[j], color: NEUTRAL });
    } else if (bp.offset !== undefined) {
      const i = at((fr[0] + fr[1]) / 2);
      H.push({ id: 'base|offset', row: 'base', type: 'offset', x: wl[i], y: base[i], color: NEUTRAL });
    }
    return H;
  }
  const MAN_PLUGIN = {
    id: 'absManHandles',
    afterDatasetsDraw(chart) {
      if (!st.manOn || !st.manHandles || !st.manHandles.length) return;
      const xs = chart.scales.x, ys = chart.scales.y, ctx = chart.ctx, A = chart.chartArea;
      const drag = st.manDrag;
      // the dragged handle follows the pointer, also after the curves were redrawn from a server preview
      const px = h => (drag && drag.h.id === h.id && drag.cur ? drag.cur : h);
      ctx.save();
      ctx.beginPath(); ctx.rect(A.left - 10, A.top - 10, A.right - A.left + 20, A.bottom - A.top + 20); ctx.clip();
      // half-height span between the side handles of one peak
      const sides = {};
      st.manHandles.forEach(h => { if (h.type === 'side') (sides[h.row] = sides[h.row] || []).push(h); });
      Object.entries(sides).forEach(([row, hs]) => {
        if (hs.length < 2) return;
        ctx.setLineDash([4, 3]); ctx.lineWidth = 1.2; ctx.strokeStyle = hs[0].color; ctx.globalAlpha = row === st.manHotRow ? 0.9 : 0.5;
        ctx.beginPath(); ctx.moveTo(xs.getPixelForValue(px(hs[0]).x), ys.getPixelForValue(px(hs[0]).y));
        ctx.lineTo(xs.getPixelForValue(px(hs[1]).x), ys.getPixelForValue(px(hs[1]).y)); ctx.stroke();
      });
      ctx.setLineDash([]); ctx.globalAlpha = 1;
      st.manHandles.forEach(h => {
        const p = px(h), x = xs.getPixelForValue(p.x), y = ys.getPixelForValue(p.y);
        const hot = h.row === st.manHotRow || (drag && drag.h.id === h.id);
        ctx.fillStyle = h.color; ctx.strokeStyle = '#fff'; ctx.lineWidth = 2;
        ctx.beginPath();
        if (h.row === 'base') { const s = hot ? 7 : 5.5; ctx.rect(x - s, y - s, 2 * s, 2 * s); }
        else ctx.arc(x, y, h.type === 'apex' ? (hot ? 9 : 7) : (hot ? 6.5 : 5), 0, 2 * Math.PI);
        ctx.fill(); ctx.stroke();
        if (hot) { ctx.strokeStyle = '#1d1d1f'; ctx.lineWidth = 1; ctx.stroke(); }
        // arrows: which way the handle moves
        ctx.strokeStyle = 'rgba(255,255,255,0.95)'; ctx.lineWidth = 1.5; ctx.beginPath();
        const vert = h.type === 'a500' || h.type === 'bexp' || h.type === 'offset' || (h.type === 'apex' && !h.keys.shift);
        if (h.type !== 'side') { ctx.moveTo(x, y - 3.5); ctx.lineTo(x, y + 3.5); }
        if (!vert) { ctx.moveTo(x - 3.5, y); ctx.lineTo(x + 3.5, y); }
        ctx.stroke();
      });
      ctx.restore();
    }
  };
  function manNearest(chart, ox, oy) {
    if (!st.manOn || !st.manHandles) return null;
    const xs = chart.scales.x, ys = chart.scales.y;
    let best = null, bd = Infinity;
    st.manHandles.forEach(h => {
      const d = Math.hypot(ox - xs.getPixelForValue(h.x), oy - ys.getPixelForValue(h.y));
      const lim = h.type === 'apex' ? 13 : 10;
      if (d < lim && (d < bd || (d === bd && h.row === st.manHotRow))) { bd = d; best = h; }
    });
    return best;
  }
  const manCursor = h => !h ? '' : h.type === 'side' ? 'ew-resize' : (h.type === 'apex' && h.keys.shift) ? 'move' : 'ns-resize';
  function manDragTo(X, Y) {
    const d = st.manDrag, h = d.h, v0 = d.v0;
    // the handle moves by the pointer's movement (no jump when it was grabbed off-centre)
    X = h.x + (X - d.p0.x); Y = h.y + (Y - d.p0.y);
    const n = st.fitSel, m = st.adjMethod;
    let cx = h.x, cy = h.y;
    if (h.type === 'apex') {
      const den = h.y - h.b;
      if (h.keys.height) { setManSlider(h.keys.amp, Math.max(0, Y - h.b)); cy = Math.max(h.b, Y); }   // a free band's height is its peak
      else if (h.keys.amp && den > 1e-9) { setManSlider(h.keys.amp, v0[h.keys.amp] * Math.max(0, Y - h.b) / den); cy = Math.max(h.b, Y); }
      if (h.keys.shift) { setManSlider(h.keys.shift, v0[h.keys.shift] + (X - h.x)); cx = X; }
    } else if (h.type === 'side') {
      const den = Math.abs(h.x - h.xc);
      if (den > 1e-6) setManSlider(h.keys.width, v0[h.keys.width] * Math.abs(X - h.xc) / den);
      cx = X;
    } else if (h.type === 'a500') {
      setManSlider('a500', h.y > 1e-9 ? v0.a500 * Math.max(0, Y) / h.y : Math.max(0, Y)); cy = Math.max(0, Y);
    } else if (h.type === 'bexp') {
      const a = parseFloat((manSlider('a500') || {}).value);
      if (Y > 0 && a > 0) setManSlider('b', -Math.log(Y / a) / Math.log(h.x / 500));
      cy = Y;
    } else if (h.type === 'offset') { setManSlider('offset', v0.offset + (Y - h.y)); cy = Y; }
    d.cur = { x: cx, y: cy };
    $('abs-man-discard').disabled = false;
    if (st.charts.fit) st.charts.fit.draw();
    scheduleManual(n, m);
  }
  function wireManualDrag() {
    const cv = $('abs-fit-chart');
    cv.addEventListener('pointerdown', e => {
      const ch = st.charts.fit; if (!ch || !st.manOn) return;
      const h = manNearest(ch, e.offsetX, e.offsetY); if (!h) return;
      e.preventDefault();
      const v0 = {};
      [...Object.values(h.keys || {}), 'a500', 'b', 'offset'].forEach(k => { const el = manSlider(k); if (el) v0[k] = parseFloat(el.value); });
      st.manDrag = { h, v0, cur: null, p0: { x: ch.scales.x.getValueForPixel(e.offsetX), y: ch.scales.y.getValueForPixel(e.offsetY) } };
      manHot(h.row);
      try { cv.setPointerCapture(e.pointerId); } catch (err) { /* capture is optional */ }
      cv.style.cursor = h.type === 'side' ? 'ew-resize' : 'grabbing';
    });
    cv.addEventListener('pointermove', e => {
      const ch = st.charts.fit; if (!ch || !st.manOn) { cv.style.cursor = ''; return; }
      if (!st.manDrag) { const h = manNearest(ch, e.offsetX, e.offsetY); cv.style.cursor = manCursor(h); manHot(h ? h.row : null); return; }
      e.preventDefault();
      manDragTo(ch.scales.x.getValueForPixel(e.offsetX), ch.scales.y.getValueForPixel(e.offsetY));
    });
    const end = () => { if (!st.manDrag) return; st.manDrag = null; cv.style.cursor = ''; if (st.charts.fit) st.charts.fit.draw(); };
    cv.addEventListener('pointerup', end);
    cv.addEventListener('pointercancel', end);
    // the handles are on while the manual box is open; closing it drops an unapplied preview
    if (window.jQuery) jQuery('#abs-man-box').on('shown.bs.collapse', () => { st.manOn = true; st.manYMax = null; renderFit({ preview: true }); });
    if (window.jQuery) jQuery('#abs-man-box').on('hidden.bs.collapse', () => { st.manOn = false; st.manDrag = null; if (st.manPreview) discardManual(); else renderFit({ preview: true }); });
  }
  function manualParams(n, m) {
    const res = st.results.whole; const r = (res.samples[n] || {})[m];
    const val = k => { const el = manSlider(k); return el ? parseFloat(el.value) : undefined; };
    const prm = { method: m, baseline: {} };
    const bp = r.baseline_params || {};
    if (bp.a500 !== undefined) prm.baseline = { a500: val('a500'), b: val('b') };
    else if (bp.offset !== undefined) prm.baseline = { offset: val('offset') };
    if (m === 'nnls') prm.amounts = Object.fromEntries(Object.keys(r.components).map(p => [p, val(`amt:${p}`)]));
    else if (r.shape_params) prm.shapes = Object.fromEntries(Object.keys(r.shape_params).map(p => [p, { amplitude: val(`amp:${p}`), shift: val(`sh:${p}`), width: val(`wd:${p}`) }]));
    else prm.bands = (r.bands || []).map((b, i) => ({ pigment: b.pigment, height: val(`bh:${i}`), centre: val(`bc:${i}`), fwhm: val(`bf:${i}`) }));
    return prm;
  }
  // one request in flight; while it runs, the latest slider state waits and is sent next
  function scheduleManual(n, m) {
    clearTimeout(st.manTimer);
    st.manTimer = setTimeout(() => {
      st.manNext = { n, m, prm: manualParams(n, m) };
      if (!st.manReq) runManual();
    }, 90);
  }
  function manualBody(n, prm) {
    const sp = st.spectra.whole;
    const settings = { ...specBody('whole').settings, ...(st.adjSet[n] || {}) };
    if (settings.band_mode === 'free' && st.bands) settings.bands = pigmBands(st.bands); else delete settings.bands;
    if (prm.bands) settings.band_mode = 'free';
    return { sample: n, params: prm, settings,
      spectra: { wavelength: sp.wavelength, samples: { [n]: sp.samples[n] }, blanks: sp.blanks || {}, metadata: {}, files: {} } };
  }
  async function runManual() {
    const job = st.manNext; st.manNext = null; if (!job) return;
    st.manReq = job;
    $('abs-man-msg').textContent = 'Evaluating…';
    try {
      const j = await postJSON('/api/absorption_manual', manualBody(job.n, job.prm));
      const r = (j.samples[job.n] || {})[job.m];
      if (r && $('abs-fit-sample').value === job.n && $('abs-fit-method').value === job.m) {
        st.manPreview = { n: job.n, m: job.m, r, prm: job.prm };
        $('abs-man-r2').textContent = `R² ${fmt(r.fit.r2, 5)}` + (r.ratios ? ' · ' + (st.results.whole.ratio_keys || Object.keys(r.ratios)).filter(k => k in r.ratios).slice(0, 3).map(k => `${k} ${fmt(r.ratios[k])}`).join(' · ') : '');
        $('abs-man-apply').disabled = false;
        renderFit({ preview: true });
      }
      $('abs-man-msg').textContent = '';
    } catch (e) { $('abs-man-msg').textContent = e.message; }
    finally { st.manReq = null; if (st.manNext) runManual(); }
  }
  function applyManual() {
    const pv = st.manPreview; const res = st.results.whole; if (!pv || !res) return;
    (res.samples[pv.n] = res.samples[pv.n] || {})[pv.m] = pv.r;
    (st.manual[pv.n] = st.manual[pv.n] || {})[pv.m] = pv.prm;
    st.manPreview = null;
    $('abs-man-msg').textContent = 'Applied: the sample is marked manual.';
    afterSampleChange();
  }
  function discardManual() { st.manPreview = null; renderFit(); }
  // after a batch refit: evaluate the stored manual values again with the current settings
  async function reapplyManual(n) {
    const res = st.results.whole;
    for (const [m, prm] of Object.entries(st.manual[n] || {})) {
      try {
        const j = await postJSON('/api/absorption_manual', manualBody(n, prm));
        if ((j.samples[n] || {})[m]) (res.samples[n] = res.samples[n] || {})[m] = j.samples[n][m];
      } catch (e) { delete st.manual[n][m]; showError(`${n}: manual values dropped (${e.message}).`); }
    }
    if (st.manual[n] && !Object.keys(st.manual[n]).length) delete st.manual[n];
  }

  function renderFitSummary() {
    const res = st.results.whole; if (!res || !res.fitted) return;
    const m = methodOf(res);
    const names = sampleNames(res).filter(n => (st.include.whole || new Set()).has(n));
    const rows = names.map(n => ({ n, r: (res.samples[n] || {})[m], flag: flagOf((res.samples[n] || {})[m], n) }));
    const bad = rows.filter(x => x.flag !== 'ok');
    let alert = '';
    if (st.fitStale) alert += '<div class="alert alert-info py-2 small mb-2"><i class="fa fa-refresh mr-1"></i>Settings changed since the last fit: click <strong>Refit all samples</strong> to apply them.</div>';
    if (bad.length) alert += `<div class="alert alert-warning py-2 small mb-2"><i class="fa fa-exclamation-triangle mr-1"></i>${bad.length} sample(s) to check ` +
      `(R² below ${R2_FLAG} or a failed fit): ${bad.map(x => esc(x.n)).join(', ')}. Click <strong>Adjust</strong> to review.</div>`;
    const mis = (res.qc || []).filter(f => f.code === 'RESIDUAL_PATTERN' && names.includes(f.sample)).map(f => f.sample);
    if (mis.length) alert += `<div class="alert alert-warning py-2 small mb-2"><i class="fa fa-exclamation-triangle mr-1"></i>${mis.length} sample(s) with a systematic misfit at 600–700 nm: ` +
      `${mis.map(esc).join(', ')}. A pigment may be missing in the model, the selected organism may not apply, or the wavelength scale may be shifted; the pigment amounts and ratios are not reliable.</div>`;
    const lim = rows.filter(x => atLimit(x.r)).length;
    if (lim) alert += `<div class="small text-muted mb-2"><i class="fa fa-info-circle mr-1"></i>${lim} of ${rows.length} fits have a band shift or width at its ` +
      'constraint limit (marked <em>at limit</em>). This is common with the 1× constraints and harmless when R² is high; if a fit looks poor, ' +
      'choose relaxed constraints (or move that band in the chips), then refit.</div>';
    const nu = rows.filter(x => x.flag === 'unfitted').length;
    if (nu) alert += `<div class="alert alert-secondary py-2 small mb-2"><i class="fa fa-stop-circle mr-1"></i>${nu} sample(s) not fitted (stopped): click <strong>Refit all samples</strong> to fit them.</div>`;
    $('abs-fit-flagged').innerHTML = alert;
    $('abs-fit-details-count').textContent = `(${names.length - nu} fitted with ${methodLabel(m, res)}${bad.length - nu ? ', ' + (bad.length - nu) + ' to check' : ''})`;
    const badge = r => !r ? '<span class="badge badge-danger">failed</span>'
      : `<span class="badge ${r.fit.r2 >= R2_FLAG ? 'badge-success' : 'badge-warning text-dark'}">${fmt(r.fit.r2, 4)}</span>`;
    const status = { ok: '<span class="badge badge-success"><i class="fa fa-check"></i> OK</span>',
      check: '<span class="badge badge-warning text-dark"><i class="fa fa-exclamation-triangle"></i> Check fit</span>',
      failed: '<span class="badge badge-danger">failed</span>', unfitted: '<span class="badge badge-secondary">not fitted</span>' };
    const shapes = m === 'gaussian' && rows.some(x => x.r && x.r.shape_params);
    let h = '<thead class="thead-light"><tr><th>Sample</th><th>Group</th><th title="Coefficient of determination of the fit">R²</th><th title="Root-mean-square residual (absorbance)">RMSE</th>' +
      (m === 'gaussian' ? (shapes ? '<th title="Shift of each pigment shape relative to its reference spectrum">Shifts (nm)</th>' : '<th>Band centres (nm)</th>') : '') + '<th>Status</th><th></th></tr></thead><tbody>';
    rows.forEach(({ n, r, flag }) => {
      h += `<tr data-name="${esc(n)}"><td>${esc(n)}</td><td>${esc(groupOf('whole', res, n)) || '<span class="text-muted">—</span>'}</td><td>${badge(r)}</td><td>${r ? fmt(r.fit.rmse, 3) : ''}</td>` +
        (m === 'gaussian' ? `<td class="small">${!r ? '' : r.shape_params ? Object.entries(r.shape_params).map(([p, v]) => `<span class="text-muted">${esc(LABELS[p] || p)}</span> ${fmt(v.shift, 2)}`).join(' · ')
          : (r.bands || []).map(b => `<span class="text-muted">${esc(b.pigment)}</span> ${Math.round(b.centre)}`).join(' · ')}</td>` : '') +
        `<td>${status[flag]}${atLimit(r) ? ' <span class="badge badge-light border" title="A band centre or width sits at its constraint limit">at limit</span>' : ''}${r && r.manual ? ' <span class="badge badge-dark" title="Values set with the sliders, not a least-squares fit">manual</span>' : ''}${ownSettings(n) ? ' <span class="badge badge-info" title="Fitted with its own settings (Adjust panel)">adjusted</span>' : ''}</td>` +
        `<td><button class="btn btn-sm btn-outline-secondary py-0 px-1 abs-adjust-btn">Adjust</button></td></tr>`;
    });
    $('abs-fit-table-all').innerHTML = h + '</tbody>';
    $('abs-fit-table-all').querySelectorAll('.abs-adjust-btn').forEach(b => b.addEventListener('click', () => showSample(b.closest('tr').dataset.name)));
  }

  function showSample(n) {
    $('abs-fit-sample').value = n; renderFit();
    $('abs-fit-detail').scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  function buildThumbs() {
    const res = st.results.whole;
    const names = sampleNames(res).filter(n => (st.include.whole || new Set()).has(n));
    const m = methodOf(res);
    $('abs-fit-thumbs').innerHTML = names.map(n => {
      const r = (res.samples[n] || {})[m]; const f = flagOf(r, n);
      const cls = f === 'ok' ? 'badge-success' : f === 'failed' ? 'badge-danger' : f === 'unfitted' ? 'badge-secondary' : 'badge-warning text-dark';  // same colours as the table
      return `<div class="col-6 col-md-4 col-lg-3 mb-2"><div class="card abs-thumb${n === st.fitSel ? ' active' : ''}" data-name="${esc(n)}" role="button" tabindex="0" title="Inspect or adjust ${esc(n)}">` +
        `<div class="small text-truncate">${esc(n)} <span class="badge ${cls}" style="font-size:.65rem">${r ? 'R² ' + fmt(r.fit.r2, 4) : f === 'unfitted' ? 'not fitted' : 'failed'}</span></div>` +
        `<canvas width="260" height="120" aria-label="Fit of ${esc(n)}" role="img"></canvas></div></div>`;
    }).join('');
    $('abs-fit-thumbs').querySelectorAll('.abs-thumb').forEach(t => {
      t.addEventListener('click', () => showSample(t.dataset.name));
      t.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); showSample(t.dataset.name); } });
    });
  }

  // small canvases (not Chart.js: dozens of charts would be slow): measured, fit, pigment contributions
  function drawThumbs() {
    const res = st.results.whole; if (!res || !res.fitted) return;
    buildThumbs();
    const m = methodOf(res); const wl = res.wavelength;
    const common = $('abs-thumb-common').checked;
    const all = sampleNames(res).map(n => (res.samples[n] || {})[m]).filter(Boolean);
    const gmax = Math.max(...all.map(r => Math.max(...r.observed.filter(isNum))));
    document.querySelectorAll('.abs-thumb').forEach(t => {
      const r = (res.samples[t.dataset.name] || {})[m]; if (!r) return;
      const cv = t.querySelector('canvas'); const ctx = cv.getContext('2d');
      const W = cv.width, H = cv.height, pad = 4;
      const ymax = (common ? gmax : Math.max(...r.observed.filter(isNum))) * 1.1 || 1;
      const X = i => pad + (W - 2 * pad) * (wl[i] - wl[0]) / (wl[wl.length - 1] - wl[0]);
      const Y = v => H - pad - (H - 2 * pad) * Math.max(0, v) / ymax;
      ctx.clearRect(0, 0, W, H);
      if (res.fit_range && res.fit_range[0] > wl[0]) {
        const xr = pad + (W - 2 * pad) * (res.fit_range[0] - wl[0]) / (wl[wl.length - 1] - wl[0]);
        ctx.fillStyle = 'rgba(138,148,160,0.14)'; ctx.fillRect(pad, pad, xr - pad, H - 2 * pad);
      }
      const line = (y, color, width, dash) => { ctx.beginPath(); ctx.setLineDash(dash || []); ctx.strokeStyle = color; ctx.lineWidth = width;
        y.forEach((v, i) => { if (!isNum(v)) return; i ? ctx.lineTo(X(i), Y(v)) : ctx.moveTo(X(i), Y(v)); }); ctx.stroke(); };
      Object.entries(r.components).forEach(([k, y]) => line(y.map((v, i) => v + r.baseline[i]), COLORS[k.split('_')[0]] || NEUTRAL, 1.2));
      line(r.baseline, NEUTRAL, 1, [3, 2]);
      line(r.observed, '#1d1d1f', 1.6);
      line(r.fitted, '#d6455d', 1.2, [4, 2]);
    });
  }

  // ──────────────────────────────────────────────────────────── pigments tab
  function renderParamSelect(mode) {
    const res = st.results[mode]; const sel = $('abs-param'); const cur = sel.value;
    const ps = params(mode, res);
    sel.innerHTML = ps.map(p => `<option value="${esc(p.key)}">${esc(p.label)}${p.unit ? ' (' + esc(p.unit) + ')' : ''}</option>`).join('');
    sel.value = ps.some(p => p.key === cur) ? cur : ps[0].key;
    renderUnitsNote(mode);
  }
  function renderUnitsNote(mode) {
    const res = st.results[mode];
    const note = mode === 'whole'
      ? (massBasis(res) ? `Ratios are mass ratios. Concentrations are uncalibrated estimates, because the in vivo absorption coefficients of the pigments differ between strains and conditions; they refer to ${cellBasis(res)}. Dilution and path length are entered per sample in the Data & QC tab.`
                        : 'Parametric library: amounts are band areas (absorbance × nm) and ratios are area ratios, comparable between samples but not mass ratios.')
      : null;
    if (note) $('abs-units-note').textContent = note;
    else $('abs-units-note').innerHTML = equationNote(res);
  }

  // extract modes: volumes, dilution and path length behind the culture concentrations, and which of them were assumed
  const VOLUME_WORDS = [['culture_ml', 'culture volume', ' mL'], ['solvent_ml', 'solvent volume', ' mL'], ['dilution', 'dilution', ''], ['path_cm', 'path length', ' cm']];
  function volumeInfo(res) {
    const ns = sampleNames(res); let nAssumed = 0;
    const parts = VOLUME_WORDS.map(([k, label, unit]) => {
      const v = ns.map(n => (res.samples[n].settings || {})[k]).filter(isNum); if (!v.length) return '';
      const lo = Math.min(...v), hi = Math.max(...v);
      const a = ns.filter(n => (res.samples[n].assumed || []).includes(k)).length; nAssumed += a;
      return `${label} ${fmt(lo)}${lo === hi ? '' : '–' + fmt(hi)}${unit}` + (a ? (a === ns.length ? ' (assumed)' : ` (assumed for ${a} of ${ns.length} samples)`) : '');
    }).filter(Boolean);
    return { text: parts.join(', '), nAssumed };
  }
  function renderVolumeBanner(mode, res) {
    const el = $('abs-vol-banner'); el.style.display = mode === 'whole' ? 'none' : '';
    if (mode === 'whole') { el.innerHTML = ''; return; }
    const v = volumeInfo(res);
    el.className = `alert ${v.nAssumed ? 'alert-warning' : 'alert-light border'} small py-2 mb-2`;
    const link = t => `<a href="#tab-data" class="abs-goto" data-tab="#abs-data-link">${t}</a>`;
    el.innerHTML = `<i class="fa ${v.nAssumed ? 'fa-exclamation-triangle' : 'fa-flask'} mr-1" aria-hidden="true"></i><strong>Culture concentrations</strong> were calculated with: ${esc(v.text)}. ` +
      (v.nAssumed ? `Assumed values were not entered; if they are wrong, the concentrations per mL of culture are wrong by the same proportion. ${link('Enter the volumes')} (Data &amp; QC tab). ` +
        '<button type="button" class="btn btn-sm btn-outline-dark py-0 ml-1" id="abs-vol-confirm">These values are correct</button>' : link('Change'));
    if (v.nAssumed) $('abs-vol-confirm').addEventListener('click', () => {
      const ss = st.sampleSettings[mode] = st.sampleSettings[mode] || {};
      sampleNames(res).forEach(n => { ss[n] = { ...(res.samples[n].settings || {}), ...(ss[n] || {}) }; });
      rerun(mode);
    });
  }

  // extract modes: the equations as used (from the server, written from the coefficients) + where they come from
  // the papers of the extract equation: short citation when it is in the registry
  function eqCite(res) {
    const src = (res.equation_info || {}).sources;
    if (src) return src.map(s => cite(s.ref) + (s.for ? ` (${esc(s.for)})` : '')).join(', ');
    const key = Object.keys(REFS).find(k => REFS[k].doi === (res.equation_info || {}).doi);
    return key ? cite(key) : esc(res.equation || '');
  }
  const solventText = res => { const l = res.equation_info.solvent_label; return /^[A-Z][a-z]/.test(l) ? l[0].toLowerCase() + l.slice(1) : l; };
  function equationNote(res) {
    const e = res.equation_info;
    if (!e) return `Equation: ${esc(res.equation || '')}`;
    return `<span class="abs-eq">Equation: ${e.formulas.map(esc).join('; ')}</span> ` +
      `(${esc(e.unit_note)}; ${esc(e.turbidity)}). Culture concentration = extract concentration × ` +
      'dilution × solvent volume / culture volume / path length (volumes in the Data &amp; QC tab).' +
      (e.solvent_label ? ` Solvent: ${esc(e.solvent_label)}. ${esc(e.note)}` : '');
  }

  const natural = (a, b) => a.localeCompare(b, undefined, { numeric: true });
  // assigned groups first (sorted), then every ungrouped sample on its own: [[label, [samples], isGroup]]
  function groupsOrdered(mode, res) {
    const out = new Map(); const single = [];
    sampleNames(res).forEach(n => { const g = groupOf(mode, res, n);
      if (!g) { single.push(n); return; }
      if (!out.has(g)) out.set(g, []); out.get(g).push(n); });
    return [...[...out.entries()].sort((a, b) => natural(a[0], b[0])).map(([g, ns]) => [g, ns, true]),
            ...single.sort(natural).map(n => [n, [n], false])];
  }
  // export rows: ungrouped samples are summarised as "Ungrouped" (export standard)
  function exportGroups(mode, res) {
    const out = new Map();
    sampleNames(res).forEach(n => { const g = groupOf(mode, res, n) || 'Ungrouped'; if (!out.has(g)) out.set(g, []); out.get(g).push(n); });
    return [...out.entries()].sort((a, b) => (a[0] === 'Ungrouped') - (b[0] === 'Ungrouped') || natural(a[0], b[0]));
  }

  // group mean ± SD of the selected parameter: one function for the chart and its figure
  function pigmentStats(mode) {
    const res = st.results[mode];
    const ps = params(mode, res); const key = $('abs-param').value;
    const p = ps.find(x => x.key === key) || ps[0];
    const groups = groupsOrdered(mode, res);
    const stats = groups.map(([g, ns]) => ({ g, ns, ...groupStats(ns.map(n => value(mode, res, n, p.key))) }));
    return { ps, p, groups, stats };
  }

    const meanSD = s => (s.n > 1 ? `${fmt(s.mean)} ± ${fmt(s.sd)}` : fmt(s.mean));
  // bars = mean ± SD (groupStats: sample SD, n - 1), dots = replicates; one colour per bar. A single sample is one value:
  // no error bar and no dot
  function barChart(key, canvas, mode, p, stats, colors, points, label) {
    const res = st.results[mode];
    destroy(key);
    const ds = [{ type: 'barWithErrorBars', label: label || `${p.label} mean ± SD`,
      data: stats.map(s => (s.n > 1 ? { y: s.mean, yMin: s.mean - s.sd, yMax: s.mean + s.sd } : { y: s.mean })),
      backgroundColor: colors.map(c => c + '99'), borderColor: colors, borderWidth: 1, borderRadius: 4, borderSkipped: 'bottom',
      errorBarColor: '#1d1d1f', errorBarWhiskerColor: '#1d1d1f' }];
        if (points && stats.some(s => s.n > 1)) {
      ds.push({ type: 'scatter', label: 'Replicates', data: stats.flatMap((s, i) => (s.n > 1 ? s.ns : []).map(n => ({ x: i, y: value(mode, res, n, p.key), name: n })).filter(d => isNum(d.y))),
        backgroundColor: '#1d1d1f', borderColor: '#fff', borderWidth: 2, pointRadius: 4.5, xAxisID: 'xs' });
    }
    st.charts[key] = new Chart(canvas, {
      type: 'barWithErrorBars', data: { labels: stats.map(s => s.g), datasets: ds },
      options: { responsive: true, maintainAspectRatio: false, animation: false,
        plugins: { legend: { display: !!label, labels: { boxWidth: 12 } },
          tooltip: { callbacks: { label: c => c.dataset.type === 'scatter' ? `${c.raw.name}: ${fmt(c.raw.y)}` :
            `${stats[c.dataIndex].g}: ${meanSD(stats[c.dataIndex])}${stats[c.dataIndex].n > 1 ? ` (n = ${stats[c.dataIndex].n})` : ''}` } } },
        scales: { x: { grid: { display: false } },
                  xs: { type: 'linear', display: false, min: -0.5, max: stats.length - 0.5, offset: false },
                  y: { beginAtZero: true, grace: '10%', title: { display: true, text: axisLabel(p).split('\n') }, grid: { color: '#eef0f2' } } } },
    });
  }

  // mean ± SD table of the assigned groups (Pigments tab and Groups tab)
  function groupTableHTML(mode, ps, groups) {
    const res = st.results[mode];
    let gt = '<thead><tr><th>Group</th><th>n</th>' + ps.map(x => `<th>${esc(x.label)} mean ± SD${x.unit ? '<br><span class="text-muted font-weight-normal">' + esc(x.unit).replace(', ', ',<br>') + '</span>' : ''}${validBadge(mode, res, x.key, true)}</th>`).join('') + '</tr></thead><tbody>';
    groups.filter(x => x[2]).forEach(([g, ns]) => {
      gt += `<tr><td>${esc(g)}</td><td>${ns.length}</td>` + ps.map(x => { const s = groupStats(ns.map(n => value(mode, res, n, x.key))); return `<td>${meanSD(s)}</td>`; }).join('') + '</tr>';
    });
    return gt + '</tbody>';
  }

  function renderPigments(mode) {
    const res = st.results[mode]; if (!res) return;
    const empty = mode === 'whole' && !res.fitted;
    $('abs-p-empty').style.display = empty ? '' : 'none';
    $('abs-p-empty').innerHTML = empty ? '<i class="fa fa-info-circle mr-1"></i>No pigments yet: run the deconvolution in the ' +
      '<a href="#tab-fit" class="abs-goto" data-tab="#abs-fit-link">Deconvolution</a> tab first.' : '';
    ['abs-pig-controls', 'abs-pig-body'].forEach(id => { $(id).style.display = empty ? 'none' : ''; });
    $('abs-source-note').style.display = empty ? 'none' : '';
    $('abs-source-note').innerHTML = empty ? '' : sourceNote(mode, res);
    renderVolumeBanner(mode, res); renderGeometryNote(mode, res); renderCalibNote(mode, res, empty);
    if (empty) { destroy('grp'); $('abs-p-validation').textContent = ''; return; }
    const { ps, p, groups, stats } = pigmentStats(mode);
    const ratio = p.key.startsWith('ratio:') ? p.key.slice(6) : null;
    $('abs-p-validation').innerHTML = mode === 'whole' && ratio ? `<strong>${esc(ratio)}</strong> ${validBadge(mode, res, p.key)} ${esc(validity(res, ratio).title)}` : '';
    const grouped = groups.some(x => x[2]);
        const reps = stats.some(s => s.n > 1);
    $('abs-show-points').disabled = !reps;
    $('abs-show-points').parentElement.title = reps ? '' : 'No replicates: assign samples to groups in the Groups tab first';
    const color = p.color || '#3b7dd8';
    barChart('grp', $('abs-group-chart'), mode, p, stats, stats.map(() => color), $('abs-show-points').checked,
      grouped ? `${p.label} mean ± SD (single samples: value)` : `${p.label}, one value per sample`);
    // tables
    const names = sampleNames(res);
    const m = mode === 'whole' ? methodOf(res) : null;
    const canR = mode === 'whole' && hasRanges(res); const withR = canR && showRange();
    $('abs-range-wrap').style.display = mode === 'whole' ? '' : 'none';
    $('abs-show-range').disabled = !canR;
    $('abs-range-note').style.display = mode === 'whole' ? '' : 'none';
    $('abs-range-note').textContent = canR ? 'Small numbers: fit uncertainty (95% range) of each sample. It includes noise and the choice of the scattering background, but not errors of the absorption coefficients; a narrow range does not indicate an accurate value.'
      : 'Fit uncertainty is available for the fit with reference spectra and a power-law scattering baseline.';
    let h = '<thead><tr><th title="Set in the Groups tab">Group</th><th>Sample</th>' + ps.map(x => `<th>${esc(x.label)}${x.unit ? '<br><span class="text-muted font-weight-normal">' + esc(x.unit).replace(', ', ',<br>') + '</span>' : ''}${validBadge(mode, res, x.key, true)}</th>`).join('') + '<th>QC</th></tr></thead><tbody>';
    groups.forEach(([g, ns, isG]) => ns.forEach(n => {
      h += `<tr><td>${isG ? esc(g) : '<span class="text-muted">—</span>'}</td><td>${esc(n)}</td>` + ps.map(x => `<td>${fmt(value(mode, res, n, x.key, m))}${withR ? rangeHTML(fitRange(mode, res, n, x.key, m)) : ''}</td>`).join('') + `<td class="small">${esc(qcNote(res, n))}</td></tr>`;
    }));
    $('abs-result-table').innerHTML = h + '</tbody>';
    $('abs-group-table').innerHTML = grouped ? groupTableHTML(mode, ps, groups) : '';
    void names;
  }

  // where the numbers come from (Pigments & ratios tab)
  function sourceNote(mode, res) {
    const s = res.settings || {};
    if (mode !== 'whole') return `<i class="fa fa-calculator mr-1"></i>Values from the <strong>extract equations</strong> (no deconvolution): ${eqCite(res)}`;
    const m = methodOf(res);
    const pigs = (res.pigments_model || []).map(p => LABELS[p] || p).join(', ');
    const how = m === 'nnls' ? 'fit with the reference spectra of the pigments' : (s.band_mode === 'free' ? 'free Gaussian bands' : 'Gaussian pigment shapes');
    return `<i class="fa fa-area-chart mr-1"></i>Values from the <strong>deconvolution</strong> of the whole-cell spectra (Deconvolution tab): ${esc(how)}, ` +
      `reference spectra ${esc(LIB_LABEL[res.library.name] || res.library.name)}, pigments ${esc(pigs)}, ${s.range[0]}–${s.range[1]} nm. ` +
      (massBasis(res) ? '' : 'Generic bands give relative band areas: ratios are area ratios, not mass ratios.');
  }

  function isActive(paneId) { const el = $(paneId); return !!el && el.classList.contains('active'); }

  // Style follows the group (entity), in the fixed order of all groups of the result, so filters and
  // difference spectra never repaint the survivors. ≤ 8 groups: one hue each. More groups named
  // "<condition> <phase>" with ≤ 8 conditions and ≤ 4 phases: hue by condition, dash/marker by phase.
  // Otherwise neutral (use the legend to pick groups).
  // ── series colours: same scheme as OJIP / light curves (sampleColor, groupColor, subGroupColor) ──
  // default: <= 7 series -> the fixed group hues, more -> hues spread over 0-320 deg; samples of a group
  // share its hue in lighter/darker shades. Other schemes = the OJIP publication palettes.
  // Always #rrggbb (the figure endpoint accepts only hex).
  const GROUP_HUES = [210, 30, 120, 270, 60, 180, 330];
  const SCHEMES = {
    colorblind: ['#0072B2', '#E69F00', '#009E73', '#CC79A7', '#56B4E9', '#D55E00', '#F0E442', '#000000'],
    paired: ['#1f77b4', '#aec7e8', '#ff7f0e', '#ffbb78', '#2ca02c', '#98df8a', '#d62728', '#ff9896'],
    grayscale: ['#111111', '#444444', '#777777', '#aaaaaa', '#cccccc'],
  };
  function hslHex(h, sat, l) {
    sat /= 100; l /= 100;
    const k = n => (n + h / 30) % 12, a = sat * Math.min(l, 1 - l);
    const f = n => Math.round(255 * (l - a * Math.max(-1, Math.min(k(n) - 3, 9 - k(n), 1)))).toString(16).padStart(2, '0');
    return `#${f(0)}${f(8)}${f(4)}`;
  }
  function shadeHex(hex, t) {  // t in [-1, 1]: < 0 darker, > 0 towards white
    const c = [1, 3, 5].map(i => parseInt(hex.slice(i, i + 2), 16));
    return '#' + c.map(v => Math.round(t > 0 ? v + (255 - v) * t : v * (1 + t)).toString(16).padStart(2, '0')).join('');
  }
  function colourScheme() { return ($('abs-colours') || {}).value || 'default'; }
  function colourMap(mode) {
    const res = st.results[mode]; const units = res ? groupsOrdered(mode, res) : [];
    // curves not in the results (e.g. the blank) still get their own hue: never fall back to grey
    const known = new Set(units.flatMap(u => u[1]));
    Object.keys((st.spectra[mode] || {}).samples || {}).forEach(n => { if (!known.has(n)) units.push([n, [n], false]); });
    const scheme = SCHEMES[colourScheme()]; const n = units.length;
    const unit = {}, sample = {};
    units.forEach(([label, ns, isGroup], i) => {
      let base, shade;
      if (scheme) {
        base = scheme[i % scheme.length];
        shade = (j, k) => k < 2 ? base : shadeHex(base, -0.35 + 0.7 * j / (k - 1));
      } else {
        const h = n <= GROUP_HUES.length ? GROUP_HUES[i] : Math.round(i / Math.max(n, 1) * 320);
        base = hslHex(h, isGroup ? 65 : 70, 42);
        shade = (j, k) => k < 2 ? base : hslHex(h, 65, Math.round(28 + j / (k - 1) * 32));
      }
      unit[label] = base;
      ns.forEach((s, j) => { sample[s] = isGroup ? shade(j, ns.length) : base; });
    });
    return { unit, sample };
  }
  function groupStyle(mode, g) { return { color: colourMap(mode).unit[g] || NEUTRAL, dash: 0 }; }
  function sampleStyle(mode, n) { return { color: colourMap(mode).sample[n] || NEUTRAL, dash: 0 }; }

  // ──────────────────────────────────────────────────────────── spectra tab
  function viewOptions() {
    return {
      scattering: $('abs-v-scatter').value, smoothing: parseInt($('abs-v-smooth').value, 10) || 0,
      normalise: $('abs-v-norm').value, normalise_nm: parseFloat($('abs-v-nm').value),
      derivative: parseInt($('abs-v-deriv').value, 10) || 0, deriv_window: parseInt($('abs-v-win').value, 10) || 15,
      average: $('abs-v-display').value !== 'individual' && hasGroups(st.mode), reference: $('abs-v-ref').value || null,
    };
  }

  function fillReferenceSelect(mode) {
    const res = st.results[mode]; const sel = $('abs-v-ref'); const cur = sel.value;
    const can = hasGroups(mode);
    $('abs-v-display').querySelectorAll('option:not([value=individual])').forEach(o => { o.disabled = !can; });
    if (!can) $('abs-v-display').value = 'individual';
    else if (!st.displayTouched) $('abs-v-display').value = 'mean';
    $('abs-v-display').title = can ? 'Means ± SD of the groups set in the Groups tab' : 'Assign groups in the Groups tab to show group means';
    const avg = can && $('abs-v-display').value !== 'individual';
    const opts = avg ? groupsOrdered(mode, res).map(([g]) => g)
                     : Object.keys(st.spectra[mode].samples).filter(n => (st.include[mode] || new Set()).has(n));
    sel.innerHTML = `<option value="">— none —</option>` + opts.map(o => `<option>${esc(o)}</option>`).join('');
    sel.value = opts.includes(cur) ? cur : '';
  }

  let viewTimer = null;
  function scheduleView(delay = 250) { clearTimeout(viewTimer); viewTimer = setTimeout(refreshView, delay); }

  async function refreshView() {
    const mode = st.mode; if (!st.results[mode]) return;
    $('abs-v-nm-wrap').style.display = $('abs-v-norm').value === 'wavelength' ? '' : 'none';
    $('abs-v-win-wrap').style.display = $('abs-v-deriv').value !== '0' ? '' : 'none';
    const seq = ++st.viewSeq;
    $('abs-v-note').textContent = 'Updating…';
    try {
      const vo = viewOptions();
      const j = await postJSON('/api/absorption_spectra_view', { ...specBody(mode), view: vo });
      if (vo.average && $('abs-v-display').value === 'both') {
        const ind = await postJSON('/api/absorption_spectra_view', { ...specBody(mode), view: { ...vo, average: false, reference: null } });
        j.replicates = j.reference ? null : ind.curves;  // replicates are not shown on difference spectra
      }
      if (seq !== st.viewSeq || mode !== st.mode) return;  // a newer request superseded this one
      renderView(mode, j);
    } catch (e) { if (seq === st.viewSeq) { $('abs-v-note').textContent = e.message; destroy('view'); delete st.view[mode]; } }
  }

  // datasets for a spectra-view response: curve, its replicates (thin, toggled with it) and its SD band.
  // only: optional Set of curve labels to draw (Groups tab: groups only)
  function curveDatasets(mode, j, only) {
    const res = st.results[mode];
    const wl = j.wavelength; const names = Object.keys(j.curves).filter(n => !only || only.has(n));
    const ds = [];
    names.forEach(n => {
      const y = j.curves[n];
      const sty = j.view.average ? groupStyle(mode, n) : sampleStyle(mode, n); const c = sty.color;
      const lw = st.figStyle.line_width;
      ds.push({ label: n, data: wl.map((w, i) => ({ x: w, y: y[i] })), borderColor: c, backgroundColor: c, borderWidth: lw + 0.2, borderDash: DASHES[sty.dash] });
      // "Means ± SD + replicates": the group's samples, thin and faint, toggled with the mean in the legend
      if (j.replicates && j.view.average) (groupsOrdered(mode, res).find(u => u[0] === n && u[2]) || [0, []])[1].forEach(r => {
        if (j.replicates[r]) ds.push({ label: r, _band: true, _rep: true, data: wl.map((w, i) => ({ x: w, y: j.replicates[r][i] })),
          borderColor: sampleStyle(mode, r).color + '8c', borderWidth: Math.max(0.5, lw * 0.5), pointRadius: 0 });
      });
      const sd = j.sd[n];
      if (sd && sd.some(v => v > 0)) {
        ds.push({ label: n + ' +SD', _band: true, data: wl.map((w, i) => ({ x: w, y: y[i] + sd[i] })), borderWidth: 0, pointRadius: 0 });
        ds.push({ label: n + ' −SD', _band: true, data: wl.map((w, i) => ({ x: w, y: y[i] - sd[i] })), borderWidth: 0, pointRadius: 0,
                  fill: '-1', backgroundColor: c + sdHex() });
      }
    });
    if (j.view.derivative || j.reference) ds.push({ label: 'zero', _band: true, data: [{ x: wl[0], y: 0 }, { x: wl[wl.length - 1], y: 0 }], borderColor: '#adb5bd', borderWidth: 1 });
    return ds;
  }
  function curveOptions(j, ds) {
    const wl = j.wavelength;
    const opt = baseOptions('Wavelength (nm)', j.y_label);
    opt.plugins.legend.display = false;  // side legend (scrollLegend)
    lineLegend(opt); xExtent(opt, wl);
    // grace pads both ends: keep 0 as the bottom for non-negative spectra (not derivatives / differences)
    if (!j.view.derivative && !j.reference && Math.min(...ds.filter(d => !d._band || d._rep).flatMap(d => d.data.map(p => p.y)).filter(isNum)) >= 0) opt.scales.y.min = 0;
    if (isNormalisedView(j)) normalisedY(opt);
    opt.plugins.legend.labels.filter = item => !ds[item.datasetIndex]._band;
    opt.plugins.tooltip.filter = item => !item.dataset._band;
    opt.plugins.tooltip.callbacks.label = c => {
      const sd = (j.sd[c.dataset.label] || [])[c.dataIndex];
      return `${c.dataset.label}: ${fmt(c.parsed.y, 4)}${isNum(sd) && sd > 0 ? ' ± ' + fmt(sd, 3) : ''}`;
    };
    return opt;
  }

  function renderView(mode, j) {
    st.view[mode] = j;
    const res = st.results[mode];
    const names = Object.keys(j.curves);
    const ds = curveDatasets(mode, j);
    destroy('view');
    st.charts.view = new Chart($('abs-v-chart'), { type: 'line', data: { datasets: ds }, options: curveOptions(j, ds) });
    scrollLegend('view', 'abs-v-chart');
    // the averaging step is already said by the caption below
    const steps = (j.log || []).filter(l => !/average/.test(l.step)).map(l => l.step.replace('_', ' ')).join(' → ');
    const nUn = j.view.average ? groupsOrdered(mode, res).filter(u => !u[2] && names.includes(u[0])).length : 0;
    const nm = j.view.average ? `${names.length - nUn} group means ± SD` + (nUn ? ` and ${nUn} ungrouped sample(s)` : '') + (j.replicates ? ', replicates drawn thin' : '')
      : `${names.length} spectra`;
    $('abs-v-note').innerHTML = esc(`${nm}${steps ? ' · ' + steps : ''}${j.reference ? ' · minus ' + j.reference : ''}${j.blank ? ' · blank ' + j.blank + ' subtracted' : ''}`) +
''
  }

  function isNormalisedView(j) { return j.view.normalise !== 'none' && !j.view.derivative && !j.reference; }

  // validation of a whole-cell ratio: does the comparison with extracts (library build report, leave-one-culture-out)
  // support it, and was the fit run as in that comparison? The verdict comes from the server (validation_summary)
  function validity(res, ratio) {
    const ref = res.reference || {}; const m = methodOf(res); const s = res.settings || {};
    const v = (((ref.validation_by_method || {})[m]) || {})[ratio];
    const no = why => ({ ok: false, label: 'not validated', title: why });
    if (!massBasis(res)) return no('Generic bands give ratios of band areas, which cannot be compared with mass ratios of extracts.');
    if (!v) return no('This ratio was not compared with extracts for the selected reference spectra.');
    const ref0 = ref.validated_settings || {};
    if (!v.loco) return no(`The Gaussian bands were tested only on the data they were derived from (in-sample r = ${fmt(v.r_min, 2)}, n = ${v.n}).`);
    const l = v.loco; const p100 = x => `${Math.round(100 * x)}%`;
    const stat = `n = ${l.n} spectra of ${l.n_cultures} cultures, r = ${l.r.toFixed(2)}` + (l.ci ? ` (95% CI ${l.ci.map(x => x.toFixed(2).replace('-', '−')).join(' to ')})` : '') +
      (isNum(l.median_dev) ? `, deviation from extracts ${p100(l.median_dev)} (median), at most ${p100(l.max_dev)}` : '');
    const test = `Leave-one-culture-out comparison with extracts of ${ref0.organism || 'the reference strain'}: ${stat}.`;
    if (!v.validated) return no(test);
    const diff = [];
    const same = (k, txt) => { if (JSON.stringify(s[k]) !== JSON.stringify(ref0[k])) diff.push(txt); };
    same('pigmentation', 'pigments in the organism'); same('baseline', 'scattering baseline'); same('range', 'fit range');
    same('cell_shape', 'cell-size correction'); same('scattering', 'scattering correction');
    if (geometry() === 'none') diff.push('no integrating sphere');
    if (diff.length) return no(`The measurement or fit differs from the validated procedure (${diff.join(', ')}). ${test}`);
    const adj = adjustedLists(res); const nAdj = new Set([...adj.own, ...adj.manual]).size;
    return { ok: true, label: 'validated', title: test + ' Not tested in other strains.' + (nAdj ? ` ${nAdj} sample(s) with own settings or manual values are not covered.` : '') };
  }
  // badge of a ratio in tables and plot headings (left out of copied tables: tableTSV)
  function validBadge(mode, res, key, line) {
    if (mode === 'whole' && key.startsWith('cal')) {
      const cal = calibOf(res); const c = cal && (cal.pigments[key.split(':')[1]] || cal.ratios[key.split(':')[1]]);
      return c ? `${line ? '<br class="abs-vbadge">' : ''}<span class="badge abs-vbadge ${c.resolves ? 'badge-info' : 'badge-warning'}" title="${esc(calText(c))}">error ${errPct(c.loo_median)}</span>` : '';
    }
    if (mode !== 'whole' || !key.startsWith('ratio:')) return '';
    const v = validity(res, key.slice(6));
    return `${line ? '<br class="abs-vbadge">' : ''}<span class="badge abs-vbadge ${v.ok ? 'badge-success' : 'badge-light border'}" title="${esc(v.title)}">${esc(v.label)}</span>`;
  }
  // "Car/Chl: validated (...)": Methods text and Info sheet
  function validityText(res) {
    return (res.ratio_keys || RATIOS).map(k => `${k}: ${validity(res, k).label}`).join('; ');
  }
  function renderGeometryNote(mode) {
    const el = $('abs-geom-note'); const g = GEOMETRY[geometry()];
    el.style.display = mode === 'whole' ? '' : 'none'; if (mode !== 'whole') return;
    el.className = g.warn ? 'alert alert-warning small py-2 mb-2' : 'small text-muted mb-2';
    el.innerHTML = (g.warn ? '<i class="fa fa-exclamation-triangle mr-1" aria-hidden="true"></i>' : '') + esc(g.text) +
      (['inside', 'outside'].includes(geometry()) ? ` (${cite('merzlyak2000')})` : '');
  }

  // ──────────────────────────────────────────────────────────── publication figures (server, matplotlib)
  // curves figure = what the chart shows (same colours, replicates thin); only: Set of curve labels to keep
  function curvesFigure(mode, j, only) {
    const res = st.results[mode];
    const names = Object.keys(j.curves).filter(n => !only || only.has(n));
    const reps = j.replicates && j.view.average ? names.flatMap(n => ((groupsOrdered(mode, res).find(u => u[0] === n && u[2]) || [0, []])[1])
      .filter(r => j.replicates[r]).map(r => ({ label: '', y: j.replicates[r], sd: null, color: sampleStyle(mode, r).color, dash: 0, thin: true }))) : [];
    return { kind: 'curves', wavelength: j.wavelength, y_label: j.y_label, zero_line: !!(j.view.derivative || j.reference),
      y_max: isNormalisedView(j) ? 1.2 : null,
      // replicates under the means only while the figure stays within the server's 200-curve limit
      curves: [...(names.length + reps.length <= 200 ? reps : []),
        ...names.map(n => { const sty = j.view.average ? groupStyle(mode, n) : sampleStyle(mode, n);
          return { label: n, y: j.curves[n], sd: j.sd[n] || null, color: sty.color, dash: sty.dash }; })] };
  }

  function figureBody(kind, btn) {
    const mode = st.mode; const res = st.results[mode];
    if (kind === 'gspectra') {
      const g = st.gview[mode]; if (!g) throw new Error('No group spectra yet: assign groups first.');
      return curvesFigure(mode, g.j, new Set(groupUnits(mode).map(u => u[0])));
    }
    if (kind === 'gparam') {
      const p = params(mode, res).find(x => x.key === btn.dataset.key); const units = groupUnits(mode);
      const stats = units.map(([g, ns]) => ({ g, ns, ...groupStats(ns.map(n => value(mode, res, n, p.key))) }));
      return { kind: 'groups', labels: stats.map(s => s.g), means: stats.map(s => s.mean), sds: stats.map(s => s.sd),
        points: $('abs-g-points').checked ? stats.map(s => (s.n > 1 ? s.ns.map(n => value(mode, res, n, p.key)).filter(isNum) : [])) : [],
        y_label: axisLabel(p), colors: units.map(([g]) => groupStyle(mode, g).color) };
    }
    if (kind === 'spectra') {
      const j = st.view[mode]; if (!j) throw new Error('Open the Spectra tab first.');
      return curvesFigure(mode, j);
    }
    if (kind === 'deconvolution') {
      const n = $('abs-fit-sample').value; const m = $('abs-fit-method').value; const r = ((res || {}).samples[n] || {})[m];
      if (!r) throw new Error('No fit for this sample: run the deconvolution first.');
      return { kind: 'deconvolution', title: n, fit_range: res.fit_range || null, result: { wavelength: res.wavelength, method: m, fit: { r2: r.fit.r2 },
        observed: r.observed, fitted: r.fitted, residual: r.residual, baseline: r.baseline, components: r.components } };
    }
    const { p, stats } = pigmentStats(mode);
    return { kind: 'groups', labels: stats.map(s => s.g), means: stats.map(s => s.mean), sds: stats.map(s => s.sd),
      points: $('abs-show-points').checked ? stats.map(s => (s.n > 1 ? s.ns.map(n => value(mode, res, n, p.key)).filter(isNum) : [])) : [],
      y_label: axisLabel(p), color: p.color || '#3b7dd8' };
  }

  async function downloadFigure(btn) {
    const kind = btn.dataset.fig, fmt = btn.dataset.fmt;
    btn.disabled = true; showError('');
    try {
      const body = { ...figureBody(kind, btn), format: fmt, style: st.figStyle };
      const r = await fetch('/api/absorption_figure', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      if (!r.ok) { const j = await r.json().catch(() => ({})); throw new Error(j.error || `Server error (${r.status})`); }
      const blob = await r.blob();
      const a = document.createElement('a'); a.href = URL.createObjectURL(blob);
      a.download = `absorption_${kind}_${stamp()}.${fmt}`; a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    } catch (e) { showError(e.message); } finally { btn.disabled = false; }
  }

  // how a sample's result was obtained (Results sheet "Fit" column, info rows, Methods text: one source)
  function fitKind(res, n, m) {
    const r = (res.samples[n] || {})[m];
    if (!r) return null;
    if (r.manual) return 'manual';
    return ownSettings(n) ? 'own settings' : 'batch';
  }
  function adjustedLists(res) {
    const m = methodOf(res); const ns = sampleNames(res);
    return { own: ns.filter(n => ownSettings(n) && res.samples[n] && Object.keys(res.samples[n]).length),
             manual: ns.filter(n => Object.values(res.samples[n] || {}).some(r => r && r.manual)),
             manualDefault: ns.filter(n => fitKind(res, n, m) === 'manual') };
  }

  // methods paragraph from the current settings: Excel "Methods" sheet and the Methods-text modal
  function methodsLines(mode) {
    const res = st.results[mode]; const whole = mode === 'whole'; const s = res.settings || {};
    const nG = new Set(Object.values(st.groups[mode] || {}).filter(Boolean)).size;
    const groups = nG ? `Replicates were assigned to ${nG} group(s); values are given as mean ± SD (sample SD, n − 1).` : '';
    if (whole) {
      const gauss = res.methods.includes('gaussian');
      const shapes = s.band_mode !== 'free';
      const free = s.freedom === 0 ? 'without position or width constraints' : `with band centres within ±${5 * (s.freedom || 1)} nm of their start values`;
      const adjL = adjustedLists(res);
      const pigs = (res.pigments_model || []).map(p => LABELS[p] || p).join(', ');
      const ord = res.methods.map(m => m === 'nnls' ? 'a non-negative least-squares fit with the in vivo reference spectra of the single pigments'
        : shapes ? 'Gaussian pigment shapes' : 'free Gaussian bands');
      return [
        `Whole-cell absorption spectra were deconvolved into the contributions of ${pigs} with ${ord.join(' and ')} between ${s.range[0]} and ${s.range[1]} nm, with a ${s.baseline === 'power_law' ? 'power-law scattering baseline a·(λ/500)^−b fitted jointly' : s.baseline + ' baseline'}; the values reported are from ${ord[0]}.`,
        gauss ? (shapes ? `For the Gaussian bands, each reference spectrum was written as a sum of Gaussian bands and fitted with one amplitude, one common shift (at most ±${s.freedom === 0 ? 60 : 5 * (s.freedom || 1)} nm) and one common width factor per pigment, with a weak prior towards the reference shape.`
          : `Gaussian bands (${pigmBands(s.bands || window.ABS_DEFAULT_BANDS || []).map(x => `${x.pigment} ${Math.round(x.centre)} nm`).join(', ')}) were fitted ${free}; optional bands were kept only when they improved the Bayesian information criterion.`) : '',
        adjL.own.length ? `${adjL.own.length} sample(s) (${adjL.own.join(', ')}) were fitted with their own settings (pigments, baseline, constraints or bands; see the Results sheet).` : '',
        adjL.manual.length ? `For ${adjL.manual.length} sample(s) (${adjL.manual.join(', ')}) the pigment amounts${shapes ? ', shifts, widths' : ''} or baseline were set manually; these values are not least-squares fits.` : '',
        `Reference library: ${res.library.name} v${res.library.version} (${res.library.units}). ${res.library.description}`,
        // every mass-specific library uses the in vivo transform modelled on Fuente et al. 2021 (invivo.py)
        massBasis(res) ? 'The in vivo reference spectra were derived from in vitro pigment spectra by a wavelength shift and Gaussian broadening that keep the area of the whole spectrum (mean weight-specific absorption) constant, following Fuente et al. (2021) Photosynth Res 147: 75–90 (doi:10.1007/s11120-020-00799-8); the Chl a Soret band was lowered relative to the red band by a fitted factor in place of an explicit package-effect calculation, and the carotenoid absorption was scaled to agree with extracts.' : '',
        massBasis(res) ? packageText(res, true) : '',
        massBasis(res) ? `Ratios are mass ratios. Pigment concentrations (µg mL⁻¹) are uncalibrated estimates, because the in vivo absorption coefficients were not calibrated for the measured strain and conditions; they refer to ${cellBasis(res)}.` : 'Pigment amounts are band areas (absorbance × nm); ratios are area ratios.',
        massBasis(res) ? `Agreement with pigment extracts of ${((res.reference || {}).validated_settings || {}).organism || 'the reference strain'} (leave-one-culture-out test): ${validityText(res)}.` +
          (res.ratio_keys || RATIOS).filter(k => validity(res, k).ok).map(k => ` ${k}: ${validity(res, k).title}`).join('') : '',
        calibOf(res) ? calibMethods(calibOf(res)) : '',
        GEOMETRY[geometry()].method,
        hasRanges(res) ? 'The fit uncertainty of each sample (95% range) was estimated from 200 refits to spectra with block-resampled residuals (blocks of 25 nm), with a power-law scattering background with and without an added constant and a scattering exponent chosen anew in each refit; the range was widened by a factor of 1.7 to reach the nominal coverage in simulated spectra. It does not include the uncertainty of the absorption coefficients and of the shapes of the reference spectra.' : '',
        groups,
        'Software: CyanoTools Absorption Spectra & Pigments (https://www.cyano.tools/absorption), built on the cyanospectra library (T. Danišová, https://github.com/teridan28/AI-agents/tree/main).',
      ].filter(Boolean);
    }
    return [
      mode === 'chl_car' && res.equation_info ? `Pigments were extracted in ${solventText(res)} and quantified spectrophotometrically with the equations for this solvent, which apply to organisms containing Chl a as the only chlorophyll.` : '',
      `Pigments were calculated with: ${res.equation}`,
      res.equation_info ? `Equations: ${res.equation_info.formulas.join('; ')} (${res.equation_info.unit_note}).${res.equation_info.note ? ' ' + res.equation_info.note : ''}` : '',
      `Turbidity correction: ${s.turbidity === 'none' ? 'none' : 'absorbance at ' + s.turbidity + ' nm subtracted'}.`,
      s.chl_correction === 'lauceri2018' && mode === 'pbs' ? 'The absorbances at 620 and 652 nm were corrected for Chl a with the absorbance at 675 nm (Lauceri et al. 2018; derived from extracts of Microcystis, not tested on other strains).' : '',
      `Culture concentration = extract concentration × dilution × solvent volume / culture volume / path length, with ${volumeInfo(res).text}.`,
      groups,
      'Software: CyanoTools Absorption Spectra & Pigments (https://www.cyano.tools/absorption).',
    ].filter(Boolean);
  }

  function showMethods() {
    const mode = st.mode; if (!st.results[mode]) { showError('Analyse some spectra first.'); return; }
    if (mode === 'whole' && !st.results.whole.fitted) { showError('Run the deconvolution first (Deconvolution tab).'); return; }
    $('abs-methods-text').value = methodsLines(mode).join('\n\n');
    if (window.jQuery) jQuery('#abs-methods-modal').modal('show');
  }

  // copy a results table as TSV (paste into Excel); "Copied!" feedback as in the OJIP / 77 K tools
  async function copyText(text, btn) {
    try { await navigator.clipboard.writeText(text); }
    catch (e) { const t = document.createElement('textarea'); t.value = text; document.body.appendChild(t); t.select(); document.execCommand('copy'); t.remove(); }
    if (btn) { const h = btn.innerHTML; btn.innerHTML = '<i class="fa fa-check mr-1"></i>Copied!'; setTimeout(() => { btn.innerHTML = h; }, 1500); }
  }
  function tableTSV(id) {
    return [...$(id).querySelectorAll('tr')].map(tr => [...tr.children].filter(c => !c.querySelector('button'))
      .map(c => { const x = c.cloneNode(true); x.querySelectorAll('.abs-vbadge, .abs-ci').forEach(b => b.remove()); x.querySelectorAll('br').forEach(b => b.replaceWith(' ')); return x; })
      .map(c => c.textContent.replace(/\s+/g, ' ').trim()).join('\t')).filter(l => l.trim()).join('\n');
  }

  // ──────────────────────────────────────────────────────────── figure style (all PNG / SVG figures)
  const FIG_DEFAULTS = { width_mm: 120, aspect: 1.5, dpi: 300, legend: 'best', font: 'sans', font_size: 9, line_width: 1.3, sd_alpha: 0.18, grid: false };
  const FS_IDS = { width_mm: 'abs-fs-width', aspect: 'abs-fs-aspect', dpi: 'abs-fs-dpi', legend: 'abs-fs-legend', font: 'abs-fs-font',
    font_size: 'abs-fs-size', line_width: 'abs-fs-lw', grid: 'abs-fs-grid' };
  function loadFigStyle() {
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem('abs_fig_style') || '{}') || {}; } catch (e) { saved = {}; }
    st.figStyle = { ...FIG_DEFAULTS };
    Object.keys(FIG_DEFAULTS).forEach(k => { if (k in saved) st.figStyle[k] = saved[k]; });
    syncFigStyleDom();
  }
  function syncFigStyleDom() {
    const f = st.figStyle;
    Object.entries(FS_IDS).forEach(([k, id]) => { const el = $(id); if (el.type === 'checkbox') el.checked = !!f[k]; else el.value = String(f[k]); });
    $('abs-fs-sd').value = Math.round(f.sd_alpha * 100);
    $('abs-fs-lw-val').textContent = `(${f.line_width})`; $('abs-fs-sd-val').textContent = `(${Math.round(f.sd_alpha * 100)} %)`;
    const custom = Object.keys(FIG_DEFAULTS).some(k => String(f[k]) !== String(FIG_DEFAULTS[k]));
    document.querySelectorAll('.abs-fig-custom').forEach(b => { b.style.display = custom ? '' : 'none'; });
  }
  function readFigStyle() {
    const f = st.figStyle;
    Object.entries(FS_IDS).forEach(([k, id]) => {
      const el = $(id);
      f[k] = el.type === 'checkbox' ? el.checked : (typeof FIG_DEFAULTS[k] === 'number' ? parseFloat(el.value) : el.value);
    });
    f.sd_alpha = parseFloat($('abs-fs-sd').value) / 100;
    try { localStorage.setItem('abs_fig_style', JSON.stringify(f)); } catch (e) { /* private mode */ }
    syncFigStyleDom(); repaintSeries();
  }
  // line width and SD opacity also apply on screen
  function repaintSeries() {
    const mode = st.mode; if (!st.results[mode]) return;
    renderRaw(mode); if (st.view[mode]) renderView(mode, st.view[mode]);
    if (st.lastVal) renderValidation(...st.lastVal);
    renderGroupResults(mode);
  }
  const sdHex = () => Math.round(Math.max(0, Math.min(0.6, st.figStyle.sd_alpha)) * 255).toString(16).padStart(2, '0');

  // ──────────────────────────────────────────────────────────── validation
  function updateValidationStatus() {
    if ($('abs-val-filter')) renderValFilters();
    renderOwnCalibration();
    const ok = '<i class="fa fa-check text-success mr-1" aria-hidden="true"></i>', no = '<i class="fa fa-circle-o text-muted mr-1" aria-hidden="true"></i>';
    ['whole', 'chl_car', 'pbs'].forEach(m => {
      const r = st.results[m]; const n = r ? sampleNames(r).length : 0;
      let t = r ? `${ok}${n} samples loaded` : `${no}not loaded`;
      if (m === 'whole' && r) t = r.fitted ? `${ok}${n} samples, deconvolved` : `${no}${n} samples, deconvolution not run yet`;
      if (m !== 'whole' && r) { const ns = (r.qc || []).filter(f => f.code === 'SATURATION').length; if (ns) t += ` · <span class="text-warning" title="Absorbance above the saturation limit: concentrations underestimated">${ns} saturated</span>`; }
      if (m !== 'whole' && r) t += ` · <a href="#" class="abs-val-show" data-mode="${m}">show / edit volumes</a>`;
      if ($('abs-val-st-' + m)) $('abs-val-st-' + m).innerHTML = t;
    });
    document.querySelectorAll('.abs-val-show').forEach(a => { a.onclick = e => { e.preventDefault(); setMode(a.dataset.mode);
      if (window.jQuery) jQuery('a[href="#tab-data"]').tab('show'); }; });
  }

  // extract files loaded from the Validate tab: analysed as that type; the dataset shown does not change
  async function loadValidationFiles(mode, files) {
    if (!files.length) return;
    showError(''); busy(true, LOAD_MSG);
    try {
      const res = await postForm(mode, Array.from(files), '');
      accept(mode, res, true);
      fillModeBar(st.mode);
      const c = res.measurement_check || {};
      if (c.mismatch && c.guess) showError(`These files look like ${MODE_LABEL[c.guess]}, not ${MODE_LABEL[mode]}: please check them.`);
    } catch (e) { showError(e.message); } finally { busy(false); updateValidationStatus(); }
  }

  // Validate tab: which samples enter the comparison (quick filters; nothing is removed from the data)
  const VAL_QC_WHOLE = new Set(['PEAK_POSITION', 'OUTLIER_REPLICATE', 'SATURATION', 'NAN_VALUES', 'FIT_FAILED']);
  const suffixOf = n => { const m = /_([^_\s]+)$/.exec(n); return m ? '_' + m[1] : null; };
  function renderValFilters() {
    const box = $('abs-val-filter'); const w = st.results.whole; if (!box) return;
    if (!w) { box.innerHTML = ''; return; }
    const prev = st.valFilter || {};
    const sfx = [...new Set(sampleNames(w).map(suffixOf).filter(Boolean))].sort();
    const few = sfx.length >= 2 && sfx.length <= 8;
    let h = '<strong class="mr-2">Samples compared:</strong>';
    if (few) h += '<span class="mr-1">names ending in</span>' + sfx.map(x => `<span class="custom-control custom-checkbox custom-control-inline mr-2">` +
      `<input type="checkbox" class="custom-control-input abs-val-sfx" id="abs-val-sfx-${esc(x)}" data-sfx="${esc(x)}" ${(prev.sfx || {})[x] === false ? '' : 'checked'}>` +
      `<label class="custom-control-label" for="abs-val-sfx-${esc(x)}">${esc(x)}</label></span>`).join('');
    h += `<span class="custom-control custom-checkbox custom-control-inline mr-2"><input type="checkbox" class="custom-control-input" id="abs-val-qc" ${prev.qc === false ? '' : 'checked'}>` +
      '<label class="custom-control-label" for="abs-val-qc" title="Whole-cell spectra with a shifted Chl peak, an outlier replicate, saturation or a failed fit">exclude flagged whole-cell spectra</label></span>' +
      `<span class="custom-control custom-checkbox custom-control-inline"><input type="checkbox" class="custom-control-input" id="abs-val-sat" ${prev.sat === false ? '' : 'checked'}>` +
      '<label class="custom-control-label" for="abs-val-sat" title="Extracts whose absorbance exceeds the saturation limit (Fit settings) are outside the linear range of the photometer: their concentrations are underestimated">exclude saturated extracts</label></span>' +
      '<div class="text-muted mt-1" id="abs-val-excluded"></div>';
    box.innerHTML = h;
    box.querySelectorAll('input').forEach(i => i.addEventListener('change', () => { readValFilter(); if (st.lastVal) runValidation(); }));
    readValFilter();
  }
  function readValFilter() {
    const sfx = {}; document.querySelectorAll('.abs-val-sfx').forEach(i => { sfx[i.dataset.sfx] = i.checked; });
    st.valFilter = { sfx, qc: $('abs-val-qc') ? $('abs-val-qc').checked : true, sat: $('abs-val-sat') ? $('abs-val-sat').checked : true };
  }
  // -> {keep: Set, why: {sample: reason}}
  function valSelection(w) {
    const f = st.valFilter || { sfx: {}, qc: true, sat: true };
    const why = {};
    const qcW = new Set((w.qc || []).filter(x => x.sample && VAL_QC_WHOLE.has(x.code)).map(x => x.sample));
    const sat = new Set(['chl_car', 'pbs'].flatMap(m => ((st.results[m] || {}).qc || []).filter(x => x.code === 'SATURATION' && x.sample).map(x => x.sample)));
    sampleNames(w).forEach(n => {
      const x = suffixOf(n);
      if (x && f.sfx[x] === false) why[n] = `ends in ${x}`;
      else if (f.qc && qcW.has(n)) why[n] = 'flagged spectrum';
      else if (f.sat && sat.has(n)) why[n] = 'saturated extract';
    });
    return { keep: new Set(sampleNames(w).filter(n => !why[n])), why };
  }

  async function runValidation() {
    const w = st.results.whole;
    if (!w) { showError('Load whole-cell spectra first.'); return; }
    if (!w.fitted) { showError('Run the deconvolution of the whole-cell spectra first (Deconvolution tab).'); return; }
    const m = methodOf(w);
    if (!$('abs-val-filter').innerHTML) renderValFilters();
    const sel = valSelection(w);
    const ex = Object.entries(sel.why);
    $('abs-val-excluded').textContent = ex.length ? `Left out (${ex.length}): ` + ex.map(([n, r]) => `${n} (${r})`).join(', ') + '.' : 'All samples compared.';
    const whole = {}; sampleNames(w).forEach(n => { const r = w.samples[n][m]; if (r && sel.keep.has(n)) whole[n] = r.ratios; });
    if (!Object.keys(whole).length) { showError('No sample left to compare: relax the filters above the Compare button.'); return; }
    const ci = calibInput(w, sel.keep);
    const cult = res => res ? Object.fromEntries(sampleNames(res).map(n => [n, res.samples[n].culture])) : {};
    const r = await fetch('/api/absorption_validate', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ whole, chl_car: cult(st.results.chl_car), pbs: cult(st.results.pbs), conc: ci.conc, groups: st.groups.whole || {} }) });
    const j = await r.json().catch(() => ({ error: r.status === 429 ? RATE_MSG : `Server error (${r.status})` }));
    if (!r.ok || j.status !== 'ok') { showError(j.error || 'Validation failed'); return; }
    renderValidation(j, w);
    const cal = j.calibration || {};
    // ratios that include a pigment without a factor (total Chl with Chl b, c, d or f; PBS with PE)
    const extra = (w.pigments_model || []).filter(p => !CAL_SOURCE[p]);
    Object.keys(cal.ratios || {}).forEach(k => { if ((k.endsWith('/Chl') && extra.some(p => p.startsWith('Chl'))) || (k === 'PBS/Chl' && extra.includes('PE'))) delete cal.ratios[k]; });
    const ordered = (keys, o) => Object.fromEntries(keys.filter(k => (o || {})[k]).map(k => [k, o[k]]));
    st.calibNew = { ...ci, pigments: ordered(Object.keys(CAL_SOURCE), cal.pigments), ratios: ordered(RATIOS, cal.ratios), left_out: cal.left_out };
    renderOwnCalibration();
  }

  // ── calibration on own extracts ─────────────────────────────────────────────────────────────────────────────────
  // One factor per pigment (median of extract / whole cells), calculated and tested on the server (calibrate()). Kept in
  // the browser session only; applied to every whole-cell result fitted in the same way, also of files loaded later.
  // what the factors depend on: the fit and the measurement geometry
  function calibSignature(res) {
    const s = res.settings || {}; const m = methodOf(res); const cell = s.cell_shape && s.cell_shape !== 'none';
    return { 'reference spectra': `${res.library.name} v${res.library.version}`, 'fit method': m, 'pigments': s.pigmentation, 'scattering baseline': s.baseline,
      'fit range': (s.range || []).join('–'), 'cell-size correction': cell ? `${s.cell_shape} ${s.cell_diameter} ${s.chl_density}` : 'none',
      'Gaussian model': m === 'gaussian' ? JSON.stringify([s.band_mode, s.freedom, s.band_mode === 'free' ? s.bands || null : null]) : '-',
      'optical geometry': geometry() };
  }
  const CAL_SOURCE = { Chl: 'chl_car', Car: 'chl_car', PC: 'pbs', APC: 'pbs' };
  // concentrations of the samples that can be used: common fit settings, all volumes, dilutions and path lengths entered
  function calibInput(w, keep) {
    const conc = {}, cells = {}, why = { whole: [], chl_car: [], pbs: [], own: [] }; const m = methodOf(w);
    if (massBasis(w)) sampleNames(w).filter(n => keep.has(n)).forEach(n => {
      const src = ['chl_car', 'pbs'].filter(k => ((st.results[k] || {}).samples || {})[n]);
      if (!src.length || !(w.samples[n] || {})[m]) return;
      if (fitKind(w, n, m) !== 'batch') { why.own.push(n); return; }
      if (!cellEntered(n)) why.whole.push(n);
      const ok = src.filter(k => { const full = !(st.results[k].samples[n].assumed || []).length; if (!full) why[k].push(n); return full; });
      if (!cellEntered(n) || !ok.length) return;
      cells[n] = cellFactor(n);
      conc[n] = Object.fromEntries(Object.entries(CAL_SOURCE).filter(([, k]) => ok.includes(k)).map(([p]) => [p, value('whole', w, n, `conc:${p}`)]).filter(([, v]) => isNum(v)));
    });
    const files = k => [...new Set(Object.values((st.spectra[k] || {}).files || {}))];
    return { conc, cells, why, mass: massBasis(w), signature: calibSignature(w), files: ['whole', 'chl_car', 'pbs'].flatMap(files), live: { whole: true, chl_car: true, pbs: true } };
  }
  // new files: a calibration stays valid for other samples. New values of the same samples: it has to be calculated again
  function calibrationDataChanged(mode, fresh) {
    if (fresh) { if (st.calib) st.calib.live[mode] = false; st.calibNew = null; }
    else if (mode !== 'whole') { if (st.calib && st.calib.live[mode]) st.calib.stale = true; st.calibNew = null; }
    renderOwnCalibration();
  }
  // -> '' if the calibration applies to this result, otherwise the reason why not
  function calibProblem(res, cal) {
    if (cal.stale || (cal.live.whole && Object.entries(cal.cells).some(([n, f]) => cellFactor(n) !== f))) return 'volumes, dilutions or settings of the calibration samples were changed';
    const now = calibSignature(res);
    const diff = Object.keys(now).filter(k => now[k] !== cal.signature[k]);
    return diff.length ? `other settings than in the calibration (${diff.join(', ')})` : '';
  }
  function calibOf(res) { return st.calib && res.fitted && massBasis(res) && !calibProblem(res, st.calib) ? st.calib : null; }
  function calibrated(res, n, kind, k, method) {
    const cal = calibOf(res); const r = (res.samples[n] || {})[method];
    if (!cal || !r || method !== cal.signature['fit method'] || fitKind(res, n, method) !== 'batch') return NaN;
    const c = p => ((r.pigments[p] || {}).conc) * cal.pigments[p].factor;
    if (kind === 'calconc') return cellEntered(n) ? c(k) * cellFactor(n) : NaN;            // per mL of culture: needs the dilution
    const [num, den] = cal.ratios[k].parts; const d = c(den);
    return d > 0 ? num.reduce((a, p) => a + c(p), 0) / d : NaN;
  }
  const errPct = x => (isNum(x) ? `${(100 * x).toFixed(100 * x < 9.95 ? 1 : 0)}%` : '—');
  function calText(c) {
    return `Leave-one-out error against the extracts: ${errPct(c.loo_median)} (median), at most ${errPct(c.loo_max)}; n = ${c.n}. Without calibration: ${errPct(c.before)}. Correlation with the extracts: ${rCI(c)}.` +
      (c.resolves ? '' : ' The scale is corrected, but differences between the samples are not confirmed.');
  }
  const rCI = c => (isNum(c.r) ? `r = ${c.r.toFixed(2).replace('-', '−')} (${c.r_ci ? `95% CI ${c.r_ci.map(x => x.toFixed(2).replace('-', '−')).join(' to ')}` : 'too few samples for a confidence interval'})` : 'not defined');
  const calNames = cal => [...Object.keys(cal.pigments).filter(p => cal.pigments[p].improves).map(p => LABELS[p]), ...Object.keys(cal.ratios).filter(k => cal.ratios[k].improves)];
  const calLeftOut = cal => (cal.left_out === 'group' ? 'one group at a time' : 'one sample at a time');

  function renderOwnCalibration() {
    const box = $('abs-own-cal'); const c = st.calibNew; if (!box) return;
    const on = st.calib; const w = st.results.whole;
    let h = '';
    if (on) {
      const bad = w && w.fitted ? calibProblem(w, on) : '';
      h += `<div class="alert ${bad ? 'alert-warning' : 'alert-success'} small py-2 mb-2" id="abs-own-cal-active"><strong>Calibration ${bad ? 'not applied' : 'in use'}</strong>: ` +
        (bad ? `${esc(bad)}. Run <em>Compare</em> again.` : `${esc(calNames(on).join(', '))}. The calibrated values are shown next to the original ones in the <a href="#tab-pigments" class="abs-goto" data-tab="#abs-pigments-link">Pigments &amp; Ratios</a> tab and in the export.`) +
        ' <button type="button" class="btn btn-sm btn-outline-dark py-0 ml-1" id="abs-own-cal-off">Remove calibration</button></div>';
    }
    if (c) h += ownCalibrationHTML(c);
    else if (!on) h += '<p class="small text-muted mb-0">Run <em>Compare</em> to calculate the calibration.</p>';
    box.innerHTML = h;
    box.querySelectorAll('.abs-val-edit').forEach(a => a.addEventListener('click', e => { e.preventDefault(); setMode(a.dataset.mode); if (window.jQuery) jQuery('#abs-data-link').tab('show'); }));
    const off = $('abs-own-cal-off'); if (off) off.addEventListener('click', () => { st.calib = null; calibrationSwitched(); });
    const use = $('abs-own-cal-use'); if (use) use.addEventListener('click', () => { st.calib = { ...clone(c), stale: false }; calibrationSwitched(); });
  }
  function calibrationSwitched() {
    renderOwnCalibration();
    const w = st.results.whole;
    if (w && st.mode === 'whole') { renderParamSelect('whole'); if (w.fitted) { renderPigments('whole'); renderGroupResults('whole'); } }
  }
  function ownCalibrationHTML(c) {
    if (!c.mass) return '<p class="small text-muted mb-0">A calibration requires reference spectra; <em>Generic bands</em> give band areas, not concentrations.</p>';
    const go = (m, t) => `<a href="#" class="abs-val-edit" data-mode="${m}">${t}</a>`;
    const miss = [];
    const list = ns => `${ns.length} sample(s)`;
    if (c.why.whole.length) miss.push(`dilution and path length of the whole-cell suspensions: ${list(c.why.whole)}, ${go('whole', 'enter')}`);
    if (c.why.chl_car.length) miss.push(`dilution, volumes and path length of the solvent extracts: ${list(c.why.chl_car)}, ${go('chl_car', 'enter')}`);
    if (c.why.pbs.length) miss.push(`dilution, volumes and path length of the PBS extracts: ${list(c.why.pbs)}, ${go('pbs', 'enter')}`);
    let h = miss.length ? `<div class="alert alert-warning small py-2 mb-2" id="abs-own-cal-missing"><strong>Not entered</strong> (the samples are not used for the calibration):<ul class="mb-0 pl-3">${miss.map(x => `<li>${x}</li>`).join('')}</ul>` +
      'Enter also values of 1 (undiluted, 1 cm), so that assumed values cannot enter the calibration. Then run <em>Compare</em> again.</div>' : '';
    if (c.why.own.length) h += `<p class="small text-muted mb-2">Not used, because fitted with own settings or manual values: ${esc(c.why.own.join(', '))}.</p>`;
    const pig = Object.keys(c.pigments).filter(p => isNum(c.pigments[p].factor)), few = Object.keys(c.pigments).filter(p => !isNum(c.pigments[p].factor));
    if (few.length) h += `<p class="small text-muted mb-2">Fewer than three usable pairs: ${esc(few.map(p => `${LABELS[p]} (n = ${c.pigments[p].n})`).join(', '))}.</p>`;
    if (!pig.length) return h + '<p class="small mb-0" id="abs-own-cal-none">No calibration: at least three samples with whole-cell and extract values and entered volumes, dilutions and path lengths are required.</p>';
    const result = x => (!x.improves ? '<span class="text-muted">not applied: the original value is closer to the extracts</span>'
      : x.resolves ? 'applied' : 'applied, <span class="badge badge-warning">scale only</span>');
    const row = (name, x, f) => `<tr><td>${esc(name)}</td><td>${x.n}</td><td>${f ? fmt(x.factor) : '—'}</td><td>${f ? `${fmt(x.min)}–${fmt(x.max)}` : '—'}</td><td>${f ? errPct(x.cv) : '—'}</td>` +
      `<td>${errPct(x.before)}</td><td><strong>${errPct(x.loo_median)}</strong> (max. ${errPct(x.loo_max)})</td><td class="text-nowrap">${isNum(x.r) ? x.r.toFixed(2).replace('-', '−') : '—'}${x.r_ci ? ` <span class="text-muted">(${x.r_ci.map(v => v.toFixed(2).replace('-', '−')).join(' to ')})</span>` : ''}</td><td style="white-space:normal;min-width:9rem">${result(x)}</td></tr>`;
    h += '<div class="table-responsive"><table class="table table-sm table-bordered abs-table mb-1" id="abs-own-cal-table"><thead><tr><th></th><th>n</th><th>Factor<br><span class="font-weight-normal text-muted">extract / whole cells, median</span></th>' +
      '<th>Range</th><th>CV</th><th>Error, original</th><th>Error, calibrated<br><span class="font-weight-normal text-muted">leave-one-out</span></th><th>r<br><span class="font-weight-normal text-muted">with extracts (95% CI)</span></th><th>Result</th></tr></thead><tbody>' +
      pig.map(p => row(LABELS[p], c.pigments[p], true)).join('') + Object.keys(c.ratios).map(k => row(k, c.ratios[k], false)).join('') + '</tbody></table></div>';
    const zero = pig.filter(p => c.pigments[p].n_not_positive);
    h += `<p class="small text-muted mb-2">Errors: median deviation from the extracts. Calibrated values were predicted for samples left out of the calibration (${calLeftOut(c)}` +
      (c.left_out === 'group' ? ')' : '; replicates of one culture are not independent: assign them to one group in the <a href="#tab-groups" class="abs-goto" data-tab="#abs-groups-link">Groups</a> tab, with at least three groups, otherwise the error is underestimated)') +
      '. <em>Scale only</em>: the confidence interval of the correlation with the extracts includes zero (or there are fewer than four independent samples). The calibration then corrects the scale, but differences between the samples are not confirmed; a small error can also result from samples that are alike. ' +
      'Calibrated ratios are the quotients of the calibrated concentrations.' + (zero.length ? ` Pairs without a detectable pigment were left out: ${esc(zero.map(p => `${LABELS[p]} (${c.pigments[p].n_not_positive})`).join(', '))}.` : '') + '</p>';
    return h + (calNames(c).length ? '<button type="button" class="btn btn-sm btn-primary" id="abs-own-cal-use">Use as calibration</button> <span class="small text-muted ml-1">Valid for the same strain, instrument, geometry and range of growth conditions. The factors are kept in this browser session only.</span>'
      : '<p class="small mb-0" id="abs-own-cal-none">The calibration does not bring any value closer to the extracts.</p>');
  }
  function renderCalibNote(mode, res, empty) {
    const el = $('abs-calib-note'); const cal = st.calib; const show = mode === 'whole' && !!cal && !empty;
    el.style.display = show ? '' : 'none'; if (!show) { el.innerHTML = ''; return; }
    const bad = massBasis(res) ? calibProblem(res, cal) : 'generic bands give no concentrations';
    const own = sampleNames(res).filter(n => fitKind(res, n, methodOf(res)) !== 'batch').length, noDil = sampleNames(res).filter(n => !cellEntered(n)).length;
    const link = '<a href="#tab-validate" class="abs-goto" data-tab="#abs-validate-link">Validate</a>';
    el.className = `alert ${bad ? 'alert-warning' : 'alert-light border'} small py-2 mb-2`;
    el.innerHTML = bad ? `<strong>Calibration not applied</strong>: ${esc(bad)}. See the ${link} tab.`
      : `<strong>Calibrated on own extracts</strong> (${esc(calNames(cal).join(', '))}; ${Object.keys(cal.cells).length} samples). The label <em>error</em> gives the median leave-one-out error against the extracts; a yellow label means that only the scale is corrected and differences between the samples are not confirmed. Details in the ${link} tab. ` +
        'Calibrated values apply to the strain, instrument and range of growth conditions of the calibration samples.' +
        (noDil ? ` Calibrated concentrations are missing for ${noDil} sample(s) without an entered dilution and path length (Data &amp; QC tab).` : '') +
        (own ? ` ${own} sample(s) with own settings or manual values are not calibrated.` : '');
  }
  // Methods text and Info sheet
  function calibMethods(cal) {
    const pig = Object.keys(cal.pigments).filter(p => cal.pigments[p].improves), rat = Object.keys(cal.ratios).filter(k => cal.ratios[k].improves);
    const err = x => `${errPct(x.loo_median)} (at most ${errPct(x.loo_max)})`;
    const weak = [...pig.filter(p => !cal.pigments[p].resolves).map(p => LABELS[p]), ...rat.filter(k => !cal.ratios[k].resolves)];
    return 'Calibrated values: whole-cell concentrations were multiplied by one factor per pigment, the median ratio of the concentration in extracts to the whole-cell concentration of the same cultures: ' +
      pig.map(p => { const x = cal.pigments[p]; return `${LABELS[p]} ${fmt(x.factor)} (range ${fmt(x.min)}–${fmt(x.max)}, n = ${x.n}, median error ${err(x)})`; }).join('; ') +
      (rat.length ? `; ratios calculated from the calibrated concentrations: ${rat.map(k => `${k} (n = ${cal.ratios[k].n}, median error ${err(cal.ratios[k])})`).join('; ')}` : '') +
      `. Errors are deviations from the extracts in leave-one-out predictions (${calLeftOut(cal)}).` +
      (weak.length ? ` For ${weak.join(', ')}, the correlation with the extracts was not significant (95% confidence interval includes zero, or fewer than four independent samples); the calibration corrects their scale only.` : '');
  }

  function renderValidation(j, w) {
    st.lastVal = [j, w];
    const box = $('abs-val-charts'); box.innerHTML = '';
    $('abs-val-warn').innerHTML = !massBasis(w)
      ? '<div class="alert alert-warning py-2 small mb-2"><i class="fa fa-exclamation-triangle mr-1"></i>The whole cells were fitted with <strong>Generic bands</strong>: ' +
        'their ratios are ratios of band areas, not of µg, so they cannot match extract (mass) ratios in scale (only the correlation r is meaningful). ' +
        'Choose reference spectra (not Generic bands) in the Deconvolution tab for mass ratios.</div>'
      : `<div class="small text-muted mb-2">Whole cells: ${esc(methodLabel(methodOf(w), w))}, reference spectra ${esc(LIB_LABEL[w.library.name] || w.library.name)}.</div>`;
    if (st.results.chl_car && solventOf(st.results.chl_car).has_car === false) $('abs-val-warn').innerHTML +=
      `<div class="small text-muted mb-2">Car/Chl is not compared: ${esc(solventOf(st.results.chl_car).note)}</div>`;
    Object.keys(st.charts).filter(k => k.startsWith('val')).forEach(destroy);
    RATIOS.forEach((k, i) => {
      const pr = j.pairs[k]; if (!pr || !pr.rows.length) return;
      const col = document.createElement('div'); col.className = 'col-lg-6 mb-3';
      const s = pr.stats || {};
      col.innerHTML = `<strong>${esc(k)}</strong> <span class="small text-muted">n = ${pr.rows.length}` +
        (s.pearson_r !== undefined && s.pearson_r !== null ? ` · r = ${fmt(s.pearson_r, 3)}` : '') +
        (s.median_ratio ? ` · whole cells against UV-Vis of extracts: ${pct(100 * (s.median_ratio - 1))} (median)` : '') + '</span>' +
        `<div class="abs-chart" style="height:300px"><canvas id="abs-val-${i}" role="img" aria-label="${esc(k)}: from whole-cell spectra against UV-Vis of extracts"></canvas></div>`;
      box.appendChild(col);
      const xs = pr.rows.map(r => r.extract), ys = pr.rows.map(r => r.whole);
      const lo0 = Math.min(...xs, ...ys), hi0 = Math.max(...xs, ...ys), pad = 0.06 * (hi0 - lo0 || 1);
      const lo = Math.max(0, lo0 - pad), hi = hi0 + pad;  // same range on both axes: the 1:1 line is the diagonal
      const groups = [...new Set(pr.rows.map(r => unitOf('whole', w, r.sample)))];
      const ds = groups.map(g => { const sty = groupStyle('whole', g); return { type: 'scatter', label: g,
        data: pr.rows.filter(r => unitOf('whole', w, r.sample) === g).map(r => ({ x: r.extract, y: r.whole, name: r.sample })),
        backgroundColor: sty.color, pointStyle: MARKERS[sty.dash], borderColor: '#fff', borderWidth: 2, pointRadius: 5.5 }; });
      ds.push({ type: 'line', label: '1:1', data: [{ x: lo, y: lo }, { x: hi, y: hi }], borderColor: '#adb5bd', borderDash: [5, 4], borderWidth: 1.5, pointRadius: 0 });
      st.charts[`val${i}`] = new Chart($(`abs-val-${i}`), { type: 'scatter', data: { datasets: ds }, options: {
        responsive: true, maintainAspectRatio: false, animation: false,
        plugins: { legend: { display: groups.length <= 12, labels: { boxWidth: 10, font: { size: 10 } } },
          tooltip: { callbacks: { label: c => c.raw.name ? `${c.raw.name}: ${fmt(c.raw.x)} measured in extracts (UV-Vis), ${fmt(c.raw.y)} from whole cells` : '1:1' } } },
        scales: { x: { min: lo, max: hi, title: { display: true, text: `${k} measured in extracts (UV-Vis)` }, grid: { color: '#eef0f2' } },
                  y: { min: lo, max: hi, title: { display: true, text: `${k} from the whole-cell spectrum` }, grid: { color: '#eef0f2' } } } } });
    });
    if (!box.children.length) box.innerHTML = '<p class="text-muted col">No samples matched by name.</p>';
  }

  async function validationExample(btn) {
    btn.disabled = true; showError(''); setSolvent('methanol'); busy(true, FIT_MSG);
    try {
      for (const m of ['whole', 'chl_car', 'pbs']) {
        const res = await postForm(m, await fetchExample(), '');
        accept(m, res, true);
      }
      st.mode = 'whole'; setMode('whole');
      busy(false);
      await fitAll();
      renderValFilters();
      await runValidation();
    } catch (e) { showError(e.message); } finally { busy(false); btn.disabled = false; }
  }

  // ──────────────────────────────────────────────────────────── export
  function stamp() {
    const d = new Date(), p = x => String(x).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}_${p(d.getHours())}${p(d.getMinutes())}`;
  }
  // Export spec in the CyanoTools standard (.claude/docs/export_format.md), built server-side by
  // the shared builder (website/xlsx_export.py via CyanoExport). Group statistics are computed by
  // the builder's group_stats (one implementation for every tool's export).
  function buildExportSpec(mode) {
    const res = st.results[mode]; const sp = st.spectra[mode];
    const ps = params(mode, res);
    const groups = exportGroups(mode, res);
    const files = sp.files || {};
    const stem = (Object.values(files)[0] || 'data').replace(/\.[^.]*$/, '');
    const whole = mode === 'whole';
    const methods = whole ? res.methods : [null];
    const mlabel = m => methodLabel(m, res);
    const sheets = [];
    const ID = [{ key: 'Group', id: true, type: 'text' }, { key: 'Sample', id: true, type: 'text' }, { key: 'File', id: true, type: 'text' }];
    const VOL = { dilution: ['Dilution', ''], solvent_ml: ['Solvent volume', 'mL'], culture_ml: ['Culture volume', 'mL'], path_cm: ['Path length', 'cm'] };
    // Results: one row per sample (× method for whole cells)
    const resCols = [...ID];
    if (whole) resCols.push({ key: 'Method', type: 'text' });
    const volKeys = whole ? ['dilution', 'path_cm'] : Object.keys(VOL);
    volKeys.forEach(k => resCols.push({ key: k, label: VOL[k][0], unit: VOL[k][1] }));
    if (!whole) resCols.push({ key: 'assumed', label: 'Assumed values', type: 'text' });
    ps.forEach(p => resCols.push({ key: p.key, label: p.label, unit: p.unit }));
    if (whole) resCols.push({ key: 'rmse', label: 'RMSE' }, { key: 'a500', label: 'Scattering a500' }, { key: 'b', label: 'Scattering exponent b' },
      { key: 'fit_kind', label: 'Fit', type: 'text' });
    resCols.push({ key: 'qc', label: 'QC note', type: 'text' });
    const rows = [];
    groups.forEach(([g, ns]) => ns.forEach(n => methods.forEach(m => {
      const row = { Group: g, Sample: n, File: files[n] || null };
      if (whole) {
        const r = res.samples[n][m];
        row.Method = mlabel(m);
        const cs = cellSettings(n); volKeys.forEach(k => { row[k] = cs[k]; });
        ps.forEach(p => { row[p.key] = r ? value(mode, res, n, p.key, m) : NaN; });
        row.rmse = r ? r.fit.rmse : NaN; row.a500 = r ? r.baseline_params.a500 : NaN; row.b = r ? r.baseline_params.b : NaN;
        row.fit_kind = fitKind(res, n, m);
      } else {
        const s = res.samples[n].settings || {};
        volKeys.forEach(k => { row[k] = s[k]; });
        row.assumed = (res.samples[n].assumed || []).map(k => VOL[k][0]).join(', ') || null;
        ps.forEach(p => { row[p.key] = value(mode, res, n, p.key); });
      }
      row.qc = qcNote(res, n) || null;
      rows.push(row);
    })));
    sheets.push({ name: 'Results', description: 'One row per sample' + (whole ? ' and method' : ''), columns: resCols, rows });
    const cal = whole ? calibOf(res) : null;
    // long tables
    const longRows = [];
    rows.forEach(r => ps.forEach(p => longRows.push({ Group: r.Group, Sample: r.Sample, File: r.File, Method: r.Method || null, Parameter: p.label, Unit: p.unit || null, Value: r[p.key] })));
    sheets.push({ name: 'Results_long', description: 'Results as a long table (for pivots)', block_by: 'Sample',
      columns: [...ID, { key: 'Method', type: 'text' }, { key: 'Parameter', type: 'text' }, { key: 'Unit', type: 'text' }, { key: 'Value' }], rows: longRows });
    if (whole && hasRanges(res)) {
      const m = methodOf(res); const ur = [];
      groups.forEach(([g, ns]) => ns.forEach(n => ps.forEach(p => { const iv = fitRange(mode, res, n, p.key, m); if (!iv) return;
        ur.push({ Group: g, Sample: n, File: files[n] || null, Parameter: p.label, Unit: p.unit || null, Value: value(mode, res, n, p.key, m), low: iv[0], high: iv[1] }); })));
      sheets.push({ name: 'Fit_uncertainty', description: `95% range of every fitted value (noise and scattering background; ${mlabel(m)})`, block_by: 'Sample',
        columns: [...ID, { key: 'Parameter', type: 'text' }, { key: 'Unit', type: 'text' }, { key: 'Value' }, { key: 'low', label: '95% range low' }, { key: 'high', label: '95% range high' }], rows: ur });
    }
    if (cal) {
      const name = k => LABELS[k] || k; const all = [...Object.entries(cal.pigments), ...Object.entries(cal.ratios)].filter(([, x]) => isNum(x.loo_median));
      sheets.push({ name: 'Calibration', description: `Calibration on own extracts: factors and errors (samples left out ${calLeftOut(cal)}; files: ${cal.files.join(', ')})`,
        columns: [{ key: 'p', label: 'Parameter', id: true, type: 'text' }, { key: 'n', label: 'n' }, { key: 'factor', label: 'Factor (extract / whole cells)' }, { key: 'min', label: 'Factor min' }, { key: 'max', label: 'Factor max' },
          { key: 'cv', label: 'Factor CV', unit: '%' }, { key: 'before', label: 'Median error, original', unit: '%' }, { key: 'loo', label: 'Median error, calibrated (leave-one-out)', unit: '%' }, { key: 'loomax', label: 'Maximum error, calibrated (leave-one-out)', unit: '%' },
          { key: 'r', label: 'r with extracts' }, { key: 'rlo', label: 'r 95% CI low' }, { key: 'rhi', label: 'r 95% CI high' }, { key: 'use', label: 'Calibrated values reported', type: 'text' }],
        rows: all.map(([k, x]) => ({ p: name(k), n: x.n, factor: x.factor ?? null, min: x.min ?? null, max: x.max ?? null, cv: isNum(x.cv) ? 100 * x.cv : null, before: 100 * x.before, loo: 100 * x.loo_median, loomax: 100 * x.loo_max, r: x.r, rlo: x.r_ci ? x.r_ci[0] : null, rhi: x.r_ci ? x.r_ci[1] : null,
          use: !x.improves ? 'no, original values closer to the extracts' : x.resolves ? 'yes' : 'yes, scale only' })) });
      sheets.push({ name: 'Calibration_samples', description: 'Calibration samples: whole cells, extract and leave-one-out prediction', block_by: 'Parameter',
        columns: [{ key: 'Parameter', id: true, type: 'text' }, { key: 'Group', id: true, type: 'text' }, { key: 'Sample', id: true, type: 'text' }, { key: 'Unit', type: 'text' }, { key: 'whole', label: 'Whole cells, original' }, { key: 'extract', label: 'Extract' },
          { key: 'predicted', label: 'Whole cells, calibrated (leave-one-out)' }, { key: 'error', label: 'Error', unit: '%' }],
        rows: all.flatMap(([k, x]) => x.rows.map(r => ({ Parameter: name(k), Group: r.group || 'Ungrouped', Sample: r.sample, Unit: cal.pigments[k] ? 'µg mL⁻¹ culture' : 'µg µg⁻¹', whole: r.whole, extract: r.extract, predicted: r.predicted, error: 100 * r.error }))) });
    }
    const m0 = whole ? methodOf(res) : null;
    if (whole) {
      // curves within the fit range only (the plots also show 400 nm onwards, marked "not fitted")
      const fr = []; const wl = res.wavelength; const rng = res.fit_range || [-Infinity, Infinity];
      const compKeys = [...new Set(sampleNames(res).flatMap(n => Object.keys((res.samples[n][m0] || {}).components || {})))];
      groups.forEach(([g, ns]) => ns.forEach(n => { const r = res.samples[n][m0]; if (!r) return;
        wl.forEach((w, i) => { if (w < rng[0] || w > rng[1]) return; const row = { Group: g, Sample: n, File: files[n] || null, wl: w, obs: r.observed[i], fit: r.fitted[i], res: r.residual[i], base: r.baseline[i] };
          compKeys.forEach(k => { row['c:' + k] = (r.components[k] || [])[i] ?? null; }); fr.push(row); }); }));
      sheets.push({ name: 'Fit_curves_long', description: `Measured, fitted, residual, scattering baseline and pigment contributions (${mlabel(m0)})`, block_by: 'Sample',
        columns: [...ID, { key: 'wl', label: 'Wavelength', unit: 'nm' }, { key: 'obs', label: 'Measured' }, { key: 'fit', label: 'Fitted' }, { key: 'res', label: 'Residual' },
          { key: 'base', label: 'Scattering baseline' },
          ...compKeys.map(k => ({ key: 'c:' + k, label: (LABELS[k.split('_')[0]] || k) + (k.includes('_') ? ' ' + k.split('_')[1] + ' nm' : '') }))], rows: fr });
      if (res.methods.includes('gaussian')) {
        const br = [];
        groups.forEach(([g, ns]) => ns.forEach(n => ((res.samples[n].gaussian || {}).bands || []).forEach(b => br.push({ Group: g, Sample: n, File: files[n] || null, ...b }))));
        sheets.push({ name: 'Gaussian_bands', description: 'Fitted Gaussian bands', block_by: 'Sample', columns: [...ID,
          { key: 'name', label: 'Band', type: 'text' }, { key: 'pigment', label: 'Pigment', type: 'text' }, { key: 'centre', label: 'Centre', unit: 'nm' }, { key: 'fwhm', label: 'FWHM', unit: 'nm' },
          { key: 'height', label: 'Height' }, { key: 'area', label: 'Area', unit: 'A·nm' }, { key: 'share', label: 'Share of total area' }], rows: br });
      }
    }
    // input spectra of the analysed samples: long (source of the group spectra) and wide (plot-ready)
    const names = groups.flatMap(([, ns]) => ns).filter(n => sp.samples[n]);
    const sl = [];
    groups.forEach(([g, ns]) => ns.forEach(n => { const y = sp.samples[n]; if (!y) return;
      sp.wavelength.forEach((w, i) => sl.push({ Group: g, Sample: n, File: files[n] || null, wl: w, A: y[i] ?? NaN })); }));
    sheets.push({ name: 'Spectra_long', description: 'Input spectra (1 nm grid, before blank subtraction), long', block_by: 'Sample',
      columns: [...ID, { key: 'wl', label: 'Wavelength', unit: 'nm' }, { key: 'A', label: 'Absorbance' }], rows: sl });
    sheets.push({ name: 'Spectra', description: 'Input spectra, one column per sample (plot-ready)',
      columns: [{ key: 'wl', label: 'Wavelength', unit: 'nm' }, ...names.map(n => ({ key: 's:' + n, label: n }))],
      rows: sp.wavelength.map((w, i) => Object.fromEntries([['wl', w], ...names.map(n => ['s:' + n, sp.samples[n][i] ?? NaN])])) });
    sheets.push({ name: 'Group_spectra', kind: 'group_stats', source: 'Spectra_long', group: 'Group', by: ['wl'], params: ['A'],
      stats: ['mean', 'sd'], layout: 'plot', description: 'Group mean and SD spectra (plot-ready: all means, then all SDs)' });
    // group statistics of the results (per method for whole cells)
    const gp = ps.map(p => p.key);
    const by = whole ? ['Method'] : [];
    sheets.push({ name: 'Group_summary', kind: 'group_stats', source: 'Results', group: 'Group', by, params: gp,
      stats: ['n', 'mean', 'sd', 'sem'], layout: 'columns', description: 'Group n, mean, SD, SEM of every result' + (whole ? ' (per method)' : '') });
    sheets.push({ name: 'Group_long', kind: 'group_stats', source: 'Results', group: 'Group', by, params: gp,
      stats: ['n', 'mean', 'sd', 'sem', 'cv'], layout: 'long', description: 'Group statistics as a long table (for pivots)' });
    const groupOfSample = Object.fromEntries(groups.flatMap(([g, ns]) => ns.map(n => [n, g])));
    sheets.push({ name: 'QC', description: 'Quality-control findings', columns: [{ key: 'Group', id: true, type: 'text' }, { key: 'Sample', id: true, type: 'text' },
      { key: 'Code', type: 'text' }, { key: 'Severity', type: 'text' }, { key: 'Message', type: 'text' }],
      rows: (res.qc || []).map(f => ({ Group: f.sample ? (groupOfSample[f.sample] || null) : null, Sample: f.sample || null, Code: f.code, Severity: f.severity, Message: f.message })) });
    const methodsText = methodsLines(mode);
    sheets.push({ name: 'Methods', kind: 'text', description: 'Methods text', lines: methodsText });
    const s = res.settings || {};
    const info = [['Mode', MODE_LABEL[mode]], ['Files', [...new Set(Object.values(files))].join(', ')], ['Samples', sampleNames(res).length],
      ['Grouping', hasGroups(mode) ? 'assigned by the user (Groups tab); others "Ungrouped"' : 'none (all "Ungrouped")'], ['Blank subtracted', res.blank || 'no']];
    if (whole) info.push(['Ratios compared with extracts', validityText(res)],
      ...(massBasis(res) ? [['Concentrations (µg/mL)', `uncalibrated estimates; they refer to ${cellBasis(res)}`]] : []),
      ['Calibration on own extracts', cal ? `${calNames(cal).join(', ')}; factors kept in the browser session only` : 'none'],
      ['Optical geometry', GEOMETRY[geometry()].short], ['Methods', res.methods.map(mlabel).join(', ')], ['Default method', mlabel(methodOf(res))], ['Reference library', `${res.library.name} v${res.library.version}`],
      ['Library units', res.library.units], ['Fit range (nm)', `${s.range[0]}–${s.range[1]}`], ['Scattering baseline', s.baseline], ['Ratio basis', res.ratio_basis],
      ['Cell-size correction', s.cell_shape && s.cell_shape !== 'none' ? `${s.cell_diameter} µm ${s.cell_shape}, Chl a ${s.chl_density} mg mL⁻¹ cell volume (reference: 2 µm Synechocystis)` : 'off'],
      ['Pigments in the organism', (PIGM()[s.pigmentation] || {}).label || s.pigmentation], ['Pigments fitted', (res.pigments_model || []).map(p => LABELS[p] || p).join(', ')],
      ['Gaussian model', s.band_mode === 'free' ? 'free bands' : 'pigment shapes (from the reference spectra)'],
      ['Gaussian constraints', s.freedom === 0 ? 'free' : `${s.freedom}× nominal`],
      ['Gaussian bands', s.band_mode === 'free' ? pigmBands(s.bands || window.ABS_DEFAULT_BANDS).map(b => `${b.pigment} ${Math.round(b.centre)} nm${b.lock_centre ? ' (centre locked)' : ''}${b.lock_width ? ' (width locked)' : ''}`).join('; ') : 'reference-spectrum templates'],
      ['Samples fitted with own settings', adjustedLists(res).own.join(', ') || 'none'],
      ['Samples with manual values', adjustedLists(res).manual.join(', ') || 'none']);
    else info.push(...(mode === 'chl_car' && res.equation_info ? [['Solvent', res.equation_info.solvent_label]] : []),
      ['Volumes, dilution, path length', volumeInfo(res).text], ['Turbidity correction (nm)', s.turbidity], ['Equation', res.equation],
      ...(mode === 'pbs' ? [['Chl a correction', s.chl_correction === 'lauceri2018' ? 'Lauceri et al. 2018' : 'none']] : []),
      ...(res.equation_info ? [['Equations used', res.equation_info.formulas.join('; ')]] : []),
      ...((res.equation_info || {}).note ? [['Remark', res.equation_info.note]] : []));
    return { tool: 'absorption', dataset: `${mode}_${stem}`, info, sheets };
  }

  async function downloadXlsx() {
    const mode = st.mode; if (!st.results[mode]) return;
    if (mode === 'whole' && !st.results.whole.fitted) { $('abs-export-msg').textContent = 'Run the deconvolution first (Deconvolution tab).'; return; }
    const btn = $('abs-dl-xlsx'); btn.disabled = true;
    $('abs-export-msg').textContent = 'Building workbook…';
    try {
      const name = await window.CyanoExport.download(buildExportSpec(mode));
      $('abs-export-msg').textContent = `Saved ${name}.`;
    } catch (e) { $('abs-export-msg').textContent = `Export failed: ${e.message}`; } finally { btn.disabled = false; }
  }

  function sendToStatistics() {
    const mode = st.mode; const res = st.results[mode]; if (!res) return;
    if (mode === 'whole' && !res.fitted) { $('abs-export-msg').textContent = 'Run the deconvolution first (Deconvolution tab).'; return; }
    const ps = params(mode, res).filter(p => !p.key.startsWith('fit:'));
    const m = mode === 'whole' ? methodOf(res) : null;
    const tsvCell = v => isNum(v) ? String(v) : '';
    const lines = [['Group', 'Sample', ...ps.map(p => p.unit ? `${p.label} (${p.unit})` : p.label)].join('\t')];
    exportGroups(mode, res).forEach(([g, ns]) => ns.forEach(n => lines.push([g, n, ...ps.map(p => tsvCell(value(mode, res, n, p.key, m)))].join('\t'))));
    sessionStorage.setItem('ojip_export', JSON.stringify({ tsv: lines.join('\n'), source: `CyanoTools Absorption Spectra — ${MODE_LABEL[mode]}` }));
    window.open('/statistics', '_blank');
  }

  function saveSession() {
    const out = { tool: 'cyanotools_absorption', version: 2, mode: st.mode, settings: settings(), spectra: st.spectra,
      include: Object.fromEntries(Object.entries(st.include).map(([k, v]) => [k, [...v]])), groups: st.groups, sample_settings: st.sampleSettings,
      adjusted_bands: st.adjBands, adjusted_settings: st.adjSet, manual: st.manual, fitted: !!(st.results.whole && st.results.whole.fitted) };
    const blob = new Blob([JSON.stringify(out)], { type: 'application/json' });
    const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = `absorption_session_${stamp()}.json`; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }

  async function loadSession(file) {
    try {
      const j = JSON.parse(await file.text());
      if (j.tool !== 'cyanotools_absorption') throw new Error('Not an absorption session file.');
      const s = j.settings || {};
      if (s.pigmentation) setPigmentation(s.pigmentation);
      if (s.library) $('abs-library').value = s.library;
      if (s.band_mode) $('abs-band-mode').value = s.band_mode;
      if (s.method) setMethod(s.method);
      if (s.baseline) $('abs-baseline').value = s.baseline;
      if (s.range) { $('abs-range-lo').value = s.range[0]; $('abs-range-hi').value = s.range[1]; }
      if (s.turbidity) $('abs-turbidity').value = s.turbidity;
      setSolvent(s.solvent || 'methanol');              // files saved before 2026-12-31 hold methanol extracts
      if (s.freedom !== undefined) $('abs-freedom').value = String(s.freedom);
      if (s.cell_shape) $('abs-cell-shape').value = s.cell_shape;
      if (s.cell_diameter) $('abs-cell-diameter').value = s.cell_diameter;
      if (s.chl_density) $('abs-chl-density').value = s.chl_density;
      syncCellInputs();
      $('abs-geometry').value = s.geometry in GEOMETRY ? s.geometry : 'unknown';
      $('abs-include-pe').checked = !!s.include_pe; $('abs-chl-corr').value = s.chl_correction || 'none'; syncChlCorr();
      st.bands = s.bands || null; renderBatchBands();
      st.spectra = j.spectra || {}; st.groups = j.groups || {}; st.sampleSettings = j.sample_settings || {};
      st.adjBands = j.adjusted_bands || {}; st.adjSet = j.adjusted_settings || {}; st.manual = j.manual || {};
      st.include = Object.fromEntries(Object.entries(j.include || {}).map(([k, v]) => [k, new Set(v)]));
      st.results = {}; st.calib = null; st.calibNew = null;
      for (const m of Object.keys(st.spectra)) { st.mode = m; await rerun(m); }
      if (!st.spectra[j.mode]) j.mode = Object.keys(st.spectra)[0];
      setMode(j.mode || 'whole');
      if (j.fitted && st.spectra.whole) { const keep = st.mode; st.mode = 'whole'; await fitAll(); if (keep !== 'whole') setMode(keep); }
    } catch (e) { showError(e.message); }
  }

  // ──────────────────────────────────────────────────────────── wiring
  function init() {
    if (!document.getElementById('abs-mode-select')) return;
    $('abs-mode-select').addEventListener('change', onUploadModeChange);
    document.querySelectorAll('.abs-solvent').forEach(s => s.addEventListener('change', e => solventChanged(e.target.value)));
    $('abs-format').addEventListener('change', e => setFormat(e.target.value));
    document.querySelectorAll('.abs-tile').forEach(t => t.addEventListener('click', e => {
      if (t.dataset.format !== 'shimadzu') e.preventDefault();  // the Shimadzu tile also opens the manufacturer's page
      setFormat(t.dataset.format);
      if (t.dataset.format === 'table' && window.jQuery) jQuery('#cFormat').collapse('show');
    }));
    $('abs-mode-bar').addEventListener('change', e => {
      const m = e.target.value;
      if (st.spectra[m]) setMode(m); else reanalyseAs(m);
    });
    $('abs-mismatch-btn').addEventListener('click', e => reanalyseAs(e.currentTarget.dataset.mode));
    document.querySelectorAll('#abs-method-btns .btn').forEach(b => b.addEventListener('click', () => {
      if (b.dataset.method === $('abs-method').value) return;
      setMethod(b.dataset.method); markStale();
    }));
    ['abs-freedom', 'abs-range-lo', 'abs-range-hi', 'abs-baseline', 'abs-band-mode', 'abs-cell-shape', 'abs-cell-diameter', 'abs-chl-density'].forEach(id => $(id).addEventListener('change', markStale));
    $('abs-cell-shape').addEventListener('change', syncCellInputs);
    $('abs-library').addEventListener('change', () => { markStale(); refreshReferencePreview(); });
    $('abs-pigmentation').addEventListener('change', e => {
      setPigmentation(e.target.value); renderBatchBands(); markStale(); refreshReferencePreview();
    });
    $('abs-fit-stop').addEventListener('click', stopFit);
    $('abs-ref-norm').addEventListener('change', renderReferencePanel);
    $('abs-apply').addEventListener('click', () => rerun());
    $('abs-include-pe').addEventListener('change', syncChlCorr); syncChlCorr();
    $('abs-geometry').addEventListener('change', () => { const res = st.results.whole; st.calibNew = null; renderOwnCalibration(); if (!res || st.mode !== 'whole') return;
      renderParamSelect('whole');
      renderPigments('whole'); if (res.fitted) { renderFit({ preview: true }); renderGroupResults('whole'); } });
    $('abs-fit-all').addEventListener('click', () => fitAll());
    $('abs-band-add').addEventListener('click', () => { const pg = $('abs-band-pigment').value;
      batchBands().push({ pigment: pg, centre: BAND_START[pg], fwhm: 25, optional: false, lock_centre: false, lock_width: false });
      renderBatchBands(); markStale(); });
    $('abs-band-reset').addEventListener('click', () => { st.bands = null; renderBatchBands(); markStale(); });
    $('abs-adj-refit').addEventListener('click', () => refitSample(st.fitSel));
    $('abs-adj-reset').addEventListener('click', () => { const n = st.fitSel; delete st.adjBands[n]; delete st.adjSet[n]; delete st.manual[n]; refitSample(n); });
    wireManualDrag();
    wireCalibration();
    $('abs-man-apply').addEventListener('click', applyManual);
    $('abs-man-discard').addEventListener('click', discardManual);
    $('abs-man-clear').addEventListener('click', () => refitSample(st.fitSel));
    $('abs-thumb-common').addEventListener('change', drawThumbs);
    // groups tab
    // colour scheme: remembered per browser; repaints every series plot (pigment colours are fixed)
    try { const c = localStorage.getItem('abs_colours'); if (c && $('abs-colours').querySelector(`option[value="${c}"]`)) $('abs-colours').value = c; } catch (e) { /* private mode */ }
    $('abs-colours').addEventListener('change', () => {
      try { localStorage.setItem('abs_colours', $('abs-colours').value); } catch (e) { /* private mode */ }
      const mode = st.mode; if (!st.results[mode]) return;
      repaintSeries();
    });
    // figure style modal, methods text, copy-table buttons
    loadFigStyle();
    document.querySelectorAll('.abs-figstyle-btn').forEach(b => b.addEventListener('click', () => { if (window.jQuery) jQuery('#abs-figstyle-modal').modal('show'); }));
    document.querySelectorAll('#abs-figstyle-modal input, #abs-figstyle-modal select').forEach(el => el.addEventListener(el.type === 'range' ? 'input' : 'change', readFigStyle));
    $('abs-fs-reset').addEventListener('click', () => { st.figStyle = { ...FIG_DEFAULTS }; try { localStorage.removeItem('abs_fig_style'); } catch (e) { /* */ } syncFigStyleDom(); repaintSeries(); });
    $('abs-methods-btn').addEventListener('click', showMethods);
    $('abs-methods-copy').addEventListener('click', e => copyText($('abs-methods-text').value, e.currentTarget));
    document.querySelectorAll('.abs-copy').forEach(b => b.addEventListener('click', () => copyText(tableTSV(b.dataset.table), b)));
    $('abs-g-assign').addEventListener('click', assignSelected);
    $('abs-g-to-stats').addEventListener('click', sendToStatistics);
    $('abs-g-indiv').addEventListener('change', () => refreshGroupSpectra(st.mode));
    $('abs-g-points').addEventListener('change', () => renderGroupResults(st.mode));
    document.querySelectorAll('#abs-g-norm-btns .btn').forEach(b => b.addEventListener('click', () => {
      st.gNorm = b.dataset.norm;
      document.querySelectorAll('#abs-g-norm-btns .btn').forEach(x => { const on = x === b; x.classList.toggle('btn-primary', on); x.classList.toggle('btn-outline-primary', !on); });
      refreshGroupSpectra(st.mode);
    }));
    $('abs-g-auto').addEventListener('click', autoGroups);
    $('abs-g-clear').addEventListener('click', () => { st.groups[st.mode] = {}; groupsChanged(); });
    $('abs-g-sort-az').addEventListener('click', () => { st.gOrder = 1; renderGroupsTab(st.mode); });
    $('abs-g-sort-za').addEventListener('click', () => { st.gOrder = -1; renderGroupsTab(st.mode); });
    $('abs-g-name').addEventListener('keydown', e => { if (e.key === 'Enter') assignSelected(); });
    document.querySelectorAll('.abs-val-file').forEach(inp => inp.addEventListener('change', () => { loadValidationFiles(inp.dataset.mode, inp.files); inp.value = ''; }));
    document.addEventListener('click', e => { const a = e.target.closest('.abs-goto'); if (a && window.jQuery) { e.preventDefault(); jQuery(a.dataset.tab).tab('show'); } });
    const drop = $('abs-drop'), inp = $('abs-files');
    drop.addEventListener('click', () => inp.click());
    drop.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); inp.click(); } });
    drop.addEventListener('dragover', e => { e.preventDefault(); drop.classList.add('dragover'); });
    drop.addEventListener('dragleave', () => drop.classList.remove('dragover'));
    drop.addEventListener('drop', e => { e.preventDefault(); drop.classList.remove('dragover'); setFiles(e.dataTransfer.files); });
    inp.addEventListener('change', () => setFiles(inp.files));
    $('abs-paste').addEventListener('input', updateAnalyzeBtn);
    $('abs-analyze').addEventListener('click', analyze);
    $('abs-rerun').addEventListener('click', () => rerun());
    $('abs-raw-norm').addEventListener('change', () => st.results[st.mode] && renderRaw(st.mode));
    $('abs-fit-sample').addEventListener('change', renderFit);
    $('abs-fit-method').addEventListener('change', renderFit);
    const step = d => { const s = $('abs-fit-sample'); const i = s.selectedIndex + d; if (i >= 0 && i < s.options.length) { s.selectedIndex = i; renderFit(); } };
    $('abs-fit-prev').addEventListener('click', () => step(-1));
    $('abs-fit-next').addEventListener('click', () => step(1));
    $('abs-param').addEventListener('change', () => renderPigments(st.mode));
    $('abs-show-range').addEventListener('change', () => renderPigments(st.mode));
    $('abs-show-points').addEventListener('change', () => renderPigments(st.mode));
    document.querySelectorAll('.abs-v').forEach(el => el.addEventListener('change', () => {
      if (el.id === 'abs-v-display') { st.displayTouched = true; fillReferenceSelect(st.mode); }
      scheduleView();
    }));
    document.querySelectorAll('.abs-fig').forEach(b => b.addEventListener('click', () => downloadFigure(b)));
    if (window.jQuery) {
      jQuery('#abs-spectra-link').on('shown.bs.tab', () => { if (!st.view[st.mode]) scheduleView(0); });
      jQuery('#abs-fit-link').on('shown.bs.tab', () => { if (st.results.whole && st.results.whole.fitted) drawThumbs(); });
      jQuery('#abs-groups-link').on('shown.bs.tab', () => { if (st.results[st.mode]) refreshGroupSpectra(st.mode); });
    }
    $('abs-val-run').addEventListener('click', runValidation);
    $('abs-val-example').addEventListener('click', e => validationExample(e.currentTarget));
    $('abs-dl-xlsx').addEventListener('click', downloadXlsx);
    $('abs-to-stats').addEventListener('click', sendToStatistics);
    $('abs-dl-json').addEventListener('click', saveSession);
    $('abs-load-json').addEventListener('change', e => e.target.files[0] && loadSession(e.target.files[0]));
    setFormat('table'); setSolvent(solvent()); setPigmentation($('abs-pigmentation').value || 'pbs'); setMethod($('abs-method').value || 'nnls'); renderBatchBands();
    st.mode = 'whole'; updateValidationStatus();
  }
  document.addEventListener('DOMContentLoaded', init);

  return { loadExampleData, groupStats, buildExportSpec, fitAll, _state: st };
})();
