"""The example workbook of the Absorption Spectra page, built from the calibration dataset.

    python -m website.cyanospectra.examples          # (re)write the workbook

One .xlsx with the same cultures measured three ways, one sheet each (whole cells, methanol extracts,
PBS extracts), plus an "About" sheet. Only the exponential-phase cultures (replicate ``_1``) that have
all three measurements: HL has two replicates, and the PBS extract of HH 3_1 was only partly measured,
so HH 3_1 is left out of every sheet. Values are copied unchanged from the calibration files.
Cultures: Zavrel et al. 2021, Algal Research 56: 102328 (doi:10.1016/j.algal.2021.102328).
"""
from __future__ import annotations
import re
import sys
from pathlib import Path

from .parsing import parse_table

CALIBRATION = Path(__file__).parent / "data" / "calibration"
SOURCES = {"whole": "synechocystis_whole_cells_3_phases.xlsx", "chl_car": "synechocystis_methanol_extracts_3_phases.xlsx",
           "pbs": "synechocystis_pbs_extracts_3_phases.xlsx"}
# sheet names: each contains a parsing.SHEET_KEYWORDS word, so uploads read the right sheet per type
SHEETS = {"whole": "Whole cells", "chl_car": "Methanol extracts", "pbs": "PBS extracts"}
FILENAME = "Synechocystis example spectra.xlsx"
OUT = Path(__file__).resolve().parents[1] / "static" / "files" / "examples" / "absorption" / FILENAME
CONDITIONS = {"HH": "High light, high CO2", "HL": "High light, low CO2", "LH": "Low light, high CO2",
              "LL": "Low light, low CO2"}
ABOUT = [
    "Synechocystis sp. PCC 6803 WT: example absorption spectra for CyanoTools (https://www.cyano.tools/absorption)",
    "",
    "The same cultures measured three ways, one sheet each: whole cells (cell suspension), methanol extracts "
    "(chlorophyll a and carotenoids) and phosphate-buffer (PBS) extracts (phycocyanin and allophycocyanin).",
    "Upload this file and choose what you measured: the tool reads the matching sheet.",
    "",
    "Sample names: condition replicate_1. 1st letter = light (H high, L low), 2nd letter = CO2 (H high, L low); "
    "exponential growth phase. HL has two replicates; HH 3_1 is left out (its PBS extract was only partly measured).",
    "Blank: the solvent / medium blank, subtracted automatically.",
    "",
    "Cultures: Zavřel T, Schoffman H, Lukeš M, Fedorko J, Keren N, Červený J (2021) Monitoring fitness and "
    "productivity in cyanobacteria batch cultures. Algal Research 56: 102328. doi:10.1016/j.algal.2021.102328",
    "Methanol extracts: Zavřel T, Sinetova MA, Červený J (2015) Measurement of chlorophyll a and carotenoids "
    "concentration in cyanobacteria. Bio-protocol 5(9): e1467. doi:10.21769/BioProtoc.1467",
    "PBS extracts: Zavřel T, Chmelík D, Sinetova MA, Červený J (2018) Spectrophotometric determination of phycobiliprotein content in cyanobacterium Synechocystis. "
    "JoVE 139: e58076. doi:10.3791/58076",
    "",
    "The extraction volumes were not recorded: the tool computes amounts for 1 mL of culture in 1 mL of solvent, "
    "so the PC and APC amounts per culture are not to scale (ratios such as APC/PC are unaffected).",
    "Measured by T. Danišová, DoAB CzechGlobe.",
]


def samples() -> list[str]:
    """Exponential-phase cultures with all three measurements, ordered as CONDITIONS."""
    sets = [set(parse_table(CALIBRATION / f)["samples"]) for f in SOURCES.values()]
    common = {n for n in set.intersection(*sets) if re.fullmatch(r"[HL]{2} \d_1", n)}
    return sorted(common, key=lambda n: (list(CONDITIONS).index(n[:2]), n))


def _columns(path: Path, names: list[str]) -> tuple[list, list, dict]:
    """Wavelengths, blank and the named sample columns, read cell by cell (values unchanged)."""
    import openpyxl
    rows = list(openpyxl.load_workbook(path, read_only=True, data_only=True).worksheets[0].iter_rows(values_only=True))
    hi = next(i for i, r in enumerate(rows) if any(isinstance(v, str) and v.strip() in names for v in r))
    head = [str(v).strip() if v is not None else "" for v in rows[hi]]
    data = [r for r in rows[hi + 1:] if isinstance(r[0], (int, float))]
    col = {h: j for j, h in enumerate(head) if h}
    blank = next(j for h, j in col.items() if h.lower() == "blank")
    return ([r[0] for r in data], [r[blank] for r in data], {n: [r[col[n]] for r in data] for n in names})


def build(out: Path = OUT) -> dict:
    import openpyxl
    from openpyxl.styles import Font
    names = samples()
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for kind, sheet in SHEETS.items():
        wl, blank, cols = _columns(CALIBRATION / SOURCES[kind], names)
        ws = wb.create_sheet(sheet)
        ws.append(["Wavelength (nm)", "Blank", *names])
        for i, w in enumerate(wl):
            ws.append([w, blank[i], *(cols[n][i] for n in names)])
        for c in ws[1]:
            c.font = Font(bold=True)
        ws.freeze_panes = "B2"
        ws.column_dimensions["A"].width = 16
    about = wb.create_sheet("About")
    for line in ABOUT:
        about.append([line])
    about["A1"].font = Font(bold=True)
    about.column_dimensions["A"].width = 120
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    return {"file": str(out), "samples": names, "sheets": list(SHEETS.values()) + ["About"]}


if __name__ == "__main__":
    print(build(Path(sys.argv[1]) if len(sys.argv) > 1 else OUT))
