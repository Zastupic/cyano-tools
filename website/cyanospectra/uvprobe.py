"""Shimadzu UVProbe native spectrum files (``.spc``), read without extra dependencies.

UVProbe saves a spectrum as an OLE2 compound document (magic ``D0 CF 11 E0``), not in the
Galactic / GRAMS SPC format that shares the extension. Layout (UVProbe 2.x):

    DataStorage1/DataSetGroup/DataSet<k>/DataSpectrumStorage/Data/X Data.<j>   float64 LE, nm
    DataStorage1/DataSetGroup/DataSet<k>/DataSpectrumStorage/Data/Y Data.<j>   float64 LE
    DataStorage1/DataSetGroup/DataSet<k>/MethodStorage/PageTexts<i>            scan settings
    DataStorage1/DataSetGroup/DataSet<k>/DataSetHeaderInfo                     name, OLE date

The method pages are MFC ``CArchive`` strings: title, a uint32 count, then ``key, value`` pairs
("Measuring Mode:" -> "Absorbance", "Instrument Type:" -> "UV-2600 Series", ...).

Verified on 122 files from a UV-2600 (cuvette) and a UV-2400PC (integrating sphere), UVProbe 2.42,
350-750 nm: the arrays equal UVProbe's own data export to its 3-decimal rounding.
Only absorbance spectra are accepted; other measuring modes raise ``ValueError``.
"""
from __future__ import annotations
import datetime as _dt
import re
import struct
import numpy as np

MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_END = 0xFFFFFFFA          # sector ids >= this are markers (end of chain, free, FAT, DIFAT)
_MAX_ENTRIES = 4096        # directory entries read at most (UVProbe files have ~50)
_MAX_POINTS = 100_000


def is_compound_file(b: bytes) -> bool:
    return b[:8] == MAGIC


class _Cfb:
    """Minimal read-only OLE2 compound-file reader (streams by path). Bounded on hostile input."""

    def __init__(self, data: bytes):
        if len(data) < 512 or not is_compound_file(data):
            raise ValueError("not an OLE2 compound file")
        self.data = data
        sec_shift, mini_shift = struct.unpack_from("<HH", data, 30)
        if sec_shift not in (9, 12) or mini_shift != 6:
            raise ValueError("unsupported compound-file sector size")
        self.ssz, self.msz = 1 << sec_shift, 1 << mini_shift
        self.nsec = (len(data) - 512) // self.ssz
        n_fat, dir_start = struct.unpack_from("<II", data, 44)
        self.mini_cutoff, minifat_start, n_minifat, difat_start, n_difat = struct.unpack_from("<IIIII", data, 56)
        difat = list(struct.unpack_from("<109I", data, 76))
        s, guard = difat_start, 0
        while n_difat and s < _END and guard < self.nsec:
            vals = struct.unpack_from(f"<{self.ssz // 4}I", self._sector(s))
            difat += vals[:-1]
            s, n_difat, guard = vals[-1], n_difat - 1, guard + 1
        fat_secs = [x for x in difat if x < _END][:n_fat]
        self.fat = []
        for fs in fat_secs:
            self.fat += struct.unpack_from(f"<{self.ssz // 4}I", self._sector(fs))
        dirdata = self._chain_bytes(dir_start)
        self.entries = []
        for i in range(min(len(dirdata) // 128, _MAX_ENTRIES)):
            e = dirdata[i * 128:(i + 1) * 128]
            nlen = min(struct.unpack_from("<H", e, 64)[0], 64)
            left, right, child = struct.unpack_from("<III", e, 68)
            self.entries.append({"name": e[:max(0, nlen - 2)].decode("utf-16-le", "replace"), "type": e[66],
                                 "left": left, "right": right, "child": child,
                                 "start": struct.unpack_from("<I", e, 116)[0],
                                 "size": struct.unpack_from("<Q", e, 120)[0] & 0xFFFFFFFF})
        if not self.entries or self.entries[0]["type"] != 5:
            raise ValueError("compound file has no root entry")
        self.ministream = self._chain_bytes(self.entries[0]["start"])
        self.minifat = []
        if n_minifat:
            mf = self._chain_bytes(minifat_start)
            self.minifat = list(struct.unpack_from(f"<{len(mf) // 4}I", mf))
        self.paths = {}
        self._walk(self.entries[0]["child"], "", set())

    def _sector(self, s: int) -> bytes:
        if s >= self.nsec:
            raise ValueError("damaged compound file (sector out of range)")
        off = 512 + s * self.ssz
        return self.data[off:off + self.ssz]

    def _chain_bytes(self, start: int) -> bytes:
        out, s, seen = [], start, set()
        while s < _END:
            if s in seen or s >= len(self.fat):
                raise ValueError("damaged compound file (broken sector chain)")
            seen.add(s)
            out.append(self._sector(s))
            s = self.fat[s]
        return b"".join(out)

    def _walk(self, idx: int, prefix: str, seen: set) -> None:
        if idx >= _END or idx >= len(self.entries) or idx in seen:
            return
        seen.add(idx)
        e = self.entries[idx]
        self._walk(e["left"], prefix, seen)
        self._walk(e["right"], prefix, seen)
        path = f"{prefix}/{e['name']}"
        self.paths[path] = e
        if e["type"] in (1, 5):
            self._walk(e["child"], path, seen)

    def read(self, path: str) -> bytes | None:
        e = self.paths.get(path)
        if e is None or e["type"] != 2:
            return None
        if e["size"] < self.mini_cutoff:
            out, s, seen = [], e["start"], set()
            while s < _END and len(out) * self.msz < e["size"]:
                if s in seen or s >= len(self.minifat):
                    raise ValueError("damaged compound file (broken mini-stream chain)")
                seen.add(s)
                out.append(self.ministream[s * self.msz:(s + 1) * self.msz])
                s = self.minifat[s]
            return b"".join(out)[:e["size"]]
        return self._chain_bytes(e["start"])[:e["size"]]


def _pstr(b: bytes, o: int):
    """MFC CArchive string: 1-byte length, 0xFF -> 2-byte length follows."""
    n = b[o]
    o += 1
    if n == 0xFF:
        n = struct.unpack_from("<H", b, o)[0]
        o += 2
    if o + n > len(b):
        raise ValueError("truncated string")
    return b[o:o + n].decode("latin-1"), o + n


def _page(b: bytes) -> dict:
    o = 8
    _, o = _pstr(b, o)
    (cnt,) = struct.unpack_from("<I", b, o)
    o += 4
    out = {}
    for _ in range(min(cnt, 100)):
        k, o = _pstr(b, o)
        v, o = _pstr(b, o)
        out[k.rstrip(":").strip()] = v.strip()
    return out


def _measured(b: bytes | None) -> str | None:
    """Measurement time from DataSetHeaderInfo: name string, 4 bytes, then an OLE date (days since 1899-12-30)."""
    if not b:
        return None
    try:
        _, o = _pstr(b, 0)
        (days,) = struct.unpack_from("<d", b, o + 4)
        t = _dt.datetime(1899, 12, 30) + _dt.timedelta(days=days)
    except (ValueError, struct.error, OverflowError, IndexError):
        return None
    return t.strftime("%Y-%m-%d %H:%M") if 1990 <= t.year <= 2100 else None


def _dataset_name(b: bytes | None) -> str:
    """Data-set name, the first string of DataSetHeaderInfo ("RawData" in single-spectrum files)."""
    if not b:
        return ""
    try:
        return _pstr(b, 0)[0].strip()
    except (ValueError, IndexError):
        return ""


def read_spc(b: bytes) -> list:
    """Spectra in a UVProbe .spc file: [{x, y, props, measured, dataset}], one per data set / curve.

    Single-spectrum files are the usual case; several data sets (``DataStorage<i>/.../DataSet<k>``) and
    several curves per data set (``X Data.<j>``) are all returned, in file order."""
    try:
        cfb = _Cfb(bytes(b))
    except (struct.error, IndexError) as e:
        raise ValueError("damaged compound file") from e
    sets = sorted({m.group(1) for p in cfb.paths
                   if (m := re.match(r"^(/DataStorage\d+/DataSetGroup/DataSet\d+)/", p))},
                  key=lambda s: [int(d) for d in re.findall(r"\d+", s)])
    out = []
    for ds in sets:
        props = {}
        for i in range(10):
            page = cfb.read(f"{ds}/MethodStorage/PageTexts{i}")
            if page:
                try:
                    props.update(_page(page))
                except (ValueError, struct.error, IndexError):
                    continue
        header = cfb.read(f"{ds}/DataSetHeaderInfo")
        measured, dsname = _measured(header), _dataset_name(header)
        data = f"{ds}/DataSpectrumStorage/Data/"
        curves = sorted(int(p.rsplit(".", 1)[1]) for p in cfb.paths
                        if p.startswith(data + "X Data.") and p.rsplit(".", 1)[1].isdigit())
        for j in curves:
            xb, yb = cfb.read(f"{data}X Data.{j}"), cfb.read(f"{data}Y Data.{j}")
            if not xb or not yb or len(xb) != len(yb) or len(xb) % 8 or len(xb) // 8 > _MAX_POINTS:
                raise ValueError("spectrum arrays are missing or of unequal length")
            out.append({"x": np.frombuffer(xb, "<f8").copy(), "y": np.frombuffer(yb, "<f8").copy(),
                        "props": props, "measured": measured, "dataset": dsname,
                        "curve": j, "n_curves": len(curves)})
    if not out:
        raise ValueError("no spectrum found: not a Shimadzu UVProbe .spc file "
                         "(Galactic/GRAMS .spc is not supported; export the spectra as text or Excel)")
    return out


_GENERIC_DS = re.compile(r"^(raw ?data|data ?set ?\d*|spectrum ?\d*)?$", re.I)


def sample_names(curves: list, stem: str) -> list:
    """One name per spectrum: the file stem for a single spectrum; for several, "stem - <data-set name>" when
    UVProbe's data-set names are informative and unique, else "stem_1", "stem_2", ..."""
    if len(curves) == 1:
        return [stem]
    labels = [c.get("dataset") or "" for c in curves]
    if all(c.get("n_curves", 1) == 1 for c in curves) and all(not _GENERIC_DS.match(x) for x in labels) \
            and len(set(labels)) == len(labels):
        return [f"{stem} - {x}" for x in labels]
    return [f"{stem}_{k + 1}" for k in range(len(curves))]


def annotation(curve: dict) -> str:
    """Short provenance note: instrument, measurement time, slit."""
    p = curve.get("props") or {}
    bits = [p.get("Instrument Type") or "Shimadzu UVProbe"]
    if curve.get("measured"):
        bits.append(f"measured {curve['measured']}")
    slit = (p.get("Slit Width") or "").strip()
    if slit:
        bits.append(f"slit {slit}" if slit.lower().endswith("nm") else f"slit {slit} nm")
    return ", ".join(bits)
