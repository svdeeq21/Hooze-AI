"""Read an Excel workbook (.xlsx) into plain rows of text, with the standard library only (no new dependency).

Agencies keep their stock in Excel. Asking them to "save as CSV first" loses half of them at the first step (and Excel's CSV export mangles
₦ signs and leading zeros on some machines). So the portal accepts the .xlsx itself; this turns it into rows, and the import screen does the
rest exactly as for a CSV (column matching, preview, then the same bulk endpoint).

Safety, because this parses a file from the internet:
  * it must be a real zip (an .xlsx is one), at most MAX_UPLOAD bytes;
  * the unzipped size is checked BEFORE anything is extracted (a 1 MB "zip bomb" can claim gigabytes), per part and in total;
  * any part with a DOCTYPE or ENTITY declaration is refused (no XML entity expansion, no external entities: Excel never writes them);
  * at most MAX_SHEETS sheets, MAX_ROWS rows and MAX_COLS columns are read, cells are cut at MAX_CELL characters;
  * formulas are not evaluated: the value Excel saved with the file is used.
Old binary .xls files are refused with a clear message (save as .xlsx or CSV).
"""
from __future__ import annotations
import io
import re
import zipfile
import xml.etree.ElementTree as ET
from typing import Optional

MAX_UPLOAD = 10 * 1024 * 1024
MAX_PART = 40 * 1024 * 1024
MAX_TOTAL = 120 * 1024 * 1024
MAX_SHEETS = 10
MAX_ROWS = 2001                    # a header + the bulk import's 2,000 rows
MAX_COLS = 60
MAX_CELL = 2000
_REF = re.compile(r"^([A-Z]{1,3})(\d+)$")


class XlsxError(ValueError):
    """Safe to show to the person importing."""


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _col_index(ref: str) -> Optional[int]:
    m = _REF.match(ref or "")
    if not m:
        return None
    n = 0
    for ch in m.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _number(v: str) -> str:
    try:
        f = float(v)
    except ValueError:
        return v
    if f.is_integer() and abs(f) < 1e15:
        return str(int(f))
    return f"{f:.10g}"


def _text(el) -> str:
    """All text in <t> nodes below el (rich text runs are several <t>), phonetic hints (<rPh>) left out."""
    out = []
    for node in el.iter():
        name = _local(node.tag)
        if name == "rPh":
            continue
        if name == "t" and node.text:
            out.append(node.text)
    return "".join(out)


class _Book:
    def __init__(self, data: bytes):
        if data[:4] == b"\xd0\xcf\x11\xe0":
            raise XlsxError("That's an old Excel file (.xls). In Excel choose File → Save As → Excel Workbook (.xlsx) or CSV, then import that.")
        if data[:2] != b"PK":
            raise XlsxError("That isn't an Excel workbook (.xlsx). Choose an .xlsx or a .csv file.")
        if len(data) > MAX_UPLOAD:
            raise XlsxError(f"That workbook is larger than {MAX_UPLOAD // (1024 * 1024)} MB. Split it, or remove pictures and other sheets.")
        try:
            self.zf = zipfile.ZipFile(io.BytesIO(data))
            infos = self.zf.infolist()
        except zipfile.BadZipFile:
            raise XlsxError("That workbook looks damaged. Open it in Excel, save it again, and retry.")
        if sum(i.file_size for i in infos) > MAX_TOTAL:
            raise XlsxError("That workbook is too large once opened. Remove pictures and extra sheets, or export the listings sheet as CSV.")
        self.names = {i.filename for i in infos}

    def read(self, name: str) -> Optional[bytes]:
        if name not in self.names:
            return None
        if self.zf.getinfo(name).file_size > MAX_PART:
            raise XlsxError("One sheet in that workbook is too large. Export just the listings sheet as CSV, or split it.")
        try:
            b = self.zf.read(name)
        except (zipfile.BadZipFile, OSError, EOFError, ValueError):       # a lying header, a bad checksum, a truncated part
            raise XlsxError("That workbook looks damaged. Open it in Excel, save it again, and retry.")
        if b"<!DOCTYPE" in b or b"<!ENTITY" in b:
            raise XlsxError("That workbook contains something Excel doesn't write (an XML DOCTYPE). It was not read.")
        return b


def _shared_strings(book: _Book) -> list[str]:
    b = book.read("xl/sharedStrings.xml")
    if not b:
        return []
    out = []
    for _, el in ET.iterparse(io.BytesIO(b), events=("end",)):
        if _local(el.tag) == "si":
            out.append(_text(el)[:MAX_CELL])
            el.clear()
    return out


def _sheets(book: _Book) -> list[tuple[str, str]]:
    """(sheet name, part path) in workbook order."""
    wb, rels = book.read("xl/workbook.xml"), book.read("xl/_rels/workbook.xml.rels")
    if not wb:
        raise XlsxError("That workbook has no sheets Hooze can read.")
    targets = {}
    if rels:
        for el in ET.fromstring(rels):
            if _local(el.tag) == "Relationship":
                t = el.get("Target") or ""
                targets[el.get("Id")] = t.lstrip("/") if t.startswith("/") else "xl/" + t
    out = []
    for el in ET.fromstring(wb).iter():
        if _local(el.tag) == "sheet":
            rid = next((v for k, v in el.attrib.items() if _local(k) == "id"), None)
            path = targets.get(rid)
            if path:
                out.append((el.get("name") or f"Sheet {len(out) + 1}", path))
    return out[:MAX_SHEETS]


def _rows(book: _Book, path: str, shared: list[str]) -> tuple[list[list[str]], bool]:
    b = book.read(path)
    if not b:
        return [], False
    rows: list[list[str]] = []
    truncated = False
    for _, el in ET.iterparse(io.BytesIO(b), events=("end",)):
        if _local(el.tag) != "row":
            continue
        cells: dict[int, str] = {}
        nxt = 0
        for c in el:
            if _local(c.tag) != "c":
                continue
            i = _col_index(c.get("r") or "")
            i = nxt if i is None else i
            nxt = i + 1
            if i >= MAX_COLS:
                continue
            t = c.get("t") or "n"
            v = next((x.text for x in c if _local(x.tag) == "v"), None)
            if t == "s":
                try:
                    val = shared[int(v)] if v is not None else ""
                except (ValueError, IndexError):
                    val = ""
            elif t == "inlineStr":
                val = _text(c)
            elif t == "b":
                val = "TRUE" if v == "1" else "FALSE" if v == "0" else ""
            elif t == "e":
                val = ""                                             # #N/A, #REF!: an error is not a value
            elif t in ("str", "d"):
                val = v or ""
            else:
                val = _number(v) if v not in (None, "") else ""
            cells[i] = val.strip()[:MAX_CELL]
        el.clear()
        if not any(cells.values()):
            continue                                                 # blank lines between blocks
        width = max(cells) + 1
        rows.append([cells.get(j, "") for j in range(width)])
        if len(rows) >= MAX_ROWS:
            truncated = True
            break
    width = max((len(r) for r in rows), default=0)
    return [r + [""] * (width - len(r)) for r in rows], truncated


def read_xlsx(data: bytes) -> list[dict]:
    """[{"name": "Listings", "rows": [["ref", "title", ...], ...], "truncated": False}, ...] for every sheet with anything in it."""
    book = _Book(data)
    try:
        shared = _shared_strings(book)
        out = []
        for name, path in _sheets(book):
            rows, truncated = _rows(book, path, shared)
            if rows:
                out.append({"name": name[:80], "rows": rows, "truncated": truncated})
    except ET.ParseError:
        raise XlsxError("That workbook looks damaged. Open it in Excel, save it again, and retry.")
    if not out:
        raise XlsxError("The workbook's sheets are empty.")
    return out
