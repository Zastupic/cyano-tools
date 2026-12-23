/*
 * Shared Excel export helper for all analysis tools (Phase 1 of
 * .claude/docs/export_format.md).
 *
 * A tool describes its workbook as a JSON spec (see website/xlsx_export.py), then:
 *
 *     CyanoExport.download({
 *       tool: 'slowkin', dataset: 'my_run',
 *       info: [['Instrument', 'AquaPen']],
 *       sheets: [{ name: 'Results', columns: ['Group', 'Sample', {key: 'fvfm', label: 'Fv/Fm'}],
 *                  rows: [{Group: 'WT', Sample: 's1', fvfm: 0.71}] }]
 *     });
 *
 * The server (POST /api/export_xlsx) builds the formatted workbook in memory and
 * returns it; nothing is stored. Values: NaN / ±Infinity → 'n.d.' (should exist but
 * could not be determined); null / undefined / '' → blank (not applicable).
 */
(function (global) {
  'use strict';

  var ND = 'n.d.';
  var ENDPOINT = '/api/export_xlsx';

  function pad(n) { return (n < 10 ? '0' : '') + n; }

  /** 'YYYY-MM-DD_HHMM' in the user's local time (for file names). */
  function stamp(d) {
    d = d || new Date();
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
      '_' + pad(d.getHours()) + pad(d.getMinutes());
  }

  /** 'YYYY-MM-DD HH:MM' in the user's local time (for the Info sheet). */
  function exportedLabel(d) {
    d = d || new Date();
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
      ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes());
  }

  function safePart(s) {
    return String(s == null ? '' : s).replace(/\.[^.]*$/, '').replace(/[^A-Za-z0-9._-]+/g, '_')
      .replace(/^_+|_+$/g, '').slice(0, 60);
  }

  /** <tool>_<dataset>_<YYYY-MM-DD_HHMM>.xlsx */
  function filename(tool, dataset, d) {
    return [safePart(tool), safePart(dataset), stamp(d)].filter(Boolean).join('_') + '.xlsx';
  }

  /** One value as it must travel in JSON (JSON.stringify would turn NaN into null). */
  function cell(v) {
    if (v === undefined || v === null) return null;
    if (typeof v === 'number') return isFinite(v) ? v : ND;
    if (v instanceof Date) return isNaN(v.getTime()) ? null : v.toISOString();
    return v;
  }

  function prepRow(r) {
    if (Array.isArray(r)) return r.map(cell);
    var out = {};
    Object.keys(r || {}).forEach(function (k) { out[k] = cell(r[k]); });
    return out;
  }

  /** Copy of spec ready to send: cleaned values, file name and export time filled in. */
  function prepare(spec) {
    var now = new Date();
    var out = Object.assign({}, spec);
    out.exported = out.exported || exportedLabel(now);
    out.filename = out.filename || filename(out.tool, out.dataset, now);
    out.info = (out.info || []).map(function (kv) { return [kv[0], cell(kv[1])]; });
    out.sheets = (out.sheets || []).map(function (sh) {
      var s = Object.assign({}, sh);
      if (Array.isArray(sh.rows)) s.rows = sh.rows.map(prepRow);
      return s;
    });
    return out;
  }

  function saveBlob(blob, name) {
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 10000);
  }

  /** POST the spec; resolves to {blob, filename} without saving (e.g. to put it in a ZIP). */
  function build(spec) {
    var body = prepare(spec);
    return fetch(ENDPOINT, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    }).then(function (resp) {
      if (!resp.ok) {
        return resp.json().catch(function () { return {}; }).then(function (j) {
          throw new Error(j.message || ('Export failed (HTTP ' + resp.status + ')'));
        });
      }
      return resp.blob().then(function (blob) { return { blob: blob, filename: body.filename }; });
    });
  }

  /** POST the spec, save the returned .xlsx. Resolves to the file name; rejects with Error. */
  function download(spec) {
    return build(spec).then(function (r) {
      saveBlob(r.blob, r.filename);
      return r.filename;
    });
  }

  global.CyanoExport = {
    ND: ND, cell: cell, stamp: stamp, filename: filename,
    prepare: prepare, build: build, download: download, saveBlob: saveBlob
  };
})(window);
