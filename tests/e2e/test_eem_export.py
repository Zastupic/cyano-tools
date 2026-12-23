"""
E2E tests for the EEM / 77 K spectra .xlsx export (buildWorkbook in
js_ex_em_spectra_analysis.js).

Bug 1 — 'Params - Gauss Deconv' and the per-preset 'Deconv Ex…' sheets took
peak column headers from the FIRST fitted sample but wrote every sample's
values by peak INDEX. Samples whose peak set / order differs (e.g. a manually
adjusted fit, or a custom peak list) therefore had values under the wrong
peak's header. Columns must be matched by peak label.

Bug 2 — a duplicate excitation/emission wavelength (e.g. Ex 440 entered twice)
produced two sheets named 'Em@Ex440'; SheetJS throws on duplicate sheet names
and the whole export failed.
"""

import io
import math

import openpyxl
import pytest

pytestmark = pytest.mark.eem

SQ2PI = math.sqrt(2 * math.pi)


def _area(a, sig):
    return abs(a) * abs(sig) * SQ2PI


def _set_wavelength_inputs(page, prefix, vals):
    """Set the 6 Ex or Em wavelength inputs (they may sit in a collapsed panel)."""
    page.evaluate(
        """([prefix, vals]) => {
            for (let i = 1; i <= 6; i++) {
                document.getElementById(prefix + i).value = vals[i - 1] ?? '';
            }
        }""", [prefix, [str(v) for v in vals]])


def _load_example(page, ex=None, em=None):
    """Open /EEM, optionally set Ex/Em wavelength inputs, run the example data."""
    page.goto("/EEM", wait_until="domcontentloaded", timeout=60000)
    page.wait_for_function("typeof XLSX !== 'undefined' && typeof loadExampleData === 'function'",
                           timeout=60000)
    for prefix, vals in (("eem-ex-", ex), ("eem-em-", em)):
        if vals is not None:
            _set_wavelength_inputs(page, prefix, vals)
    page.locator("button[onclick='loadExampleData(this)']").first.click()
    page.wait_for_function("eemData && eemData.files && eemData.files.length === 9",
                           timeout=90000)


def _download_xlsx(page):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    with page.expect_download(timeout=30000) as dl:
        page.evaluate("downloadXLSX()")
    with open(dl.value.path(), "rb") as fh:
        data = fh.read()
    assert not errors, errors
    assert dl.value.suggested_filename == "EEM_analysis.xlsx"
    return openpyxl.load_workbook(io.BytesIO(data), data_only=True)


def _sheet_aoa(page, name):
    return page.evaluate(
        """(name) => {
            const wb = buildWorkbook();
            if (!wb.Sheets[name]) return null;
            return XLSX.utils.sheet_to_json(wb.Sheets[name], {header: 1, defval: ''});
        }""", name)


# ── Bug 2: duplicate wavelengths ───────────────────────────────────────────

def test_duplicate_wavelength_inputs_are_deduplicated_and_export_succeeds(page):
    _load_example(page, ex=[440, 440, 620], em=[689, 689.4, 724])
    ex_wls = page.evaluate("eemData.ex_wls")
    em_wls = page.evaluate("eemData.em_wls")
    assert ex_wls.count(440) == 1, ex_wls
    assert em_wls.count(689) == 1, em_wls

    wb = _download_xlsx(page)
    names = wb.sheetnames
    assert len(names) == len(set(names)), names
    assert "Em@Ex440" in names and "Ex@Em689" in names


def test_reextract_with_duplicate_wavelengths_export_succeeds(page):
    _load_example(page)
    _set_wavelength_inputs(page, "eem-ex-", [440, 440, 560])
    _set_wavelength_inputs(page, "eem-em-", [724, 724])
    page.evaluate("reExtractSpectraFromMaps()")
    assert page.evaluate("eemData.ex_wls") == [440, 560]
    assert page.evaluate("eemData.em_wls") == [724]

    wb = _download_xlsx(page)
    names = wb.sheetnames
    assert len(names) == len(set(names)), names
    assert names.count("Em@Ex440") == 1


def test_build_workbook_guards_against_duplicate_sheet_names(page):
    """Even if a duplicate slips into eemData, the export must not throw."""
    _load_example(page)
    names = page.evaluate(
        """() => {
            eemData.ex_wls = eemData.ex_wls.concat(eemData.ex_wls);
            eemData.em_wls = eemData.em_wls.concat(eemData.em_wls);
            return buildWorkbook().SheetNames;
        }""")
    assert len(names) == len(set(names)), names
    assert "Em@Ex440" in names


# ── Bug 1: Gaussian deconvolution columns matched by label ─────────────────

# Per-sample fits for the Ex 440 preset: (label, mu, amplitude, sigma).
# Sample 0: preset order. Sample 1: different order + no 'PBS tail'.
# Sample 2: extra 'F707' peak and a duplicated 'PSI' label.
# Sample 3: manually adjusted fit (saveAdjustedFit stores no peakLabels).
FITS = [
    [("PBS tail", 665, 1.0, 5.0), ("CP43", 685, 2.0, 5.0),
     ("CP47", 695, 3.0, 4.0), ("PSI", 720, 4.0, 9.0)],
    [("CP47", 695, 30.0, 4.5), ("CP43", 685, 20.0, 5.5), ("PSI", 720, 40.0, 8.0)],
    [("CP43", 686, 200.0, 5.0), ("CP47", 694, 300.0, 4.0), ("PSI", 721, 400.0, 9.0),
     ("F707", 707, 700.0, 6.0), ("PSI", 735, 800.0, 7.0)],
    [(None, 684, 11.0, 5.0), (None, 696, 13.0, 4.0)],
]


def _inject_fits(page):
    files = page.evaluate("eemData.files.slice(0, %d)" % len(FITS))
    payload = []
    for fname, fit in zip(files, FITS):
        fp = []
        for _, mu, a, s in fit:
            fp += [a, mu, s]
        labels = [lbl for lbl, *_ in fit]
        payload.append({"fname": fname, "fitParams": fp,
                        "peakLabels": None if labels[0] is None else labels})
    page.evaluate(
        """(payload) => {
            deconvBatchResults = { ex440: {}, ex620: {}, ex560: {} };
            payload.forEach(p => {
                const r = { fitParams: p.fitParams, r2: 0.99, exWl: 440 };
                if (p.peakLabels) r.peakLabels = p.peakLabels;
                deconvBatchResults.ex440[p.fname] = r;
            });
        }""", payload)
    return files


def _row_by_sample(aoa, fname, start=1):
    for r in aoa[start:]:
        if r and r[0] == fname:
            return r
    raise AssertionError(f"no row for {fname}")


def test_gauss_params_sheet_maps_peak_areas_by_label(page):
    _load_example(page)
    files = _inject_fits(page)
    aoa = _sheet_aoa(page, "Params - Gauss Deconv")
    assert aoa is not None
    header = aoa[0]
    assert len(header) == len(set(header)), header

    for fname, fit in zip(files, FITS):
        row = dict(zip(header, _row_by_sample(aoa, fname)))
        seen = {}
        own_cols = set()
        for lbl, mu, a, s in fit:
            if lbl is None:
                lbl = page.evaluate("(mu) => deconvPeakLabel(mu)", mu)
            seen[lbl] = seen.get(lbl, 0) + 1
            key = lbl if seen[lbl] == 1 else f"{lbl} #{seen[lbl]}"
            col = f"Ex 440 {key} Area"
            own_cols.add(col)
            assert col in header, (col, header)
            assert row[col] == pytest.approx(_area(a, s), rel=1e-9), (fname, col)
        # Peaks this sample does not have must be blank, not someone else's value
        for col in header:
            if col.endswith(" Area") and col not in own_cols:
                assert row[col] == "", (fname, col, row[col])

    # Family sums are computed from the sample's own labels
    row1 = dict(zip(header, _row_by_sample(aoa, files[1])))
    assert row1["Ex 440 PSII (sum)"] == pytest.approx(
        _area(30.0, 4.5) + _area(20.0, 5.5), rel=1e-9)
    assert row1["Ex 440 PSI (sum)"] == pytest.approx(_area(40.0, 8.0), rel=1e-9)
    row2 = dict(zip(header, _row_by_sample(aoa, files[2])))
    assert row2["Ex 440 PSI (sum)"] == pytest.approx(
        _area(400.0, 9.0) + _area(800.0, 7.0), rel=1e-9)

    # Preset peaks keep their canonical order at the front of the header
    area_cols = [h for h in header if h.endswith(" Area")]
    assert area_cols[:4] == ["Ex 440 PBS tail Area", "Ex 440 CP43 Area",
                             "Ex 440 CP47 Area", "Ex 440 PSI Area"]


def test_deconv_preset_sheet_maps_peaks_by_label(page):
    _load_example(page)
    files = _inject_fits(page)
    aoa = _sheet_aoa(page, "Deconv Ex440")
    assert aoa is not None
    header = aoa[0]
    assert len(header) == len(set(header)), header

    for fname, fit in zip(files, FITS):
        row = dict(zip(header, _row_by_sample(aoa, fname)))
        seen = {}
        own = set()
        for lbl, mu, a, s in fit:
            if lbl is None:
                lbl = page.evaluate("(mu) => deconvPeakLabel(mu)", mu)
            seen[lbl] = seen.get(lbl, 0) + 1
            key = lbl if seen[lbl] == 1 else f"{lbl} #{seen[lbl]}"
            own.add(key)
            assert row[f"{key} Position (nm)"] == pytest.approx(mu), (fname, key)
            assert row[f"{key} Amplitude"] == pytest.approx(a), (fname, key)
            assert row[f"{key} FWHM (nm)"] == pytest.approx(2.355 * s), (fname, key)
            assert row[f"{key} Area"] == pytest.approx(_area(a, s), rel=1e-9)
        for col in header:
            if col.endswith(" Position (nm)"):
                key = col[: -len(" Position (nm)")]
                if key not in own:
                    assert row[col] == "", (fname, col, row[col])
