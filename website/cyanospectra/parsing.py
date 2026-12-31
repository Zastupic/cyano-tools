"""Parsing of spectra from Excel files, delimited text and text pasted from a spreadsheet.

CyanoTools patches (see UPSTREAM.md):
- Strings are never treated as file paths unless ``allow_paths=True`` (path-injection guard
  for web use). ``pathlib.Path`` objects are still accepted.
- One grid-based reader for Excel and text: annotation rows above the header (e.g. dilution
  notes), the header row, and the numeric block are detected automatically.
- Empty and partial columns are dropped with structured findings instead of failing the file.
- Columns named ``blank`` are kept apart in ``spectra['blanks']``.
- Shimadzu UVProbe-style text (preamble + ``"Wavelength nm.","Abs."``) is recognised.
- Shimadzu UVProbe native ``.spc`` files (OLE2 compound documents) are read by ``uvprobe.py``.
- ``RANGE_LIMITED``: a shorter spectrum that narrows the shared grid is named.
- ``pick_sheet``: in a workbook with one sheet per measurement type, the sheet named for the type.
"""
from __future__ import annotations
import io
import math
import re
from pathlib import Path
import numpy as np
import pandas as pd
from . import uvprobe

NAN = float("nan")
_DILUTION = re.compile(r"(\d+(?:[.,]\d+)?)\s*[x\u00d7]\s*dil", re.I)
_GENERIC = re.compile(r"^(abs\.?|absorbance|abs\. ?\(a\)|value|data)$", re.I)
_BLANK = re.compile(r"^\s*blank\b", re.I)
# a partial column covering less than this fraction of the widest column is dropped
PARTIAL_FRACTION = 0.5


def _to_float(s) -> float:
    if isinstance(s, (int, float, np.integer, np.floating)) and not isinstance(s, bool):
        return float(s)
    s = str(s).strip().strip('"').strip("'").replace("\u00a0", "")
    if s == "" or s.lower() in ("nan", "none"):
        return NAN
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return NAN


def _finding(code, severity, message, sample=None, value=None):
    return {"code": code, "severity": severity, "message": message, "sample": sample, "value": value}


def _is_num(s) -> bool:
    return math.isfinite(_to_float(s))


def _detect_delimiter(lines):
    sample = lines[:60]
    if any("\t" in l for l in sample):
        return "\t"
    if any(";" in l for l in sample):
        return ";"
    if any("," in l for l in sample):
        # comma is a delimiter only if every numeric-looking line splits into plain floats
        numeric = [l for l in sample if _is_num(re.split(r"[,\s]", l.strip(), maxsplit=1)[0])]
        ok = bool(numeric)
        for l in numeric:
            toks = [t.strip().strip('"') for t in l.split(",")]
            if len(toks) < 2:
                ok = False
                break
            for tok in toks:
                try:
                    float(tok)
                except ValueError:
                    ok = False
        if ok:
            return ","
    return None  # whitespace (decimal comma allowed)


def _unique(names):
    seen, out = {}, []
    for n in names:
        n = str(n).strip() or "sample"
        if n in seen:
            seen[n] += 1
            n = f"{n}_{seen[n]}"
        else:
            seen[n] = 1
        out.append(n)
    return out


def _build(wl, data, names, step=1.0, findings=None, metadata=None, blanks=None) -> dict:
    """Sort, drop duplicate wavelengths, drop empty/partial columns, resample onto a shared grid."""
    findings = list(findings or [])
    wl = np.asarray(wl, float)
    data = np.asarray(data, float)
    if data.ndim == 1:
        data = data[:, None]
    keep = np.isfinite(wl)
    wl, data = wl[keep], data[keep]
    order = np.argsort(wl, kind="stable")
    wl, data = wl[order], data[order]
    _, idx = np.unique(wl, return_index=True)
    wl, data = wl[idx], data[idx]
    if wl.size < 2:
        raise ValueError("fewer than 2 numeric wavelength values")
    spans = {}
    for j, n in enumerate(names):
        valid = np.isfinite(data[:, j])
        if valid.sum() < 2:
            findings.append(_finding("EMPTY_COLUMN", "info", f"{n}: no data; column ignored.", n))
            continue
        spans[j] = (float(wl[valid][0]), float(wl[valid][-1]))
    if not spans:
        raise ValueError("no column has at least 2 numeric values")
    widest = max(hi - lo for lo, hi in spans.values())
    for j in list(spans):
        lo, hi = spans[j]
        if (hi - lo) < PARTIAL_FRACTION * widest:
            findings.append(_finding("PARTIAL_COLUMN", "warning",
                                     f"{names[j]}: data only at {lo:.0f}-{hi:.0f} nm; column ignored.",
                                     names[j], [lo, hi]))
            del spans[j]
    lo = max(s[0] for s in spans.values())
    hi = min(s[1] for s in spans.values())
    if hi <= lo:
        raise ValueError("columns share no common wavelength range")
    # a shorter spectrum (e.g. an aborted scan) narrows the shared grid for every sample: say which one
    ulo, uhi = min(s[0] for s in spans.values()), max(s[1] for s in spans.values())
    if hi - lo < (uhi - ulo) - 1.5 * step:
        lim = [names[j] for j, (a, b) in spans.items() if (a == lo and lo > ulo) or (b == hi and hi < uhi)]
        shown = ", ".join(lim[:5]) + (f" and {len(lim) - 5} more" if len(lim) > 5 else "")
        findings.append(_finding("RANGE_LIMITED", "warning",
                                 f"All spectra are cut to {lo:.0f}-{hi:.0f} nm because {shown} "
                                 f"{'covers' if len(lim) == 1 else 'cover'} only that range (the others cover "
                                 f"{ulo:.0f}-{uhi:.0f} nm). Leave {'it' if len(lim) == 1 else 'them'} out to "
                                 "analyse the full range.", lim[0] if len(lim) == 1 else None, [lo, hi]))
    grid = np.arange(math.ceil(lo / step) * step, math.floor(hi / step) * step + step / 2, step)
    samples = {}
    for j in spans:
        valid = np.isfinite(data[:, j])
        samples[names[j]] = np.interp(grid, wl[valid], data[valid, j])
    bl = {}
    for n, (bw, by) in (blanks or {}).items():
        v = np.isfinite(by) & np.isfinite(bw)
        if v.sum() >= 2:
            bl[n] = np.interp(grid, bw[v], by[v])
    meta = {n: m for n, m in (metadata or {}).items() if n in samples}
    out = {"wavelength": grid, "samples": samples, "metadata": meta,
           "source": {"n_raw_points": int(wl.size), "raw_range": [float(wl[0]), float(wl[-1])],
                      "findings": findings}}
    if bl:
        out["blanks"] = bl
    return out


def _clean_title(s: str) -> str:
    s = str(s).strip().strip('"')
    s = re.sub(r"\s*-\s*RawData\s*$", "", s, flags=re.I)
    s = re.sub(r"\.(spc|vsp|txt|csv)$", "", s, flags=re.I)
    return s.strip()


def _from_grid(grid, step=1.0) -> dict:
    """Parse a list of rows (cells: str/number/None).

    Layout: optional annotation rows, optional header row, then numeric rows whose first cell is
    the wavelength. Annotation rows give per-column metadata; '10x diluted' sets 'dilution'.
    """
    rows = [list(r) for r in grid]
    rows = [r for r in rows if any(c is not None and str(c).strip() != "" for c in r)]
    if not rows:
        raise ValueError("empty input")
    ncol = max(len(r) for r in rows)
    rows = [r + [None] * (ncol - len(r)) for r in rows]

    def numeric_row(r):
        return _is_num(r[0]) and any(_is_num(c) for c in r[1:])

    start = next((i for i, r in enumerate(rows) if numeric_row(r)), None)
    if start is None:
        raise ValueError("no data rows (first column must be wavelength)")
    pre = rows[:start]
    body = [r for r in rows[start:] if _is_num(r[0])]
    if ncol < 2:
        raise ValueError("need a wavelength column and at least one sample column")

    def txt(c):
        return "" if c is None or (isinstance(c, float) and math.isnan(c)) else str(c).strip().strip('"')

    header = pre[-1] if pre else None
    annotations = pre[:-1] if pre else []
    names_raw = [txt(c) for c in header[1:]] if header else [""] * (ncol - 1)
    arr = np.full((len(body), ncol), NAN)
    for i, r in enumerate(body):
        for j, c in enumerate(r):
            arr[i, j] = _to_float(c) if c is not None else NAN
    # drop columns that are empty AND unnamed (spreadsheet separator columns)
    cols = [j for j in range(1, ncol) if names_raw[j - 1] or np.isfinite(arr[:, j]).any()]
    titles = [_clean_title(txt(a[0])) for a in annotations if txt(a[0]) and all(not txt(c) for c in a[1:])]
    names = []
    for j in cols:
        n = names_raw[j - 1]
        if not n or (_GENERIC.match(n) and len(cols) == 1):
            # unnamed, or a single generic column ('Abs.'): use the title line, else a placeholder
            # that callers may replace with the file name
            n = titles[0] if (titles and len(cols) == 1) else f"Sample_{j}"
        names.append(n)
    names = _unique(names)
    meta, blanks, keep_j, keep_n = {}, {}, [], []
    for j, n in zip(cols, names):
        notes = [txt(a[j]) for a in annotations if j < len(a) and txt(a[j])]
        if _BLANK.match(n):
            blanks[n] = (arr[:, 0], arr[:, j])
            continue
        keep_j.append(j)
        keep_n.append(n)
        if notes:
            m = {"annotation": "; ".join(notes)}
            d = _DILUTION.search(" ".join(notes))
            if d:
                m["dilution"] = float(d.group(1).replace(",", "."))
            meta[n] = m
    if not keep_j:
        raise ValueError("need at least one sample column")
    return _build(arr[:, 0], arr[:, keep_j], keep_n, step, metadata=meta, blanks=blanks)


def _from_dataframe(df: pd.DataFrame, step=1.0) -> dict:
    """DataFrame whose columns are the header (as written by pandas)."""
    grid = [list(df.columns)] + df.astype(object).where(pd.notna(df), None).values.tolist()
    return _from_grid(grid, step)


def _text_rows(text: str):
    lines = [l for l in text.replace("\r\n", "\n").replace("\r", "\n").split("\n") if l.strip()]
    if not lines:
        raise ValueError("empty input")
    delim = _detect_delimiter(lines)
    return [[c.strip() for c in (l.split(delim) if delim else l.split())] for l in lines]


def parse_pasted(text: str, step: float = 1.0) -> dict:
    """Parse text copied from a spreadsheet or a delimited file.

    Delimiter (tab, ';', ',', whitespace) and decimal separator (',' or '.') are detected.
    The first column is wavelength (nm); a header row and annotation rows above it are optional.
    """
    rows = _text_rows(text)
    # header with one cell fewer than the data rows: names only, no wavelength label
    start = next((i for i, r in enumerate(rows) if _is_num(r[0])), None)
    if start is not None and start > 0:
        h = rows[start - 1]
        ncol = max(len(r) for r in rows[start:])
        if len(h) == ncol - 1 and not _is_num(h[0]):
            rows[start - 1] = [""] + h
    if start is None:
        raise ValueError("no data rows")
    return _from_grid(rows, step)


def _decode(b: bytes) -> str:
    if b[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return b.decode("utf-16")
    for enc in ("utf-8-sig", "latin-1"):
        try:
            return b.decode(enc)
        except UnicodeError:
            continue
    return b.decode("latin-1", "replace")


def is_excel_bytes(b: bytes) -> bool:
    return b[:2] == b"PK" or b[:4] == b"\xd0\xcf\x11\xe0"


# one workbook can hold all three measurements of the same cultures, one sheet each (as the example file):
# the sheet whose name contains one of these words is read for that measurement type
SHEET_KEYWORDS = {"whole": ("whole",), "chl_car": ("methanol", "ethanol", "acetone", "dmf", "dmso", "chl"), "pbs": ("pbs", "phycobili", "aqueous")}


def pick_sheet(b: bytes, kind: str | None):
    """Sheet to read for a measurement type: the one named for it (SHEET_KEYWORDS), else the first."""
    words = SHEET_KEYWORDS.get(kind or "")
    if not words or not is_excel_bytes(b):
        return 0
    try:
        names = pd.ExcelFile(io.BytesIO(b)).sheet_names
    except Exception:
        return 0
    if len(names) < 2:
        return 0
    return next((n for n in names if any(w in str(n).lower() for w in words)), 0)


def parse_excel_bytes(b: bytes, sheet_name=0, step: float = 1.0) -> dict:
    raw = pd.read_excel(io.BytesIO(b), sheet_name=sheet_name, header=None)
    grid = raw.astype(object).where(pd.notna(raw), None).values.tolist()
    return _from_grid(grid, step)


def is_uvprobe_bytes(b: bytes) -> bool:
    """A Shimadzu UVProbe .spc file (OLE2 compound document holding a DataSpectrumStorage)."""
    if not uvprobe.is_compound_file(b):
        return False
    try:
        return any("/DataSpectrumStorage/" in p for p in uvprobe._Cfb(b).paths)
    except Exception:
        return False


def parse_uvprobe_spc(b: bytes, name: str = "Sample_1", step: float = 1.0) -> dict:
    """Shimadzu UVProbe .spc spectrum file -> spectra dict (sample named ``name``).

    Only absorbance spectra are accepted. ``metadata[name]['annotation']`` records the instrument,
    measurement time and slit width from the file.
    A file with several spectra gives one sample per spectrum (``uvprobe.sample_names``).
    """
    curves = uvprobe.read_spc(b)
    findings = []
    for c in curves:
        mode = (c["props"] or {}).get("Measuring Mode")
        if mode and not mode.lower().startswith("abs"):
            raise ValueError(f"measured in '{mode}' mode; only absorbance spectra can be analysed. "
                             "Convert the spectrum to absorbance in UVProbe and upload it again.")
        if not mode:
            findings.append(_finding("MODE_UNKNOWN", "info", f"{name}: measuring mode not recorded in the "
                                     "file; read as absorbance.", name))
    names = uvprobe.sample_names(curves, name)
    parsed = [_build(c["x"], c["y"], [n], step, metadata={n: {"annotation": uvprobe.annotation(c)}})
              for n, c in zip(names, curves)]
    out = merge_spectra(parsed, step)
    out["source"]["findings"] = findings + out["source"]["findings"]
    return out


def parse_table(source, sheet_name=0, step: float = 1.0, allow_paths: bool = False) -> dict:
    """Parse raw bytes, a DataFrame, pasted text, or a ``pathlib.Path``.

    A plain string is parsed as text. It is read as a file path only with ``allow_paths=True``
    (never do that with user input).
    """
    if isinstance(source, pd.DataFrame):
        return _from_dataframe(source, step)
    if isinstance(source, (bytes, bytearray)):
        b = bytes(source)
        if is_uvprobe_bytes(b):      # same OLE2 magic as legacy .xls: check first
            return parse_uvprobe_spc(b, step=step)
        if is_excel_bytes(b):
            return parse_excel_bytes(b, sheet_name, step)
        return parse_pasted(_decode(b), step)
    if isinstance(source, str) and allow_paths and "\n" not in source and len(source) < 1024 \
            and Path(source).exists():
        source = Path(source)
    if isinstance(source, Path):
        if source.suffix.lower() == ".spc":
            return parse_uvprobe_spc(source.read_bytes(), name=source.stem, step=step)
        if source.suffix.lower() in (".xlsx", ".xlsm", ".xls"):
            return parse_excel_bytes(source.read_bytes(), sheet_name, step)
        return parse_pasted(_decode(source.read_bytes()), step)
    if isinstance(source, str):
        return parse_pasted(source, step)
    raise TypeError(f"unsupported source type: {type(source)!r}")


def parse_metadata(source, allow_paths: bool = False) -> dict:
    """Metadata table (first column = sample name) -> {sample: {column: value}}."""
    if isinstance(source, dict):
        return {str(k): dict(v) for k, v in source.items()}
    if isinstance(source, pd.DataFrame):
        df = source
    elif isinstance(source, Path) or (allow_paths and isinstance(source, str) and "\n" not in source
                                      and Path(source).exists()):
        p = Path(str(source))
        df = pd.read_excel(p) if p.suffix.lower() in (".xlsx", ".xls") else pd.read_csv(p, sep=None, engine="python")
    elif isinstance(source, (bytes, bytearray)):
        b = bytes(source)
        df = pd.read_excel(io.BytesIO(b)) if is_excel_bytes(b) else \
            pd.read_csv(io.StringIO(_decode(b)), sep=None, engine="python")
    else:
        df = pd.read_csv(io.StringIO(str(source)), sep=None, engine="python")
    key = df.columns[0]
    out = {}
    for _, row in df.iterrows():
        out[str(row[key]).strip()] = {c: (None if pd.isna(row[c]) else (row[c].item() if hasattr(row[c], "item") else row[c]))
                                      for c in df.columns[1:]}
    return out


def metadata_from_names(names, fields=("strain", "light", "replicate"), sep="_") -> dict:
    """Derive metadata from sample names such as 'WT_LL_rep1'."""
    out = {}
    for n in names:
        parts = str(n).split(sep)
        out[str(n)] = {f: (parts[i] if i < len(parts) else None) for i, f in enumerate(fields)}
    return out


def merge_spectra(parsed: list, step: float = 1.0) -> dict:
    """Merge several parsed files (e.g. one Shimadzu file per sample) onto their common grid."""
    if len(parsed) == 1:
        return parsed[0]
    names, cols, wls, meta, findings, blanks = [], [], [], {}, [], {}
    for p in parsed:
        findings += p.get("source", {}).get("findings", [])
        for n, y in p["samples"].items():
            names.append(n)
            cols.append((p["wavelength"], y))
        for n, m in (p.get("metadata") or {}).items():
            meta.setdefault(n, m)
        for n, y in (p.get("blanks") or {}).items():
            blanks.setdefault(n, (p["wavelength"], y))
    uniq = _unique(names)
    renamed = {}
    for old, new in zip(names, uniq):
        if old != new:
            renamed[old] = new
    allwl = np.unique(np.concatenate([c[0] for c in cols]))
    data = np.full((allwl.size, len(cols)), NAN)
    for j, (w, y) in enumerate(cols):
        idx = np.searchsorted(allwl, w)
        data[idx, j] = y
    meta = {renamed.get(k, k): v for k, v in meta.items()}
    return _build(allwl, data, uniq, step, findings=findings, metadata=meta, blanks=blanks)
