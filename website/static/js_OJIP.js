// ============================================================
//  CyanoTools OJIP Analyzer — frontend logic
//  Chart.js 4.x + chartjs-chart-error-bars
// ============================================================

// ── state ─────────────────────────────────────────────────────────────────
var ojipData  = null;   // full JSON from /api/ojip_process (var so window.ojipData is accessible from other scripts)
var paramData = {};     // {filename: {FVFM, VJ, ...}} — recalculated per sample (var so window.paramData is accessible)
let groups    = {};     // {filename: groupName}
let chartInst = {};     // {chartId: Chart instance}
let dirtyTabs = new Set(); // tabs whose charts need rendering on first visit
let fjfiMode  = 'default'; // 'default' (2/30 ms) or 'auto' (derivative-detected)

/** Is any auto-detected FJ/FI mode active? True if either FJ or FI dropdown
 *  is not 'fixed'. Diagnostics dropdowns are authoritative; radio/sidebar fallback. */
function _wantDerivTiming() {
  const fjdd = document.getElementById('fj-detect-mode');
  const fidd = document.getElementById('fi-detect-mode');
  if (fjdd && fidd) return fjdd.value !== 'fixed' || fidd.value !== 'fixed';
  return false;
}
/** Per-point auto: is FJ using auto-detection? */
function _wantFjDerivTiming() {
  const dd = document.getElementById('fj-detect-mode');
  return dd ? dd.value !== 'fixed' : _wantDerivTiming();
}
/** Per-point auto: is FI using auto-detection? */
function _wantFiDerivTiming() {
  const dd = document.getElementById('fi-detect-mode');
  return dd ? dd.value !== 'fixed' : _wantDerivTiming();
}

/** Mode-aware FJ auto-detected timing from key_values. */
function _fjAutoTime(kv) {
  const mode = document.getElementById('fj-detect-mode')?.value || 'd2_zero';
  if (mode === 'd2_zero')      return kv.FJ_time_d2zero_ms ?? kv.FJ_time_inflect_ms ?? kv.FJ_time_deriv_ms;
  if (mode === 'poly_inflect') return kv.FJ_time_inflect_ms ?? kv.FJ_time_deriv_ms;
  if (mode === 'd2_min')    return kv.FJ_time_deriv_ms;
  return null;  // 'fixed' — caller uses input field value
}
/** Mode-aware FI auto-detected timing from key_values. */
function _fiAutoTime(kv) {
  const mode = document.getElementById('fi-detect-mode')?.value || 'd2_zero';
  if (mode === 'd2_zero')      return kv.FI_time_d2zero_ms ?? kv.FI_time_inflect_ms ?? kv.FI_time_deriv_ms;
  if (mode === 'poly_inflect') return kv.FI_time_inflect_ms ?? kv.FI_time_deriv_ms;
  if (mode === 'd2_min')    return kv.FI_time_deriv_ms;
  return null;
}

// ── multi-curve state (M2-M6) ───────────────────────────────────────────
var mcDataset      = null;   // parsed multi-curve file (see MC.parse)
var paramMatrix    = null;   // [{slot,name,...params}, ...] from batch pass
var mcDetailCache  = {};     // LRU: {name: {curves, time_raw_ms, time_log_ms, ...}}
const MC_DETAIL_MAX = 10;    // max cached detail curves
var mcAbort        = null;   // AbortController for cancel
var mcIsActive     = false;  // true when a multi-curve dataset is loaded
var _lastSelected  = [];     // curve indices from last mcStartAnalysis (for batch refit)
var _lastJipOpts   = {};     // jipOpts from last mcStartAnalysis (for batch refit)
var _currentDetailSlot = null; // paramMatrix slot shown in Diagnostics (for param writeback)
var mcCurvesData   = null;   // {name: {curves, time_raw_ms, time_log_ms}} from curves pass
var mcCurvesLoaded = false;  // true after curves pass assembles full ojipData

// White background plugin for Chart.js (avoids transparent canvas)
const _ojipWhiteBgPlugin = {
  id: 'whiteBg',
  beforeDraw(chart) {
    const ctx = chart.ctx;
    ctx.save();
    ctx.globalCompositeOperation = 'destination-over';
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(0, 0, chart.width, chart.height);
    ctx.restore();
  },
};

// ═══════════════════════════════════════════════════════════════════════
//  MULTI-CURVE MODULE  (M2 parser, M3 orchestrator, M4 time-series,
//                       M5 detail-on-demand, M6 visualization)
// ═══════════════════════════════════════════════════════════════════════
const MC = (() => {
  'use strict';

  // ── M2: Client-side multi-curve file parser ──────────────────────────
  function parse(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        try { resolve(_parseText(reader.result, file.name)); }
        catch(e) { reject(e); }
      };
      reader.onerror = () => reject(new Error('Failed to read file'));
      reader.readAsText(file);
    });
  }

  function _parseText(text, filename) {
    const lines = text.split(/\r?\n/);
    if (lines.length < 10)
      throw new Error('File too short to be a multi-curve FluorPen file');

    // Find the "index" row — usually line index 5 but scan first 10 lines
    let indexLineIdx = -1;
    for (let i = 0; i < Math.min(10, lines.length); i++) {
      if (lines[i].startsWith('index\t')) { indexLineIdx = i; break; }
    }
    if (indexLineIdx < 0) return null; // not a multi-curve file

    // Strip trailing empty columns (single-curve files often have trailing tabs)
    const indexParts = lines[indexLineIdx].split('\t');
    while (indexParts.length > 1 && indexParts[indexParts.length - 1].trim() === '') indexParts.pop();
    const curveCount = indexParts.length - 1;
    if (curveCount < 2) return null; // only 1 column → single-curve

    // Parse timestamps (row after index)
    const timeParts = lines[indexLineIdx + 1].split('\t');
    const timestamps = timeParts.slice(1);

    // Parse protocol IDs (row after time)
    const idParts = lines[indexLineIdx + 2].split('\t');
    const protocols = idParts.slice(1);

    // Parse data rows (numeric first column)
    const timeUs = [];
    const dataMatrix = []; // dataMatrix[row][col]
    const dataStart = indexLineIdx + 3;

    // Known footer labels — stop parsing data when we hit one
    const FOOTER_LABELS = new Set([
      'Bckg','Fo','Fj','Fi','Fm','Fv','Vj','Vi','Fm/Fo','Fv/Fo','Fv/Fm',
      'Mo','Area','Fix Area','HACH Area','Sm','Ss','N',
      'Phi_Po','Psi_o','Phi_Eo','Phi_Do','Phi_Pav','Pi_Abs',
      'ABS/RC','TRo/RC','ETo/RC','DIo/RC',
      'FLASH-Wavelength [nm]','FLASH-Percent [%]','FLASH-Intensity [uE]',
      'SUPER-Wavelength [nm]','SUPER-Percent [%]','SUPER-Intensity [uE]',
      'ACTINIC-Wavelength [nm]','ACTINIC-Percent [%]','ACTINIC-Intensity [uE]',
      'description',
    ]);

    const footerData = {};
    let inData = true;

    for (let i = dataStart; i < lines.length; i++) {
      const line = lines[i].trim();
      if (!line) continue;
      const parts = line.split('\t');
      const label = parts[0].trim();

      if (inData && /^\d+$/.test(label)) {
        timeUs.push(parseInt(label, 10));
        const row = new Float64Array(curveCount);
        for (let c = 0; c < curveCount; c++) {
          row[c] = parseFloat(parts[c + 1]) || 0;
        }
        dataMatrix.push(row);
      } else {
        inData = false;
        if (FOOTER_LABELS.has(label)) {
          footerData[label] = parts.slice(1);
        }
      }
    }

    // Extract instrument metadata from footer
    const _fval = (key, idx) => {
      const arr = footerData[key];
      if (!arr || !arr[idx]) return null;
      const v = parseFloat(arr[idx]);
      return (isNaN(v) || !isFinite(v)) ? null : v;
    };
    const instrumentMeta = {
      flash_wavelength_nm:   _fval('FLASH-Wavelength [nm]', 0),
      flash_percent:         _fval('FLASH-Percent [%]', 0),
      flash_intensity_uE:    _fval('FLASH-Intensity [uE]', 0),
      super_wavelength_nm:   _fval('SUPER-Wavelength [nm]', 0),
      super_percent:         _fval('SUPER-Percent [%]', 0),
      super_intensity_uE:    _fval('SUPER-Intensity [uE]', 0),
      actinic_wavelength_nm: _fval('ACTINIC-Wavelength [nm]', 0),
      actinic_percent:       _fval('ACTINIC-Percent [%]', 0),
      actinic_intensity_uE:  _fval('ACTINIC-Intensity [uE]', 0),
    };

    // Per-curve instrument background (Bckg) and Fo from the footer, aligned to
    // the data columns. Used to correct the ~11 µs background point server-side.
    const _bckgArr = footerData['Bckg'] || null;
    const _foArr   = footerData['Fo']   || null;
    const _footVal = (arr, i) => {
      if (!arr || arr[i] === undefined) return null;
      const v = parseFloat(arr[i]);
      return (isNaN(v) || !isFinite(v)) ? null : v;
    };

    const stem = filename.replace(/\.[^.]+$/, '');

    // Parse FluorPen timestamp "H:MM:SS  D.M.YYYY" → epoch ms
    function _parseTS(ts) {
      if (!ts) return NaN;
      const m = ts.trim().match(/^(\d{1,2}):(\d{2}):(\d{2})\s+(\d{1,2})\.(\d{1,2})\.(\d{4})$/);
      if (!m) return NaN;
      return new Date(+m[6], +m[5] - 1, +m[4], +m[1], +m[2], +m[3]).getTime();
    }

    // Build curves array
    const curves = [];
    for (let c = 0; c < curveCount; c++) {
      if (protocols[c] && protocols[c].trim().toUpperCase() !== 'OJIP') continue;
      const values = new Float64Array(timeUs.length);
      for (let r = 0; r < timeUs.length; r++) values[r] = dataMatrix[r][c];
      curves.push({
        index: c,
        colIndex: c + 1,
        timestamp: (timestamps[c] || '').trim(),
        epochMs: _parseTS((timestamps[c] || '').trim()),
        protocol: (protocols[c] || '').trim(),
        values: values,
        bckg: _footVal(_bckgArr, c),
        foFooter: _footVal(_foArr, c),
      });
    }

    return {
      fluorometer: 'Aquapen',
      filename: filename,
      stem: stem,
      timeUs: new Float64Array(timeUs),
      curves: curves,
      totalColumns: curveCount,
      instrumentMeta: instrumentMeta,
    };
  }

  // ── M2: Detection — called when files are selected ───────────────────
  function isMultiCurve(file) {
    return new Promise(resolve => {
      const reader = new FileReader();
      reader.onload = () => {
        const lines = reader.result.split(/\r?\n/);
        for (let i = 0; i < Math.min(10, lines.length); i++) {
          if (lines[i].startsWith('index\t')) {
            // Filter out empty trailing columns (single-curve files have trailing tabs)
            const cols = lines[i].split('\t').filter(s => s.trim() !== '');
            // Need at least 3 non-empty columns: "index" + 2+ curve indices
            if (cols.length > 2) { resolve(true); return; }
          }
        }
        resolve(false);
      };
      reader.onerror = () => resolve(false);
      reader.readAsText(file.slice(0, 8192)); // only read first 8KB for detection
    });
  }

  // ── M2: Selection modal logic ────────────────────────────────────────
  function showSelectionModal(dataset) {
    const modal   = document.getElementById('mc-selection-modal');
    const tbody   = document.getElementById('mc-curve-tbody');
    const countEl = document.getElementById('mc-curve-count');
    const selEl   = document.getElementById('mc-selected-count');
    const dateEl  = document.getElementById('mc-date-range');
    const fileEl  = document.getElementById('mc-filename');
    const headerEl = document.getElementById('mc-table-header');
    const filtersEl = document.getElementById('mc-excel-filters');
    const namingRow = document.getElementById('mc-naming')?.closest('.form-group');

    fileEl.textContent = dataset.filename;
    countEl.textContent = dataset.curves.length;

    // Reset to FluorPen layout (undo any Excel-specific changes)
    if (filtersEl) filtersEl.style.display = 'none';
    if (namingRow) namingRow.style.display = '';
    const exOpts = document.getElementById('excel-options');
    if (exOpts) exOpts.style.display = 'none';
    if (headerEl) {
      headerEl.innerHTML =
        `<th style="width:30px;"><input type="checkbox" checked onchange="this.checked ? MC.selectAll() : MC.deselectAll()"></th>` +
        `<th style="width:50px;">#</th>` +
        `<th>Timestamp</th>` +
        `<th>Protocol</th>`;
    }

    // Date range
    const ts = dataset.curves.map(c => c.timestamp).filter(Boolean);
    dateEl.textContent = ts.length >= 2
      ? `${ts[0]}  —  ${ts[ts.length - 1]}`
      : (ts[0] || 'N/A');

    // Build table rows
    tbody.innerHTML = '';
    for (const c of dataset.curves) {
      const tr = document.createElement('tr');
      tr.innerHTML =
        `<td><input type="checkbox" class="mc-curve-cb" data-idx="${c.index}" checked></td>` +
        `<td>${c.index + 1}</td>` +
        `<td class="small">${c.timestamp}</td>` +
        `<td>${c.protocol}</td>`;
      tbody.appendChild(tr);
    }

    // ── Duplicate detection ──
    _dupMap = new Map();
    _dupOrigNames = new Map();
    const seen = new Map(); // JSON(values) → first index
    for (const c of dataset.curves) {
      // Use server-provided duplicate_of if available (HandyPEA)
      if (c.meta && c.meta.duplicate_of != null) {
        _dupMap.set(c.index, c.meta.duplicate_of);
        continue;
      }
      // Client-side detection: compare value arrays
      const key = JSON.stringify(c.values);
      if (seen.has(key)) {
        _dupMap.set(c.index, seen.get(key));
      } else {
        seen.set(key, c.index);
      }
    }

    const dupCtrl = document.getElementById('mc-dup-control');
    if (dupCtrl) {
      if (_dupMap.size > 0) {
        document.getElementById('mc-dup-count').textContent = _dupMap.size;
        document.getElementById('mc-dup-mode').value = 'drop';
        dupCtrl.style.display = '';
        // Default: pre-uncheck duplicate curves
        _applyDupDrop();
      } else {
        dupCtrl.style.display = 'none';
      }
    }

    _updateSelCount();

    // Show modal
    $(modal).modal('show');
  }

  function _updateSelCount() {
    const cbs = document.querySelectorAll('.mc-curve-cb');
    const checked = document.querySelectorAll('.mc-curve-cb:checked');
    const selEl = document.getElementById('mc-selected-count');
    const warnEl = document.getElementById('mc-limit-warn');
    selEl.textContent = `${checked.length} of ${cbs.length}`;
    if (warnEl) warnEl.style.display = checked.length > 2000 ? '' : 'none';
  }

  function selectAll()   { document.querySelectorAll('.mc-curve-cb').forEach(cb => cb.checked = true);  _updateSelCount(); }
  function deselectAll() { document.querySelectorAll('.mc-curve-cb').forEach(cb => cb.checked = false); _updateSelCount(); }

  function selectRange() {
    const from = parseInt(document.getElementById('mc-range-from').value, 10) || 1;
    const to   = parseInt(document.getElementById('mc-range-to').value, 10) || 0;
    document.querySelectorAll('.mc-curve-cb').forEach(cb => {
      const idx = parseInt(cb.dataset.idx, 10) + 1; // 1-based for user
      cb.checked = idx >= from && idx <= to;
    });
    _updateSelCount();
  }

  /** Uncheck duplicate curves in the selection table. */
  function _applyDupDrop() {
    // Restore original names if previously renamed
    for (const [idx, orig] of _dupOrigNames) {
      const c = mcDataset?.curves.find(x => x.index === idx);
      if (c) c.curveName = orig;
    }
    _dupOrigNames.clear();
    // Uncheck duplicates
    for (const dupIdx of _dupMap.keys()) {
      const cb = document.querySelector(`.mc-curve-cb[data-idx="${dupIdx}"]`);
      if (cb) cb.checked = false;
    }
    _updateSelCount();
  }

  /** Re-check duplicate curves and add _2/_3 suffix to names. */
  function _applyDupKeep() {
    if (!mcDataset) return;
    // Restore any previous renames first
    for (const [idx, orig] of _dupOrigNames) {
      const c = mcDataset.curves.find(x => x.index === idx);
      if (c) c.curveName = orig;
    }
    _dupOrigNames.clear();
    // Re-check duplicate curves
    for (const dupIdx of _dupMap.keys()) {
      const cb = document.querySelector(`.mc-curve-cb[data-idx="${dupIdx}"]`);
      if (cb) cb.checked = true;
    }
    // Count occurrences per original curve to assign _2, _3, etc.
    const counts = new Map(); // firstIdx → occurrence count
    for (const [dupIdx, firstIdx] of _dupMap) {
      const n = (counts.get(firstIdx) || 1) + 1;
      counts.set(firstIdx, n);
      const c = mcDataset.curves.find(x => x.index === dupIdx);
      if (c) {
        _dupOrigNames.set(dupIdx, c.curveName);
        c.curveName = c.curveName + '_' + n;
      }
    }
    _updateSelCount();
  }

  /** Handle duplicate mode dropdown change. */
  function applyDupMode() {
    const mode = document.getElementById('mc-dup-mode')?.value || 'drop';
    if (mode === 'drop') _applyDupDrop();
    else _applyDupKeep();
  }

  function getSelectedIndices() {
    return [...document.querySelectorAll('.mc-curve-cb:checked')].map(cb => parseInt(cb.dataset.idx, 10));
  }

  function getNamingScheme() {
    return document.getElementById('mc-naming')?.value || 'timestamp';
  }

  function getCurveName(curve, dataset, scheme) {
    // Excel and HandyPEA datasets use pre-built curve names
    if ((dataset.fluorometer === 'OJIPImaging' || dataset.fluorometer === 'HandyPEA') && curve.curveName) return curve.curveName;
    if (scheme === 'timestamp')      return curve.timestamp || `${curve.index + 1}`;
    if (scheme === 'filename_index') return `${dataset.stem}_${String(curve.index + 1).padStart(3, '0')}`;
    return `${curve.index + 1}`; // 'index'
  }

  // Cache of selected indices so _slotToIndex works after modal is closed
  let _selIndicesCache = [];

  // Duplicate tracking: maps duplicate curve index → first-seen index
  let _dupMap = new Map();
  // Original curve names before _2/_3 suffix
  let _dupOrigNames = new Map();

  // ── M3: Batch orchestrator ───────────────────────────────────────────
  async function runParamsPass(dataset, selectedIndices, jipOpts) {
    _selIndicesCache = selectedIndices.slice(); // cache for later use
    const BATCH  = 30;
    const CONC   = 3;
    const scheme = getNamingScheme();

    // Build curve entries with named slots
    const allCurves = selectedIndices.map((idx, slot) => {
      const c = dataset.curves.find(x => x.index === idx);
      return {
        slot: slot,
        name: getCurveName(c, dataset, scheme),
        values: Array.from(c.values),
        bckg: (c.bckg != null ? c.bckg : null),
        fo_footer: (c.foFooter != null ? c.foFooter : null),
      };
    });

    const batches = [];
    for (let i = 0; i < allCurves.length; i += BATCH) {
      batches.push(allCurves.slice(i, i + BATCH));
    }

    // Reset reference FM state from any previous run
    if (_refFM.active) {
      _clearRefFM();
      const statusEl = document.getElementById('mc-ref-fm-status');
      const clearBtn = document.getElementById('mc-ref-fm-clear-btn');
      const warnEl   = document.getElementById('mc-ref-fm-warning');
      if (statusEl) statusEl.textContent = '';
      if (clearBtn) clearBtn.style.display = 'none';
      if (warnEl)   warnEl.style.display = 'none';
    }

    paramMatrix = new Array(allCurves.length);
    mcAbort = new AbortController();
    let done = 0;

    _showProgress(0, allCurves.length);

    let cursor = 0;
    async function worker() {
      while (cursor < batches.length) {
        if (mcAbort.signal.aborted) return;
        const batchIdx = cursor++;
        const batch = batches[batchIdx];
        const body = {
          fluorometer: dataset.fluorometer,
          time_native: Array.from(dataset.timeUs),
          curves: batch,
          FJ_time: jipOpts.FJ_time,
          FI_time: jipOpts.FI_time,
          knots_reduction_factor: jipOpts.kr,
          fit_method: jipOpts.fitMethod || 'logspline',
          trim_first: jipOpts.trimFirst || 0,
          trim_last:  jipOpts.trimLast  || 0,
          background_mode: jipOpts.bgMode || 'auto',
          background_n:    jipOpts.bgN || 1,
          f0_source:       jipOpts.f0Source || 'instrument',
          knot_placement:  jipOpts.knotPlacement || 'hybrid',
          oj_densify:      jipOpts.ojDensify || false,
          oj_model:        jipOpts.ojModel || 'exponential',
          oj_model_params: jipOpts.ojModelParams || null,
          f0_time_ms:      jipOpts.f0TimMs || null,
          use_deriv_timing: jipOpts.useDerivTiming || false,
          value_readout:   jipOpts.valueReadout || 'interp',
          allow_missing:   jipOpts.allowMissing || false,
          fj_detect_mode:  jipOpts.fjDetectMode || 'fixed',
          fi_detect_mode:  jipOpts.fiDetectMode || 'fixed',
          fj_fallback_ms:  jipOpts.fjFallbackMs || 2.0,
          fi_fallback_ms:  jipOpts.fiFallbackMs || 30.0,
          fj_logdec:       jipOpts.fjLogdec || 0.3,
          fi_logdec:       jipOpts.fiLogdec || 0.3,
          fp_expected_ms:  jipOpts.fpExpectedMs || 316.0,
          fp_logdec:       jipOpts.fpLogdec || 0.5,
          fq_expected_ms:  jipOpts.fqExpectedMs || 1500.0,
          fq_logdec:       jipOpts.fqLogdec || 0.3,
          s_point_mode:    jipOpts.sPointMode || 'd2_min',
          p_point_mode:    jipOpts.pPointMode || 'd2_min',
          include_curves: false,
        };

        let res;
        const MAX_RETRIES = 4;
        for (let attempt = 0; attempt < MAX_RETRIES; attempt++) {
          try {
            const resp = await fetch('/api/ojip_process_batch', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify(body),
              signal: mcAbort.signal,
            });
            if (!resp.ok) {
              const body = await resp.text().catch(() => '');
              const snippet = body.slice(0, 200).replace(/\s+/g, ' ').trim();
              throw new Error(`HTTP ${resp.status}: ${resp.statusText}${snippet ? ' — ' + snippet : ''}`);
            }
            res = await resp.json();
            break;
          } catch(e) {
            if (mcAbort.signal.aborted) return;
            if (attempt === MAX_RETRIES - 1) {
              // Mark entire batch as errored — worker continues to next batch
              console.error(`[runParamsPass] batch ${batchIdx} FAILED after ${MAX_RETRIES} attempts. Slots: ${batch.map(c=>c.slot).join(',')}. Error:`, e.message);
              for (const c of batch) {
                paramMatrix[c.slot] = { slot: c.slot, name: c.name, error: e.message, error_type: 'http' };
              }
              break;
            }
            // Exponential backoff; much longer on rate-limit (429) responses
            const isRateLimit = e.message && e.message.includes('429');
            const base = isRateLimit ? 8000 : 2000;
            const delay = base * (attempt + 1) + Math.random() * 2000;
            await new Promise(r => setTimeout(r, delay));
          }
        }

        if (res && res.results) {
          for (const r of res.results) paramMatrix[r.slot] = r;
        }
        done += batch.length;
        _showProgress(done, allCurves.length);
        _appendTimeSeriesPoints(res?.results || []);
        // Throttle between batches — 500ms keeps 3 workers under 5 req/sec
        await new Promise(r => setTimeout(r, 500));
      }
    }

    await Promise.all(Array.from({ length: CONC }, () => worker()));

    if (mcAbort.signal.aborted) return null;
    _hideProgress();
    return paramMatrix;
  }

  function cancelBatch() {
    if (mcAbort) mcAbort.abort();
    _hideProgress();
  }

  // ── M3: Progress bar ────────────────────────────────────────────────
  function _showProgress(done, total) {
    const wrap = document.getElementById('mc-progress-wrap');
    const bar  = document.getElementById('mc-progress-bar');
    const lbl  = document.getElementById('mc-progress-label');
    if (!wrap) return;
    wrap.style.display = '';
    const pct = Math.round((done / total) * 100);
    bar.style.width = pct + '%';
    bar.setAttribute('aria-valuenow', pct);
    lbl.textContent = `Analyzing ${done} / ${total} curves`;
  }

  function _hideProgress() {
    const wrap = document.getElementById('mc-progress-wrap');
    if (wrap) wrap.style.display = 'none';
  }

  // ── M4: Time-series overview ─────────────────────────────────────────
  function renderTimeSeries() {
    if (!paramMatrix) return;
    // ΔVt control-group choices for the export (groups = OJIP Imaging lines)
    refreshDvtControlOptions(mcDataset?.fluorometer === 'OJIPImaging'
      ? _exportGroupOrder(paramMatrix.filter(Boolean).map(r => _slotMeta(r.slot)?.line)) : []);

    const container = document.getElementById('tab-timeseries');
    if (!container) return;

    // Build the parameter-vs-time chart
    _renderParamTimeChart();
    // Build the virtualized parameter table
    _renderParamTable();
    // Refresh summary table if visible
    const summaryWrap = document.getElementById('mc-summary-table-wrap');
    if (summaryWrap && summaryWrap.style.display !== 'none') {
      _renderSummaryTable();
    }
  }

  function _appendTimeSeriesPoints(results) {
    // Incremental draw during batch pass — update the param-time chart live
    const chart = chartInst['mc-param-time-chart'];
    if (!chart || !results.length) return;
    if (!chart.data.datasets?.[0]) return;  // chart exists but has no dataset yet

    const paramKey = document.getElementById('mc-param-picker')?.value || 'FVFM';
    const useTimestamps = document.getElementById('mc-time-axis-ts')?.checked;
    for (const r of results) {
      if (r.error) continue;
      const val = r[paramKey];
      if (val == null) continue;
      const xVal = useTimestamps ? _slotEpochMs(r.slot) : r.slot;
      if (useTimestamps && isNaN(xVal)) continue;
      chart.data.datasets[0].data.push({ x: xVal, y: val });
    }
    chart.update('none'); // no animation for live update
  }

  // Build a slot→epochMs lookup from the parsed dataset
  function _slotEpochMs(slot) {
    if (!mcDataset) return NaN;
    const idx = _slotToIndex(slot);
    const c = mcDataset.curves.find(x => x.index === idx);
    return c ? c.epochMs : NaN;
  }

  // Metadata lookup: get Excel metadata for a given slot
  function _slotMeta(slot) {
    if (!mcDataset) return null;
    const idx = _slotToIndex(slot);
    return mcDataset.curves.find(x => x.index === idx) || null;
  }

  // Convert metadata field value to a numeric x-axis value
  function _metaToX(meta, field) {
    if (!meta) return NaN;
    const v = meta[field];
    if (field === 'hours' && typeof v === 'string') {
      // "HH:MM" → minutes since midnight
      const parts = v.split(':');
      return parseInt(parts[0], 10) * 60 + (parseInt(parts[1], 10) || 0);
    }
    if (field === 'day' && typeof v === 'string') {
      // "D1" → 1, "D2" → 2, etc.
      const m = v.match(/(\d+)/);
      return m ? parseInt(m[1], 10) : NaN;
    }
    return NaN;
  }

  // X-axis label for metadata field
  function _metaXLabel(field) {
    if (field === 'hours') return 'Hour of day';
    if (field === 'day')   return 'Day (replicate)';
    return 'Curve index';
  }

  // X-axis tick formatter for metadata fields
  function _metaXTickCallback(field) {
    if (field === 'hours') {
      return function(val) {
        const h = Math.floor(val / 60);
        const m = val % 60;
        return String(h).padStart(2, '0') + ':' + String(m).padStart(2, '0');
      };
    }
    if (field === 'day') {
      return function(val) { return 'D' + val; };
    }
    return undefined;
  }

  // ── Low-quality curve flagging ───────────────────────────────────────
  // Two INDEPENDENT quality axes (see .claude/docs/ojip.md): fit quality (R²)
  // and timing confidence (min of the FJ/FI/FP *_conf fields). Both flags are
  // computed HERE, in the frontend, straight from the raw per-curve diagnostics
  // (fit_r2, *_conf) so the user can tune the two cutoffs live and watch the
  // flags update — the scientist looking at the curves is the best judge of
  // where "actually bad" begins. They are tracked & badged separately: a poor
  // spline fit does not mean the J/I/P timings are wrong, and vice-versa.
  const R2_THRESH_DEFAULT   = 0.90;
  const CONF_THRESH_DEFAULT = 0.15;

  // "Show only flagged" filter state for the parameter table (persists
  // across re-renders since _renderParamTable rebuilds its own innerHTML).
  let _showOnlyFlagged = false;

  // User-tunable cutoffs (read from the Time-series controls, with defaults).
  function _r2Thresh() {
    const v = parseFloat(document.getElementById('mc-fit-r2-thresh')?.value);
    return isNaN(v) ? R2_THRESH_DEFAULT : v;
  }
  function _confThresh() {
    const v = parseFloat(document.getElementById('mc-conf-thresh')?.value);
    return isNaN(v) ? CONF_THRESH_DEFAULT : v;
  }

  // Lowest of the three per-phase timing confidences (null-safe → 0).
  function _confMin(r) {
    return Math.min(r.FJ_conf ?? 0, r.FI_conf ?? 0, r.FP_conf ?? 0);
  }
  // Fit flag: R² below the cutoff (falls back to the backend fit_flag for PCHIP,
  // which reports roughness instead of R² so fit_r2 is null).
  function _fitPoor(r) {
    if (!r || r.error) return false;
    return r.fit_r2 != null ? r.fit_r2 < _r2Thresh() : r.fit_flag === 'poor';
  }
  function _confPoor(r) { return !!r && !r.error && _confMin(r) < _confThresh(); }
  // Flagged on either axis — used by the table row filter / count.
  function _isPoorCurve(r) { return _fitPoor(r) || _confPoor(r); }

  // Distinct plot/badge styles for the two flag axes — both are ALWAYS drawn in
  // the time-series plot (no mode selector) so a curve flagged on either axis
  // stands out, and the two are visually separable: amber circle = low timing
  // confidence, red triangle = poor fit. A curve flagged on both gets both marks.
  // Muted colours (match the flag-panel markers) so flags read as gentle review
  // hints, not alarms — conf ● amber-tan, fit ▲ soft brick.
  const FLAG_STYLES = {
    conf: { color: '#b8923f', pointStyle: 'circle',   label: '● low confidence', test: _confPoor },
    fit:  { color: '#b06a62', pointStyle: 'triangle', label: '▲ poor fit',       test: _fitPoor  },
  };

  // Whether a flag overlay is shown in the plot (per-axis checkbox; on by default).
  function _showFlag(key) {
    const el = document.getElementById(key === 'fit' ? 'mc-show-flag-fit' : 'mc-show-flag-conf');
    return el ? el.checked : true;
  }

  // Re-render everything that depends on the flag cutoffs. Debounced because a
  // full re-render (Chart.js rebuild + up to ~2000-row table) is heavy and the
  // inputs fire on every keystroke / spinner click — without this, rapid changes
  // queue up and the UI feels frozen. Runs ~180 ms after the last change.
  let _flagThreshTimer = null;
  function _onFlagThresholdChange() {
    if (_flagThreshTimer) clearTimeout(_flagThreshTimer);
    _flagThreshTimer = setTimeout(() => {
      _flagThreshTimer = null;
      renderTimeSeries();
      if (paramMatrix && typeof _updateBatchQualityAlerts === 'function') {
        _updateBatchQualityAlerts(paramMatrix);
      }
    }, 180);
  }

  function _renderParamTimeChart() {
    const paramKey = document.getElementById('mc-param-picker')?.value || 'FVFM';
    const useTimestamps = document.getElementById('mc-time-axis-ts')?.checked;
    const colorBy = document.getElementById('mc-color-by')?.value || '';
    const xAxisField = document.getElementById('mc-x-axis')?.value || 'index';
    const isExcel = mcDataset?.fluorometer === 'OJIPImaging';
    const isGrouped = isExcel && colorBy;

    destroyChart('mc-param-time-chart');
    const canvas = document.getElementById('mc-param-time-chart');
    if (!canvas) return;

    const label = PARAM_LABELS[paramKey] || paramKey;

    if (isGrouped) {
      // ── Grouped mode: one dataset per unique value of colorBy field ──
      const groupMap = new Map(); // groupValue → [{x, y, _slot}, ...]

      for (const r of paramMatrix) {
        if (!r || r.error) continue;
        const val = r[paramKey];
        if (val == null) continue;
        const meta = _slotMeta(r.slot);
        if (!meta) continue;

        const groupVal = meta[colorBy] || 'unknown';
        const xVal = xAxisField === 'index' ? r.slot : _metaToX(meta, xAxisField);
        if (isNaN(xVal)) continue;

        if (!groupMap.has(groupVal)) groupMap.set(groupVal, []);
        groupMap.get(groupVal).push({ x: xVal, y: val, _slot: r.slot });
      }

      // Sort groups for consistent ordering
      const sortedGroups = [...groupMap.keys()].sort();
      const n = sortedGroups.length;

      // ── Jitter ──
      const jitterPct = parseInt(document.getElementById('mc-jitter')?.value || '0', 10);
      let jitterWidth = 0;
      if (jitterPct > 0) {
        const allXvals = new Set();
        for (const pts of groupMap.values()) pts.forEach(p => allXvals.add(p.x));
        const sortedX = [...allXvals].sort((a, b) => a - b);
        let minGap = Infinity;
        for (let i = 1; i < sortedX.length; i++) {
          const gap = sortedX[i] - sortedX[i - 1];
          if (gap > 0) minGap = Math.min(minGap, gap);
        }
        if (!isFinite(minGap)) minGap = 1;
        jitterWidth = (minGap * 0.8) * (jitterPct / 100);
      }
      // Deterministic seeded PRNG (mulberry32) — prevents "dancing" on re-render
      function _jitterRng(seed) {
        let t = (seed + 0x6D2B79F5) | 0;
        t = Math.imul(t ^ (t >>> 15), t | 1);
        t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
      }

      // ── Read mean ± SD options ──
      const showMeanSD = document.getElementById('mc-show-mean-sd')?.checked;
      const fadeRaw = document.getElementById('mc-fade-raw')?.checked;

      // ── Build scatter datasets ──
      const datasets = sortedGroups.map((gv, gi) => {
        const points = groupMap.get(gv);
        points.sort((a, b) => a.x - b.x);
        const isFaded = showMeanSD && fadeRaw;
        const color = isFaded ? sampleColor(gi, n, 0.2) : sampleColor(gi, n);
        const colorA = isFaded ? sampleColor(gi, n, 0.15) : sampleColor(gi, n, 0.65);
        return {
          label: gv,
          data: points.map(p => ({
            x: p.x + (jitterWidth > 0 ? (_jitterRng(p._slot * 7 + gi) - 0.5) * jitterWidth : 0),
            y: p.y,
          })),
          _slots: points.map(p => p._slot),
          pointRadius: isFaded ? 2 : 3,
          pointHoverRadius: 6,
          borderColor: color,
          backgroundColor: colorA,
          _fullColor: sampleColor(gi, n),
          _fullColorBg: sampleColor(gi, n, 0.65),
          showLine: false,
          borderWidth: 1,
          order: 10, // raw points behind overlays
        };
      });

      // ── Mean ± SD overlay ──
      if (showMeanSD) {
        sortedGroups.forEach((gv, gi) => {
          const points = groupMap.get(gv);
          // Group by original (non-jittered) x value
          const byX = new Map();
          for (const p of points) {
            if (!byX.has(p.x)) byX.set(p.x, []);
            byX.get(p.x).push(p.y);
          }
          const sortedXKeys = [...byX.keys()].sort((a, b) => a - b);
          const color = sampleColor(gi, n);

          const meanLineData = [];
          const errorBarData = [];

          for (const xVal of sortedXKeys) {
            const vals = byX.get(xVal);
            const count = vals.length;
            const mean = vals.reduce((s, v) => s + v, 0) / count;
            // Sample SD (n-1 denominator) for biological replicates
            const sd = _sampleSD(vals, mean);
            meanLineData.push({ x: xVal, y: mean });
            errorBarData.push({ x: xVal, y: mean, yMin: mean - sd, yMax: mean + sd, _n: count, _sd: sd });
          }

          // Connected mean line
          datasets.push({
            label: '',
            data: meanLineData,
            showLine: true,
            pointRadius: 0,
            borderColor: color,
            backgroundColor: 'transparent',
            borderWidth: 2.5,
            order: -2,
            _isMeanOverlay: true,
            _groupLabel: gv,
          });

          // Error bar points (scatterWithErrorBars)
          datasets.push({
            type: 'scatterWithErrorBars',
            label: '',
            data: errorBarData,
            pointRadius: 5,
            pointStyle: 'circle',
            borderColor: color,
            backgroundColor: sampleColor(gi, n, 0.8),
            borderWidth: 1.5,
            showLine: false,
            errorBarColor: color,
            errorBarWhiskerColor: color,
            errorBarLineWidth: 1.5,
            errorBarWhiskerSize: 6,
            order: -1,
            _isMeanOverlay: true,
            _groupLabel: gv,
          });
        });
      }

      // ── Flag overlays: one per axis, always both, distinct hollow marks ──
      // Mark each flagged point at its actual (jittered) position so flagged
      // curves stand out in context. conf = amber circle, fit = red triangle;
      // a curve flagged on both gets both marks.
      for (const key of ['conf', 'fit']) {
        if (!_showFlag(key)) continue;
        const style = FLAG_STYLES[key];
        const fData = [];
        const fSlots = [];
        sortedGroups.forEach((gv, gi) => {
          for (const p of groupMap.get(gv)) {
            if (!style.test(paramMatrix[p._slot])) continue;
            const jx = p.x + (jitterWidth > 0 ? (_jitterRng(p._slot * 7 + gi) - 0.5) * jitterWidth : 0);
            fData.push({ x: jx, y: p.y });
            fSlots.push(p._slot);
          }
        });
        if (!fData.length) continue;
        datasets.push({
          label: style.label,
          data: fData,
          _slots: fSlots,
          _isFlagOverlay: true,
          pointStyle: style.pointStyle,
          pointRadius: key === 'fit' ? 4.5 : 3.5,
          pointHoverRadius: 7,
          borderColor: style.color,
          borderWidth: 1.2,
          backgroundColor: 'transparent',
          showLine: false,
          order: -3, // on top of raw points and mean/SD overlays
        });
      }

      // X-axis config
      const xScale = {
        type: 'linear',
        title: { display: true, text: _metaXLabel(xAxisField), font: { size: 12 } },
        ticks: {
          maxTicksLimit: 20,
          callback: _metaXTickCallback(xAxisField),
        },
      };

      chartInst['mc-param-time-chart'] = new Chart(canvas, {
        type: 'scatter',
        data: { datasets },
        options: {
          animation: false,
          responsive: true,
          maintainAspectRatio: false,
          scales: { x: xScale, y: { title: { display: true, text: label, font: { size: 12 } } } },
          plugins: {
            legend: {
              display: n <= 25,
              position: 'right',
              onClick: (e, legendItem, legend) => {
                const chart = legend.chart;
                const idx = legendItem.datasetIndex;
                const ds = chart.data.datasets[idx];
                const nowVisible = !chart.isDatasetVisible(idx);
                chart.setDatasetVisibility(idx, nowVisible);
                // Also toggle associated mean±SD overlays
                const grp = ds.label;
                chart.data.datasets.forEach((d, i) => {
                  if (d._isMeanOverlay && d._groupLabel === grp)
                    chart.setDatasetVisibility(i, nowVisible);
                });
                chart.update();
              },
              labels: {
                usePointStyle: true, pointStyle: 'circle', boxWidth: 8, font: { size: 11 },
                generateLabels: (chart) => {
                  const items = Chart.defaults.plugins.legend.labels.generateLabels(chart);
                  return items.filter(l => l.text !== '').map(l => {
                    const ds = chart.data.datasets[l.datasetIndex];
                    if (ds._fullColor) {
                      l.strokeStyle = ds._fullColor;
                      l.fillStyle = ds._fullColorBg;
                    }
                    return l;
                  });
                },
              },
            },
            tooltip: {
              callbacks: {
                title: (items) => {
                  if (!items.length) return '';
                  const ds = datasets[items[0].datasetIndex];
                  if (ds._isMeanOverlay) {
                    const pt = ds.data[items[0].dataIndex];
                    const tickCb = _metaXTickCallback(xAxisField);
                    const xLabel = tickCb ? tickCb(pt.x) : pt.x;
                    return `${ds._groupLabel} @ ${xLabel}`;
                  }
                  const di = items[0].dataIndex;
                  const slot = ds._slots?.[di];
                  return slot != null && paramMatrix[slot] ? paramMatrix[slot].name : ds.label;
                },
                label: (item) => {
                  const ds = datasets[item.datasetIndex];
                  if (ds._isMeanOverlay && item.raw.yMin != null) {
                    const mean = item.raw.y;
                    const sd = item.raw._sd != null ? item.raw._sd : (item.raw.yMax - item.raw.y);
                    const nn = item.raw._n || '';
                    return `Mean: ${mean.toPrecision(4)} \u00b1 ${sd.toPrecision(3)} (n=${nn})`;
                  }
                  return `${ds.label}: ${item.parsed.y.toPrecision(5)}`;
                },
              },
            },
          },
          onClick: (evt, elems) => {
            if (elems.length) {
              const ds = datasets[elems[0].datasetIndex];
              if (ds._isMeanOverlay) return; // don't navigate for mean/SD points
              const di = elems[0].index;
              const slot = ds._slots?.[di];
              if (slot != null) fetchAndShowDetail(slot);
            }
          },
        },
        plugins: [_ojipWhiteBgPlugin],
      });

    } else {
      // ── Ungrouped mode: single series + one overlay per flag axis ──
      const data = [];
      const slotLookup = [];
      const flag = { conf: { data: [], slots: [] }, fit: { data: [], slots: [] } };
      for (const r of paramMatrix) {
        if (!r || r.error) continue;
        const val = r[paramKey];
        if (val == null) continue;
        const xVal = useTimestamps ? _slotEpochMs(r.slot) : r.slot;
        if (useTimestamps && isNaN(xVal)) continue;
        data.push({ x: xVal, y: val });
        slotLookup.push(r.slot);
        for (const key of ['conf', 'fit']) {
          if (FLAG_STYLES[key].test(r)) { flag[key].data.push({ x: xVal, y: val }); flag[key].slots.push(r.slot); }
        }
      }

      const xScale = useTimestamps
        ? {
            type: 'linear',
            title: { display: true, text: 'Measurement time', font: { size: 12 } },
            ticks: {
              maxTicksLimit: 12,
              callback: function(val) {
                const d = new Date(val);
                return d.getDate() + '.' + (d.getMonth() + 1) + '. ' +
                       String(d.getHours()).padStart(2, '0') + ':' +
                       String(d.getMinutes()).padStart(2, '0');
              },
            },
          }
        : {
            type: 'linear',
            title: { display: true, text: 'Curve index', font: { size: 12 } },
            ticks: { maxTicksLimit: 20 },
          };

      const ungroupedDatasets = [{
        label: label,
        data: data,
        _slots: slotLookup,
        pointRadius: 2.5,
        pointHoverRadius: 5,
        borderColor: 'hsl(210,70%,42%)',
        backgroundColor: 'hsla(210,70%,42%,0.6)',
        showLine: true,
        borderWidth: 1.2,
        tension: 0,
      }];
      // Flag overlays — one per axis, distinct hollow marks, on top.
      let anyFlag = false;
      for (const key of ['conf', 'fit']) {
        if (!_showFlag(key) || !flag[key].data.length) continue;
        anyFlag = true;
        const style = FLAG_STYLES[key];
        ungroupedDatasets.push({
          label: style.label,
          data: flag[key].data,
          _slots: flag[key].slots,
          _isFlagOverlay: true,
          pointStyle: style.pointStyle,
          pointRadius: key === 'fit' ? 4 : 3,
          pointHoverRadius: 6,
          borderColor: style.color,
          backgroundColor: 'transparent',
          borderWidth: 1.2,
          showLine: false,
          order: -1,
        });
      }

      chartInst['mc-param-time-chart'] = new Chart(canvas, {
        type: 'scatter',
        data: { datasets: ungroupedDatasets },
        options: {
          animation: false,
          responsive: true,
          maintainAspectRatio: false,
          parsing: false,
          scales: { x: xScale, y: { title: { display: true, text: label, font: { size: 12 } } } },
          plugins: {
            // Small legend only to explain the two flag-marker styles.
            legend: {
              display: anyFlag,
              position: 'top',
              labels: {
                usePointStyle: true, boxWidth: 8, font: { size: 11 },
                filter: (item) => item.text === FLAG_STYLES.conf.label || item.text === FLAG_STYLES.fit.label,
              },
            },
            tooltip: {
              callbacks: {
                title: (items) => {
                  if (!items.length) return '';
                  const ds = ungroupedDatasets[items[0].datasetIndex];
                  const slot = ds?._slots?.[items[0].dataIndex];
                  return slot != null && paramMatrix[slot] ? paramMatrix[slot].name : '';
                },
              },
            },
            decimation: { enabled: true, algorithm: 'lttb', samples: 800 },
          },
          onClick: (evt, elems) => {
            if (elems.length) {
              const ds = ungroupedDatasets[elems[0].datasetIndex];
              const slot = ds?._slots?.[elems[0].index];
              if (slot != null) fetchAndShowDetail(slot);
            }
          },
        },
        plugins: [_ojipWhiteBgPlugin],
      });
    }

    // ── Right-click to remove a curve from analysis ──
    const chartCanvas = document.getElementById('mc-param-time-chart');
    if (chartCanvas) {
      chartCanvas.oncontextmenu = (e) => {
        e.preventDefault();
        const chart = chartInst['mc-param-time-chart'];
        if (!chart) return;
        const elems = chart.getElementsAtEventForMode(e, 'nearest', { intersect: true }, false);
        if (!elems.length) return;
        const dsIdx = elems[0].datasetIndex;
        const ptIdx = elems[0].index;
        const ds = chart.data.datasets[dsIdx];
        if (ds._isMeanOverlay) return; // don't remove from mean/SD overlay
        const slot = ds._slots?.[ptIdx];
        if (slot == null) return;
        const name = paramMatrix[slot]?.name || `#${slot + 1}`;
        if (!confirm(`Remove "${name}" from analysis?`)) return;
        _removeBatchSlot(slot);
      };
    }
  }

  /** Remove a single curve slot from the batch analysis. */
  function _removeBatchSlot(slot) {
    if (!paramMatrix || slot == null) return;
    paramMatrix[slot] = null;
    // Also remove from mcDataset curves array if present
    if (mcDataset && mcDataset.curves) {
      const idx = mcDataset.curves.findIndex(c => c.index === slot);
      if (idx !== -1) mcDataset.curves.splice(idx, 1);
    }
    // Re-render the time series tab
    renderTimeSeries();
    // Re-render grouped panels and comparison if visible
    if (mcDataset?.fluorometer === 'OJIPImaging') {
      renderGroupedPanels();
    }
  }

  // ── M4: Virtualized parameter table ──────────────────────────────────
  function _renderParamTable() {
    const container = document.getElementById('mc-param-table-wrap');
    if (!container) return;

    const isExcel = mcDataset && mcDataset.fluorometer === 'OJIPImaging';
    const metaCols = isExcel ? ['Line', 'Day', 'Hour'] : [];
    // Fit-quality diagnostic columns. The poor-fit flag is now driven by R²
    // (nRMSE/misfit× kept in payload as secondary diagnostics only).
    const fitCols = ['min conf', 'R²', 'nRMSE %'];
    const paramKeys = _activeParamKeys();
    const refActive = _refFM.active;
    const headerRow = ['#', 'Name', ...metaCols, ...fitCols, ...paramKeys.map(k => PARAM_LABELS[k] || k)];
    if (refActive) headerRow.push('FM (own)');

    const confCount = paramMatrix.filter(_confPoor).length;
    const fitCount  = paramMatrix.filter(_fitPoor).length;
    const flaggedTotal = paramMatrix.filter(_isPoorCurve).length;

    // "Show only flagged" filter toggle + per-axis flagged counts (muted markers
    // matching the plot: ● conf amber-tan, ▲ fit soft brick — review hints, not errors).
    let html = '<div class="d-flex flex-wrap align-items-center mb-2" style="gap:10px; font-size:0.82em;">' +
      `<label class="mb-0" style="cursor:pointer;${flaggedTotal ? '' : ' opacity:0.5;'}">` +
      `<input type="checkbox" ${_showOnlyFlagged ? 'checked' : ''} ${flaggedTotal ? '' : 'disabled'} ` +
      `onchange="MC.setFlaggedFilter(this.checked)"> Show only flagged</label>` +
      `<span class="text-muted"><span style="color:#b8923f;">&#9679;&nbsp;conf</span> ` +
      `${confCount} lower timing confidence (&lt; ${_confThresh()})</span>` +
      `<span class="text-muted"><span style="color:#b06a62;">&#9650;&nbsp;fit</span> ` +
      `${fitCount} lower-quality fit (R² &lt; ${_r2Thresh()})</span></div>`;

    html += '<div class="table-responsive" style="max-height:450px; overflow-y:auto;">' +
      '<table class="table table-sm table-bordered table-hover" style="font-size:0.78em;">' +
      '<thead class="thead-light"><tr>' +
      headerRow.map((h, idx) => {
        const fc = 2 + metaCols.length + fitCols.length;
        const tip = idx >= fc ? (PARAM_TOOLTIPS[paramKeys[idx - fc]] || '') : '';
        return `<th class="text-nowrap"${tip ? ` title="${tip}"` : ''}>${h}</th>`;
      }).join('') +
      '</tr></thead><tbody>';

    for (const r of paramMatrix) {
      if (!r) continue;
      const confPoor = _confPoor(r);
      const fitPoor  = _fitPoor(r);
      if (_showOnlyFlagged && !(confPoor || fitPoor)) continue;
      // Only genuine errors colour the whole row; flags are subtle inline marks.
      const cls = r.error ? 'table-danger' : '';
      html += `<tr class="${cls}" style="cursor:pointer" onclick="MC.fetchAndShowDetail(${r.slot})">`;
      html += `<td>${r.slot + 1}</td>`;
      let badge = '';
      if (fitPoor)  badge += `<span class="mr-1" title="lower-quality fit (R² ${r.fit_r2 != null ? r.fit_r2.toFixed(3) : 'n/a'})" style="color:#b06a62;">&#9650;</span>`;
      if (confPoor) badge += `<span class="mr-1" title="lower timing confidence (min ${_confMin(r).toFixed(2)})" style="color:#b8923f;">&#9679;</span>`;
      const _hasFb = !r.error && (r.FJ_detect_status === 'fallback' || r.FI_detect_status === 'fallback');
      if (_hasFb) badge += `<span class="mr-1" title="fallback timing used (${r.FJ_detect_status === 'fallback' ? 'FJ' : ''}${r.FJ_detect_status === 'fallback' && r.FI_detect_status === 'fallback' ? '+' : ''}${r.FI_detect_status === 'fallback' ? 'FI' : ''})" style="color:#6c757d;">&#9724;</span>`;
      html += `<td class="text-nowrap">${badge}${r.name}</td>`;
      if (isExcel) {
        const meta = _slotMeta(r.slot);
        html += `<td class="text-nowrap">${meta ? meta.line : ''}</td>`;
        html += `<td>${meta ? meta.day : ''}</td>`;
        html += `<td>${meta ? meta.hours : ''}</td>`;
      }
      if (r.error) {
        html += `<td colspan="${fitCols.length + paramKeys.length}" class="text-danger">${r.error}</td>`;
      } else {
        // Fit diagnostics (R² null for PCHIP, which uses roughness instead).
        const r2 = r.fit_r2, nr = r.fit_nrmse;
        html += `<td class="${confPoor ? 'text-warning font-weight-bold' : 'text-muted'}">${_confMin(r).toFixed(2)}</td>`;
        html += `<td class="${fitPoor ? 'text-danger font-weight-bold' : 'text-muted'}">${r2 != null ? r2.toFixed(4) : '—'}</td>`;
        html += `<td class="text-muted">${nr != null ? (nr * 100).toFixed(2) : '—'}</td>`;
        for (const k of paramKeys) {
          const v = r[k];
          const refMark = (refActive && k === 'FM' && r._refFM) ? ' style="background:#fff3cd;"' : '';
          html += `<td${refMark}>${v != null ? (typeof v === 'number' ? v.toPrecision(5) : v) : ''}</td>`;
        }
        if (refActive) {
          const own = r._FM_own;
          html += `<td class="text-muted">${own != null ? own.toPrecision(5) : ''}</td>`;
        }
      }
      html += '</tr>';
    }
    html += '</tbody></table></div>';

    // Copy button
    html += '<button class="btn btn-sm btn-outline-secondary mt-2" onclick="MC.copyParamTable()">' +
            '<i class="fa fa-clipboard mr-1"></i>Copy to clipboard</button>';

    container.innerHTML = html;
  }

  // Toggle the "show only flagged" filter and re-render the parameter table.
  function _setFlaggedFilter(checked) {
    _showOnlyFlagged = !!checked;
    _renderParamTable();
  }

  function copyParamTable() {
    if (!paramMatrix) return;
    const isExcel = mcDataset && mcDataset.fluorometer === 'OJIPImaging';
    const metaCols = isExcel ? ['Line', 'Day', 'Hour'] : [];
    const fitCols = ['min conf', 'R²', 'nRMSE %'];
    const paramKeys = _activeParamKeys();
    const refActive = _refFM.active;
    const headerParts = ['#', 'Name', ...metaCols, ...fitCols, ...paramKeys.map(k => PARAM_LABELS[k] || k)];
    if (refActive) headerParts.push('FM (own)');
    const header = headerParts.join('\t');
    const rows = paramMatrix.filter(Boolean).map(r => {
      const metaVals = [];
      if (isExcel) {
        const meta = _slotMeta(r.slot);
        metaVals.push(meta ? meta.line : '', meta ? meta.day : '', meta ? meta.hours : '');
      }
      if (r.error) return [r.slot + 1, r.name, ...metaVals, `ERROR: ${r.error}`].join('\t');
      const fitVals = [
        _confMin(r).toFixed(3),
        r.fit_r2 != null ? r.fit_r2 : '',
        r.fit_nrmse != null ? (r.fit_nrmse * 100).toFixed(3) : '',
      ];
      const vals = paramKeys.map(k => r[k] ?? '');
      if (refActive) vals.push(r._FM_own ?? '');
      return [r.slot + 1, r.name, ...metaVals, ...fitVals, ...vals].join('\t');
    });
    navigator.clipboard.writeText(header + '\n' + rows.join('\n'));
  }

  // ── M5: Detail on demand ─────────────────────────────────────────────
  async function fetchAndShowDetail(slot) {
    const r = paramMatrix[slot];
    if (!r || r.error) return;

    // If all curves are already loaded into analysis tabs, just navigate there
    if (mcCurvesLoaded && ojipData && ojipData.files.length > 1) {
      $('[href="#tab-curves"]').tab('show');
      return;
    }

    // Check LRU cache (keyed by both slot and name for different consumers)
    if (mcDetailCache[slot]) {
      _showDetailInTabs(r.name, mcDetailCache[slot], slot);
      return;
    }

    // Fetch full curves for this one curve
    const _dc = mcDataset.curves.find(c => c.index === _slotToIndex(slot));
    if (!_dc) { console.error('Detail: curve not found for slot', slot, 'index', _slotToIndex(slot)); return; }
    const body = {
      fluorometer: mcDataset.fluorometer,
      time_native: Array.from(mcDataset.timeUs),
      curves: [{
        slot: slot,
        name: r.name,
        values: Array.from(_dc.values),
        bckg: (_dc.bckg != null ? _dc.bckg : null),
        fo_footer: (_dc.foFooter != null ? _dc.foFooter : null),
      }],
      FJ_time: parseFloat(document.getElementById('FJ_time').value) || 2.0,
      FI_time: parseFloat(document.getElementById('FI_time').value) || 30.0,
      knots_reduction_factor: parseInt(document.getElementById('kr_input').value) || 10,
      fit_method: (document.getElementById('fit-method-sel')?.value || 'logspline'),
      trim_first: parseInt(document.getElementById('trim-first-input')?.value) || 0,
      trim_last:  parseInt(document.getElementById('trim-last-input')?.value)  || 0,
      background_mode: document.getElementById('bg-mode-sel')?.value || 'auto',
      background_n:    parseInt(document.getElementById('bg-n-input')?.value) || 1,
      f0_source:       document.getElementById('f0-source-sel')?.value || 'instrument',
      knot_placement:  document.getElementById('knot-placement-sel')?.value || 'hybrid',
      ..._buildOjDensifyPayload(),
      f0_time_ms:      (() => { const v = parseFloat(document.getElementById('f0-time-input')?.value); return (v > 0) ? v : null; })(),
      use_deriv_timing: _wantDerivTiming(),
      value_readout:   _valueReadout(),
      allow_missing:   _allowMissing(),
      fj_detect_mode:  document.getElementById('fj-detect-mode')?.value || 'fixed',
      fi_detect_mode:  document.getElementById('fi-detect-mode')?.value || 'fixed',
      fj_fallback_ms:  parseFloat(document.getElementById('fj-fallback-time')?.value) || 2.0,
      fi_fallback_ms:  parseFloat(document.getElementById('fi-fallback-time')?.value) || 30.0,
      fj_logdec:       parseFloat(document.getElementById('fj-logdec')?.value) || 0.3,
      fi_logdec:       parseFloat(document.getElementById('fi-logdec')?.value) || 0.3,
      fp_expected_ms:  parseFloat(document.getElementById('fp-expected')?.value) || 316.0,
      fp_logdec:       parseFloat(document.getElementById('fp-logdec')?.value) || 0.5,
      fq_expected_ms:  parseFloat(document.getElementById('fq-expected')?.value) || 1500.0,
      fq_logdec:       parseFloat(document.getElementById('fq-logdec')?.value) || 0.3,
      s_point_mode:    document.getElementById('s-point-mode')?.value || 'd2_min',
      p_point_mode:    document.getElementById('p-point-mode')?.value || 'd2_min',
      include_curves: true,
    };

    try {
      const resp = await fetch('/api/ojip_process_batch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await resp.json();
      if (data.status !== 'success' || !data.results?.length) return;

      const detail = data.results[0];
      if (detail.error) return;

      // Cache with LRU eviction (keyed by slot for ZIP export compatibility)
      const keys = Object.keys(mcDetailCache);
      if (keys.length >= MC_DETAIL_MAX) delete mcDetailCache[keys[0]];
      mcDetailCache[slot] = detail;

      // Sync paramMatrix so the overview scatter plot matches the detail view.
      // The detail fetch may use updated settings (FJ mode, kr, densify, etc.)
      // that differ from the original batch pass, so propagate scalar params back.
      const _skipKeys = new Set(['curves', 'time_raw_ms', 'time_log_ms', 'densify_info']);
      const updated = { ...paramMatrix[slot] };
      for (const k of Object.keys(detail)) {
        if (!_skipKeys.has(k)) updated[k] = detail[k];
      }
      paramMatrix[slot] = updated;
      // Refresh overview if visible, otherwise mark dirty
      if (activeTabId() === 'tab-timeseries') renderTimeSeries();
      else markTabsDirty('tab-timeseries');

      // Update densify status if info returned
      const densifySt = document.getElementById('oj-densify-status');
      if (densifySt && detail.densify_info) {
        const first = Object.values(detail.densify_info)[0];
        if (first) {
          densifySt.textContent = _formatDensifyInfo(first);
          _populateDensifyInputs(first);
        }
      }

      _showDetailInTabs(r.name, detail, slot);
    } catch(e) {
      console.error('Detail fetch failed:', e);
    }
  }

  function _slotToIndex(slot) {
    // Map slot back to the original curve index (using cached indices)
    return _selIndicesCache[slot] ?? slot;
  }

  /** Extract key_values fields from a flat server detail object.
   *  Omits large array fields (curves, time_raw_ms, etc.) so the result
   *  can be used as ojipData.key_values[fname]. */
  function _extractKeyValues(d) {
    const skip = new Set(['curves', 'time_raw_ms', 'time_log_ms', 'slot', 'name', 'error']);
    const kv = {};
    for (const k of Object.keys(d)) {
      if (!skip.has(k) && !Array.isArray(d[k]) && typeof d[k] !== 'object') kv[k] = d[k];
    }
    // Also copy non-array object fields that are needed (e.g. poly_infl_ms can be null)
    for (const k of ['poly_infl_ms', 'poly_fi_infl_ms']) {
      if (k in d) kv[k] = d[k];
    }
    return kv;
  }

  function _showDetailInTabs(name, detail, slot) {
    _currentDetailSlot = slot;  // remember for param writeback in refitSplines()
    // Build a synthetic ojipData-like object for the existing rendering functions
    // This lets the existing Curves/Params/Diagnostics tabs work unchanged
    const singleData = {
      status: 'success',
      fluorometer: mcDataset.fluorometer,
      kr: parseInt(document.getElementById('kr_input').value) || 10,
      fj_time_ms: detail.FJ_time_user_ms,
      fi_time_ms: detail.FI_time_user_ms,
      files: [name],
      file_stem: mcDataset.stem,
      time_raw_ms: detail.time_raw_ms,
      time_log_ms: detail.time_log_ms,
      curves: { [name]: detail.curves },
      key_values: { [name]: _extractKeyValues(detail) },
    };

    // Temporarily set ojipData to this single-curve view
    ojipData = singleData;
    ojipData._time_raw_ms_orig = singleData.time_raw_ms.slice();
    groups = {};
    recalcAllParams();

    // Hide placeholders so real tab content is visible
    mcShowPlaceholders(false);
    renderResults();

    // Show detail info bar
    const infoBar = document.getElementById('mc-detail-info');
    if (infoBar) {
      infoBar.innerHTML = `<i class="fa fa-info-circle mr-1"></i>Viewing curve <strong>${name}</strong> (${slot + 1} of ${paramMatrix.length})` +
        ` <button class="btn btn-sm btn-outline-secondary ml-2" onclick="MC.backToOverview()"><i class="fa fa-arrow-left mr-1"></i>Back to overview</button>`;
      infoBar.style.display = '';
    }

    // Switch to Diagnostics tab
    $('[href="#tab-diag"]').tab('show');
  }

  function backToOverview() {
    // Hide detail info bar
    const infoBar = document.getElementById('mc-detail-info');
    if (infoBar) infoBar.style.display = 'none';

    // Restore placeholders only if full curves are NOT loaded
    if (!mcCurvesLoaded) {
      mcShowPlaceholders(true);
    }

    // Switch to time-series tab
    $('[href="#tab-timeseries"]').tab('show');
  }

  // ── M6: Range-based multi-curve overlay viewer ───────────────────────
  let _curvesValidSlots = []; // cached valid slot list
  let _panelChartIds = [];    // canvas IDs of grouped-panel charts
  let _compareSelected       = new Set(); // selected primary panel values for comparison
  let _compareSubSelected    = new Set(); // selected sub-group values for comparison
  let _comparePrimaryField   = null;      // field _compareSelected was last initialized for
  let _compareSubField       = null;      // field _compareSubSelected was last initialized for

  // ── Reference FM override ──────────────────────────────────────────
  let _refFM = {
    active: false,
    mode: null,           // 'single' | 'per-strain' | 'per-strain-avg'
    singleSlot: null,     // slot index for mode='single'
    strainField: 'line',  // metadata field that defines "strain"
    groupField: 'hours',  // metadata field that defines the reference group
    groupValues: [],      // selected group values
    fmMap: {},            // strain → reference FM value  ('*' key for single mode)
  };

  /** Build _refFM.fmMap from current paramMatrix + _slotMeta. */
  function _resolveRefFM() {
    const fm = _refFM;
    fm.fmMap = {};

    if (fm.mode === 'single') {
      const r = paramMatrix[fm.singleSlot];
      if (!r || r.error) return;
      // Use _FM_own if already overridden, otherwise current FM
      fm.fmMap['*'] = r._FM_own != null ? r._FM_own : r.FM;
      return;
    }

    // per-strain or per-strain-avg: collect FM values per strain from matching groups
    // strainFMs: { strainValue: [fm1, fm2, ...] }
    const strainFMs = {};
    const gvSet = new Set(fm.groupValues.map(String));

    for (const r of paramMatrix) {
      if (!r || r.error) continue;
      const meta = _slotMeta(r.slot);
      if (!meta) continue;
      const gVal = String(meta[fm.groupField] || '');
      if (!gvSet.has(gVal)) continue;
      const strain = String(meta[fm.strainField] || 'unknown');
      if (!strainFMs[strain]) strainFMs[strain] = [];
      strainFMs[strain].push(r._FM_own != null ? r._FM_own : r.FM);
    }

    // Average FM values per strain
    for (const [strain, fms] of Object.entries(strainFMs)) {
      fm.fmMap[strain] = fms.reduce((a, b) => a + b, 0) / fms.length;
    }
  }

  /** Get reference FM for a given slot. Returns null if not available. */
  function _getRefFM(slot) {
    if (_refFM.mode === 'single') return _refFM.fmMap['*'] ?? null;
    const meta = _slotMeta(slot);
    if (!meta) return null;
    const strain = String(meta[_refFM.strainField] || 'unknown');
    return _refFM.fmMap[strain] ?? null;
  }

  /** Apply reference FM to all paramMatrix entries. Returns {updated, skipped, negFV}. */
  function _applyRefFM() {
    let updated = 0, skipped = 0, negFV = 0;
    for (const r of paramMatrix) {
      if (!r || r.error) continue;
      // Save original FM on first apply
      if (r._FM_own == null) r._FM_own = r.FM;
      const refFM = _getRefFM(r.slot);
      if (refFM == null) { skipped++; continue; }
      r.FM = refFM;
      Object.assign(r, calcJIP(r));
      r._refFM = true;
      updated++;
      if (r.FV != null && r.FV <= 0) negFV++;
    }
    _refFM.active = true;
    return { updated, skipped, negFV };
  }

  /** Clear reference FM, restore original FM values. */
  function _clearRefFM() {
    for (const r of paramMatrix) {
      if (!r || r.error || !r._refFM) continue;
      if (r._FM_own != null) {
        r.FM = r._FM_own;
        Object.assign(r, calcJIP(r));
      }
      delete r._refFM;
      delete r._FM_own;
    }
    _refFM.active = false;
    _refFM.fmMap = {};
  }

  /** Populate the single-curve reference dropdown with paramMatrix entries. */
  function _refFMPopulateCurveDropdown() {
    const sel = document.getElementById('mc-ref-fm-curve');
    if (!sel || !paramMatrix) return;
    sel.innerHTML = '';
    for (const r of paramMatrix) {
      if (!r || r.error) continue;
      const opt = document.createElement('option');
      opt.value = r.slot;
      const fm = (r._FM_own != null ? r._FM_own : r.FM);
      opt.textContent = `${r.name}  (FM = ${fm.toFixed(0)})`;
      sel.appendChild(opt);
    }
  }

  /** Toggle visibility of single vs group selectors based on mode. */
  function _refFMUpdateUI() {
    const mode = document.getElementById('mc-ref-fm-mode')?.value || 'single';
    const singleWrap = document.getElementById('mc-ref-fm-single-wrap');
    const groupWrap  = document.getElementById('mc-ref-fm-group-wrap');
    const strainInfo = document.getElementById('mc-ref-fm-strain-info');

    if (mode === 'single') {
      if (singleWrap) singleWrap.style.display = '';
      if (groupWrap)  groupWrap.style.display = 'none';
      if (strainInfo) strainInfo.style.display = 'none';
    } else {
      if (singleWrap) singleWrap.style.display = 'none';
      if (groupWrap)  groupWrap.style.display = '';
      if (strainInfo) strainInfo.style.display = '';
      _refFMUpdateGroupValues();
    }
  }

  /** Populate group value selectors (checkboxes or radio buttons). */
  function _refFMUpdateGroupValues() {
    const mode = document.getElementById('mc-ref-fm-mode')?.value || 'single';
    const field = document.getElementById('mc-ref-fm-group-field')?.value || 'hours';
    const container = document.getElementById('mc-ref-fm-group-values');
    if (!container || !paramMatrix) return;

    // Collect unique group values from metadata
    const vals = new Set();
    for (const r of paramMatrix) {
      if (!r || r.error) continue;
      const meta = _slotMeta(r.slot);
      if (meta && meta[field] != null) vals.add(String(meta[field]));
    }

    const sorted = [...vals].sort();
    const isMulti = (mode === 'per-strain-avg');
    const inputType = isMulti ? 'checkbox' : 'radio';

    container.innerHTML = sorted.map(v => {
      return `<label class="btn btn-sm btn-outline-secondary mb-1" style="font-size:0.82em;">
        <input type="${inputType}" name="mc-ref-fm-gv" value="${v}" class="mr-1">${v}
      </label>`;
    }).join('');
  }

  /** Read UI and apply reference FM override. */
  function _applyRefFMFromUI() {
    const mode = document.getElementById('mc-ref-fm-mode')?.value || 'single';
    const warnEl = document.getElementById('mc-ref-fm-warning');
    const statusEl = document.getElementById('mc-ref-fm-status');
    const clearBtn = document.getElementById('mc-ref-fm-clear-btn');

    // Clear any existing override first
    if (_refFM.active) _clearRefFM();

    _refFM.mode = mode;

    if (mode === 'single') {
      const sel = document.getElementById('mc-ref-fm-curve');
      if (!sel || sel.value === '') {
        if (warnEl) { warnEl.textContent = 'Please select a reference curve.'; warnEl.style.display = ''; }
        return;
      }
      _refFM.singleSlot = parseInt(sel.value, 10);
    } else {
      _refFM.groupField = document.getElementById('mc-ref-fm-group-field')?.value || 'hours';
      const checked = document.querySelectorAll('#mc-ref-fm-group-values input:checked');
      if (!checked.length) {
        if (warnEl) { warnEl.textContent = 'Please select at least one time group.'; warnEl.style.display = ''; }
        return;
      }
      _refFM.groupValues = [...checked].map(el => el.value);
    }

    // Build FM map
    _resolveRefFM();

    if (Object.keys(_refFM.fmMap).length === 0) {
      if (warnEl) { warnEl.textContent = 'No reference FM values found for the selected criteria.'; warnEl.style.display = ''; }
      return;
    }

    // Apply
    const result = _applyRefFM();

    // Warnings
    const warnings = [];
    if (result.skipped > 0) {
      warnings.push(`${result.skipped} curve(s) had no matching reference strain — kept original FM.`);
    }
    if (result.negFV > 0) {
      warnings.push(`${result.negFV} curve(s) have FV ≤ 0 (reference FM < F₀) — check reference selection.`);
    }
    if (warnEl) {
      warnEl.innerHTML = warnings.join('<br>');
      warnEl.style.display = warnings.length ? '' : 'none';
    }

    // Status
    if (statusEl) statusEl.textContent = `Reference FM applied to ${result.updated} curve(s).`;
    if (clearBtn) clearBtn.style.display = '';

    // Re-render
    renderTimeSeries();
    _renderParamTable();
  }

  /** Clear reference FM and restore originals. */
  function _clearRefFMFromUI() {
    _clearRefFM();
    _refFM.mode = null;
    _refFM.singleSlot = null;
    _refFM.groupValues = [];
    const statusEl = document.getElementById('mc-ref-fm-status');
    const clearBtn = document.getElementById('mc-ref-fm-clear-btn');
    const warnEl   = document.getElementById('mc-ref-fm-warning');
    if (statusEl) statusEl.textContent = '';
    if (clearBtn) clearBtn.style.display = 'none';
    if (warnEl)   warnEl.style.display = 'none';
    renderTimeSeries();
    _renderParamTable();
  }

  // Read the user-editable from/to range (1-based, clamped)
  const MAX_VISIBLE_CURVES = 100;

  function _getCurveRange() {
    const total = _curvesValidSlots.length;
    const fromEl = document.getElementById('mc-cv-from');
    const toEl   = document.getElementById('mc-cv-to');
    let from = parseInt(fromEl?.value, 10) || 1;
    let to   = parseInt(toEl?.value, 10)   || Math.min(50, total);
    from = Math.max(1, Math.min(from, total));
    to   = Math.max(from, Math.min(to, total));
    // Cap page size
    if (to - from + 1 > MAX_VISIBLE_CURVES) to = from + MAX_VISIBLE_CURVES - 1;
    return { from, to, total };
  }

  // Sync the From/To inputs and total label to current state
  function _syncRangeUI(from, to, total) {
    const fromEl  = document.getElementById('mc-cv-from');
    const toEl    = document.getElementById('mc-cv-to');
    const totalEl = document.getElementById('mc-cv-total');
    if (fromEl) { fromEl.value = from; fromEl.max = total; }
    if (toEl)   { toEl.value   = to;   toEl.max = total; }
    if (totalEl) totalEl.textContent = `/ ${total}`;
    const prevBtn = document.getElementById('mc-page-prev');
    const nextBtn = document.getElementById('mc-page-next');
    if (prevBtn) prevBtn.disabled = from <= 1;
    if (nextBtn) nextBtn.disabled = to >= total;
  }

  function renderAggregateCurves() {
    if (!mcDataset || !paramMatrix) return;

    const canvas = document.getElementById('mc-aggregate-chart');
    if (!canvas) return;

    // Collect valid curve slots
    _curvesValidSlots = paramMatrix.filter(r => r && !r.error).map(r => r.slot);
    const totalCurves = _curvesValidSlots.length;
    if (totalCurves === 0) return;

    // Initial default: set To to min(50, total) on first render
    const toEl = document.getElementById('mc-cv-to');
    if (toEl && (toEl.value === '' || parseInt(toEl.value, 10) === 0))
      toEl.value = Math.min(50, totalCurves);

    const range = _getCurveRange();
    _syncRangeUI(range.from, range.to, range.total);

    // Slice for the requested range (from/to are 1-based)
    const pageSlots = _curvesValidSlots.slice(range.from - 1, range.to);
    const nVisible  = pageSlots.length;

    // Time axis in ms (log scale).
    // Excel OJIP Imaging & PlantECG: timeUs already in ms (despite field name).
    // HandyPEA / AquaPen CSV:        timeUs is in µs → ×0.001 to get ms.
    const timeMs = _datasetTimeMs();

    // For OJIP Imaging Excel data: trim to OJIP range — Excel files may
    // include slow-kinetics data extending well beyond the OJIP transient.
    let ojipMaxIdx = timeMs.length;
    if (mcDataset.excelMeta && paramMatrix) {
      let maxFMms = 0;
      for (const pm of paramMatrix) {
        if (pm && pm.FM_time_ms > maxFMms) maxFMms = pm.FM_time_ms;
      }
      if (maxFMms > 0) {
        // Cap at 3× the latest FM time, at least 5000 ms (5 s).
        const capMs = Math.max(maxFMms * 3, 5000);
        for (let i = 0; i < timeMs.length; i++) {
          if (timeMs[i] > capMs) { ojipMaxIdx = i; break; }
        }
      }
    }

    // Decimate for performance: keep ~TARGET points per curve.
    // Use log-spaced selection so the visually-spread early O-J rise
    // (0.02–0.05 ms on a log axis) is not decimated away.
    const fullLen = ojipMaxIdx;
    const TARGET = 120;
    const idxKeep = [];
    if (fullLen <= TARGET) {
      for (let i = 0; i < fullLen; i++) idxKeep.push(i);
    } else {
      // Log-spaced indices: spread TARGET picks evenly in log(time) space
      const tFirst = timeMs[0] > 0 ? timeMs[0] : timeMs.find(t => t > 0) || 1e-3;
      const tLast  = timeMs[fullLen - 1] || tFirst;
      const logMin = Math.log10(tFirst);
      const logMax = Math.log10(tLast);
      const kept = new Set();
      for (let k = 0; k < TARGET; k++) {
        const logT = logMin + (logMax - logMin) * k / (TARGET - 1);
        const tTarget = Math.pow(10, logT);
        // Binary-search the closest index
        let lo = 0, hi = fullLen - 1;
        while (lo < hi) {
          const mid = (lo + hi) >> 1;
          if (timeMs[mid] < tTarget) lo = mid + 1; else hi = mid;
        }
        // Pick the nearer of lo and lo-1
        if (lo > 0 && Math.abs(timeMs[lo - 1] - tTarget) < Math.abs(timeMs[lo] - tTarget))
          lo = lo - 1;
        kept.add(lo);
      }
      kept.add(0);             // always include first
      kept.add(fullLen - 1);   // always include last
      const sorted = Array.from(kept).sort((a, b) => a - b);
      for (const i of sorted) idxKeep.push(i);
    }
    const decTimeMs = idxKeep.map(i => timeMs[i]);

    // Normalization mode from OJIP Curves dropdown
    const aggNorm = document.getElementById('mc-agg-norm')?.value || 'raw';

    // Build datasets: one per curve in the range
    const datasets = [];
    for (let pi = 0; pi < nVisible; pi++) {
      const slot = pageSlots[pi];
      const curveIdx = _slotToIndex(slot);
      const curveObj = mcDataset.curves.find(c => c.index === curveIdx);
      if (!curveObj) continue;

      // Color spread across the visible range so every page uses the full palette
      const hue = Math.round((pi / Math.max(nVisible - 1, 1)) * 240);
      const color = `hsla(${240 - hue}, 70%, 48%, 0.45)`;
      const name = paramMatrix[slot]?.name || `#${slot + 1}`;

      const normVals = _getNormValues(curveObj, slot, aggNorm);
      const data = idxKeep.map((i, di) => ({ x: decTimeMs[di], y: normVals[i] }));

      datasets.push({
        label: name,
        data: data,
        showLine: true,
        borderColor: color,
        borderWidth: 1.2,
        pointRadius: 0,
        pointHitRadius: 6,
        fill: false,
        tension: 0,
        _mcSlot: slot,
      });
    }

    // ── OJIP markers (O, J, I, P, Q, eS) on each curve ──
    const showOJIP = document.getElementById('mc-show-ojip')?.checked;
    if (showOJIP) {
      const markers = [
        { key: 'F0',      timeKey: 'F0_time_ms',        label: 'O',  color: '#2ca02c', style: 'circle'   },
        { key: 'FJ',      timeKey: 'FJ_time_user_ms',   label: 'J',  color: '#ff7f0e', style: 'triangle' },
        { key: 'FI',      timeKey: 'FI_time_user_ms',   label: 'I',  color: '#d62728', style: 'rectRot'  },
        { key: 'FM',      timeKey: 'FP_time_user_ms',   label: 'P',  color: '#7f2baf', style: 'rect'     },
        { key: 'FQ',      timeKey: 'FQ_time_ms',        label: 'Q',  color: '#d62728', style: 'circle',  guard: 'FQ_ref' },
        { key: 'F_earlyS', timeKey: 'F_earlyS_time_ms', label: 'eS', color: '#17becf', style: 'star'    },
      ];
      for (const m of markers) {
        const pts = [];
        for (let pi = 0; pi < nVisible; pi++) {
          const slot = pageSlots[pi];
          const pm = paramMatrix[slot];
          if (!pm || pm.error) continue;
          let rawY = pm[m.key];
          if (rawY == null) continue;
          if (m.guard && !pm[m.guard]) continue;
          let tMs;
          if (m.timeKey && pm[m.timeKey] != null) {
            tMs = pm[m.timeKey];
            // Interpolate the raw curve at this time so the marker sits on the trace
            const curveIdx = _slotToIndex(slot);
            const co = mcDataset.curves.find(c => c.index === curveIdx);
            const bv = co ? _basisValues(co, pm) : null;
            if (bv && bv.length === timeMs.length) {
              // Linear interpolation at tMs
              let lo = 0;
              for (let i = 1; i < timeMs.length; i++) {
                if (timeMs[i] >= tMs) { lo = i - 1; break; }
                lo = i;
              }
              const hi = Math.min(lo + 1, timeMs.length - 1);
              if (bv[lo] == null && bv[hi] != null) {
                // lo is in the dropped bg region but hi is valid — snap to hi
                rawY = bv[hi];
              } else if (bv[lo] == null || bv[hi] == null) {
                // fully inside the dropped background region — keep pm[m.key]
              } else if (lo === hi || timeMs[hi] === timeMs[lo]) {
                rawY = bv[lo];
              } else {
                const frac = (tMs - timeMs[lo]) / (timeMs[hi] - timeMs[lo]);
                rawY = bv[lo] + frac * (bv[hi] - bv[lo]);
              }
            }
          } else {
            // F0: find the time of the data point closest to the F0 value
            const curveIdx = _slotToIndex(slot);
            const co = mcDataset.curves.find(c => c.index === curveIdx);
            if (!co) continue;
            const bv = _basisValues(co, pm);
            let bestI = 0, bestD = Infinity;
            for (let i = 0; i < bv.length && i < timeMs.length; i++) {
              if (bv[i] == null) continue;
              const d = Math.abs(bv[i] - rawY);
              if (d < bestD) { bestD = d; bestI = i; }
            }
            tMs = timeMs[bestI];
          }
          // Apply normalization to the Y value
          const f0 = pm.F0, fm = pm.FM;
          let y = rawY;
          if (aggNorm === 'shifted_F0' && f0 != null)      y = rawY - f0;
          else if (aggNorm === 'shifted_FM' && fm != null)  y = rawY - fm;
          else if (aggNorm === 'double_norm' && f0 != null && fm != null && fm !== f0)
            y = (rawY - f0) / (fm - f0);
          pts.push({ x: tMs, y });
        }
        if (pts.length) {
          datasets.push({
            label: m.label,
            data: pts,
            showLine: false,
            pointStyle: m.style,
            pointRadius: 5,
            pointBorderColor: m.color,
            pointBackgroundColor: m.color + '66',
            pointBorderWidth: 1.5,
            borderColor: m.color,
            backgroundColor: m.color + '66',
            _isMarker: true,
          });
        }
      }
    }

    destroyChart('mc-aggregate-chart');
    chartInst['mc-aggregate-chart'] = new Chart(canvas, {
      type: 'scatter',
      data: { datasets },
      options: {
        animation: false,
        responsive: true,
        maintainAspectRatio: false,
        parsing: false,
        scales: {
          x: {
            type: 'logarithmic',
            title: { display: true, text: 'Time (ms)', font: { size: 12 } },
          },
          y: {
            title: { display: true, text: _normYLabel(aggNorm), font: { size: 12 } },
          },
        },
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              title: (items) => items.length ? items[0].dataset.label || '' : '',
              label: (item) => {
                const ds = item.dataset;
                if (ds._isMarker) {
                  return `${ds.label}: t = ${item.parsed.x.toFixed(3)} ms, ${_normYLabel(aggNorm)} = ${item.parsed.y.toFixed(aggNorm === 'double_norm' ? 3 : 1)}`;
                }
                const yLbl = _normYLabel(aggNorm);
                const prec = aggNorm === 'double_norm' ? 3 : 0;
                return `t = ${item.parsed.x.toFixed(3)} ms, ${yLbl} = ${item.parsed.y.toFixed(prec)}`;
              },
            },
          },
        },
        onClick: (evt, elems) => {
          if (!elems.length) return;
          const ds = chartInst['mc-aggregate-chart']?.data.datasets[elems[0].datasetIndex];
          if (ds && ds._mcSlot != null) fetchAndShowDetail(ds._mcSlot);
        },
      },
      plugins: [_ojipWhiteBgPlugin],
    });
    buildScrollLegend('mc-aggregate-chart');
  }

  function curvesPagePrev() {
    const range = _getCurveRange();
    const span = range.to - range.from + 1;
    const newFrom = Math.max(1, range.from - span);
    const newTo   = newFrom + span - 1;
    document.getElementById('mc-cv-from').value = newFrom;
    document.getElementById('mc-cv-to').value   = newTo;
    renderAggregateCurves();
  }

  function curvesPageNext() {
    const range = _getCurveRange();
    const span = range.to - range.from + 1;
    const newFrom = Math.min(range.total, range.from + span);
    const newTo   = Math.min(range.total, newFrom + span - 1);
    document.getElementById('mc-cv-from').value = newFrom;
    document.getElementById('mc-cv-to').value   = newTo;
    renderAggregateCurves();
  }

  // ── M8: Export (CSV / XLSX) — one layout for every path, see buildExportModel ──
  /** Parameter table as CSV: the columns of the xlsx Parameters sheet (server-built). */
  async function downloadParamsCSV() {
    if (!paramMatrix) return;
    try {
      const j = await postOjipExport(buildExportModel(null), 'csv');
      CyanoExport.saveBlob(new Blob([j.csv], { type: 'text/csv;charset=utf-8' }), j.filename);
    } catch (e) {
      alert('CSV export failed: ' + e.message);
    }
  }

  /** Full workbook: parameters, timing, group statistics, all curve sheets, Methods. */
  async function downloadParamsXLSX() {
    if (!paramMatrix) return;

    // Show spinner on the button while the workbook is built
    const btn = document.getElementById('mc-xlsx-btn');
    let origHTML, origClass;
    if (btn) {
      origHTML = btn.innerHTML;
      origClass = btn.className;
      btn.disabled = true;
      btn.className = origClass.replace('btn-outline-secondary', 'btn-secondary');
      btn.innerHTML = '<i class="fa fa-spinner fa-spin mr-1"></i>Generating\u2026';
    }
    // Double-yield: rAF schedules after next paint, setTimeout runs after that
    await new Promise(r => requestAnimationFrame(() => setTimeout(r, 20)));

    try {
      const all = { raw: true, shifted_F0: true, shifted_FM: true,
                    double_norm: true, uncorrected: true };
      const j = await postOjipExport(buildExportModel(all), 'xlsx');
      _downloadXlsxB64(j.xlsx_b64, j.filename);
    } catch (e) {
      alert('Excel export failed: ' + e.message);
    } finally {
      if (btn) {
        btn.innerHTML = origHTML;
        btn.className = origClass;
        btn.disabled = false;
      }
    }
  }

  /**
   * Export model of the batch (layout: website/ojip_export.py). All curves are
   * listed in Parameters (failed ones with n.d. values and the error in Status);
   * curve sheets hold the analysed curves only. Group = Line for OJIP Imaging.
   * @param {Object|null} which  curve sheets as for buildCurveSheets (null = none)
   */
  function buildExportModel(which) {
    const isExcel = mcDataset?.fluorometer === 'OJIPImaging';
    const refActive = _refFM.active;
    const pdefs = _exportParamDefs(refActive);
    const rows = (paramMatrix || []).filter(Boolean);
    const curveOf = r => mcDataset?.curves.find(c => c.index === _slotToIndex(r.slot)) || null;
    const groupOf = r => (isExcel ? (curveOf(r)?.line || null) : null);
    const samples = rows.map(r => {
      const co = curveOf(r);
      const s = { Group: groupOf(r), Sample: r.name || `#${r.slot + 1}`,
                  File: mcDataset?.filename || '', '#': r.slot + 1 };
      // real acquisition time only (OJIP Imaging has Day / Hour columns instead)
      const ts = co ? (_exportLocalIso(co.epochMs) || (isExcel ? null : co.timestamp)) : null;
      if (ts) s.Timestamp = ts;
      if (isExcel && co) Object.assign(s, { Line: co.line, Day: co.day, Hour: co.hours,
                                            Plant: co.plantId, Tray: co.trayId });
      if (r.error) s.error = r.error;
      else Object.assign(s, _exportSampleFields(r, pdefs, _confMin));
      return s;
    });

    const valid = rows.filter(r => !r.error);
    let curve_sheets = [], curve_groups = [];
    if (which && mcDataset && mcDataset.timeUs && valid.length) {
      curve_sheets = buildCurveSheets(valid, which);
      curve_groups = _curveCols(valid).map(c => groupOf(c.r));
    }

    const info = [['Mode', 'Multi-curve batch'], ['Data file', mcDataset?.filename || ''],
                  ['Curves analysed', valid.length], ['Curves failed', rows.length - valid.length],
                  ['Total curves', mcDataset?.curves.length ?? null],
                  ..._exportInfo(mcDataset?.fluorometer)];
    for (const [k, v] of Object.entries(mcDataset?.instrumentMeta || {})) {
      if (v != null) info.push([k, v]);
    }
    const em = mcDataset?.excelMeta;
    if (em) info.push(['Normalisation column', em.normColumn], ['Background / F0 points', em.bgMode],
                      ['Native time unit', em.timeUnit]);
    if (refActive) {
      info.push(['Reference FM', `${_refFM.mode} (FM of every curve replaced; own FM in "FM (own)")`]);
      info.push(['Reference FM values', Object.entries(_refFM.fmMap)
        .map(([k, v]) => `${k === '*' ? 'all curves' : k}: ${v}`).join('; ')]);
    }
    const groupNames = _exportGroupOrder(samples.map(s => s.Group));
    return {
      mode: 'multi',
      dataset: mcDataset?.stem || 'ojip_batch',
      info,
      group_definition: isExcel ? 'Line (genotype) column of the OJIP Imaging file' : null,
      params: pdefs, quality: EXPORT_QUALITY_COLS, timing: EXPORT_TIMING_COLS,
      samples, curve_sheets, curve_groups,
      dvt_control: _exportDvtControl(groupNames),
      images: [],
      methods_text: _formatMethodInfoText(_collectMethodInfo()),
    };
  }

  // ── M2-Excel: Client-side OJIP Imaging Excel parser ─────────────────
  function parseExcel(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        try { resolve(_parseExcelData(reader.result, file.name)); }
        catch(e) { reject(e); }
      };
      reader.onerror = () => reject(new Error('Failed to read Excel file'));
      reader.readAsArrayBuffer(file);
    });
  }

  // Metadata (non-signal) columns present in either OJIP-Imaging Excel layout.
  // Everything else in the header is treated as a candidate signal / normalization
  // column, so both "custom format 1" (Fo/Foi/Foj/Fop) and the newer "Long"
  // layout (Raw/Bg/F0/F0j_manual/…) are handled without a hard-coded column list.
  const EXCEL_META_COLS = new Set([
    'Tray ID', 'Tray Info', 'Plant ID', 'Position', 'Day', 'Hours', 'Lines',
    'ZT', 'ZT Corrected', 'TimePoint', 'LogTimePoint',
  ]);

  // Human-readable labels for the normalization-column dropdown.
  const EXCEL_NORM_LABELS = {
    Raw: 'Raw fluorescence',
    Bg: 'Bg (baseline-subtracted)',
    F0: 'F0 (O-normalized, 10–12 µs)',
    F0j_manual: 'F0j (norm. O & J, 2 ms)',
    F0i_manual: 'F0i (norm. O & I, 36 ms)',
    F0p_manual: 'F0p (norm. O & P, 280 ms)',
    Fo: 'Fo (normalized to O)',
    Foi: 'Foi (normalized to O and I)',
    Foj: 'Foj (normalized to O and J)',
    Fop: 'Fop (normalized to O and P)',
  };

  // Normalizations the tool can COMPUTE from a Raw column, per Sylvain's spec:
  //   Bg  = Raw − mean(Raw, 1–3 µs)
  //   F0  = Bg  / mean(Bg, 10–12 µs)
  //   F0j = F0  / F0(TimePoint = 2000 µs)
  //   F0i = F0  / F0(TimePoint = 36000 µs)
  //   F0p = F0  / F0(TimePoint = 280000 µs)
  // These require µs-scale TimePoints (the "Long" layout). Bg/F0/F0j/F0i/F0p are
  // pure per-curve SCALAR multiples of each other (dark baseline already at 0), so
  // they yield IDENTICAL JIP parameters — the choice only changes the transient
  // shown/exported. Raw is deliberately NOT offered: it retains the additive dark
  // offset (~hundreds of counts), which does NOT cancel in ratios like
  // Fv/Fm=(FM−F0)/FM and biases every F-ratio param — Raw is the source, not a
  // valid analysis target (_excelComputeNorm still handles it for internal use).
  const EXCEL_COMPUTABLE = ['Bg', 'F0', 'F0j_manual', 'F0i_manual', 'F0p_manual'];
  const EXCEL_JIP_REF_US = { F0j_manual: 2000, F0i_manual: 36000, F0p_manual: 280000 };

  function _excelInRange(t, lo, hi) { return t >= lo && t <= hi; }
  function _excelMean(arr) {
    let s = 0, n = 0;
    for (const v of arr) if (Number.isFinite(v)) { s += v; n++; }
    return n ? s / n : NaN;
  }

  /** Compute a normalization series from Raw for one curve (µs TimePoints). */
  function _excelComputeNorm(tpUs, raw, which) {
    if (which === 'Raw') return raw.slice();
    const base = _excelMean(raw.filter((_, i) => _excelInRange(tpUs[i], 1, 3)));
    const bg = raw.map(r => r - (Number.isFinite(base) ? base : 0));
    if (which === 'Bg') return bg;
    const oref = _excelMean(bg.filter((_, i) => _excelInRange(tpUs[i], 10, 12)));
    const denom0 = Number.isFinite(oref) && oref !== 0 ? oref : 1;
    const f0 = bg.map(b => b / denom0);
    if (which === 'F0') return f0;
    const refT = EXCEL_JIP_REF_US[which];
    let bi = 0, bd = Infinity;
    for (let i = 0; i < tpUs.length; i++) {
      const d = Math.abs(tpUs[i] - refT);
      if (d < bd) { bd = d; bi = i; }
    }
    const denom = Number.isFinite(f0[bi]) && f0[bi] !== 0 ? f0[bi] : 1;
    return f0.map(v => v / denom);
  }

  /** Median of a numeric array (ignoring non-finite), NaN if empty. */
  function _excelMedian(arr) {
    const v = arr.filter(Number.isFinite).sort((a, b) => a - b);
    if (!v.length) return NaN;
    const m = v.length >> 1;
    return v.length % 2 ? v[m] : (v[m - 1] + v[m]) / 2;
  }

  // Parse the workbook into a raw, choice-independent payload. The actual
  // normalization column, background mode and curve naming are chosen in the
  // selection modal AFTER upload, so this step retains every candidate column
  // per timepoint; `resolveExcelDataset` then turns those choices into the
  // curve values / time axis / names consumed by the pipeline.
  function _parseExcelData(buffer, filename) {
    const wb = XLSX.read(buffer, { type: 'array' });
    const ws = wb.Sheets[wb.SheetNames[0]];
    const rows = XLSX.utils.sheet_to_json(ws, { defval: '' });

    if (!rows.length) throw new Error('Excel file is empty');

    // Validate expected columns
    const requiredCols = ['Day', 'Hours', 'Lines', 'TimePoint'];
    const headers = Object.keys(rows[0]);
    for (const col of requiredCols) {
      if (!headers.includes(col))
        throw new Error(`Missing required column: "${col}". Expected columns: ${requiredCols.join(', ')}`);
    }

    // Candidate signal columns = everything that is not metadata.
    const dataCols = headers.filter(h => !EXCEL_META_COLS.has(h));
    const hasRaw = headers.includes('Raw');

    // ── time-unit detection ────────────────────────────────────────────────
    // "Custom format 1" stores TimePoint in ms (0.1 … ~2900); the "Long" layout
    // stores it in µs (1 … ~2.5e6). Detect µs from the presence of a Raw column
    // or from a max TimePoint well beyond any plausible ms value, then convert to
    // ms so the rest of the pipeline (which assumes ms for OJIPImaging) is
    // untouched.
    let tpMax = 0;
    for (const row of rows) {
      const t = parseFloat(row['TimePoint']);
      if (Number.isFinite(t) && t > tpMax) tpMax = t;
    }
    const isMicro = hasRaw || tpMax > 10000;
    const tScale = isMicro ? 0.001 : 1.0;          // native TimePoint → ms

    // ── available normalization columns ─────────────────────────────────────
    // With a Raw column the tool computes the full Bg/F0/F0j/F0i/F0p family
    // itself (owning the definition, so a Raw-only file also works); otherwise
    // it offers whatever signal columns the file already carries.
    const availableNormCols = hasRaw ? EXCEL_COMPUTABLE.slice() : dataCols.slice();
    if (!availableNormCols.length)
      throw new Error('No fluorescence/normalization columns found in the Excel file.');

    // Group rows by (Plant ID, Day, Hours) to reconstruct curves. Store all
    // candidate columns per timepoint so any normalization can be resolved.
    const hasPlantId = headers.includes('Plant ID');
    const curveMap = new Map();

    for (const row of rows) {
      const plantId = hasPlantId ? row['Plant ID'] : `${row['Lines']}_${row['Position'] || ''}`;
      const key = `${plantId}||${row['Day']}||${row['Hours']}`;

      if (!curveMap.has(key)) {
        curveMap.set(key, {
          plantId: plantId,
          line: row['Lines'] || '',
          day: row['Day'] || '',
          hours: row['Hours'] || '',
          position: row['Position'] || '',
          trayId: row['Tray ID'] || '',
          points: [],
        });
      }
      const rec = { t: parseFloat(row['TimePoint']) };
      for (const c of dataCols) rec[c] = parseFloat(row[c]);
      curveMap.get(key).points.push(rec);
    }

    let sharedTpNative = null;
    const rawCurves = [];
    const uniqueLines = new Set(), uniqueDays = new Set(), uniqueHours = new Set();
    let idx = 0;

    for (const [, meta] of curveMap) {
      meta.points.sort((a, b) => a.t - b.t);
      const tpNative = meta.points.map(p => p.t);
      if (!sharedTpNative) sharedTpNative = tpNative;
      rawCurves.push({ meta, tpNative, index: idx });
      uniqueLines.add(meta.line);
      uniqueDays.add(meta.day);
      uniqueHours.add(meta.hours);
      idx++;
    }

    if (!sharedTpNative || !rawCurves.length)
      throw new Error('No valid OJIP curves found in the Excel file.');

    const dataset = {
      fluorometer: 'OJIPImaging',
      filename: filename,
      stem: filename.replace(/\.[^.]+$/, ''),
      instrumentMeta: {
        flash_wavelength_nm: null, flash_percent: null, flash_intensity_uE: null,
        super_wavelength_nm: null, super_percent: null, super_intensity_uE: null,
        actinic_wavelength_nm: null, actinic_percent: null, actinic_intensity_uE: null,
      },
      // Raw payload retained so the modal's normalization / background / naming
      // choices can be (re)applied without re-reading the workbook.
      _excel: {
        rawCurves, sharedTpNative, dataCols, hasRaw, isMicro, tScale,
        availableNormCols,
        uniqueLines: [...uniqueLines].sort(),
        uniqueDays: [...uniqueDays].sort(),
        uniqueHours: [...uniqueHours].sort(),
      },
    };

    // Resolve once with defaults so the modal can list curves immediately.
    return resolveExcelDataset(dataset, null, null);
  }

  /**
   * (Re)build curve values / time axis / names for an OJIP-Imaging dataset from
   * the chosen normalization column and background mode. Mutates and returns the
   * dataset. Called first with defaults at parse time, then again from the
   * selection modal (via mcStartAnalysis) once the user has picked options.
   */
  function resolveExcelDataset(dataset, normCol, bgMode) {
    const x = dataset && dataset._excel;
    if (!x) return dataset;

    // Resolve the normalization column against what this file offers.
    if (!x.availableNormCols.includes(normCol))
      normCol = ['F0', 'Fo'].find(c => x.availableNormCols.includes(c)) || x.availableNormCols[0];
    bgMode = (bgMode === 'strip' || bgMode === 'keep') ? bgMode : 'strip';

    // Per-curve normalization series (still on the full native axis) + name.
    const curveSeries = x.rawCurves.map(rc => {
      const m = rc.meta;
      const series = x.hasRaw
        ? _excelComputeNorm(rc.tpNative, m.points.map(p => p.Raw), normCol)
        : m.points.map(p => p[normCol]);
      const name = ExcelNaming.buildName({
        line: m.line, day: m.day, hours: m.hours,
        plantId: m.plantId, position: m.position, trayId: m.trayId, index: rc.index });
      return { series, name };
    });

    // ── background / F0 handling (applied globally — shared time axis) ──────
    const nT = x.sharedTpNative.length;
    let sharedTimeMs, resolvedValues;

    if (bgMode !== 'keep' && x.isMicro) {
      // "Long" µs layout — the first six timepoints are synthetic (TOMI-3
      // pump-and-probe):
      //   1, 2, 3 µs   = background (dark) readings     → drop entirely
      //   10, 11, 12 µs = F0 (O-step, 3 noisy samples)  → average into one
      //                     point placed at 100 µs (0.1 ms)
      // Everything from 500 µs onward is real OJIP kinetics, kept as-is.
      // Placing averaged F0 at 100 µs (= 0.1 ms) matches the historical
      // summary-file format and fills the visual gap on a log-time plot.
      const f0Idx = [], restIdx = [];
      for (let i = 0; i < nT; i++) {
        const tp = x.sharedTpNative[i];
        if (tp >= 10 && tp <= 12)  f0Idx.push(i);
        else if (tp > 12)          restIdx.push(i);
        // tp < 10 (1–3 µs background) → dropped
      }
      const F0_PLACED_US = 100;                  // 0.1 ms on the log axis
      const hasF0pts = f0Idx.length > 0;
      const timeParts = hasF0pts
        ? [F0_PLACED_US, ...restIdx.map(i => x.sharedTpNative[i])]
        : restIdx.map(i => x.sharedTpNative[i]);
      sharedTimeMs = new Float64Array(timeParts.map(t => t * x.tScale));

      resolvedValues = curveSeries.map(cs => {
        let vals;
        if (hasF0pts) {
          const f0Vals = f0Idx.map(i => cs.series[i]).filter(Number.isFinite);
          const f0Avg = f0Vals.length
            ? f0Vals.reduce((a, b) => a + b, 0) / f0Vals.length : NaN;
          vals = [f0Avg, ...restIdx.map(i => cs.series[i])];
        } else {
          vals = restIdx.map(i => cs.series[i]);
        }
        return new Float64Array(vals);
      });
    } else if (bgMode !== 'keep') {
      // ms layout ("custom format 1"): drop leading dark/background points
      // that jump ≥3× up to the next point (median across curves).
      let firstKeep = 0;
      const medAt = i => _excelMedian(curveSeries.map(c => c.series[i]));
      while (firstKeep < nT - 1) {
        const a = medAt(firstKeep), b = medAt(firstKeep + 1);
        if (Number.isFinite(a) && Number.isFinite(b) && a > 0 && b / a >= 3) firstKeep++;
        else break;
      }
      if (firstKeep >= nT) firstKeep = 0;
      sharedTimeMs = new Float64Array(
        x.sharedTpNative.slice(firstKeep).map(t => t * x.tScale));
      resolvedValues = curveSeries.map(cs =>
        new Float64Array(cs.series.slice(firstKeep)));
    } else {
      // 'keep' mode — no dropping, no collapsing
      sharedTimeMs = new Float64Array(
        x.sharedTpNative.map(t => t * x.tScale));
      resolvedValues = curveSeries.map(cs => new Float64Array(cs.series));
    }

    dataset.curves = x.rawCurves.map((rc, i) => {
      const m = rc.meta;
      return {
        index: rc.index,
        colIndex: rc.index + 1,
        timestamp: `${m.day} ${m.hours}`,
        epochMs: NaN,
        protocol: 'OJIP',
        values: resolvedValues[i],
        line: m.line, day: m.day, hours: m.hours,
        plantId: m.plantId, position: m.position, trayId: m.trayId,
        curveName: curveSeries[i].name,
      };
    });
    dataset.timeUs = sharedTimeMs;   // actually ms; field name kept for pipeline compat
    dataset.totalColumns = dataset.curves.length;
    dataset.excelMeta = {
      normColumn: normCol,
      availableNormCols: x.availableNormCols,
      timeUnit: x.isMicro ? 'µs' : 'ms',
      bgMode: bgMode,
      droppedBg: nT - sharedTimeMs.length,
      uniqueLines: x.uniqueLines,
      uniqueDays: x.uniqueDays,
      uniqueHours: x.uniqueHours,
    };
    return dataset;
  }

  /** Repopulate the normalization-column dropdown to match the parsed file. */
  function _repopulateNormColSelect(availableNormCols, selected) {
    const sel = document.getElementById('excel-norm-col');
    if (!sel || !availableNormCols) return;
    sel.innerHTML = availableNormCols.map(c =>
      `<option value="${c}"${c === selected ? ' selected' : ''}>${EXCEL_NORM_LABELS[c] || c}</option>`
    ).join('');
  }

  // ── M2-Excel: Selection modal adaptations ──────────────────────────
  function showExcelSelectionModal(dataset) {
    const modal   = document.getElementById('mc-selection-modal');
    const tbody   = document.getElementById('mc-curve-tbody');
    const countEl = document.getElementById('mc-curve-count');
    const selEl   = document.getElementById('mc-selected-count');
    const dateEl  = document.getElementById('mc-date-range');
    const fileEl  = document.getElementById('mc-filename');
    const headerEl = document.getElementById('mc-table-header');
    const filtersEl = document.getElementById('mc-excel-filters');
    const namingRow = document.getElementById('mc-naming')?.closest('.form-group');

    fileEl.textContent = dataset.filename;
    countEl.textContent = dataset.curves.length;
    const em = dataset.excelMeta;
    const bgTxt = em.bgMode === 'keep'
      ? 'background kept'
      : (em.droppedBg ? `bg 1\u20133 \u00b5s dropped, F0 10\u201312 \u00b5s averaged \u2192 0.1 ms` : 'no bg change');
    dateEl.textContent = `${em.uniqueLines.length} lines, ${em.uniqueDays.length} days, ` +
                         `norm: ${em.normColumn}, TimePoint in ${em.timeUnit}, ${bgTxt}`;

    // Reflect the columns actually present in this file in the dropdown, so the
    // normalization choice matches the file.
    _repopulateNormColSelect(em.availableNormCols, em.normColumn);
    const bgSel = document.getElementById('excel-bg-mode');
    if (bgSel) bgSel.value = em.bgMode || 'strip';

    // Show the Excel import options (normalization / background / naming), which
    // now live inside this modal, and hide the FluorPen naming dropdown.
    const exOpts = document.getElementById('excel-options');
    if (exOpts) exOpts.style.display = '';
    if (namingRow) namingRow.style.display = 'none';

    // Show Excel filters
    if (filtersEl) {
      filtersEl.style.display = '';
      _populateFilterSelect('mc-filter-line', dataset.excelMeta.uniqueLines, 'All lines');
      _populateFilterSelect('mc-filter-day',  dataset.excelMeta.uniqueDays,  'All days');
      _populateFilterSelect('mc-filter-hour', dataset.excelMeta.uniqueHours, 'All hours');
    }

    // Update table header for Excel data
    if (headerEl) {
      headerEl.innerHTML =
        `<th style="width:30px;"><input type="checkbox" checked onchange="this.checked ? MC.selectAll() : MC.deselectAll()"></th>` +
        `<th style="width:40px;">#</th>` +
        `<th>Line</th>` +
        `<th>Day</th>` +
        `<th>Hour</th>` +
        `<th>Plant ID</th>`;
    }

    // Build table rows
    tbody.innerHTML = '';
    for (const c of dataset.curves) {
      const tr = document.createElement('tr');
      tr.dataset.line  = c.line;
      tr.dataset.day   = c.day;
      tr.dataset.hours = c.hours;
      tr.innerHTML =
        `<td><input type="checkbox" class="mc-curve-cb" data-idx="${c.index}" checked></td>` +
        `<td>${c.index + 1}</td>` +
        `<td>${c.line}</td>` +
        `<td>${c.day}</td>` +
        `<td>${c.hours}</td>` +
        `<td class="small">${c.plantId}</td>`;
      tbody.appendChild(tr);
    }

    // ── Duplicate detection (client-side, same as FluorPen/HandyPEA path) ──
    _dupMap = new Map();
    _dupOrigNames = new Map();
    const seen = new Map();
    for (const c of dataset.curves) {
      const key = JSON.stringify(c.values);
      if (seen.has(key)) {
        _dupMap.set(c.index, seen.get(key));
      } else {
        seen.set(key, c.index);
      }
    }
    const dupCtrl = document.getElementById('mc-dup-control');
    if (dupCtrl) {
      if (_dupMap.size > 0) {
        document.getElementById('mc-dup-count').textContent = _dupMap.size;
        document.getElementById('mc-dup-mode').value = 'drop';
        dupCtrl.style.display = '';
        _applyDupDrop();
      } else {
        dupCtrl.style.display = 'none';
      }
    }

    _updateSelCount();

    $(modal).modal('show');
  }

  function _populateFilterSelect(selectId, values, placeholder) {
    const sel = document.getElementById(selectId);
    if (!sel) return;
    sel.innerHTML = `<option value="" selected>${placeholder}</option>` +
      values.map(v => `<option value="${v}">${v}</option>`).join('');
  }

  function applyExcelFilters() {
    const lineVal = _getMultiSelectValues('mc-filter-line');
    const dayVal  = _getMultiSelectValues('mc-filter-day');
    const hourVal = _getMultiSelectValues('mc-filter-hour');

    const rows = document.querySelectorAll('#mc-curve-tbody tr');
    for (const tr of rows) {
      const cb = tr.querySelector('.mc-curve-cb');
      const matchLine = !lineVal.length || lineVal.includes(tr.dataset.line);
      const matchDay  = !dayVal.length  || dayVal.includes(tr.dataset.day);
      const matchHour = !hourVal.length || hourVal.includes(tr.dataset.hours);
      const match = matchLine && matchDay && matchHour;
      if (cb) cb.checked = match;
      tr.style.display = ''; // always show row, just toggle checkbox
    }
    _updateSelCount();
  }

  function clearExcelFilters() {
    ['mc-filter-line', 'mc-filter-day', 'mc-filter-hour'].forEach(id => {
      const sel = document.getElementById(id);
      if (sel) sel.selectedIndex = 0;
    });
    document.querySelectorAll('.mc-curve-cb').forEach(cb => cb.checked = true);
    _updateSelCount();
  }

  function _getMultiSelectValues(selectId) {
    const sel = document.getElementById(selectId);
    if (!sel) return [];
    return [...sel.selectedOptions].map(o => o.value).filter(v => v !== '');
  }

  // Override getCurveName for Excel datasets
  function getExcelCurveName(curve) {
    return curve.curveName || `${curve.line}_${curve.day}_${curve.hours}`;
  }

  // ── Grouped OJIP Curve Panels ────────────────────────────────────────

  function _destroyAllPanelCharts() {
    for (const id of _panelChartIds) destroyChart(id);
    _panelChartIds = [];
  }

  // ── Compare mode helpers ────────────────────────────────────────────

  /**
   * Render a clickable badge row for a metadata field.
   * Generic — used for both primary and sub-group badge rows.
   *
   * @param {HTMLElement} container   Element to render into
   * @param {string}      field       Metadata field name (e.g. 'line', 'hours')
   * @param {string[]}    validSlots  Slot list to collect unique values from
   * @param {Set}         selectedSet Set to read/write selection state into
   * @param {Function}    onChangeFn  Called when selection changes
   * @param {string}      [labelPrefix] Optional prefix (e.g. "Lines:")
   * @param {boolean}     [forceReinit] Force re-select all (e.g. when field changed)
   * @returns {string[]}  Sorted unique values
   */
  function _renderBadgeRow(container, field, validSlots, selectedSet,
                            onChangeFn, labelPrefix, forceReinit) {
    if (!container) return [];

    // Collect unique values
    const valueSet = new Set();
    for (const slot of validSlots) {
      const meta = _slotMeta(slot);
      if (meta) valueSet.add(String(meta[field] ?? 'unknown'));
    }

    // Numeric-aware sort
    const sorted = [...valueSet].sort((a, b) => {
      const na = parseFloat(a.replace(/[^\d.]/g, ''));
      const nb = parseFloat(b.replace(/[^\d.]/g, ''));
      if (!isNaN(na) && !isNaN(nb)) return na - nb;
      return a.localeCompare(b);
    });

    // Auto-select all when forced (field changed) or when set is completely stale
    // (has values but none match current data). Empty set = user chose "None", respect it.
    const hasAnyValid = selectedSet.size > 0 &&
                        [...selectedSet].some(v => valueSet.has(v));
    if (forceReinit || (!hasAnyValid && selectedSet.size > 0)) {
      selectedSet.clear();
      sorted.forEach(v => selectedSet.add(v));
    }

    container.innerHTML = '';

    // Optional prefix label
    if (labelPrefix) {
      const lbl = document.createElement('span');
      lbl.style.cssText = 'font-size:0.78em; font-weight:600; margin-right:4px; color:#495057;';
      lbl.textContent = labelPrefix;
      container.appendChild(lbl);
    }

    // Select all / Deselect all links
    const links = document.createElement('span');
    links.style.cssText = 'font-size:0.78em; margin-right:6px;';
    const selAll = document.createElement('a');
    selAll.href = '#'; selAll.textContent = 'All';
    selAll.style.cssText = 'margin-right:4px; text-decoration:underline; cursor:pointer;';
    selAll.onclick = (e) => {
      e.preventDefault();
      sorted.forEach(v => selectedSet.add(v));
      onChangeFn();
    };
    const deselAll = document.createElement('a');
    deselAll.href = '#'; deselAll.textContent = 'None';
    deselAll.style.cssText = 'text-decoration:underline; cursor:pointer;';
    deselAll.onclick = (e) => {
      e.preventDefault();
      selectedSet.clear();
      onChangeFn();
    };
    links.appendChild(selAll);
    links.appendChild(document.createTextNode(' / '));
    links.appendChild(deselAll);
    container.appendChild(links);

    // One badge per value
    for (const val of sorted) {
      const badge = document.createElement('span');
      const active = selectedSet.has(val);
      badge.className = 'badge ' + (active ? 'badge-primary' : 'badge-secondary');
      badge.style.cssText = 'cursor:pointer; margin:2px; padding:4px 8px; font-size:0.82em;' +
                            (active ? '' : ' opacity:0.4;');
      badge.textContent = val;
      badge.onclick = () => {
        if (selectedSet.has(val)) selectedSet.delete(val);
        else selectedSet.add(val);
        onChangeFn();
      };
      container.appendChild(badge);
    }

    return sorted;
  }

  /**
   * Return normalized value array for a curve, using F0/FM from paramMatrix.
   * @param {string} [norm] - normalization mode; defaults to mc-panel-norm dropdown value
   */
  function _getNormValues(curveObj, slot, norm) {
    if (norm === undefined) norm = document.getElementById('mc-panel-norm')?.value || 'raw';
    const pm = paramMatrix?.find(r => r.slot === slot);
    const raw = _basisValues(curveObj, pm);
    if (norm === 'raw') return raw;

    if (!pm) return raw;
    const f0 = pm.F0, fm = pm.FM;
    if (f0 == null || fm == null) return raw;

    if (norm === 'shifted_F0') return raw.map(v => v == null ? null : v - f0);
    if (norm === 'shifted_FM') return raw.map(v => v == null ? null : v - fm);
    if (norm === 'double_norm') {
      const fv = fm - f0;
      if (fv === 0) return raw;
      return raw.map(v => v == null ? null : (v - f0) / fv);
    }
    return raw;
  }

  /**
   * The transient the parameters were actually computed on, index-aligned
   * with mcDataset.timeUs. The backend reports per curve how it differs from
   * the upload (`basis_drop` leading points removed, `basis_offset`
   * subtracted — AquaPen/FluorPen background, see _basis_correction() in
   * OJIP_data_analysis.py); dropped points come back as null.
   * Never plot/export curveObj.values next to F0/FJ/FI/FM: for AquaPen they
   * still contain the 11 µs Bckg reading, so every value is offset by it.
   */
  function _basisValues(curveObj, pm) {
    const drop = (pm && pm.basis_drop) || 0;
    const off  = (pm && pm.basis_offset) || 0;
    const out = new Array(curveObj.values.length);
    for (let i = 0; i < out.length; i++) {
      const v = curveObj.values[i];
      out[i] = (i < drop || v == null) ? null : v - off;
    }
    return out;
  }

  /** Shared time axis in ms (OJIPImaging & PlantECG timeUs already holds ms). */
  function _datasetTimeMs() {
    if (mcDataset.excelMeta || mcDataset.fluorometer === 'PlantECG')
      return Array.from(mcDataset.timeUs);
    return Array.from(mcDataset.timeUs).map(t => t * 0.001);
  }

  const CURVE_SHEETS = [
    // [norm key, sheet name] — sheet names match the single-file export
    ['raw',         'OJIP_raw'],
    ['shifted_F0',  'OJIP_to_zero'],
    ['shifted_FM',  'OJIP_to_max'],
    ['double_norm', 'OJIP_norm'],
  ];

  /**
   * Build curve-data sheets (array-of-arrays) for the given paramMatrix rows.
   * @param {Array}  rows   valid paramMatrix rows (one column each)
   * @param {Object} which  {raw, shifted_F0, shifted_FM, double_norm, uncorrected}
   * @returns {Array<{name: string, aoa: Array[]}>}
   *
   * Every sheet is on the analysis basis (_basisValues), so interpolating
   * OJIP_raw at t(FJ) reproduces FJ exactly. `uncorrected` adds the values
   * as uploaded — only emitted when some curve was actually corrected.
   * Time rows where every curve is null (dropped background points) are omitted.
   */
  /** One curve-sheet column per row that has parsed curve data (same order as rows). */
  function _curveCols(rows) {
    const cols = [];
    for (const r of rows) {
      const co = mcDataset.curves.find(c => c.index === _slotToIndex(r.slot));
      if (co) cols.push({ r, co, name: r.name || `#${r.slot + 1}` });
    }
    return cols;
  }

  function buildCurveSheets(rows, which) {
    const timeMs = _datasetTimeMs();
    const cols = _curveCols(rows);
    const header = ['time_ms', ...cols.map(c => c.name)];
    const toAoa = (series) => {
      const aoa = [header];
      for (let i = 0; i < timeMs.length; i++) {
        const row = series.map(s => (s[i] != null && isFinite(s[i])) ? s[i] : '');
        if (row.every(v => v === '')) continue;
        aoa.push([timeMs[i], ...row]);
      }
      return aoa;
    };
    const sheets = [];
    for (const [norm, sheetName] of CURVE_SHEETS) {
      if (!which[norm]) continue;
      sheets.push({ name: sheetName,
                    aoa: toAoa(cols.map(c => _getNormValues(c.co, c.r.slot, norm))) });
    }
    const corrected = cols.some(c => (c.r.basis_drop || 0) > 0 || (c.r.basis_offset || 0) !== 0);
    if (which.uncorrected && corrected) {
      sheets.push({ name: 'OJIP_uncorrected',
                    aoa: toAoa(cols.map(c => Array.from(c.co.values))) });
    }
    return sheets;
  }

  /** Y-axis label for a normalization mode.
   * @param {string} [norm] - defaults to mc-panel-norm dropdown value */
  function _normYLabel(norm) {
    if (norm === undefined) norm = document.getElementById('mc-panel-norm')?.value || 'raw';
    if (norm === 'shifted_F0') return 'F \u2212 F\u2080';
    if (norm === 'shifted_FM') return 'F \u2212 F_M';
    if (norm === 'double_norm') return '(F \u2212 F\u2080) / (F_M \u2212 F\u2080)';
    return 'Fluorescence (a.u.)';
  }

  /**
   * Compute per-timepoint mean and sample SD for each color group
   * within a subset of curve slots.
   */
  function _calcPanelGroupStats(slots, colorField, timeMs) {
    const groups = new Map(); // groupVal → [slot, ...]
    for (const slot of slots) {
      const meta = _slotMeta(slot);
      if (!meta) continue;
      const gv = colorField ? (meta[colorField] || 'unknown') : 'all';
      if (!groups.has(gv)) groups.set(gv, []);
      groups.get(gv).push(slot);
    }

    const nTime = timeMs.length;
    const result = new Map();

    for (const [gv, gSlots] of groups) {
      const mean = new Float64Array(nTime);
      const sd   = new Float64Array(nTime);

      // Precompute normalized arrays per slot
      const slotVals = [];
      for (const s of gSlots) {
        const idx = _slotToIndex(s);
        const curveObj = mcDataset.curves.find(c => c.index === idx);
        if (curveObj) slotVals.push(_getNormValues(curveObj, s));
      }

      for (let t = 0; t < nTime; t++) {
        let sum = 0, sum2 = 0, count = 0;
        for (const vals of slotVals) {
          const v = vals[t];
          if (v == null || !isFinite(v)) continue;
          sum += v; sum2 += v * v; count++;
        }
        if (count > 0) {
          mean[t] = sum / count;
          sd[t] = count > 1
            ? Math.sqrt((sum2 - sum * sum / count) / (count - 1))
            : 0;
        }
      }
      result.set(gv, { mean, sd, slots: gSlots, n: gSlots.length });
    }
    return result;
  }

  /**
   * Build Chart.js datasets for one panel.
   */
  function _buildPanelDatasets(panelSlots, colorField, displayMode, timeMs) {
    const stats = _calcPanelGroupStats(panelSlots, colorField, timeMs);
    const sortedGroups = [...stats.keys()].sort();
    const nGroups = sortedGroups.length;
    const datasets = [];

    sortedGroups.forEach((gv, gi) => {
      const { mean, sd, slots: gSlots } = stats.get(gv);
      const color   = sampleColor(gi, nGroups);
      const sdColor = sampleColor(gi, nGroups, 0.15);

      if (displayMode === 'meansd' || displayMode === 'both') {
        // Upper SD band (fill to next dataset)
        datasets.push({
          label: '', showLine: true, pointRadius: 0,
          borderWidth: 0, borderColor: 'transparent', backgroundColor: sdColor,
          data: timeMs.map((t, j) => ({ x: t, y: mean[j] + sd[j] })),
          fill: '+1',
        });
        // Lower SD band
        datasets.push({
          label: '', showLine: true, pointRadius: 0,
          borderWidth: 0, borderColor: 'transparent', backgroundColor: sdColor,
          data: timeMs.map((t, j) => ({ x: t, y: mean[j] - sd[j] })),
          fill: false,
        });
        // Mean line
        datasets.push({
          label: gv, showLine: true, pointRadius: 0,
          borderWidth: 2, borderColor: color, backgroundColor: 'transparent',
          data: timeMs.map((t, j) => ({ x: t, y: mean[j] })),
          fill: false,
        });
      }

      if (displayMode === 'individual' || displayMode === 'both') {
        const indivAlpha = displayMode === 'both' ? 0.2 : 0.5;
        const indivWidth = displayMode === 'both' ? 0.7 : 1.0;
        const indivColor = sampleColor(gi, nGroups, indivAlpha);

        for (let si = 0; si < gSlots.length; si++) {
          const slot = gSlots[si];
          const idx = _slotToIndex(slot);
          const curveObj = mcDataset.curves.find(c => c.index === idx);
          if (!curveObj) continue;
          const normVals = _getNormValues(curveObj, slot);
          datasets.push({
            label: (displayMode === 'individual' && si === 0) ? gv : '',
            showLine: true, pointRadius: 0,
            borderWidth: indivWidth, borderColor: indivColor,
            backgroundColor: 'transparent',
            data: timeMs.map((t, j) => ({ x: t, y: normVals[j] })),
            fill: false, _mcSlot: slot,
          });
        }
      }
    });
    return datasets;
  }

  /**
   * Create one grid cell: heading + canvas + chart instance.
   */
  function _createPanelChart(grid, panelValue, title, slots,
                             colorField, displayMode, timeMs, yRange) {
    const cell = document.createElement('div');
    cell.style.cssText = 'border:1px solid #dee2e6; border-radius:4px; padding:6px;';

    const heading = document.createElement('div');
    heading.style.cssText = 'font-size:0.82em; font-weight:600; margin-bottom:4px; ' +
                            'text-align:center; color:#495057;';
    heading.textContent = title;
    cell.appendChild(heading);

    const wrapper = document.createElement('div');
    wrapper.style.cssText = 'position:relative; height:220px;';
    const canvas = document.createElement('canvas');
    const canvasId = 'mc-panel-' + String(panelValue).replace(/[^a-zA-Z0-9]/g, '_');
    canvas.id = canvasId;
    wrapper.appendChild(canvas);
    cell.appendChild(wrapper);

    const info = document.createElement('small');
    info.className = 'text-muted';
    info.style.fontSize = '0.75em';
    info.textContent = `n = ${slots.length} curves`;
    cell.appendChild(info);

    grid.appendChild(cell);

    const datasets = _buildPanelDatasets(slots, colorField, displayMode, timeMs);

    chartInst[canvasId] = new Chart(canvas, {
      type: 'scatter',
      data: { datasets },
      options: {
        animation: false,
        responsive: true,
        maintainAspectRatio: false,
        parsing: false,
        scales: {
          x: {
            type: 'logarithmic',
            title: { display: true, text: 'Time (ms)', font: { size: 10 } },
            ticks: { font: { size: 9 } },
            grid: { display: false },
          },
          y: Object.assign(
            {
              title: { display: true, text: _normYLabel(), font: { size: 10 } },
              ticks: { font: { size: 9 } },
              grid: { display: false },
            },
            yRange ? { min: yRange.min, max: yRange.max } : {}
          ),
        },
        plugins: {
          legend: {
            display: true,
            position: 'right',
            labels: {
              font: { size: 9 }, padding: 4,
              boxWidth: 10, boxHeight: 6,
              filter: item => item.text !== '',
            },
          },
          tooltip: {
            enabled: true, mode: 'nearest', intersect: false,
            callbacks: {
              title: items => items.length ? items[0].dataset.label || '' : '',
              label: item => {
                const yLbl = _normYLabel();
                return `t = ${item.parsed.x.toFixed(2)} ms, ${yLbl} = ${item.parsed.y.toFixed(3)}`;
              },
            },
          },
        },
        onClick: (evt, elems) => {
          if (!elems.length) return;
          const ds = chartInst[canvasId]?.data.datasets[elems[0].datasetIndex];
          if (ds && ds._mcSlot != null) fetchAndShowDetail(ds._mcSlot);
        },
      },
      plugins: [_ojipWhiteBgPlugin, { id: 'panelBorder', afterDraw(ch) {
        const a = ch.chartArea, c = ch.ctx; c.save();
        c.strokeStyle = '#000'; c.lineWidth = 1;
        c.strokeRect(a.left, a.top, a.right - a.left, a.bottom - a.top);
        c.restore();
      }}],
    });
    _panelChartIds.push(canvasId);
  }

  /**
   * Push Chart.js datasets for one comparison group (mean±SD + individuals).
   * Mutates the `datasets` array in place.
   */
  function _pushComparisonDatasets(datasets, label, gSlots, color, sdColor,
                                    displayMode, timeMs) {
    const nTime = timeMs.length;
    const mean = new Float64Array(nTime);
    const sd   = new Float64Array(nTime);
    // Precompute normalized arrays per slot
    const slotNorm = new Map();
    for (const s of gSlots) {
      const idx = _slotToIndex(s);
      const curveObj = mcDataset.curves.find(c => c.index === idx);
      if (curveObj) slotNorm.set(s, _getNormValues(curveObj, s));
    }
    for (let t = 0; t < nTime; t++) {
      let sum = 0, sum2 = 0, count = 0;
      for (const s of gSlots) {
        const vals = slotNorm.get(s);
        if (!vals) continue;
        const v = vals[t];
        if (v == null || !isFinite(v)) continue;
        sum += v; sum2 += v * v; count++;
      }
      if (count > 0) {
        mean[t] = sum / count;
        sd[t] = count > 1
          ? Math.sqrt((sum2 - sum * sum / count) / (count - 1)) : 0;
      }
    }

    if (displayMode === 'meansd' || displayMode === 'both') {
      datasets.push({
        label: '', showLine: true, pointRadius: 0,
        borderWidth: 0, borderColor: 'transparent', backgroundColor: sdColor,
        data: timeMs.map((t, j) => ({ x: t, y: mean[j] + sd[j] })),
        fill: '+1',
      });
      datasets.push({
        label: '', showLine: true, pointRadius: 0,
        borderWidth: 0, borderColor: 'transparent', backgroundColor: sdColor,
        data: timeMs.map((t, j) => ({ x: t, y: mean[j] - sd[j] })),
        fill: false,
      });
      datasets.push({
        label: `${label} (n=${gSlots.length})`, showLine: true, pointRadius: 0,
        borderWidth: 2, borderColor: color, backgroundColor: 'transparent',
        data: timeMs.map((t, j) => ({ x: t, y: mean[j] })),
        fill: false,
      });
    }

    if (displayMode === 'individual' || displayMode === 'both') {
      const indivAlpha = displayMode === 'both' ? 0.2 : 0.5;
      const indivWidth = displayMode === 'both' ? 0.7 : 1.0;
      // Derive individual color with alpha from the base HSL color
      const indivColor = color.replace(')', `,${indivAlpha})`).replace('hsl(', 'hsla(');

      for (let si = 0; si < gSlots.length; si++) {
        const slot = gSlots[si];
        const idx = _slotToIndex(slot);
        const curveObj = mcDataset.curves.find(c => c.index === idx);
        if (!curveObj) continue;
        const normVals = _getNormValues(curveObj, slot);
        datasets.push({
          label: (displayMode === 'individual' && si === 0) ? label : '',
          showLine: true, pointRadius: 0,
          borderWidth: indivWidth, borderColor: indivColor,
          backgroundColor: 'transparent',
          data: timeMs.map((t, j) => ({ x: t, y: normVals[j] })),
          fill: false, _mcSlot: slot,
        });
      }
    }

    // ── FJ / FI / FP timing markers on the mean curve ──────────────────
    const showTiming = document.getElementById('mc-compare-show-timing')?.checked ?? true;
    if (showTiming && paramMatrix) {
      // Compute group-mean timings from paramMatrix
      const timingKeys = [
        { key: '_fj_auto', style: 'triangle', tip: 'FJ' },
        { key: '_fi_auto', style: 'rectRot',  tip: 'FI' },
        { key: 'FP_time_user_ms', fallback: 'FP_time_deriv_ms', style: 'rect',     tip: 'FP' },
      ];
      const markerPts = [], markerR = [], markerSt = [], markerBg = [], markerBd = [];
      for (const { key, fallback, style, tip } of timingKeys) {
        let tSum = 0, tCount = 0;
        for (const s of gSlots) {
          const r = paramMatrix[s];
          let v;
          if (key === '_fj_auto') v = r && !r.error ? _fjAutoTime(r) : null;
          else if (key === '_fi_auto') v = r && !r.error ? _fiAutoTime(r) : null;
          else v = r && !r.error ? (r[key] ?? r[fallback]) : null;
          if (v == null) continue;
          tSum += v; tCount++;
        }
        if (tCount === 0) continue;
        const meanT = tSum / tCount;
        // Interpolate fluorescence on the mean curve at meanT
        let yVal = null;
        for (let j = 1; j < nTime; j++) {
          if (timeMs[j] >= meanT) {
            const frac = (meanT - timeMs[j - 1]) / (timeMs[j] - timeMs[j - 1]);
            yVal = mean[j - 1] + frac * (mean[j] - mean[j - 1]);
            break;
          }
        }
        if (yVal == null) continue;
        markerPts.push({ x: meanT, y: yVal, _tip: `${tip} = ${meanT.toFixed(2)} ms` });
        markerR.push(7); markerSt.push(style); markerBg.push(color); markerBd.push(color);
      }
      if (markerPts.length > 0) {
        datasets.push({
          label: '', showLine: false,
          data: markerPts,
          pointRadius: markerR, pointStyle: markerSt,
          pointBackgroundColor: markerBg, pointBorderColor: markerBd,
          borderColor: 'transparent', backgroundColor: 'transparent',
        });
      }
    }
  }

  /**
   * Build datasets and render the comparison chart on the fixed #mc-compare-chart canvas.
   * Supports optional sub-grouping (e.g. Line × Hour).
   */
  function _createComparisonChart(validSlots, panelField, selectedPrimary,
                                   subField, selectedSub, displayMode, timeMs) {
    // Step 1: Partition slots → Map<primaryVal, Map<subVal, slot[]>>
    const primaryMap = new Map();
    for (const slot of validSlots) {
      const meta = _slotMeta(slot);
      if (!meta) continue;
      const pv = String(meta[panelField] ?? 'unknown');
      if (!selectedPrimary.has(pv)) continue;
      const sv = subField ? String(meta[subField] ?? 'unknown') : '__none__';
      if (selectedSub && subField && !selectedSub.has(sv)) continue;
      if (!primaryMap.has(pv)) primaryMap.set(pv, new Map());
      const subMap = primaryMap.get(pv);
      if (!subMap.has(sv)) subMap.set(sv, []);
      subMap.get(sv).push(slot);
    }

    // Step 2: Sort primary values
    const sortedPrimary = [...primaryMap.keys()].sort((a, b) => {
      const na = parseFloat(a.replace(/[^\d.]/g, ''));
      const nb = parseFloat(b.replace(/[^\d.]/g, ''));
      if (!isNaN(na) && !isNaN(nb)) return na - nb;
      return a.localeCompare(b);
    });
    const nPrimary = sortedPrimary.length;
    if (nPrimary === 0) return;

    // Step 3: Collect all sub-values for consistent ordering
    const allSubVals = new Set();
    for (const subMap of primaryMap.values())
      for (const sv of subMap.keys()) allSubVals.add(sv);
    const sortedSubVals = [...allSubVals].sort((a, b) => {
      const na = parseFloat(a.replace(/[^\d.]/g, ''));
      const nb = parseFloat(b.replace(/[^\d.]/g, ''));
      if (!isNaN(na) && !isNaN(nb)) return na - nb;
      return a.localeCompare(b);
    });
    const nSubs = subField ? sortedSubVals.length : 1;

    // Step 4: Build datasets
    const datasets = [];
    let totalCurves = 0;
    let nDataGroups = 0;

    sortedPrimary.forEach((pv, pi) => {
      const primaryHue = Math.round((pi / Math.max(nPrimary, 1)) * 320);
      const subMap = primaryMap.get(pv);

      if (!subField) {
        // No sub-grouping: one color per primary value
        const gSlots = subMap.get('__none__') || [];
        if (gSlots.length === 0) return;
        totalCurves += gSlots.length;
        nDataGroups++;
        const color   = `hsl(${primaryHue},70%,42%)`;
        const sdColor = `hsla(${primaryHue},70%,42%,0.15)`;
        _pushComparisonDatasets(datasets, pv, gSlots, color, sdColor,
                                 displayMode, timeMs);
      } else {
        // Sub-grouped: color families per primary, shades per sub-group
        sortedSubVals.forEach((sv, si) => {
          const gSlots = subMap.get(sv);
          if (!gSlots || gSlots.length === 0) return;
          totalCurves += gSlots.length;
          nDataGroups++;
          const color   = subGroupColor(primaryHue, si, nSubs);
          const sdColor = subGroupColor(primaryHue, si, nSubs, 0.15);
          const label   = `${pv} / ${sv}`;
          _pushComparisonDatasets(datasets, label, gSlots, color, sdColor,
                                   displayMode, timeMs);
        });
      }
    });

    // Step 5: Render on fixed canvas
    const canvasId = 'mc-compare-chart';
    const canvas = document.getElementById(canvasId);
    if (!canvas) return;

    // ── Compare Y-axis controls ──
    const compareSharedY = document.getElementById('mc-compare-shared-y')?.checked;
    const compareYMin = parseFloat(document.getElementById('mc-compare-y-min')?.value);
    const compareYMax = parseFloat(document.getElementById('mc-compare-y-max')?.value);
    const compareYScale = {
      title: { display: true, text: 'Fluorescence', font: { size: 11 } },
      ticks: { font: { size: 10 } },
      grid: { display: false },
    };
    if (compareSharedY || !isNaN(compareYMin) || !isNaN(compareYMax)) {
      if (!isNaN(compareYMin)) compareYScale.min = compareYMin;
      if (!isNaN(compareYMax)) compareYScale.max = compareYMax;
    }

    chartInst[canvasId] = new Chart(canvas, {
      type: 'scatter',
      data: { datasets },
      options: {
        animation: false,
        responsive: true,
        maintainAspectRatio: false,
        parsing: false,
        scales: {
          x: {
            type: 'logarithmic',
            title: { display: true, text: 'Time (ms)', font: { size: 11 } },
            ticks: { font: { size: 10 } },
            grid: { display: false },
          },
          y: compareYScale,
        },
        plugins: {
          legend: {
            display: true,
            position: 'right',
            labels: {
              font: { size: 10 }, padding: 5,
              boxWidth: 12, boxHeight: 8,
              filter: item => item.text !== '',
            },
          },
          tooltip: {
            enabled: true, mode: 'nearest', intersect: false,
            callbacks: {
              title: items => items.length ? items[0].dataset.label || '' : '',
              label: item => {
                const raw = item.raw;
                if (raw && raw._tip) return raw._tip;
                return `t = ${item.parsed.x.toFixed(2)} ms, F = ${item.parsed.y.toFixed(1)}`;
              },
            },
          },
        },
        onClick: (evt, elems) => {
          if (!elems.length) return;
          const ds = chartInst[canvasId]?.data.datasets[elems[0].datasetIndex];
          if (ds && ds._mcSlot != null) fetchAndShowDetail(ds._mcSlot);
        },
      },
      plugins: [_ojipWhiteBgPlugin, { id: 'panelBorder', afterDraw(ch) {
        const a = ch.chartArea, c = ch.ctx; c.save();
        c.strokeStyle = '#000'; c.lineWidth = 1;
        c.strokeRect(a.left, a.top, a.right - a.left, a.bottom - a.top);
        c.restore();
      }}],
    });

    // Update info text
    const infoEl = document.getElementById('mc-compare-info');
    if (infoEl) {
      infoEl.textContent = `${nDataGroups} group${nDataGroups !== 1 ? 's' : ''}, ` +
                           `${totalCurves} curves total. Sample SD (n\u22121).`;
    }
  }

  /**
   * Main entry: render the grouped OJIP curve panel grid.
   */
  function renderGroupedPanels() {
    const card = document.getElementById('mc-grouped-panels-card');
    if (!card) return;

    const isExcel = mcDataset?.fluorometer === 'OJIPImaging';
    if (!isExcel || !paramMatrix) {
      card.style.display = 'none';
      return;
    }
    card.style.display = '';

    const panelBy     = document.getElementById('mc-panel-by')?.value || '';
    const colorBy     = document.getElementById('mc-panel-color-by')?.value || '';
    const displayMode = document.getElementById('mc-panel-display')?.value || 'meansd';

    // ── Shared Y-axis controls ──
    const sharedY = document.getElementById('mc-panel-shared-y')?.checked;
    const yMinInput = parseFloat(document.getElementById('mc-panel-y-min')?.value);
    const yMaxInput = parseFloat(document.getElementById('mc-panel-y-max')?.value);

    _destroyAllPanelCharts();
    const grid = document.getElementById('mc-panel-grid');
    if (!grid) return;
    grid.innerHTML = '';
    grid.style.gridTemplateColumns = 'repeat(auto-fill, minmax(280px, 1fr))';

    const timeMs = Array.from(mcDataset.timeUs);

    const validSlots = (paramMatrix || [])
      .filter(r => r && !r.error)
      .map(r => r.slot);
    if (validSlots.length === 0) return;

    // Compute global Y range if shared Y is on and no manual values set
    let yRange = null;
    if (sharedY) {
      let gMin = Infinity, gMax = -Infinity;
      if (!isNaN(yMinInput)) gMin = yMinInput;
      if (!isNaN(yMaxInput)) gMax = yMaxInput;
      if (isNaN(yMinInput) || isNaN(yMaxInput)) {
        for (const slot of validSlots) {
          const idx = _slotToIndex(slot);
          const curveObj = mcDataset.curves.find(c => c.index === idx);
          if (!curveObj) continue;
          const normVals = _getNormValues(curveObj, slot);
          for (const v of normVals) {
            if (v != null && isFinite(v)) {
              if (isNaN(yMinInput) && v < gMin) gMin = v;
              if (isNaN(yMaxInput) && v > gMax) gMax = v;
            }
          }
        }
      }
      if (isFinite(gMin) && isFinite(gMax)) {
        yRange = { min: gMin, max: gMax };
      }
    }

    if (!panelBy) {
      _createPanelChart(grid, 'all', 'All Curves', validSlots,
                        colorBy, displayMode, timeMs, yRange);
    } else {
      const panelMap = new Map();
      for (const slot of validSlots) {
        const meta = _slotMeta(slot);
        if (!meta) continue;
        const pv = meta[panelBy] || 'unknown';
        if (!panelMap.has(pv)) panelMap.set(pv, []);
        panelMap.get(pv).push(slot);
      }

      const sortedPanels = [...panelMap.keys()].sort((a, b) => {
        const na = parseFloat(String(a).replace(/[^\d.]/g, ''));
        const nb = parseFloat(String(b).replace(/[^\d.]/g, ''));
        if (!isNaN(na) && !isNaN(nb)) return na - nb;
        return String(a).localeCompare(String(b));
      });

      for (const pv of sortedPanels) {
        _createPanelChart(grid, pv, String(pv), panelMap.get(pv),
                          colorBy, displayMode, timeMs, yRange);
      }
    }

    // Also refresh the comparison card
    renderComparison();
  }

  /**
   * Render the standalone comparison card.
   * Called by: renderGroupedPanels (tail call), badge clicks,
   *           sub-group/display dropdown onchange.
   */
  function renderComparison() {
    const compareCard = document.getElementById('mc-compare-card');
    if (!compareCard) return;

    const isExcel = mcDataset?.fluorometer === 'OJIPImaging';
    if (!isExcel || !paramMatrix) {
      compareCard.style.display = 'none';
      return;
    }
    compareCard.style.display = '';

    const groupBy     = document.getElementById('mc-compare-group-by')?.value || 'line';
    const subGroupBy  = document.getElementById('mc-compare-subgroup-by')?.value || '';
    const displayMode = document.getElementById('mc-compare-display')?.value || 'meansd';

    // Sync sub-group dropdown: hide option matching current groupBy
    const subGroupSel = document.getElementById('mc-compare-subgroup-by');
    if (subGroupSel) {
      for (const opt of subGroupSel.options) {
        opt.hidden = (opt.value !== '' && opt.value === groupBy);
      }
      if (subGroupBy && subGroupBy === groupBy) {
        subGroupSel.value = '';
      }
    }
    const effectiveSubGroupBy = subGroupSel?.value || '';

    // Detect field changes → force reinit of badge selections
    const primaryFieldChanged = (_comparePrimaryField !== groupBy);
    if (primaryFieldChanged) _comparePrimaryField = groupBy;

    const subFieldChanged = (_compareSubField !== effectiveSubGroupBy);
    if (subFieldChanged) _compareSubField = effectiveSubGroupBy;

    const timeMs = Array.from(mcDataset.timeUs);
    const validSlots = (paramMatrix || [])
      .filter(r => r && !r.error)
      .map(r => r.slot);
    if (validSlots.length === 0) return;

    // Render primary badges
    const primaryContainer = document.getElementById('mc-compare-primary-badges');
    if (primaryContainer) {
      _renderBadgeRow(primaryContainer, groupBy, validSlots,
                       _compareSelected, renderComparison, 'Primary:',
                       primaryFieldChanged);
    }

    // Show/hide and render sub-group badges
    const subContainer = document.getElementById('mc-compare-sub-badges');
    if (effectiveSubGroupBy && subContainer) {
      subContainer.style.display = '';
      _renderBadgeRow(subContainer, effectiveSubGroupBy, validSlots,
                       _compareSubSelected, renderComparison, 'Sub-group:',
                       subFieldChanged);
    } else if (subContainer) {
      subContainer.style.display = 'none';
    }

    // Destroy previous comparison chart and rebuild
    destroyChart('mc-compare-chart');

    if (_compareSelected.size > 0) {
      _createComparisonChart(
        validSlots, groupBy, _compareSelected,
        effectiveSubGroupBy,
        effectiveSubGroupBy ? _compareSubSelected : null,
        displayMode, timeMs
      );
    }
  }

  // ── Summary statistics table ─────────────────────────────────────────
  function _buildGroupStats() {
    // Returns { groupMap, sortedGroups, sortedX, xLabels, paramKey, colorBy, xAxisField }
    const paramKey = document.getElementById('mc-param-picker')?.value || 'FVFM';
    const colorBy = document.getElementById('mc-color-by')?.value || '';
    const xAxisField = document.getElementById('mc-x-axis')?.value || 'index';

    if (!colorBy || !paramMatrix) return null;

    const groupMap = new Map();
    for (const r of paramMatrix) {
      if (!r || r.error) continue;
      const val = r[paramKey];
      if (val == null) continue;
      const meta = _slotMeta(r.slot);
      if (!meta) continue;
      const groupVal = meta[colorBy] || 'unknown';
      const xVal = xAxisField === 'index' ? r.slot : _metaToX(meta, xAxisField);
      if (isNaN(xVal)) continue;
      if (!groupMap.has(groupVal)) groupMap.set(groupVal, []);
      groupMap.get(groupVal).push({ x: xVal, y: val });
    }

    const sortedGroups = [...groupMap.keys()].sort();
    const allX = new Set();
    for (const pts of groupMap.values()) pts.forEach(p => allX.add(p.x));
    const sortedX = [...allX].sort((a, b) => a - b);
    const tickCb = _metaXTickCallback(xAxisField);
    const xLabels = sortedX.map(x => tickCb ? tickCb(x) : x);

    return { groupMap, sortedGroups, sortedX, xLabels, paramKey, colorBy, xAxisField };
  }

  function _renderSummaryTable() {
    const wrap = document.getElementById('mc-summary-table-body');
    if (!wrap) return;

    const stats = _buildGroupStats();
    if (!stats) {
      wrap.innerHTML = '<p class="text-muted mb-0">Select a "Color by" grouping to see summary statistics.</p>';
      return;
    }
    if (stats.xAxisField === 'index') {
      wrap.innerHTML = '<p class="text-muted mb-0">Summary table is not available when X-axis is "Curve index". Select Hour or Day as X-axis.</p>';
      return;
    }

    const { groupMap, sortedGroups, sortedX, xLabels, paramKey } = stats;
    const label = PARAM_LABELS[paramKey] || paramKey;

    let html = '<div class="table-responsive" style="max-height:400px; overflow:auto;">';
    html += '<table class="table table-sm table-bordered" style="font-size:0.78em;">';
    html += `<thead class="thead-light"><tr><th class="text-nowrap">${label}</th>`;
    xLabels.forEach(xl => { html += `<th class="text-center text-nowrap">${xl}</th>`; });
    html += '</tr></thead><tbody>';

    for (const gv of sortedGroups) {
      html += `<tr><td class="font-weight-bold text-nowrap">${gv}</td>`;
      const pts = groupMap.get(gv);

      for (const xVal of sortedX) {
        const vals = pts.filter(p => p.x === xVal).map(p => p.y);
        if (!vals.length) { html += '<td class="text-center text-muted">-</td>'; continue; }
        const mean = vals.reduce((s, v) => s + v, 0) / vals.length;
        const sd = _sampleSD(vals, mean);
        html += `<td class="text-center text-nowrap">${mean.toPrecision(4)} &pm; ${sd.toPrecision(3)}`;
        html += `<br><span class="text-muted" style="font-size:0.85em;">n=${vals.length}</span></td>`;
      }
      html += '</tr>';
    }

    html += '</tbody></table></div>';
    wrap.innerHTML = html;
  }

  function toggleSummaryTable() {
    const wrap = document.getElementById('mc-summary-table-wrap');
    if (!wrap) return;
    const visible = wrap.style.display !== 'none';
    wrap.style.display = visible ? 'none' : '';
    if (!visible) _renderSummaryTable();
  }

  function copySummaryTable() {
    const stats = _buildGroupStats();
    if (!stats || stats.xAxisField === 'index') return;

    const { groupMap, sortedGroups, sortedX, xLabels } = stats;
    const header = ['Group', ...xLabels].join('\t');
    const rows = sortedGroups.map(gv => {
      const pts = groupMap.get(gv);
      const cells = sortedX.map(xVal => {
        const vals = pts.filter(p => p.x === xVal).map(p => p.y);
        if (!vals.length) return '-';
        const mean = vals.reduce((s, v) => s + v, 0) / vals.length;
        const sd = _sampleSD(vals, mean);
        return `${mean.toPrecision(4)} \u00b1 ${sd.toPrecision(3)} (n=${vals.length})`;
      });
      return [gv, ...cells].join('\t');
    });
    navigator.clipboard.writeText(header + '\n' + rows.join('\n'));
  }

  // ── Capture all summary charts for ZIP export ─────────────────────────
  // Cycles through every parameter in the picker, captures each scatter
  // plot, then captures grouped panels, compare chart, and aggregate chart.
  function captureAllSummaryCharts() {
    const result = {};
    if (!paramMatrix) return result;

    const picker = document.getElementById('mc-param-picker');
    if (picker) {
      const origValue = picker.value;
      for (const opt of picker.options) {
        picker.value = opt.value;
        _renderParamTimeChart();
        const canvas = document.getElementById('mc-param-time-chart');
        if (canvas && chartInst['mc-param-time-chart']) {
          result['param-' + opt.value] = canvas.toDataURL('image/png');
        }
      }
      // Restore original selection
      picker.value = origValue;
      _renderParamTimeChart();
    }

    // Capture grouped-panel charts (one per group value, e.g. mc-panel-WT)
    for (const cid of _panelChartIds) {
      const canvas = document.getElementById(cid);
      if (canvas && chartInst[cid]) {
        result[cid] = canvas.toDataURL('image/png');
      }
    }

    // Capture compare chart
    const cmpCanvas = document.getElementById('mc-compare-chart');
    if (cmpCanvas && chartInst['mc-compare-chart']) {
      result['mc-compare-chart'] = cmpCanvas.toDataURL('image/png');
    }

    // Capture aggregate curves chart
    const aggCanvas = document.getElementById('mc-aggregate-chart');
    if (aggCanvas && chartInst['mc-aggregate-chart']) {
      result['mc-aggregate-chart'] = aggCanvas.toDataURL('image/png');
    }

    return result;
  }

  // ── M3b: Curves pass — fetch full curve data for all selected curves ──
  async function runCurvesPass(dataset, selectedIndices, jipOpts) {
    const BATCH = 30;
    const CONC  = 3;
    const scheme = getNamingScheme();

    const allCurves = selectedIndices.map((idx, slot) => {
      const c = dataset.curves.find(x => x.index === idx);
      return {
        slot: slot,
        name: getCurveName(c, dataset, scheme),
        values: Array.from(c.values),
        bckg: (c.bckg != null ? c.bckg : null),
        fo_footer: (c.foFooter != null ? c.foFooter : null),
      };
    });

    const batches = [];
    for (let i = 0; i < allCurves.length; i += BATCH)
      batches.push(allCurves.slice(i, i + BATCH));

    mcCurvesData = {};
    mcAbort = new AbortController();
    let done = 0;
    _showProgress(0, allCurves.length);

    let cursor = 0;
    async function worker() {
      while (cursor < batches.length) {
        if (mcAbort.signal.aborted) return;
        const batchIdx = cursor++;
        const batch = batches[batchIdx];
        const body = {
          fluorometer: dataset.fluorometer,
          time_native: Array.from(dataset.timeUs),
          curves: batch,
          FJ_time: jipOpts.FJ_time,
          FI_time: jipOpts.FI_time,
          knots_reduction_factor: jipOpts.kr,
          fit_method:        jipOpts.fitMethod || 'logspline',
          trim_first:        jipOpts.trimFirst || 0,
          trim_last:         jipOpts.trimLast  || 0,
          background_mode:   jipOpts.bgMode || 'auto',
          background_n:      jipOpts.bgN || 1,
          f0_source:         jipOpts.f0Source || 'instrument',
          knot_placement:    jipOpts.knotPlacement || 'hybrid',
          oj_densify:        jipOpts.ojDensify || false,
          oj_model:          jipOpts.ojModel || 'exponential',
          oj_model_params:   jipOpts.ojModelParams || null,
          f0_time_ms:        jipOpts.f0TimMs || null,
          use_deriv_timing:  jipOpts.useDerivTiming || false,
          value_readout:     jipOpts.valueReadout || 'interp',
          allow_missing:     jipOpts.allowMissing || false,
          fj_detect_mode:    jipOpts.fjDetectMode || 'fixed',
          fi_detect_mode:    jipOpts.fiDetectMode || 'fixed',
          fj_fallback_ms:    jipOpts.fjFallbackMs || 2.0,
          fi_fallback_ms:    jipOpts.fiFallbackMs || 30.0,
          fj_logdec:         jipOpts.fjLogdec || 0.3,
          fi_logdec:         jipOpts.fiLogdec || 0.3,
          fp_expected_ms:    jipOpts.fpExpectedMs || 316.0,
          fp_logdec:         jipOpts.fpLogdec || 0.5,
          fq_expected_ms:    jipOpts.fqExpectedMs || 1500.0,
          fq_logdec:         jipOpts.fqLogdec || 0.3,
          s_point_mode:      jipOpts.sPointMode || 'd2_min',
          p_point_mode:      jipOpts.pPointMode || 'd2_min',
          include_curves:    true,
        };

        let res;
        const MAX_RETRIES = 4;
        for (let attempt = 0; attempt < MAX_RETRIES; attempt++) {
          try {
            const resp = await fetch('/api/ojip_process_batch', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify(body),
              signal: mcAbort.signal,
            });
            if (!resp.ok) {
              const txt = await resp.text().catch(() => '');
              throw new Error(`HTTP ${resp.status}: ${resp.statusText} — ${txt.slice(0, 200)}`);
            }
            res = await resp.json();
            break;
          } catch(e) {
            if (mcAbort.signal.aborted) return;
            if (attempt === MAX_RETRIES - 1) {
              console.error(`[runCurvesPass] batch ${batchIdx} FAILED:`, e.message);
              break;
            }
            const isRateLimit = e.message && e.message.includes('429');
            const base = isRateLimit ? 8000 : 2000;
            await new Promise(r => setTimeout(r, base * (attempt + 1) + Math.random() * 2000));
          }
        }

        if (res && res.results) {
          for (const r of res.results) {
            if (r.error) continue;
            mcCurvesData[r.name] = {
              curves: r.curves,
              time_raw_ms: r.time_raw_ms,
              time_log_ms: r.time_log_ms,
            };
            // Sync scalar params back to paramMatrix
            const pm = paramMatrix[r.slot];
            if (pm) {
              for (const k of Object.keys(r)) {
                if (k === 'curves' || k === 'time_raw_ms' || k === 'time_log_ms' || k === 'densify_info') continue;
                if (Array.isArray(r[k])) continue;
                pm[k] = r[k];
              }
            }
          }
        }
        done += batch.length;
        _showProgress(done, allCurves.length);
        await new Promise(r => setTimeout(r, 500));
      }
    }

    await Promise.all(Array.from({ length: CONC }, () => worker()));
    if (mcAbort.signal.aborted) { mcCurvesData = null; return null; }
    _hideProgress();
    return mcCurvesData;
  }

  // ── M3c: Assemble ojipData from batch curve results ───────────────────
  function assembleOjipData(jipOpts) {
    if (!mcCurvesData || !paramMatrix) return null;

    const files = [];
    const curves = {};
    const key_values = {};
    let time_raw_ms = null;
    let time_log_ms = null;
    let refLen = null;

    for (const r of paramMatrix) {
      if (!r || r.error) continue;
      const cd = mcCurvesData[r.name];
      if (!cd || !cd.curves) continue;

      // Validate array lengths match the first valid curve
      const rawArr = cd.curves.raw;
      if (!rawArr) continue;
      if (refLen === null) {
        refLen = rawArr.length;
        time_raw_ms = cd.time_raw_ms;
        time_log_ms = cd.time_log_ms;
      } else if (rawArr.length !== refLen) {
        console.warn(`[assembleOjipData] Skipping "${r.name}": array length ${rawArr.length} != expected ${refLen}`);
        continue;
      }

      files.push(r.name);
      curves[r.name] = cd.curves;
      key_values[r.name] = _extractKeyValues(r);
    }

    if (!files.length || !time_raw_ms) return null;

    return {
      status: 'success',
      fluorometer: mcDataset.fluorometer,
      kr:          jipOpts.kr || 10,
      fj_time_ms:  jipOpts.FJ_time || 2.0,
      fi_time_ms:  jipOpts.FI_time || 30.0,
      files:       files,
      file_stem:   mcDataset.stem || 'ojip',
      time_raw_ms: time_raw_ms,
      time_log_ms: time_log_ms,
      curves:      curves,
      key_values:  key_values,
    };
  }

  // ── Public API ───────────────────────────────────────────────────────
  return {
    parse, isMultiCurve, showSelectionModal,
    parseExcel, showExcelSelectionModal, resolveExcelDataset,
    applyExcelFilters, clearExcelFilters,
    selectAll, deselectAll, selectRange, applyDupMode,
    getSelectedIndices, getNamingScheme, getCurveName,
    runParamsPass, runCurvesPass, assembleOjipData, cancelBatch,
    renderTimeSeries, renderAggregateCurves, renderGroupedPanels, renderComparison,
    curvesPagePrev, curvesPageNext,
    fetchAndShowDetail, backToOverview,
    copyParamTable, downloadParamsCSV, downloadParamsXLSX,
    toggleSummaryTable, copySummaryTable, setFlaggedFilter: _setFlaggedFilter,
    onFlagThresholdChange: _onFlagThresholdChange,
    _updateSelCount, slotToIndex: _slotToIndex, slotMeta: _slotMeta,
    captureAllSummaryCharts, buildCurveSheets, buildExportModel, confMin: _confMin,
    // Reference FM
    refFMUpdateUI: _refFMUpdateUI,
    refFMUpdateGroupValues: _refFMUpdateGroupValues,
    applyRefFM: _applyRefFMFromUI,
    clearRefFM: _clearRefFMFromUI,
    initRefFMCard: _refFMPopulateCurveDropdown,
    get refFMActive() { return _refFM.active; },
    reapplyRefFM() { if (_refFM.mode) { _resolveRefFM(); _applyRefFM(); } },
  };
})();

// ── parameter metadata ────────────────────────────────────────────────────
const PARAM_GROUPS = {
  yields: ['FVFM', 'VJ', 'VI', 'M0', 'PSIE0', 'PSIR0', 'DELTAR0', 'PHIE0', 'PHIR0'],
  fluxes: ['ABSRC', 'TR0RC', 'ET0RC', 'RE0RC', 'DI0RC'],
  areas:  ['Area_OJ', 'Area_JI', 'Area_IP', 'Area_OP', 'SM', 'N'],
  tech:   ['F0', 'FM', 'FK', 'FJ', 'FI', 'FV', 'OJ', 'JI', 'IP'],
  timing: ['FJ_time_user_ms', 'FJ_ref', 'FI_time_user_ms', 'FI_ref',
           'FP_time_user_ms', 'FP_ref', 'FM_time_ms'],
  slopes: ['slope_OJ', 'slope_JI', 'slope_IP'],
  dip:    ['dip_IP_amplitude', 'dip_IP_time_ms', 'dip_IP_d1_min'],
  pqs:    ['FQ', 'FQ_time_ms', 'slope_PQ', 'PQ_amplitude', 'PQ_rel', 'FQ_ref',
           'F_earlyS', 'F_earlyS_time_ms', 'slope_P_earlyS', 'P_earlyS_amplitude', 'P_earlyS_rel',
           'slope_Q_earlyS', 'Q_earlyS_amplitude', 'Q_earlyS_rel'],
  decomp: ['A_OJ', 'A_JI', 'A_IP', 'tau_OJ_ms', 'tau_JI_ms', 'tau_IP_ms'],
  gauss:  ['gauss_center_1_ms', 'gauss_sigma_1', 'gauss_amp_1',
           'gauss_center_2_ms', 'gauss_sigma_2', 'gauss_amp_2',
           'gauss_center_3_ms', 'gauss_sigma_3', 'gauss_amp_3'],
};
const PARAM_LABELS = {
  FVFM:'Fv/Fm (φP₀)', VJ:'VJ', VI:'VI', M0:'M₀', PSIE0:'ψE₀', PSIR0:'ψR₀',
  DELTAR0:'δR₀', PHIE0:'φE₀', PHIR0:'φR₀',
  ABSRC:'ABS/RC', TR0RC:'TR₀/RC', ET0RC:'ET₀/RC', RE0RC:'RE₀/RC', DI0RC:'DI₀/RC',
  Area_OJ:'Area O-J', Area_JI:'Area J-I', Area_IP:'Area I-P', Area_OP:'Area O-P',
  SM:'Sm', N:'N (QA turnover)',
  F0:'F₀', FM:'FM', FK:'FK', FJ:'FJ', FI:'FI', FV:'FV', OJ:'Amplitude (O-J)', JI:'Amplitude (J-I)', IP:'Amplitude (I-P)',
  FJ_time_user_ms:'t(FJ) ms', FJ_ref:'FJ detection', FI_time_user_ms:'t(FI) ms', FI_ref:'FI detection',
  FP_time_user_ms:'t(FP) recon. ms', FM_time_ms:'t(FM) raw ms', FP_ref:'P detection',
  deriv_timing_used:'Auto-detected used',
  slope_OJ:'Slope O-J', slope_JI:'Slope J-I', slope_IP:'Slope I-P',
  dip_IP_amplitude:'Dip I-P amplitude', dip_IP_time_ms:'Dip I-P time (ms)', dip_IP_d1_min:'Dip I-P D1 min',
  FQ:'FQ', FQ_time_ms:'t(FQ) ms', slope_PQ:'Slope P-Q', PQ_amplitude:'P-Q amplitude', PQ_rel:'P-Q / FV', FQ_ref:'Q detection',
  F_earlyS:'F(early S)', F_earlyS_time_ms:'t(early S) ms', slope_P_earlyS:'Slope P-eS', P_earlyS_amplitude:'P-eS amplitude', P_earlyS_rel:'P-eS / FV',
  slope_Q_earlyS:'Slope Q-eS', Q_earlyS_amplitude:'Q-eS amplitude', Q_earlyS_rel:'Q-eS / FV',
  A_OJ:'A₁ (O-J exp)', A_JI:'A₂ (J-I exp)', A_IP:'A₃ (I-P exp)',
  tau_OJ_ms:'τ(O-J) ms', tau_JI_ms:'τ(J-I) ms', tau_IP_ms:'τ(I-P) ms',
  gauss_center_1_ms:'G1 center ms', gauss_sigma_1:'G1 σ', gauss_amp_1:'G1 amplitude',
  gauss_center_2_ms:'G2 center ms', gauss_sigma_2:'G2 σ', gauss_amp_2:'G2 amplitude',
  gauss_center_3_ms:'G3 center ms', gauss_sigma_3:'G3 σ', gauss_amp_3:'G3 amplitude',
};
const PARAM_TOOLTIPS = {
  FVFM: 'Maximum quantum yield of PSII photochemistry: (FM \u2212 F\u2080) / FM',
  VJ: 'Relative variable fluorescence at J: (FJ \u2212 F\u2080) / (FM \u2212 F\u2080)',
  VI: 'Relative variable fluorescence at I: (FI \u2212 F\u2080) / (FM \u2212 F\u2080)',
  M0: 'Approximated initial slope of the O\u2013J fluorescence rise: 4 \u00D7 (FK \u2212 F50\u00B5s) / FV',
  PSIE0: 'Probability that a trapped exciton moves an electron beyond QA: 1 \u2212 VJ',
  PSIR0: 'Probability that a trapped exciton reduces PSI end acceptors: 1 \u2212 VI',
  DELTAR0: 'Efficiency of electron transfer from QA\u207B to PSI acceptors: \u03C8R\u2080 / \u03C8E\u2080',
  PHIE0: 'Quantum yield of electron transport beyond QA: Fv/Fm \u00D7 \u03C8E\u2080',
  PHIR0: 'Quantum yield of electron transport to PSI acceptors: Fv/Fm \u00D7 \u03C8R\u2080',
  ABSRC: 'Absorption per active reaction centre: TR\u2080/RC / (Fv/Fm)',
  TR0RC: 'Trapping flux per active RC: M\u2080 / VJ',
  ET0RC: 'Electron transport flux per RC beyond QA: TR\u2080/RC \u00D7 \u03C8E\u2080',
  RE0RC: 'Electron flux per RC to PSI end acceptors: TR\u2080/RC \u00D7 \u03C8R\u2080',
  DI0RC: 'Dissipation flux per RC: ABS/RC \u2212 TR\u2080/RC',
  Area_OJ: 'Complementary area between the O\u2013J phase and the FM ceiling',
  Area_JI: 'Complementary area between the J\u2013I phase and the FM ceiling',
  Area_IP: 'Complementary area between the I\u2013P phase and the FM ceiling',
  Area_OP: 'Total complementary area between the O\u2013P rise and the FM ceiling',
  SM: 'Normalised total complementary area: Area(O\u2013P) / FV',
  N: 'QA turnover number: Sm \u00D7 M\u2080 / VJ',
  F0: 'Minimal fluorescence (all PSII RCs open)',
  FM: 'Maximal fluorescence (all PSII RCs closed)',
  FK: 'Fluorescence at the K step (~300 \u00B5s)',
  FJ: 'Fluorescence at the J step (at user-specified FJ time)',
  FI: 'Fluorescence at the I step (at user-specified FI time)',
  FV: 'Variable fluorescence: FM \u2212 F\u2080',
  OJ: 'Fluorescence amplitude of the O\u2013J phase: FJ \u2212 F\u2080',
  JI: 'Fluorescence amplitude of the J\u2013I phase: FI \u2212 FJ',
  IP: 'Fluorescence amplitude of the I\u2013P phase: FM \u2212 FI',
  FJ_time_user_ms: 'FJ step time actually used for VJ and other calculations (ms)',
  FI_time_user_ms: 'FI step time actually used for VI and other calculations (ms)',
  FJ_ref: 'Detection method used for the J inflection point timing',
  FI_ref: 'Detection method used for the I inflection point timing',
  FP_time_user_ms: 'FP timing from the reconstructed (spline-fitted) curve, using the selected P-point detection method',
  FM_time_ms: 'Time of the global fluorescence maximum from the raw measured data points',
  FP_ref: 'P-point detection method used',
  FJ_d2_depth: 'D2 value at FJ trough; more negative = sharper step',
  FI_d2_depth: 'D2 value at FI trough; more negative = sharper step',
  FP_d2_depth: 'D2 value at FP trough; more negative = sharper deceleration',
  deriv_timing_used: 'Whether auto-detected FJ/FI timing was used',
  slope_OJ: 'Fluorescence rise rate in the O\u2013J phase',
  slope_JI: 'Fluorescence rise rate in the J\u2013I phase',
  slope_IP: 'Fluorescence rise rate in the I\u2013P phase',
  dip_IP_amplitude: 'Depth of the I\u2013P dip below the FI\u2013FP straight line',
  dip_IP_time_ms: 'Time of the I\u2013P dip (ms)',
  dip_IP_d1_min: 'Minimum D1 value during the I\u2013P dip (negative = declining fluorescence)',
  FQ: 'Fluorescence at the Q point (post-P transition)',
  FQ_time_ms: 'Time of the Q point (ms)',
  slope_PQ: 'Fluorescence decline rate P \u2192 Q',
  PQ_amplitude: 'Fluorescence drop from P to Q',
  PQ_rel: 'P\u2013Q drop relative to FV',
  FQ_ref: 'Q-point detection method used',
  F_earlyS: 'Fluorescence at the last measured time point (early S proxy)',
  F_earlyS_time_ms: 'Time of the last measured point (ms)',
  slope_P_earlyS: 'Fluorescence decline rate P \u2192 early S',
  P_earlyS_amplitude: 'Fluorescence drop P \u2192 early S',
  P_earlyS_rel: 'P\u2013early S drop relative to FV',
  slope_Q_earlyS: 'Fluorescence change rate Q \u2192 early S',
  Q_earlyS_amplitude: 'Fluorescence change Q \u2192 early S',
  Q_earlyS_rel: 'Q\u2013early S change relative to FV',
  A_OJ: 'Amplitude of the O\u2013J exponential component',
  A_JI: 'Amplitude of the J\u2013I exponential component',
  A_IP: 'Amplitude of the I\u2013P exponential component',
  tau_OJ_ms: 'Time constant of the O\u2013J exponential (ms)',
  tau_JI_ms: 'Time constant of the J\u2013I exponential (ms)',
  tau_IP_ms: 'Time constant of the I\u2013P exponential (ms)',
  gauss_center_1_ms: 'Centre of Gaussian component 1 (ms)',
  gauss_sigma_1: 'Width (\u03C3) of Gaussian component 1',
  gauss_amp_1: 'Amplitude of Gaussian component 1',
  gauss_center_2_ms: 'Centre of Gaussian component 2 (ms)',
  gauss_sigma_2: 'Width (\u03C3) of Gaussian component 2',
  gauss_amp_2: 'Amplitude of Gaussian component 2',
  gauss_center_3_ms: 'Centre of Gaussian component 3 (ms)',
  gauss_sigma_3: 'Width (\u03C3) of Gaussian component 3',
  gauss_amp_3: 'Amplitude of Gaussian component 3',
};

/** Return flat param-key list, excluding method-specific groups that don't apply. */
function _activeParamKeys() {
  const fm = document.getElementById('fit-method-sel')?.value || 'logspline';
  const skip = new Set();
  if (fm !== 'three_exp') skip.add('decomp');
  if (fm !== 'gaussian_d1') skip.add('gauss');
  return Object.keys(PARAM_GROUPS)
    .filter(g => !skip.has(g))
    .flatMap(g => PARAM_GROUPS[g]);
}

// ── Excel / CSV export model ──────────────────────────────────────────────
// Every OJIP export (single-file .xlsx, multi-curve .xlsx / CSV, the ZIP's
// params_summary.xlsx) posts ONE "export model" to /api/ojip_add_charts; the
// workbook layout lives in website/ojip_export.py (shared builder underneath).
// Values are exported exactly as shown in the app (paramData / paramMatrix).

/** Text columns that go to the Timing_detection sheet, not the numeric table. */
const EXPORT_TIMING_COLS = [
  { key: 'FJ_ref', label: 'FJ detection' }, { key: 'FI_ref', label: 'FI detection' },
  { key: 'FP_ref', label: 'P detection' },  { key: 'FQ_ref', label: 'Q detection' },
];
/** Missing → blank (not applicable) instead of n.d.: no I-P dip present. */
const EXPORT_BLANK_IF_MISSING = new Set(['dip_IP_amplitude', 'dip_IP_time_ms', 'dip_IP_d1_min']);
/** Fit-quality columns (as in the multi-curve table: min conf, R², nRMSE %). */
const EXPORT_QUALITY_COLS = [
  { key: 'min_conf',  label: 'min conf', unit: '',  nd: false },
  { key: 'fit_r2',    label: 'R²',       unit: '',  nd: false },
  { key: 'nrmse_pct', label: 'nRMSE',    unit: '%', nd: false },
];

/** Screen label split into label + unit ('t(FJ) ms' → 't(FJ)', 'ms'). */
function _exportLabelUnit(key) {
  const lbl = PARAM_LABELS[key] || key;
  const m = lbl.match(/^(.*?)\s*(?:\(ms\)|\bms)$/);
  return m ? { label: m[1].trim(), unit: 'ms' } : { label: lbl, unit: '' };
}

/** The fixed numeric parameter columns (same set and order as the app's tables). */
function _exportParamDefs(refFMActive) {
  const textKeys = new Set(EXPORT_TIMING_COLS.map(c => c.key));
  const defs = _activeParamKeys().filter(k => !textKeys.has(k)).map(k => {
    const lu = _exportLabelUnit(k);
    return { key: k, label: lu.label, unit: lu.unit, nd: !EXPORT_BLANK_IF_MISSING.has(k) };
  });
  if (refFMActive) defs.push({ key: '_FM_own', label: 'FM (own)', unit: '', nd: true });
  return defs;
}

/** values / timing / qc of one analysed curve (r = paramData[f] or a paramMatrix row). */
function _exportSampleFields(r, pdefs, confMin) {
  const values = {};
  for (const d of pdefs) values[d.key] = r[d.key];
  values.min_conf  = confMin(r);
  values.fit_r2    = r.fit_r2;
  values.nrmse_pct = r.fit_nrmse != null ? r.fit_nrmse * 100 : null;
  const timing = {};
  for (const c of EXPORT_TIMING_COLS) timing[c.key] = r[c.key];
  const qc = [];
  if (r.FJ_detect_status === 'missing' || (r.FJ == null && r.F0 != null)) qc.push('FJ not detected');
  if (r.FI_detect_status === 'missing' || (r.FI == null && r.F0 != null)) qc.push('FI not detected');
  if (r.FP_ref === 'Not detected') qc.push('P not detected');
  return { values, timing, qc };
}

/** 'YYYY-MM-DDTHH:MM:SS' in local time (the builder stores it as an Excel date). */
function _exportLocalIso(epochMs) {
  if (epochMs == null || !isFinite(epochMs)) return null;
  const d = new Date(epochMs), p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

/** Instrument + analysis settings for the Info sheet. */
function _exportInfo(fluorometer) {
  const mi = _collectMethodInfo();
  const det = { d2_zero: 'D2 zero-crossing', poly_inflect: 'Polynomial inflection',
                d2_min: 'D2 minimum', fixed: 'Fixed timing' };
  return [
    ['Instrument', fluorometer || mi.fluorometer || ''],
    ['Fit method', mi.fit_method],
    ['Knot reduction (kr)', mi.knots_reduction],
    ['Knot placement', mi.knot_placement],
    ['FJ timing (ms)', mi.FJ_time_ms],
    ['FI timing (ms)', mi.FI_time_ms],
    ['FJ detection', det[mi.fj_detect_mode] || mi.fj_detect_mode],
    ['FI detection', det[mi.fi_detect_mode] || mi.fi_detect_mode],
    ['FJ fallback (ms)', mi.fj_fallback_ms],
    ['FI fallback (ms)', mi.fi_fallback_ms],
    ['P point detection', mi.p_point_mode],
    ['Q point detection', mi.s_point_mode],
    ['F value read-out', mi.value_readout],
    ['Allow missing landmarks', mi.allow_missing ? 'yes' : 'no'],
    ['Trim first / last points', `${mi.trim_first} / ${mi.trim_last}`],
    ['Background mode', mi.background_mode],
    ['Background points (n)', mi.background_n],
    ['F0 source', mi.f0_source],
    ['F0 time override (ms)', mi.f0_time_ms],
    ['O-J densification', mi.oj_densify ? (mi.oj_model || 'yes') : 'no'],
  ];
}

/** Distinct non-empty group names in first-appearance order. */
function _exportGroupOrder(names) {
  const out = [];
  for (const g of names) if (g != null && g !== '' && !out.includes(g)) out.push(g);
  return out;
}

/** Keep the ΔVt control-group select in sync with the current groups (default: first). */
function refreshDvtControlOptions(groupNames) {
  const sel = document.getElementById('ojip-dvt-control');
  const wrap = document.getElementById('ojip-dvt-wrap');
  if (!sel) return;
  // Keep the user's own choice (incl. "none") while it is still valid; default = first group.
  const prev = sel.value, userChose = sel.dataset.user === '1';
  const names = groupNames.map(String);
  sel.innerHTML = '';
  sel.add(new Option('none (no ΔVt sheet)', ''));
  for (const g of names) sel.add(new Option(g, g));
  sel.value = (userChose && (prev === '' || names.includes(prev))) ? prev : (names[0] || '');
  if (wrap) wrap.classList.toggle('d-none', !groupNames.length);
  if (wrap) wrap.classList.toggle('d-flex', groupNames.length > 0);
}

function _exportDvtControl(groupNames) {
  refreshDvtControlOptions(groupNames);
  return document.getElementById('ojip-dvt-control')?.value || '';
}

/** Export model of the single-file analysis (ojipData / paramData / groups). */
function buildSingleExportModel(images) {
  const files = ojipData.files;
  const grouped = hasGroups();
  const pdefs = _exportParamDefs(false);
  const sampleOf = f => String(f).replace(/\.[^.]*$/, '');
  const samples = files.map((f, i) => {
    // parameters as shown (paramData); fit quality / timing status from the server's key_values
    const r = Object.assign({}, ojipData.key_values[f] || {}, paramData[f] || {});
    return Object.assign({ Group: grouped ? (groups[f] || null) : null,
                           Sample: sampleOf(f), File: f, '#': i + 1 },
                         _exportSampleFields(r, pdefs, MC.confMin));
  });
  const keep = ['raw', 'shifted_F0', 'shifted_FM', 'double_norm', 'residuals',
                'reconstructed', 'd1', 'd2'];
  const curves = {};
  for (const f of files) {
    const c = ojipData.curves[f] || {};
    curves[f] = Object.fromEntries(keep.map(k => [k, c[k] || null]));
  }
  const groupNames = grouped ? _exportGroupOrder(files.map(f => groups[f])) : [];
  return {
    mode: 'single',
    dataset: ojipData.file_stem || 'ojip',
    info: [['Mode', 'Single-file analysis'], ['Files', files.length],
           ..._exportInfo(ojipData.fluorometer)],
    group_definition: 'Groups assigned in the Groups tab (unassigned files: Ungrouped)',
    params: pdefs, quality: EXPORT_QUALITY_COLS, timing: EXPORT_TIMING_COLS,
    samples,
    curve_data: { time_raw_ms: ojipData.time_raw_ms, time_log_ms: ojipData.time_log_ms,
                  files, curves },
    dvt_control: _exportDvtControl(groupNames),
    images: images || [],
    methods_text: generateOJIPMethodsText(),
  };
}

/** POST an export model; resolves to the JSON reply ({filename, xlsx_b64} or {filename, csv}). */
async function postOjipExport(model, format) {
  const named = CyanoExport.prepare({ tool: 'ojip', dataset: model.dataset, sheets: [] });
  model.filename = named.filename;
  model.exported = named.exported;
  // NaN / ±Infinity → 'n.d.' (JSON.stringify would turn them into null = blank)
  const body = JSON.stringify({ export: model, format: format || 'xlsx' },
    (k, v) => (typeof v === 'number' && !isFinite(v)) ? CyanoExport.ND : v);
  const resp = await fetch('/api/ojip_add_charts', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body });
  if (resp.status === 413) throw new Error('the export is too large for the server');
  let j;
  try { j = await resp.json(); }
  catch (_) { throw new Error(`server returned an unexpected response (HTTP ${resp.status})`); }
  if (!resp.ok || j.status !== 'success') throw new Error(j.message || `HTTP ${resp.status}`);
  return j;
}

function _b64ToBytes(b64) {
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  return bytes;
}

// ── colour palette ─────────────────────────────────────────────────────────
function sampleColor(i, n, alpha) {
  const h = Math.round((i / Math.max(n, 1)) * 320); // 0–320 hue
  return alpha !== undefined
    ? `hsla(${h},70%,42%,${alpha})`
    : `hsl(${h},70%,42%)`;
}
function groupColor(i, n, alpha) {
  const palette = [210, 30, 120, 270, 60, 180, 330];
  const h = palette[i % palette.length];
  return alpha !== undefined ? `hsla(${h},65%,42%,${alpha})` : `hsl(${h},65%,42%)`;
}
/** Color within a "family": same hue, varying lightness 28–60%. */
function subGroupColor(primaryHue, subIndex, nSubs, alpha) {
  const L = nSubs < 2 ? 44 : Math.round(28 + (subIndex / (nSubs - 1)) * 32);
  return alpha !== undefined
    ? `hsla(${primaryHue},65%,${L}%,${alpha})`
    : `hsl(${primaryHue},65%,${L}%)`;
}

// ── OJIP publication figure style ─────────────────────────────────────────
const OJIP_PUB_DEFAULTS = {
  sizePreset: 'single', exportWidth: 85, aspectRatio: 1.5, exportDPI: 300,
  fontFamily: 'Arial', axisTitleSize: 12, tickLabelSize: 11, legendSize: 10,
  colorScheme: 'default', legendPosition: 'right',
  showGridY: true, showGridX: false,
  bgColor: '#ffffff', showBorder: false, borderColor: '#000000', borderWidth: 1,
  lineWidthMean: 2.5, lineWidthIndiv: 0.8, sdBandOpacity: 18,
};
const OJIP_PER_CHART_DEFAULTS = {
  raw:           { yStartZero: false, yHeadroom: 5,  xTitle: '', yTitle: '' },
  shifted_F0:    { yStartZero: false, yHeadroom: 5,  xTitle: '', yTitle: '' },
  shifted_FM:    { yStartZero: false, yHeadroom: 5,  xTitle: '', yTitle: '' },
  double_norm:   { yStartZero: false, yHeadroom: 5,  xTitle: '', yTitle: '' },
  params_yields: { yStartZero: true,  yHeadroom: 15 },
  params_fluxes: { yStartZero: true,  yHeadroom: 15 },
  params_areas:  { yStartZero: true,  yHeadroom: 15 },
  params_tech:   { yStartZero: true,  yHeadroom: 15 },
};
const OJIP_PUB_PALETTES = {
  colorblind: ['#0072B2','#E69F00','#009E73','#CC79A7','#56B4E9','#D55E00','#F0E442','#000000'],
  grayscale:  ['#111111','#444444','#777777','#aaaaaa','#cccccc'],
  paired:     ['#1f77b4','#aec7e8','#ff7f0e','#ffbb78','#2ca02c','#98df8a','#d62728','#ff9896'],
};
function _makeOjipPub() {
  const pub = Object.assign({}, OJIP_PUB_DEFAULTS);
  pub.perChart = {};
  for (const [k, v] of Object.entries(OJIP_PER_CHART_DEFAULTS)) pub.perChart[k] = Object.assign({}, v);
  try {
    const saved = JSON.parse(localStorage.getItem('ojip_grp_pub') || 'null');
    if (saved) {
      Object.keys(OJIP_PUB_DEFAULTS).forEach(k => { if (k in saved) pub[k] = saved[k]; });
      if (saved.perChart) {
        for (const k of Object.keys(OJIP_PER_CHART_DEFAULTS)) {
          if (saved.perChart[k]) Object.assign(pub.perChart[k], saved.perChart[k]);
        }
      }
    }
  } catch(e) {}
  return pub;
}
let ojipPub = _makeOjipPub();

function _ojipPubColor(gi, n, alpha) {
  const pal = OJIP_PUB_PALETTES[ojipPub.colorScheme];
  if (!pal) return groupColor(gi, n, alpha);
  const hex = pal[gi % pal.length];
  if (alpha === undefined) return hex;
  const r = parseInt(hex.slice(1,3),16), g = parseInt(hex.slice(3,5),16), b = parseInt(hex.slice(5,7),16);
  return `rgba(${r},${g},${b},${alpha})`;
}
function _ojipPubBgPlugin() {
  return { id:'ojipPubBg', beforeDraw(ch) {
    const c=ch.ctx; c.save(); c.fillStyle=ojipPub.bgColor||'#fff';
    c.fillRect(0,0,ch.width,ch.height); c.restore();
  }};
}
function _ojipPubBorderPlugin() {
  return { id:'ojipPubBorder', afterDraw(ch) {
    if (!ojipPub.showBorder) return;
    const a=ch.chartArea, c=ch.ctx; c.save();
    c.strokeStyle=ojipPub.borderColor||'#000'; c.lineWidth=ojipPub.borderWidth||1;
    c.strokeRect(a.left,a.top,a.right-a.left,a.bottom-a.top); c.restore();
  }};
}
function _applyOjipPubToOpts(opts, isBar, pc) {
  const s=ojipPub, fam=s.fontFamily, sc=opts.scales||{};
  if (sc.x) {
    if (!sc.x.title) sc.x.title={display:true};
    sc.x.title.font={family:fam,size:s.axisTitleSize,weight:'bold'};
    if (!sc.x.ticks) sc.x.ticks={};
    sc.x.ticks.font={family:fam,size:s.tickLabelSize};
    if (!isBar) sc.x.grid={display:s.showGridX};
    if (pc?.xTitle) sc.x.title.text=pc.xTitle;
  }
  if (sc.y) {
    if (!sc.y.title) sc.y.title={display:true};
    sc.y.title.font={family:fam,size:s.axisTitleSize,weight:'bold'};
    if (!sc.y.ticks) sc.y.ticks={};
    sc.y.ticks.font={family:fam,size:s.tickLabelSize};
    if (!isBar) sc.y.grid={display:s.showGridY};
    if (pc?.yTitle) sc.y.title.text=pc.yTitle;
    if (pc?.yStartZero) sc.y.min=0;
  }
  if (opts.plugins?.legend) {
    opts.plugins.legend.position=s.legendPosition;
    if (!opts.plugins.legend.labels) opts.plugins.legend.labels={};
    opts.plugins.legend.labels.font={family:fam,size:s.legendSize};
  }
  return opts;
}
function _applyOjipPubAspectRatio() {
  const ratio=ojipPub.aspectRatio||1.5;
  const pw={single:85,half:120,double:175};
  const wMm=ojipPub.sizePreset!=='custom'?(pw[ojipPub.sizePreset]||85):(ojipPub.exportWidth||85);
  const maxW=Math.round(wMm*96/25.4);
  document.querySelectorAll('.ojip-pub-ch').forEach(cont=>{
    cont.style.maxWidth=maxW+'px';
    const w=cont.offsetWidth;
    if(w>0) cont.style.height=Math.round(w/ratio)+'px';
    const cid=cont.dataset.cid;
    if(cid&&chartInst[cid]) chartInst[cid].resize();
  });
}
function readOjipPubSettings() {
  const g=id=>document.getElementById(id);
  const sp=(g('ojip-pub-size-preset')||{}).value||'single';
  ojipPub.sizePreset=sp;
  ojipPub.exportWidth=sp!=='custom'?({single:85,half:120,double:175}[sp]||85):(parseFloat((g('ojip-pub-export-width')||{}).value)||85);
  const av=(g('ojip-pub-aspect-preset')||{}).value||'1.50';
  ojipPub.aspectRatio=av==='custom'?(parseFloat((g('ojip-pub-aspect-custom')||{}).value)||1.5):(parseFloat(av)||1.5);
  ojipPub.exportDPI=parseInt((g('ojip-pub-dpi')||{}).value)||300;
  ojipPub.bgColor=(g('ojip-pub-bg-color')||{}).value||'#ffffff';
  ojipPub.fontFamily=(g('ojip-pub-font-family')||{}).value||'Arial';
  ojipPub.axisTitleSize=parseInt((g('ojip-pub-axis-title-size')||{}).value)||12;
  ojipPub.tickLabelSize=parseInt((g('ojip-pub-tick-size')||{}).value)||11;
  ojipPub.legendSize=parseInt((g('ojip-pub-legend-size')||{}).value)||10;
  ojipPub.colorScheme=(g('ojip-pub-color-scheme')||{}).value||'default';
  ojipPub.legendPosition=(g('ojip-pub-legend-pos')||{}).value||'right';
  ojipPub.showGridY=!!(g('ojip-pub-grid-y')||{}).checked;
  ojipPub.showGridX=!!(g('ojip-pub-grid-x')||{}).checked;
  ojipPub.showBorder=!!(g('ojip-pub-show-border')||{}).checked;
  ojipPub.borderColor=(g('ojip-pub-border-color')||{}).value||'#000000';
  ojipPub.borderWidth=parseFloat((g('ojip-pub-border-width')||{}).value)||1;
  ojipPub.lineWidthMean=parseFloat((g('ojip-pub-line-width-mean')||{}).value)||2.5;
  ojipPub.lineWidthIndiv=parseFloat((g('ojip-pub-line-width-indiv')||{}).value)||0.8;
  ojipPub.sdBandOpacity=parseInt((g('ojip-pub-sd-opacity')||{}).value)||18;
  for (const [nm,key] of [['raw','raw'],['f0','shifted_F0'],['fm','shifted_FM'],['dn','double_norm']]) {
    const pc=ojipPub.perChart[key];
    pc.yStartZero=!!(g(`ojip-pc-${nm}-y-start-zero`)||{}).checked;
    pc.yHeadroom=parseFloat((g(`ojip-pc-${nm}-y-headroom`)||{}).value)||5;
    pc.xTitle=(g(`ojip-pc-${nm}-x-title`)||{}).value||'';
    pc.yTitle=(g(`ojip-pc-${nm}-y-title`)||{}).value||'';
  }
  for (const [nm,key] of [['yields','params_yields'],['fluxes','params_fluxes'],['areas','params_areas'],['tech','params_tech']]) {
    const pc=ojipPub.perChart[key];
    pc.yStartZero=!!(g(`ojip-pc-${nm}-y-start-zero`)||{}).checked;
    pc.yHeadroom=parseFloat((g(`ojip-pc-${nm}-y-headroom`)||{}).value)||15;
  }
  try{localStorage.setItem('ojip_grp_pub',JSON.stringify(ojipPub));}catch(e){}
}
function syncDomFromOjipPub() {
  const g=id=>document.getElementById(id);
  const sv=(id,v)=>{const el=g(id);if(el)el.value=v;};
  const sc=(id,v)=>{const el=g(id);if(el)el.checked=v;};
  sv('ojip-pub-size-preset',ojipPub.sizePreset);
  sv('ojip-pub-export-width',ojipPub.exportWidth);
  const rs=ojipPub.aspectRatio.toFixed(2);
  const kr=['1.78','1.50','1.33','1.00','0.75'];
  sv('ojip-pub-aspect-preset',kr.includes(rs)?rs:'custom');
  sv('ojip-pub-aspect-custom',rs);
  const cw=g('ojip-pub-custom-width-wrap'); if(cw)cw.style.display=ojipPub.sizePreset==='custom'?'':'none';
  const cr=g('ojip-pub-custom-ratio-wrap'); if(cr)cr.style.display=kr.includes(rs)?'none':'';
  sv('ojip-pub-dpi',ojipPub.exportDPI);
  sv('ojip-pub-bg-color',ojipPub.bgColor);
  sv('ojip-pub-font-family',ojipPub.fontFamily);
  sv('ojip-pub-axis-title-size',ojipPub.axisTitleSize);
  sv('ojip-pub-tick-size',ojipPub.tickLabelSize);
  sv('ojip-pub-legend-size',ojipPub.legendSize);
  sv('ojip-pub-color-scheme',ojipPub.colorScheme);
  sv('ojip-pub-legend-pos',ojipPub.legendPosition);
  sc('ojip-pub-grid-y',ojipPub.showGridY);
  sc('ojip-pub-grid-x',ojipPub.showGridX);
  sc('ojip-pub-show-border',ojipPub.showBorder);
  sv('ojip-pub-border-color',ojipPub.borderColor);
  sv('ojip-pub-border-width',ojipPub.borderWidth);
  const bo=g('ojip-pub-border-opts'); if(bo)bo.style.display=ojipPub.showBorder?'':'none';
  sv('ojip-pub-line-width-mean',ojipPub.lineWidthMean);
  sv('ojip-pub-line-width-indiv',ojipPub.lineWidthIndiv);
  sv('ojip-pub-sd-opacity',ojipPub.sdBandOpacity);
  const mv=g('ojip-pub-line-width-mean-val');  if(mv)mv.textContent=ojipPub.lineWidthMean+' px';
  const iv=g('ojip-pub-line-width-indiv-val'); if(iv)iv.textContent=ojipPub.lineWidthIndiv+' px';
  const sv2=g('ojip-pub-sd-opacity-val');      if(sv2)sv2.textContent=ojipPub.sdBandOpacity+'%';
  for(const[nm,key]of[['raw','raw'],['f0','shifted_F0'],['fm','shifted_FM'],['dn','double_norm']]){
    const pc=ojipPub.perChart[key];
    sc(`ojip-pc-${nm}-y-start-zero`,pc.yStartZero);
    sv(`ojip-pc-${nm}-y-headroom`,pc.yHeadroom);
    sv(`ojip-pc-${nm}-x-title`,pc.xTitle||'');
    sv(`ojip-pc-${nm}-y-title`,pc.yTitle||'');
  }
  for(const[nm,key]of[['yields','params_yields'],['fluxes','params_fluxes'],['areas','params_areas'],['tech','params_tech']]){
    const pc=ojipPub.perChart[key];
    sc(`ojip-pc-${nm}-y-start-zero`,pc.yStartZero);
    sv(`ojip-pc-${nm}-y-headroom`,pc.yHeadroom);
  }
  const badge=g('ojip-pub-badge');
  if(badge){
    const copy=Object.assign({},ojipPub); delete copy.perChart;
    badge.style.display=JSON.stringify(copy)===JSON.stringify(OJIP_PUB_DEFAULTS)?'none':'';
  }
}

// ── chart helpers ─────────────────────────────────────────────────────────
function destroyChart(id) {
  if (chartInst[id]) { chartInst[id].destroy(); delete chartInst[id]; }
}
function makeChart(id, cfg) {
  destroyChart(id);
  cfg.plugins = (cfg.plugins || []).concat(_ojipWhiteBgPlugin);
  chartInst[id] = new Chart(document.getElementById(id), cfg);
  return chartInst[id];
}

// Run fn() with pane temporarily forced to display:block so that
// Chart.js can read correct layout dimensions even while the pane is hidden.
// visibility:hidden keeps it invisible to the user during this window.
function _withPaneVisible(paneId, fn) {
  const pane = document.getElementById(paneId);
  const wasHidden = getComputedStyle(pane).display === 'none';
  if (wasHidden) {
    pane.style.display = 'block';
    pane.style.visibility = 'hidden';
    void pane.offsetWidth; // force synchronous layout
  }
  fn();
  if (wasHidden) {
    pane.style.display = '';
    pane.style.visibility = '';
  }
}

// ── tab rendering helpers ─────────────────────────────────────────────────
function activeTabId() {
  return (document.querySelector('#ojipTabs .nav-link.active')?.getAttribute('href') || '#tab-curves').slice(1);
}
function markTabsDirty(...ids) { ids.forEach(id => dirtyTabs.add(id)); }
// renderDirtyTab is called when the tab becomes visible AFTER the user has
// changed data (remove file, FJ/FI edit, etc.).  params/diag are also
// pre-rendered in renderResults, so this only runs when they are re-dirty.
function renderDirtyTab(tabId) {
  if (!ojipData || !dirtyTabs.has(tabId)) return;
  dirtyTabs.delete(tabId);
  if (tabId === 'tab-curves') {
    const activeNorm = document.querySelector('#norm-btns .btn-primary')?.dataset?.norm || 'double_norm';
    renderCurvesChart(activeNorm);
    buildFJTable();
  } else if (tabId === 'tab-params') {
    const pgroup = document.querySelector('#param-group-btns .btn-primary')?.dataset?.pgroup || 'yields';
    renderParamsChart(pgroup);
    renderParamsTable(pgroup);
  } else if (tabId === 'tab-groups') {
    refreshGroupSummary();
    if (hasGroups()) {
      document.getElementById('group-results').style.display = '';
      _renderAllOjipGroupCharts();
    }
  } else if (tabId === 'tab-diag') {
    renderDiagnostics();
  }
}

// Compact legend — small font, tight spacing, labels truncated at 24 chars
function compactLegend(position = 'right') {
  return {
    display: true,
    position,
    labels: {
      font:      { size: 10 },
      padding:   4,
      boxWidth:  12,
      boxHeight: 8,
      filter:    item => item.text !== '',
      generateLabels(chart) {
        const items = Chart.defaults.plugins.legend.labels.generateLabels(chart);
        return items.map(d => ({
          ...d,
          text: d.text?.length > 24 ? d.text.slice(0, 22) + '…' : (d.text ?? ''),
        }));
      },
    },
  };
}

// ── external scrollable legend ────────────────────────────────────────────
function buildScrollLegend(canvasId, filterFn) {
  const chart = chartInst[canvasId];
  const el    = document.getElementById(canvasId + '-legend');
  if (!chart || !el) return;
  if (!filterFn) filterFn = ds => ds.label && ds.label !== '';
  const groups = [];
  const datasets = chart.data.datasets;
  let cur = null;
  datasets.forEach((ds, i) => {
    if (filterFn(ds)) {
      cur = { label: ds.label, color: ds.borderColor || ds.backgroundColor, indices: [i] };
      groups.push(cur);
    } else if (cur) {
      cur.indices.push(i);
    }
  });
  el.innerHTML = '';
  groups.forEach(g => {
    const row = document.createElement('div');
    row.className = 'll-row';
    row.title = g.label;
    const box = document.createElement('span');
    box.className = 'll-box';
    box.style.background = g.color;
    const txt = document.createElement('span');
    txt.className = 'll-txt';
    txt.textContent = g.label.length > 28 ? g.label.slice(0, 26) + '…' : g.label;
    row.appendChild(box);
    row.appendChild(txt);
    row.addEventListener('click', () => {
      const hide = !chart.getDatasetMeta(g.indices[0]).hidden;
      g.indices.forEach(idx => { chart.getDatasetMeta(idx).hidden = hide; });
      chart.update();
      row.classList.toggle('ll-hidden', hide);
    });
    el.appendChild(row);
  });
}

// Common scatter (log x-axis) options
function logScatterOpts(xLabel, yLabel) {
  const xCfg  = { type: 'logarithmic',
                   title: { display: true, text: xLabel },
                   ticks: { callback: v => v >= 1 ? v : (v >= 0.01 ? +v.toFixed(2) : +v.toExponential(1)) }};
  return {
    animation: false,
    parsing: false,          // data already in {x,y} format — skip parse step
    responsive: true,
    maintainAspectRatio: false,
    scales: { x: xCfg, y: { title: { display: true, text: yLabel } } },
    plugins: {
      legend:  compactLegend('right'),
      tooltip: { mode: 'nearest', intersect: false },
    },
    elements: { line: { tension: 0 } },
  };
}
// Common bar options
function barOpts(yLabel) {
  return {
    animation: false,
    responsive: true,
    maintainAspectRatio: false,
    scales: { x: { ticks: { maxRotation: 40 } }, y: { title: { display: true, text: yLabel || '' } } },
    plugins: { legend: compactLegend('top') },
  };
}

// ── JIP parameter calculation ──────────────────────────────────────────────
function _safeDiv(a, b) {
  return (b !== 0 && isFinite(b)) ? a / b : null;
}

function calcJIP(kv) {
  const F0 = kv.F0, FM = kv.FM, FK = kv.FK, F50 = kv.F50, FJ = kv.FJ, FI = kv.FI;
  if (F0 == null || FM == null || FJ == null || FI == null) return kv;
  const FV      = FM - F0;
  const FVFM    = _safeDiv(FV, FM);
  const M0      = _safeDiv(4 * (FK - F50), FV);
  const VJ      = _safeDiv(FJ - F0, FV);
  const VI      = _safeDiv(FI - F0, FV);
  const PSIE0   = VJ != null ? 1 - VJ : null;
  const PSIR0   = VI != null ? 1 - VI : null;
  const DELTAR0 = _safeDiv(PSIR0, PSIE0);
  const PHIE0   = (FVFM != null && PSIE0 != null) ? FVFM * PSIE0 : null;
  const PHIR0   = (FVFM != null && PSIR0 != null) ? FVFM * PSIR0 : null;
  const TR0RC   = _safeDiv(M0, VJ);
  const ABSRC   = _safeDiv(TR0RC, FVFM);
  const ET0RC   = (TR0RC != null && PSIE0 != null) ? TR0RC * PSIE0 : null;
  const RE0RC   = (TR0RC != null && PSIR0 != null) ? TR0RC * PSIR0 : null;
  const DI0RC   = (ABSRC != null && TR0RC != null) ? ABSRC - TR0RC : null;
  const SM      = _safeDiv(kv.Area_OP, FV);
  const N       = (SM != null && M0 != null && VJ != null) ? _safeDiv(SM * M0, VJ) : null;
  return {
    F0, FM, FK, FJ, FI, FV,
    OJ: FJ - F0, JI: FI - FJ, IP: FM - FI,
    FVFM, M0, VJ, VI, PSIE0, PSIR0, DELTAR0, PHIE0, PHIR0,
    ABSRC, TR0RC, ET0RC, RE0RC, DI0RC,
    Area_OJ: kv.Area_OJ, Area_JI: kv.Area_JI, Area_IP: kv.Area_IP, Area_OP: kv.Area_OP,
    SM, N,
    FJ_time_user_ms: kv.FJ_time_user_ms, FI_time_user_ms: kv.FI_time_user_ms,
    FJ_time_inflect_ms: kv.FJ_time_inflect_ms, FI_time_inflect_ms: kv.FI_time_inflect_ms,
    FJ_time_deriv_ms: kv.FJ_time_deriv_ms, FI_time_deriv_ms: kv.FI_time_deriv_ms,
    FJ_time_d2zero_ms: kv.FJ_time_d2zero_ms, FI_time_d2zero_ms: kv.FI_time_d2zero_ms,
    FP: kv.FP, FP_time_deriv_ms: kv.FP_time_deriv_ms, FP_time_localmax_ms: kv.FP_time_localmax_ms,
    FP_time_user_ms: kv.FP_time_user_ms, FM_time_ms: kv.FM_time_ms,
    FJ_d2_depth: kv.FJ_d2_depth, FI_d2_depth: kv.FI_d2_depth, FP_d2_depth: kv.FP_d2_depth,
    FJ_ref: kv.FJ_ref, FI_ref: kv.FI_ref, FP_ref: kv.FP_ref,
    deriv_timing_used: kv.deriv_timing_used,
    value_readout: kv.value_readout,
    // pass-through: slopes, dip, decomposition, gaussians
    slope_OJ: kv.slope_OJ, slope_JI: kv.slope_JI, slope_IP: kv.slope_IP,
    dip_IP_amplitude: kv.dip_IP_amplitude, dip_IP_time_ms: kv.dip_IP_time_ms, dip_IP_d1_min: kv.dip_IP_d1_min,
    // Q point / early S (post-P decline)
    FQ: kv.FQ, FQ_time_ms: kv.FQ_time_ms, slope_PQ: kv.slope_PQ, PQ_amplitude: kv.PQ_amplitude, PQ_rel: kv.PQ_rel, FQ_ref: kv.FQ_ref,
    F_earlyS: kv.F_earlyS, F_earlyS_time_ms: kv.F_earlyS_time_ms, slope_P_earlyS: kv.slope_P_earlyS, P_earlyS_amplitude: kv.P_earlyS_amplitude, P_earlyS_rel: kv.P_earlyS_rel,
    slope_Q_earlyS: kv.slope_Q_earlyS, Q_earlyS_amplitude: kv.Q_earlyS_amplitude, Q_earlyS_rel: kv.Q_earlyS_rel,
    A_OJ: kv.A_OJ, A_JI: kv.A_JI, A_IP: kv.A_IP,
    tau_OJ_ms: kv.tau_OJ_ms, tau_JI_ms: kv.tau_JI_ms, tau_IP_ms: kv.tau_IP_ms,
    gauss_center_1_ms: kv.gauss_center_1_ms, gauss_sigma_1: kv.gauss_sigma_1, gauss_amp_1: kv.gauss_amp_1,
    gauss_center_2_ms: kv.gauss_center_2_ms, gauss_sigma_2: kv.gauss_sigma_2, gauss_amp_2: kv.gauss_amp_2,
    gauss_center_3_ms: kv.gauss_center_3_ms, gauss_sigma_3: kv.gauss_sigma_3, gauss_amp_3: kv.gauss_amp_3,
  };
}

// Interpolate fluorescence value at time t_ms from a sorted arrays
function interpAt(timeArr, valArr, t_ms) {
  if (t_ms <= timeArr[0]) return valArr[0];
  if (t_ms >= timeArr[timeArr.length - 1]) return valArr[valArr.length - 1];
  let lo = 0, hi = timeArr.length - 1;
  while (hi - lo > 1) { const mid = (lo + hi) >> 1; if (timeArr[mid] <= t_ms) lo = mid; else hi = mid; }
  const frac = (t_ms - timeArr[lo]) / (timeArr[hi] - timeArr[lo]);
  return valArr[lo] + frac * (valArr[hi] - valArr[lo]);
}

// Trapezoidal integration over indices [a, b)
function trapz(x, y, a, b) {
  let s = 0;
  for (let i = a + 1; i < b; i++) s += (x[i] - x[i - 1]) * (y[i] + y[i - 1]) / 2;
  return s;
}

/** Current "F value interpolation" mode — mirrors `value_readout` server-side. */
function _valueReadout() {
  const v = document.getElementById('value-readout')?.value;
  return (v === 'nearest' || v === 'reconstructed') ? v : 'interp';
}

/** Whether "Allow missing landmarks" checkbox is checked. */
function _allowMissing() {
  const el = document.getElementById('allow-missing');
  return el ? el.checked : false;
}

// Re-calculate key_values for a sample when FJ/FI times change (browser-side)
function recalcKeyValues(fname, fjMs, fiMs) {
  const kv0 = ojipData.key_values[fname];
  if (!kv0) return null;  // guard: no key_values for this curve yet
  const t   = ojipData.time_raw_ms;
  const raw = ojipData.curves[fname].raw;

  // Find index closest to FJ, FI, FM times
  const idxOf = (tMs) => { let bi = 0, bd = Infinity; for (let i = 0; i < t.length; i++) { const d = Math.abs(t[i] - tMs); if (d < bd) { bd = d; bi = i; } } return bi; };

  // Read a fluorescence value at tMs — must match _read_value_at() in
  // OJIP_data_analysis.py, or the browser table and the exported .xlsx disagree.
  const vr = _valueReadout();
  const recon = ojipData.curves[fname]?.reconstructed;
  const tLog  = ojipData.time_log_ms;
  const readAt = (tMs) => {
    if (vr === 'nearest') return raw[idxOf(tMs)];
    if (vr === 'reconstructed' && recon && tLog && kv0.F0 != null && kv0.FM != null) {
      // Spline is fitted to V = (F - F0)/FV, and FV === FMFORNORM, so this is exact.
      return kv0.F0 + interpAt(tLog, recon, tMs) * (kv0.FM - kv0.F0);
    }
    return interpAt(t, raw, tMs);
  };

  const FJ_new = readAt(fjMs);
  const FI_new = readAt(fiMs);
  // FM: re-read at FM_time (no-op for interp/nearest on dense grids where
  // FM_time is a sample time; reconstructed may differ slightly)
  const FM_new = (kv0.FM_time_ms != null) ? readAt(kv0.FM_time_ms) : kv0.FM;
  // FP: value at the detected P-step timing
  const FP_new = (kv0.FP_time_user_ms != null) ? readAt(kv0.FP_time_user_ms) : kv0.FP;
  // FQ: value at Q-point timing
  const FQ_new = (kv0.FQ_time_ms != null) ? readAt(kv0.FQ_time_ms) : kv0.FQ;

  const fjIdx = idxOf(fjMs);
  const fiIdx = idxOf(fiMs);
  const fmIdx = idxOf(kv0.FM_time_ms ?? t[t.length - 1]);
  const fmRaw = FM_new ?? kv0.FM;
  // areaAbove(a, b) is end-EXCLUSIVE, so the I-P and O-P integrations must run
  // to fmIdx + 1 to include the FM row itself — matching _calc_areas_fm_timing()
  // in OJIP_data_analysis.py, which integrates y.iloc[:Fm_idx + 1].
  const fmEnd = Math.min(fmIdx + 1, t.length);

  const areaBelow = (a, b) => trapz(t, raw, a, b);
  const areaAbove = (a, b) => (t[b - 1] - t[a]) * fmRaw - areaBelow(a, b);

  // Recompute FQ-derived slopes with readout-adjusted FM and FQ
  const _fmRef = kv0.FM_time_ms ?? kv0.FP_time_user_ms;
  let PQ_amp = kv0.PQ_amplitude, slope_PQ = kv0.slope_PQ, PQ_rel = kv0.PQ_rel;
  if (FQ_new != null && FM_new != null && _fmRef != null && kv0.FQ_time_ms != null) {
    const dt = kv0.FQ_time_ms - _fmRef;
    PQ_amp = FQ_new - FM_new;
    slope_PQ = dt > 0 ? PQ_amp / dt : null;
    const fv = FM_new - kv0.F0;
    PQ_rel = (fv && fv !== 0) ? PQ_amp / fv : null;
  }
  // Recompute slope_IP with readout-adjusted FM and FI
  let slope_IP = kv0.slope_IP;
  if (FM_new != null && FI_new != null && kv0.FP_time_user_ms != null) {
    const dt_ip = (kv0.FP_time_user_ms ?? kv0.FM_time_ms) - fiMs;
    slope_IP = dt_ip > 0 ? (FM_new - FI_new) / dt_ip : null;
  }

  return {
    // FK / F50 are deliberately left untouched: they sit at fixed times, do not
    // depend on the FJ/FI timings this function recomputes, and the server
    // already applied the readout mode plus its same-index guard (which widens
    // the F50↔FK interval on coarse grids so M₀ cannot collapse to zero).
    ...kv0,
    FJ: FJ_new, FI: FI_new, FM: FM_new, FP: FP_new, FQ: FQ_new,
    FJ_time_user_ms: fjMs, FI_time_user_ms: fiMs,
    value_readout: vr,
    slope_IP, slope_PQ, PQ_amplitude: PQ_amp, PQ_rel,
    Area_OJ: areaAbove(0, fjIdx),
    Area_JI: areaAbove(fjIdx, fiIdx),
    Area_IP: areaAbove(fiIdx, fmEnd),
    Area_OP: areaAbove(0, fmEnd),
  };
}

function recalcAllParams() {
  paramData = {};
  for (const fname of ojipData.files) {
    const kv = ojipData.key_values[fname];
    if (kv) paramData[fname] = calcJIP(kv);
  }
}

// ── O-J densify payload / display helpers (module scope) ─────────────────
function _buildOjDensifyPayload() {
  const enabled = document.getElementById('oj-densify-chk')?.checked || false;
  const model = document.getElementById('oj-densify-model')?.value || 'exponential';
  let modelParams = null;
  if (enabled) {
    if (model === 'exponential') {
      const tau = parseFloat(document.getElementById('oj-tau-input')?.value);
      if (tau > 0) modelParams = { tau_ms: tau };
    } else if (model === 'biexponential') {
      modelParams = {};
      const t1 = parseFloat(document.getElementById('oj-tau1-input')?.value);
      const t2 = parseFloat(document.getElementById('oj-tau2-input')?.value);
      if (t1 > 0) modelParams.tau1_ms = t1;
      if (t2 > 0) modelParams.tau2_ms = t2;
    } else if (model === 'connectivity') {
      modelParams = {};
      const p = parseFloat(document.getElementById('oj-p-input')?.value);
      const kL = parseFloat(document.getElementById('oj-kL-input')?.value);
      const kox = parseFloat(document.getElementById('oj-kox-input')?.value);
      if (!isNaN(p) && p >= 0) modelParams.p = p;
      if (kL > 0) modelParams.k_L = kL;
      if (!isNaN(kox) && kox >= 0) modelParams.k_ox = kox;
    }
    // 'linear' has no user-tuneable params
  }
  return { oj_densify: enabled, oj_model: model, oj_model_params: modelParams };
}

function _formatDensifyInfo(info) {
  if (!info) return '';
  let txt = '';
  switch (info.model) {
    case 'exponential':
      txt = `\u03c4 = ${info.tau_ms} ms, A = ${info.A}`;
      break;
    case 'biexponential':
      txt = `A\u2081=${info.A1}, \u03c4\u2081=${info.tau1_ms} ms, A\u2082=${info.A2}, \u03c4\u2082=${info.tau2_ms} ms`;
      break;
    case 'connectivity':
      txt = `p = ${info.p}, k\u2097 = ${info.k_L} ms\u207b\u00b9, k\u2092\u2093 = ${info.k_ox} ms\u207b\u00b9, A = ${info.A}`;
      break;
    case 'linear':
      txt = `slope = ${info.slope}, intercept = ${info.intercept}`;
      break;
    default:
      if (info.tau_ms != null) txt = `\u03c4 = ${info.tau_ms} ms, A = ${info.A}`;
      else txt = JSON.stringify(info);
  }
  if (info._fallback) txt += ` (fallback from ${info._original_model})`;
  return txt;
}

function _populateDensifyInputs(info) {
  // No-op: fitted values are shown in the status text (_formatDensifyInfo).
  // Do NOT auto-fill input fields — that would convert "auto" (empty) into a
  // fixed constraint for every subsequent fit, defeating per-curve fitting.
}

// ── FJ/FI detection mode dropdown sync system ──────────────────────────────
// All FJ / FI dropdowns across tabs stay in sync. The authoritative pair
// (fj-detect-mode / fi-detect-mode) is read by helper functions and API calls.
const _FJ_DD_IDS = ['fj-detect-mode', 'fj-mode-sidebar'];
const _FI_DD_IDS = ['fi-detect-mode', 'fi-mode-sidebar'];

function _syncAllFjDropdowns(value) {
  for (const id of _FJ_DD_IDS) { const el = document.getElementById(id); if (el) el.value = value; }
}
function _syncAllFiDropdowns(value) {
  for (const id of _FI_DD_IDS) { const el = document.getElementById(id); if (el) el.value = value; }
}

/** Enable/disable the diagnostics fixed-time and fallback inputs based on dropdown selection.
 *  Fixed-time inputs: enabled when mode == 'fixed'.
 *  Fallback inputs: enabled when mode != 'fixed' (timing used when auto-detection fails). */
function _syncFixedTimeInputsVisibility() {
  const fjMode = document.getElementById('fj-detect-mode')?.value || 'fixed';
  const fiMode = document.getElementById('fi-detect-mode')?.value || 'fixed';
  for (const [mode, prefix] of [[fjMode, 'fj'], [fiMode, 'fi']]) {
    const isFixed = mode === 'fixed';
    // Apply to both diagnostics and sidebar locations
    for (const loc of ['diag', 'sidebar']) {
      // Fixed-time input: enabled when mode == 'fixed'
      const ftId = loc === 'sidebar'
        ? (prefix === 'fj' ? 'FJ_time' : 'FI_time')
        : prefix + '-fixed-time-' + loc;
      const inp  = document.getElementById(ftId);
      const wrap = document.getElementById(prefix + '-fixed-time-' + loc + '-wrap');
      if (inp)  { inp.disabled = !isFixed;  inp.style.opacity  = isFixed ? '1' : '0.45'; }
      if (wrap) { wrap.style.opacity = isFixed ? '1' : '0.45'; }
      // Fallback inputs: enabled when mode != 'fixed'
      const fbSuffix = loc === 'sidebar' ? '-' + loc : '';
      const fbLabelId = prefix + '-fallback' + (loc === 'sidebar' ? '-sidebar-label' : '-label');
      const fbWrapId  = prefix + '-fallback' + (loc === 'sidebar' ? '-sidebar-wrap' : '-wrap');
      const fbInpId   = prefix + '-fallback' + (loc === 'sidebar' ? '-sidebar' : '-time');
      const fbLabel = document.getElementById(fbLabelId);
      const fbWrap  = document.getElementById(fbWrapId);
      const fbInp   = document.getElementById(fbInpId);
      if (fbLabel) fbLabel.style.opacity = isFixed ? '0.35' : '1';
      if (fbWrap)  fbWrap.style.opacity  = isFixed ? '0.35' : '1';
      if (fbInp)   { fbInp.disabled = isFixed; fbInp.style.opacity = isFixed ? '0.35' : '1'; }
      // Log-decade window inputs: same visibility as fallback
      const ldLabel = document.getElementById(prefix + '-logdec' + (loc === 'sidebar' ? '-sidebar-label' : '-label'));
      const ldWrap  = document.getElementById(prefix + '-logdec' + (loc === 'sidebar' ? '-sidebar-wrap' : '-wrap'));
      const ldInp   = document.getElementById(prefix + '-logdec' + (loc === 'sidebar' ? '-sidebar' : ''));
      const ivDisp  = document.getElementById(prefix + '-interval' + (loc === 'sidebar' ? '-sidebar' : '-display'));
      if (ldLabel) ldLabel.style.opacity = isFixed ? '0.35' : '1';
      if (ldWrap)  ldWrap.style.opacity  = isFixed ? '0.35' : '1';
      if (ldInp)   { ldInp.disabled = isFixed; ldInp.style.opacity = isFixed ? '0.35' : '1'; }
      if (ivDisp)  ivDisp.style.opacity  = isFixed ? '0.35' : '1';
    }
  }
  updateFallbackIntervals();
}

/** Update the live interval display next to FJ/FI fallback inputs (diagnostics + sidebar). */
function updateFallbackIntervals() {
  // FJ / FI: center = fallback timing
  for (const prefix of ['fj', 'fi']) {
    for (const [fbId, ldId, dispId] of [
      [prefix + '-fallback-time',    prefix + '-logdec',         prefix + '-interval-display'],
      [prefix + '-fallback-sidebar', prefix + '-logdec-sidebar', prefix + '-interval-sidebar'],
    ]) {
      const fb  = parseFloat(document.getElementById(fbId)?.value);
      const ld  = parseFloat(document.getElementById(ldId)?.value);
      const el  = document.getElementById(dispId);
      if (!el || !isFinite(fb) || !isFinite(ld) || fb <= 0 || ld <= 0) {
        if (el) el.textContent = '';
        continue;
      }
      const lo = fb / Math.pow(10, ld);
      const hi = fb * Math.pow(10, ld);
      el.textContent = '[' + lo.toFixed(1) + ' \u2013 ' + hi.toFixed(1) + ' ms]';
    }
  }
  // FP / FQ: center = expected timing
  for (const prefix of ['fp', 'fq']) {
    for (const [expId, ldId, dispId] of [
      [prefix + '-expected',         prefix + '-logdec',         prefix + '-interval-display'],
      [prefix + '-expected-sidebar', prefix + '-logdec-sidebar', prefix + '-interval-sidebar'],
    ]) {
      const exp = parseFloat(document.getElementById(expId)?.value);
      const ld  = parseFloat(document.getElementById(ldId)?.value);
      const el  = document.getElementById(dispId);
      if (!el || !isFinite(exp) || !isFinite(ld) || exp <= 0 || ld <= 0) {
        if (el) el.textContent = '';
        continue;
      }
      const lo = exp / Math.pow(10, ld);
      const hi = exp * Math.pow(10, ld);
      el.textContent = '[' + lo.toFixed(1) + ' \u2013 ' + hi.toFixed(1) + ' ms]';
    }
  }
}

/** Sync diagnostics fixed-time inputs FROM sidebar inputs. */
function _syncDiagFixedTimeFromSidebar() {
  const fjDiag = document.getElementById('fj-fixed-time-diag');
  const fiDiag = document.getElementById('fi-fixed-time-diag');
  const fjSide = document.getElementById('FJ_time');
  const fiSide = document.getElementById('FI_time');
  if (fjDiag && fjSide) fjDiag.value = fjSide.value;
  if (fiDiag && fiSide) fiDiag.value = fiSide.value;
}

/** Recalculate FJ/FI timing + JIP params for all curves using per-point
 *  auto/fixed logic, update fjfiMode, badges, and refresh all tabs. */
function _recalcFjFiForAllCurves() {
  // Always update control visibility (fixed-time vs logdec/fallback) even
  // when no data is loaded — the user may change the dropdown before upload.
  _syncFixedTimeInputsVisibility();
  _updateFjFiBadges();
  if (!ojipData || !ojipData.files) return;
  const fjFixed = parseFloat(document.getElementById('FJ_time').value) || 2.0;
  const fiFixed = parseFloat(document.getElementById('FI_time').value) || 30.0;
  for (const fname of ojipData.files) {
    const kv = ojipData.key_values[fname];
    if (!kv) continue;
    const fjAuto = _wantFjDerivTiming() ? _fjAutoTime(kv) : null;
    const fiAuto = _wantFiDerivTiming() ? _fiAutoTime(kv) : null;
    const fjMs = fjAuto != null ? fjAuto : fjFixed;
    const fiMs = fiAuto != null ? fiAuto : fiFixed;
    ojipData.key_values[fname] = recalcKeyValues(fname, fjMs, fiMs);
    paramData[fname] = calcJIP(ojipData.key_values[fname]);
  }
  fjfiMode = _wantDerivTiming() ? 'auto' : 'default';
  _updateFjFiBadges();
  _refreshAfterTimingChange();
}

/** Reset all Diagnostics-tab controls to their default values. */
function _resetDiagDefaults() {
  const _set = (id, val) => { const el = document.getElementById(id); if (el) el.value = val; };
  const _chk = (id, val) => { const el = document.getElementById(id); if (el) el.checked = val; };
  // Fitting method
  _set('fit-method-sel', 'logspline');
  // FJ/FI detection
  _set('fj-detect-mode', 'd2_zero'); _set('fi-detect-mode', 'd2_zero');
  _syncAllFjDropdowns('d2_zero'); _syncAllFiDropdowns('d2_zero');
  // Fixed timings & fallbacks (diagnostics + sidebar)
  _set('fj-fixed-time-diag', '2.0'); _set('fi-fixed-time-diag', '30.0');
  _set('FJ_time', '2.0'); _set('FI_time', '30.0');
  _set('fj-fallback-time', '2.0'); _set('fi-fallback-time', '30.0');
  _set('fj-fallback-sidebar', '2.0'); _set('fi-fallback-sidebar', '30.0');
  _set('fj-logdec', '0.3'); _set('fi-logdec', '0.3');
  _set('fj-logdec-sidebar', '0.3'); _set('fi-logdec-sidebar', '0.3');
  // P point (diagnostics + sidebar)
  _set('p-point-mode', 'local_max'); _set('p-point-mode-sidebar', 'local_max');
  _set('fp-logdec', '0.5'); _set('fp-expected', '316');
  _set('fp-logdec-sidebar', '0.5'); _set('fp-expected-sidebar', '316');
  // Q point (diagnostics + sidebar)
  _set('s-point-mode', 'd2_min'); _set('s-point-mode-sidebar', 'd2_min');
  _set('fq-logdec', '0.3'); _set('fq-expected', '1500');
  _set('fq-logdec-sidebar', '0.3'); _set('fq-expected-sidebar', '1500');
  // F value interpolation (diagnostics + sidebar)
  _set('value-readout', 'interp'); _set('value-readout-sidebar', 'interp');
  // Allow missing
  _chk('allow-missing', false);
  // kr / spline smoothing
  _set('kr-slider', '10');
  // Knot placement
  _set('knot-placement-diag', 'hybrid');
  // O-J densify
  _chk('oj-densify-chk', false);
  // Background/F0 mirror
  _set('mc-bg-mode-sel', 'auto');
  _set('mc-bg-n-input', '1');
  _set('mc-f0-source-sel', 'instrument');
  // F0 time override
  _set('f0-time-input', '');
  // Update visual state
  if (typeof _syncFixedTimeInputsVisibility === 'function') _syncFixedTimeInputsVisibility();
  if (typeof _updateFjFiBadges === 'function') _updateFjFiBadges();
  if (typeof updateFallbackIntervals === 'function') updateFallbackIntervals();
}

/** Show Background / F₀ controls only for AquaPen / FluorPen. */
function _toggleBgF0Visibility(fluorometer) {
  const show = /aquapen/i.test(fluorometer);
  const el = document.getElementById('bg-f0-group');
  if (el) el.style.display = show ? '' : 'none';
}

// ── init ──────────────────────────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
  // Restore saved fluorometer
  const sel = document.getElementById('fluorometer');
  const saved = localStorage.getItem('ojip_fluorometer');
  if (saved && [...sel.options].some(o => o.value === saved)) sel.value = saved;
  sel.addEventListener('change', () => {
    localStorage.setItem('ojip_fluorometer', sel.value);
    _toggleBgF0Visibility(sel.value);
  });
  _toggleBgF0Visibility(sel.value);  // set initial state
  // Reset to defaults button
  const resetBtn = document.getElementById('reset-defaults-btn');
  if (resetBtn) resetBtn.addEventListener('click', _resetDiagDefaults);
  ExcelNaming.init();

  // Prevent browser from opening dropped files anywhere on the page
  document.addEventListener('dragover', e => e.preventDefault());
  document.addEventListener('drop',    e => e.preventDefault());

  // Drop-zone behaviour
  const dz   = document.getElementById('drop-zone');
  const finp = document.getElementById('ojip-files');
  dz.addEventListener('click', e => { if (e.target.tagName !== 'LABEL' && e.target !== finp) finp.click(); });
  dz.addEventListener('dragenter', e => { e.preventDefault(); dz.style.background = '#e8f4fd'; });
  dz.addEventListener('dragover',  e => { e.preventDefault(); dz.style.background = '#e8f4fd'; });
  dz.addEventListener('dragleave', () => { dz.style.background = '#f8f9fa'; });
  dz.addEventListener('drop', e => {
    e.preventDefault(); dz.style.background = '#f8f9fa';
    finp.files = e.dataTransfer.files; updateFileList();
  });
  finp.addEventListener('change', updateFileList);

  // Analyze button
  document.getElementById('analyze-btn').addEventListener('click', uploadAndAnalyze);

  // Norm buttons (curves tab)
  document.getElementById('norm-btns').addEventListener('click', e => {
    const btn = e.target.closest('[data-norm]'); if (!btn) return;
    setActiveBtn('norm-btns', btn);
    renderCurvesChart(btn.dataset.norm);
  });

  // Param group buttons
  document.getElementById('param-group-btns').addEventListener('click', e => {
    const btn = e.target.closest('[data-pgroup]'); if (!btn) return;
    setActiveBtn('param-group-btns', btn);
    renderParamsChart(btn.dataset.pgroup);
    renderParamsTable(btn.dataset.pgroup);
  });

  // Copy params table
  document.getElementById('copy-params-btn').addEventListener('click', copyParamsTable);

  // Toggle FJ/FI between default (2/30 ms) and auto-detected timings
  // Wire change events: any FJ dropdown → sync all FJ dropdowns + recalc
  _FJ_DD_IDS.forEach(id => {
    const el = document.getElementById(id);
    if (el) el.addEventListener('change', () => {
      _syncAllFjDropdowns(el.value);
      _recalcFjFiForAllCurves();
    });
  });
  _FI_DD_IDS.forEach(id => {
    const el = document.getElementById(id);
    if (el) el.addEventListener('change', () => {
      _syncAllFiDropdowns(el.value);
      _recalcFjFiForAllCurves();
    });
  });

  // Diagnostics fixed-time inputs: two-way sync with sidebar FJ_time / FI_time
  const fjFixedDiag = document.getElementById('fj-fixed-time-diag');
  const fiFixedDiag = document.getElementById('fi-fixed-time-diag');
  const fjTimeSide  = document.getElementById('FJ_time');
  const fiTimeSide  = document.getElementById('FI_time');
  if (fjFixedDiag && fjTimeSide) {
    fjFixedDiag.addEventListener('input', () => {
      fjTimeSide.value = fjFixedDiag.value;
      _recalcFjFiForAllCurves();
    });
  }
  if (fiFixedDiag && fiTimeSide) {
    fiFixedDiag.addEventListener('input', () => {
      fiTimeSide.value = fiFixedDiag.value;
      _recalcFjFiForAllCurves();
    });
  }
  if (fjTimeSide && fjFixedDiag) {
    fjTimeSide.addEventListener('input', () => {
      fjFixedDiag.value = fjTimeSide.value;
    });
  }
  if (fiTimeSide && fiFixedDiag) {
    fiTimeSide.addEventListener('input', () => {
      fiFixedDiag.value = fiTimeSide.value;
    });
  }
  _syncDiagFixedTimeFromSidebar();

  // Two-way sync: sidebar ↔ diagnostics for logdec and fallback inputs
  for (const [sideId, diagId] of [
    ['fj-logdec-sidebar',   'fj-logdec'],
    ['fi-logdec-sidebar',   'fi-logdec'],
    ['fj-fallback-sidebar', 'fj-fallback-time'],
    ['fi-fallback-sidebar', 'fi-fallback-time'],
    ['fp-logdec-sidebar',   'fp-logdec'],
    ['fp-expected-sidebar',  'fp-expected'],
    ['fq-logdec-sidebar',   'fq-logdec'],
    ['fq-expected-sidebar',  'fq-expected'],
  ]) {
    const sideEl = document.getElementById(sideId);
    const diagEl = document.getElementById(diagId);
    if (sideEl && diagEl) {
      sideEl.addEventListener('input', () => { diagEl.value = sideEl.value; updateFallbackIntervals(); });
      diagEl.addEventListener('input', () => { sideEl.value = diagEl.value; updateFallbackIntervals(); });
    }
  }

  // Two-way sync: sidebar ↔ diagnostics for P-point, Q-point, and value-readout dropdowns
  for (const [sideId, diagId] of [
    ['p-point-mode-sidebar', 'p-point-mode'],
    ['s-point-mode-sidebar', 's-point-mode'],
    ['value-readout-sidebar', 'value-readout'],
  ]) {
    const sideEl = document.getElementById(sideId);
    const diagEl = document.getElementById(diagId);
    if (sideEl && diagEl) {
      sideEl.addEventListener('change', () => { diagEl.value = sideEl.value; });
      diagEl.addEventListener('change', () => { sideEl.value = diagEl.value; });
    }
  }

  // Initial sync: copy diagnostics logdec/fallback/expected values to sidebar
  for (const [diagId, sideId] of [
    ['fj-logdec',        'fj-logdec-sidebar'],
    ['fi-logdec',        'fi-logdec-sidebar'],
    ['fj-fallback-time', 'fj-fallback-sidebar'],
    ['fi-fallback-time', 'fi-fallback-sidebar'],
    ['fp-logdec',        'fp-logdec-sidebar'],
    ['fp-expected',      'fp-expected-sidebar'],
    ['fq-logdec',        'fq-logdec-sidebar'],
    ['fq-expected',      'fq-expected-sidebar'],
    ['p-point-mode',     'p-point-mode-sidebar'],
    ['s-point-mode',     's-point-mode-sidebar'],
    ['value-readout',    'value-readout-sidebar'],
  ]) {
    const d = document.getElementById(diagId);
    const s = document.getElementById(sideId);
    if (d && s) s.value = d.value;
  }

  _syncFixedTimeInputsVisibility();

  // Groups tab
  document.getElementById('select-all-check').addEventListener('change', e => {
    document.querySelectorAll('.group-check').forEach(cb => cb.checked = e.target.checked);
  });
  document.getElementById('sort-asc-btn').addEventListener('click',  () => sortFiles('asc'));
  document.getElementById('sort-desc-btn').addEventListener('click', () => sortFiles('desc'));
  document.getElementById('auto-detect-btn').addEventListener('click', autoDetectGroups);
  document.getElementById('clear-groups-btn').addEventListener('click', clearAllGroups);
  document.getElementById('assign-group-btn').addEventListener('click', assignGroup);

  // Pub settings card — any input re-renders all group charts
  const ojipPubBody = document.getElementById('ojip-pub-body');
  if (ojipPubBody) {
    const _onPubChange = () => { readOjipPubSettings(); syncDomFromOjipPub(); if (hasGroups()) _renderAllOjipGroupCharts(); };
    ojipPubBody.addEventListener('input',  _onPubChange);
    ojipPubBody.addEventListener('change', _onPubChange);
  }
  document.getElementById('ojip-pub-reset-btn')?.addEventListener('click', () => {
    ojipPub = Object.assign({}, OJIP_PUB_DEFAULTS);
    ojipPub.perChart = {};
    for (const [k, v] of Object.entries(OJIP_PER_CHART_DEFAULTS)) ojipPub.perChart[k] = Object.assign({}, v);
    try { localStorage.removeItem('ojip_grp_pub'); } catch(e) {}
    syncDomFromOjipPub();
    if (hasGroups()) _renderAllOjipGroupCharts();
  });
  // Per-chart settings — curve charts (re-render only that chart)
  for (const [nm, renderFn, bodyId] of [
    ['raw', renderGrpCurvesRaw, 'grp-raw-body'],
    ['f0',  renderGrpCurvesF0,  'grp-f0-body'],
    ['fm',  renderGrpCurvesFM,  'grp-fm-body'],
    ['dn',  renderGrpCurvesDN,  null],
  ]) {
    const panel = document.getElementById(`ojip-pc-${nm}-panel`);
    if (panel) {
      const _onPc = () => { readOjipPubSettings(); if (hasGroups()) { _withVisible(bodyId ? document.getElementById(bodyId) : null, renderFn); _applyOjipPubAspectRatio(); } };
      panel.addEventListener('input',  _onPc);
      panel.addEventListener('change', _onPc);
    }
  }
  // Per-chart settings — param bar charts
  for (const [nm, renderFn] of [
    ['yields', renderGrpParamsYields], ['fluxes', renderGrpParamsFluxes],
    ['areas',  renderGrpParamsAreas],  ['tech',   renderGrpParamsTech],
  ]) {
    const panel = document.getElementById(`ojip-pc-${nm}-panel`);
    if (panel) {
      const _onPc = () => { readOjipPubSettings(); if (hasGroups()) renderFn(); };
      panel.addEventListener('input',  _onPc);
      panel.addEventListener('change', _onPc);
    }
  }
  // Individual trace toggles
  document.getElementById('show-indiv-raw-check')?.addEventListener('change', () => { if (hasGroups()) _withVisible(document.getElementById('grp-raw-body'), renderGrpCurvesRaw); });
  document.getElementById('show-indiv-f0-check') ?.addEventListener('change', () => { if (hasGroups()) _withVisible(document.getElementById('grp-f0-body'),  renderGrpCurvesF0); });
  document.getElementById('show-indiv-fm-check') ?.addEventListener('change', () => { if (hasGroups()) _withVisible(document.getElementById('grp-fm-body'),  renderGrpCurvesFM); });
  document.getElementById('show-indiv-dn-check') ?.addEventListener('change', () => { if (hasGroups()) renderGrpCurvesDN(); });
  // Resize charts when their collapsed section is expanded
  for (const [bodyId, chartId] of [
    ['grp-raw-body','grp-curves-raw-chart'],
    ['grp-f0-body', 'grp-curves-f0-chart'],
    ['grp-fm-body', 'grp-curves-fm-chart'],
  ]) {
    document.getElementById(bodyId)?.addEventListener('shown.bs.collapse', () => {
      chartInst[chartId]?.resize();
      _applyOjipPubAspectRatio();
    });
  }

  // Export to statistics
  document.getElementById('export-stats-btn').addEventListener('click', exportToStatistics);

  // Diagnostics kr slider
  const krSlider = document.getElementById('kr-slider');
  const krDisp   = document.getElementById('kr-display');
  krSlider.addEventListener('input', () => { krDisp.textContent = krSlider.value; });
  document.getElementById('refit-btn').addEventListener('click', refitSplines);

  // F0 timing override — live warning/note feedback
  document.getElementById('f0-time-input')?.addEventListener('input', updateF0InputNotes);

  // O-J densify checkbox + model selector → show/hide params
  const ojDensifyChk  = document.getElementById('oj-densify-chk');
  const ojModelSel    = document.getElementById('oj-densify-model');
  const ojParamsWrap  = document.getElementById('oj-densify-params');
  function _ojDensifyUpdateUI() {
    const enabled = ojDensifyChk && ojDensifyChk.checked;
    if (ojModelSel) ojModelSel.disabled = !enabled;
    if (ojParamsWrap) ojParamsWrap.style.display = enabled ? '' : 'none';
    const model = ojModelSel ? ojModelSel.value : 'exponential';
    ['exponential', 'biexponential', 'connectivity', 'linear'].forEach(m => {
      const el = document.getElementById('oj-params-' + m);
      if (el) el.style.display = (enabled && model === m) ? '' : 'none';
    });
    if (!enabled) {
      const st = document.getElementById('oj-densify-status');
      if (st) st.textContent = '';
    }
  }
  if (ojDensifyChk) ojDensifyChk.addEventListener('change', _ojDensifyUpdateUI);
  if (ojModelSel)   ojModelSel.addEventListener('change', _ojDensifyUpdateUI);

  // Delegated listeners that must survive table rebuilds
  document.getElementById('fjtable').addEventListener('change', _onFJTableChange);
  document.getElementById('group-assign-table').addEventListener('click', _onGroupAssignClick);

  // Sync pub settings panel from saved state
  syncDomFromOjipPub();

  // On tab open: re-render if dirty (data changed while tab was hidden),
  // then resize so Chart.js picks up the now-visible canvas dimensions.
  document.getElementById('ojipTabs').addEventListener('shown.bs.tab', e => {
    const tabId = (e.target.getAttribute('href') || '').slice(1);

    // Multi-curve time-series tab: resize charts on show
    if (tabId === 'tab-timeseries') {
      chartInst['mc-param-time-chart']?.resize();
      chartInst['mc-aggregate-chart']?.resize();
      return;
    }

    if (!ojipData) return;
    renderDirtyTab(tabId); // no-op when not dirty
    if (tabId === 'tab-curves') {
      chartInst['curves-chart']?.resize();
    } else if (tabId === 'tab-params') {
      chartInst['params-chart']?.resize();
    } else if (tabId === 'tab-diag') {
      ['diag-recon-chart', 'diag-resid-chart', 'diag-d2-chart', 'diag-d3-chart']
        .forEach(id => chartInst[id]?.resize());
    } else if (tabId === 'tab-groups') {
      ['grp-curves-raw-chart','grp-curves-f0-chart','grp-curves-fm-chart','grp-curves-dn-chart',
       'grp-params-yields-chart','grp-params-fluxes-chart','grp-params-areas-chart','grp-params-tech-chart']
        .forEach(id => chartInst[id]?.resize());
      _applyOjipPubAspectRatio();
    }
  });
});

// ── Excel naming builder ──────────────────────────────────────────────────
const ExcelNaming = (() => {
  const FIELDS = [
    { key: 'line',     label: 'Line',    example: 'Col-0' },
    { key: 'day',      label: 'Day',     example: 'D1' },
    { key: 'hours',    label: 'Hour',    example: '11:00' },
    { key: 'plantId',  label: 'PlantID', example: '24_STQR_At_199' },
    { key: 'position', label: 'Position',example: 'D4' },
    { key: 'trayId',   label: 'TrayID',  example: '24_STQR_At_Tray010' },
  ];

  // Default: Line, Day, Hour active
  let activeKeys = ['line', 'day', 'hours'];

  function _isActive(key) { return activeKeys.includes(key); }

  function _getSep() {
    return (document.getElementById('excel-naming-sep') || {}).value || '_';
  }

  function _updatePreview() {
    const sep = _getSep();
    const preview = activeKeys
      .map(k => FIELDS.find(f => f.key === k)?.example || k)
      .join(sep);
    const el = document.getElementById('excel-naming-preview');
    if (el) el.textContent = preview || '(no fields selected)';
  }

  function _syncBadges() {
    const container = document.getElementById('excel-naming-blocks');
    if (!container) return;
    const badges = container.querySelectorAll('.excel-name-block');
    // Reorder badges to match activeKeys order, then append inactive ones
    const ordered = [];
    for (const key of activeKeys) {
      for (const b of badges) { if (b.dataset.field === key) { ordered.push(b); break; } }
    }
    for (const b of badges) {
      if (!activeKeys.includes(b.dataset.field)) ordered.push(b);
    }
    for (const b of ordered) {
      b.className = _isActive(b.dataset.field)
        ? 'badge badge-primary excel-name-block'
        : 'badge badge-secondary excel-name-block';
      b.style.opacity = _isActive(b.dataset.field) ? '1' : '0.5';
      container.appendChild(b);
    }
    _updatePreview();
  }

  function init() {
    const container = document.getElementById('excel-naming-blocks');
    if (!container) return;

    // Click to toggle
    container.addEventListener('click', e => {
      const badge = e.target.closest('.excel-name-block');
      if (!badge) return;
      const key = badge.dataset.field;
      if (_isActive(key)) {
        activeKeys = activeKeys.filter(k => k !== key);
      } else {
        activeKeys.push(key);
      }
      _syncBadges();
    });

    // Drag-and-drop reorder
    let dragEl = null;
    container.addEventListener('dragstart', e => {
      dragEl = e.target.closest('.excel-name-block');
      if (dragEl) e.dataTransfer.effectAllowed = 'move';
    });
    container.addEventListener('dragover', e => {
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
    });
    container.addEventListener('drop', e => {
      e.preventDefault();
      const target = e.target.closest('.excel-name-block');
      if (!dragEl || !target || dragEl === target) return;
      const dKey = dragEl.dataset.field;
      const tKey = target.dataset.field;
      // Move dKey to position of tKey in activeKeys
      if (_isActive(dKey)) {
        activeKeys = activeKeys.filter(k => k !== dKey);
        const tIdx = activeKeys.indexOf(tKey);
        if (tIdx >= 0) activeKeys.splice(tIdx, 0, dKey);
        else activeKeys.push(dKey);
      }
      _syncBadges();
    });

    // Separator change
    const sepInput = document.getElementById('excel-naming-sep');
    if (sepInput) sepInput.addEventListener('input', _updatePreview);

    _syncBadges();
  }

  function buildName(curve) {
    const sep = _getSep();
    if (!activeKeys.length) return `${curve.index + 1}`;
    return activeKeys.map(k => curve[k] || '').join(sep);
  }

  function getActiveKeys() { return activeKeys.slice(); }

  return { init, buildName, getActiveKeys, FIELDS };
})();

// ── file list helper ──────────────────────────────────────────────────────
function updateFileList() {
  const files = document.getElementById('ojip-files').files;
  const lbl   = document.getElementById('file-count-label');
  const list  = document.getElementById('file-list');
  if (!files.length) { lbl.textContent = 'No files selected'; list.innerHTML = ''; document.getElementById('analyze-btn').disabled = true; return; }
  lbl.textContent = `${files.length} file(s) selected`;
  list.innerHTML = [...files].map(f => `<span class="badge badge-light border mr-1">${f.name}</span>`).join('');
  document.getElementById('analyze-btn').disabled = false;
}

// ── upload & analyze ──────────────────────────────────────────────────────
async function uploadAndAnalyze() {
  const files = document.getElementById('ojip-files').files;
  if (!files.length) return;

  // Clear any previous error/warning message
  const _errReset = document.getElementById('upload-error');
  if (_errReset) {
    _errReset.style.display = 'none';
    _errReset.className = 'alert alert-danger mt-2';
  }

  const fluorometer = document.getElementById('fluorometer').value;

  // ── OJIP Imaging Excel file detection ──
  if (fluorometer === 'OJIPImaging') {
    const xlsxFile = [...files].find(f => f.name.toLowerCase().endsWith('.xlsx'));
    if (!xlsxFile) {
      const errDiv = document.getElementById('upload-error');
      errDiv.innerHTML = '<strong>No .xlsx file found.</strong> Please select an Excel file for OJIP Imaging.';
      errDiv.style.display = '';
      return;
    }
    setLoading(true);
    try {
      const dataset = await MC.parseExcel(xlsxFile);
      setLoading(false);
      if (dataset && dataset.curves.length > 0) {
        mcDataset = dataset;
        mcIsActive = true;
        MC.showExcelSelectionModal(dataset);
        return; // selection modal takes over the flow
      }
    } catch(e) {
      setLoading(false);
      const errDiv = document.getElementById('upload-error');
      errDiv.innerHTML = `<strong>Excel parsing error:</strong> ${e.message}`;
      errDiv.style.display = '';
      return;
    }
  }

  // ── Handy PEA .HAN binary file detection ──
  if (fluorometer === 'HandyPEA') {
    const hanFiles = [...files].filter(f => f.name.toLowerCase().endsWith('.han'));
    if (!hanFiles.length) {
      const errDiv = document.getElementById('upload-error');
      errDiv.innerHTML = '<strong>No .HAN file found.</strong> Please select a Handy PEA .HAN file.';
      errDiv.style.display = '';
      return;
    }
    setLoading(true);
    try {
      const fd = new FormData();
      for (const hf of hanFiles) fd.append('han_file', hf);
      const resp = await fetch('/api/ojip_parse_han', { method: 'POST', body: fd });
      const parsed = await resp.json();
      if (parsed.status !== 'success') throw new Error(parsed.message || 'Parse failed');
      if (!parsed.curves || !parsed.curves.length) throw new Error('No curves found in file.');
      // Build mcDataset in the shape the MC module expects
      mcDataset = {
        fluorometer: 'HandyPEA',
        filename: hanFiles.map(f => f.name).join(', '),
        stem: hanFiles[0].name.replace(/\.[^.]+$/, ''),
        timeUs: parsed.time_native,
        curves: parsed.curves.map((c, i) => ({
          index:     i,
          name:      c.name,
          curveName: c.name,
          timestamp: c.meta.timestamp || '',
          protocol:  `rec ${c.meta.rec_no}, ${c.meta.light} \u00B5mol`,
          values:    c.values,
          bckg:      null,
          foFooter:  null,
          meta:      Object.assign({}, c.meta, { duplicate_of: c.duplicate_of ?? null }),
        })),
        footerData: {},
      };
      mcIsActive = true;
      setLoading(false);
      // Show warnings if any
      if (parsed.warnings && parsed.warnings.length) {
        const errDiv = document.getElementById('upload-error');
        errDiv.innerHTML = '<i class="fa fa-exclamation-triangle mr-1"></i>' +
          parsed.warnings.map(w => w.replace(/</g, '&lt;')).join('<br>');
        errDiv.className = 'alert alert-warning mt-2 mb-0 py-1 px-2 w-100';
        errDiv.style.display = '';
      }
      MC.showSelectionModal(mcDataset);
      return;
    } catch(e) {
      setLoading(false);
      const errDiv = document.getElementById('upload-error');
      errDiv.innerHTML = `<strong>Handy PEA parse error:</strong> ${e.message}`;
      errDiv.style.display = '';
      return;
    }
  }

  // ── PlantECG CSV multi-curve file detection ──
  if (fluorometer === 'PlantECG') {
    const csvFiles = [...files].filter(f => f.name.toLowerCase().endsWith('.csv'));
    if (!csvFiles.length) {
      const errDiv = document.getElementById('upload-error');
      errDiv.innerHTML = '<strong>No .csv file found.</strong> Please select a PlantECG CSV file.';
      errDiv.style.display = '';
      return;
    }
    setLoading(true);
    try {
      const fd = new FormData();
      for (const cf of csvFiles) fd.append('plantecg_file', cf);
      const resp = await fetch('/api/ojip_parse_plantecg', { method: 'POST', body: fd });
      const parsed = await resp.json();
      if (parsed.status !== 'success') throw new Error(parsed.message || 'Parse failed');
      if (!parsed.curves || !parsed.curves.length) throw new Error('No curves found in file.');
      mcDataset = {
        fluorometer: 'PlantECG',
        filename: csvFiles.map(f => f.name).join(', '),
        stem: csvFiles[0].name.replace(/\.[^.]+$/, ''),
        timeUs: parsed.time_native,
        curves: parsed.curves.map((c, i) => ({
          index:     i,
          name:      c.name,
          curveName: c.name,
          timestamp: '',
          protocol:  c.meta.voltage != null ? `${c.meta.voltage}V, ${c.meta.temp1}\u00B0C` : '',
          values:    c.values,
          bckg:      null,
          foFooter:  null,
          meta:      c.meta,
        })),
        footerData: {},
      };
      mcIsActive = true;
      setLoading(false);
      if (parsed.warnings && parsed.warnings.length) {
        const errDiv = document.getElementById('upload-error');
        errDiv.innerHTML = '<i class="fa fa-exclamation-triangle mr-1"></i>' +
          parsed.warnings.map(w => w.replace(/</g, '&lt;')).join('<br>');
        errDiv.className = 'alert alert-warning mt-2 mb-0 py-1 px-2 w-100';
        errDiv.style.display = '';
      }
      MC.showSelectionModal(mcDataset);
      return;
    } catch(e) {
      setLoading(false);
      const errDiv = document.getElementById('upload-error');
      errDiv.innerHTML = `<strong>PlantECG parse error:</strong> ${e.message}`;
      errDiv.style.display = '';
      return;
    }
  }

  // ── Multi-curve detection: check .txt files for FluorPen multi-curve format ──
  for (const f of files) {
    if (f.name.toLowerCase().endsWith('.txt')) {
      try {
        const isMC = await MC.isMultiCurve(f);
        if (isMC) {
          // Parse the full file client-side
          setLoading(true);
          const dataset = await MC.parse(f);
          setLoading(false);
          if (dataset && dataset.curves.length > 1) {
            mcDataset = dataset;
            mcIsActive = true;
            MC.showSelectionModal(dataset);
            return; // selection modal takes over the flow
          }
        }
      } catch(e) {
        console.warn('Multi-curve detection failed for', f.name, e);
      }
    }
  }

  // ── PlantECG mis-selection guard ──
  // If the user uploads comma-separated headerless CSVs but has selected a
  // fluorometer other than PlantECG, peek at the first line.  PlantECG files
  // start with a row of comma-separated decimal time values (e.g. "0.01,0.02,…").
  if (fluorometer !== 'PlantECG') {
    const csvFiles = [...files].filter(f => f.name.toLowerCase().endsWith('.csv'));
    if (csvFiles.length) {
      try {
        const head = await csvFiles[0].slice(0, 1024).text();
        const firstLine = head.split(/\r?\n/)[0].trim();
        const parts = firstLine.split(',');
        // PlantECG signature: ≥50 comma-separated tokens, first ≈ 0.01, all numeric
        if (parts.length >= 50
            && parts.every(p => p.trim() !== '' && !isNaN(p))
            && Math.abs(parseFloat(parts[0]) - 0.01) < 0.005) {
          const errDiv = document.getElementById('upload-error');
          errDiv.innerHTML =
            '<strong>Wrong fluorometer selected.</strong> This CSV file looks like a ' +
            '<em>PlantECG</em> export (headerless, comma-separated time axis starting at 0.01 ms).<br>' +
            'Please select <strong>PlantECG (plantecg.pl, .CSV)</strong> from the fluorometer dropdown and try again.';
          errDiv.style.display = '';
          return;
        }
      } catch(_) { /* ignore peek errors, let the server handle it */ }
    }
  }

  const fd = new FormData();
  for (const f of files) fd.append('OJIP_files', f);
  fd.append('fluorometer', document.getElementById('fluorometer').value);
  fd.append('FJ_time',     document.getElementById('FJ_time').value);
  fd.append('FI_time',     document.getElementById('FI_time').value);
  fd.append('knots_reduction_factor', document.getElementById('kr_input').value);
  fd.append('fit_method', (document.getElementById('fit-method-sel')?.value || 'logspline'));
  fd.append('trim_first', document.getElementById('trim-first-input')?.value || '0');
  fd.append('trim_last',  document.getElementById('trim-last-input')?.value  || '0');
  fd.append('background_mode', document.getElementById('bg-mode-sel')?.value || 'auto');
  fd.append('background_n',    document.getElementById('bg-n-input')?.value || '1');
  fd.append('f0_source',       document.getElementById('f0-source-sel')?.value || 'instrument');
  fd.append('knot_placement',  document.getElementById('knot-placement-sel')?.value || 'hybrid');
  fd.append('use_deriv_timing', _wantDerivTiming() ? 'true' : 'false');
  fd.append('value_readout', _valueReadout());
  if (_allowMissing()) fd.append('allow_missing', 'checked');
  fd.append('fj_detect_mode', document.getElementById('fj-detect-mode')?.value || 'd2_zero');
  fd.append('fi_detect_mode', document.getElementById('fi-detect-mode')?.value || 'd2_zero');
  fd.append('fj_fallback_ms', document.getElementById('fj-fallback-time')?.value || '2.0');
  fd.append('fi_fallback_ms', document.getElementById('fi-fallback-time')?.value || '30.0');
  fd.append('fj_logdec', document.getElementById('fj-logdec')?.value || '0.3');
  fd.append('fi_logdec', document.getElementById('fi-logdec')?.value || '0.3');
  fd.append('fp_expected_ms', document.getElementById('fp-expected')?.value || '316.0');
  fd.append('fp_logdec', document.getElementById('fp-logdec')?.value || '0.5');
  fd.append('fq_expected_ms', document.getElementById('fq-expected')?.value || '1500.0');
  fd.append('fq_logdec', document.getElementById('fq-logdec')?.value || '0.3');
  fd.append('s_point_mode', document.getElementById('s-point-mode')?.value || 'd2_min');
  fd.append('p_point_mode', document.getElementById('p-point-mode')?.value || 'd2_min');
  const _f0Val = parseFloat(document.getElementById('f0-time-input')?.value);
  if (_f0Val > 0) fd.append('f0_time_ms', _f0Val.toString());
  if (document.getElementById('reduce_size').checked) fd.append('checkbox_reduce_file_size', 'checked');

  // Pre-flight size check — avoid a silent connection-reset from the server
  // when MAX_CONTENT_LENGTH is exceeded (browser sees NetworkError, not 413).
  const MAX_UPLOAD_BYTES = 90 * 1024 * 1024; // 90 MB safety margin under server's 100 MB limit
  const totalBytes = [...files].reduce((s, f) => s + f.size, 0);

  const errDiv = document.getElementById('upload-error');
  errDiv.style.display = 'none';

  if (totalBytes > MAX_UPLOAD_BYTES) {
    const totalMB = (totalBytes / 1024 / 1024).toFixed(1);
    errDiv.innerHTML =
      `<strong>Upload too large (${totalMB} MB total)</strong> — the server limit is ~90 MB per batch.<br>` +
      `Please split the ${files.length} files into smaller batches and upload them separately.`;
    errDiv.style.display = '';
    return;
  }

  setLoading(true);

  const fileNames = [...files].map(f => f.name).join(', ');

  try {
    const resp = await fetch('/api/ojip_process', { method: 'POST', body: fd });

    if (resp.status === 413) {
      errDiv.innerHTML =
        `<strong>Upload too large (HTTP 413)</strong> — the server rejected the request because the total file size is too large.<br>` +
        `Try uploading fewer files at once, or ask your server administrator to increase the upload size limit.`;
      errDiv.style.display = '';
      return;
    }

    const rawText = await resp.text();

    let data;
    try {
      data = JSON.parse(rawText);
    } catch (_) {
      // Server returned non-JSON — show first 600 chars of the response for debugging
      const preview = rawText.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 600);
      errDiv.innerHTML =
        `<strong>Server error</strong> (HTTP ${resp.status}) while processing:<br>` +
        `<em>${fileNames}</em><br><br>` +
        `<details><summary>Server response (click to expand)</summary>` +
        `<pre style="font-size:0.78em;white-space:pre-wrap;max-height:200px;overflow:auto">${preview}</pre></details>`;
      errDiv.style.display = '';
      return;
    }

    if (data.status === 'error') {
      errDiv.innerHTML =
        `<strong>Processing error</strong> for files: <em>${fileNames}</em><br>${data.message}`;
      errDiv.style.display = '';
      return;
    }

    ojipData = data;
    // Preserve original (unscaled) time axis for F0 timing override
    ojipData._time_raw_ms_orig = data.time_raw_ms.slice();
    groups   = {};
    // Sync FJ/FI timing mode with the sidebar selection used for this upload
    fjfiMode = _wantDerivTiming() ? 'auto' : 'default';
    _syncAllFjDropdowns(document.getElementById('fj-detect-mode')?.value || 'fixed');
    _syncAllFiDropdowns(document.getElementById('fi-detect-mode')?.value || 'fixed');
    _syncDiagFixedTimeFromSidebar();
    _updateFjFiBadges();
    // Sync annotation instrument select with the OJIP fluorometer selection so
    // the field is pre-filled when the user switches to the Annotation tab.
    if (data.fluorometer) {
      const annSel = document.getElementById('fluor-instrument');
      if (annSel) {
        annSel.value = data.fluorometer;
        if (typeof ANN !== 'undefined') ANN.onInstrumentChange(data.fluorometer);
      }
    }
    recalcAllParams();
    document.getElementById('results-section').style.display = '';
    // The batch flag panel (fit/conf banners + cutoffs) is multi-curve only.
    const flagPanel = document.getElementById('mc-flag-panel');
    if (flagPanel) flagPanel.style.display = 'none';
    renderResults();
    document.getElementById('results-section').scrollIntoView({ behavior: 'smooth' });
  } catch (err) {
    const sizeMB = (totalBytes / 1024 / 1024).toFixed(1);
    const sizeHint = totalBytes > 50 * 1024 * 1024
      ? `<br><small>Total upload size was ${sizeMB} MB — if this is close to the server limit, try splitting into smaller batches.</small>`
      : '';
    errDiv.innerHTML =
      `<strong>Network error</strong> while uploading: <em>${fileNames}</em><br>${err.message}${sizeHint}`;
    errDiv.style.display = '';
  } finally {
    setLoading(false);
  }
}

function setLoading(on) {
  const btn = document.getElementById('analyze-btn');
  const sp  = document.getElementById('analyze-spinner');
  btn.disabled = on;
  sp.style.display = on ? '' : 'none';
}

// ── multi-curve: show/hide placeholders in detail tabs ────────────────────
function mcShowPlaceholders(show) {
  document.querySelectorAll('.mc-tab-placeholder').forEach(el => {
    el.style.display = show ? '' : 'none';
    // Hide or show the real tab content (all siblings after the placeholder)
    let sib = el.nextElementSibling;
    while (sib) {
      sib.style.display = show ? 'none' : '';
      sib = sib.nextElementSibling;
    }
  });
}

// ── multi-curve: load all curves into standard analysis tabs ──────────────
async function mcLoadAllCurves() {
  if (!mcDataset || !paramMatrix) return;

  const validCount = paramMatrix.filter(r => r && !r.error).length;

  // Warn for large datasets
  if (validCount > 200) {
    if (!confirm(
      `You are about to load full curve data for ${validCount} curves.\n` +
      `This may use significant browser memory.\n\nContinue?`
    )) return;
  }

  const btn = document.getElementById('mc-load-curves-btn');
  const spinner = document.getElementById('mc-load-curves-spinner');
  if (btn) { btn.disabled = true; }
  if (spinner) spinner.style.display = '';

  try {
    const result = await MC.runCurvesPass(mcDataset, _lastSelected, _lastJipOpts);
    if (!result) {
      if (btn) { btn.disabled = false; }
      if (spinner) spinner.style.display = 'none';
      return;
    }

    const assembled = MC.assembleOjipData(_lastJipOpts);
    if (!assembled || !assembled.files.length) {
      alert('No curves could be loaded. Check the console for details.');
      if (btn) { btn.disabled = false; }
      if (spinner) spinner.style.display = 'none';
      return;
    }

    // Set global ojipData — identical structure to single-file upload
    ojipData = assembled;
    ojipData._time_raw_ms_orig = assembled.time_raw_ms.slice();
    groups = {};

    // Build paramData from key_values (same as single-file flow)
    recalcAllParams();

    mcCurvesLoaded = true;

    // Unhide tab content, render all tabs
    mcShowPlaceholders(false);
    renderResults();

    // Update button to show loaded state
    if (btn) {
      btn.innerHTML = '<i class="fa fa-check mr-1"></i> All curves loaded (' + assembled.files.length + ')';
      btn.className = 'btn btn-success';
    }
    if (spinner) spinner.style.display = 'none';

    // Switch to Curves tab
    $('[href="#tab-curves"]').tab('show');

  } catch(e) {
    console.error('[mcLoadAllCurves] Error:', e);
    alert('Error loading curves: ' + e.message);
    if (btn) { btn.disabled = false; btn.innerHTML = '<i class="fa fa-line-chart mr-1"></i> Load All Curves into Analysis Tabs'; }
    if (spinner) spinner.style.display = 'none';
  }
}

// ── multi-curve: start batch analysis from selection modal ────────────────
async function mcStartAnalysis() {
  const selected = MC.getSelectedIndices();
  if (!selected.length) return;

  // Apply the Excel import options chosen in the modal (normalization column,
  // background/F0 mode, and curve naming) before building the batch. Curve
  // indices are preserved, so the current selection stays valid.
  if (mcDataset && mcDataset.fluorometer === 'OJIPImaging' && mcDataset._excel) {
    MC.resolveExcelDataset(
      mcDataset,
      document.getElementById('excel-norm-col')?.value,
      document.getElementById('excel-bg-mode')?.value);
  }

  // Close the selection modal
  $('#mc-selection-modal').modal('hide');

  // Show results section and configure for multi-curve mode
  document.getElementById('results-section').style.display = '';

  // Show placeholders in detail tabs (Curves, Params, Diag, etc.)
  mcShowPlaceholders(true);

  // Update summary bar
  document.getElementById('results-summary').textContent =
    `Multi-curve analysis — ${selected.length} curves selected from ${mcDataset.filename}`;

  // Show time-series tab, switch to it
  const tsLi = document.getElementById('tab-timeseries-li');
  if (tsLi) tsLi.style.display = '';
  $('[href="#tab-timeseries"]').tab('show');

  // Hide single-file download bar (not applicable for multi-curve)
  const xlsxLink = document.getElementById('xlsx-download-link');
  if (xlsxLink) xlsxLink.style.display = 'none';

  // Show multi-curve export buttons (CSV, XLSX, ZIP) in the bottom download bar
  for (const id of ['mc-csv-btn', 'mc-xlsx-btn', 'mc-batch-export-btn']) {
    const el = document.getElementById(id);
    if (el) el.style.display = '';
  }

  // Reset caches
  mcDetailCache = {};
  paramMatrix = null;

  // JIP options from the form
  const jipOpts = {
    FJ_time:   parseFloat(document.getElementById('FJ_time').value) || 2.0,
    FI_time:   parseFloat(document.getElementById('FI_time').value) || 30.0,
    kr:        parseInt(document.getElementById('kr_input').value) || 10,
    fitMethod:  (document.getElementById('fit-method-sel')?.value || 'logspline'),
    trimFirst:  parseInt(document.getElementById('trim-first-input')?.value) || 0,
    trimLast:   parseInt(document.getElementById('trim-last-input')?.value)  || 0,
    bgMode:     document.getElementById('bg-mode-sel')?.value || 'auto',
    bgN:        parseInt(document.getElementById('bg-n-input')?.value) || 1,
    f0Source:   document.getElementById('f0-source-sel')?.value || 'instrument',
    knotPlacement: document.getElementById('knot-placement-sel')?.value || 'hybrid',
    ojDensify:     false,
    ojModel:       'exponential',
    ojModelParams: null,
    f0TimMs:       null,
    useDerivTiming: _wantDerivTiming(),
    valueReadout: _valueReadout(),
    allowMissing: _allowMissing(),
    fjDetectMode: document.getElementById('fj-detect-mode')?.value || 'fixed',
    fiDetectMode: document.getElementById('fi-detect-mode')?.value || 'fixed',
    fjFallbackMs: parseFloat(document.getElementById('fj-fallback-time')?.value) || 2.0,
    fiFallbackMs: parseFloat(document.getElementById('fi-fallback-time')?.value) || 30.0,
    fjLogdec:     parseFloat(document.getElementById('fj-logdec')?.value) || 0.3,
    fiLogdec:     parseFloat(document.getElementById('fi-logdec')?.value) || 0.3,
    fpExpectedMs: parseFloat(document.getElementById('fp-expected')?.value) || 316.0,
    fpLogdec:     parseFloat(document.getElementById('fp-logdec')?.value) || 0.5,
    fqExpectedMs: parseFloat(document.getElementById('fq-expected')?.value) || 1500.0,
    fqLogdec:     parseFloat(document.getElementById('fq-logdec')?.value) || 0.3,
    sPointMode:   document.getElementById('s-point-mode')?.value || 'd2_min',
    pPointMode:   document.getElementById('p-point-mode')?.value || 'd2_min',
  };
  _lastSelected = selected.slice();
  _lastJipOpts  = Object.assign({}, jipOpts);

  // Scroll to results
  document.getElementById('results-section').scrollIntoView({ behavior: 'smooth' });

  // Run the batch params pass
  const result = await MC.runParamsPass(mcDataset, selected, jipOpts);

  if (result) {
    // Show/hide grouping controls and chart options for Excel OJIPImaging data
    const isOJIPImg = mcDataset.fluorometer === 'OJIPImaging';
    const groupCtrl = document.getElementById('mc-group-controls');
    if (groupCtrl) groupCtrl.style.display = isOJIPImg ? '' : 'none';
    const chartOpts = document.getElementById('mc-chart-opts');
    if (chartOpts) chartOpts.style.display = isOJIPImg ? '' : 'none';
    // Hide timestamp checkbox for OJIPImaging (X-axis is controlled by dropdown instead)
    const tsCheckWrap = document.getElementById('mc-ts-checkbox-wrap');
    if (tsCheckWrap) tsCheckWrap.style.display = isOJIPImg ? 'none' : '';
    // Hide summary table on new analysis
    const summaryWrap = document.getElementById('mc-summary-table-wrap');
    if (summaryWrap) summaryWrap.style.display = 'none';
    // Show/hide grouped panels card, compare card, and reference FM card
    const panelsCard  = document.getElementById('mc-grouped-panels-card');
    const compareCard = document.getElementById('mc-compare-card');
    const refFMCard   = document.getElementById('mc-ref-fm-card');
    if (panelsCard)  panelsCard.style.display  = isOJIPImg ? '' : 'none';
    if (compareCard) compareCard.style.display = isOJIPImg ? '' : 'none';
    if (refFMCard)   refFMCard.style.display   = isOJIPImg ? '' : 'none';
    if (isOJIPImg) { MC.initRefFMCard(); MC.refFMUpdateUI(); }

    // Show OJIP Curves normalization dropdown
    const aggNormEl = document.getElementById('mc-agg-norm');
    if (aggNormEl) aggNormEl.style.display = '';

    // Render time-series overview
    MC.renderTimeSeries();
    MC.renderAggregateCurves();
    // renderGroupedPanels also calls renderComparison at its tail
    if (isOJIPImg) MC.renderGroupedPanels();

    // Update summary with completion info
    const errors = result.filter(r => r && r.error).length;
    const ok = result.filter(r => r && !r.error).length;
    document.getElementById('results-summary').textContent =
      `Multi-curve analysis complete — ${ok} curve${ok !== 1 ? 's' : ''} analyzed` +
      (errors ? `, ${errors} error${errors !== 1 ? 's' : ''}` : '') +
      ` — ${mcDataset.filename}`;

    // Batch quality banners (fit + timing confidence)
    _updateBatchQualityAlerts(result);

    // Sync badge with the detection modes used for this analysis
    fjfiMode = jipOpts.useDerivTiming ? 'auto' : 'default';
    _syncAllFjDropdowns(document.getElementById('fj-detect-mode')?.value || 'fixed');
    _syncAllFiDropdowns(document.getElementById('fi-detect-mode')?.value || 'fixed');
    _updateFjFiBadges();

    // Show "Load All Curves" button and reset curves-loaded state
    mcCurvesLoaded = false;
    mcCurvesData = null;
    const loadWrap = document.getElementById('mc-load-curves-wrap');
    const loadBtn  = document.getElementById('mc-load-curves-btn');
    if (loadWrap) loadWrap.style.display = '';
    if (loadBtn) {
      loadBtn.disabled = false;
      loadBtn.className = 'btn btn-primary';
      loadBtn.innerHTML = '<i class="fa fa-line-chart mr-1"></i> Load All Curves into Analysis Tabs' +
        ' <span id="mc-load-curves-spinner" class="spinner-border spinner-border-sm ml-1" style="display:none" role="status"></span>';
    }
  }
}

// ── render all results ────────────────────────────────────────────────────
function renderResults() {
  const n = ojipData.files.length;
  document.getElementById('results-summary').textContent =
    `${n} file${n > 1 ? 's' : ''} processed — ${ojipData.fluorometer} — FJ ${ojipData.fj_time_ms} ms / FI ${ojipData.fi_time_ms} ms`;

  // Single xlsx — all data, charts, and methods
  // Hide in multi-curve mode (batch zip already contains full params_summary.xlsx)
  const link = document.getElementById('xlsx-download-link');
  link.href = '#';
  link.onclick = e => { e.preventDefault(); downloadXlsxWithCharts(); };
  link.style.display = (mcDataset && mcIsActive) ? 'none' : '';

  // Update FJ/FI badge — the detection mode was already synced in the
  // upload success handler (fjfiMode + dropdown sync).  Do NOT reset the
  // dropdowns to 'fixed' here: that would override the user's detection mode
  // selection and disable the logdec/fallback controls.
  if (!(mcDataset && mcIsActive)) {
    _updateFjFiBadges();
  }

  renderCurvesChart('raw');
  buildFJTable();
  buildGroupAssignTable();

  // Sync kr slider to current kr
  document.getElementById('kr-slider').value = ojipData.kr;
  document.getElementById('kr-display').textContent = ojipData.kr;
  document.getElementById('kr_input').value = ojipData.kr;

  // Pre-render params and diag charts right now, while temporarily forcing
  // their hidden panes to display:block so Chart.js measures real dimensions.
  _withPaneVisible('tab-params', () => {
    renderParamsChart('yields');
    renderParamsTable('yields');
  });
  _withPaneVisible('tab-diag', () => {
    renderDiagnostics();
  });

  // Groups tab is still lazy — its content depends on user group assignments.
  markTabsDirty('tab-groups');
}

// ── helper: set active button in a group ─────────────────────────────────
function setActiveBtn(groupId, activeBtn) {
  document.querySelectorAll(`#${groupId} .btn`).forEach(b => {
    b.classList.replace('btn-primary', 'btn-outline-primary');
  });
  activeBtn.classList.replace('btn-outline-primary', 'btn-primary');
}

// ── curves chart ──────────────────────────────────────────────────────────
function renderCurvesChart(norm) {
  const files = ojipData.files;
  const t     = ojipData.time_raw_ms;
  const n     = files.length;

  const datasets = files.map((fname, i) => {
    const arr = ojipData.curves[fname][norm];
    const data = arr.map((y, j) => ({ x: t[j], y }));
    return {
      label: fname, data,
      borderColor: sampleColor(i, n),
      backgroundColor: 'transparent',
      borderWidth: 1.5,
      pointRadius: 0,
      showLine: true,
    };
  });

  // FJ markers (▲ triangles) — one point per file, colour-matched to its curve
  // Use the user/editable timing (FJ_time_user_ms) so that manual edits and
  // the "Reset FJ/FI" button are immediately reflected on the chart.
  const fjData = [], fjBg = [], fjBd = [];
  files.forEach((fname, i) => {
    const kv  = ojipData.key_values[fname];
    const fjT = kv.FJ_time_user_ms;
    if (fjT != null) {
      fjData.push({ x: fjT, y: interpAt(t, ojipData.curves[fname][norm], fjT) });
      fjBg.push(sampleColor(i, n)); fjBd.push(sampleColor(i, n));
    }
  });
  if (fjData.length) {
    datasets.push({
      label: 'FJ', showLine: false, data: fjData,
      pointRadius: 6, pointStyle: 'triangle',
      pointBackgroundColor: fjBg, pointBorderColor: fjBd,
      borderColor: 'transparent', backgroundColor: 'transparent',
    });
  }

  // FI markers (◆ diamonds) — same logic
  const fiData = [], fiBg = [], fiBd = [];
  files.forEach((fname, i) => {
    const kv  = ojipData.key_values[fname];
    const fiT = kv.FI_time_user_ms;
    if (fiT != null) {
      fiData.push({ x: fiT, y: interpAt(t, ojipData.curves[fname][norm], fiT) });
      fiBg.push(sampleColor(i, n)); fiBd.push(sampleColor(i, n));
    }
  });
  if (fiData.length) {
    datasets.push({
      label: 'FI', showLine: false, data: fiData,
      pointRadius: 6, pointStyle: 'rectRot',
      pointBackgroundColor: fiBg, pointBorderColor: fiBd,
      borderColor: 'transparent', backgroundColor: 'transparent',
    });
  }

  // FJ detected markers (hollow ▲) — shown only when detected ≠ used timing
  // Suppressed when detect_status is 'fallback' (auto-detection was rejected)
  const fjDetData = [], fjDetBg = [], fjDetBd = [];
  files.forEach((fname, i) => {
    const kv  = ojipData.key_values[fname];
    const fjUsed = kv.FJ_time_user_ms;
    const fjDet  = _fjAutoTime(kv);
    if (fjDet != null && fjUsed != null && Math.abs(fjDet - fjUsed) > 0.01
        && kv.FJ_detect_status !== 'fallback') {
      fjDetData.push({ x: fjDet, y: interpAt(t, ojipData.curves[fname][norm], fjDet) });
      fjDetBg.push('transparent'); fjDetBd.push(sampleColor(i, n));
    }
  });
  if (fjDetData.length) {
    datasets.push({
      label: 'FJ det.', showLine: false, data: fjDetData,
      pointRadius: 7, pointStyle: 'triangle',
      pointBackgroundColor: fjDetBg, pointBorderColor: fjDetBd,
      pointBorderWidth: 2,
      borderColor: 'transparent', backgroundColor: 'transparent',
    });
  }

  // FI detected markers (hollow ◆) — shown only when detected ≠ used timing
  // Suppressed when detect_status is 'fallback' (auto-detection was rejected)
  const fiDetData = [], fiDetBg = [], fiDetBd = [];
  files.forEach((fname, i) => {
    const kv  = ojipData.key_values[fname];
    const fiUsed = kv.FI_time_user_ms;
    const fiDet  = _fiAutoTime(kv);
    if (fiDet != null && fiUsed != null && Math.abs(fiDet - fiUsed) > 0.01
        && kv.FI_detect_status !== 'fallback') {
      fiDetData.push({ x: fiDet, y: interpAt(t, ojipData.curves[fname][norm], fiDet) });
      fiDetBg.push('transparent'); fiDetBd.push(sampleColor(i, n));
    }
  });
  if (fiDetData.length) {
    datasets.push({
      label: 'FI det.', showLine: false, data: fiDetData,
      pointRadius: 7, pointStyle: 'rectRot',
      pointBackgroundColor: fiDetBg, pointBorderColor: fiDetBd,
      pointBorderWidth: 2,
      borderColor: 'transparent', backgroundColor: 'transparent',
    });
  }

  // FP markers (■ squares) — only for files where FP timing is available
  const fpData = [], fpBg = [], fpBd = [];
  files.forEach((fname, i) => {
    const fpT = ojipData.key_values[fname].FP_time_user_ms ?? ojipData.key_values[fname].FP_time_deriv_ms;
    if (fpT != null) {
      fpData.push({ x: fpT, y: interpAt(t, ojipData.curves[fname][norm], fpT) });
      fpBg.push(sampleColor(i, n)); fpBd.push(sampleColor(i, n));
    }
  });
  if (fpData.length) {
    datasets.push({
      label: 'FP', showLine: false, data: fpData,
      pointRadius: 6, pointStyle: 'rect',
      pointBackgroundColor: fpBg, pointBorderColor: fpBd,
      borderColor: 'transparent', backgroundColor: 'transparent',
    });
  }

  // Q markers (● circle, red) — only when Q was detected
  const fqData = [], fqBg = [], fqBd = [];
  files.forEach((fname, i) => {
    const fqT = ojipData.key_values[fname].FQ_time_ms;
    const fqRef = ojipData.key_values[fname].FQ_ref;
    if (fqT != null && fqRef) {
      fqData.push({ x: fqT, y: interpAt(t, ojipData.curves[fname][norm], fqT) });
      fqBg.push(sampleColor(i, n)); fqBd.push(sampleColor(i, n));
    }
  });
  if (fqData.length) {
    datasets.push({
      label: 'FQ', showLine: false, data: fqData,
      pointRadius: 6, pointStyle: 'circle',
      pointBackgroundColor: fqBg, pointBorderColor: fqBd,
      borderColor: 'transparent', backgroundColor: 'transparent',
    });
  }

  // Early S markers (★ star, teal) — always shown
  const esData = [], esBg = [], esBd = [];
  files.forEach((fname, i) => {
    const esT = ojipData.key_values[fname].F_earlyS_time_ms;
    if (esT != null) {
      esData.push({ x: esT, y: interpAt(t, ojipData.curves[fname][norm], esT) });
      esBg.push('#17becf'); esBd.push('#17becf');
    }
  });
  if (esData.length) {
    datasets.push({
      label: 'eS', showLine: false, data: esData,
      pointRadius: 7, pointStyle: 'star',
      pointBackgroundColor: esBg, pointBorderColor: esBd,
      borderColor: 'transparent', backgroundColor: 'transparent',
    });
  }

  const yLabel = norm === 'raw' ? 'Fluorescence' :
                 norm === 'double_norm' ? 'Normalised fluorescence (r.u.)' :
                 'Fluorescence (shifted)';

  const opts = logScatterOpts('Time (ms)', yLabel);
  opts.onClick = (e, elements) => {
    if (!elements.length) return;
    const dsIdx = elements[0].datasetIndex;
    if (dsIdx >= n) return;                    // FJ / FI / FP / Q / eS marker row — ignore
    const fname = ojipData.files[dsIdx];
    if (fname && confirm(`Remove "${fname}" from analysis?`)) removeFile(fname);
  };
  opts.onHover = (e, elements) => {
    const hit = elements.length > 0 && elements[0].datasetIndex < n;
    e.native.target.style.cursor = hit ? 'pointer' : 'default';
  };

  opts.plugins.legend.display = false;
  makeChart('curves-chart', { type: 'scatter', data: { datasets }, options: opts });
  buildScrollLegend('curves-chart', ds => ds.label && ds.label !== '' &&
    !['FJ','FI','FP','FQ','eS','FJ det.','FI det.'].includes(ds.label));
}

// ── remove one file from all analysis data ────────────────────────────────
function removeFile(fname) {
  const idx = ojipData.files.indexOf(fname);
  if (idx === -1) return;
  ojipData.files.splice(idx, 1);
  delete ojipData.curves[fname];
  delete ojipData.key_values[fname];
  delete paramData[fname];
  delete groups[fname];

  const n = ojipData.files.length;
  document.getElementById('results-summary').textContent =
    `${n} file${n !== 1 ? 's' : ''} processed — ${ojipData.fluorometer} — FJ ${ojipData.fj_time_ms} ms / FI ${ojipData.fi_time_ms} ms`;

  if (!n) { document.getElementById('results-section').style.display = 'none'; return; }

  const norm   = document.querySelector('#norm-btns .btn-primary')?.dataset?.norm   || 'raw';
  const pgroup = document.querySelector('#param-group-btns .btn-primary')?.dataset?.pgroup || 'yields';
  const tab    = activeTabId();
  renderCurvesChart(norm);
  buildFJTable();
  buildGroupAssignTable();
  for (const [f, g] of Object.entries(groups)) updateGroupBadge(f, g);
  refreshGroupSummary();
  if (tab === 'tab-params') { renderParamsChart(pgroup); renderParamsTable(pgroup); }
  else markTabsDirty('tab-params');
  checkGroupsReady();
  if (tab === 'tab-diag') renderDiagnostics();
  else markTabsDirty('tab-diag');
}

// ── FJ/FI editable table ──────────────────────────────────────────────────
function buildFJTable() {
  const tbody = document.getElementById('fjtable-body');
  tbody.innerHTML = '';
  ojipData.files.forEach(fname => {
    const kv = ojipData.key_values[fname];
    const p  = paramData[fname];
    const tr = document.createElement('tr');
    tr.dataset.fname = fname;
    tr.innerHTML = `
      <td>${fname}</td>
      <td><input type="number" class="form-control form-control-sm fj-edit" data-fname="${fname}"
           value="${kv.FJ_time_user_ms.toFixed(2)}" step="0.1" min="0.01" max="50"
           style="width:80px"></td>
      <td><input type="number" class="form-control form-control-sm fi-edit" data-fname="${fname}"
           value="${kv.FI_time_user_ms.toFixed(2)}" step="0.1" min="1" max="500"
           style="width:80px"></td>
      <td class="fj-auto">${fmt(_fjAutoTime(kv))}</td>
      <td class="fi-auto">${fmt(_fiAutoTime(kv))}</td>
      <td class="fp-auto">${fmt(kv.FP_time_user_ms ?? kv.FP_time_deriv_ms)}</td>
      <td>${fmt(kv.F0)}</td>
      <td>${fmt(kv.FM)}</td>
      <td>${fmt(kv.FK)}</td>
      <td class="fvfm-cell">${fmt(p.FVFM)}</td>`;
    tbody.appendChild(tr);
  });

}

// FJ/FI live-update — delegated on the persistent #fjtable element (set up once in DOMContentLoaded)
function _onFJTableChange(e) {
  const inp = e.target;
  if (!inp.matches('.fj-edit, .fi-edit')) return;
  const fname = inp.dataset.fname;
  const tr    = inp.closest('tr');
  const fjMs  = parseFloat(tr.querySelector('.fj-edit').value);
  const fiMs  = parseFloat(tr.querySelector('.fi-edit').value);
  if (isNaN(fjMs) || isNaN(fiMs) || fjMs >= fiMs) return;
  const newKv = recalcKeyValues(fname, fjMs, fiMs);
  ojipData.key_values[fname] = newKv;
  paramData[fname] = calcJIP(newKv);
  tr.querySelector('.fvfm-cell').textContent = fmt(paramData[fname].FVFM);
  // Update FJ/FI auto-detection and FP display cells
  const fjAutoCell = tr.querySelector('.fj-auto');
  const fiAutoCell = tr.querySelector('.fi-auto');
  const fpAutoCell = tr.querySelector('.fp-auto');
  if (fjAutoCell) fjAutoCell.textContent = fmt(_fjAutoTime(newKv));
  if (fiAutoCell) fiAutoCell.textContent = fmt(_fiAutoTime(newKv));
  if (fpAutoCell) fpAutoCell.textContent = fmt(newKv.FP_time_user_ms ?? newKv.FP_time_deriv_ms);
  // Always update curves (FJ/FI marker positions changed)
  const norm = document.querySelector('#norm-btns .btn-primary')?.dataset?.norm || 'raw';
  renderCurvesChart(norm);
  // Update params only if that tab is currently visible
  const tab = activeTabId();
  const activeGroup = document.querySelector('#param-group-btns .btn-primary')?.dataset?.pgroup || 'yields';
  if (tab === 'tab-params') { renderParamsChart(activeGroup); renderParamsTable(activeGroup); }
  else markTabsDirty('tab-params');
  if (tab === 'tab-diag') renderDiagnostics();
  else markTabsDirty('tab-diag');
  if (hasGroups()) {
    if (tab === 'tab-groups') _renderAllOjipGroupCharts();
    else markTabsDirty('tab-groups');
  }
}

function fmt(v, d = 4) {
  if (v === true) return 'yes';
  if (v === false) return 'no';
  if (v === null || v === undefined) return 'n.d.';
  if (typeof v === 'string') return v;
  if (isNaN(v)) return 'n.d.';
  return Number(v).toFixed(d);
}

// ── parameters chart ──────────────────────────────────────────────────────
function renderParamsChart(group) {
  const params  = PARAM_GROUPS[group];
  const files   = ojipData.files;
  const labels  = params.map(p => PARAM_LABELS[p] || p);
  const datasets = files.map((fname, i) => ({
    label: fname,
    data:  params.map(p => { const v = paramData[fname][p]; return isFinite(v) ? v : null; }),
    backgroundColor: sampleColor(i, files.length, 0.7),
    borderColor:     sampleColor(i, files.length),
    borderWidth: 1,
  }));
  const opts = barOpts();
  opts.plugins.legend.display = false;
  makeChart('params-chart', { type: 'bar', data: { labels, datasets }, options: opts });
  buildScrollLegend('params-chart');
}

// ── parameters table ──────────────────────────────────────────────────────
function renderParamsTable(group) {
  const params  = PARAM_GROUPS[group];
  const files   = ojipData.files;
  const head    = document.getElementById('params-table-head');
  const body    = document.getElementById('params-table-body');
  head.innerHTML = `<th>Sample</th>` + params.map(p => `<th>${PARAM_LABELS[p] || p}</th>`).join('');
  body.innerHTML = files.map(fname => {
    const row = params.map(p => `<td>${fmt(paramData[fname][p])}</td>`).join('');
    return `<tr><td>${fname}</td>${row}</tr>`;
  }).join('');
}

function copyParamsTable() {
  const rows = [...document.querySelectorAll('#params-table tr')];
  const text = rows.map(r => [...r.querySelectorAll('th,td')].map(c => c.textContent.trim()).join('\t')).join('\n');
  navigator.clipboard.writeText(text).then(() => {
    const btn = document.getElementById('copy-params-btn');
    btn.textContent = 'Copied!'; setTimeout(() => btn.textContent = 'Copy table', 1500);
  });
}

// ── group assignment ──────────────────────────────────────────────────────
function buildGroupAssignTable() {
  const tbody = document.getElementById('group-assign-body');
  tbody.innerHTML = '';
  ojipData.files.forEach(fname => {
    const tr = document.createElement('tr');
    tr.dataset.fname = fname;
    tr.innerHTML = `
      <td><input type="checkbox" class="group-check" value="${fname}"></td>
      <td>${fname}</td>
      <td><span class="group-badge" id="gbadge-${esc(fname)}">—</span></td>
      <td><button class="btn btn-sm btn-link text-danger p-0 remove-group-btn" data-fname="${fname}">✕</button></td>`;
    tbody.appendChild(tr);
  });
}

// Group-assignment remove — delegated on persistent #group-assign-table (set up once in DOMContentLoaded)
function _onGroupAssignClick(e) {
  if (!e.target.classList.contains('remove-group-btn')) return;
  const fname = e.target.dataset.fname;
  delete groups[fname];
  updateGroupBadge(fname, null);
  refreshGroupSummary(); checkGroupsReady();
}

function esc(s) { return s.replace(/[^a-z0-9]/gi, '_'); }

function assignGroup() {
  const name = document.getElementById('group-name-input').value.trim();
  if (!name) { alert('Please enter a group name.'); return; }
  const checked = [...document.querySelectorAll('.group-check:checked')];
  if (!checked.length) { alert('Please select at least one sample.'); return; }
  checked.forEach(cb => { groups[cb.value] = name; updateGroupBadge(cb.value, name); cb.checked = false; });
  document.getElementById('select-all-check').checked = false;
  refreshGroupSummary(); checkGroupsReady();
}

function sortFiles(order) {
  ojipData.files.sort((a, b) => order === 'asc' ? a.localeCompare(b) : b.localeCompare(a));
  const norm   = document.querySelector('#norm-btns .btn-primary')?.dataset?.norm   || 'raw';
  const pgroup = document.querySelector('#param-group-btns .btn-primary')?.dataset?.pgroup || 'yields';
  const tab    = activeTabId();
  renderCurvesChart(norm);
  buildFJTable();
  buildGroupAssignTable();
  for (const [f, g] of Object.entries(groups)) updateGroupBadge(f, g);
  refreshGroupSummary();
  if (tab === 'tab-params') { renderParamsChart(pgroup); renderParamsTable(pgroup); }
  else markTabsDirty('tab-params');
  checkGroupsReady();
  if (tab === 'tab-diag') renderDiagnostics();
  else markTabsDirty('tab-diag');
}

function autoDetectGroups() {
  // Group by longest common prefix (up to first digit or underscore pattern)
  ojipData.files.forEach(fname => {
    const m = fname.match(/^([a-z_\- ]+)/i);
    const grp = m ? m[1].replace(/[_\- ]+$/, '') : fname;
    groups[fname] = grp; updateGroupBadge(fname, grp);
  });
  refreshGroupSummary(); checkGroupsReady();
}

function clearAllGroups() { groups = {}; ojipData.files.forEach(f => updateGroupBadge(f, null)); refreshGroupSummary(); document.getElementById('group-results').style.display = 'none'; }

function updateGroupBadge(fname, grpName) {
  const el = document.getElementById(`gbadge-${esc(fname)}`);
  if (!el) return;
  if (grpName) { el.className = 'badge badge-primary'; el.textContent = grpName; }
  else         { el.className = ''; el.textContent = '—'; }
}

function refreshGroupSummary() {
  const grpMap = {};
  for (const [f, g] of Object.entries(groups)) { (grpMap[g] = grpMap[g] || []).push(f); }
  const html = Object.entries(grpMap).map(([g, files]) =>
    `<span class="badge badge-light border mr-1"><strong>${g}</strong>: ${files.length} sample(s)</span>`
  ).join('');
  document.getElementById('groups-summary').innerHTML = html;
}

function hasGroups() { return new Set(Object.values(groups)).size >= 2; }

function checkGroupsReady() {
  refreshDvtControlOptions(hasGroups() && ojipData ? _exportGroupOrder(ojipData.files.map(f => groups[f])) : []);
  if (hasGroups()) {
    document.getElementById('group-results').style.display = '';
    if (activeTabId() === 'tab-groups') _renderAllOjipGroupCharts();
    else markTabsDirty('tab-groups');
  } else {
    document.getElementById('group-results').style.display = 'none';
    dirtyTabs.delete('tab-groups');
  }
}

// Sample SD (n−1), identical to Excel STDEV.S. Single source for every group/replicate
// SD in this tool (charts, tables, exports). n < 2 → 0 (no spread can be estimated).
function _sampleSD(vals, mu) {
  if (vals.length < 2) return 0;
  return Math.sqrt(vals.reduce((s, v) => s + (v - mu) ** 2, 0) / (vals.length - 1));
}

// ── group statistics ──────────────────────────────────────────────────────
function calcGroupStats() {
  const grpFiles = {};
  for (const [f, g] of Object.entries(groups)) (grpFiles[g] = grpFiles[g] || []).push(f);

  const stats = {};
  for (const [grp, files] of Object.entries(grpFiles)) {
    stats[grp] = { files, curves: {}, params: {} };

    // Mean + SD per normMode (raw time axis)
    for (const nm of ['raw', 'shifted_F0', 'shifted_FM', 'double_norm']) {
      const arrs = files.map(f => ojipData.curves[f][nm]);
      const len  = arrs[0].length;
      const means = [], sds = [];
      for (let j = 0; j < len; j++) {
        const vals = arrs.map(a => a[j]).filter(v => v != null && isFinite(v));
        const mu   = vals.reduce((s, v) => s + v, 0) / vals.length;
        const sd   = _sampleSD(vals, mu);
        means.push(mu); sds.push(sd);
      }
      stats[grp].curves[nm] = { means, sds };
    }

    // Mean + SD per parameter
    const allP = Object.keys(PARAM_GROUPS).flatMap(g => PARAM_GROUPS[g]);
    for (const p of allP) {
      const vals = files.map(f => paramData[f]?.[p]).filter(v => v != null && isFinite(v));
      if (!vals.length) continue;
      const mu = vals.reduce((s, v) => s + v, 0) / vals.length;
      const sd = _sampleSD(vals, mu);
      stats[grp].params[p] = { mean: mu, sd, n: vals.length };
    }
  }
  return stats;
}

// ── helper: force a collapsed element visible so Chart.js can measure it ──
function _withVisible(el, fn) {
  if (!el) { fn(); return; }
  const hidden = getComputedStyle(el).display === 'none';
  if (hidden) { el.style.display='block'; el.style.visibility='hidden'; void el.offsetWidth; }
  fn();
  if (hidden) { el.style.display=''; el.style.visibility=''; }
}

// ── group curve dataset builder ───────────────────────────────────────────
function _buildGrpCurveDatasets(norm, showIndiv) {
  const stats=calcGroupStats(), grps=Object.keys(stats), t=ojipData.time_raw_ms;
  const s=ojipPub, sdOp=(s.sdBandOpacity||18)/100;
  const ds=[];
  grps.forEach((grp,gi)=>{
    const {means,sds}=stats[grp].curves[norm];
    const c=_ojipPubColor(gi,grps.length), ca=_ojipPubColor(gi,grps.length,sdOp);
    ds.push({label:'',showLine:true,pointRadius:0,borderWidth:0,borderColor:'transparent',backgroundColor:ca,
             data:means.map((m,j)=>({x:t[j],y:m+sds[j]})),fill:'+1'});
    ds.push({label:'',showLine:true,pointRadius:0,borderWidth:0,borderColor:'transparent',backgroundColor:ca,
             data:means.map((m,j)=>({x:t[j],y:m-sds[j]})),fill:false});
    ds.push({label:grp,showLine:true,pointRadius:0,borderWidth:s.lineWidthMean||2.5,
             borderColor:c,backgroundColor:'transparent',data:means.map((m,j)=>({x:t[j],y:m})),fill:false});
    if (showIndiv) {
      const ci=_ojipPubColor(gi,grps.length,0.35);
      stats[grp].files.forEach(fname=>{
        ds.push({label:'',showLine:true,pointRadius:0,borderWidth:s.lineWidthIndiv||0.8,
                 borderColor:ci,backgroundColor:'transparent',
                 data:ojipData.curves[fname][norm].map((y,j)=>({x:t[j],y})),fill:false});
      });
    }
  });
  return ds;
}

function _makeGrpCurveChart(chartId, norm, showIndiv, pc) {
  const yLabel = pc?.yTitle || (norm==='double_norm' ? 'Normalised fluorescence (r.u.)' : 'Fluorescence');
  const opts   = logScatterOpts('Time (ms)', yLabel);
  _applyOjipPubToOpts(opts, false, pc);
  makeChart(chartId, { type:'scatter', data:{datasets:_buildGrpCurveDatasets(norm,showIndiv)},
    options:opts, plugins:[_ojipPubBgPlugin(),_ojipPubBorderPlugin()] });
}

function _makeGrpParamChart(chartId, pgroup, pc) {
  const stats=calcGroupStats(), grps=Object.keys(stats);
  const params=PARAM_GROUPS[pgroup], labels=params.map(p=>PARAM_LABELS[p]||p);
  const ds=grps.map((grp,gi)=>({
    label:grp,
    data:params.map(p=>{const st=stats[grp].params[p]; return st?{y:st.mean,yMin:st.mean-st.sd,yMax:st.mean+st.sd}:null;}),
    backgroundColor:_ojipPubColor(gi,grps.length,0.65), borderColor:_ojipPubColor(gi,grps.length), borderWidth:1,
    errorBarColor:_ojipPubColor(gi,grps.length), errorBarWhiskerColor:_ojipPubColor(gi,grps.length),
    errorBarLineWidth:2, errorBarWhiskerSize:8,
  }));
  const opts=barOpts();
  _applyOjipPubToOpts(opts, true, pc);
  makeChart(chartId, { type:'barWithErrorBars', data:{labels,datasets:ds},
    options:opts, plugins:[_ojipPubBgPlugin(),_ojipPubBorderPlugin()] });
}

function _checkIndiv(id) { return document.getElementById(id)?.checked !== false; }

function renderGrpCurvesRaw()    { _makeGrpCurveChart('grp-curves-raw-chart','raw',        _checkIndiv('show-indiv-raw-check'), ojipPub.perChart.raw); }
function renderGrpCurvesF0()     { _makeGrpCurveChart('grp-curves-f0-chart', 'shifted_F0', _checkIndiv('show-indiv-f0-check'),  ojipPub.perChart.shifted_F0); }
function renderGrpCurvesFM()     { _makeGrpCurveChart('grp-curves-fm-chart', 'shifted_FM', _checkIndiv('show-indiv-fm-check'),  ojipPub.perChart.shifted_FM); }
function renderGrpCurvesDN()     { _makeGrpCurveChart('grp-curves-dn-chart', 'double_norm',_checkIndiv('show-indiv-dn-check'),  ojipPub.perChart.double_norm); }
function renderGrpParamsYields() { _makeGrpParamChart('grp-params-yields-chart','yields',ojipPub.perChart.params_yields); }
function renderGrpParamsFluxes() { _makeGrpParamChart('grp-params-fluxes-chart','fluxes',ojipPub.perChart.params_fluxes); }
function renderGrpParamsAreas()  { _makeGrpParamChart('grp-params-areas-chart', 'areas', ojipPub.perChart.params_areas); }
function renderGrpParamsTech()   { _makeGrpParamChart('grp-params-tech-chart',  'tech',  ojipPub.perChart.params_tech); }

function _renderAllOjipGroupCharts() {
  _withVisible(document.getElementById('grp-raw-body'), renderGrpCurvesRaw);
  _withVisible(document.getElementById('grp-f0-body'),  renderGrpCurvesF0);
  _withVisible(document.getElementById('grp-fm-body'),  renderGrpCurvesFM);
  renderGrpCurvesDN();
  renderGrpParamsYields();
  renderGrpParamsFluxes();
  renderGrpParamsAreas();
  renderGrpParamsTech();
  _applyOjipPubAspectRatio();
}

// ── diagnostics ───────────────────────────────────────────────────────────

/**
 * Return { tMin, tMax } time range (ms) for diagnostic plot display,
 * derived from the plot-trim-first/last inputs applied to the raw time axis.
 */
function _diagPlotTrimRange() {
  const first = Math.max(0, parseInt(document.getElementById('plot-trim-first-input')?.value) || 0);
  const last  = Math.max(0, parseInt(document.getElementById('plot-trim-last-input')?.value)  || 0);
  if (!ojipData || !ojipData.time_raw_ms || ojipData.time_raw_ms.length === 0)
    return { tMin: -Infinity, tMax: Infinity };
  const tRaw = ojipData.time_raw_ms;
  const n = tRaw.length;
  const startIdx = Math.min(first, n - 1);
  const endIdx   = Math.max(startIdx, n - 1 - last);
  return { tMin: tRaw[startIdx] ?? -Infinity, tMax: tRaw[endIdx] ?? Infinity };
}

// Mirror the upload-panel Background/F0 controls into the results toolbar and
// keep the two copies in lock-step, so every reader that reads the upload-panel
// IDs still sees the current value regardless of which copy the user edited.
function _syncBgF0Controls() {
  const pairs = [['bg-mode-sel', 'mc-bg-mode-sel'],
                 ['bg-n-input', 'mc-bg-n-input'],
                 ['f0-source-sel', 'mc-f0-source-sel']];
  for (const [a, b] of pairs) {
    const ea = document.getElementById(a), eb = document.getElementById(b);
    if (!ea || !eb) continue;
    eb.value = ea.value;                       // toolbar reflects the panel
    if (!ea._bgSynced) { ea.addEventListener('change', () => { eb.value = ea.value; }); ea._bgSynced = true; }
    if (!eb._bgSynced) { eb.addEventListener('change', () => { ea.value = eb.value; }); eb._bgSynced = true; }
  }
}

/**
 * Append legend-only datasets for OJIP detection markers (FJ, FI, FP, FQ, Fes).
 * These are empty datasets that appear only in the scroll legend to identify
 * the per-curve marker symbols.
 */
function _appendDiagMarkerLegend(datasets) {
  if (!ojipData || !ojipData.files) return;
  let hasFJ = false, hasFI = false, hasFP = false, hasFQ = false, hasFes = false;
  for (const fname of ojipData.files) {
    const kv = ojipData.key_values[fname];
    if (!kv) continue;
    if ((kv.FJ_time_user_ms ?? _fjAutoTime(kv)) != null) hasFJ = true;
    if ((kv.FI_time_user_ms ?? _fiAutoTime(kv)) != null) hasFI = true;
    if ((kv.FP_time_user_ms ?? kv.FP_time_deriv_ms) != null) hasFP = true;
    if (kv.FQ_time_ms != null && kv.FQ_ref) hasFQ = true;
    if (kv.F_earlyS_time_ms != null) hasFes = true;
  }
  const entries = [];
  if (hasFJ)  entries.push({ label: '\u25B2 FJ',  color: '#ff7f0e' });
  if (hasFI)  entries.push({ label: '\u25C6 FI',  color: '#d62728' });
  if (hasFP)  entries.push({ label: '\u25A0 FP',  color: '#7f2baf' });
  if (hasFQ)  entries.push({ label: '\u25CF FQ',  color: '#17becf' });
  if (hasFes) entries.push({ label: '\u2605 Fes', color: '#2ca02c' });
  for (const e of entries) {
    datasets.push({
      label: e.label, showLine: false, data: [],
      pointRadius: 0, borderColor: e.color, backgroundColor: e.color,
    });
  }
}

function renderDiagnostics() {
  renderDiagRecon(); renderDiagD1(); renderDiagD2(); renderDiagD3();
  renderDiagResid(); renderMethodFit();
  _updateFitQualityBadge();
  // Show/hide method-specific param-group buttons
  const fm = document.getElementById('fit-method-sel')?.value || 'logspline';
  const decompBtn = document.getElementById('pgroup-decomp-btn');
  const gaussBtn  = document.getElementById('pgroup-gauss-btn');
  if (decompBtn) decompBtn.style.display = (fm === 'three_exp') ? '' : 'none';
  if (gaussBtn)  gaussBtn.style.display  = (fm === 'gaussian_d1') ? '' : 'none';
  // Show 'Refit all curves' button in multi-curve mode or when multiple individual files loaded
  const refitAllWrap = document.getElementById('refit-all-wrap');
  const showRefitAll = (mcDataset && mcIsActive) || (ojipData && ojipData.files && ojipData.files.length > 1);
  if (refitAllWrap) refitAllWrap.style.display = showRefitAll ? '' : 'none';
  const fjfiTimingWrap = document.getElementById('fjfi-timing-wrap');
  const hasData = ojipData && ojipData.files && ojipData.files.length > 0;
  if (fjfiTimingWrap) fjfiTimingWrap.style.display = hasData ? 'flex' : 'none';
  // Mirror the Background/F0 control next to it — AquaPen/FluorPen batches only
  const bgF0Wrap = document.getElementById('mc-bg-f0-wrap');
  if (bgF0Wrap) {
    const showBg = mcDataset && mcIsActive && mcDataset.fluorometer === 'Aquapen';
    bgF0Wrap.style.display = showBg ? '' : 'none';
    if (showBg) _syncBgF0Controls();
  }
  // OJIP-Imaging Excel background/F0 mirror — reflect the currently-applied mode;
  // changing it + Refit all curves re-resolves the batch (see mcRefitBatch).
  const exBgWrap = document.getElementById('mc-excel-bg-f0-wrap');
  if (exBgWrap) {
    const showEx = mcDataset && mcIsActive
      && mcDataset.fluorometer === 'OJIPImaging' && mcDataset._excel;
    exBgWrap.style.display = showEx ? '' : 'none';
    const exSel = document.getElementById('mc-excel-bg-mode');
    if (showEx && exSel) exSel.value = mcDataset.excelMeta?.bgMode || 'strip';
  }
}

// ── Shared helpers for diagnostic derivative / reconstruction plots ──────
// Per-curve: add solid phase markers (FJ/FI/FP/FQ/eS) and hollow detection
// markers where auto-detected timing differs from the used timing.
function _addDiagPhaseMarkers(kv, dataArr, timeArr, tMin, tMax, color,
    datasets, fjDetPts, fjDetBg, fjDetBd, fiDetPts, fiDetBg, fiDetBd) {
  const pts = [], r = [], st = [], bg = [], bd = [];
  const addMk = (tv, style) => {
    if (tv == null || tv < tMin || tv > tMax) return;
    pts.push({ x: tv, y: interpAt(timeArr, dataArr, tv) });
    r.push(6); st.push(style); bg.push(color); bd.push(color);
  };
  addMk(kv.FJ_time_user_ms ?? _fjAutoTime(kv), 'triangle');
  addMk(kv.FI_time_user_ms ?? _fiAutoTime(kv), 'rectRot');
  if ((kv.FP_time_user_ms ?? kv.FP_time_deriv_ms) != null)
    addMk(kv.FP_time_user_ms ?? kv.FP_time_deriv_ms, 'rect');
  if (kv.FQ_time_ms != null && kv.FQ_ref) addMk(kv.FQ_time_ms, 'circle');
  if (kv.F_earlyS_time_ms != null) addMk(kv.F_earlyS_time_ms, 'star');
  if (pts.length > 0) {
    datasets.push({ label: '', showLine: false, data: pts,
      pointRadius: r, pointStyle: st,
      pointBackgroundColor: bg, pointBorderColor: bd,
      borderColor: 'transparent', backgroundColor: 'transparent' });
  }
  // Hollow markers for detected FJ/FI when they differ from used timing
  // (suppressed when detect_status is 'fallback' = rejected auto-detection)
  const fjU = kv.FJ_time_user_ms, fjD = _fjAutoTime(kv);
  if (fjD != null && fjU != null && Math.abs(fjD - fjU) > 0.01
      && fjD >= tMin && fjD <= tMax
      && kv.FJ_detect_status !== 'fallback') {
    fjDetPts.push({ x: fjD, y: interpAt(timeArr, dataArr, fjD) });
    fjDetBg.push('transparent'); fjDetBd.push(color);
  }
  const fiU = kv.FI_time_user_ms, fiD = _fiAutoTime(kv);
  if (fiD != null && fiU != null && Math.abs(fiD - fiU) > 0.01
      && fiD >= tMin && fiD <= tMax
      && kv.FI_detect_status !== 'fallback') {
    fiDetPts.push({ x: fiD, y: interpAt(timeArr, dataArr, fiD) });
    fiDetBg.push('transparent'); fiDetBd.push(color);
  }
}

// Append hollow-marker datasets for FJ/FI detection overlay after the per-curve loop.
function _pushDetectionMarkerDatasets(datasets, fjDetPts, fjDetBg, fjDetBd, fiDetPts, fiDetBg, fiDetBd) {
  if (fjDetPts.length) {
    datasets.push({ label: 'FJ det.', showLine: false, data: fjDetPts,
      pointRadius: 7, pointStyle: 'triangle',
      pointBackgroundColor: fjDetBg, pointBorderColor: fjDetBd,
      pointBorderWidth: 2,
      borderColor: 'transparent', backgroundColor: 'transparent' });
  }
  if (fiDetPts.length) {
    datasets.push({ label: 'FI det.', showLine: false, data: fiDetPts,
      pointRadius: 7, pointStyle: 'rectRot',
      pointBackgroundColor: fiDetBg, pointBorderColor: fiDetBd,
      pointBorderWidth: 2,
      borderColor: 'transparent', backgroundColor: 'transparent' });
  }
}

function renderDiagRecon() {
  const { tMin, tMax } = _diagPlotTrimRange();
  const files = ojipData.files;
  const tRaw  = ojipData.time_raw_ms;
  const tLog  = ojipData.time_log_ms;
  const n     = files.length;
  const datasets = [];
  const fjDetPts = [], fjDetBg = [], fjDetBd = [];
  const fiDetPts = [], fiDetBg = [], fiDetBd = [];
  files.forEach((fname, i) => {
    const c  = sampleColor(i, n);
    const kv = ojipData.key_values[fname];
    const reconArr = ojipData.curves[fname].reconstructed;
    const dnData = ojipData.curves[fname].double_norm
        .map((y, j) => ({ x: tRaw[j], y }))
        .filter(pt => pt.x >= tMin && pt.x <= tMax);
    datasets.push({ label: fname, showLine: true, pointRadius: 0, borderWidth: 1.2,
      borderColor: c, backgroundColor: 'transparent', data: dnData });
    datasets.push({ label: '', showLine: true, pointRadius: 0, borderWidth: 1.2,
      borderColor: c, borderDash: [4, 3], backgroundColor: 'transparent',
      data: reconArr
        .map((y, j) => ({ x: tLog[j], y }))
        .filter(pt => pt.x >= tMin && pt.x <= tMax) });
    _addDiagPhaseMarkers(kv, reconArr, tLog, tMin, tMax, c, datasets,
      fjDetPts, fjDetBg, fjDetBd, fiDetPts, fiDetBg, fiDetBd);
  });
  _pushDetectionMarkerDatasets(datasets, fjDetPts, fjDetBg, fjDetBd, fiDetPts, fiDetBg, fiDetBd);
  _appendDiagMarkerLegend(datasets);
  const reconOpts = logScatterOpts('Time (ms)', 'Double normalised');
  reconOpts.plugins.legend.display = false;
  makeChart('diag-recon-chart', { type: 'scatter', data: { datasets }, options: reconOpts });
  buildScrollLegend('diag-recon-chart');
}

function renderDiagResid() {
  const { tMin, tMax } = _diagPlotTrimRange();
  const files = ojipData.files;
  const t     = ojipData.time_raw_ms;
  const datasets = files.map((fname, i) => ({
    label: fname, showLine: true, pointRadius: 0, borderWidth: 1.2,
    borderColor: sampleColor(i, files.length), backgroundColor: 'transparent',
    data: ojipData.curves[fname].residuals
      .map((y, j) => ({ x: t[j], y }))
      .filter(pt => pt.x >= tMin && pt.x <= tMax),
  }));
  const residOpts = logScatterOpts('Time (ms)', 'Residuals (r.u.)');
  residOpts.plugins.legend.display = false;
  makeChart('diag-resid-chart', { type: 'scatter', data: { datasets }, options: residOpts });
  buildScrollLegend('diag-resid-chart');
}

// Unified derivative plot: renders D1, D2, or D3 with phase markers.
// derivKey: 'd1' | 'd2' | 'd3'; chartId: canvas element id; yLabel: axis label.
function _renderDiagDerivPlot(derivKey, chartId, yLabel) {
  const { tMin, tMax } = _diagPlotTrimRange();
  const files = ojipData.files;
  const t     = ojipData.time_log_ms;
  const n     = files.length;
  const datasets = [];
  const fjDetPts = [], fjDetBg = [], fjDetBd = [];
  const fiDetPts = [], fiDetBg = [], fiDetBd = [];
  files.forEach((fname, i) => {
    const kv = ojipData.key_values[fname];
    const c  = sampleColor(i, n);
    const rawArr = ojipData.curves[fname][derivKey];
    if (!rawArr) return;
    const dataArr = ojipData.curves[fname][derivKey + '_smooth'] || rawArr;
    datasets.push({ label: fname, showLine: true, pointRadius: 0, borderWidth: 1.2,
      borderColor: c, backgroundColor: 'transparent',
      data: dataArr.map((y, j) => ({ x: t[j], y }))
        .filter(pt => pt.x >= tMin && pt.x <= tMax) });
    _addDiagPhaseMarkers(kv, dataArr, t, tMin, tMax, c, datasets,
      fjDetPts, fjDetBg, fjDetBd, fiDetPts, fiDetBg, fiDetBd);
  });
  _pushDetectionMarkerDatasets(datasets, fjDetPts, fjDetBg, fjDetBd, fiDetPts, fiDetBg, fiDetBd);
  _appendDiagMarkerLegend(datasets);
  const opts = logScatterOpts('Time (ms)', yLabel);
  opts.plugins.legend.display = false;
  makeChart(chartId, { type: 'scatter', data: { datasets }, options: opts });
  buildScrollLegend(chartId);
}

function renderDiagD2() { _renderDiagDerivPlot('d2', 'diag-d2-chart', '2nd derivative'); }
function renderDiagD3() { _renderDiagDerivPlot('d3', 'diag-d3-chart', '3rd derivative'); }
function renderDiagD1() { _renderDiagDerivPlot('d1', 'diag-d1-chart', '1st derivative'); }

function renderMethodFit() {
  const method = document.getElementById('fit-method-sel')?.value || 'logspline';
  const panel  = document.getElementById('method-fit-panel');
  const METHODS_WITH_PLOT = ['three_exp', 'piecewise', 'gaussian_d1'];
  if (!METHODS_WITH_PLOT.includes(method)) {
    if (panel) panel.style.display = 'none';
    return;
  }
  if (panel) panel.style.display = '';
  const title = document.getElementById('method-fit-title');
  if (method === 'three_exp') {
    if (title) title.textContent = '3-Exponential decomposition';
    _renderThreeExpFit();
  } else if (method === 'piecewise') {
    if (title) title.textContent = 'Piecewise-linear fit';
    _renderPiecewiseFit();
  } else if (method === 'gaussian_d1') {
    if (title) title.textContent = 'Gaussian D1 deconvolution';
    _renderGaussianD1Fit();
  }
}

function _renderThreeExpFit() {
  const { tMin, tMax } = _diagPlotTrimRange();
  const files = ojipData.files;
  const n     = files.length;
  const datasets = [];
  files.forEach((fname, i) => {
    const mf = ojipData.curves[fname].method_fit;
    if (!mf || !mf.fit_t_ms) return;
    const c = sampleColor(i, n);
    const tArr = mf.fit_t_ms;
    // Total fit (solid)
    datasets.push({ label: fname + ' fit', showLine: true, pointRadius: 0, borderWidth: 1.5,
      borderColor: c, backgroundColor: 'transparent',
      data: tArr.map((t, j) => ({ x: t, y: mf.fit_total[j] }))
        .filter(pt => pt.x >= tMin && pt.x <= tMax) });
    // O-J component (dashed)
    if (mf.fit_oj) datasets.push({ label: 'O-J', showLine: true, pointRadius: 0,
      borderWidth: 1, borderColor: c, borderDash: [4, 3], backgroundColor: 'transparent',
      data: tArr.map((t, j) => ({ x: t, y: mf.fit_oj[j] }))
        .filter(pt => pt.x >= tMin && pt.x <= tMax) });
    // J-I component (dashed)
    if (mf.fit_ji) datasets.push({ label: 'J-I', showLine: true, pointRadius: 0,
      borderWidth: 1, borderColor: c, borderDash: [8, 4], backgroundColor: 'transparent',
      data: tArr.map((t, j) => ({ x: t, y: mf.fit_ji[j] }))
        .filter(pt => pt.x >= tMin && pt.x <= tMax) });
    // I-P component (dashed)
    if (mf.fit_ip) datasets.push({ label: 'I-P', showLine: true, pointRadius: 0,
      borderWidth: 1, borderColor: c, borderDash: [2, 2], backgroundColor: 'transparent',
      data: tArr.map((t, j) => ({ x: t, y: mf.fit_ip[j] }))
        .filter(pt => pt.x >= tMin && pt.x <= tMax) });
  });
  const mfOpts1 = logScatterOpts('Time (ms)', 'V(t)');
  mfOpts1.plugins.legend.display = false;
  makeChart('diag-method-fit-chart', { type: 'scatter', data: { datasets }, options: mfOpts1 });
  buildScrollLegend('diag-method-fit-chart', ds => ds.label && ds.label.endsWith(' fit'));
}

function _renderPiecewiseFit() {
  const { tMin, tMax } = _diagPlotTrimRange();
  const files = ojipData.files;
  const t_raw = ojipData.time_raw_ms;
  const n     = files.length;
  const datasets = [];
  files.forEach((fname, i) => {
    const c  = sampleColor(i, n);
    const dn = ojipData.curves[fname].double_norm;
    // Data points
    if (dn && t_raw) {
      datasets.push({ label: fname + ' data', showLine: false, pointRadius: 2,
        borderColor: c, backgroundColor: c + '60',
        data: t_raw.map((t, j) => ({ x: t, y: dn[j] }))
          .filter(pt => pt.x >= tMin && pt.x <= tMax && pt.y != null) });
    }
    const mf = ojipData.curves[fname].method_fit;
    if (!mf || !mf.fit_t_ms) return;
    // Piecewise fit line
    datasets.push({ label: fname + ' fit', showLine: true, pointRadius: 0, borderWidth: 2,
      borderColor: c, backgroundColor: 'transparent',
      data: mf.fit_t_ms.map((t, j) => ({ x: t, y: mf.fit_y[j] }))
        .filter(pt => pt.x >= tMin && pt.x <= tMax) });
    // Breakpoint markers
    if (mf.breakpoints_ms) {
      const bpPts = mf.breakpoints_ms.map(bp => {
        const idx = mf.fit_t_ms.findIndex(t => t >= bp);
        return idx >= 0 ? { x: bp, y: mf.fit_y[idx] } : null;
      }).filter(Boolean);
      if (bpPts.length > 0) {
        datasets.push({ label: 'breakpoints', showLine: false, data: bpPts,
          pointRadius: 7, pointStyle: 'crossRot', pointBorderWidth: 2,
          pointBackgroundColor: c, pointBorderColor: c,
          borderColor: 'transparent', backgroundColor: 'transparent' });
      }
    }
  });
  const mfOpts2 = logScatterOpts('Time (ms)', 'V(t)');
  mfOpts2.plugins.legend.display = false;
  makeChart('diag-method-fit-chart', { type: 'scatter', data: { datasets }, options: mfOpts2 });
  buildScrollLegend('diag-method-fit-chart', ds => ds.label && ds.label.endsWith(' data'));
}

function _renderGaussianD1Fit() {
  const { tMin, tMax } = _diagPlotTrimRange();
  const files = ojipData.files;
  const t     = ojipData.time_log_ms;
  const n     = files.length;
  const datasets = [];
  files.forEach((fname, i) => {
    const c = sampleColor(i, n);
    // D1 data
    const d1arr = ojipData.curves[fname].d1;
    if (d1arr) {
      datasets.push({ label: fname + ' D1', showLine: true, pointRadius: 0, borderWidth: 1,
        borderColor: c + '80', backgroundColor: 'transparent',
        data: d1arr.map((y, j) => ({ x: t[j], y }))
          .filter(pt => pt.x >= tMin && pt.x <= tMax) });
    }
    const mf = ojipData.curves[fname].method_fit;
    if (!mf || !mf.fit_t_ms) return;
    // Total Gaussian fit (solid)
    datasets.push({ label: fname + ' fit', showLine: true, pointRadius: 0, borderWidth: 2,
      borderColor: c, backgroundColor: 'transparent',
      data: mf.fit_t_ms.map((t, j) => ({ x: t, y: mf.fit_total[j] }))
        .filter(pt => pt.x >= tMin && pt.x <= tMax) });
    // Individual Gaussians (dashed)
    const dashes = [[4,3], [8,4], [2,2]];
    for (let g = 1; g <= 3; g++) {
      const gk = mf['fit_g' + g];
      if (!gk) continue;
      datasets.push({ label: 'G' + g, showLine: true, pointRadius: 0,
        borderWidth: 1, borderColor: c, borderDash: dashes[g-1] || [4,3],
        backgroundColor: 'transparent',
        data: mf.fit_t_ms.map((t, j) => ({ x: t, y: gk[j] }))
          .filter(pt => pt.x >= tMin && pt.x <= tMax) });
    }
  });
  const mfOpts3 = logScatterOpts('Time (ms)', 'D1');
  mfOpts3.plugins.legend.display = false;
  makeChart('diag-method-fit-chart', { type: 'scatter', data: { datasets }, options: mfOpts3 });
  buildScrollLegend('diag-method-fit-chart', ds => ds.label && ds.label.endsWith(' D1'));
}

// ── Update FJ/FI mode badges across all tabs ─────────────────────────────
function _updateFjFiBadges() {
  const _MODE_SHORT = {d2_zero:'D2-zero', poly_inflect:'poly', d2_min:'D2-min', fixed:'fixed'};
  const fjMode = document.getElementById('fj-detect-mode')?.value || 'd2_zero';
  const fiMode = document.getElementById('fi-detect-mode')?.value || 'd2_zero';
  const fjAuto = fjMode !== 'fixed', fiAuto = fiMode !== 'fixed';
  const fjMs = parseFloat(document.getElementById('FJ_time')?.value) || 2.0;
  const fiMs = parseFloat(document.getElementById('FI_time')?.value) || 30.0;
  var badgeHtml, badgeClass;
  if (!fjAuto && !fiAuto) {
    badgeHtml = 'F<sub>J</sub>/F<sub>I</sub>: fixed ' + fjMs + '/' + fiMs + ' ms';
    badgeClass = 'badge-info';
  } else if (fjMode === fiMode) {
    badgeHtml = 'F<sub>J</sub>/F<sub>I</sub>: ' + _MODE_SHORT[fjMode];
    badgeClass = 'badge-warning';
  } else {
    const fjTxt = fjAuto ? _MODE_SHORT[fjMode] : 'fixed ' + fjMs + ' ms';
    const fiTxt = fiAuto ? _MODE_SHORT[fiMode] : 'fixed ' + fiMs + ' ms';
    badgeHtml = 'F<sub>J</sub>: ' + fjTxt + ' / F<sub>I</sub>: ' + fiTxt;
    badgeClass = 'badge-warning';
  }
  const badges = {
    'fjfi-mode-badge-diag':   'badge ' + badgeClass + ' mr-2',
  };
  for (const [id, cls] of Object.entries(badges)) {
    const el = document.getElementById(id);
    if (el) { el.innerHTML = badgeHtml; el.className = cls; el.style.fontSize = '0.8em'; }
  }
  // Show/hide fixed-time inputs on diagnostics tab
  _syncFixedTimeInputsVisibility();
}

// ── apply polynomial-identified FJ / FI ───────────────────────────────────
function _refreshAfterTimingChange() {
  buildFJTable();
  const norm   = document.querySelector('#norm-btns .btn-primary')?.dataset?.norm   || 'raw';
  const pgroup = document.querySelector('#param-group-btns .btn-primary')?.dataset?.pgroup || 'yields';
  renderCurvesChart(norm);
  const tab = activeTabId();
  if (tab === 'tab-params') { renderParamsChart(pgroup); renderParamsTable(pgroup); }
  else markTabsDirty('tab-params');
  if (tab === 'tab-diag') renderDiagnostics();
  else markTabsDirty('tab-diag');
  if (hasGroups()) {
    if (tab === 'tab-groups') _renderAllOjipGroupCharts();
    else markTabsDirty('tab-groups');
  }
}

// ── fit quality badge (Diagnostics tab) ──────────────────────────────────
function _updateFitQualityBadge() {
  const badge = document.getElementById('fit-quality-badge');
  if (!badge || !ojipData || !ojipData.files?.length) return;
  const fname = ojipData.files[0];
  const kv = ojipData.key_values?.[fname];
  if (!kv) { badge.style.display = 'none'; return; }

  badge.style.display = '';
  badge.className = 'badge';

  if (kv.fit_method === 'pchip') {
    const r = kv.fit_roughness;
    if (r == null) { badge.style.display = 'none'; return; }
    const pct = (r * 100).toFixed(1);
    badge.classList.add(kv.fit_flag === 'poor' ? 'badge-danger' : 'badge-success');
    badge.textContent = `PCHIP — d2 roughness ${pct}%` + (kv.fit_flag === 'poor' ? ' ⚠' : ' ✓');
  } else {
    const n = kv.fit_nrmse;
    if (n == null) { badge.style.display = 'none'; return; }
    const pct = (n * 100).toFixed(2);
    badge.classList.add(kv.fit_flag === 'poor' ? 'badge-danger' : 'badge-success');
    badge.textContent = `nRMSE ${pct}%` + (kv.fit_flag === 'poor' ? ' ⚠' : ' ✓');
  }
}

// ── batch quality banners (OJIPImaging overview) ──────────────────────────
// One responsive banner per flag axis. Both read the same tunable cutoffs the
// Time-series table/plot use, so the three surfaces always agree.
function _updateBatchQualityAlerts(result) {
  const panel = document.getElementById('mc-flag-panel');
  const all   = (result || paramMatrix || []);
  const valid = all.filter(r => r && !r.error);
  // The panel (cutoff inputs) stays visible whenever there are batch results,
  // even at zero flags, so the user can always adjust the thresholds.
  if (panel) panel.style.display = valid.length ? '' : 'none';

  _updateErrorBanner(all);
  _updateFitBanner(valid);
  _updateConfBanner(valid);
}

function _updateErrorBanner(all) {
  const alert  = document.getElementById('mc-error-alert');
  const text   = document.getElementById('mc-error-text');
  const btn    = document.getElementById('mc-retry-btn');
  const status = document.getElementById('mc-retry-status');
  if (!alert || !text) return;

  const total  = (all || []).length;
  const errors = (all || []).filter(r => r && r.error);

  // Swap alert variant: remove any alert-* colour, apply the new one
  const _setAlertVariant = (variant) => {
    alert.className = alert.className.replace(/alert-(warning|success|light|info)/g, '').trim()
                      + ' alert-' + variant;
  };

  if (errors.length === 0) {
    // Success: green confirmation, hide the retry button
    text.innerHTML = `&#10003; All ${total} curves loaded &amp; analyzed.`;
    if (btn)    btn.style.display = 'none';
    if (status) status.textContent = '';
    _setAlertVariant('success');
    alert.style.display = '';
    return;
  }

  // Split errors by type: HTTP (retryable) vs analysis (server processed but failed)
  const httpErrors     = errors.filter(r => r.error_type === 'http');
  const analysisErrors = errors.filter(r => r.error_type !== 'http');

  const parts = [];
  if (httpErrors.length > 0) {
    const n = httpErrors.length;
    parts.push(`${n} failed to load (network error — retryable)`);
  }
  if (analysisErrors.length > 0) {
    const n = analysisErrors.length;
    const msgs = [...new Set(analysisErrors.map(r => (r.error || '').replace(/\.+$/, '')))];
    const detail = msgs.length === 1
      ? `: ${msgs[0]}`
      : ` (${msgs.length} distinct errors)`;
    parts.push(`${n} could not be analyzed${detail}`);
  }
  // When all errors are one type, avoid repeating the count
  const prefix = `${errors.length} / ${total} curve${errors.length > 1 ? 's' : ''}`;
  if (parts.length === 1 && errors.length === (httpErrors.length || analysisErrors.length)) {
    // Single type: "1 / 901 curves — could not be analyzed: ..."
    const desc = parts[0].replace(/^\d+ /, '');
    text.innerHTML = `${prefix} ${desc}.`;
  } else {
    text.innerHTML = `${prefix} — ${parts.join('; ')}.`;
  }

  // Show retry button only when there are retryable (HTTP) errors
  if (btn) {
    if (httpErrors.length > 0) {
      btn.style.display = ''; btn.disabled = false;
    } else {
      btn.style.display = 'none';
    }
  }
  if (status) status.textContent = '';
  _setAlertVariant('warning');
  alert.style.display = '';
}

function _updateFitBanner(valid) {
  const alert = document.getElementById('mc-fit-quality-alert');
  const text  = document.getElementById('mc-fit-quality-text');
  if (!alert || !text) return;

  // Count against the user-tunable R² cutoff (falls back to backend fit_flag for
  // PCHIP, whose fit_r2 is null), so this stays consistent with the table/plot.
  const r2t = parseFloat(document.getElementById('mc-fit-r2-thresh')?.value);
  const r2Thresh = isNaN(r2t) ? 0.90 : r2t;
  const isPoorFit = (r) => r.fit_r2 != null ? r.fit_r2 < r2Thresh : r.fit_flag === 'poor';
  const poor = valid.filter(isPoorFit).length;

  if (poor === 0) { alert.style.display = 'none'; return; }

  const isBatch = valid.length > 1;
  const guidance = isBatch
    ? ' Click a flagged curve in the Time-series plot to open the Diagnostics tab, where you can change the fitting method and refit.'
    : ' Open the Diagnostics tab to inspect the fit and try a different fitting method.';

  text.innerHTML = `<span style="color:#b06a62;">&#9650;&nbsp;fit</span> — ${poor} / ${valid.length} curve${poor > 1 ? 's have' : ' has'} a lower-quality spline fit (R² below threshold).${guidance}`;
  alert.style.display = '';
}

function _updateConfBanner(valid) {
  const alert = document.getElementById('mc-conf-quality-alert');
  const text  = document.getElementById('mc-conf-quality-text');
  if (!alert || !text) return;

  const ct = parseFloat(document.getElementById('mc-conf-thresh')?.value);
  const confThresh = isNaN(ct) ? 0.15 : ct;
  const confMin = (r) => Math.min(r.FJ_conf ?? 0, r.FI_conf ?? 0, r.FP_conf ?? 0);
  const mins = valid.map(confMin);
  const low  = mins.filter(v => v < confThresh).length;

  if (low === 0) { alert.style.display = 'none'; return; }

  const isBatch = valid.length > 1;
  const guidance = isBatch
    ? ' This flags an ambiguous J-, I-, or P-step pick to review — not necessarily a wrong one. Click a flagged curve in the Time-series plot to inspect its timing.'
    : ' This flags an ambiguous J-, I-, or P-step pick to review — not necessarily a wrong one. Inspect the curve in the Diagnostics tab.';

  text.innerHTML = `<span style="color:#b8923f;">&#9679;&nbsp;conf</span> — ${low} / ${valid.length} curve${low > 1 ? 's have' : ' has'} lower J/I/P detection confidence (below threshold).${guidance}`;
  alert.style.display = '';
}

// ── batch refit for OJIPImaging (full re-analysis with new fit method) ────
async function mcRefitBatch() {
  const btn    = document.querySelector('#refit-all-wrap button');
  const statusDiag = document.getElementById('mc-refit-status-diag');
  const _setStatus = (msg) => {
    if (statusDiag) statusDiag.textContent = msg;
  };
  if (!mcDataset || !_lastSelected.length) return;

  // A refit changes the fit / background inputs, so any cached per-curve detail
  // is now stale — drop it so the Diagnostics detail re-fetches on next click.
  mcDetailCache = {};
  // Remember if reference FM was active before refit (runParamsPass clears it)
  const hadRefFM = MC.refFMActive;

  const fitMethod = document.getElementById('fit-method-sel')?.value || 'logspline';
  const jipOpts = {
    FJ_time:   parseFloat(document.getElementById('FJ_time').value) || 2.0,
    FI_time:   parseFloat(document.getElementById('FI_time').value) || 30.0,
    kr:        parseInt(document.getElementById('kr_input').value) || 10,
    fitMethod,
    trimFirst: parseInt(document.getElementById('trim-first-input')?.value) || 0,
    trimLast:  parseInt(document.getElementById('trim-last-input')?.value)  || 0,
    bgMode:    document.getElementById('bg-mode-sel')?.value || 'auto',
    bgN:       parseInt(document.getElementById('bg-n-input')?.value) || 1,
    f0Source:  document.getElementById('f0-source-sel')?.value || 'instrument',
    knotPlacement: document.getElementById('knot-placement-diag')?.value || 'hybrid',
    ...(() => {
      const d = _buildOjDensifyPayload();
      return { ojDensify: d.oj_densify, ojModel: d.oj_model, ojModelParams: d.oj_model_params };
    })(),
    f0TimMs: (() => { const v = parseFloat(document.getElementById('f0-time-input')?.value); return (v > 0) ? v : null; })(),
    useDerivTiming: _wantDerivTiming(),
    valueReadout: _valueReadout(),
    allowMissing: _allowMissing(),
    fjDetectMode: document.getElementById('fj-detect-mode')?.value || 'fixed',
    fiDetectMode: document.getElementById('fi-detect-mode')?.value || 'fixed',
    fjFallbackMs: parseFloat(document.getElementById('fj-fallback-time')?.value) || 2.0,
    fiFallbackMs: parseFloat(document.getElementById('fi-fallback-time')?.value) || 30.0,
    fjLogdec:     parseFloat(document.getElementById('fj-logdec')?.value) || 0.3,
    fiLogdec:     parseFloat(document.getElementById('fi-logdec')?.value) || 0.3,
    fpExpectedMs: parseFloat(document.getElementById('fp-expected')?.value) || 316.0,
    fpLogdec:     parseFloat(document.getElementById('fp-logdec')?.value) || 0.5,
    fqExpectedMs: parseFloat(document.getElementById('fq-expected')?.value) || 1500.0,
    fqLogdec:     parseFloat(document.getElementById('fq-logdec')?.value) || 0.3,
    sPointMode: document.getElementById('s-point-mode')?.value || 'd2_min',
    pPointMode: document.getElementById('p-point-mode')?.value || 'd2_min',
  };

  // OJIP-Imaging Excel: re-apply the background/F0 mode chosen in the Diagnostics
  // mirror by rebuilding the curve values/time axis before the pass (curve
  // indices are preserved, so _lastSelected stays valid).
  if (mcDataset.fluorometer === 'OJIPImaging' && mcDataset._excel) {
    MC.resolveExcelDataset(
      mcDataset,
      mcDataset.excelMeta?.normColumn,
      document.getElementById('mc-excel-bg-mode')?.value);
  }

  if (btn) btn.disabled = true;
  _setStatus(`Refitting ${_lastSelected.length} curves with ${fitMethod}…`);

  const result = await MC.runParamsPass(mcDataset, _lastSelected, jipOpts);
  if (!result) {
    _setStatus('Refit cancelled.');
    if (btn) btn.disabled = false;
    return;
  }

  _lastJipOpts = Object.assign({}, jipOpts);
  _updateBatchQualityAlerts(result);

  // Sync badge with the radio selection used for this batch
  fjfiMode = jipOpts.useDerivTiming ? 'auto' : 'default';
  _updateFjFiBadges();

  // Re-apply reference FM if it was active before refit
  if (hadRefFM) MC.reapplyRefFM();

  // Refresh overview charts
  MC.renderTimeSeries();
  MC.renderAggregateCurves();
  if (mcDataset.fluorometer === 'OJIPImaging') MC.renderGroupedPanels();

  // Mark diagnostics + other tabs as dirty so they re-render when visited
  markTabsDirty('tab-diag', 'tab-params', 'tab-curves');
  if (hasGroups()) markTabsDirty('tab-groups');

  const methodLabel = fitMethod === 'polynomial' ? 'Polynomial (Akinyemi)'
                    : fitMethod === 'logspline'  ? 'Log-time spline'
                    : fitMethod === 'pchip'      ? 'PCHIP'
                    : 'Standard spline';
  let statusMsg = `Refit done (${methodLabel}).`;
  // Report auto-detected timing coverage when the user selected that mode
  if (jipOpts.useDerivTiming && result) {
    const total = result.filter(r => r && !r.error).length;
    const auto  = result.filter(r => r && !r.error && r.deriv_timing_used).length;
    if (auto < total) {
      statusMsg += ` FJ/FI auto-detected: ${auto}/${total} curves (${total - auto} fell back to fixed 2/30 ms).`;
    } else {
      statusMsg += ` FJ/FI auto-detected for all ${total} curves.`;
    }
  }
  _setStatus(statusMsg);
  if (btn) btn.disabled = false;
}

// ── Retry failed curves ──────────────────────────────────────────────────
async function mcRetryFailed() {
  if (!mcDataset || !paramMatrix) return;
  const btn    = document.getElementById('mc-retry-btn');
  const status = document.getElementById('mc-retry-status');
  const _setStatus = (msg) => { if (status) status.textContent = msg; };

  if (btn) btn.disabled = true;

  const jipOpts = _lastJipOpts || {};
  const MAX_ROUNDS = 5;    // outer rounds — each round processes all remaining failures
  let totalRecovered = 0;

  for (let round = 0; round < MAX_ROUNDS; round++) {
    // Collect retryable (HTTP-level) failed slots
    const failedSlots = [];
    for (let i = 0; i < paramMatrix.length; i++) {
      if (paramMatrix[i] && paramMatrix[i].error && paramMatrix[i].error_type === 'http') {
        failedSlots.push(i);
      }
    }
    if (failedSlots.length === 0) break;

    // Cooldown: 15s first round, 30s on subsequent rounds (rate limit is per-minute)
    const cooldown = round === 0 ? 15000 : 30000;
    for (let t = Math.round(cooldown / 1000); t > 0; t--) {
      _setStatus(`${failedSlots.length} curves remaining — waiting ${t}s for rate limit to clear (round ${round + 1}/${MAX_ROUNDS})…`);
      await new Promise(r => setTimeout(r, 1000));
    }

    // Build curve entries
    let allCurves;
    try {
      const scheme = MC.getNamingScheme();
      allCurves = failedSlots.map(slot => {
        const idx = MC.slotToIndex(slot);
        const c   = mcDataset.curves.find(x => x.index === idx);
        if (!c) throw new Error(`Curve not found for slot ${slot} (index ${idx})`);
        return {
          slot: slot,
          name: MC.getCurveName(c, mcDataset, scheme),
          values: Array.from(c.values),
          bckg: (c.bckg != null ? c.bckg : null),
          fo_footer: (c.foFooter != null ? c.foFooter : null),
        };
      });
    } catch(e) {
      console.error('mcRetryFailed: failed to build curve entries', e);
      _setStatus(`Error preparing retry: ${e.message}`);
      if (btn) btn.disabled = false;
      return;
    }

    // Send one curve at a time with generous spacing
    let roundRecovered = 0;
    for (let i = 0; i < allCurves.length; i++) {
      const curve = allCurves[i];
      _setStatus(`Round ${round + 1}: retrying curve ${i + 1}/${allCurves.length}…`);

      const body = {
        fluorometer: mcDataset.fluorometer,
        time_native: Array.from(mcDataset.timeUs),
        curves: [curve],
        FJ_time: jipOpts.FJ_time || 2.0,
        FI_time: jipOpts.FI_time || 30.0,
        knots_reduction_factor: jipOpts.kr || 10,
        fit_method:        jipOpts.fitMethod || 'logspline',
        trim_first:        jipOpts.trimFirst || 0,
        trim_last:         jipOpts.trimLast  || 0,
        background_mode:   jipOpts.bgMode || 'auto',
        background_n:      jipOpts.bgN || 1,
        f0_source:         jipOpts.f0Source || 'instrument',
        knot_placement:    jipOpts.knotPlacement || 'hybrid',
        oj_densify:        jipOpts.ojDensify || false,
        oj_model:          jipOpts.ojModel || 'exponential',
        oj_model_params:   jipOpts.ojModelParams || null,
        f0_time_ms:        jipOpts.f0TimMs || null,
        use_deriv_timing:  jipOpts.useDerivTiming || false,
        value_readout:     jipOpts.valueReadout || 'interp',
        allow_missing:     true,
        fj_detect_mode:    jipOpts.fjDetectMode || 'fixed',
        fi_detect_mode:    jipOpts.fiDetectMode || 'fixed',
        fj_fallback_ms:    jipOpts.fjFallbackMs || 2.0,
        fi_fallback_ms:    jipOpts.fiFallbackMs || 30.0,
        fj_logdec:         jipOpts.fjLogdec || 0.3,
        fi_logdec:         jipOpts.fiLogdec || 0.3,
        fp_expected_ms:    jipOpts.fpExpectedMs || 316.0,
        fp_logdec:         jipOpts.fpLogdec || 0.5,
        fq_expected_ms:    jipOpts.fqExpectedMs || 1500.0,
        fq_logdec:         jipOpts.fqLogdec || 0.3,
        s_point_mode:      jipOpts.sPointMode || 'd2_min',
        p_point_mode:      jipOpts.pPointMode || 'd2_min',
        include_curves: false,
      };

      // Per-curve retry: up to 3 attempts with escalating delays
      for (let attempt = 0; attempt < 3; attempt++) {
        try {
          console.log(`[mcRetry] round=${round+1} curve=${i+1}/${allCurves.length} slot=${curve.slot} name="${curve.name}" attempt=${attempt+1}/3 — sending…`);
          const t0 = performance.now();
          const resp = await fetch('/api/ojip_process_batch', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
          });
          const elapsed = Math.round(performance.now() - t0);
          console.log(`[mcRetry] response: status=${resp.status} ok=${resp.ok} elapsed=${elapsed}ms`);
          if (!resp.ok) {
            const txt = await resp.text().catch(() => '');
            console.log(`[mcRetry] error body (300 chars):`, txt.slice(0, 300));
            throw new Error(`HTTP ${resp.status}: ${resp.statusText} ${txt.slice(0, 200)}`);
          }
          const res = await resp.json();
          console.log(`[mcRetry] success — ${res?.results?.length} results:`,
            res?.results?.map(r => ({ slot: r.slot, error: r.error || null, FVFM: r.FVFM })));
          if (res && res.results) {
            for (const r of res.results) {
              if (!r.error) {
                paramMatrix[r.slot] = r;
                roundRecovered++;
              } else {
                // Server-side analysis error — not retryable
                paramMatrix[r.slot] = r;
              }
            }
          }
          break; // success — exit attempt loop
        } catch(e) {
          console.warn(`[mcRetry] attempt ${attempt+1} FAILED slot=${curve.slot}:`, e.message);
          if (attempt < 2) {
            const delay = (attempt + 1) * 10000; // 10s, 20s
            _setStatus(`Rate-limited on curve ${i + 1} — waiting ${delay / 1000}s (attempt ${attempt + 2}/3)…`);
            await new Promise(r => setTimeout(r, delay));
          }
          // final attempt fails → curve stays as HTTP error for next round
        }
      }

      // 1s between individual curve requests
      if (i < allCurves.length - 1) {
        await new Promise(r => setTimeout(r, 1000));
      }
    }

    totalRecovered += roundRecovered;
    _setStatus(`Round ${round + 1} done: ${roundRecovered} recovered this round, ${totalRecovered} total.`);

    // Refresh UI after each round so user sees partial progress
    _updateBatchQualityAlerts(paramMatrix);
    MC.renderTimeSeries();
    markTabsDirty('tab-diag', 'tab-params', 'tab-curves');
    if (hasGroups()) markTabsDirty('tab-groups');

    // Check if all resolved
    const stillFailed = paramMatrix.filter(r => r && r.error && r.error_type === 'http').length;
    if (stillFailed === 0) break;
  }

  // Final status
  const httpRemaining     = paramMatrix.filter(r => r && r.error && r.error_type === 'http').length;
  const analysisRemaining = paramMatrix.filter(r => r && r.error && r.error_type !== 'http').length;
  const parts = [];
  if (totalRecovered > 0) parts.push(`${totalRecovered} recovered`);
  if (httpRemaining > 0) parts.push(`${httpRemaining} still failed after ${MAX_ROUNDS} rounds`);
  if (analysisRemaining > 0) parts.push(`${analysisRemaining} could not be analyzed`);
  _setStatus(parts.length ? parts.join(', ') + '.' : 'All curves recovered.');
  if (btn) btn.disabled = false;
}

// ── F0 override warning/note ──────────────────────────────────────────────
function updateF0InputNotes() {
  const val  = parseFloat(document.getElementById('f0-time-input')?.value);
  const warn = document.getElementById('f0-time-warning');
  const note = document.getElementById('f0-time-note');
  if (warn) warn.style.display = (val > 0.2) ? '' : 'none';
  // Use original (unscaled) times for the "different from instrument" note
  const origTimes = ojipData?._time_raw_ms_orig || ojipData?.time_raw_ms;
  if (note && origTimes?.length) {
    const origF0 = origTimes[0];
    note.style.display = (val > 0 && Math.abs(val - origF0) > 1e-6) ? '' : 'none';
  } else if (note) note.style.display = 'none';
}

// ── spline refit ──────────────────────────────────────────────────────────
async function refitSplines() {
  const kr     = parseInt(document.getElementById('kr-slider').value);
  const status = document.getElementById('refit-status');
  status.textContent = 'Refitting…';
  document.getElementById('refit-btn').disabled = true;

  try {
    // F0 timing override: move ONLY the first (F0) data point to the user-
    // specified time.  All other time points stay at their original positions.
    const f0TimeMs  = parseFloat(document.getElementById('f0-time-input')?.value);
    const f0Override = (f0TimeMs > 0) ? f0TimeMs : null;

    const origTimes = ojipData._time_raw_ms_orig || ojipData.time_raw_ms;
    if (f0Override) {
      ojipData.time_raw_ms = origTimes.slice();
      ojipData.time_raw_ms[0] = f0Override;
      console.log(`F0 time override: t[0] ${origTimes[0].toFixed(4)} → ${f0Override} ms`);
    } else {
      // Restore original times when override is cleared
      ojipData.time_raw_ms = origTimes.slice();
    }

    // Collect current double_norm (unchanged — F0 value is not affected by time rescaling)
    const double_norm = {};
    const raw_fm_f0 = {};
    for (const fname of ojipData.files) {
      double_norm[fname] = ojipData.curves[fname].double_norm;
      const kv = ojipData.key_values[fname] || {};
      // FM_time_ms travels with FM so the refit keeps the upload's measured
      // maximum instead of re-deriving one from the reconstruction.
      raw_fm_f0[fname] = { FM: kv.FM, F0: kv.F0, FM_time_ms: kv.FM_time_ms };
    }
    const resp = await fetch('/api/ojip_refit', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        fluorometer: ojipData.fluorometer,
        kr,
        fit_method: (document.getElementById('fit-method-sel')?.value || 'logspline'),
        knot_placement: document.getElementById('knot-placement-diag')?.value || 'hybrid',
        ..._buildOjDensifyPayload(),
        trim_first: parseInt(document.getElementById('trim-first-input')?.value) || 0,
        trim_last:  parseInt(document.getElementById('trim-last-input')?.value)  || 0,
        fj_time_ms: ojipData.fj_time_ms,
        fi_time_ms: ojipData.fi_time_ms,
        time_raw_ms: ojipData.time_raw_ms,
        double_norm,
        raw_fm_f0,
        s_point_mode: document.getElementById('s-point-mode')?.value || 'd2_min',
        p_point_mode: document.getElementById('p-point-mode')?.value || 'd2_min',
        fj_detect_mode: document.getElementById('fj-detect-mode')?.value || 'd2_zero',
        fi_detect_mode: document.getElementById('fi-detect-mode')?.value || 'd2_zero',
        fj_fallback_ms: parseFloat(document.getElementById('fj-fallback-time')?.value) || 2.0,
        fi_fallback_ms: parseFloat(document.getElementById('fi-fallback-time')?.value) || 30.0,
        fj_logdec: parseFloat(document.getElementById('fj-logdec')?.value) || 0.3,
        fi_logdec: parseFloat(document.getElementById('fi-logdec')?.value) || 0.3,
        fp_expected_ms: parseFloat(document.getElementById('fp-expected')?.value) || 316.0,
        fp_logdec: parseFloat(document.getElementById('fp-logdec')?.value) || 0.5,
        fq_expected_ms: parseFloat(document.getElementById('fq-expected')?.value) || 1500.0,
        fq_logdec: parseFloat(document.getElementById('fq-logdec')?.value) || 0.3,
        value_readout: _valueReadout(),
        allow_missing: _allowMissing(),
      }),
    });
    const data = await resp.json();
    if (data.status === 'error') { status.textContent = data.message; return; }

    // Update stored curves + time_log
    ojipData.time_log_ms = data.time_log_ms;
    for (const fname of ojipData.files) {
      if (!ojipData.curves[fname]) ojipData.curves[fname] = {};
      Object.assign(ojipData.curves[fname], data.curves[fname]);
      if (data.key_timings?.[fname]) {
        if (!ojipData.key_values[fname]) ojipData.key_values[fname] = {};
        Object.assign(ojipData.key_values[fname], data.key_timings[fname]);
      }
    }

    // Sync user-editable FJ/FI timing: respect per-point radio/dropdown selection.
    // When the server signals 'fallback', honour its FJ/FI_time_user_ms instead
    // of overriding with the raw auto-detected time (which may be a spurious
    // zero-crossing that failed the proximity check).
    const fjFixed = parseFloat(document.getElementById('FJ_time').value) || 2.0;
    const fiFixed = parseFloat(document.getElementById('FI_time').value) || 30.0;
    for (const fname of ojipData.files) {
      const kv = ojipData.key_values[fname];
      if (!kv) continue;  // guard: no key_values for this curve
      const fjFB = kv.FJ_detect_status === 'fallback';
      const fiFB = kv.FI_detect_status === 'fallback';
      const fjAuto = (!fjFB && _wantFjDerivTiming()) ? _fjAutoTime(kv) : null;
      const fiAuto = (!fiFB && _wantFiDerivTiming()) ? _fiAutoTime(kv) : null;
      const fjMs = fjFB ? kv.FJ_time_user_ms
                 : fjAuto != null ? fjAuto : fjFixed;
      const fiMs = fiFB ? kv.FI_time_user_ms
                 : fiAuto != null ? fiAuto : fiFixed;
      const updated = recalcKeyValues(fname, fjMs, fiMs);
      if (updated) ojipData.key_values[fname] = updated;
    }
    fjfiMode = _wantDerivTiming() ? 'auto' : 'default';
    _updateFjFiBadges();

    // When time axis was rescaled, re-read FJ/FI/FK/F50 values from raw data
    // at the new time coordinates returned by the refit
    if (f0Override) {
      const times = ojipData.time_raw_ms;
      for (const fname of ojipData.files) {
        if (!ojipData.curves[fname]?.raw) continue;
        const raw = ojipData.curves[fname].raw;
        const kv  = ojipData.key_values[fname];
        if (!kv) continue;  // guard: no key_values for this curve
        // Honour the selected readout mode here too — otherwise rescaling the
        // time axis silently reverts FJ/FI/FK/F50 to linear interpolation.
        const vr = _valueReadout();
        const recon = ojipData.curves[fname]?.reconstructed;
        const tLog  = ojipData.time_log_ms;
        // Circularity guard: capture original FM before any mutations so the
        // reconstructed back-transform (F0 + V * FV) always uses raw FM.
        const fm_raw_orig = kv.FM;
        const readAt = (tMs) => {
          if (vr === 'nearest') {
            let bi = 0, bd = Infinity;
            for (let i = 0; i < times.length; i++) { const d = Math.abs(times[i] - tMs); if (d < bd) { bd = d; bi = i; } }
            return raw[bi];
          }
          if (vr === 'reconstructed' && recon && tLog && kv.F0 != null && fm_raw_orig != null) {
            return kv.F0 + interpAt(tLog, recon, tMs) * (fm_raw_orig - kv.F0);
          }
          return interpAt(times, raw, tMs);
        };
        const fjT = kv.FJ_time_user_ms ?? _fjAutoTime(kv);
        const fiT = kv.FI_time_user_ms ?? _fiAutoTime(kv);
        if (fjT != null) kv.FJ = readAt(fjT);
        if (fiT != null) kv.FI = readAt(fiT);
        // On a coarse grid 'nearest' can land F50 and FK on the same sample,
        // which would zero M0 (and with it TR0/RC, ABS/RC, N). Interpolate
        // those two instead when that happens — the server's F50/FK index
        // guard exists for the same reason.
        const fk = readAt(0.3), f50 = readAt(0.05);
        if (fk === f50) {
          kv.FK  = interpAt(times, raw, 0.3);
          kv.F50 = interpAt(times, raw, 0.05);
        } else {
          kv.FK = fk; kv.F50 = f50;
        }
        // FP, FQ: re-read with readout mode at their detected timings.
        // FM is deliberately NOT re-read — it is a maximum, not a
        // value-at-a-time, so reading it anywhere else can only be wrong
        // ('reconstructed' can even overshoot the measured maximum), and it
        // normalises FV / Fv/Fm / VJ / VI / PI_abs / Sm.
        if (kv.FP_time_user_ms != null) kv.FP = readAt(kv.FP_time_user_ms);
        if (kv.FQ_time_ms != null) kv.FQ = readAt(kv.FQ_time_ms);
      }
    }

    ojipData.kr = kr;
    document.getElementById('kr_input').value = kr;
    document.getElementById('kr-display').textContent = kr;
    // Sync knot placement between diagnostics and section 2
    const kpVal = document.getElementById('knot-placement-diag')?.value || 'hybrid';
    const kpSel = document.getElementById('knot-placement-sel');
    if (kpSel) kpSel.value = kpVal;

    // Display densify info if available
    const densifySt = document.getElementById('oj-densify-status');
    if (densifySt) {
      if (data.densify_info && Object.keys(data.densify_info).length) {
        const first = Object.values(data.densify_info)[0];
        densifySt.textContent = _formatDensifyInfo(first);
        _populateDensifyInputs(first);
      } else {
        densifySt.textContent = '';
      }
    }

    // ── Propagate updated params to summary views ──
    recalcAllParams();

    if (mcIsActive && paramMatrix && _currentDetailSlot != null) {
      // Batch mode: write back to paramMatrix for Multi-Curve Overview
      const fname = ojipData.files[0];
      const kv  = ojipData.key_values[fname];
      const jip = paramData[fname];
      const target = paramMatrix[_currentDetailSlot];
      if (target) Object.assign(target, kv || {}, jip || {});
      delete mcDetailCache[_currentDetailSlot];   // stale after refit
      MC.renderTimeSeries();
    }

    // Re-render everything directly (tables update even when hidden;
    // _withPaneVisible ensures Chart.js can measure hidden canvases)
    const pgroup = document.querySelector('#param-group-btns .btn-primary')
                     ?.dataset?.pgroup || 'yields';
    _withPaneVisible('tab-params', () => renderParamsChart(pgroup));
    renderParamsTable(pgroup);
    renderDiagnostics();
    const activeNorm = document.querySelector('#norm-btns .btn-primary')?.dataset?.norm || 'double_norm';
    _withPaneVisible('tab-curves', () => renderCurvesChart(activeNorm));
    buildFJTable();
    markTabsDirty('tab-curves', 'tab-params', 'tab-diag');
    if (hasGroups()) markTabsDirty('tab-groups');

    const f0Note = f0Override ? `, F0 @ ${f0Override} ms` : '';
    status.textContent = `Refit done (kr = ${kr}${f0Note})`;
    setTimeout(() => status.textContent = '', 4000);
  } catch (e) {
    console.error('refitSplines error:', e);
    status.textContent = 'Error: ' + e.message;
  } finally {
    document.getElementById('refit-btn').disabled = false;
  }
}

// Capture a canvas as JPEG with a solid white background (Chart.js canvases are transparent).
// Caps output at MAX_CHART_PX wide to bound payload size regardless of devicePixelRatio.
const MAX_CHART_PX = 1200;
function _chartToDataUrl(canvas) {
  let w = canvas.width;
  let h = canvas.height;
  if (w > MAX_CHART_PX) { h = Math.round(h * MAX_CHART_PX / w); w = MAX_CHART_PX; }
  const tmp = document.createElement('canvas');
  tmp.width  = w;
  tmp.height = h;
  const ctx = tmp.getContext('2d');
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, w, h);
  ctx.drawImage(canvas, 0, 0, w, h);
  return tmp.toDataURL('image/jpeg', 0.88);
}

// ── download xlsx with embedded JS chart images ───────────────────────────
async function downloadXlsxWithCharts() {
  const link = document.getElementById('xlsx-download-link');
  link.style.pointerEvents = 'none';
  link.innerHTML = '<span class="spinner-border spinner-border-sm mr-1"></span> Embedding charts…';

  const charts = [];

  // Helper: capture one canvas, temporarily forcing its tab-pane visible.
  // Returns data_url string or null.
  function captureCanvas(id) {
    if (!chartInst[id]) return null;
    const canvas = document.getElementById(id);
    if (!canvas) return null;
    const chart = chartInst[id];
    const pane = canvas.closest('.tab-pane');
    const wasHidden = pane && getComputedStyle(pane).display === 'none';
    if (wasHidden) {
      pane.style.display = 'block';
      pane.style.visibility = 'hidden';
      void pane.offsetWidth;
      chart.resize();
    }
    // Temporarily re-enable built-in legend for export if external legend is active
    const legendDiv = document.getElementById(id + '-legend');
    const hadExtLegend = legendDiv && chart.options.plugins.legend.display === false;
    if (hadExtLegend) {
      chart.options.plugins.legend = compactLegend('right');
      chart.update();
    }
    const data_url = _chartToDataUrl(canvas);
    if (hadExtLegend) {
      chart.options.plugins.legend.display = false;
      chart.update();
    }
    if (wasHidden) {
      pane.style.display = '';
      pane.style.visibility = '';
    }
    if (data_url && data_url.includes(',') && data_url.split(',')[1]) return data_url;
    return null;
  }

  // Single-canvas captures
  const simpleCaps = [
    { id: 'curves-chart',       title: 'OJIP Curves' },
    { id: 'diag-recon-chart',   title: 'Reconstructed vs Raw' },
    { id: 'diag-resid-chart',   title: 'Residuals' },
    { id: 'diag-d2-chart',      title: '2nd Derivative' },
    { id: 'diag-d3-chart',      title: '3rd Derivative' },
  ];
  for (const { id, title } of simpleCaps) {
    const data_url = captureCanvas(id);
    if (data_url) charts.push({ title, data_url });
  }

  // Multi-group param captures: render every sub-tab and capture each.
  const pGroupKeys   = ['yields', 'fluxes', 'areas', 'tech'];
  const pGroupTitles = { yields: 'Quantum yields', fluxes: 'Energy fluxes', areas: 'Areas & indices', tech: 'Technical' };
  const savedPgroup  = document.querySelector('#param-group-btns .btn-primary')?.dataset?.pgroup || 'yields';

  // Force params pane visible for the whole batch so resize works correctly.
  const paramPane = document.getElementById('tab-params');
  const paramWasHidden = getComputedStyle(paramPane).display === 'none';
  if (paramWasHidden) {
    paramPane.style.display = 'block';
    paramPane.style.visibility = 'hidden';
    void paramPane.offsetWidth;
  }
  for (const grp of pGroupKeys) {
    renderParamsChart(grp);
    chartInst['params-chart']?.resize();
    const data_url = captureCanvas('params-chart');
    if (data_url) charts.push({ title: `JIP Parameters — ${pGroupTitles[grp]}`, data_url });
  }
  if (paramWasHidden) {
    paramPane.style.display = '';
    paramPane.style.visibility = '';
  }
  renderParamsChart(savedPgroup); // restore

  // Group charts — capture directly from their permanent chart instances.
  if (hasGroups()) {
    const groupPane = document.getElementById('tab-groups');
    const groupWasHidden = getComputedStyle(groupPane).display === 'none';
    if (groupWasHidden) {
      groupPane.style.display = 'block';
      groupPane.style.visibility = 'hidden';
      void groupPane.offsetWidth;
    }
    // Curve charts — force their collapse sections visible for capture
    for (const [bodyId, chartId, title, renderFn] of [
      ['grp-raw-body', 'grp-curves-raw-chart', 'Group Curves — Raw',         renderGrpCurvesRaw],
      ['grp-f0-body',  'grp-curves-f0-chart',  'Group Curves — →F₀',         renderGrpCurvesF0],
      ['grp-fm-body',  'grp-curves-fm-chart',  'Group Curves — ←FM',         renderGrpCurvesFM],
      [null,           'grp-curves-dn-chart',  'Group Curves — Double norm', renderGrpCurvesDN],
    ]) {
      const body = bodyId && document.getElementById(bodyId);
      const bodyWasHidden = body && getComputedStyle(body).display === 'none';
      if (bodyWasHidden) { body.style.display='block'; body.style.visibility='hidden'; void body.offsetWidth; }
      renderFn(); // re-render from current UI state (reads checkboxes/settings at export time)
      const data_url = captureCanvas(chartId);
      if (data_url) charts.push({ title, data_url });
      if (bodyWasHidden) { body.style.display=''; body.style.visibility=''; }
    }
    // Parameter bar charts
    for (const [chartId, title, renderFn] of [
      ['grp-params-yields-chart', 'Group Parameters — Quantum yields', renderGrpParamsYields],
      ['grp-params-fluxes-chart', 'Group Parameters — Energy fluxes',  renderGrpParamsFluxes],
      ['grp-params-areas-chart',  'Group Parameters — Areas & indices', renderGrpParamsAreas],
      ['grp-params-tech-chart',   'Group Parameters — Technical',       renderGrpParamsTech],
    ]) {
      renderFn(); // re-render from current UI state
      const data_url = captureCanvas(chartId);
      if (data_url) charts.push({ title, data_url });
    }
    if (groupWasHidden) {
      groupPane.style.display = '';
      groupPane.style.visibility = '';
    }
  }

  // One export model for every OJIP export (layout: website/ojip_export.py);
  // group statistics are computed by the shared builder from the Parameters sheet.
  try {
    const j = await postOjipExport(buildSingleExportModel(charts), 'xlsx');
    _downloadXlsxB64(j.xlsx_b64, j.filename);
  } catch (err) {
    console.error('[OJIP export] failed:', err);
    alert('Excel export failed: ' + err.message);
  } finally {
    link.style.pointerEvents = '';
    link.innerHTML = '<i class="fa fa-download"></i> Download .xlsx';
  }
}

// Download a workbook returned inline as base64 (server never stores result files).
function _downloadXlsxB64(b64, filename) {
  CyanoExport.saveBlob(new Blob([_b64ToBytes(b64)], {
    type: 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' }), filename);
}

// ── export to statistics page ─────────────────────────────────────────────
function exportToStatistics() {
  const assignedFiles = ojipData.files.filter(f => groups[f]);
  if (!assignedFiles.length) { alert('No files assigned to groups.'); return; }

  const allParams = _activeParamKeys();
  const header    = ['Group', 'Sample', ...allParams.map(p => PARAM_LABELS[p] || p)].join('\t');
  const rows      = assignedFiles.map(fname => {
    const vals = allParams.map(p => {
      const v = paramData[fname]?.[p];
      return v != null ? (typeof v === 'string' ? v : (isFinite(v) ? v.toFixed(6) : '')) : '';
    });
    return [groups[fname], fname, ...vals].join('\t');
  });

  sessionStorage.setItem('ojip_export', JSON.stringify({
    tsv:    [header, ...rows].join('\n'),
    source: 'OJIP Analyzer',
  }));
  window.open('/statistics', '_blank');
}

// ── remember fluorometer selection across sessions (localStorage) ─────────
document.addEventListener('DOMContentLoaded', () => {
  // File input label sync is already handled via updateFileList()
});

function _buildMethodsHtml(toolTitle, plainText) {
    var dateStr = new Date().toLocaleDateString('en-GB', { year: 'numeric', month: 'long', day: 'numeric' });
    var paragraphs = plainText.split(/\n\n+/).map(function(p) {
        return '<p>' + p.replace(/\n/g, '<br>') + '</p>';
    }).join('\n');
    return '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="UTF-8">\n<title>Methods Section \u2014 ' + toolTitle + '</title>\n<style>\n  body { font-family: "Times New Roman", Times, serif; font-size: 11pt; line-height: 1.7;\n         max-width: 740px; margin: 48px auto; color: #111; }\n  h1   { font-size: 1.25rem; margin-bottom: 0.15em; }\n  p    { margin: 0.4em 0 0.9em; text-align: justify; }\n  .meta { color: #555; font-size: 0.82rem; font-family: Arial, sans-serif;\n          border-bottom: 2px solid #333; padding-bottom: 0.5em; margin-bottom: 1.4em; }\n  .note { background: #fffbe6; border-left: 4px solid #f0ad4e; padding: 7px 12px;\n          font-size: 0.82rem; font-family: Arial, sans-serif; margin-top: 2.2em; line-height: 1.5; }\n</style>\n</head>\n<body>\n<h1>' + toolTitle + ' \u2014 Methods Section</h1>\n<div class="meta">Generated by CyanoTools\u00a0\u00b7\u00a0' + dateStr + '</div>\n' + paragraphs + '\n<div class="note"><strong>Note:</strong> This section was auto-generated from the active analysis settings at the time of export. Please verify all values and adapt the wording to the conventions of your target journal.</div>\n</body>\n</html>';
}

// ============================================================
// Methods section text generator
// ============================================================
function showOJIPMethodsModal() {
    if (!ojipData) { alert('Please analyze data first.'); return; }
    var ta = document.getElementById('ojip-methods-text-area');
    if (ta) ta.value = generateOJIPMethodsText();
    $('#ojip-methods-modal').modal('show');
}

function copyOJIPMethodsText() {
    var ta = document.getElementById('ojip-methods-text-area');
    if (!ta) return;
    ta.select();
    var btn = document.getElementById('ojip-methods-copy-btn');
    navigator.clipboard.writeText(ta.value).then(function() {
        if (!btn) return;
        var o = btn.innerHTML;
        btn.innerHTML = '<i class="fa fa-check mr-1"></i> Copied!';
        setTimeout(function() { btn.innerHTML = o; }, 1800);
    }).catch(function() { document.execCommand('copy'); });
}

function generateOJIPMethodsText() {
    var fluoroSel = document.getElementById('fluorometer');
    var fluoro = fluoroSel ? fluoroSel.options[fluoroSel.selectedIndex].text : 'fluorometer';

    var kr = ojipData.kr != null ? ojipData.kr :
             (document.getElementById('kr-display') ? document.getElementById('kr-display').textContent : '10');
    var fjTime = ojipData.fj_time_ms != null ? ojipData.fj_time_ms :
                 ((document.getElementById('FJ_time') || {}).value || '2.0');
    var fiTime = ojipData.fi_time_ms != null ? ojipData.fi_time_ms :
                 ((document.getElementById('FI_time') || {}).value || '30.0');

    var files = ojipData.files || [];
    var n = files.length;
    var fList = n <= 8 ? files.join(', ') : n + ' files';

    var gnames = Object.values(groups).filter(Boolean)
        .filter(function(v, i, a) { return a.indexOf(v) === i; });

    var lines = [];

    lines.push(
        'Fast chlorophyll fluorescence induction kinetics (OJIP transients) were measured using a ' + fluoro + '. ' +
        'Raw data files were analyzed using the OJIP Analyzer module of CyanoTools ' +
        '(https://www.cyano.tools/OJIP). ' +
        'A total of ' + n + ' transient' + (n !== 1 ? 's were' : ' was') + ' processed (' + fList + ').'
    );

    lines.push(
        'Fluorescence curves were reconstructed using cubic spline interpolation with a knot reduction ' +
        'factor kr\u202f=\u202f' + kr + '. The J and I phase timings were set at ' + fjTime + '\u202fms and ' +
        fiTime + '\u202fms, respectively.'
    );

    // FJ/FI detection methods (may differ per point)
    var fjDetect = document.getElementById('fj-detect-mode')?.value || 'd2_zero';
    var fiDetect = document.getElementById('fi-detect-mode')?.value || 'd2_zero';
    var _JOINT_LABELS = {
      d2_zero: 'The J and I inflection points were identified from the second derivative (D2) zero-crossings ' +
        '(negative\u2192positive transitions) of the fitted spline, corresponding to local minima of the first derivative (D1).',
      poly_inflect: 'The J and I inflection points were identified from local polynomial inflection points ' +
        '(D2=0, D3>0) fitted within the O\u2013J and J\u2013I search windows.',
      d2_min: 'The J and I inflection points were identified from the D2 minima (deepest second-derivative dips) ' +
        'within the O\u2013J and J\u2013I search windows.',
      fixed: 'Fixed J (' + fjTime + '\u202fms) and I (' + fiTime + '\u202fms) timings were used.',
    };
    var _PER_POINT_LABELS = {
      d2_zero: 'D2 zero-crossing (D1 minimum)',
      poly_inflect: 'polynomial inflection (D2=0, D3>0)',
      d2_min: 'D2 minimum (deepest D2 dip)',
      fixed: 'fixed timing',
    };
    if (fjDetect === fiDetect) {
      if (_JOINT_LABELS[fjDetect]) lines.push(_JOINT_LABELS[fjDetect]);
    } else {
      lines.push('The J inflection point was identified using ' +
        (_PER_POINT_LABELS[fjDetect] || fjDetect) + (fjDetect === 'fixed' ? ' (' + fjTime + '\u202fms)' : '') + '. ' +
        'The I inflection point was identified using ' +
        (_PER_POINT_LABELS[fiDetect] || fiDetect) + (fiDetect === 'fixed' ? ' (' + fiTime + '\u202fms)' : '') + '.');
    }

    lines.push(
        'JIP-test parameters were calculated according to the methodology of Strasser et al. (2000) and ' +
        'Tsimilli-Michael (2020): maximum quantum yield of PSII photochemistry ' +
        '(\u03c6P0\u202f=\u202fFv/Fm\u202f=\u202f(FM\u202f\u2212\u202fFO)/FM), efficiency of QA\u207b\u202f\u2192\u202fPQ ' +
        'electron transfer (\u03c8E0\u202f=\u202f1\u202f\u2212\u202fVJ), quantum yield of electron transport ' +
        '(\u03c6E0\u202f=\u202f\u03c6P0\u202f\u00d7\u202f\u03c8E0), absorbed energy flux per active reaction ' +
        'centre (ABS/RC), trapped energy flux (TR0/RC), electron transport flux (ET0/RC), dissipated energy flux ' +
        '(DI0/RC), and the performance index on absorption basis (PI_abs).'
    );

    // Q point / early S — include when data has post-peak results
    var hasPQS = false;
    var kv0 = ojipData.key_values && ojipData.files && ojipData.files.length > 0
        ? ojipData.key_values[ojipData.files[0]] : null;
    if (kv0 && kv0.F_earlyS != null) hasPQS = true;
    if (!hasPQS && mcIsActive && paramMatrix) {
        for (var pi = 0; pi < paramMatrix.length; pi++) {
            if (paramMatrix[pi] && paramMatrix[pi].F_earlyS != null) { hasPQS = true; break; }
        }
    }
    if (hasPQS) {
        var sMode = document.getElementById('s-point-mode')?.value || 'd2_min';
        var qDesc;
        if (sMode === 'auto') {
            qDesc = 'The Q point (Fratamico et al. 2016, Photosynth Res 128:271\u2013285) was identified as the first ' +
                'local minimum (D1 zero-crossing) in the post-P decline of the spline reconstruction; when no minimum ' +
                'was detected, the D2 minimum (deepest second-derivative dip) was used as a fallback.';
        } else if (sMode === 'local_min') {
            qDesc = 'The Q point (Fratamico et al. 2016, Photosynth Res 128:271\u2013285) was identified as the absolute ' +
                'fluorescence minimum in the post-P window of the spline reconstruction; when the minimum coincided ' +
                'with the recording endpoint, the D2 minimum (deepest second-derivative dip) was used as a fallback.';
        } else if (sMode === 'd2_zero') {
            qDesc = 'The Q point (Fratamico et al. 2016, Photosynth Res 128:271\u2013285) was identified as the D2 zero-crossing ' +
                '(neg \u2192 pos, true inflection) after the deepest D2 minimum in the post-P decline of the spline reconstruction.';
        } else {
            qDesc = 'The Q point (Fratamico et al. 2016, Photosynth Res 128:271\u2013285) was identified as the D2 minimum ' +
                '(deepest second-derivative dip) in the post-P decline of the spline reconstruction.';
        }
        lines.push(qDesc + ' The early S level was taken as the last measured data point (proxy for the classical ' +
            'semi-steady-state S, which typically occurs at 15\u201360\u202fs). Both the P\u2013Q and P\u2013early\u202fS transitions ' +
            'were characterized by slope, amplitude, and relative amplitude (normalized to variable fluorescence FV).');
    }

    if (gnames.length >= 2) {
        lines.push(
            'Samples were organized into ' + gnames.length + ' experimental group' +
            (gnames.length !== 1 ? 's' : '') + ' (' + gnames.join(', ') + '). ' +
            'Group means\u202f\u00b1\u202fstandard deviations were calculated for all JIP-test parameters.'
        );
    }

    return lines.join('\n\n');
}

// ── Annotation tab integration ────────────────────────────────────────────────
// Called by the "Populate annotation grid" button in the Annotation tab.
// Collects already-computed OJIP results from memory and POSTs them to
// /api/fluorescence_annotation/ingest_from_ojip (no file re-upload needed).
function populateAnnotationFromOJIP() {
    if (typeof ANN === 'undefined') return;

    // ── Multi-curve mode: build payload from paramMatrix ──
    if (mcIsActive && paramMatrix) {
        var mcFiles = [];
        var mcKeyValues = {};
        var mcParamData = {};
        for (var i = 0; i < paramMatrix.length; i++) {
            var r = paramMatrix[i];
            if (!r || r.error) continue;
            mcFiles.push(r.name);
            mcKeyValues[r.name] = {
                F0: r.F0, FM: r.FM, FK: r.FK, F50: r.F50,
                FJ: r.FJ, FI: r.FI,
                FJ_time_user_ms: r.FJ_time_user_ms,
                FI_time_user_ms: r.FI_time_user_ms,
            };
            mcParamData[r.name] = {};
            var pKeys = Object.keys(PARAM_GROUPS).flatMap(function(g) { return PARAM_GROUPS[g]; });
            for (var k = 0; k < pKeys.length; k++) {
                if (r[pKeys[k]] != null) mcParamData[r.name][pKeys[k]] = r[pKeys[k]];
            }
        }
        var mcPayload = {
            ojip_results: {
                files:       mcFiles,
                fluorometer: mcDataset.fluorometer || null,
                fj_time_ms:  parseFloat(document.getElementById('FJ_time').value) || 2.0,
                fi_time_ms:  parseFloat(document.getElementById('FI_time').value) || 30.0,
                key_values:  mcKeyValues,
                param_data:  mcParamData,
                time_raw_ms: [],
                curves:      {},
                multi_curve_source: mcDataset.filename,
                instrument_meta: mcDataset.instrumentMeta || {},
            },
            tier_json: ANN.collectTiers(),
        };
        // Cache raw curve data now (while mcDataset is available) for bundle download later.
        // This avoids fragile lookups at download time.
        var cachedCurves = {};
        for (var ci = 0; ci < paramMatrix.length; ci++) {
            var cr = paramMatrix[ci];
            if (!cr || cr.error) continue;
            var origIdx = typeof MC.slotToIndex === 'function' ? MC.slotToIndex(ci) : ci;
            var cObj = mcDataset.curves.find(function(x) { return x.index === origIdx; });
            if (cObj) cachedCurves[cr.name] = Array.from(cObj.values);
        }
        window._mcCurvesForBundle = {
            files: mcFiles.slice(),
            time_raw_ms: (mcDataset.excelMeta || mcDataset.fluorometer === 'PlantECG')
                ? Array.from(mcDataset.timeUs)
                : Array.from(mcDataset.timeUs).map(function(t) { return t * 0.001; }),
            curves_raw: cachedCurves,
        };

        ANN.ingestFromOJIP(mcPayload);
        return;
    }

    // ── Single-file mode (original path) ──
    if (!ojipData || !ojipData.files || !ojipData.files.length) {
        var eb = document.getElementById('ann-error-banner');
        if (eb) { eb.textContent = 'Run OJIP analysis first, then come back here.'; eb.classList.remove('d-none'); }
        return;
    }

    var payload = {
        ojip_results: {
            files:       ojipData.files,
            fluorometer: ojipData.fluorometer || null,
            fj_time_ms:  ojipData.fj_time_ms  || 2.0,
            fi_time_ms:  ojipData.fi_time_ms  || 30.0,
            key_values:  ojipData.key_values  || {},
            param_data:  window.paramData     || {},
            time_raw_ms: ojipData.time_raw_ms || [],
            curves:      ojipData.curves      || {},
        },
        tier_json: ANN.collectTiers(),
    };

    ANN.ingestFromOJIP(payload);
}

// ── Batch export as ZIP ───────────────────────────────────────────────────

const _BE_INDIV_LIMIT = 100; // warning threshold for large-batch export
const _BE_CURVE_IDS = ['be-raw', 'be-shifted-f0', 'be-shifted-fm', 'be-double-norm'];
const _BE_DIAG_IDS  = ['be-reconstructed', 'be-d1', 'be-d2', 'be-d3', 'be-residuals'];
const _BE_ALL_IDS   = [..._BE_CURVE_IDS, ..._BE_DIAG_IDS];

function showBatchExportModal() {
  _updateBatchExportEstimate();
  _BE_ALL_IDS.forEach(id => {
    const el = document.getElementById(id);
    if (el) el.onchange = _updateBatchExportEstimate;
  });
  $('#batchExportModal').modal('show');
}

function _updateBatchExportEstimate() {
  const el = document.getElementById('be-file-estimate');
  if (!el || !paramMatrix) return;
  const valid = paramMatrix.filter(r => r && !r.error);
  const nCurves = valid.length;
  const nParamOpts = document.getElementById('mc-param-picker')?.options.length || 0;
  let nPanels = 0;
  document.querySelectorAll('canvas[id^="mc-panel-"]').forEach(() => nPanels++);
  const nCompare = document.getElementById('mc-compare-chart') ? 1 : 0;
  const nAggregate = document.getElementById('mc-aggregate-chart') ? 1 : 0;
  let count = 1 + nParamOpts + nPanels + nCompare + nAggregate;
  const nChecked = _BE_ALL_IDS.filter(id => document.getElementById(id)?.checked).length;
  count += nCurves * nChecked;
  let txt = `Estimated: ~${count} files for ${nCurves} curves.`;
  if (nChecked > 0) {
    const nCached = valid.filter(r => mcDetailCache[r.slot]?.curves).length;
    const nUncached = nCurves - nCached;
    if (nUncached > 0) {
      txt += ` ${nUncached} curve(s) will be computed during export.`;
    }
    if (nCurves > _BE_INDIV_LIMIT) {
      txt += ' \u26A0 Large dataset \u2014 export may take a while.';
    }
  }
  el.textContent = txt;
}

// ── Client-side Canvas 2D rendering for batch export ──────────────────
const _PLOT_W = 480, _PLOT_H = 288;
const _MARGIN = { top: 30, right: 12, bottom: 40, left: 55 };
const _DRAW_W = _PLOT_W - _MARGIN.left - _MARGIN.right;   // 413
const _DRAW_H = _PLOT_H - _MARGIN.top  - _MARGIN.bottom;  // 218

function _safeZipName(name) {
  let s = String(name).replace(/[<>:"/\\|?*]/g, '_').trim();
  while (s.startsWith('.')) s = s.slice(1);
  while (s.endsWith('.'))   s = s.slice(0, -1);
  return s || 'unnamed';
}

function _niceLinearTicks(min, max, targetCount) {
  const range = max - min;
  if (range <= 0) return [min];
  const rawStep = range / targetCount;
  const mag = Math.pow(10, Math.floor(Math.log10(rawStep)));
  const norm = rawStep / mag;
  let step;
  if (norm <= 1.5)      step = 1 * mag;
  else if (norm <= 3.5) step = 2 * mag;
  else if (norm <= 7.5) step = 5 * mag;
  else                  step = 10 * mag;
  const start = Math.ceil(min / step) * step;
  const ticks = [];
  for (let v = start; v <= max + step * 0.01; v += step) ticks.push(v);
  return ticks;
}

function _fmtTick(val) {
  if (val === 0) return '0';
  const abs = Math.abs(val);
  if (abs >= 1000)  return val.toPrecision(3);
  if (abs >= 1)     return val.toPrecision(3);
  if (abs >= 0.01)  return val.toFixed(3);
  return val.toExponential(1);
}

function _drawLogXAxis(ctx, logMin, logMax, toX) {
  ctx.fillStyle = '#333'; ctx.strokeStyle = '#333';
  ctx.font = '9px sans-serif'; ctx.textAlign = 'center'; ctx.lineWidth = 0.5;
  const bottom = _MARGIN.top + _DRAW_H;
  const pMin = Math.floor(logMin), pMax = Math.ceil(logMax);
  for (let p = pMin; p <= pMax; p++) {
    const px = toX(Math.pow(10, p));
    if (px < _MARGIN.left - 1 || px > _MARGIN.left + _DRAW_W + 1) continue;
    ctx.beginPath(); ctx.moveTo(px, bottom); ctx.lineTo(px, bottom + 5); ctx.stroke();
    let label;
    if (p >= 0 && p <= 4) label = String(Math.pow(10, p));
    else if (p < 0 && p >= -3) label = Math.pow(10, p).toFixed(-p);
    else label = '1e' + p;
    ctx.fillText(label, px, bottom + 15);
  }
  for (let p = pMin; p < pMax; p++) {
    for (const sub of [2, 3, 5]) {
      const tVal = sub * Math.pow(10, p);
      const lg = Math.log10(tVal);
      if (lg < logMin || lg > logMax) continue;
      const px = toX(tVal);
      ctx.beginPath(); ctx.moveTo(px, bottom); ctx.lineTo(px, bottom + 3); ctx.stroke();
    }
  }
}

function _drawLinearYAxis(ctx, yMin, yMax, toY) {
  ctx.fillStyle = '#333'; ctx.strokeStyle = '#333';
  ctx.font = '9px sans-serif'; ctx.textAlign = 'right'; ctx.lineWidth = 0.5;
  const ticks = _niceLinearTicks(yMin, yMax, 5);
  for (const val of ticks) {
    const py = toY(val);
    if (py < _MARGIN.top - 1 || py > _MARGIN.top + _DRAW_H + 1) continue;
    ctx.beginPath(); ctx.moveTo(_MARGIN.left, py); ctx.lineTo(_MARGIN.left - 5, py); ctx.stroke();
    ctx.save(); ctx.strokeStyle = '#e0e0e0'; ctx.lineWidth = 0.3;
    ctx.beginPath(); ctx.moveTo(_MARGIN.left, py); ctx.lineTo(_MARGIN.left + _DRAW_W, py); ctx.stroke();
    ctx.restore();
    ctx.fillText(_fmtTick(val), _MARGIN.left - 7, py + 3);
  }
}

function _drawMarker(ctx, px, py, shape, color, size, hollow) {
  const h = size / 2;
  ctx.beginPath();
  if (shape === 'triangle')    { ctx.moveTo(px, py - h); ctx.lineTo(px - h, py + h); ctx.lineTo(px + h, py + h); ctx.closePath(); }
  else if (shape === 'diamond') { ctx.moveTo(px, py - h); ctx.lineTo(px + h, py); ctx.lineTo(px, py + h); ctx.lineTo(px - h, py); ctx.closePath(); }
  else if (shape === 'circle') { ctx.arc(px, py, h, 0, 2 * Math.PI); }
  else if (shape === 'star') {
    for (let i = 0; i < 5; i++) {
      const a = i * 2 * Math.PI / 5 - Math.PI / 2;
      const ra = i * 2 * Math.PI / 5 - Math.PI / 2 + Math.PI / 5;
      if (i === 0) ctx.moveTo(px + h * Math.cos(a), py + h * Math.sin(a));
      else ctx.lineTo(px + h * Math.cos(a), py + h * Math.sin(a));
      ctx.lineTo(px + h * 0.4 * Math.cos(ra), py + h * 0.4 * Math.sin(ra));
    }
    ctx.closePath();
  }
  else { ctx.rect(px - h, py - h, size, size); }
  if (hollow) {
    ctx.strokeStyle = color; ctx.lineWidth = 1.5; ctx.stroke();
  } else {
    ctx.fillStyle = color; ctx.fill();
  }
}

function _drawLegend(ctx, markerEntries, overlayLabel, mainLabel, position) {
  const entries = [];
  if (mainLabel)    entries.push({ type: 'dot', color: '#0000ff', label: mainLabel });
  if (overlayLabel) entries.push({ type: 'line', color: '#ff0000', label: overlayLabel });
  for (const m of markerEntries) entries.push({ type: 'marker', ...m });
  if (!entries.length) return;
  const lineH = 14, padX = 6, padY = 4;
  ctx.font = '9px sans-serif';
  const maxW = Math.max(...entries.map(e => ctx.measureText(e.label).width)) + 24;
  const boxW = maxW + 2 * padX, boxH = entries.length * lineH + 2 * padY;
  const bx = _MARGIN.left + _DRAW_W - boxW - 6;
  const by = position === 'bottom-right'
    ? _MARGIN.top + _DRAW_H - boxH - 6
    : _MARGIN.top + 6;
  ctx.fillStyle = 'rgba(255,255,255,0.85)'; ctx.fillRect(bx, by, boxW, boxH);
  ctx.strokeStyle = '#ccc'; ctx.lineWidth = 0.5; ctx.strokeRect(bx, by, boxW, boxH);
  ctx.textAlign = 'left';
  for (let i = 0; i < entries.length; i++) {
    const e = entries[i], ey = by + padY + i * lineH + lineH / 2, ex = bx + padX;
    if (e.type === 'line') {
      ctx.strokeStyle = e.color; ctx.lineWidth = 1.2;
      ctx.beginPath(); ctx.moveTo(ex, ey); ctx.lineTo(ex + 14, ey); ctx.stroke();
    } else if (e.type === 'dot') {
      ctx.fillStyle = e.color; ctx.globalAlpha = 0.5;
      ctx.beginPath(); ctx.arc(ex + 7, ey, 2, 0, 2 * Math.PI); ctx.fill();
      ctx.globalAlpha = 1;
    } else if (e.type === 'marker') {
      _drawMarker(ctx, ex + 7, ey, e.shape, e.color, 7, e.hollow);
    }
    ctx.fillStyle = '#333'; ctx.fillText(e.label, ex + 18, ey + 3);
  }
}

/**
 * Render one OJIP plot onto an offscreen canvas. Returns base64 PNG (no prefix).
 * cfg: { timeMs, yData, title, lineColor, lineWidth,
 *        lineStyle?, dotSize?, dotAlpha?, yLabel?, hlineZero?,
 *        overlay?: {timeMs, yData, color, lineWidth, label},
 *        kv?, interpolateMarkers? }
 */
function _renderOjipPlot(ctx, cfg) {
  const canvas = ctx.canvas;
  ctx.fillStyle = '#ffffff'; ctx.fillRect(0, 0, _PLOT_W, _PLOT_H);

  // Filter positive times
  const tArr = [], yArr = [];
  for (let i = 0; i < cfg.timeMs.length; i++) {
    if (cfg.timeMs[i] > 0 && isFinite(cfg.yData[i])) { tArr.push(cfg.timeMs[i]); yArr.push(cfg.yData[i]); }
  }
  if (!tArr.length) {
    ctx.fillStyle = '#666'; ctx.font = '11px sans-serif'; ctx.textAlign = 'center';
    ctx.fillText(cfg.title || 'No data', _PLOT_W / 2, _PLOT_H / 2);
    return canvas.toDataURL('image/png').split(',')[1];
  }

  // Ranges
  let logMin = Infinity, logMax = -Infinity;
  for (const t of tArr) { const lg = Math.log10(t); if (lg < logMin) logMin = lg; if (lg > logMax) logMax = lg; }
  const logRange = logMax > logMin ? logMax - logMin : 1;

  let yMin = Infinity, yMax = -Infinity;
  for (const y of yArr) { if (y < yMin) yMin = y; if (y > yMax) yMax = y; }
  if (cfg.overlay) {
    for (const y of cfg.overlay.yData) { if (isFinite(y)) { if (y < yMin) yMin = y; if (y > yMax) yMax = y; } }
  }
  const yPad = (yMax - yMin) * 0.05 || 0.1;
  yMin -= yPad; yMax += yPad;
  const yRange = yMax - yMin;

  const toX = (tMs) => _MARGIN.left + ((Math.log10(tMs) - logMin) / logRange) * _DRAW_W;
  const toY = (yVal) => _MARGIN.top + (1 - (yVal - yMin) / yRange) * _DRAW_H;

  // Axes border
  ctx.strokeStyle = '#333'; ctx.lineWidth = 1;
  ctx.strokeRect(_MARGIN.left, _MARGIN.top, _DRAW_W, _DRAW_H);
  _drawLogXAxis(ctx, logMin, logMax, toX);
  _drawLinearYAxis(ctx, yMin, yMax, toY);

  // Zero line
  if (cfg.hlineZero && yMin < 0 && yMax > 0) {
    ctx.save(); ctx.setLineDash([4, 3]); ctx.strokeStyle = 'grey'; ctx.lineWidth = 0.5;
    ctx.beginPath(); const y0 = toY(0); ctx.moveTo(_MARGIN.left, y0); ctx.lineTo(_MARGIN.left + _DRAW_W, y0); ctx.stroke();
    ctx.restore();
  }

  // Clip to plot area
  ctx.save(); ctx.beginPath(); ctx.rect(_MARGIN.left, _MARGIN.top, _DRAW_W, _DRAW_H); ctx.clip();

  // Main data
  if (cfg.lineStyle === 'dot') {
    ctx.fillStyle = cfg.lineColor; ctx.globalAlpha = cfg.dotAlpha || 0.5;
    for (let i = 0; i < tArr.length; i++) { ctx.beginPath(); ctx.arc(toX(tArr[i]), toY(yArr[i]), cfg.dotSize || 2, 0, 2 * Math.PI); ctx.fill(); }
    ctx.globalAlpha = 1;
  } else if (cfg.lineWidth > 0) {
    ctx.strokeStyle = cfg.lineColor; ctx.lineWidth = cfg.lineWidth;
    ctx.beginPath(); ctx.moveTo(toX(tArr[0]), toY(yArr[0]));
    for (let i = 1; i < tArr.length; i++) ctx.lineTo(toX(tArr[i]), toY(yArr[i]));
    ctx.stroke();
  }

  // Overlay (fitted line on diagnostic plot)
  if (cfg.overlay) {
    const ot = cfg.overlay.timeMs, oy = cfg.overlay.yData;
    ctx.strokeStyle = cfg.overlay.color; ctx.lineWidth = cfg.overlay.lineWidth;
    ctx.beginPath(); let started = false;
    for (let i = 0; i < ot.length; i++) {
      if (ot[i] > 0 && isFinite(oy[i])) {
        if (!started) { ctx.moveTo(toX(ot[i]), toY(oy[i])); started = true; }
        else ctx.lineTo(toX(ot[i]), toY(oy[i]));
      }
    }
    ctx.stroke();
  }

  // FJ/FI/FP markers
  const legendMarkers = [];
  if (cfg.kv) {
    const markers = [
      { phase: 'FJ', shape: 'triangle', color: '#e6550d', label: 'J' },
      { phase: 'FI', shape: 'diamond',  color: '#31a354', label: 'I' },
      { phase: 'FP', shape: 'square',   color: '#756bb1', label: 'P' },
    ];
    // Always interpolate markers on the displayed curve so they sit on the
    // actual line regardless of normalisation (raw / shifted_F0 / double_norm…).
    // For reconstructed plots, prefer the overlay (fitted) curve.
    const interpT = cfg.overlay ? cfg.overlay.timeMs.filter(t => t > 0) : tArr;
    const interpY = cfg.overlay
      ? cfg.overlay.yData.filter((_, i) => cfg.overlay.timeMs[i] > 0) : yArr;
    for (const m of markers) {
      // Use user/fixed timing for FJ/FI, fall back to detected
      const tvUser  = cfg.kv[m.phase + '_time_user_ms'];
      const tvDeriv = cfg.kv[m.phase + '_time_deriv_ms'];
      const tv = (m.phase === 'FP') ? tvDeriv : (tvUser ?? tvDeriv);
      if (tv == null || tv <= 0) continue;
      const fv = interpAt(interpT, interpY, tv);
      if (fv == null || !isFinite(fv)) continue;
      _drawMarker(ctx, toX(tv), toY(fv), m.shape, m.color, 8);
      legendMarkers.push({ shape: m.shape, color: m.color, label: m.label });
    }
    // Q marker (● circle, red) — only when Q was detected
    const fqT = cfg.kv.FQ_time_ms;
    const fqRef = cfg.kv.FQ_ref;
    if (fqT != null && fqT > 0 && fqRef) {
      const fqFv = interpAt(interpT, interpY, fqT);
      if (fqFv != null && isFinite(fqFv)) {
        _drawMarker(ctx, toX(fqT), toY(fqFv), 'circle', '#d62728', 8);
        legendMarkers.push({ shape: 'circle', color: '#d62728', label: 'Q' });
      }
    }
    // Early S marker (★ star, teal) — always shown
    const esT = cfg.kv.F_earlyS_time_ms;
    if (esT != null && esT > 0) {
      const esFv = interpAt(interpT, interpY, esT);
      if (esFv != null && isFinite(esFv)) {
        _drawMarker(ctx, toX(esT), toY(esFv), 'star', '#17becf', 9);
        legendMarkers.push({ shape: 'star', color: '#17becf', label: 'eS' });
      }
    }
  }
  ctx.restore(); // unclip

  // Title
  ctx.fillStyle = '#333'; ctx.font = 'bold 11px sans-serif'; ctx.textAlign = 'center';
  ctx.fillText(cfg.title || '', _PLOT_W / 2, 16);
  // Axis labels
  ctx.font = '10px sans-serif'; ctx.textAlign = 'center';
  ctx.fillText('Time (ms)', _MARGIN.left + _DRAW_W / 2, _PLOT_H - 4);
  ctx.save(); ctx.translate(12, _MARGIN.top + _DRAW_H / 2); ctx.rotate(-Math.PI / 2);
  ctx.fillText(cfg.yLabel || 'Fluorescence', 0, 0); ctx.restore();

  // Legend
  if (legendMarkers.length > 0 || cfg.overlay?.label) {
    _drawLegend(ctx, legendMarkers, cfg.overlay?.label,
                cfg.lineStyle === 'dot' ? 'Measured' : null,
                cfg.legendPosition);
  }

  return canvas.toDataURL('image/png').split(',')[1];
}

/**
 * Render all selected plot types for one curve. Returns [{path, b64}].
 */
function _renderCurvePngs(ctx, name, detail, inclPlots) {
  const safe = _safeZipName(name);
  const results = [];
  const timeRaw = detail.time_raw_ms || [];
  const timeLog = detail.time_log_ms || [];
  const curves = detail.curves || {};
  const kv = detail.key_values || null;

  const curveTypes = [
    ['raw', 'Raw', 'Raw'], ['shifted_F0', 'Shifted F\u2080', 'ShiftF0'],
    ['shifted_FM', 'Shifted F\u2098', 'ShiftFM'], ['double_norm', 'Double normalised', 'DblNorm'],
  ];
  for (const [normKey, label, suffix] of curveTypes) {
    if (!inclPlots[normKey] || !curves[normKey] || !timeRaw.length) continue;
    const b64 = _renderOjipPlot(ctx, {
      timeMs: timeRaw, yData: curves[normKey],
      title: name + ' \u2014 ' + label, lineColor: '#0000ff', lineWidth: 1,
      yLabel: 'Fluorescence', kv, interpolateMarkers: false,
    });
    results.push({ path: normKey + '/' + safe + '_' + suffix + '.png', b64 });
  }

  if (inclPlots.reconstructed) {
    const recon = curves.reconstructed, dnorm = curves.double_norm;
    if (recon && timeLog.length) {
      const b64 = _renderOjipPlot(ctx, {
        timeMs: timeRaw.length ? timeRaw : timeLog,
        yData: dnorm || [], title: name,
        lineColor: '#0000ff', lineWidth: 0, lineStyle: 'dot', dotSize: 2, dotAlpha: 0.5,
        yLabel: 'Fluorescence (double norm.)', kv, interpolateMarkers: true,
        legendPosition: 'bottom-right',
        overlay: { timeMs: timeLog, yData: recon, color: '#ff0000', lineWidth: 1.2, label: 'Fitted' },
      });
      results.push({ path: 'reconstructed/' + safe + '_Recon.png', b64 });
    }
  }

  if (inclPlots.d1) {
    const d1 = curves.d1;
    if (d1 && timeLog.length) {
      const b64 = _renderOjipPlot(ctx, {
        timeMs: timeLog, yData: d1, title: name,
        lineColor: '#008000', lineWidth: 1, yLabel: 'D1 (1st derivative)',
        hlineZero: true, kv, interpolateMarkers: true,
      });
      results.push({ path: 'd1/' + safe + '_D1.png', b64 });
    }
  }

  if (inclPlots.d2) {
    const d2 = curves.d2_smooth || curves.d2;
    if (d2 && timeLog.length) {
      const b64 = _renderOjipPlot(ctx, {
        timeMs: timeLog, yData: d2, title: name,
        lineColor: '#008000', lineWidth: 1, yLabel: 'D2 (2nd derivative)',
        hlineZero: true, kv, interpolateMarkers: true,
      });
      results.push({ path: 'd2/' + safe + '_D2.png', b64 });
    }
  }

  if (inclPlots.d3) {
    const d3 = curves.d3_smooth || curves.d3;
    if (d3 && timeLog.length) {
      const b64 = _renderOjipPlot(ctx, {
        timeMs: timeLog, yData: d3, title: name,
        lineColor: '#008000', lineWidth: 1, yLabel: 'D3 (3rd derivative)',
        hlineZero: true, kv, interpolateMarkers: true,
      });
      results.push({ path: 'd3/' + safe + '_D3.png', b64 });
    }
  }

  if (inclPlots.residuals) {
    const resid = curves.residuals;
    if (resid && timeRaw.length) {
      const b64 = _renderOjipPlot(ctx, {
        timeMs: timeRaw, yData: resid, title: name,
        lineColor: '#008000', lineWidth: 1, yLabel: 'Residuals',
        hlineZero: true, kv, interpolateMarkers: true,
      });
      results.push({ path: 'residuals/' + safe + '_Residuals.png', b64 });
    }
  }

  return results;
}

function _collectMethodInfo() {
  const fitMethod  = document.getElementById('fit-method-sel')?.value || 'logspline';
  const kr         = parseInt(document.getElementById('kr_input').value) || 10;
  const knotPlace  = document.getElementById('knot-placement-sel')?.value || 'hybrid';
  const fjTime     = parseFloat(document.getElementById('FJ_time').value) || 2.0;
  const fiTime     = parseFloat(document.getElementById('FI_time').value) || 30.0;
  const trimFirst  = parseInt(document.getElementById('trim-first-input')?.value) || 0;
  const trimLast   = parseInt(document.getElementById('trim-last-input')?.value) || 0;
  const bgMode     = document.getElementById('bg-mode-sel')?.value || 'auto';
  const bgN        = parseInt(document.getElementById('bg-n-input')?.value) || 1;
  const f0Source   = document.getElementById('f0-source-sel')?.value || 'instrument';
  const f0TimeRaw  = parseFloat(document.getElementById('f0-time-input')?.value);
  const f0Time     = (f0TimeRaw > 0) ? f0TimeRaw : null;
  const densify    = _buildOjDensifyPayload();
  return {
    fluorometer:      mcDataset?.fluorometer || '',
    fit_method:       fitMethod,
    knots_reduction:  kr,
    knot_placement:   knotPlace,
    FJ_time_ms:       fjTime,
    FI_time_ms:       fiTime,
    trim_first:       trimFirst,
    trim_last:        trimLast,
    background_mode:  bgMode,
    background_n:     bgN,
    f0_source:        f0Source,
    f0_time_ms:       f0Time,
    oj_densify:       densify.oj_densify,
    oj_model:         densify.oj_model,
    oj_model_params:  densify.oj_model_params,
    total_curves:     paramMatrix ? paramMatrix.filter(r => r && !r.error).length : 0,
    fjfi_mode:        fjfiMode,  // 'default' or 'auto'
    deriv_timing_count: paramMatrix
      ? paramMatrix.filter(r => r && !r.error && r.deriv_timing_used).length : 0,
    s_point_mode:     document.getElementById('s-point-mode')?.value || 'd2_min',
    p_point_mode:     document.getElementById('p-point-mode')?.value || 'd2_min',
    fj_detect_mode:   document.getElementById('fj-detect-mode')?.value || 'd2_zero',
    fi_detect_mode:   document.getElementById('fi-detect-mode')?.value || 'd2_zero',
    fj_fallback_ms:   parseFloat(document.getElementById('fj-fallback-time')?.value) || 2.0,
    fi_fallback_ms:   parseFloat(document.getElementById('fi-fallback-time')?.value) || 30.0,
    fj_logdec:        parseFloat(document.getElementById('fj-logdec')?.value) || 0.3,
    fi_logdec:        parseFloat(document.getElementById('fi-logdec')?.value) || 0.3,
    fp_expected_ms:   parseFloat(document.getElementById('fp-expected')?.value) || 316.0,
    fp_logdec:        parseFloat(document.getElementById('fp-logdec')?.value) || 0.5,
    fq_expected_ms:   parseFloat(document.getElementById('fq-expected')?.value) || 1500.0,
    fq_logdec:        parseFloat(document.getElementById('fq-logdec')?.value) || 0.3,
    value_readout:    _valueReadout(),
    allow_missing:    _allowMissing(),
  };
}

function _formatMethodInfoText(mi) {
  const METHOD_NAMES = {
    logspline: 'Log-time spline (quintic, analytic D2/D3)',
    spline: 'Standard LSQ spline (linear, numeric D2)',
    pchip: 'PCHIP (monotone piecewise cubic)',
    polynomial: 'Polynomial inflection (Akinyemi et al. 2023)',
    d1_minima: 'D1 local minima',
    three_exp: '3-Exponential decomposition (Boisvert et al. 2006)',
    piecewise: 'Piecewise-linear breakpoints',
    gaussian_d1: 'Gaussian D1 deconvolution',
  };
  const SPLINE_METHODS = new Set(['logspline', 'spline', 'pchip']);
  const fm = mi.fit_method || 'logspline';
  const lines = [
    'OJIP Batch Export \u2014 Analysis Method Summary',
    '='.repeat(46), '',
    'Instrument:             ' + (mi.fluorometer || '\u2014'),
    'Total curves:           ' + (mi.total_curves || '\u2014'), '',
    '\u2014 Curve fitting \u2014',
    'Fitting method:         ' + (METHOD_NAMES[fm] || fm),
  ];
  const FJFI_MODE_LABELS = {
    d2_zero: 'D2 zero-crossing (D1 minimum)',
    poly_inflect: 'Polynomial inflection (D2=0, D3>0)',
    d2_min: 'D2 minimum (deepest D2 dip)',
    fixed: 'Fixed timing',
  };
  const fjDetMode = mi.fj_detect_mode || mi.fjfi_detect_mode || 'd2_zero';
  const fiDetMode = mi.fi_detect_mode || mi.fjfi_detect_mode || 'd2_zero';
  if (SPLINE_METHODS.has(fm)) {
    if (fjDetMode === fiDetMode) {
      lines.push('FJ / FI detection:      ' + (FJFI_MODE_LABELS[fjDetMode] || fjDetMode));
    } else {
      lines.push('FJ detection:           ' + (FJFI_MODE_LABELS[fjDetMode] || fjDetMode));
      lines.push('FI detection:           ' + (FJFI_MODE_LABELS[fiDetMode] || fiDetMode));
    }
  } else {
    lines.push('FJ / FI detection:      Method-specific (reconstruction via log-time spline)');
  }
  lines.push(
    'Knot reduction (kr):    ' + (mi.knots_reduction || '\u2014'),
    'Knot placement:         ' + (mi.knot_placement || '\u2014'),
    'FJ timing:              ' + (mi.FJ_time_ms || 2) + ' ms',
    'FI timing:              ' + (mi.FI_time_ms || 30) + ' ms',
  );
  const VALUE_READOUT_LABELS = {
    interp:        'Measured curve — interpolated at t',
    nearest:       'Measured curve — nearest sample',
    reconstructed: 'Reconstructed (spline) curve',
  };
  const vr = mi.value_readout || 'interp';
  lines.push('F value interpolation:       ' + (VALUE_READOUT_LABELS[vr] || vr)
    + '  (F50, FK, FJ, FI)');
  const fjFb = mi.fj_fallback_ms || mi.FJ_time_ms || 2;
  const fiFb = mi.fi_fallback_ms || mi.FI_time_ms || 30;
  const fjLd = mi.fj_logdec || 0.3;
  const fiLd = mi.fi_logdec || 0.3;
  if (fjDetMode !== 'fixed') {
    const lo = (fjFb / Math.pow(10, fjLd)).toFixed(1);
    const hi = (fjFb * Math.pow(10, fjLd)).toFixed(1);
    lines.push('FJ fallback:            ' + fjFb + ' ms  (search: \u00B1' + fjLd + ' log-dec \u2192 ' + lo + ' \u2013 ' + hi + ' ms)');
  }
  if (fiDetMode !== 'fixed') {
    const lo = (fiFb / Math.pow(10, fiLd)).toFixed(1);
    const hi = (fiFb * Math.pow(10, fiLd)).toFixed(1);
    lines.push('FI fallback:            ' + fiFb + ' ms  (search: \u00B1' + fiLd + ' log-dec \u2192 ' + lo + ' \u2013 ' + hi + ' ms)');
  }
  const anyAuto = fjDetMode !== 'fixed' || fiDetMode !== 'fixed';
  if (anyAuto) {
    const modeDesc = fjDetMode === fiDetMode
      ? (FJFI_MODE_LABELS[fjDetMode] || fjDetMode)
      : 'FJ: ' + (FJFI_MODE_LABELS[fjDetMode] || fjDetMode) + ', FI: ' + (FJFI_MODE_LABELS[fiDetMode] || fiDetMode);
    lines.push('FJ/FI for JIP params:   Auto-detected (' + modeDesc + ')');
    if (mi.total_curves > 0) {
      const fallback = mi.total_curves - mi.deriv_timing_count;
      lines.push('  Auto-detected:        ' + mi.deriv_timing_count + '/' + mi.total_curves + ' curves'
        + (fallback > 0 ? ' (' + fallback + ' fell back to fixed ' + fjFb + '/' + fiFb + ' ms)' : ''));
    }
  } else {
    lines.push('FJ/FI for JIP params:   Fixed (' + fjFb + ' / ' + fiFb + ' ms)');
  }
  if (mi.trim_first || mi.trim_last)
    lines.push('Trim:                   first ' + (mi.trim_first||0) + ', last ' + (mi.trim_last||0) + ' points');
  if (mi.f0_time_ms && mi.f0_time_ms > 0)
    lines.push('F0 timing override:     ' + mi.f0_time_ms + ' ms');
  lines.push('', '\u2014 Background / F0 \u2014',
    'Background mode:        ' + (mi.background_mode || '\u2014'),
    'Background points (n):  ' + (mi.background_n || '\u2014'),
    'F0 source:              ' + (mi.f0_source || '\u2014'));
  lines.push('', '\u2014 O-J densification \u2014');
  if (mi.oj_densify) {
    const model = mi.oj_model || 'exponential', mp = mi.oj_model_params || {};
    lines.push('Enabled:                yes', 'Model:                  ' + model);
    if (model === 'exponential') lines.push('  tau:                  ' + (mp.tau_ms || 'auto') + ' ms');
    else if (model === 'biexponential') { lines.push('  tau1:                 ' + (mp.tau1_ms||'auto') + ' ms'); lines.push('  tau2:                 ' + (mp.tau2_ms||'auto') + ' ms'); }
    else if (model === 'connectivity') { lines.push('  p (connectivity):     ' + (mp.p != null ? mp.p : 'auto')); lines.push('  k_L:                  ' + (mp.k_L||'auto') + ' ms\u207B\u00B9'); lines.push('  k_ox:                 ' + (mp.k_ox||0) + ' ms\u207B\u00B9'); }
    else if (model === 'linear') lines.push('  (no tuneable params)');
  } else {
    lines.push('Enabled:                no');
  }
  // Q point / early S detection mode
  const sMode = mi.s_point_mode || 'd2_min';
  const Q_MODE_LABELS = {
    d2_min:    'D2 minimum (Q elbow)',
    d2_zero:   'D2 zero-crossing (Q inflection)',
    auto:      'F minimum \u2192 D2 minimum',
    local_min: 'Local minimum (lowest F after P)',
  };
  const P_MODE_LABELS = {
    d2_min: 'D2 minimum (P deceleration)',
    local_max: 'Local maximum (100\u20131000 ms)',
    global_max: 'Global maximum (= FM)',
  };
  const pMode = mi.p_point_mode || 'd2_min';
  lines.push('', '\u2014 P point detection \u2014',
    'P point method:         ' + (P_MODE_LABELS[pMode] || pMode));
  lines.push('', '\u2014 Q point / early S detection \u2014',
    'Q point detection:      ' + (Q_MODE_LABELS[sMode] || sMode),
    'Early S:                Last measured point (always computed)',
    'Ref: Fratamico et al. (2016) Photosynth Res 128:271-285');

  lines.push('', '\u2014 Generated by cyano.tools OJIP analysis \u2014', 'https://www.cyano.tools', '');
  return lines.join('\n');
}

// ── Batch export — client-side rendering + JSZip ──────────────────────

/** Which curve-data sheets go into params_summary.xlsx (batch export modal). */
function _batchExportCurveSheetChoice() {
  const on = (id, dflt) => { const el = document.getElementById(id); return el ? el.checked : dflt; };
  return {
    raw:         on('be-sheet-raw', true),
    shifted_F0:  on('be-sheet-shifted-f0', true),
    shifted_FM:  on('be-sheet-shifted-fm', true),
    double_norm: on('be-sheet-double-norm', true),
    uncorrected: on('be-sheet-uncorrected', true),
  };
}

async function startBatchExport() {
  const btn = document.getElementById('be-start-btn');
  const progress = document.getElementById('be-progress');
  const bar = document.getElementById('be-progress-bar');
  const text = document.getElementById('be-progress-text');

  if (!paramMatrix) return;
  btn.disabled = true;
  progress.style.display = '';

  const inclPlots = {
    raw:           !!document.getElementById('be-raw')?.checked,
    shifted_F0:    !!document.getElementById('be-shifted-f0')?.checked,
    shifted_FM:    !!document.getElementById('be-shifted-fm')?.checked,
    double_norm:   !!document.getElementById('be-double-norm')?.checked,
    reconstructed: !!document.getElementById('be-reconstructed')?.checked,
    d1:            !!document.getElementById('be-d1')?.checked,
    d2:            !!document.getElementById('be-d2')?.checked,
    d3:            !!document.getElementById('be-d3')?.checked,
    residuals:     !!document.getElementById('be-residuals')?.checked,
  };
  const anyIndiv = Object.values(inclPlots).some(v => v);
  const validRows = paramMatrix.filter(r => r && !r.error);
  const stem = mcDataset?.filename || 'ojip_batch';

  const _setProgress = (pct, msg) => {
    bar.style.width = pct + '%';
    bar.textContent = pct + '%';
    if (text) text.textContent = msg;
  };

  try {
    const zip = new JSZip();

    // ── Phase 1: params_summary.xlsx (same layout as the XLSX button) + method_info ──
    _setProgress(2, 'Building the parameter workbook...');
    const built = await postOjipExport(MC.buildExportModel(_batchExportCurveSheetChoice()), 'xlsx');
    zip.file('params_summary.xlsx', _b64ToBytes(built.xlsx_b64));
    const mi = _collectMethodInfo();

    _setProgress(4, 'Capturing summary plots...');
    const charts = MC.captureAllSummaryCharts();
    for (const [cid, dataUrl] of Object.entries(charts)) {
      if (!dataUrl || !dataUrl.includes(',')) continue;
      const b64 = dataUrl.split(',')[1];
      let fname;
      if (cid.startsWith('param-'))        fname = 'parameters/' + cid.slice(6) + '.png';
      else if (cid.startsWith('mc-panel-')) fname = 'panels/' + cid.slice(9) + '.png';
      else if (cid === 'mc-compare-chart') fname = 'compare.png';
      else if (cid === 'mc-aggregate-chart') fname = 'aggregate_curves.png';
      else fname = cid + '.png';
      zip.file('summary_plots/' + fname, b64, { base64: true });
    }

    _setProgress(6, 'Writing method info...');
    if (mi && Object.keys(mi).length > 0) {
      zip.file('method_info.txt', _formatMethodInfoText(mi));
    }

    // ── Phase 2+3: Fetch curve details + render client-side (10–95%) ──
    if (anyIndiv) {
      const offCanvas = document.createElement('canvas');
      offCanvas.width = _PLOT_W; offCanvas.height = _PLOT_H;
      const offCtx = offCanvas.getContext('2d');

      const cachedSlots = [], uncachedSlots = [];
      for (const r of validRows) {
        if (mcDetailCache[r.slot]?.curves) cachedSlots.push(r.slot);
        else uncachedSlots.push(r.slot);
      }

      let rendered = 0;
      const totalValid = validRows.length;

      // Render already-cached curves
      for (const slot of cachedSlots) {
        const r = paramMatrix[slot];
        const detail = mcDetailCache[slot];
        const pngs = _renderCurvePngs(offCtx, r.name || '#' + (slot + 1), {
          time_raw_ms: detail.time_raw_ms, time_log_ms: detail.time_log_ms,
          curves: detail.curves,
          key_values: { FJ: r.FJ ?? detail.FJ, FI: r.FI ?? detail.FI, FM: detail.FM,
            FJ_time_deriv_ms: detail.FJ_time_deriv_ms,
            FI_time_deriv_ms: detail.FI_time_deriv_ms,
            FJ_time_inflect_ms: detail.FJ_time_inflect_ms,
            FI_time_inflect_ms: detail.FI_time_inflect_ms,
            FJ_time_d2zero_ms: detail.FJ_time_d2zero_ms,
            FI_time_d2zero_ms: detail.FI_time_d2zero_ms,
            FJ_time_user_ms: r.FJ_time_user_ms,
            FI_time_user_ms: r.FI_time_user_ms,
            FP_time_deriv_ms: detail.FP_time_deriv_ms, FP_time_localmax_ms: detail.FP_time_localmax_ms,
            FP_time_user_ms: detail.FP_time_user_ms, FP_ref: detail.FP_ref,
            FJ_d2_depth: detail.FJ_d2_depth, FI_d2_depth: detail.FI_d2_depth, FP_d2_depth: detail.FP_d2_depth,
            FQ: detail.FQ, FQ_time_ms: detail.FQ_time_ms, FQ_ref: detail.FQ_ref,
            F_earlyS: detail.F_earlyS, F_earlyS_time_ms: detail.F_earlyS_time_ms,
            FM_time_ms: detail.FM_time_ms },
        }, inclPlots);
        for (const { path, b64 } of pngs) zip.file(path, b64, { base64: true });
        rendered++;
        if (rendered % 10 === 0) {
          _setProgress(10 + Math.round((rendered / totalValid) * 85),
            'Rendering plots: ' + rendered + '/' + totalValid + ' curves...');
          await new Promise(r => setTimeout(r, 0));
        }
      }

      // Fetch uncached curves + render immediately
      if (uncachedSlots.length > 0) {
        const entries = uncachedSlots.map(slot => {
          const r = paramMatrix[slot];
          const _dc = mcDataset.curves.find(c => c.index === MC.slotToIndex(slot));
          return { slot, name: r.name,
            values: Array.from(_dc.values),
            bckg: (_dc.bckg != null ? _dc.bckg : null),
            fo_footer: (_dc.foFooter != null ? _dc.foFooter : null) };
        });
        const baseBody = {
          fluorometer: mcDataset.fluorometer,
          time_native: Array.from(mcDataset.timeUs),
          FJ_time: parseFloat(document.getElementById('FJ_time').value) || 2.0,
          FI_time: parseFloat(document.getElementById('FI_time').value) || 30.0,
          knots_reduction_factor: parseInt(document.getElementById('kr_input').value) || 10,
          fit_method: (document.getElementById('fit-method-sel')?.value || 'logspline'),
          trim_first: parseInt(document.getElementById('trim-first-input')?.value) || 0,
          trim_last:  parseInt(document.getElementById('trim-last-input')?.value)  || 0,
          background_mode: document.getElementById('bg-mode-sel')?.value || 'auto',
          background_n:    parseInt(document.getElementById('bg-n-input')?.value) || 1,
          f0_source:       document.getElementById('f0-source-sel')?.value || 'instrument',
          knot_placement:  document.getElementById('knot-placement-sel')?.value || 'hybrid',
          ..._buildOjDensifyPayload(),
          f0_time_ms: (() => { const v = parseFloat(document.getElementById('f0-time-input')?.value); return (v > 0) ? v : null; })(),
          s_point_mode: document.getElementById('s-point-mode')?.value || 'd2_min',
          p_point_mode: document.getElementById('p-point-mode')?.value || 'd2_min',
          fj_detect_mode: document.getElementById('fj-detect-mode')?.value || 'd2_zero',
          fi_detect_mode: document.getElementById('fi-detect-mode')?.value || 'd2_zero',
          fj_fallback_ms: parseFloat(document.getElementById('fj-fallback-time')?.value) || 2.0,
          fi_fallback_ms: parseFloat(document.getElementById('fi-fallback-time')?.value) || 30.0,
          fj_logdec: parseFloat(document.getElementById('fj-logdec')?.value) || 0.3,
          fi_logdec: parseFloat(document.getElementById('fi-logdec')?.value) || 0.3,
          fp_expected_ms: parseFloat(document.getElementById('fp-expected')?.value) || 316.0,
          fp_logdec: parseFloat(document.getElementById('fp-logdec')?.value) || 0.5,
          fq_expected_ms: parseFloat(document.getElementById('fq-expected')?.value) || 1500.0,
          fq_logdec: parseFloat(document.getElementById('fq-logdec')?.value) || 0.3,
          // Mirror the params pass: without these the exported per-curve plots
          // would be rendered from differently-resolved FJ/FI than the table.
          use_deriv_timing: _wantDerivTiming(),
          value_readout: _valueReadout(),
          allow_missing: _allowMissing(),
          include_curves: true,
        };
        const BATCH = 20, CONC = 2, MAX_RETRIES = 3;
        const batches = [];
        for (let i = 0; i < entries.length; i += BATCH) batches.push(entries.slice(i, i + BATCH));
        let cursor = 0, failedBatches = 0;

        async function worker() {
          while (cursor < batches.length) {
            const bi = cursor++;
            const batch = batches[bi];
            let res;
            for (let attempt = 0; attempt < MAX_RETRIES; attempt++) {
              try {
                const resp = await fetch('/api/ojip_process_batch', {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({ ...baseBody, curves: batch }),
                });
                if (!resp.ok) throw new Error('HTTP ' + resp.status);
                res = await resp.json();
                break;
              } catch (e) {
                if (attempt === MAX_RETRIES - 1) { console.error('Export fetch failed batch ' + bi, e); failedBatches++; }
                else { await new Promise(r => setTimeout(r, (attempt + 1) * 2000 + Math.random() * 1000)); }
              }
            }
            if (res?.status === 'success' && res.results) {
              for (const detail of res.results) {
                if (detail.error || !detail.curves) continue;
                const curveName = detail.name || '#' + (detail.slot + 1);
                const pmr = paramMatrix[detail.slot];
                const pngs = _renderCurvePngs(offCtx, curveName, {
                  time_raw_ms: detail.time_raw_ms, time_log_ms: detail.time_log_ms,
                  curves: detail.curves,
                  key_values: { FJ: pmr?.FJ ?? detail.FJ, FI: pmr?.FI ?? detail.FI, FM: detail.FM,
                    FJ_time_deriv_ms: detail.FJ_time_deriv_ms,
                    FI_time_deriv_ms: detail.FI_time_deriv_ms,
                    FJ_time_inflect_ms: detail.FJ_time_inflect_ms,
                    FI_time_inflect_ms: detail.FI_time_inflect_ms,
                    FJ_time_d2zero_ms: detail.FJ_time_d2zero_ms,
                    FI_time_d2zero_ms: detail.FI_time_d2zero_ms,
                    FJ_time_user_ms: pmr?.FJ_time_user_ms,
                    FI_time_user_ms: pmr?.FI_time_user_ms,
                    FP_time_deriv_ms: detail.FP_time_deriv_ms, FP_time_localmax_ms: detail.FP_time_localmax_ms,
                    FP_time_user_ms: detail.FP_time_user_ms, FP_ref: detail.FP_ref,
                    FJ_d2_depth: detail.FJ_d2_depth, FI_d2_depth: detail.FI_d2_depth, FP_d2_depth: detail.FP_d2_depth,
                    FQ: detail.FQ, FQ_time_ms: detail.FQ_time_ms, FQ_ref: detail.FQ_ref,
                    F_earlyS: detail.F_earlyS, F_earlyS_time_ms: detail.F_earlyS_time_ms,
                    FM_time_ms: detail.FM_time_ms },
                }, inclPlots);
                for (const { path, b64 } of pngs) zip.file(path, b64, { base64: true });
                rendered++;
              }
            }
            let msg = 'Rendering plots: ' + rendered + '/' + totalValid + ' curves...';
            if (failedBatches > 0) msg += ' (' + failedBatches + ' batch failures)';
            _setProgress(10 + Math.round((rendered / totalValid) * 85), msg);
          }
        }
        await Promise.all(Array.from({ length: CONC }, () => worker()));
        if (failedBatches > 0)
          console.warn('Export: ' + failedBatches + '/' + batches.length + ' batches failed \u2014 ' + rendered + '/' + totalValid + ' curves rendered');
      }
    }

    // ── Phase 4: Generate ZIP and trigger download (95–100%) ──────────
    _setProgress(95, 'Building ZIP...');
    const blob = await zip.generateAsync({ type: 'blob', compression: 'DEFLATE', compressionOptions: { level: 6 } });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = stem.replace(/\.[^.]+$/, '') + '_export.zip';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 1000);

    _setProgress(100, 'Done!');
    setTimeout(() => {
      progress.style.display = 'none';
      btn.disabled = false;
      $('#batchExportModal').modal('hide');
    }, 1000);

  } catch (err) {
    _setProgress(0, '');
    progress.style.display = 'none';
    btn.disabled = false;
    alert('Batch export failed: ' + err.message);
  }
}

// ── Try with example data ──────────────────────────────────────────────
const OJIP_EXAMPLE_FILES = [
    'OJIP example file AquaPen (1).txt', 'OJIP example file AquaPen (2).txt',
    'OJIP example file AquaPen (3).txt', 'OJIP example file AquaPen (4).txt',
    'OJIP example file AquaPen (5).txt', 'OJIP example file AquaPen (6).txt',
    'OJIP example file AquaPen (7).txt', 'OJIP example file AquaPen (8).txt',
    'OJIP example file AquaPen (9).txt'
];

async function loadOjipExampleData(btn) {
    const orig = btn.textContent;
    const basePath = '/static/files/examples/ojip/AquaPen/';
    try {
        btn.disabled = true; btn.textContent = '\u23F3 Loading\u2026';
        const files = await Promise.all(OJIP_EXAMPLE_FILES.map(async name => {
            const r = await fetch(basePath + encodeURIComponent(name));
            if (!r.ok) throw new Error('HTTP ' + r.status);
            return new File([await r.blob()], name);
        }));
        // Set fluorometer dropdown to AquaPen
        const sel = document.getElementById('fluorometer');
        if (sel) sel.value = 'Aquapen';
        // Inject files
        const dt = new DataTransfer();
        files.forEach(f => dt.items.add(f));
        document.getElementById('ojip-files').files = dt.files;
        updateFileList();
        // Auto-analyze
        uploadAndAnalyze();
    } catch (e) {
        const errDiv = document.getElementById('upload-error');
        if (errDiv) { errDiv.textContent = 'Could not load example files: ' + e.message; errDiv.style.display = ''; }
    } finally {
        btn.disabled = false; btn.textContent = orig;
    }
}

