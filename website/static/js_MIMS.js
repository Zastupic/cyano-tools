// MIMS full script — robust ASC/ASCI + CSV parsing with correct unit mapping,
// plotting (Plotly), normalization, linear regression, table and XLSX export.
// (Make sure Plotly, PapaParse and js_export_common.js (CyanoExport) are loaded on the page.)

// ======================
// 0) Globals
// ======================
let selectedFile = null;
let mimsRawData = [];            // array of { Time, min, <field>: value, ... }
let mimsXField = "";             // 'min'
let mimsYFields = [];            // canonical field names (no units appended)
let mimsFieldUnits = {};         // map canonical field -> unit string (e.g. 'A', 'mbar', '%')
let mimsFieldColors = {};        // map canonical field -> color (string)
let currentZoomRange = null;
let regressionResults = [];      // list of regression objects
let rawTraceIndicesBySelection = new Map();
let normTraceIndicesBySelection = new Map();
let selectionCounter = 0;
let regressionSortKey = 'time';  // 'id' or 'time'
let regressionSortDir = 'asc';   // 'asc' or 'desc'
let mimsCalibrations = {};       // signal -> { type, slope, intercept, unit, calR2, nPoints, points }
let mimsNormFactor = null;       // { mode:'single'|'multi', unit, value?, samples? } or null
let normMode = 'single';         // UI mode before Apply: 'single' | 'multi'
let normMultiDraft = [];         // editable rows for multi mode: [{name,start,end,value}]
let normSingleDraft = { value: '', unit: '' }; // editable draft for single mode
let clickRegressionMode = false; // click-to-place regression mode
let photoMode = false;           // photosynthesis rate calculation mode
let regressionConditions = {};   // selectionId -> 'light' | 'dark' | null
let newRegressionCondition = null; // pre-selected condition for the next regression

// ======================
// 1) Helpers
// ======================
function splitColumnsPreserve(line) {
  // Preserve empty tokens. Prefer tab-splitting; otherwise split by 2+ spaces.
  if (line.indexOf('\t') >= 0) {
    // preserve exact tokens (don't trim to preserve empties; trim later)
    return line.split('\t').map(s => s === undefined ? '' : s);
  } else {
    // split by two or more spaces (keeps empty leading/trailing tokens)
    return line.split(/\s{2,}/).map(s => s === undefined ? '' : s);
  }
}

function trimTokens(arr) {
  return arr.map(t => (t === null || t === undefined) ? '' : String(t).trim());
}

function parseNumberStringToFloat(s) {
  if (s === null || s === undefined) return null;
  const t = String(s).trim();
  if (t === '') return null;
  // replace comma decimal with dot, allow scientific notation
  const n = Number(t.replace(/,/g, '.'));
  return Number.isFinite(n) ? n : null;
}

function ensureUniqueLabel(base, existing) {
  if (!existing.has(base)) { existing.add(base); return base; }
  let i = 2;
  while (existing.has(`${base}_${i}`)) i++;
  const lbl = `${base}_${i}`;
  existing.add(lbl);
  return lbl;
}

// Replace all "/" with "_" in a string
function replaceAllSlashesInString(s) {
    if (s === null || s === undefined) return s;
    return String(s).replace(/\//g, "_");
}

// ======================
// 2) ASC/ASCI parsing (robust) -> returns { data, fields, xField, yFields }
// ======================
function parseAsciiContent(content) {
  const lines = content.split(/\r\n|\r|\n/g);
  // 1. Pre-scan for Quadstar "Datablock" units (e.g., Datablock 0 Ion Current [A])
  const channelMeta = {}; // Map of '0/0' -> { unit: 'A', name: 'Ion Current' }
  let currentUnit = null;
  let currentName = null;
  for (const line of lines) {
    if (line.trim().startsWith('Datablock')) {
      // Extract unit inside brackets, e.g. [A] or [mbar]
      const unitMatch = line.match(/\[([^\]]+)\]/);
      currentUnit = unitMatch ? unitMatch[1].trim() : null;

      // Extract the name before the unit
      const beforeBracket = unitMatch ? line.substring(0, unitMatch.index).trim() : line.trim();
      const beforeParts = beforeBracket.split(/\s+/);
      currentName = beforeParts.slice(2).join(' ').trim(); // e.g., "Ion Current" or "PKR"
    } else {
      // Look for channel ID lines starting with 'x/y'
      const parts = splitColumnsPreserve(line).map(s => s.trim());
      if (parts.length >= 2 && parts[0].match(/^'\d+\/\d+'$/) && currentUnit) {
        const id = parts[0];
        const denomStr = parts[1];
        const denom = parseFloat(denomStr);
        channelMeta[id] = { unit: currentUnit, name: currentName };
        if (!isNaN(denom)) {
          channelMeta[id].denom = denom;
        }
      }
    }
  }

  // Find header index: line that contains 'Time' and 'Relative [s]' ideally
  let headerIndex = -1;
  for (let i = 0; i < lines.length; i++) {
    const L = lines[i];
    if (/Time\s+Relative\s*\[s\]|Time\s*\[s\]|RelTime\s*\[s\]/i.test(L)) { headerIndex = i; break; }
  }
  if (headerIndex === -1) {
    // Fallback: line containing 'Time' and 'Concentration' or 'Ion Current' etc.
    for (let i = 0; i < lines.length; i++) {
      const L = lines[i];
      if (/\bTime\b/i.test(L) && /(Ion Current|Concentration|Pressure|Relative)/i.test(L)) { headerIndex = i; break; }
    }
  }
  if (headerIndex === -1) {
    return { data: [], fields: [], xField: null, yFields: [] };
  }

  const channelLine = (lines[headerIndex - 1] || '');
  const headerLine = (lines[headerIndex] || '');
  const dataLines = lines.slice(headerIndex + 1).filter(l => l.trim() !== '');

  // Split header & channel lines preserving columns
  let headerCols = splitColumnsPreserve(headerLine);
  let channelCols = splitColumnsPreserve(channelLine);
  headerCols = trimTokens(headerCols);
  channelCols = trimTokens(channelCols);

  // Pad channelCols to same length as headerCols
  while (channelCols.length < headerCols.length) channelCols.push('');

  // Find all Time Relative indices
  const timeRelRegex = /Time\s+Relative\s*\[s\]|Time\s*\[s\]|RelTime\s*\[s\]/i;
  const timeIndices = [];
  for (let i = 0; i < headerCols.length; i++) {
    if (timeRelRegex.test(headerCols[i])) timeIndices.push(i);
  }
  console.log('Header columns:', headerCols); // DEBUG: Check exact header strings
  console.log('Time indices (should include RelTime[s] column):', timeIndices); // DEBUG: If empty, regex didn't match

  // For each timeRelative index, pick the measurement column(s) to the right
  let measurementIndices = [];
  if (timeIndices.length === 1) {
    // Single time column format: take all subsequent non-empty columns as measurements
    const ti = timeIndices[0];
    for (let j = ti + 1; j < headerCols.length; j++) {
      const c = headerCols[j] || '';
      if (c.trim() !== '') {
        measurementIndices.push(j);
      }
    }
  } else {
    // Original logic: one measurement per time column
    timeIndices.forEach(ti => {
      let found = null;
      for (let j = ti + 1; j < Math.min(headerCols.length, ti + 6); j++) {
        const c = headerCols[j] || '';
        if (!/\bTime\b/i.test(c) && c.trim() !== '') { found = j; break; }
      }
      if (found !== null) measurementIndices.push(found);
    });
  }

  // Fallback: any non-Time columns
  if (measurementIndices.length === 0) {
    for (let i = 0; i < headerCols.length; i++) {
      if (!/\bTime\b/i.test(headerCols[i]) && headerCols[i].trim() !== '') measurementIndices.push(i);
    }
  }

  // Unique & sorted
  const uniqMeas = Array.from(new Set(measurementIndices)).sort((a,b) => a - b);

  // Build canonical labels using column index alignment with channelCols
  const labels = []; // objects: { label, colIdx, unit }
  const usedLabels = new Set();
  uniqMeas.forEach(colIdx => {
    const headerLabel = headerCols[colIdx] || `Signal${colIdx}`;
    // Check if this header matches a known Quadstar identifier (e.g. '0/0')
    let metaUnit = null;
    let metaName = null;
    let metaDenom = null;
    if (channelMeta[headerLabel]) {
      metaUnit = channelMeta[headerLabel].unit;
      metaName = channelMeta[headerLabel].name;
      metaDenom = channelMeta[headerLabel].denom;
    }
    const unitMatch = headerLabel.match(/\[([^\]]+)\]/);
    const unit = metaUnit || (unitMatch ? unitMatch[1].trim() : null);

    // Channel label may appear above the block's first column; try same col, then left offsets
    let channelToken = '';
    const leftOffsets = [0, -1, -2, -3];
    for (const off of leftOffsets) {
      const idx = colIdx + off;
      if (idx >= 0 && idx < channelCols.length) {
        const token = channelCols[idx];
        if (token && token.trim() !== '') { channelToken = token.trim(); break; }
      }
    }

    const cleanedHeader = headerLabel.replace(/\s*\[[^\]]+\]/, '').trim().replace(/['"]/g, ''); // Remove quotes
    let baseLabel = metaName ? `${metaName} ${metaDenom || cleanedHeader}` : (channelToken || cleanedHeader || `Signal${colIdx}`);
    // Ensure uniqueness
    const label = ensureUniqueLabel(baseLabel, usedLabels);
    labels.push({ label, colIdx, unit });
    mimsFieldUnits[label] = unit;
  });

  // Parse data rows. For each row choose canonical time as the first available TimeRelative value (scanning timeIndices).
  const data = [];
  for (const line of dataLines) {
    const parts = splitColumnsPreserve(line).map(p => (p === undefined ? '' : String(p).trim()));
    while (parts.length < headerCols.length) parts.push('');
    // Find first available time from timeIndices
    let timeVal = null;
    for (const ti of timeIndices) {
      const raw = parts[ti] !== undefined ? parts[ti] : '';
      const parsed = parseNumberStringToFloat(raw);
      if (parsed !== null) { timeVal = parsed; break; }
    }
    // Fallback: any 'Time' column
    if (timeVal === null) {
      for (let i = 0; i < headerCols.length; i++) {
        if (/\bTime\b/i.test(headerCols[i])) {
          const parsed = parseNumberStringToFloat(parts[i]);
          if (parsed !== null) { timeVal = parsed; break; }
        }
      }
    }
    if (timeVal === null) {
      console.log('Skipping row due to no valid timeVal:', parts); // DEBUG: If rows are skipped, log why
      continue; // skip line without usable time
    }

    const row = { Time: timeVal };
    labels.forEach(({ label, colIdx }) => {
      const raw = parts[colIdx] !== undefined ? parts[colIdx] : '';
      row[label] = parseNumberStringToFloat(raw);
    });
    row.min = row.Time !== null ? row.Time / 60 : null;
    data.push(row);
  }

  const yFields = labels.map(o => o.label);
  const fields = ['min', ...yFields];
  const xField = 'min';
  const fieldUnits = {};
  labels.forEach(o => fieldUnits[o.label] = o.unit);

  return { data, fields, xField, yFields, fieldUnits };
}

// ======================
// 3) Full parse wrapper (CSV + ASC) — signature: parseMIMSFile(file, callback(result))
// result: { data, fields, xField, yFields }
// ======================
function parseMIMSFile(file, callback) {
  const reader = new FileReader();
  reader.onload = function(e) {
    const content = e.target.result;
    const fname = (file.name || '').toLowerCase();

    // ASC/ASCI (MS GAS)
    if (fname.endsWith('.asc') || fname.endsWith('.asci')) {
      // quick sanity check
      if (!/Time\s+Relative\s*\[s\]/i.test(content) && !/Time\s*\[s\]/i.test(content) && !/RelTime\s*\[s\]/i.test(content)) {
      // === CHANGE MADE HERE === if (!/Time\s+Relative\s*\[s\]/i.test(content) && !/Time\s*\[s\]/i.test(content)) {
        document.getElementById('mims-error-alert').innerHTML = `<div class="alert alert-danger">Missing \"Time Relative [s]\" header in ASC/ASCI file.</div>`;
        return;
      }
      try {
        const parsed = parseAsciiContent(content);
        if (!parsed || !parsed.data || parsed.data.length === 0) {
          document.getElementById('mims-error-alert').innerHTML = `<div class="alert alert-danger">No data parsed from ASC/ASCI file.</div>`;
          return;
        }
        // copy units map to global
        mimsFieldUnits = parsed.fieldUnits || {};
        callback({ data: parsed.data, fields: parsed.fields, xField: parsed.xField, yFields: parsed.yFields });
      } catch (err) {
        document.getElementById('mims-error-alert').innerHTML = `<div class="alert alert-danger">Parsing error: ${err.message}</div>`;
      }
      return;
    }

    // CSV (HPR40)
    const pattern = /"Time"\s*,\s*"ms"/gi;
    const matches = [...content.matchAll(pattern)];
    if (matches.length < 1) {
      document.getElementById('mims-error-alert').innerHTML = `<div class="alert alert-danger">Missing "Time" and "ms" columns in CSV.</div>`;
      return;
    }
    const startIndex = matches[0].index;
    const usableContent = content.slice(startIndex);
    Papa.parse(usableContent, {
      header: true,
      dynamicTyping: true,
      skipEmptyLines: true,
      complete: function(results) {
        let data = results.data;
        let fields = results.meta.fields;
        // drop empty columns
        fields = fields.filter(field => data.some(row => {
          const v = row[field]; return v !== null && v !== undefined && v !== '' && !Number.isNaN(v);
        }));
        // add min column
        data.forEach(row => { row['min'] = typeof row['ms'] === 'number' ? row['ms'] / 60000 : null; });
        const msIndex = fields.indexOf('ms');
        if (msIndex !== -1) fields = [...fields.slice(0, msIndex + 1), 'min', ...fields.slice(msIndex + 1)];
        else fields.push('min');
        const xField = fields.includes('min') ? 'min' : (fields.includes('ms') ? 'ms' : 'Time');
        const yFields = fields.filter(f => !['Time','ms','min'].includes(f));
        // extract units
        yFields.forEach(f => {
          const match = (''+f).match(/\[([^\]]+)\]/);
          mimsFieldUnits[f] = match ? match[1] : null;
        });
        callback({ data, fields, xField, yFields });
      },
      error: function(err) {
        document.getElementById('mims-error-alert').innerHTML = `<div class="alert alert-danger">CSV parsing error: ${err.message}</div>`;
      }
    });
  };
  reader.readAsText(file);
}

// ======================
// 4) Plot raw MIMS data
// ======================
function plotMIMSData({ data, xField, yFields }) {
  mimsRawData = data; mimsXField = xField; mimsYFields = yFields;

  // create traces with unit in legend but keep canonical field identifiers in mimsYFields
  const traces = yFields.map((field) => {
    const unit = mimsFieldUnits[field] || null;
    const xLabel = xField === 'min' ? 'Time (min)' : xField;
    return {
      x: data.map(row => row[xField]),
      y: data.map(row => row[field]),
      mode: 'lines',
      name: unit ? `${field} [${unit}]` : field,
      line: { width: 2 },
      hovertemplate: `<b>%{fullData.name}</b><br>${xLabel}: %{x:.4f}<br>Signal: %{y:.4e}<extra></extra>`
    };
  });

  const rawPlotTitle = {
    text: `Raw MIMS data<br><span style="font-size:0.85em;">${selectedFile ? selectedFile.name : ''}</span>`,
    font: { size: 13 }
  };

  Plotly.newPlot('raw-plot-div', traces, {
    title: rawPlotTitle,
    xaxis: { title: xField === 'min' ? 'Time (min)' : xField },
    yaxis: { title: 'Signal', tickformat: '.1e' },
    //legend: { orientation: 'h' }
  }).then(plot => {
    // store colors by canonical field (index-based)
    plot.data.forEach((trace, i) => {
      const field = yFields[i];
      mimsFieldColors[field] = trace.line && trace.line.color ? trace.line.color : undefined;
    });
    document.getElementById('raw-container').style.display = 'block';
    document.getElementById('preview-label').style.display = 'block';
    updateRawYAxisLabel();
    const rawEl = document.getElementById('raw-plot-div');
    rawEl.on('plotly_click', handlePlotClick);
  });

  populateNormalizationDropdown(yFields);
  document.getElementById('normalization-controls').style.display = 'block';
  requestAnimationFrame(() => Plotly.Plots.resize('raw-plot-div'));
}

function updateRawYAxisLabel() {
  const units = Array.from(new Set(mimsYFields.map(f => mimsFieldUnits[f] || null)));
  let title = 'Signal';
  if (units.length === 1 && units[0]) title = `Signal (${units[0]})`;
  else if (units.length > 1) title = 'Signal (mixed units)';
  else title = 'Signal (unit unknown)';
  Plotly.relayout('raw-plot-div', { 'yaxis.title.text': title }).catch(()=>{});
}

function updateNormYAxisLabel() {
  const units = Array.from(new Set(mimsYFields.map(f => mimsFieldUnits[f] || null)));
  let title = 'Drift-corrected signal';
  if (units.length === 1 && units[0]) title = `Drift-corrected signal (${units[0]})`;
  else if (units.length > 1) title = 'Drift-corrected signal (mixed units)';
  else title = 'Drift-corrected signal (unit unknown)';
  Plotly.relayout('normalized-plot-div', { 'yaxis.title.text': title }).catch(()=>{});
}

// ======================
// 5) Normalization UI & plotting
// ======================
function populateNormalizationDropdown(yFields) {
  const normalizeSelect = document.getElementById('normalize-by-select');
  normalizeSelect.innerHTML = '';

  // Preference order for auto-selection: saved value > Ar/N2 keywords > first field
  const savedRef = localStorage.getItem('mims_lastRefSignal');
  let bestMatchIndex = 0;

  yFields.forEach((field, i) => {
    const opt = document.createElement('option');
    const unit = mimsFieldUnits[field];
    opt.value = field;
    opt.textContent = unit ? `${field} [${unit}]` : field;
    normalizeSelect.appendChild(opt);

    // Prefer saved selection (exact match)
    if (savedRef && field === savedRef) { bestMatchIndex = i; }
    // Fallback: prefer Ar/Argon/N2/N signal keywords if no saved match yet
    else if (!savedRef || bestMatchIndex === 0) {
      const fl = field.toLowerCase();
      if (/\bar\b|argon|^n2$|^n$|^n\s|nitrogen/.test(fl)) { bestMatchIndex = i; }
    }
  });

  normalizeSelect.selectedIndex = bestMatchIndex;

  // Restore or set sensible default baseline time
  const savedTime = localStorage.getItem('mims_lastNormTime');
  const timepointInput = document.getElementById('norm-timepoint');
  if (savedTime !== null && savedTime !== '') {
    timepointInput.value = savedTime;
  } else {
    // Default: second data point time to avoid t=0 and first-point noise
    const validTimes = mimsRawData
      .map(r => r[mimsXField])
      .filter(t => typeof t === 'number')
      .sort((a, b) => a - b);
    const secondValidTime = validTimes.length >= 2 ? validTimes[1] : validTimes[0];
    timepointInput.value = secondValidTime !== undefined ? secondValidTime.toFixed(4) : '';
  }
}

document.getElementById('normalize-button').addEventListener('click', function() {
  // Persist user selections for next session / next file
  const refField = document.getElementById('normalize-by-select').value;
  const tpVal = document.getElementById('norm-timepoint').value;
  if (refField) localStorage.setItem('mims_lastRefSignal', refField);
  if (tpVal !== '') localStorage.setItem('mims_lastNormTime', tpVal);
  plotNormalizedData();
});

// Persist reference signal selection on change
document.getElementById('normalize-by-select').addEventListener('change', function() {
  if (this.value) localStorage.setItem('mims_lastRefSignal', this.value);
});

// Persist timepoint on change
document.getElementById('norm-timepoint').addEventListener('change', function() {
  if (this.value !== '') localStorage.setItem('mims_lastNormTime', this.value);
});

function plotNormalizedData() {
  const refField = document.getElementById('normalize-by-select').value;
  const data = mimsRawData; const xField = mimsXField; const yFields = mimsYFields;
  const errorDiv = document.getElementById('norm-timepoint-error');
  if (errorDiv) errorDiv.textContent = '';

  // --- Validate and find refInitialValue ---
  const tpInput = document.getElementById('norm-timepoint');
  const tpValue = tpInput ? parseFloat(tpInput.value) : NaN;

  const allTimes = data.map(r => r[xField]).filter(t => typeof t === 'number');
  const minTime = Math.min(...allTimes);
  const maxTime = Math.max(...allTimes);

  if (isNaN(tpValue) || tpValue < minTime || tpValue > maxTime) {
    if (errorDiv) errorDiv.textContent =
      `Time point ${tpValue} is outside measured range [${minTime.toFixed(2)}, ${maxTime.toFixed(2)}] min. Please select a valid value.`;
    return; // don't plot
  }

  // Row closest to the selected time point (shared with regressions and the Data export)
  const refInitialValue = mimsNormReference().refInitialValue;
  if (typeof refInitialValue !== 'number' || refInitialValue === 0) {
    if (errorDiv) errorDiv.textContent =
      `Reference signal "${refField}" has no valid value at time ${tpValue.toFixed(2)} min.`;
    return;
  }

  // --- Clear previous regressions (they used old normalization) ---
  clearRegressionTracesFromPlots();
  regressionResults = [];
  refreshRegressionTable();
  selectionCounter = 0;
  currentZoomRange = null;

  // --- Build normalized traces ---
  const traces = yFields.map(field => {
    const yValues = data.map(row => {
      return mimsNormalize(row[field], row[refField], refInitialValue);
    });
    const unit = mimsFieldUnits[field] || null; const refUnit = mimsFieldUnits[refField] || null;
    const left = unit ? `${field} [${unit}]` : field;
    const right = refUnit ? `${refField} [${refUnit}]` : refField;
    const xLabel = xField === 'min' ? 'Time (min)' : xField;
    return {
      x: data.map(row => row[xField]),
      y: yValues,
      mode: 'lines',
      name: `${left} / ${right}`,
      line: { width: 2, dash: field === refField ? 'dot' : 'solid', color: mimsFieldColors[field] || undefined },
      hovertemplate: `<b>%{fullData.name}</b><br>${xLabel}: %{x:.4f}<br>Value: %{y:.4e}<extra></extra>`
    };
  });

  const normPlotTitle = {
    text: [
      'Normalized MIMS signals',
      `<span style="font-size:0.85em;">drift-corrected using ${refField}, baseline at t = ${tpValue.toFixed(2)} min</span>`,
      `<span style="font-size:0.85em;">${selectedFile ? selectedFile.name : ''}</span>`
    ].join('<br>'),
    font: { size: 13 }
  };

  Plotly.newPlot('normalized-plot-div', traces, {
    title: normPlotTitle,
    xaxis: { title: xField === 'min' ? 'Time (min)' : xField },
    yaxis: { title: 'Drift-corrected signal', tickformat: '.1e' }
  }).then(() => {
    updateNormYAxisLabel();
    const np = document.getElementById('normalized-plot-div');
    np.on('plotly_relayout', function(eventData) {
      if (eventData['xaxis.range[0]'] !== undefined && eventData['xaxis.range[1]'] !== undefined) {
        currentZoomRange = { x0: parseFloat(eventData['xaxis.range[0]']), x1: parseFloat(eventData['xaxis.range[1]']) };
      }
    });
    np.on('plotly_click', handlePlotClick);
  });

  document.getElementById('normalized-container').style.display = 'block';
  document.getElementById('normalized-preview-label').style.display = 'block';
  document.getElementById('find-coefficients-label').style.display = 'block';
  document.getElementById('early-xlsx-download-section').style.display = 'block';
  const interpGuide = document.getElementById('mims-interpretation-guide');
  if (interpGuide) interpGuide.style.display = 'block';

  requestAnimationFrame(() => {
    document.getElementById('regression-controls-row').style.display = 'flex';
    document.getElementById('photo-mode-row').style.display = 'flex';
    // Activate click mode by default
    if (!clickRegressionMode) toggleClickMode();
    Plotly.Plots.resize('normalized-plot-div');
  });
}


// ======================
// 6) Regression fitting
// ======================

// Click-to-place mode
function handlePlotClick(eventData) {
  if (!eventData || !eventData.points || !eventData.points.length) return;
  const pt = eventData.points[0];

  // Clicking a regression fit line → delete that regression
  if (pt.data && pt.data.name) {
    const match = pt.data.name.match(/^Selection (\d+) Fit:/);
    if (match) {
      deleteRegression(parseInt(match[1]));
      return;
    }
  }

  // Otherwise: place new regression at click point (only when click mode is on)
  if (!clickRegressionMode) return;
  const xCenter = parseFloat(pt.x);
  if (isNaN(xCenter)) return;
  const inputEl = document.getElementById('click-window-input');
  const windowMin = (inputEl && parseFloat(inputEl.value) > 0) ? parseFloat(inputEl.value) : 2;
  const half = windowMin / 2;
  applyLinearRegression(xCenter - half, xCenter + half);
}

function toggleClickMode() {
  clickRegressionMode = !clickRegressionMode;
  const btn = document.getElementById('click-mode-btn');
  if (btn) {
    btn.classList.toggle('btn-warning', clickRegressionMode);
    btn.classList.toggle('btn-outline-warning', !clickRegressionMode);
    btn.textContent = clickRegressionMode ? '🎯 Click mode ON — click a plot to place regression' : '🎯 Click mode';
  }
  // Highlight plot containers when click mode is active
  ['raw-container', 'normalized-container'].forEach(id => {
    const el = document.getElementById(id);
    if (el) {
      if (clickRegressionMode) {
        el.style.border     = '2px solid #ffc107';
        el.style.boxShadow  = '0 0 0 3px rgba(255,193,7,0.3)';
      } else {
        el.style.border     = '';
        el.style.boxShadow  = '';
      }
      el.style.transition = 'border 0.2s, box-shadow 0.2s';
    }
  });
}

document.getElementById('confirm-selection-button').addEventListener('click', function() {
  if (!currentZoomRange) { alert('Please zoom in on the normalized plot to select a range first.'); return; }
  applyLinearRegression(currentZoomRange.x0, currentZoomRange.x1);
});

document.getElementById('clear-regressions-in-table-button').addEventListener('click', function() {
  if (regressionResults.length === 0) { alert('No selections to clear.'); return; }
  const selectionIds = regressionResults.map(r => r.selectionId);
  const maxSelectionId = Math.max(...selectionIds);
  const rawIndicesToRemove = rawTraceIndicesBySelection.get(maxSelectionId) || [];
  const normIndicesToRemove = normTraceIndicesBySelection.get(maxSelectionId) || [];
  if (rawIndicesToRemove.length) try { Plotly.deleteTraces('raw-plot-div', rawIndicesToRemove); } catch(e){ console.error(e); }
  if (normIndicesToRemove.length) try { Plotly.deleteTraces('normalized-plot-div', normIndicesToRemove); } catch(e){ console.error(e); }
  regressionResults = regressionResults.filter(r => r.selectionId !== maxSelectionId);
  rawTraceIndicesBySelection.delete(maxSelectionId); normTraceIndicesBySelection.delete(maxSelectionId);
  refreshRegressionTable();
});

function applyLinearRegression(x0, x1) {
  selectionCounter++;
  const data = mimsRawData; const xField = mimsXField; const yFields = mimsYFields;
  const refField = document.getElementById('normalize-by-select').value;
  const filtered = data.filter(row => typeof row[xField] === 'number' && row[xField] >= x0 && row[xField] <= x1);
  if (filtered.length < 2) { alert('Not enough data points in selected range.'); selectionCounter--; return; }

  const rawRegressionTraces = [];
  const normRegressionTraces = [];

  const refInitialValue = mimsNormReference().refInitialValue;

  yFields.forEach(field => {
    // gather valid pairs
    const pairs = filtered.map(r => ({ x: r[xField], y: r[field] })).filter(p => typeof p.x === 'number' && typeof p.y === 'number');
    if (pairs.length < 2) {
      regressionResults.push({
        selectionId: selectionCounter, signal: field, unit: mimsFieldUnits[field] || null,
        start_time: x0, start_time_ms: Math.round(x0 * 60 * 1000), end_time: x1, end_time_ms: Math.round(x1 * 60 * 1000),
        slopeRaw: NaN, r2Raw: NaN, slopeNorm: NaN, r2Norm: NaN
      });
      return;
    }

    const x = pairs.map(p => p.x);
    const yRaw = pairs.map(p => p.y);
    const n = x.length;
    const sumX = x.reduce((a,b) => a+b, 0);
    const sumY = yRaw.reduce((a,b) => a+b, 0);
    const sumXY = x.reduce((s, xi, i) => s + xi * yRaw[i], 0);
    const sumXX = x.reduce((s, xi) => s + xi*xi, 0);
    const denom = (n * sumXX - sumX * sumX);
    const slopeRaw = denom !== 0 ? (n * sumXY - sumX * sumY) / denom : NaN;
    const interceptRaw = denom !== 0 ? (sumY - slopeRaw * sumX) / n : NaN;
    const yPredRaw = x.map(xi => slopeRaw * xi + interceptRaw);
    const ssTotRaw = yRaw.reduce((s, yi) => s + Math.pow(yi - (sumY / n), 2), 0);
    const ssResRaw = yRaw.reduce((s, yi, i) => s + Math.pow(yi - yPredRaw[i], 2), 0);
    const r2Raw = ssTotRaw !== 0 ? 1 - (ssResRaw / ssTotRaw) : NaN;

    rawRegressionTraces.push({
      x: [x0, x1],
      y: [slopeRaw * x0 + interceptRaw, slopeRaw * x1 + interceptRaw],
      mode: 'lines',
      name: `Selection ${selectionCounter} Fit: ${field} ${mimsFieldUnits[field] ? '[' + mimsFieldUnits[field] + ']' : ''}`,
      line: { dash: 'dot', width: 2, color: mimsFieldColors[field] || 'black' },
      hovertemplate: `<b>Selection ${selectionCounter} — ${field}</b><br>Click to remove<extra></extra>`
    });

    // normalized
    let slopeNorm = NaN, r2Norm = NaN;
    const normPairs = filtered.map(r => {
      return { x: r[xField], y: mimsNormalize(r[field], r[refField], refInitialValue) };
    }).filter(p => typeof p.x === 'number' && typeof p.y === 'number');

    if (normPairs.length >= 2) {
      const xn = normPairs.map(p => p.x);
      const yn = normPairs.map(p => p.y);
      const nn = xn.length;
      const sumXn = xn.reduce((a,b)=>a+b,0);
      const sumYn = yn.reduce((a,b)=>a+b,0);
      const sumXYn = xn.reduce((s, xi, i) => s + xi * yn[i], 0);
      const sumXXn = xn.reduce((s, xi) => s + xi * xi, 0);
      const denomN = (nn * sumXXn - sumXn * sumXn);
      slopeNorm = denomN !== 0 ? (nn * sumXYn - sumXn * sumYn) / denomN : NaN;
      const interceptNorm = denomN !== 0 ? (sumYn - slopeNorm * sumXn) / nn : NaN;
      const yPredNorm = xn.map(xi => slopeNorm * xi + interceptNorm);
      const ssTotNorm = yn.reduce((s, yi) => s + Math.pow(yi - (sumYn / nn), 2), 0);
      const ssResNorm = yn.reduce((s, yi, i) => s + Math.pow(yi - yPredNorm[i], 2), 0);
      r2Norm = ssTotNorm !== 0 ? 1 - (ssResNorm / ssTotNorm) : NaN;

      normRegressionTraces.push({
        x: [x0, x1],
        y: [slopeNorm * x0 + interceptNorm, slopeNorm * x1 + interceptNorm],
        mode: 'lines',
        name: `Selection ${selectionCounter} Fit: ${field}/${refField}`,
        line: { dash: 'dot', width: 2, color: mimsFieldColors[field] || 'black' },
        hovertemplate: `<b>Selection ${selectionCounter} — ${field}</b><br>Click to remove<extra></extra>`
      });

    }

    const slopeRawUnit = mimsFieldUnits[field] ? `${mimsFieldUnits[field]}/min` : 'a.u./min';

    regressionResults.push({
      selectionId: selectionCounter, signal: field, unit: mimsFieldUnits[field] || null,
      start_time: x0, start_time_ms: Math.round(x0 * 60 * 1000), end_time: x1, end_time_ms: Math.round(x1 * 60 * 1000),
      slopeRaw, slopeRawUnit, r2Raw, slopeNorm, r2Norm
    });
  });

  // add traces to plots and record indices
  const rawPlot = document.getElementById('raw-plot-div');
  const normPlot = document.getElementById('normalized-plot-div');
  const rawCurrentTraceCount = rawPlot && rawPlot.data ? rawPlot.data.length : 0;
  const normCurrentTraceCount = normPlot && normPlot.data ? normPlot.data.length : 0;

  Plotly.addTraces('raw-plot-div', rawRegressionTraces).then(() => {
    const newRawIndices = Array.from({ length: rawRegressionTraces.length }, (_, i) => rawCurrentTraceCount + i);
    rawTraceIndicesBySelection.set(selectionCounter, newRawIndices);
  }).catch(err => console.error(err));

  Plotly.addTraces('normalized-plot-div', normRegressionTraces).then(() => {
    const newNormIndices = Array.from({ length: normRegressionTraces.length }, (_, i) => normCurrentTraceCount + i);
    normTraceIndicesBySelection.set(selectionCounter, newNormIndices);
  }).catch(err => console.error(err));

  if (photoMode && newRegressionCondition) regressionConditions[selectionCounter] = newRegressionCondition;
  regressionResults.sort((a,b) => a.start_time - b.start_time);
  refreshRegressionTable();
}

// ======================
// 7) Regression table
// ======================
function refreshRegressionTable() {
  const tableDiv = document.getElementById('regression-results-table');
  const downloadDiv = document.getElementById('xlsx-download-section');
  const earlyDownloadDiv = document.getElementById('early-xlsx-download-section');

  if (regressionResults.length === 0) {
    if (tableDiv) tableDiv.innerHTML = '';
    if (downloadDiv) downloadDiv.style.display = 'none';
    if (earlyDownloadDiv && document.getElementById('normalized-container').style.display === 'block') {
      earlyDownloadDiv.style.display = 'block';
    }
    const tabsCont = document.getElementById('results-tabs-container');
    if (tabsCont) tabsCont.style.display = 'none';
    renderCalibrationSection();
    renderNormFactorSection();
    renderSlopeCharts();
    renderPhotoRates();
    renderCalibratedPlots();
    renderRecalcTab();
    return;
  }

  // Swap buttons: hide early download, show summary download
  if (earlyDownloadDiv) earlyDownloadDiv.style.display = 'none';
  if (downloadDiv) downloadDiv.style.display = 'block';

  const grouped = {};
  regressionResults.forEach(r => {
    if (!grouped[r.selectionId]) grouped[r.selectionId] = [];
    grouped[r.selectionId].push(r);
  });
  let selectionIds = Object.keys(grouped).map(Number);

  // Sort selection IDs per current sort settings
  if (regressionSortKey === 'id') {
    selectionIds.sort((a, b) => regressionSortDir === 'asc' ? a - b : b - a);
  } else {
    selectionIds.sort((a, b) => {
      const tA = grouped[a][0].start_time;
      const tB = grouped[b][0].start_time;
      return regressionSortDir === 'asc' ? tA - tB : tB - tA;
    });
  }

  const selectedModel = (document.querySelector('select[name="MIMS_model"]') || {}).value || 'HPR40';

  function r2Badge(val) {
    if (typeof val !== 'number' || Number.isNaN(val)) return `<span class="badge badge-secondary">—</span>`;
    const display = val.toFixed(4);
    if (val >= 0.99) return `<span class="badge badge-success">${display}</span>`;
    if (val >= 0.95) return `<span class="badge badge-warning text-dark">${display}</span>`;
    return `<span class="badge badge-danger">${display}</span>`;
  }

  function slopeStr(v) {
    return (typeof v === 'number' && !Number.isNaN(v)) ? v.toExponential(3) : '—';
  }

  // Check if any signal has an active calibration
  const uniqueSignals = [...new Set(regressionResults.map(r => r.signal))];
  const hasCal = uniqueSignals.some(s => mimsCalibrations[s] && mimsCalibrations[s].type !== 'none');

  // Sort toolbar
  const sortDir = regressionSortDir === 'asc' ? '&#9650;' : '&#9660;';
  let html = `
  <div class="d-flex align-items-center mb-2" style="gap:6px; flex-wrap:wrap;">
    <span class="small text-muted font-weight-bold mr-1">Sort:</span>
    <button class="btn btn-sm ${regressionSortKey === 'id' ? 'btn-secondary' : 'btn-outline-secondary'}"
            onclick="setRegressionSort('id')" style="font-size:0.8em; padding:2px 8px;">
      # ${regressionSortKey === 'id' ? sortDir : '&#8597;'}
    </button>
    <button class="btn btn-sm ${regressionSortKey === 'time' ? 'btn-secondary' : 'btn-outline-secondary'}"
            onclick="setRegressionSort('time')" style="font-size:0.8em; padding:2px 8px;">
      Time ${regressionSortKey === 'time' ? sortDir : '&#8597;'}
    </button>
  </div>
  <div id="regression-accordion">`;

  selectionIds.forEach((sel) => {
    const rows = grouped[sel];
    const first = rows[0];
    const startMin = first.start_time.toFixed(2);
    const endMin = first.end_time.toFixed(2);
    const timeExtra = selectedModel === 'HPR40'
      ? ` &nbsp;<small class="text-muted">(${first.start_time_ms} – ${first.end_time_ms} ms)</small>`
      : '';
    const collapseId = `regression-collapse-${sel}`;
    const headingId  = `regression-heading-${sel}`;
    const cond = regressionConditions[sel] || null;
    const condBadge = cond === 'light' ? ` <span class="badge badge-warning ml-1">&#9728; Light</span>`
                    : cond === 'dark'  ? ` <span class="badge badge-secondary ml-1">&#9790; Dark</span>` : '';

    html += `
    <div class="card mb-2 shadow-sm">
      <div class="card-header p-0" id="${headingId}" style="background:#f0f4ff;">
        <div class="d-flex align-items-center">
          <button class="btn btn-link collapsed flex-grow-1 text-left d-flex align-items-center px-3 py-2"
                  type="button"
                  data-toggle="collapse"
                  data-target="#${collapseId}"
                  aria-expanded="false"
                  aria-controls="${collapseId}"
                  style="text-decoration:none; color:inherit;">
            <span class="flex-grow-1">
              <strong>Regression coefficients #${sel}</strong>${condBadge}
              <span class="text-muted ml-2" style="font-size:0.88em;">&#9201; ${startMin} – ${endMin} min${timeExtra}</span>
            </span>
            <span style="font-size:0.8em; margin-right:4px;">&#9660;</span>
          </button>
          ${photoMode ? (() => {
            const cond = regressionConditions[sel] || null;
            return `<div class="btn-group btn-group-sm mr-1" role="group" style="white-space:nowrap;">
              <button type="button" class="btn ${cond === 'light' ? 'btn-warning' : 'btn-outline-secondary'}"
                      style="font-size:0.75em; padding:1px 7px;"
                      onclick="setPhotoCondition(${sel},'light')">&#9728; Light</button>
              <button type="button" class="btn ${cond === 'dark' ? 'btn-secondary' : 'btn-outline-secondary'}"
                      style="font-size:0.75em; padding:1px 7px;"
                      onclick="setPhotoCondition(${sel},'dark')">&#9790; Dark</button>
            </div>`;
          })() : ''}
          <button class="btn btn-sm btn-outline-danger mr-2"
                  style="font-size:0.78em; padding:2px 8px; white-space:nowrap;"
                  onclick="deleteRegression(${sel})" title="Remove regression #${sel}">&#10005; Remove</button>
        </div>
      </div>
      <div id="${collapseId}" class="collapse"
           aria-labelledby="${headingId}">
        <div class="card-body p-0">
          <table class="table table-sm table-hover mb-0" style="font-size:0.88em;">
            <thead class="thead-light">
              <tr>
                <th style="width:20%">Signal</th>
                <th>Slope raw data<br><small>(signal/min)</small></th>
                <th>R² raw</th>
                <th>Slope normalized data<br><small>(signal/min)</small></th>
                <th>R² normalized</th>
                ${hasCal ? '<th>Calibrated rate</th>' : ''}
                ${mimsNormFactor ? `<th>Rate / ${mimsNormFactor.unit}</th>` : ''}
                ${mimsNormFactor && mimsNormFactor.mode === 'multi' ? '<th>Sample</th>' : ''}
              </tr>
            </thead>
            <tbody>`;

    rows.forEach(r => {
      const unit = r.unit ? ` [${r.unit}]` : '';
      let calCell = '';
      if (hasCal) {
        const cal = mimsActiveCal(r.signal);
        const cr = mimsCalibratedRate(r);
        if (cal) {
          if (!isNaN(cr.value)) {
            const rate = cr.value;
            const rateUnit = cal.unit || 'r.u.';
            const calNote = cal.type === 'points'
              ? `<small class="text-muted d-block">${cal.nPoints} pts, cal R²=${typeof cal.calR2 === 'number' ? cal.calR2.toFixed(3) : '?'}</small>`
              : `<small class="text-muted d-block">manual</small>`;
            calCell = `<td><code>${rate.toExponential(3)} ${rateUnit}/min</code>${calNote}</td>`;
          } else {
            calCell = `<td><span class="badge badge-secondary">—</span></td>`;
          }
        } else {
          calCell = `<td><span class="text-muted small">no cal.</span></td>`;
        }
      }
      const rc = recalcRate(r);
      const rcCell = mimsNormFactor
        ? `<td>${rc ? `<code>${rc.value.toExponential(3)}</code><small class="text-muted d-block">${rc.unit}</small>` : '<span class="badge badge-secondary">—</span>'}</td>`
        : '';
      const sampleCell = (mimsNormFactor && mimsNormFactor.mode === 'multi')
        ? `<td><small>${rc && rc.sampleName ? rc.sampleName : '<span class="text-muted">—</span>'}</small></td>`
        : '';
      html += `
              <tr>
                <td><code>${r.signal}${unit}</code></td>
                <td><code>${slopeStr(r.slopeRaw)}</code></td>
                <td>${r2Badge(r.r2Raw)}</td>
                <td><code>${slopeStr(r.slopeNorm)}</code></td>
                <td>${r2Badge(r.r2Norm)}</td>
                ${calCell}
                ${rcCell}
                ${sampleCell}
              </tr>`;
    });

    html += `
            </tbody>
          </table>
        </div>
      </div>
    </div>`;
  });

  html += `</div>`;

  if (tableDiv) tableDiv.innerHTML = html;
  const tabsCont = document.getElementById('results-tabs-container');
  if (tabsCont) tabsCont.style.display = 'block';
  renderCalibrationSection();
  renderNormFactorSection();
  renderSlopeCharts();
  renderPhotoRates();
  renderCalibratedPlots();
  renderRecalcTab();
}

// ======================
// 8) Clear all regression traces from plots (name-based, robust to index shifts)
// ======================
function clearRegressionTracesFromPlots() {
  ['raw-plot-div', 'normalized-plot-div'].forEach(divId => {
    const el = document.getElementById(divId);
    if (!el || !el.data) return;
    const toRemove = [];
    el.data.forEach((t, i) => {
      if (t.name && /^Selection \d+ Fit:/.test(t.name)) toRemove.push(i);
    });
    if (toRemove.length) {
      try { Plotly.deleteTraces(divId, toRemove.sort((a, b) => b - a)); } catch(e){ console.error(e); }
    }
  });
  rawTraceIndicesBySelection.clear();
  normTraceIndicesBySelection.clear();
}

// Delete a single regression by ID (name-based trace lookup)
function deleteRegression(selectionId) {
  ['raw-plot-div', 'normalized-plot-div'].forEach(divId => {
    const el = document.getElementById(divId);
    if (!el || !el.data) return;
    const toRemove = [];
    el.data.forEach((t, i) => {
      if (t.name && t.name.startsWith(`Selection ${selectionId} Fit:`)) toRemove.push(i);
    });
    if (toRemove.length) {
      try { Plotly.deleteTraces(divId, toRemove.sort((a, b) => b - a)); } catch(e){ console.error(e); }
    }
  });
  regressionResults = regressionResults.filter(r => r.selectionId !== selectionId);
  rawTraceIndicesBySelection.delete(selectionId);
  normTraceIndicesBySelection.delete(selectionId);
  refreshRegressionTable();
}

// Toggle sort key / direction for the regression accordion
function setRegressionSort(key) {
  if (regressionSortKey === key) {
    regressionSortDir = regressionSortDir === 'asc' ? 'desc' : 'asc';
  } else {
    regressionSortKey = key;
    regressionSortDir = 'asc';
  }
  refreshRegressionTable();
}

// ======================
// 9) Excel exports — shared builder (website/xlsx_export.py via CyanoExport, built in
//    memory on the server, nothing stored). Layout: .claude/docs/export_format.md, "MIMS".
// ======================

const MIMS_SIGN_CONVENTION =
  'Slopes and rates are signed: > 0 = the gas signal rises in the medium (net release, e.g. O2 evolution), ' +
  '< 0 = it falls (net uptake). Net = slope measured in light; Resp. = slope measured in dark; ' +
  'Gross = Net - Resp. (light - dark) = Net + |Resp.| for a negative dark slope.';
const MIMS_PAIRING_RULE =
  'Each light regression is paired with the dark regression of the same signal whose midpoint is nearest in time. ' +
  'Net, resp. and gross per sample factor all use the LIGHT regression\'s sample factor ' +
  '(a dark-only row uses the dark regression\'s sample).';
const MIMS_SIGN_SHORT = 'Net = light slope; Resp. = dark slope; Gross = Net - Resp.; > 0 = release into the medium';

// Slope used for every derived rate: normalized-signal slope, raw slope when the normalized fit failed.
function mimsBaseSlope(r) {
  return (typeof r.slopeNorm === 'number' && !isNaN(r.slopeNorm)) ? r.slopeNorm : r.slopeRaw;
}

// Active calibration of a signal (or null).
function mimsActiveCal(signal) {
  const cal = mimsCalibrations[signal];
  return (cal && cal.type !== 'none' && typeof cal.slope === 'number' && !isNaN(cal.slope)) ? cal : null;
}

// Calibrated rate of one regression row: { value (NaN if no slope), unit } or null (signal not calibrated).
function mimsCalibratedRate(r) {
  const cal = mimsActiveCal(r.signal);
  if (!cal) return null;
  const s = mimsBaseSlope(r);
  return { value: (typeof s === 'number' && !isNaN(s)) ? s * cal.slope : NaN, unit: `${cal.unit || 'r.u.'}/min` };
}

// Unit of a per-sample-factor rate of a signal (null without a sample factor).
function mimsPerFactorUnit(signal) {
  if (!mimsNormFactor) return null;
  const cal = mimsActiveCal(signal);
  return cal ? `${cal.unit || 'r.u.'} / ${mimsNormFactor.unit} / min` : `r.u. / ${mimsNormFactor.unit} / min`;
}

// Normalisation reference: the row nearest to the requested time point. Single source for
// the normalized plot, the regressions and the exported Data sheet.
function mimsNormReference() {
  const refField = document.getElementById('normalize-by-select').value;
  const tpValue = parseFloat(document.getElementById('norm-timepoint').value);
  let refRowIndex = 0, bestDiff = Infinity;
  mimsRawData.forEach((row, i) => {
    const diff = Math.abs((row[mimsXField] || 0) - tpValue);
    if (diff < bestDiff) { bestDiff = diff; refRowIndex = i; }
  });
  const refRow = mimsRawData[refRowIndex] || {};
  return { refField, tpValue, refRowIndex, refTime: refRow[mimsXField], refInitialValue: refRow[refField] };
}

// Drift-corrected (normalized) value of one sample; null when not computable.
function mimsNormalize(val, refVal, refInitialValue) {
  return (typeof val === 'number' && typeof refVal === 'number' && refVal !== 0)
    ? val / (refVal / refInitialValue) : null;
}

// Light/dark photosynthesis rows: the single computation behind the on-screen
// Photosynthesis Rates table and the 'Photosynthesis' export sheet.
// Row: { signal, light, paired, net, resp, gross, netCal, respCal, grossCal, unit, rc }
function mimsPhotoRows() {
  if (!photoMode || regressionResults.length === 0) return [];
  const uniqueSignals = [...new Set(regressionResults.map(r => r.signal))];
  const lights = regressionResults.filter(r => regressionConditions[r.selectionId] === 'light');
  const darks  = regressionResults.filter(r => regressionConditions[r.selectionId] === 'dark');
  const mid = r => (r.start_time + r.end_time) / 2;
  const rows = [];
  uniqueSignals.forEach(signal => {
    const sigLights = lights.filter(r => r.signal === signal);
    const sigDarks  = darks.filter(r => r.signal === signal);
    const cal = mimsActiveCal(signal);
    const toReal = v => (cal && v != null) ? v * cal.slope : null;
    const unit = cal ? (cal.unit || 'r.u.') : null;
    sigLights.forEach(light => {
      // nearest dark by midpoint time
      const paired = sigDarks.length > 0
        ? sigDarks.reduce((best, d) => Math.abs(mid(d) - mid(light)) < Math.abs(mid(best) - mid(light)) ? d : best)
        : null;
      const net   = mimsBaseSlope(light);
      const resp  = paired ? mimsBaseSlope(paired) : null;
      const gross = paired ? net - resp : null;
      rows.push({ signal, light, paired, net, resp, gross,
        netCal: toReal(net), respCal: toReal(resp), grossCal: toReal(gross), unit,
        rc: photoRecalcRates(signal, light, net, resp, gross) });
    });
    // Dark-only entries (no light for this signal): respiration alone
    if (sigLights.length === 0) {
      sigDarks.forEach(dark => {
        const resp = mimsBaseSlope(dark);
        rows.push({ signal, light: null, paired: dark, net: null, resp, gross: null,
          netCal: null, respCal: toReal(resp), grossCal: null, unit,
          rc: photoRecalcRates(signal, dark, null, resp, null) });
      });
    }
  });
  return rows;
}

// 'Data' sheet (time series) shared by both exports: { columns, rows }.
// Times and signals are full-precision numbers.
function buildMimsDataRows(selectedModel) {
  const ref = mimsNormReference();
  const isHPR = selectedModel === 'HPR40';
  const columns = [
    isHPR ? { key: 't_ms', label: 'Time', unit: 'ms' } : { key: 't_s', label: 'Time', unit: 's' },
    { key: 't_min', label: 'Time', unit: 'min' },
  ];
  // No number formats here: unformatted cells take the builder's fast path (long time series)
  mimsYFields.forEach((f, i) => columns.push({ key: `raw${i}`, label: f, unit: mimsFieldUnits[f] || '' }));
  mimsYFields.forEach((f, i) => columns.push({ key: `norm${i}`, label: `${f} normalized to ${ref.refField}`,
                                              unit: mimsFieldUnits[f] || '' }));
  const rows = mimsRawData.map(row => {
    const out = [isHPR ? row['ms'] : row['Time'], typeof row['min'] === 'number' ? row['min'] : null];
    mimsYFields.forEach(f => out.push(row[f]));
    mimsYFields.forEach(f => {
      const v = row[f];
      const n = mimsNormalize(v, row[ref.refField], ref.refInitialValue);
      // blank = no raw value (not applicable); n.d. = raw value present but reference unusable
      out.push(n !== null ? n : (typeof v === 'number' ? NaN : null));
    });
    return out;
  });
  return { columns, rows };
}

function mimsExportContext() {
  const sel = document.querySelector('select[name="MIMS_model"]');
  const model = (sel || {}).value || 'HPR40';
  const opt = sel ? sel.options[sel.selectedIndex] : null;
  const file = selectedFile ? selectedFile.name : '';
  const base = file ? file.replace(/\.[^/.]+$/, '') : 'MIMS';
  return {
    model,
    modelLabel: opt ? opt.textContent.replace(/\s+/g, ' ').trim() : model,
    file,
    dataset: base.replace(/\./g, '_'),
  };
}

function mimsSignalLabel(f) {
  const u = mimsFieldUnits[f];
  return u ? `${f} (${u})` : `${f} (unit unknown)`;
}

function mimsInfoPairs(ctx) {
  const ref = mimsNormReference();
  const refUnit = mimsFieldUnits[ref.refField];
  return [
    ['File', ctx.file],
    ['Instrument / software', ctx.modelLabel],
    ['Signals (unit)', mimsYFields.map(mimsSignalLabel).join('; ')],
    ['Time columns', ctx.model === 'HPR40'
      ? 'Time (ms) as in the file; Time (min) = ms / 60000'
      : 'Time (s) = relative time from the file; Time (min) = s / 60'],
    ['Data rows', mimsRawData.length],
    ['Normalisation reference signal', ref.refField],
    ['Normalisation time requested (min)', ref.tpValue],
    ['Normalisation time used (min)', ref.refTime],
    [`Reference initial value${refUnit ? ` (${refUnit})` : ''}`, ref.refInitialValue],
    ['Normalisation formula', 'normalized = signal / (reference / reference initial value): drift correction, same unit as the signal'],
  ];
}

function mimsSampleFactorInfo() {
  if (!mimsNormFactor) return [['Sample factor', 'none']];
  const out = [['Sample factor unit', mimsNormFactor.unit]];
  if (mimsNormFactor.mode === 'single') {
    out.push(['Sample factor mode', 'single value']);
    out.push(['Sample factor value', mimsNormFactor.value]);
  } else {
    out.push(['Sample factor mode', 'multiple samples (time intervals)']);
    out.push(['Samples', mimsNormFactor.samples.map(s =>
      `${s.name}: ${s.start} - ${s.end === Infinity ? 'end' : s.end} min = ${s.value} ${mimsNormFactor.unit}`).join('; ')]);
    out.push(['Sample assignment', 'a regression belongs to the first sample interval containing its midpoint (start <= midpoint < end)']);
  }
  out.push(['Per-factor rate', 'rate per sample factor = (calibrated rate, or the slope if not calibrated) / sample factor value']);
  return out;
}

// ── Chart images (Plotly PNG), one stitched image per section ─────────────
async function mimsCaptureChartImages() {
  renderSlopeCharts();
  renderPhotoRatePlots();
  renderCalibratedPlots();
  renderRecalcTab();
  // Wait for two animation frames so requestAnimationFrame inside each render completes
  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));

  const CHART_W = 900, CHART_H = 420, COLS = 2;
  // Stitch base64 PNGs into one grid image (each chart drawn at exactly CHART_W × CHART_H).
  const stitchImages = async (base64Array) => {
    if (!base64Array.length) return null;
    const cols = Math.min(COLS, base64Array.length);
    const rowCount = Math.ceil(base64Array.length / cols);
    const canvas = document.createElement('canvas');
    canvas.width  = CHART_W * cols;
    canvas.height = CHART_H * rowCount;
    const ctx = canvas.getContext('2d');
    ctx.fillStyle = '#ffffff';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    for (let i = 0; i < base64Array.length; i++) {
      const img = new Image();
      await new Promise(resolve => { img.onload = resolve; img.src = 'data:image/png;base64,' + base64Array[i]; });
      ctx.drawImage(img, (i % cols) * CHART_W, Math.floor(i / cols) * CHART_H, CHART_W, CHART_H);
    }
    return canvas.toDataURL('image/png').split(',')[1];
  };
  const images = [];
  const push = async (title, pngs) => {
    const combined = await stitchImages(pngs);
    if (combined) images.push({ title, png_b64: combined });
  };

  // Raw + normalized plots (zoom reset to show all data and regression lines)
  await Plotly.relayout('raw-plot-div',        { 'xaxis.autorange': true, 'yaxis.autorange': true });
  await Plotly.relayout('normalized-plot-div', { 'xaxis.autorange': true, 'yaxis.autorange': true });
  await new Promise(r => requestAnimationFrame(r));
  try {
    const rawPng  = await Plotly.toImage(document.getElementById('raw-plot-div'),        { format: 'png', width: CHART_W, height: CHART_H, scale: 1 });
    const normPng = await Plotly.toImage(document.getElementById('normalized-plot-div'), { format: 'png', width: CHART_W, height: CHART_H, scale: 1 });
    await push('Data plots', [rawPng.split(',')[1], normPng.split(',')[1]]);
  } catch (e) { /* skip if plot capture fails */ }

  // Per-signal zoomed plots (raw, then normalized), drawn off-screen
  const ref = mimsNormReference();
  const refOk = typeof ref.refInitialValue === 'number' && ref.refInitialValue !== 0 && !isNaN(ref.refInitialValue);
  const zoomed = async (normalized) => {
    const pngs = [];
    for (const field of mimsYFields) {
      const unit = mimsFieldUnits[field] || null;
      const yOf = row => normalized ? mimsNormalize(row[field], row[ref.refField], ref.refInitialValue) : row[field];
      const slopeOf = r => normalized ? r.slopeNorm : r.slopeRaw;
      const traces = [{
        x: mimsRawData.map(row => row[mimsXField]), y: mimsRawData.map(yOf),
        mode: 'lines', name: field, line: { width: 2, color: mimsFieldColors[field] || undefined }
      }];
      // Regression lines (intercept from the window's data mean)
      const regs = regressionResults.filter(r => r.signal === field && typeof slopeOf(r) === 'number' && !isNaN(slopeOf(r)));
      for (const reg of regs) {
        const pts = mimsRawData
          .filter(row => { const t = row[mimsXField]; return typeof t === 'number' && t >= reg.start_time && t <= reg.end_time; })
          .map(row => { const y = yOf(row); return typeof y === 'number' ? { x: row[mimsXField], y } : null; })
          .filter(Boolean);
        if (pts.length < 2) continue;
        const xMean = pts.reduce((s, p) => s + p.x, 0) / pts.length;
        const yMean = pts.reduce((s, p) => s + p.y, 0) / pts.length;
        const b = yMean - slopeOf(reg) * xMean;
        traces.push({ x: [reg.start_time, reg.end_time], y: [slopeOf(reg) * reg.start_time + b, slopeOf(reg) * reg.end_time + b],
          mode: 'lines', name: `Sel ${reg.selectionId} fit`, line: { dash: 'dot', width: 2, color: mimsFieldColors[field] || 'black' },
          showlegend: false });
      }
      let xr = null;
      if (currentZoomRange) xr = [currentZoomRange.x0, currentZoomRange.x1];
      else if (regs.length > 0) {
        const minT = Math.min(...regs.map(r => r.start_time));
        const maxT = Math.max(...regs.map(r => r.end_time));
        const pad  = Math.max(0.05 * (maxT - minT), 0.1);
        xr = [minT - pad, maxT + pad];
      }
      let yr = null;
      if (xr) {
        let lo = Infinity, hi = -Infinity;
        for (const t of traces) for (let i = 0; i < t.x.length; i++) {
          const xv = t.x[i], yv = t.y[i];
          if (typeof yv !== 'number' || !isFinite(yv) || xv < xr[0] || xv > xr[1]) continue;
          if (yv < lo) lo = yv;
          if (yv > hi) hi = yv;
        }
        if (isFinite(lo) && isFinite(hi) && hi >= lo) {
          const pad = Math.max((hi - lo) * 0.12, Math.abs(hi) * 0.02, 1e-30);
          yr = [lo - pad, hi + pad];
        }
      }
      const yTitle = normalized ? (unit ? `Drift-corrected signal (${unit})` : 'Drift-corrected signal (unit unknown)')
                                : (unit ? `Signal (${unit})` : 'Signal (unit unknown)');
      const div = document.createElement('div');
      div.style.cssText = 'position:fixed;left:-9999px;top:-9999px;width:900px;height:420px;';
      document.body.appendChild(div);
      try {
        await Plotly.newPlot(div, traces, {
          title: { text: field, font: { size: 12 } },
          xaxis: { title: 'Time (min)', ...(xr ? { range: xr } : { autorange: true }) },
          yaxis: { title: yTitle, tickformat: '.1e', ...(yr ? { range: yr } : { autorange: true }) },
          showlegend: true, margin: { t: 45, r: 20, b: 50, l: 90 }
        }, { responsive: false, staticPlot: true });
        await new Promise(r => requestAnimationFrame(r));
        const png = await Plotly.toImage(div, { format: 'png', width: CHART_W, height: CHART_H, scale: 1 });
        pngs.push(png.split(',')[1]);
      } catch (e) { /* skip this signal */ }
      Plotly.purge(div);
      document.body.removeChild(div);
    }
    return pngs;
  };
  if (mimsYFields.length && mimsRawData.length) {
    await push('Zoomed raw plots', await zoomed(false));
    if (refOk) await push('Zoomed normalized plots', await zoomed(true));
  }

  const sections = [
    { id: 'slope-charts-section',      title: 'Slope plots' },
    { id: 'photo-rates-plots-section', title: 'Photosynthesis rate plots' },
    { id: 'calibrated-plots-section',  title: 'Calibrated plots' },
    { id: 'recalc-section',            title: 'Per-sample-factor plots' }
  ];
  for (const { id, title } of sections) {
    const sec = document.getElementById(id);
    if (!sec) continue;
    const pngs = [];
    for (const plotDiv of sec.querySelectorAll('.js-plotly-plot')) {
      try {
        const png = await Plotly.toImage(plotDiv, { format: 'png', width: CHART_W, height: CHART_H, scale: 1 });
        pngs.push(png.split(',')[1]);
      } catch (e) { /* skip if toImage fails */ }
    }
    await push(title, pngs);
  }
  return images;
}

// ── Analyzed workbook spec ────────────────────────────────────────────────
function buildMimsAnalyzedSpec(ctx, images) {
  const isHPR = ctx.model === 'HPR40';
  const isMulti = !!(mimsNormFactor && mimsNormFactor.mode === 'multi');
  const num = v => (typeof v === 'number') ? v : NaN;        // NaN → 'n.d.' (should exist)
  const sampleOf = r => { const s = getSampleForRegression(r); return s && s.name ? s.name : null; };
  const sampleMissing = r => !!mimsNormFactor && !getSampleForRegression(r);
  const NO_SAMPLE = 'regression midpoint outside every sample interval: per-factor rates n.d.';

  // One entry per interval (selection), chronological
  const firstOfSel = new Map();
  regressionResults.forEach(r => { if (!firstOfSel.has(r.selectionId)) firstOfSel.set(r.selectionId, r); });
  const intervals = [...firstOfSel.values()].sort((a, b) => a.start_time - b.start_time || a.selectionId - b.selectionId);
  const condOf = id => regressionConditions[id] || null;
  const midOf = r => (r.start_time + r.end_time) / 2;
  const ID = [{ key: 'Group', type: 'text' }, { key: 'Sample', type: 'text' }, { key: 'File', type: 'text' }];
  const T = fmt => ({ fmt: fmt || '0.00' });

  const intervalCols = [...ID,
    { key: 'sel', label: 'Interval #' },
    { key: 'cond', label: 'Condition', type: 'text' },
    { key: 'start_min', label: 'Start', unit: 'min', ...T() },
    { key: 'end_min', label: 'End', unit: 'min', ...T() },
    { key: 'mid_min', label: 'Midpoint', unit: 'min', ...T() },
    { key: 'start_s', label: 'Start', unit: 's', ...T('0.0') },
    { key: 'end_s', label: 'End', unit: 's', ...T('0.0') }];
  if (isHPR) intervalCols.push({ key: 'start_ms', label: 'Start', unit: 'ms' }, { key: 'end_ms', label: 'End', unit: 'ms' });
  intervalCols.push({ key: 'qc', label: 'QC note', type: 'text' });
  const intervalRows = intervals.map(r => ({
    Group: null, Sample: sampleOf(r), File: ctx.file, sel: r.selectionId, cond: condOf(r.selectionId),
    start_min: r.start_time, end_min: r.end_time, mid_min: midOf(r),
    start_s: r.start_time * 60, end_s: r.end_time * 60, start_ms: r.start_time_ms, end_ms: r.end_time_ms,
    qc: sampleMissing(r) ? NO_SAMPLE : null,
  }));

  // Rates_long: signals with at least one real fit
  const fin = v => typeof v === 'number' && isFinite(v);
  const fitSignals = mimsYFields.filter(f => regressionResults.some(r => r.signal === f && (fin(r.slopeRaw) || fin(r.slopeNorm))));
  const bySelSig = new Map(regressionResults.map(r => [`${r.selectionId}|${r.signal}`, r]));
  const rateCols = [...ID,
    { key: 'sel', label: 'Interval #' }, { key: 'cond', label: 'Condition', type: 'text' },
    { key: 'start_min', label: 'Start', unit: 'min', ...T() }, { key: 'end_min', label: 'End', unit: 'min', ...T() },
    { key: 'mid_min', label: 'Midpoint', unit: 'min', ...T() },
    { key: 'signal', label: 'Signal' },
    { key: 'qty', label: 'Quantity', type: 'text' },
    { key: 'value', label: 'Value', fmt: '0.000E+00' },
    { key: 'unit', label: 'Unit', type: 'text' },
    { key: 'r2', label: 'R²', fmt: '0.0000' },
    { key: 'basis', label: 'Slope basis', type: 'text' },
    { key: 'qc', label: 'QC note', type: 'text' }];
  const rateRows = [];
  intervals.forEach(iv => fitSignals.forEach(sig => {
    const r = bySelSig.get(`${iv.selectionId}|${sig}`);
    if (!r) return;
    const u = mimsFieldUnits[sig] ? `${mimsFieldUnits[sig]}/min` : 'a.u./min';
    const common = { Group: null, Sample: sampleOf(r), File: ctx.file, sel: r.selectionId, cond: condOf(r.selectionId),
      start_min: r.start_time, end_min: r.end_time, mid_min: midOf(r), signal: sig };
    const normOk = fin(r.slopeNorm);
    const base = mimsBaseSlope(r);
    const baseOk = fin(base);
    const basis = normOk ? 'normalized' : (baseOk ? 'raw' : null);
    const baseR2 = normOk ? r.r2Norm : r.r2Raw;
    const failNote = 'fit failed (fewer than 2 valid points or zero time spread)';
    rateRows.push({ ...common, qty: 'Slope raw', value: num(r.slopeRaw), unit: u, r2: num(r.r2Raw),
      basis: 'raw', qc: fin(r.slopeRaw) ? null : failNote });
    rateRows.push({ ...common, qty: 'Slope normalized', value: num(r.slopeNorm), unit: u, r2: num(r.r2Norm),
      basis: 'normalized', qc: normOk ? null : 'normalized fit failed' });
    const cr = mimsCalibratedRate(r);
    if (cr) rateRows.push({ ...common, qty: 'Calibrated rate', value: cr.value, unit: cr.unit,
      r2: baseOk ? num(baseR2) : NaN, basis, qc: baseOk ? (normOk ? null : 'normalized fit failed: raw slope used') : failNote });
    if (mimsNormFactor) {
      const rc = recalcRate(r);
      rateRows.push({ ...common, qty: 'Rate per sample factor', value: rc ? rc.value : NaN, unit: mimsPerFactorUnit(sig),
        r2: baseOk ? num(baseR2) : NaN, basis,
        qc: !baseOk ? failNote : (sampleMissing(r) ? NO_SAMPLE : (normOk ? null : 'normalized fit failed: raw slope used')) });
    }
  }));

  const sheets = [
    { name: 'Data', description: 'Time series: raw signals and signals normalized to the reference (drift-corrected); one row per scan',
      ...buildMimsDataRows(ctx.model), freeze_cols: 2 },
    { name: 'Intervals', description: 'One row per regression interval (selection): times in min, s' + (isHPR ? ', ms' : '') +
      '; Condition = light/dark tag (photosynthesis mode)', columns: intervalCols, rows: intervalRows },
    { name: 'Rates_long', description: 'One row per interval x signal x quantity (Value + Unit): raw and normalized slopes with R², ' +
      'calibrated rates and rates per sample factor. Only signals with at least one successful fit.',
      columns: rateCols, rows: rateRows, block_by: 'sel' },
  ];

  // Photosynthesis (light/dark pairs) — same rows as the on-screen table
  const photoRows = mimsPhotoRows();
  if (photoRows.length) {
    const pf = mimsNormFactor ? mimsNormFactor.unit : null;
    const pcols = [...ID, { key: 'signal', label: 'Signal' },
      { key: 'l_id', label: 'Light #' }, { key: 'l_start', label: 'Light start', unit: 'min', ...T() },
      { key: 'l_end', label: 'Light end', unit: 'min', ...T() }, { key: 'l_mid', label: 'Light midpoint', unit: 'min', ...T() },
      { key: 'd_id', label: 'Dark #' }, { key: 'd_start', label: 'Dark start', unit: 'min', ...T() },
      { key: 'd_end', label: 'Dark end', unit: 'min', ...T() },
      { key: 'net', label: 'Net slope', fmt: '0.000E+00' }, { key: 'resp', label: 'Resp. slope', fmt: '0.000E+00' },
      { key: 'gross', label: 'Gross slope', fmt: '0.000E+00' }, { key: 'slope_unit', label: 'Slope unit', type: 'text' },
      { key: 'net_cal', label: 'Net (cal.)', fmt: '0.000E+00' }, { key: 'resp_cal', label: 'Resp. (cal.)', fmt: '0.000E+00' },
      { key: 'gross_cal', label: 'Gross (cal.)', fmt: '0.000E+00' }, { key: 'cal_unit', label: 'Cal. unit', type: 'text' },
      { key: 'net_pf', label: 'Net per sample factor', fmt: '0.000E+00' },
      { key: 'resp_pf', label: 'Resp. per sample factor', fmt: '0.000E+00' },
      { key: 'gross_pf', label: 'Gross per sample factor', fmt: '0.000E+00' },
      { key: 'pf_unit', label: 'Per-factor unit', type: 'text' },
      { key: 'sign', label: 'Sign convention', type: 'text' },
      { key: 'qc', label: 'QC note', type: 'text' }];
    // value present → number; should exist but missing → NaN (n.d.); not applicable → null
    const v = (applicable, x) => !applicable ? null : (fin(x) ? x : NaN);
    const prows = photoRows.map(p => {
      const hasL = !!p.light, hasD = !!p.paired;
      const refReg = p.light || p.paired;
      const sigU = mimsFieldUnits[p.signal] ? `${mimsFieldUnits[p.signal]}/min` : 'a.u./min';
      const pfOk = !!mimsNormFactor;
      const notes = [];
      if (hasL && !hasD) notes.push('no dark regression for this signal: resp. and gross not applicable');
      if (!hasL) notes.push('dark-only row (no light regression for this signal)');
      if (pfOk && !p.rc) notes.push(NO_SAMPLE);
      return {
        Group: null, Sample: p.rc && p.rc.sampleName ? p.rc.sampleName : null, File: ctx.file, signal: p.signal,
        l_id: hasL ? p.light.selectionId : null, l_start: hasL ? p.light.start_time : null,
        l_end: hasL ? p.light.end_time : null, l_mid: hasL ? midOf(p.light) : null,
        d_id: hasD ? p.paired.selectionId : null, d_start: hasD ? p.paired.start_time : null, d_end: hasD ? p.paired.end_time : null,
        net: v(hasL, p.net), resp: v(hasD, p.resp), gross: v(hasL && hasD, p.gross), slope_unit: sigU,
        net_cal: v(hasL && p.unit, p.netCal), resp_cal: v(hasD && p.unit, p.respCal), gross_cal: v(hasL && hasD && p.unit, p.grossCal),
        cal_unit: p.unit ? `${p.unit}/min` : null,
        net_pf: v(hasL && pfOk, p.rc && p.rc.net), resp_pf: v(hasD && pfOk, p.rc && p.rc.resp),
        gross_pf: v(hasL && hasD && pfOk, p.rc && p.rc.gross),
        pf_unit: pfOk ? mimsPerFactorUnit(p.signal) : null,
        sign: MIMS_SIGN_SHORT, qc: notes.length ? notes.join('; ') : null,
      };
    });
    sheets.push({ name: 'Photosynthesis', description: 'One row per signal x light regression with its paired dark regression: ' +
      'net, respiration and gross as slopes, calibrated (cal.) and per sample factor' + (pf ? ` (${pf})` : '') +
      '. ' + MIMS_PAIRING_RULE, columns: pcols, rows: prows });
  }

  // Calibration + points
  const calSignals = Object.keys(mimsCalibrations).filter(s => mimsActiveCal(s));
  if (calSignals.length) {
    sheets.push({ name: 'Calibration', description: 'One row per calibrated signal: concentration = a x signal + b; calibrated rate = slope x a',
      columns: [{ key: 'File', type: 'text' }, { key: 'signal', label: 'Signal' },
        { key: 'sig_unit', label: 'Signal unit', type: 'text' }, { key: 'type', label: 'Calibration type', type: 'text' },
        { key: 'unit', label: 'Target unit', type: 'text' }, { key: 'a', label: 'Slope a (target unit per signal unit)' },
        { key: 'b', label: 'Intercept b (target unit)' }, { key: 'n', label: 'N points' }, { key: 'r2', label: 'Calibration R²', fmt: '0.0000' }],
      rows: calSignals.map(s => { const c = mimsCalibrations[s]; const pts = c.type === 'points';
        return { File: ctx.file, signal: s, sig_unit: mimsFieldUnits[s] || null,
          type: c.type === 'manual' ? 'manual (slope/intercept)' : 'multi-point linear fit', unit: c.unit || null,
          a: num(c.slope), b: typeof c.intercept === 'number' ? c.intercept : NaN,
          n: pts ? c.nPoints : null, r2: pts ? num(c.calR2) : null }; }) });
    const pointRows = [];
    calSignals.forEach(s => { const c = mimsCalibrations[s];
      if (c.type === 'points' && Array.isArray(c.points))
        c.points.forEach(([x, y], i) => pointRows.push({ File: ctx.file, signal: s, i: i + 1, x, y, unit: c.unit || null })); });
    if (pointRows.length) sheets.push({ name: 'Calibration_points', description: 'Calibration pairs used in the multi-point fits (long table)',
      columns: [{ key: 'File', type: 'text' }, { key: 'signal', label: 'Signal' }, { key: 'i', label: 'Point #' },
        { key: 'x', label: 'Signal value' }, { key: 'y', label: 'Concentration' }, { key: 'unit', label: 'Concentration unit', type: 'text' }],
      rows: pointRows });
  }

  // Plot-ready sheets + native Excel charts
  const charts = [];
  if (intervals.length && fitSignals.length) {
    const cols = [{ key: 'sel', label: 'Interval #' }, { key: 'cond', label: 'Condition', type: 'text' },
                  { key: 'mid', label: 'Midpoint', unit: 'min', ...T() }];
    const unitOf = sig => { const c = mimsActiveCal(sig); return c ? `${c.unit || 'r.u.'}/min`
      : (mimsFieldUnits[sig] ? `${mimsFieldUnits[sig]}/min` : 'a.u./min'); };
    fitSignals.forEach((sig, i) => cols.push({ key: `s${i}`, label: sig, unit: unitOf(sig), fmt: '0.000E+00' }));
    const rows = intervals.map(iv => {
      const row = { sel: iv.selectionId, cond: condOf(iv.selectionId), mid: midOf(iv) };
      fitSignals.forEach((sig, i) => {
        const r = bySelSig.get(`${iv.selectionId}|${sig}`);
        const cr = r ? mimsCalibratedRate(r) : null;
        row[`s${i}`] = r ? (cr ? cr.value : num(mimsBaseSlope(r))) : NaN;
      });
      return row;
    });
    sheets.push({ name: 'Rates_plot', description: 'Plot-ready: one row per interval, one column per signal: calibrated rate if the signal ' +
      'is calibrated, else the slope (normalized basis); source of the rate charts', columns: cols, rows, freeze_cols: 3 });
    fitSignals.forEach((sig, i) => charts.push({ title: `${sig}: rate per interval`, type: 'scatter', source: 'Rates_plot',
      x: 'mid', y: [`s${i}`], x_title: 'Interval midpoint (min)', y_title: unitOf(sig), markers_only: true }));
  }
  if (photoRows.length) {
    const lightRows = photoRows.filter(p => p.light);
    const lightIds = [...new Set(lightRows.map(p => p.light.selectionId))];
    const sigs = [...new Set(lightRows.map(p => p.signal))].filter(s => fitSignals.includes(s));
    if (lightIds.length && sigs.length) {
      const cols = [{ key: 'l_id', label: 'Light #' }, { key: 'l_mid', label: 'Light midpoint', unit: 'min', ...T() }];
      const unitOf = sig => { const c = mimsActiveCal(sig); return c ? `${c.unit || 'r.u.'}/min`
        : (mimsFieldUnits[sig] ? `${mimsFieldUnits[sig]}/min` : 'a.u./min'); };
      sigs.forEach((sig, i) => ['net', 'resp', 'gross'].forEach(q =>
        cols.push({ key: `${q}${i}`, label: `${sig} ${q === 'resp' ? 'resp.' : q}`, unit: unitOf(sig), fmt: '0.000E+00' })));
      const rows = lightIds.map(id => {
        const any = lightRows.find(p => p.light.selectionId === id);
        const row = { l_id: id, l_mid: midOf(any.light) };
        sigs.forEach((sig, i) => {
          const p = lightRows.find(q => q.signal === sig && q.light.selectionId === id);
          // same values as the on-screen photosynthesis plots: calibrated if the signal is calibrated
          const val = (raw, c) => { const x = p.unit ? c : raw; return fin(x) ? x : NaN; };
          row[`net${i}`]   = p ? val(p.net, p.netCal) : NaN;
          row[`resp${i}`]  = p && p.paired ? val(p.resp, p.respCal) : null;
          row[`gross${i}`] = p && p.paired ? val(p.gross, p.grossCal) : null;
        });
        return row;
      });
      sheets.push({ name: 'Photo_plot', description: 'Plot-ready: one row per light regression; net, resp. and gross per signal ' +
        '(calibrated if the signal is calibrated, else slopes); source of the photosynthesis charts', columns: cols, rows, freeze_cols: 2 });
      sigs.forEach((sig, i) => charts.unshift({ title: `${sig}: net, respiration, gross`, type: 'scatter', source: 'Photo_plot',
        x: 'l_mid', y: [`net${i}`, `resp${i}`, `gross${i}`], x_title: 'Light midpoint (min)', y_title: unitOf(sig), markers_only: true }));
    }
  }
  if (charts.length) sheets.push({ name: 'Charts', kind: 'charts', description: 'Native Excel charts of the rates (read the plot-ready sheets; ' +
    'n.d. cells plot as 0)', charts: charts.slice(0, 60) });
  if (images && images.length) sheets.push({ name: 'Plots', kind: 'images', description: 'Chart images as shown in the app (PNG)', images });

  const info = mimsInfoPairs(ctx).concat([
    ['Regression', 'ordinary least-squares line over each interval (time in min): slope per min, R² of that fit'],
    ['Slope basis for rates', 'calibrated and per-factor rates use the normalized-signal slope; the raw slope when the normalized fit failed'],
    ['Intervals', intervals.length],
    ['Photosynthesis mode', photoMode ? 'on' : 'off'],
    ['Sign convention', MIMS_SIGN_CONVENTION],
    ['Pairing rule', MIMS_PAIRING_RULE],
    ['Calibration', calSignals.length ? calSignals.map(s => `${s}: ${mimsCalibrations[s].type}, a = ${mimsCalibrations[s].slope}, ` +
      `unit ${mimsCalibrations[s].unit || 'r.u.'}`).join('; ') : 'none'],
  ]).concat(mimsSampleFactorInfo()).concat([
    ['ID columns', 'Group is blank (MIMS has no user groups); Sample = sample name in multiple-sample mode, blank otherwise; File = data file'],
  ]);
  return { tool: 'mims', dataset: ctx.dataset, filename: CyanoExport.filename('mims', `${ctx.dataset}_analyzed`), info, sheets };
}

function buildMimsDataSpec(ctx) {
  return {
    tool: 'mims', dataset: ctx.dataset, filename: CyanoExport.filename('mims', `${ctx.dataset}_data`),
    info: mimsInfoPairs(ctx),
    sheets: [{ name: 'Data', description: 'Time series: raw signals and signals normalized to the reference (drift-corrected); one row per scan',
               ...buildMimsDataRows(ctx.model), freeze_cols: 2 }],
  };
}

document.getElementById('download-xlsx').addEventListener('click', async function() {
  if (!mimsRawData.length) { alert('No data available for export.'); return; }
  const btn = this;
  const label = btn.innerHTML;
  btn.disabled = true;
  btn.textContent = 'Exporting…';
  try {
    const ctx = mimsExportContext();
    const images = await mimsCaptureChartImages();
    await CyanoExport.download(buildMimsAnalyzedSpec(ctx, images));
  } catch (err) {
    console.error('XLSX export error:', err);
    alert('Export failed: ' + err.message);
  } finally {
    btn.disabled = false;
    btn.innerHTML = label;
  }
});

// ======================
// 9b) Early data-only XLSX export (no regression sheets)
// ======================
document.getElementById('download-early-xlsx').addEventListener('click', async function() {
  if (!mimsRawData.length) { alert('No data available for export.'); return; }
  const btn = this;
  const label = btn.innerHTML;
  btn.disabled = true;
  try {
    await CyanoExport.download(buildMimsDataSpec(mimsExportContext()));
  } catch (err) {
    console.error('XLSX export error:', err);
    alert('Export failed: ' + err.message);
  } finally {
    btn.disabled = false;
    btn.innerHTML = label;
  }
});
// ======================
// 10) Photosynthesis rate calculation
// ======================
function togglePhotoMode() {
  photoMode = !photoMode;
  if (!photoMode) { newRegressionCondition = null; regressionConditions = {}; }
  const btn = document.getElementById('photo-mode-btn');
  if (btn) {
    btn.classList.toggle('btn-success', photoMode);
    btn.classList.toggle('btn-outline-success', !photoMode);
    btn.textContent = photoMode ? '🌿 Photosynthesis mode ON' : '🌿 Photosynthesis rates';
  }
  // Show/hide photo tabs
  ['tab-photo-li', 'tab-photoplot-li'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.style.display = photoMode ? 'block' : 'none';
  });
  // If turning off and a photo tab is active, switch to slope-plots tab
  if (!photoMode) {
    const activeLink = document.querySelector('#resultsTabs .nav-link.active');
    if (activeLink && (activeLink.getAttribute('href') === '#tab-photo' || activeLink.getAttribute('href') === '#tab-photo-plots')) {
      const slopeLink = document.querySelector('a[href="#tab-slope-plots"]');
      if (slopeLink) $(slopeLink).tab('show');
    }
  }
  // Show/hide pre-select group
  const preselectGroup = document.getElementById('photo-preselect-group');
  if (preselectGroup) preselectGroup.style.display = photoMode ? 'flex' : 'none';
  if (photoMode) setNewRegCond('light'); else refreshRegressionTable();
}

function setNewRegCond(cond) {
  newRegressionCondition = cond;
  ['preselect-none-btn', 'preselect-light-btn', 'preselect-dark-btn'].forEach(id => {
    const el = document.getElementById(id);
    if (el) { el.classList.remove('btn-secondary', 'btn-warning', 'btn-outline-secondary', 'btn-outline-warning'); }
  });
  const noneBtn  = document.getElementById('preselect-none-btn');
  const lightBtn = document.getElementById('preselect-light-btn');
  const darkBtn  = document.getElementById('preselect-dark-btn');
  if (cond === 'light') {
    if (lightBtn) lightBtn.classList.add('btn-warning');
    if (noneBtn)  noneBtn.classList.add('btn-outline-secondary');
    if (darkBtn)  darkBtn.classList.add('btn-outline-secondary');
  } else if (cond === 'dark') {
    if (darkBtn)  darkBtn.classList.add('btn-secondary');
    if (noneBtn)  noneBtn.classList.add('btn-outline-secondary');
    if (lightBtn) lightBtn.classList.add('btn-outline-warning');
  } else {
    if (noneBtn)  noneBtn.classList.add('btn-secondary');
    if (lightBtn) lightBtn.classList.add('btn-outline-warning');
    if (darkBtn)  darkBtn.classList.add('btn-outline-secondary');
  }
  refreshRegressionTable();
}

function setPhotoCondition(selectionId, condition) {
  // Toggle off if already selected
  regressionConditions[selectionId] = (regressionConditions[selectionId] === condition) ? null : condition;
  refreshRegressionTable();
}

function renderPhotoRates() {
  const section = document.getElementById('photo-rates-section');
  if (!section) return;

  if (!photoMode || regressionResults.length === 0) {
    section.innerHTML = '';
    return;
  }

  // Same rows as the 'Photosynthesis' export sheet (single computation: mimsPhotoRows)
  const rows = mimsPhotoRows();

  if (rows.length === 0) {
    section.innerHTML = '';
    return;
  }

  const hasAnyCal = rows.some(r => r.unit != null);
  const hasNorm   = mimsNormFactor != null;
  const nfUnit    = hasNorm ? mimsNormFactor.unit : '';
  const fmtSlope  = v => (v != null && typeof v === 'number' && !isNaN(v)) ? v.toExponential(3) : '—';

  let html = `
  <p class="text-muted small mb-2">
    <strong>Net</strong> (measured in light) = light slope &nbsp;|&nbsp;
    <strong>Respiration</strong> (measured in dark) = dark slope &nbsp;|&nbsp;
    <strong>Gross</strong> (light &minus; dark) = light slope &minus; dark slope = Net + |Respiration|<br>
    Dark regression paired with nearest light regression (by time). All slopes from normalized signal.
  </p>
  <div class="table-responsive">
  <table class="table table-sm table-bordered" style="font-size:0.88em;">
    <thead class="thead-light">
      <tr>
        <th>Signal</th>
        <th>Light #</th><th>Light window (min)</th>
        <th>Dark #</th><th>Dark window (min)</th>
        <th>Net<br><small class="text-muted font-weight-normal">measured in light</small><br><small class="text-muted font-weight-normal">(r.u./min)</small></th>
        <th>Respiration<br><small class="text-muted font-weight-normal">measured in dark</small><br><small class="text-muted font-weight-normal">(r.u./min)</small></th>
        <th>Gross<br><small class="text-muted font-weight-normal">light &minus; dark</small><br><small class="text-muted font-weight-normal">(r.u./min)</small></th>
        ${hasAnyCal ? '<th>Net (cal.)</th><th>Resp. (cal.)</th><th>Gross (cal.)</th>' : ''}
        ${hasNorm ? `<th>Net / ${nfUnit}</th><th>Resp. / ${nfUnit}</th><th>Gross / ${nfUnit}</th>` : ''}
        ${hasNorm && mimsNormFactor.mode === 'multi' ? '<th>Sample</th>' : ''}
      </tr>
    </thead>
    <tbody>`;

  rows.forEach(r => {
    const lWin  = r.light  ? `${r.light.start_time.toFixed(2)}–${r.light.end_time.toFixed(2)}`   : '—';
    const dWin  = r.paired ? `${r.paired.start_time.toFixed(2)}–${r.paired.end_time.toFixed(2)}` : '—';
    const lId   = r.light  ? `#${r.light.selectionId}`   : '—';
    const dId   = r.paired ? `#${r.paired.selectionId}`  : '—';
    const calUnit = r.unit || '—';
    const rc = r.rc;
    html += `
      <tr>
        <td><strong>${r.signal}</strong></td>
        <td>${lId}</td><td>${lWin}</td>
        <td>${dId}</td><td>${dWin}</td>
        <td>${fmtSlope(r.net)}</td>
        <td>${fmtSlope(r.resp)}</td>
        <td>${fmtSlope(r.gross)}</td>
        ${hasAnyCal ? `<td>${fmtSlope(r.netCal)} ${r.unit ? calUnit+'/min' : ''}</td><td>${fmtSlope(r.respCal)} ${r.unit ? calUnit+'/min' : ''}</td><td>${fmtSlope(r.grossCal)} ${r.unit ? calUnit+'/min' : ''}</td>` : ''}
        ${hasNorm ? `<td>${fmtSlope(rc && rc.net)}</td><td>${fmtSlope(rc && rc.resp)}</td><td>${fmtSlope(rc && rc.gross)}</td>` : ''}
        ${hasNorm && mimsNormFactor.mode === 'multi' ? `<td><small>${rc && rc.sampleName ? rc.sampleName : '<span class="text-muted">—</span>'}</small></td>` : ''}
      </tr>`;
  });

  html += `
    </tbody>
  </table>
  </div>`;

  section.innerHTML = html;
  renderPhotoRatePlots();
}

// ======================
// 11) Photosynthesis rate scatter plots (Net, Respiration, Gross per signal)
// ======================
function renderPhotoRatePlots() {
  const section = document.getElementById('photo-rates-plots-section');
  if (!section) return;

  const lights = regressionResults.filter(r => regressionConditions[r.selectionId] === 'light');
  const uniqueSignals = [...new Set(lights.map(r => r.signal))];

  if (!photoMode || lights.length === 0) {
    section.innerHTML = '';
    // hide tab
    const li = document.getElementById('tab-photoplot-li');
    if (li) li.style.display = 'none';
    return;
  }

  // Show photo-plot tab
  const li = document.getElementById('tab-photoplot-li');
  if (li) li.style.display = 'block';

  const COLOR_NET  = '#1f77b4';  // blue
  const COLOR_RESP = '#d62728';  // red
  const COLOR_GROSS= '#2ca02c';  // green

  let html = `<div style="display:flex; flex-wrap:wrap; gap:12px;">`;
  uniqueSignals.forEach(signal => {
    const safeId = `photo-rate-chart-${signal.replace(/[^a-zA-Z0-9]/g, '_')}`;
    html += `
    <div style="flex:0 0 calc(47% - 6px); min-width:300px;
                border:1px solid #dee2e6; border-radius:6px;
                background:#fff; box-shadow:0 1px 4px rgba(0,0,0,0.07); overflow:hidden;">
      <div id="${safeId}" style="height:320px;"></div>
    </div>`;
  });
  html += `</div>`;
  section.innerHTML = html;

  requestAnimationFrame(() => {
    uniqueSignals.forEach(signal => {
      const safeId = `photo-rate-chart-${signal.replace(/[^a-zA-Z0-9]/g, '_')}`;
      const sigLights = lights.filter(r => r.signal === signal);
      const sigDarks  = regressionResults.filter(r => regressionConditions[r.selectionId] === 'dark' && r.signal === signal);

      const base = r => (typeof r.slopeNorm === 'number' && !isNaN(r.slopeNorm)) ? r.slopeNorm : r.slopeRaw;
      const cal = mimsCalibrations[signal];
      const hasCal = cal && cal.type !== 'none' && typeof cal.slope === 'number' && !isNaN(cal.slope);
      const toReal = v => (hasCal && v != null) ? v * cal.slope : v;
      const yUnit = hasCal ? `${cal.unit || 'r.u.'}/min` : 'r.u./min';

      const xVals = [], netY = [], respY = [], grossY = [], hoverNet = [], hoverResp = [], hoverGross = [];

      sigLights.forEach(light => {
        const lMid = (light.start_time + light.end_time) / 2;
        const paired = sigDarks.length > 0 ? sigDarks.reduce((best, d) => {
          return Math.abs((d.start_time + d.end_time) / 2 - lMid) < Math.abs((best.start_time + best.end_time) / 2 - lMid) ? d : best;
        }) : null;

        const lightSlope = base(light);
        const darkSlope  = paired ? base(paired) : null;
        const net   = toReal(lightSlope);
        const resp  = darkSlope != null ? toReal(darkSlope) : null;
        const gross = darkSlope != null ? toReal(lightSlope - darkSlope) : null;
        const lbl = `#${light.selectionId}: ${light.start_time.toFixed(1)}–${light.end_time.toFixed(1)} min`;
        const dlbl = paired ? `paired with dark #${paired.selectionId}` : 'no dark paired';

        xVals.push(lMid);
        netY.push(net);   respY.push(resp);   grossY.push(gross);
        hoverNet.push(`<b>${lbl}</b><br>Net: ${net != null ? net.toExponential(3) : '—'} ${yUnit}<br>${dlbl}`);
        hoverResp.push(`<b>${lbl}</b><br>Respiration: ${resp != null ? resp.toExponential(3) : '—'} ${yUnit}<br>${dlbl}`);
        hoverGross.push(`<b>${lbl}</b><br>Gross: ${gross != null ? gross.toExponential(3) : '—'} ${yUnit}<br>${dlbl}`);
      });

      const mkTrace = (name, y, hover, color, symbol) => ({
        x: xVals, y, text: hover, mode: 'markers', type: 'scatter', name, hoverinfo: 'text',
        marker: { size: 12, color, symbol, line: { width: 2.5, color } }
      });

      const traces = [
        mkTrace('Net (measured)', netY, hoverNet, COLOR_NET, 'circle-open'),
        mkTrace('Respiration (dark)', respY, hoverResp, COLOR_RESP, 'square-open'),
        mkTrace('Gross (light\u2212dark)', grossY, hoverGross, COLOR_GROSS, 'diamond-open')
      ];

      Plotly.newPlot(safeId, traces, {
        title: { text: signal, font: { size: 15, color: '#2c3e50' }, x: 0.5 },
        paper_bgcolor: '#ffffff', plot_bgcolor: '#ffffff',
        xaxis: { title: { text: 'Light midpoint time (min)', standoff: 10 }, zeroline: false, showgrid: true, gridcolor: '#e9ecef' },
        yaxis: { title: { text: yUnit, standoff: 8 }, tickformat: '.1e', zeroline: true, zerolinecolor: '#ccc' },
        margin: { t: 40, b: 70, l: 85, r: 20 },
        hovermode: 'closest',
        legend: { orientation: 'h', y: -0.32, x: 0.5, xanchor: 'center', font: { size: 10 } }
      }, { responsive: true, displayModeBar: false });
    });
  });
}

// ======================
// 12b) Calibrated plots tab — one chart per calibrated signal
// ======================
function renderCalibratedPlots() {
  const section = document.getElementById('calibrated-plots-section');
  const tabLi   = document.getElementById('tab-calplot-li');
  if (!section) return;

  const calibratedSignals = regressionResults.length
    ? [...new Set(regressionResults.map(r => r.signal))].filter(sig => {
        const cal = mimsCalibrations[sig];
        return cal && cal.type !== 'none' && typeof cal.slope === 'number' && !isNaN(cal.slope);
      })
    : [];

  if (calibratedSignals.length === 0) {
    section.innerHTML = '';
    if (tabLi) tabLi.style.display = 'none';
    return;
  }
  if (tabLi) tabLi.style.display = 'block';

  const COLOR_CAL  = '#2ca02c';
  const COLOR_NET  = '#1f77b4';
  const COLOR_RESP = '#d62728';
  const COLOR_GROSS= '#2ca02c';

  let html = `<div style="display:flex; flex-wrap:wrap; gap:12px;">`;
  calibratedSignals.forEach(signal => {
    const safeId = `cal-chart-${signal.replace(/[^a-zA-Z0-9]/g, '_')}`;
    html += `
    <div style="flex:0 0 calc(47% - 6px); min-width:300px;
                border:1px solid #dee2e6; border-radius:6px;
                background:#fff; box-shadow:0 1px 4px rgba(0,0,0,0.07); overflow:hidden;">
      <div id="${safeId}" style="height:320px;"></div>
    </div>`;
    if (photoMode) {
      const safePhId = `cal-photo-chart-${signal.replace(/[^a-zA-Z0-9]/g, '_')}`;
      html += `
    <div style="flex:0 0 calc(47% - 6px); min-width:300px;
                border:1px solid #dee2e6; border-radius:6px;
                background:#fff; box-shadow:0 1px 4px rgba(0,0,0,0.07); overflow:hidden;">
      <div id="${safePhId}" style="height:320px;"></div>
    </div>`;
    }
  });
  html += `</div>`;
  section.innerHTML = html;

  requestAnimationFrame(() => {
    calibratedSignals.forEach(signal => {
      const cal    = mimsCalibrations[signal];
      const safeId = `cal-chart-${signal.replace(/[^a-zA-Z0-9]/g, '_')}`;
      const pts    = regressionResults.filter(r => r.signal === signal);
      const x      = pts.map(r => +((r.start_time + r.end_time) / 2).toFixed(3));
      const label  = pts.map(r => `#${r.selectionId}: ${r.start_time.toFixed(1)}–${r.end_time.toFixed(1)} min`);
      const base   = r => (typeof r.slopeNorm === 'number' && !isNaN(r.slopeNorm)) ? r.slopeNorm : r.slopeRaw;
      const unit   = cal.unit || 'r.u.';

      const calTrace = {
        x,
        y: pts.map(r => { const b = base(r); return typeof b === 'number' ? b * cal.slope : null; }),
        text: pts.map((r, i) => {
          const b = base(r);
          const val = typeof b === 'number' ? b * cal.slope : null;
          const cond = regressionConditions[r.selectionId];
          const condStr = cond ? ` [${cond}]` : '';
          return `<b>${label[i]}${condStr}</b><br>Rate: ${val != null ? val.toExponential(3) : '—'} ${unit}/min<br>R²: ${typeof r.r2Norm === 'number' ? r.r2Norm.toFixed(4) : '—'}`;
        }),
        mode: 'markers', type: 'scatter', name: `${unit}/min`, hoverinfo: 'text',
        marker: { size: 12, color: COLOR_CAL, symbol: 'circle-open', line: { width: 2.5, color: COLOR_CAL } }
      };

      Plotly.newPlot(safeId, [calTrace], {
        title: { text: `${signal} — calibrated slopes`, font: { size: 15, color: '#2c3e50' }, x: 0.5 },
        paper_bgcolor: '#ffffff', plot_bgcolor: '#ffffff',
        xaxis: { title: { text: 'Midpoint time (min)', standoff: 10 }, zeroline: false, showgrid: true, gridcolor: '#e9ecef' },
        yaxis: { title: { text: `${unit}/min`, standoff: 8 }, tickformat: '.1e', zeroline: true, zerolinecolor: '#ccc',
                 color: COLOR_CAL, tickfont: { color: COLOR_CAL }, titlefont: { color: COLOR_CAL } },
        margin: { t: 45, b: 70, l: 90, r: 20 },
        hovermode: 'closest',
        legend: { orientation: 'h', y: -0.32, x: 0.5, xanchor: 'center', font: { size: 10 } }
      }, { responsive: true, displayModeBar: false });

      // Calibrated photosynthesis rates chart (if photoMode)
      if (photoMode) {
        const safePhId = `cal-photo-chart-${signal.replace(/[^a-zA-Z0-9]/g, '_')}`;
        const lights = pts.filter(r => regressionConditions[r.selectionId] === 'light');
        const darks  = pts.filter(r => regressionConditions[r.selectionId] === 'dark');

        if (lights.length > 0) {
          const xVals=[], netY=[], respY=[], grossY=[], hNet=[], hResp=[], hGross=[];
          lights.forEach(light => {
            const lMid = (light.start_time + light.end_time) / 2;
            const paired = darks.length > 0 ? darks.reduce((best, d) =>
              Math.abs((d.start_time + d.end_time) / 2 - lMid) < Math.abs((best.start_time + best.end_time) / 2 - lMid) ? d : best) : null;
            const ls = base(light);
            const ds = paired ? base(paired) : null;
            const net   = typeof ls === 'number' ? ls * cal.slope : null;
            const resp  = ds != null ? ds * cal.slope : null;
            const gross = ds != null ? (ls - ds) * cal.slope : null;
            const lbl = `#${light.selectionId}: ${light.start_time.toFixed(1)}–${light.end_time.toFixed(1)} min`;
            const dlbl = paired ? `paired with dark #${paired.selectionId}` : 'no dark paired';
            xVals.push(lMid);
            netY.push(net); respY.push(resp); grossY.push(gross);
            hNet.push(`<b>${lbl}</b><br>Net: ${net != null ? net.toExponential(3) : '—'} ${unit}/min<br>${dlbl}`);
            hResp.push(`<b>${lbl}</b><br>Respiration: ${resp != null ? resp.toExponential(3) : '—'} ${unit}/min<br>${dlbl}`);
            hGross.push(`<b>${lbl}</b><br>Gross: ${gross != null ? gross.toExponential(3) : '—'} ${unit}/min<br>${dlbl}`);
          });
          const mkT = (name, y, hover, color, symbol) => ({
            x: xVals, y, text: hover, mode: 'markers', type: 'scatter', name, hoverinfo: 'text',
            marker: { size: 12, color, symbol, line: { width: 2.5, color } }
          });
          Plotly.newPlot(safePhId, [
            mkT('Net (measured)', netY, hNet, COLOR_NET, 'circle-open'),
            mkT('Respiration (dark)', respY, hResp, COLOR_RESP, 'square-open'),
            mkT('Gross (light\u2212dark)', grossY, hGross, COLOR_GROSS, 'diamond-open')
          ], {
            title: { text: `${signal} — photosynthesis rates (${unit}/min)`, font: { size: 15, color: '#2c3e50' }, x: 0.5 },
            paper_bgcolor: '#ffffff', plot_bgcolor: '#ffffff',
            xaxis: { title: { text: 'Light midpoint time (min)', standoff: 10 }, zeroline: false, showgrid: true, gridcolor: '#e9ecef' },
            yaxis: { title: { text: `${unit}/min`, standoff: 8 }, tickformat: '.1e', zeroline: true, zerolinecolor: '#ccc' },
            margin: { t: 45, b: 70, l: 90, r: 20 },
            hovermode: 'closest',
            legend: { orientation: 'h', y: -0.32, x: 0.5, xanchor: 'center', font: { size: 10 } }
          }, { responsive: true, displayModeBar: false });
        } else {
          document.getElementById(safePhId).innerHTML =
            '<div class="text-muted small p-3">No light regressions tagged — enable photosynthesis mode and tag regressions.</div>';
        }
      }
    });
  });
}

// Resize Plotly charts when a Bootstrap 4 tab becomes visible (jQuery event)
$(document).on('shown.bs.tab', '#resultsTabs a[data-toggle="tab"]', function() {
  ['slope-charts-section', 'photo-rates-plots-section', 'calibrated-plots-section', 'recalc-section'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.querySelectorAll('.js-plotly-plot').forEach(p => { try { Plotly.Plots.resize(p); } catch(e){} });
  });
});

// ======================
// 12) Slope summary scatter charts — one plot per signal, dual Y-axes
// ======================
function renderSlopeCharts() {
  const section = document.getElementById('slope-charts-section');
  if (!section) return;

  if (regressionResults.length === 0) {
    section.innerHTML = '';
    return;
  }

  const uniqueSignals = [...new Set(regressionResults.map(r => r.signal))];

  // Fixed colors: raw=blue, normalized=orange
  const COLOR_RAW  = '#1f77b4';
  const COLOR_NORM = '#ff7f0e';

  // Build one card per signal in a flex-wrap row (~47% each → 2 per row)
  let html = `<hr><p class="mb-1"><strong>Regression slope summary</strong></p>
  <div style="display:flex; flex-wrap:wrap; gap:12px;">`;
  uniqueSignals.forEach(signal => {
    const safeId = `slope-chart-${signal.replace(/[^a-zA-Z0-9]/g, '_')}`;
    html += `
    <div style="flex:0 0 calc(47% - 6px); min-width:300px;
                border:1px solid #dee2e6; border-radius:6px;
                background:#fff; box-shadow:0 1px 4px rgba(0,0,0,0.07); overflow:hidden;">
      <div id="${safeId}" style="height:320px;"></div>
    </div>`;
  });
  html += `</div>`;
  section.innerHTML = html;

  requestAnimationFrame(() => {
    uniqueSignals.forEach(signal => {
      const safeId = `slope-chart-${signal.replace(/[^a-zA-Z0-9]/g, '_')}`;
      const pts = regressionResults.filter(r => r.signal === signal);
      const x = pts.map(r => +((r.start_time + r.end_time) / 2).toFixed(3));
      const label = pts.map(r => `#${r.selectionId}: ${r.start_time.toFixed(1)}–${r.end_time.toFixed(1)} min`);

      // Trace 1: Raw slope — primary Y (left), blue circles
      const rawTrace = {
        x,
        y: pts.map(r => (typeof r.slopeRaw === 'number' && !isNaN(r.slopeRaw)) ? r.slopeRaw : null),
        text: pts.map((r, i) =>
          `<b>${label[i]}</b><br>Raw slope: ${typeof r.slopeRaw === 'number' ? r.slopeRaw.toExponential(3) : '—'} a.u./min<br>R²: ${typeof r.r2Raw === 'number' ? r.r2Raw.toFixed(4) : '—'}`
        ),
        mode: 'markers', type: 'scatter', name: 'Raw', yaxis: 'y', hoverinfo: 'text',
        marker: { size: 12, color: COLOR_RAW, symbol: 'circle-open', line: { width: 2.5, color: COLOR_RAW } }
      };

      // Trace 2: Normalized slope — secondary Y (right), orange diamonds
      const normTrace = {
        x,
        y: pts.map(r => (typeof r.slopeNorm === 'number' && !isNaN(r.slopeNorm)) ? r.slopeNorm : null),
        text: pts.map((r, i) =>
          `<b>${label[i]}</b><br>Norm slope: ${typeof r.slopeNorm === 'number' ? r.slopeNorm.toExponential(3) : '—'} r.u./min<br>R²: ${typeof r.r2Norm === 'number' ? r.r2Norm.toFixed(4) : '—'}`
        ),
        mode: 'markers', type: 'scatter', name: 'Normalized', yaxis: 'y2', hoverinfo: 'text',
        marker: { size: 12, color: COLOR_NORM, symbol: 'diamond-open', line: { width: 2.5, color: COLOR_NORM } }
      };

      const traces = [rawTrace, normTrace];

      const layout = {
        title: { text: signal, font: { size: 15, color: '#2c3e50' }, x: 0.5 },
        paper_bgcolor: '#ffffff',
        plot_bgcolor:  '#ffffff',
        xaxis: {
          title: { text: 'Midpoint time (min)', standoff: 10 },
          zeroline: false, showgrid: true, gridcolor: '#e9ecef', domain: [0, 0.84]
        },
        yaxis: {
          title: { text: 'Raw slope (a.u./min)', standoff: 8 },
          tickformat: '.1e', side: 'left', zeroline: true, zerolinecolor: '#ccc',
          color: COLOR_RAW, tickfont: { color: COLOR_RAW }, titlefont: { color: COLOR_RAW }
        },
        yaxis2: {
          title: { text: 'Norm. slope (r.u./min)', standoff: 8 },
          tickformat: '.1e', side: 'right', overlaying: 'y', zeroline: false,
          showgrid: false, color: COLOR_NORM, tickfont: { color: COLOR_NORM }, titlefont: { color: COLOR_NORM }
        },
        margin: { t: 40, b: 70, l: 90, r: 90 },
        hovermode: 'closest',
        legend: { orientation: 'h', y: -0.32, x: 0.5, xanchor: 'center', font: { size: 10 } }
      };

      Plotly.newPlot(safeId, traces, layout, { responsive: true, displayModeBar: false });
    });
  });
}

// ======================
// 11) Calibration & Unit Conversion
// ======================
function _updateOptionalSettingsWrapper() {
  const wrapper = document.getElementById('optional-settings-wrapper');
  if (!wrapper) return;
  const cal  = document.getElementById('calibration-section');
  const norm = document.getElementById('normfactor-section');
  const hasContent = (cal && cal.innerHTML.trim()) || (norm && norm.innerHTML.trim());
  wrapper.style.display = hasContent ? '' : 'none';
}

function renderCalibrationSection() {
  const calDiv = document.getElementById('calibration-section');
  if (!calDiv) return;

  if (regressionResults.length === 0) {
    calDiv.innerHTML = '';
    _updateOptionalSettingsWrapper();
    return;
  }

  const uniqueSignals = [...new Set(regressionResults.map(r => r.signal))];

  let html = `
  <div class="card mt-2" id="calibration-card" style="border-color:#dee2e6;">
    <div class="card-header d-flex justify-content-between align-items-center py-2"
         style="background:#f8f9fa; cursor:pointer; font-size:0.93em;"
         data-toggle="collapse" data-target="#calibration-body" aria-expanded="false">
      <span>
        <strong>Unit Conversion &amp; Calibration</strong>
        <span class="text-muted ml-2 small">convert slopes to real concentration or rate units</span>
      </span>
      <span class="small">&#9660;</span>
    </div>
    <div id="calibration-body" class="collapse">
      <div class="card-body">
        <p class="text-muted small mb-3">
          Provide a calibration factor to convert signal derivatives (slope in signal/min) to real rates
          (e.g. µmol O₂/L/min). Enter the calibration <strong>slope <em>a</em></strong> from a linear
          calibration: <em>concentration = a &times; signal + b</em>.<br>
          The reported calibrated rate = regression slope (normalized) &times; <em>a</em>.<br>
          Use <strong>Manual</strong> to enter the slope directly, or <strong>Calibration points</strong>
          to fit a line from your own calibration data (e.g. from known gas concentrations).
        </p>`;

  uniqueSignals.forEach(signal => {
    const cal = mimsCalibrations[signal] || { type: 'none' };
    const signalUnit = mimsFieldUnits[signal] ? ` [${mimsFieldUnits[signal]}]` : '';
    const safeId = `cal_${signal.replace(/[^a-zA-Z0-9]/g, '_')}`;

    const manualVisible = cal.type === 'manual' ? '' : 'style="display:none;"';
    const pointsVisible = cal.type === 'points' ? '' : 'style="display:none;"';
    const pointsText = (cal.points || []).map(p => p.join(', ')).join('\n');
    const manualSlope = (typeof cal.slope === 'number' && cal.type === 'manual') ? cal.slope : '';
    const manualIntercept = (typeof cal.intercept === 'number' && cal.type === 'manual') ? cal.intercept : 0;
    const calUnit = cal.unit || '';
    const fitInfo = (cal.type === 'points' && typeof cal.slope === 'number' && !isNaN(cal.slope))
      ? `<span class="badge badge-success mt-1 d-inline-block" style="font-size:0.78em;">
           Fit: y = ${cal.slope.toExponential(3)} &times; x + ${(cal.intercept || 0).toExponential(3)},
           R&sup2; = ${typeof cal.calR2 === 'number' ? cal.calR2.toFixed(4) : '?'}
         </span>`
      : '';

    html += `
    <div class="border rounded p-2 mb-2 bg-white">
      <div class="d-flex align-items-center flex-wrap mb-2" style="gap:8px;">
        <strong class="small">${signal}${signalUnit}</strong>
        <select class="form-control form-control-sm" style="width:auto; max-width:220px;"
                id="${safeId}_type"
                onchange="updateCalibrationInputs('${signal}', '${safeId}')">
          <option value="none" ${cal.type === 'none' ? 'selected' : ''}>No calibration</option>
          <option value="manual" ${cal.type === 'manual' ? 'selected' : ''}>Manual (enter slope)</option>
          <option value="points" ${cal.type === 'points' ? 'selected' : ''}>Calibration points (fit)</option>
        </select>
      </div>

      <div id="${safeId}_manual" class="mt-1" ${manualVisible}>
        <div class="form-row">
          <div class="col-sm-3 mb-2">
            <label class="small text-muted mb-0">Calibration slope <em>a</em> (conc / signal)</label>
            <input type="number" class="form-control form-control-sm" id="${safeId}_slope"
                   step="any" value="${manualSlope}" placeholder="e.g. 1.25e7">
          </div>
          <div class="col-sm-2 mb-2">
            <label class="small text-muted mb-0">Intercept <em>b</em></label>
            <input type="number" class="form-control form-control-sm" id="${safeId}_intercept"
                   step="any" value="${manualIntercept}" placeholder="0">
          </div>
          <div class="col-sm-3 mb-2">
            <label class="small text-muted mb-0">Result unit (concentration unit)</label>
            <input type="text" class="form-control form-control-sm" id="${safeId}_unit_manual"
                   value="${calUnit}" placeholder="e.g. µmol/L">
          </div>
        </div>
      </div>

      <div id="${safeId}_points" class="mt-1" ${pointsVisible}>
        <div class="form-row">
          <div class="col-sm-5 mb-2">
            <label class="small text-muted mb-0">
              Calibration pairs (signal value, concentration) — one pair per line:
            </label>
            <textarea class="form-control form-control-sm" id="${safeId}_pointstext"
                      rows="4" style="font-family:monospace;"
                      placeholder="0, 0&#10;1.2e-10, 50&#10;3.5e-10, 150">${pointsText}</textarea>
            <small class="text-muted">Separate signal and concentration with comma or tab.</small>
            <div>${fitInfo}</div>
          </div>
          <div class="col-sm-3 mb-2">
            <label class="small text-muted mb-0">Result unit (concentration unit)</label>
            <input type="text" class="form-control form-control-sm" id="${safeId}_unit_points"
                   value="${calUnit}" placeholder="e.g. µmol/L">
            <small class="text-muted d-block mt-1">
              Rate = slope &times; <em>a</em> [unit/min].
            </small>
          </div>
        </div>
      </div>
    </div>`;
  });

  html += `
        <button class="btn btn-success btn-sm mt-2" onclick="applyCalibration()">
          Apply Calibration
        </button>
        <span class="text-muted small ml-2">Updates the regression table and XLSX export with calibrated rates.</span>
      </div>
    </div>
  </div>`;

  calDiv.innerHTML = html;
  _updateOptionalSettingsWrapper();
}

function updateCalibrationInputs(_signal, safeId) {
  const type = document.getElementById(`${safeId}_type`).value;
  const manualDiv = document.getElementById(`${safeId}_manual`);
  const pointsDiv = document.getElementById(`${safeId}_points`);
  if (manualDiv) manualDiv.style.display = type === 'manual' ? '' : 'none';
  if (pointsDiv) pointsDiv.style.display = type === 'points' ? '' : 'none';
}

function applyCalibration() {
  const uniqueSignals = [...new Set(regressionResults.map(r => r.signal))];

  uniqueSignals.forEach(signal => {
    const safeId = `cal_${signal.replace(/[^a-zA-Z0-9]/g, '_')}`;
    const typeEl = document.getElementById(`${safeId}_type`);
    if (!typeEl) return;
    const type = typeEl.value;

    if (type === 'none') {
      mimsCalibrations[signal] = { type: 'none' };
      return;
    }

    const unitInput = document.getElementById(`${safeId}_unit_${type}`) || document.getElementById(`${safeId}_unit_manual`);
    const unit = (unitInput || {}).value || '';

    if (type === 'manual') {
      const slope = parseFloat((document.getElementById(`${safeId}_slope`) || {}).value);
      const intercept = parseFloat((document.getElementById(`${safeId}_intercept`) || {}).value) || 0;
      if (isNaN(slope)) { alert(`Calibration for "${signal}": slope is not a valid number.`); return; }
      mimsCalibrations[signal] = { type: 'manual', slope, intercept, unit };
      return;
    }

    if (type === 'points') {
      const textarea = document.getElementById(`${safeId}_pointstext`);
      if (!textarea) return;
      const lines = textarea.value.split('\n').map(l => l.trim()).filter(l => l.length > 0);
      const points = [];
      lines.forEach(line => {
        const parts = line.split(/[,\t]+/).map(p => parseFloat(p.trim()));
        if (parts.length >= 2 && !isNaN(parts[0]) && !isNaN(parts[1])) {
          points.push([parts[0], parts[1]]);
        }
      });
      if (points.length < 2) {
        alert(`Calibration for "${signal}": need at least 2 valid pairs.`);
        return;
      }
      // Linear regression on calibration points
      const xs = points.map(p => p[0]);
      const ys = points.map(p => p[1]);
      const n = xs.length;
      const sumX = xs.reduce((a, b) => a + b, 0);
      const sumY = ys.reduce((a, b) => a + b, 0);
      const sumXY = xs.reduce((s, x, i) => s + x * ys[i], 0);
      const sumXX = xs.reduce((s, x) => s + x * x, 0);
      const denom = n * sumXX - sumX * sumX;
      const slope = denom !== 0 ? (n * sumXY - sumX * sumY) / denom : NaN;
      const intercept = denom !== 0 ? (sumY - slope * sumX) / n : NaN;
      const yMean = sumY / n;
      const ssTot = ys.reduce((s, y) => s + Math.pow(y - yMean, 2), 0);
      const ssRes = ys.reduce((s, y, i) => s + Math.pow(y - (slope * xs[i] + intercept), 2), 0);
      const calR2 = ssTot !== 0 ? 1 - ssRes / ssTot : NaN;
      mimsCalibrations[signal] = { type: 'points', slope, intercept, unit, calR2, nPoints: n, points };
    }
  });

  refreshRegressionTable();
}

// ======================
// 13) Normalisation Factor (per-biomass / per-OD / per-cell-count etc.)
// ======================

// Persist draft from current DOM inputs so re-renders don't lose edits
function _saveNormDraftFromDOM() {
  if (normMode === 'single') {
    const v = document.getElementById('normfactor-value');
    const u = document.getElementById('normfactor-unit');
    if (v) normSingleDraft.value = v.value;
    if (u) normSingleDraft.unit  = u.value;
  } else {
    const n = normMultiDraft.length;
    for (let i = 0; i < n; i++) {
      const nm = document.getElementById(`norm-row-${i}-name`);
      const st = document.getElementById(`norm-row-${i}-start`);
      const en = document.getElementById(`norm-row-${i}-end`);
      const vl = document.getElementById(`norm-row-${i}-value`);
      if (nm) normMultiDraft[i].name  = nm.value;
      if (st) normMultiDraft[i].start = st.value;
      if (en) normMultiDraft[i].end   = en.value;
      if (vl) normMultiDraft[i].value = vl.value;
    }
    const u = document.getElementById('normfactor-unit');
    if (u) normSingleDraft.unit = u.value; // shared unit field
  }
}

function normSwitchMode(mode) {
  _saveNormDraftFromDOM();
  normMode = mode;
  renderNormFactorSection();
}

function normAddRow() {
  _saveNormDraftFromDOM();
  normMultiDraft.push({ name: '', start: '', end: '', value: '' });
  renderNormFactorSection();
}

function normRemoveRow(i) {
  _saveNormDraftFromDOM();
  normMultiDraft.splice(i, 1);
  renderNormFactorSection();
}

function renderNormFactorSection() {
  _saveNormDraftFromDOM();
  const div = document.getElementById('normfactor-section');
  if (!div) return;

  if (regressionResults.length === 0) {
    div.innerHTML = '';
    _updateOptionalSettingsWrapper();
    return;
  }

  const active = mimsNormFactor != null;
  const bodyEl = document.getElementById('normfactor-body');
  const wasOpen = bodyEl ? bodyEl.classList.contains('show') : active;
  const unit   = normSingleDraft.unit || (mimsNormFactor ? mimsNormFactor.unit : '');
  let activeBadge = '';
  if (active) {
    activeBadge = mimsNormFactor.mode === 'multi'
      ? `<span class="badge badge-primary ml-2">Active: ${mimsNormFactor.samples.length} samples / ${mimsNormFactor.unit}</span>`
      : `<span class="badge badge-primary ml-2">Active: per ${mimsNormFactor.unit}</span>`;
  }

  // --- Single mode panel ---
  const singleVal = normSingleDraft.value || (active && mimsNormFactor.mode === 'single' ? mimsNormFactor.value : '');
  const singlePanel = `
    <p class="text-muted small mb-2">
      Divide all regression slopes (and calibrated rates if calibration is active) by a constant.<br>
      Example: value&nbsp;=&nbsp;0.125, unit&nbsp;=&nbsp;gDW &rarr; rate in mmol O&#8322;&nbsp;/&nbsp;gDW&nbsp;/&nbsp;min.
    </p>
    <div class="form-inline" style="gap:8px; flex-wrap:wrap; align-items:center;">
      <div class="input-group input-group-sm">
        <div class="input-group-prepend"><span class="input-group-text">Value</span></div>
        <input type="number" id="normfactor-value" class="form-control" style="width:110px;"
               step="any" min="0" placeholder="e.g. 0.125" value="${singleVal}">
      </div>
      <div class="input-group input-group-sm">
        <div class="input-group-prepend"><span class="input-group-text">Unit</span></div>
        <input type="text" id="normfactor-unit" class="form-control" style="width:110px;"
               placeholder="e.g. gDW" value="${unit}">
      </div>
    </div>`;

  // --- Multi mode panel ---
  if (normMultiDraft.length === 0 && active && mimsNormFactor.mode === 'multi') {
    normMultiDraft = mimsNormFactor.samples.map(s => ({ name: s.name, start: s.start === 0 ? '0' : s.start, end: s.end === Infinity ? '' : s.end, value: s.value }));
  }
  const multiRows = normMultiDraft.map((row, i) => `
    <tr>
      <td><input type="text"   class="form-control form-control-sm" id="norm-row-${i}-name"
                 value="${row.name}"  placeholder="e.g. Strain A"></td>
      <td><input type="number" class="form-control form-control-sm" id="norm-row-${i}-start"
                 value="${row.start}" step="any" placeholder="0" style="width:80px;"></td>
      <td><input type="number" class="form-control form-control-sm" id="norm-row-${i}-end"
                 value="${row.end}"   step="any" placeholder="∞" style="width:80px;"></td>
      <td><input type="number" class="form-control form-control-sm" id="norm-row-${i}-value"
                 value="${row.value}" step="any" min="0" placeholder="0.1" style="width:90px;"></td>
      <td><button class="btn btn-sm btn-outline-danger" onclick="normRemoveRow(${i})">&#10005;</button></td>
    </tr>`).join('');

  const multiPanel = `
    <p class="text-muted small mb-2">
      Assign a normalisation value to each time interval. Each regression is assigned to the interval
      containing its midpoint. Leave End blank for open-ended intervals.
    </p>
    <div class="input-group input-group-sm mb-2" style="width:auto;">
      <div class="input-group-prepend"><span class="input-group-text">Unit for all samples</span></div>
      <input type="text" id="normfactor-unit" class="form-control" style="width:110px;"
             placeholder="e.g. gDW" value="${unit}">
    </div>
    <div class="table-responsive">
    <table class="table table-sm table-bordered mb-1" style="font-size:0.87em;">
      <thead class="thead-light">
        <tr><th>Sample name</th><th>Start (min)</th><th>End (min)</th><th>Value</th><th></th></tr>
      </thead>
      <tbody>${multiRows}</tbody>
    </table>
    </div>
    <button class="btn btn-sm btn-outline-secondary mb-1" onclick="normAddRow()">+ Add row</button>
    <p class="text-muted small mt-1 mb-0">Tip: intervals are matched by regression midpoint time. Overlapping intervals use the first match.</p>`;

  div.innerHTML = `
  <div class="card mt-2" style="border-color:#dee2e6;">
    <div class="card-header d-flex justify-content-between align-items-center py-2"
         style="background:#f8f9fa; cursor:pointer; font-size:0.93em;"
         data-toggle="collapse" data-target="#normfactor-body" aria-expanded="${wasOpen ? 'true' : 'false'}">
      <span>
        <strong>Normalise rates by sample property</strong>
        <span class="text-muted ml-2 small">divide by dry weight, cell count, OD, volume, etc.</span>
        ${activeBadge}
      </span>
      <span class="small">&#9660;</span>
    </div>
    <div id="normfactor-body" class="collapse${wasOpen ? ' show' : ''}">
      <div class="card-body">
        <!-- Mode toggle -->
        <div class="btn-group btn-group-sm mb-3" role="group">
          <button type="button" class="btn ${normMode === 'single' ? 'btn-primary' : 'btn-outline-primary'}"
                  onclick="normSwitchMode('single')">Single value</button>
          <button type="button" class="btn ${normMode === 'multi' ? 'btn-primary' : 'btn-outline-primary'}"
                  onclick="normSwitchMode('multi')">Multiple samples</button>
        </div>
        <!-- Mode-specific panel -->
        <div id="normfactor-panel">
          ${normMode === 'single' ? singlePanel : multiPanel}
        </div>
        <!-- Action buttons -->
        <div class="mt-2 d-flex" style="gap:6px;">
          <button class="btn btn-sm btn-primary" onclick="applyNormFactor()">Apply</button>
          <button class="btn btn-sm btn-outline-secondary" onclick="clearNormFactor()">Clear</button>
        </div>
        <p class="text-muted small mt-2 mb-0">
          Common units: gDW &nbsp;|&nbsp; gFW &nbsp;|&nbsp; OD<sub>750</sub> &nbsp;|&nbsp;
          10<sup>6</sup>&nbsp;cells &nbsp;|&nbsp; mL &nbsp;|&nbsp; mg&nbsp;Chl
        </p>
      </div>
    </div>
  </div>`;
  _updateOptionalSettingsWrapper();
}

function applyNormFactor() {
  _saveNormDraftFromDOM();
  const unit = normSingleDraft.unit.trim() || 'unit';

  if (normMode === 'single') {
    const value = parseFloat(normSingleDraft.value);
    if (isNaN(value) || value <= 0) { alert('Normalisation value must be a positive number.'); return; }
    mimsNormFactor = { mode: 'single', value, unit };

  } else {
    // Parse multi rows
    const samples = normMultiDraft.map((row, i) => {
      const name  = row.name.trim() || `Sample ${i + 1}`;
      const start = parseFloat(row.start);
      const end   = parseFloat(row.end);
      const value = parseFloat(row.value);
      return { name, start: isNaN(start) ? 0 : start, end: isNaN(end) ? Infinity : end, value };
    }).filter(s => !isNaN(s.value) && s.value > 0);

    if (samples.length === 0) { alert('Add at least one sample row with a valid value.'); return; }

    // Warn on overlapping intervals
    for (let i = 0; i < samples.length; i++) {
      for (let j = i + 1; j < samples.length; j++) {
        if (samples[i].start < samples[j].end && samples[j].start < samples[i].end) {
          if (!confirm(`Intervals "${samples[i].name}" and "${samples[j].name}" overlap. First match will be used. Continue?`)) return;
          break;
        }
      }
    }
    mimsNormFactor = { mode: 'multi', unit, samples };
  }

  refreshRegressionTable();
  renderNormFactorSection();
}

function clearNormFactor() {
  mimsNormFactor = null;
  normMode = 'single';
  normMultiDraft = [];
  normSingleDraft = { value: '', unit: normSingleDraft.unit }; // preserve unit label
  const recalcLi = document.getElementById('tab-recalc-li');
  if (recalcLi) recalcLi.style.display = 'none';
  const activeLink = document.querySelector('#resultsTabs .nav-link.active');
  if (activeLink && activeLink.getAttribute('href') === '#tab-recalc') {
    $(document.querySelector('a[href="#tab-slope-plots"]')).tab('show');
  }
  refreshRegressionTable();
  renderNormFactorSection();
}

// Return the matching sample info for a regression, or null if no norm factor / no interval match.
// Returns { name, value, unit } — name is null in single mode.
function getSampleForRegression(r) {
  if (!mimsNormFactor) return null;
  if (mimsNormFactor.mode === 'single') {
    return { name: null, value: mimsNormFactor.value, unit: mimsNormFactor.unit };
  }
  const mid = (r.start_time + r.end_time) / 2;
  const s = mimsNormFactor.samples.find(s => mid >= s.start && mid < s.end);
  return s ? { name: s.name, value: s.value, unit: mimsNormFactor.unit } : null;
}

// Compute recalculated rate for a regression row.
// Returns { value, unit, sampleName } or null.
function recalcRate(r) {
  const sample = getSampleForRegression(r);
  if (!sample) return null;
  const cal = mimsActiveCal(r.signal);
  const s = mimsBaseSlope(r);
  if (typeof s !== 'number' || isNaN(s)) return null;
  const base = cal ? s * cal.slope : s;
  return { value: base / sample.value, unit: mimsPerFactorUnit(r.signal), sampleName: sample.name };
}

// Recalculated (per-factor) photosynthesis rates for one light/dark row.
// The sample factor is resolved from refReg (light regression, or the dark one
// when there is no light) via getSampleForRegression — single or multi mode.
// Used by the on-screen Photosynthesis Rates table AND the XLSX export.
// Returns { net, resp, gross, unit, sampleName } or null.
function photoRecalcRates(signal, refReg, netVal, respVal, grossVal) {
  if (!mimsNormFactor || !refReg) return null;
  const sample = getSampleForRegression(refReg);
  if (!sample) return null;
  const cal = mimsActiveCal(signal);
  const toRC = v => (v != null && typeof v === 'number' && !isNaN(v))
    ? ((cal ? v * cal.slope : v) / sample.value)
    : null;
  return { net: toRC(netVal), resp: toRC(respVal), gross: toRC(grossVal), unit: mimsPerFactorUnit(signal), sampleName: sample.name };
}

// ======================
// 13b) Recalculated tab: slope + photo plots
// ======================
function renderRecalcTab() {
  const section = document.getElementById('recalc-section');
  const tabLi   = document.getElementById('tab-recalc-li');
  if (!section) return;

  if (!mimsNormFactor || regressionResults.length === 0) {
    section.innerHTML = '';
    if (tabLi) tabLi.style.display = 'none';
    // Switch away if active
    const activeLink = document.querySelector('#resultsTabs .nav-link.active');
    if (activeLink && activeLink.getAttribute('href') === '#tab-recalc') {
      const slopeLink = document.querySelector('a[href="#tab-slope-plots"]');
      if (slopeLink) $(slopeLink).tab('show');
    }
    return;
  }
  const { value: nfVal, unit: nfUnit } = mimsNormFactor;

  // Only show signals that have an active calibration
  const isCalibrated = sig => {
    const cal = mimsCalibrations[sig];
    return cal && cal.type !== 'none' && typeof cal.slope === 'number' && !isNaN(cal.slope);
  };
  const allSignals     = [...new Set(regressionResults.map(r => r.signal))];
  const calSignals     = allSignals.filter(isCalibrated);
  const lights         = regressionResults.filter(r => regressionConditions[r.selectionId] === 'light');
  const calPhotoSigs   = photoMode ? [...new Set(lights.map(r => r.signal))].filter(isCalibrated) : [];

  // Nothing calibrated → hide tab
  if (calSignals.length === 0 && calPhotoSigs.length === 0) {
    section.innerHTML = '<p class="text-muted small p-2">No calibration active. Apply calibration in the section below to see recalculated plots.</p>';
    if (tabLi) tabLi.style.display = 'block'; // keep tab visible so user sees the message
    return;
  }
  if (tabLi) tabLi.style.display = 'block';

  const rateUnitFor = sig => {
    const cal = mimsCalibrations[sig];
    return `${cal.unit || 'r.u.'} / ${nfUnit} / min`;
  };

  const isMulti = mimsNormFactor.mode === 'multi';
  const SAMPLE_PALETTE = ['#1f77b4','#ff7f0e','#2ca02c','#d62728','#9467bd','#8c564b','#e377c2','#7f7f7f','#bcbd22','#17becf'];
  const sampleNames    = isMulti ? mimsNormFactor.samples.map(s => s.name) : [];
  const sampleColor    = name => isMulti ? SAMPLE_PALETTE[sampleNames.indexOf(name) % SAMPLE_PALETTE.length] : '#7b2d8b';

  const COLOR_NET   = '#1f77b4';
  const COLOR_RESP  = '#d62728';
  const COLOR_GROSS = '#2ca02c';

  const descLine = isMulti
    ? `Calibrated rates normalised per sample (${sampleNames.join(', ')}) in <strong>${nfUnit}</strong>.`
    : `Calibrated rates normalised by <strong>${nfVal} ${nfUnit}</strong>.`;
  let html = `<p class="text-muted small mb-1">${descLine}</p>`;

  if (calSignals.length > 0) {
    html += `<hr><p class="mb-1"><strong>Regression slopes / ${nfUnit}</strong></p>
    <div style="display:flex; flex-wrap:wrap; gap:12px;">`;
    calSignals.forEach(sig => {
      const safeId = `recalc-slope-${sig.replace(/[^a-zA-Z0-9]/g, '_')}`;
      html += `<div style="flex:0 0 calc(47% - 6px); min-width:300px; border:1px solid #dee2e6; border-radius:6px; background:#fff; box-shadow:0 1px 4px rgba(0,0,0,0.07); overflow:hidden;"><div id="${safeId}" style="height:320px;"></div></div>`;
    });
    html += `</div>`;
  }

  if (calPhotoSigs.length > 0) {
    html += `<hr><p class="mb-1"><strong>Photosynthesis rates / ${nfUnit}</strong></p>
    <div style="display:flex; flex-wrap:wrap; gap:12px;">`;
    calPhotoSigs.forEach(sig => {
      const safeId = `recalc-photo-${sig.replace(/[^a-zA-Z0-9]/g, '_')}`;
      html += `<div style="flex:0 0 calc(47% - 6px); min-width:300px; border:1px solid #dee2e6; border-radius:6px; background:#fff; box-shadow:0 1px 4px rgba(0,0,0,0.07); overflow:hidden;"><div id="${safeId}" style="height:320px;"></div></div>`;
    });
    html += `</div>`;
  }

  section.innerHTML = html;

  requestAnimationFrame(() => {
    // Helper: build one trace per sample (multi) or one trace total (single)
    const makeTracesBySample = (pts, yFn, hoverFn, symbol) => {
      if (!isMulti) {
        const color = '#7b2d8b';
        return [{
          x: pts.map(r => +((r.start_time + r.end_time) / 2).toFixed(3)),
          y: pts.map(yFn), text: pts.map(hoverFn),
          mode: 'markers', type: 'scatter', name: nfUnit, hoverinfo: 'text',
          marker: { size: 12, color, symbol, line: { width: 2.5, color } }
        }];
      }
      // Group by sample name; unassigned points shown in grey
      const groups = {};
      pts.forEach(r => {
        const s = getSampleForRegression(r);
        const key = s ? s.name : '__unassigned__';
        if (!groups[key]) groups[key] = [];
        groups[key].push(r);
      });
      return Object.entries(groups).map(([name, rows]) => {
        const color = name === '__unassigned__' ? '#cccccc' : sampleColor(name);
        const label = name === '__unassigned__' ? 'Unassigned' : name;
        return {
          x: rows.map(r => +((r.start_time + r.end_time) / 2).toFixed(3)),
          y: rows.map(yFn), text: rows.map(hoverFn),
          mode: 'markers', type: 'scatter', name: label, hoverinfo: 'text',
          marker: { size: 12, color, symbol, line: { width: 2.5, color } }
        };
      });
    };

    // Calibrated slope scatter plots
    calSignals.forEach(sig => {
      const safeId = `recalc-slope-${sig.replace(/[^a-zA-Z0-9]/g, '_')}`;
      const cal    = mimsCalibrations[sig];
      const pts    = regressionResults.filter(r => r.signal === sig);
      const yUnit  = rateUnitFor(sig);
      const baseS  = r => (typeof r.slopeNorm === 'number' && !isNaN(r.slopeNorm)) ? r.slopeNorm : r.slopeRaw;
      const yFn    = r => {
        const s = getSampleForRegression(r);
        const b = baseS(r);
        return (s && typeof b === 'number') ? (b * cal.slope) / s.value : null;
      };
      const hFn = r => {
        const v = yFn(r);
        const s = getSampleForRegression(r);
        const lbl = `#${r.selectionId}: ${r.start_time.toFixed(1)}–${r.end_time.toFixed(1)} min`;
        const cond = regressionConditions[r.selectionId];
        const sname = s ? ` [${s.name || nfUnit}]` : ' [unassigned]';
        return `<b>${lbl}${cond ? ` [${cond}]` : ''}${isMulti ? sname : ''}</b><br>Rate: ${v != null ? v.toExponential(3) : '—'} ${yUnit}`;
      };

      Plotly.newPlot(safeId, makeTracesBySample(pts, yFn, hFn, 'circle-open'), {
        title: { text: sig, font: { size: 15, color: '#2c3e50' }, x: 0.5 },
        paper_bgcolor: '#ffffff', plot_bgcolor: '#ffffff',
        xaxis: { title: { text: 'Midpoint time (min)', standoff: 10 }, zeroline: false, showgrid: true, gridcolor: '#e9ecef' },
        yaxis: { title: { text: yUnit, standoff: 8 }, tickformat: '.2e', zeroline: true, zerolinecolor: '#ccc' },
        margin: { t: 45, b: 70, l: 110, r: 20 },
        hovermode: 'closest',
        legend: { orientation: 'h', y: -0.32, x: 0.5, xanchor: 'center', font: { size: 10 } }
      }, { responsive: true, displayModeBar: false });
    });

    // Calibrated photosynthesis rate plots
    if (calPhotoSigs.length > 0) {
      const photoDarks = regressionResults.filter(r => regressionConditions[r.selectionId] === 'dark');

      calPhotoSigs.forEach(sig => {
        const safeId    = `recalc-photo-${sig.replace(/[^a-zA-Z0-9]/g, '_')}`;
        const cal       = mimsCalibrations[sig];
        const sigLights = lights.filter(r => r.signal === sig);
        const sigDarks  = photoDarks.filter(r => r.signal === sig);
        const yUnit     = rateUnitFor(sig);
        const baseSlope = r => (typeof r.slopeNorm === 'number' && !isNaN(r.slopeNorm)) ? r.slopeNorm : r.slopeRaw;

        // Build per-light-regression rows with computed net/resp/gross
        const photoRows = sigLights.map(light => {
          const lMid   = (light.start_time + light.end_time) / 2;
          const paired = sigDarks.length > 0 ? sigDarks.reduce((best, d) =>
            Math.abs((d.start_time + d.end_time) / 2 - lMid) < Math.abs((best.start_time + best.end_time) / 2 - lMid) ? d : best) : null;
          const s   = getSampleForRegression(light);
          const div = s ? s.value : null;
          const toRC = v => (v != null && div) ? (v * cal.slope) / div : null;
          const ls  = baseSlope(light);
          const ds  = paired ? baseSlope(paired) : null;
          return { light, paired, lMid, s,
            net: toRC(ls), resp: ds != null ? toRC(ds) : null, gross: ds != null ? toRC(ls - ds) : null };
        });

        // Build traces: in multi mode, group by sample name within each rate type
        const mkPhotoTraces = (rateKey, label, color, sym) => {
          if (!isMulti) {
            return [{
              x: photoRows.map(p => p.lMid),
              y: photoRows.map(p => p[rateKey]),
              text: photoRows.map(p => {
                const dlbl = p.paired ? `paired dark #${p.paired.selectionId}` : 'no dark paired';
                return `<b>#${p.light.selectionId}</b><br>${label}: ${p[rateKey] != null ? p[rateKey].toExponential(3) : '—'} ${yUnit}<br>${dlbl}`;
              }),
              mode: 'markers', type: 'scatter', name: label, hoverinfo: 'text',
              marker: { size: 12, color, symbol: sym, line: { width: 2.5, color } }
            }];
          }
          const groups = {};
          photoRows.forEach(p => {
            const key = p.s ? p.s.name : '__unassigned__';
            if (!groups[key]) groups[key] = [];
            groups[key].push(p);
          });
          return Object.entries(groups).map(([name, rows]) => {
            const c = name === '__unassigned__' ? '#cccccc' : sampleColor(name);
            return {
              x: rows.map(p => p.lMid), y: rows.map(p => p[rateKey]),
              text: rows.map(p => {
                const dlbl = p.paired ? `paired dark #${p.paired.selectionId}` : 'no dark paired';
                return `<b>#${p.light.selectionId} [${name === '__unassigned__' ? 'unassigned' : name}]</b><br>${label}: ${p[rateKey] != null ? p[rateKey].toExponential(3) : '—'} ${yUnit}<br>${dlbl}`;
              }),
              mode: 'markers', type: 'scatter',
              name: `${label} — ${name === '__unassigned__' ? 'Unassigned' : name}`, hoverinfo: 'text',
              marker: { size: 12, color: c, symbol: sym, line: { width: 2.5, color: c } }
            };
          });
        };

        const traces = [
          ...mkPhotoTraces('net',   'Net (measured)',         COLOR_NET,   'circle-open'),
          ...mkPhotoTraces('resp',  'Respiration (dark)', COLOR_RESP,  'square-open'),
          ...mkPhotoTraces('gross', 'Gross (light\u2212dark)',       COLOR_GROSS, 'diamond-open')
        ];

        Plotly.newPlot(safeId, traces, {
          title: { text: `${sig} — photosynthesis rates`, font: { size: 15, color: '#2c3e50' }, x: 0.5 },
          paper_bgcolor: '#ffffff', plot_bgcolor: '#ffffff',
          xaxis: { title: { text: 'Light midpoint time (min)', standoff: 10 }, zeroline: false, showgrid: true, gridcolor: '#e9ecef' },
          yaxis: { title: { text: yUnit, standoff: 8 }, tickformat: '.2e', zeroline: true, zerolinecolor: '#ccc' },
          margin: { t: 45, b: 70, l: 110, r: 20 },
          hovermode: 'closest',
          legend: { orientation: 'h', y: -0.32, x: 0.5, xanchor: 'center', font: { size: 10 } }
        }, { responsive: true, displayModeBar: false });
      });
    }
  });
}

// ======================
document.getElementById('MIMS_file').addEventListener('change', function (ev) {
  selectedFile = ev.target.files[0];
  const label = document.querySelector('label[for="MIMS_file"]');
  if (label && selectedFile) label.textContent = selectedFile.name;
  // reset UI bits
  document.getElementById('raw-container').style.display = 'none';
  document.getElementById('normalized-container').style.display = 'none';
  document.getElementById('preview-label').style.display = 'none';
  document.getElementById('normalized-preview-label').style.display = 'none';
  document.getElementById('normalization-controls').style.display = 'none';
  document.getElementById('regression-results-table').innerHTML = '';
  document.getElementById('find-coefficients-label').style.display = 'none';
  document.getElementById('regression-controls-row').style.display = 'none';
  document.getElementById('photo-mode-row').style.display = 'none';
  clickRegressionMode = false;
  document.getElementById('xlsx-download-section').style.display = 'none';
  document.getElementById('early-xlsx-download-section').style.display = 'none';
  regressionResults = []; currentZoomRange = null; rawTraceIndicesBySelection.clear(); normTraceIndicesBySelection.clear(); selectionCounter = 0;
  mimsCalibrations = {}; regressionConditions = {}; photoMode = false; newRegressionCondition = null;
  mimsNormFactor = null; normMode = 'single'; normMultiDraft = []; normSingleDraft = { value: '', unit: '' };
  const photoBtn = document.getElementById('photo-mode-btn');
  if (photoBtn) { photoBtn.classList.remove('btn-success'); photoBtn.classList.add('btn-outline-success'); photoBtn.textContent = '🌿 Photosynthesis rates'; }
  const preselectGrp = document.getElementById('photo-preselect-group');
  if (preselectGrp) preselectGrp.style.display = 'none';
  ['tab-photo-li', 'tab-photoplot-li'].forEach(id => { const el = document.getElementById(id); if (el) el.style.display = 'none'; });
  const err = document.getElementById('mims-error-alert'); if (err) err.innerHTML = '';
  // Auto-preview immediately after file selection
  if (selectedFile) {
    const errDiv = document.getElementById('mims-error-alert'); if (errDiv) errDiv.innerHTML = '';
    const selectedModel = (document.querySelector('select[name="MIMS_model"]') || {}).value || '';
    const ext = (selectedFile.name.split('.').pop() || '').toLowerCase();
    const isCSV = ext === 'csv';
    const isASCI = ext === 'asc' || ext === 'asci';
    let valid = false;
    if (selectedModel.includes('HPR40') && isCSV) valid = true;
    if ((selectedModel.includes('MSGAS') || selectedModel.includes('QMS')) && isASCI) valid = true;
    if (!valid) { if (errDiv) errDiv.innerHTML = `<div class="alert alert-danger">Invalid file type for selected model.</div>`; return; }
    parseMIMSFile(selectedFile, function(result) {
      if (!result || !result.data || result.data.length === 0) {
        document.getElementById('mims-error-alert').innerHTML = `<div class="alert alert-danger">No data parsed.</div>`;
        return;
      }
      if (result.fieldUnits) Object.assign(mimsFieldUnits, result.fieldUnits);
      plotMIMSData(result);
    });
  }
});

// ── Try with example data ──────────────────────────────────────────────
const MIMS_EXAMPLES = {
    'MASsoft': { model: 'HPR40', file: 'Example file MassSoft 7.csv' },
    'Quadera': { model: 'MSGAS', file: 'Example file Quadera.asc' },
    'Quadstar': { model: 'QMS', file: 'Example file Quadstar32bit.asc' }
};

async function loadMimsExampleData(label, btn) {
    const orig = btn.textContent;
    const entry = MIMS_EXAMPLES[label];
    if (!entry) return;
    const url = '/static/files/examples/mims/' + encodeURIComponent(entry.file);
    try {
        btn.disabled = true; btn.textContent = '\u23F3 Loading\u2026';
        const r = await fetch(url);
        if (!r.ok) throw new Error('HTTP ' + r.status);
        const blob = await r.blob();
        const file = new File([blob], entry.file);
        // Set MIMS model dropdown
        const modelSel = document.querySelector('select[name="MIMS_model"]');
        if (modelSel) modelSel.value = entry.model;
        // Inject file into file input and trigger change
        const dt = new DataTransfer();
        dt.items.add(file);
        const fi = document.getElementById('MIMS_file');
        fi.files = dt.files;
        fi.dispatchEvent(new Event('change'));
    } catch (e) {
        const errDiv = document.getElementById('mims-error-alert');
        if (errDiv) errDiv.innerHTML = `<div class="alert alert-danger">Could not load example file: ${e.message}</div>`;
    } finally {
        btn.disabled = false; btn.textContent = orig;
    }
}