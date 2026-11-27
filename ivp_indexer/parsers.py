import csv
import re
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from itertools import zip_longest
from pathlib import Path

import openpyxl
import pymupdf
import xlrd
from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph


@dataclass
class Block:
    text: str
    metadata: dict = field(default_factory=dict)


def safe_office(path, limit):
    if not zipfile.is_zipfile(path):
        raise ValueError("Invalid Office archive")
    with zipfile.ZipFile(path) as z:
        if sum(i.file_size for i in z.infolist()) > limit:
            raise ValueError("Office archive exceeds MAX_UNPACKED_BYTES")
        if any(i.flag_bits & 1 for i in z.infolist()):
            raise ValueError("Encrypted Office archive is unsupported")


def text_encoding(path):
    # Validate UTF-8 incrementally, including bytes beyond the sniffing sample.
    try:
        with path.open(encoding="utf-8-sig") as stream:
            while stream.read(65536):
                pass
        return "utf-8-sig"
    except UnicodeDecodeError:
        return "cp1251"


def value_text(cell, formula=None):
    value = cell.value
    if value is None and formula is not None and formula.data_type == "f":
        return f"[формула без кеша: {formula.value}]"
    if value is None:
        return ""
    if isinstance(value, (int, float)) and re.fullmatch(r"0+", cell.number_format or ""):
        return str(int(value)).zfill(len(cell.number_format))
    return str(value).replace("\x00", "")


def row_text(values, headers):
    return " | ".join(
        f"{headers[i] if i < len(headers) and headers[i] else f'Колонка {i + 1}'}: {v}"
        for i, v in enumerate(values)
        if v != ""
    )


def excel(path):
    # A second read-only iterator exposes formulas when cached results are absent.
    values = openpyxl.load_workbook(path, read_only=True, data_only=True, keep_links=False)
    formulas = None
    try:
        formulas = openpyxl.load_workbook(path, read_only=True, data_only=False, keep_links=False)
        for sheet in values:
            other = formulas[sheet.title]
            sheet.reset_dimensions()
            other.reset_dimensions()
            headers = None
            for row_no, (row, raw) in enumerate(
                zip_longest(sheet.iter_rows(), other.iter_rows(), fillvalue=()), 1
            ):
                cells = [value_text(c, raw[i] if i < len(raw) else None) for i, c in enumerate(row)]
                if not any(cells):
                    continue
                if headers is None:
                    headers = cells
                    yield Block(
                        f"Лист: {sheet.title}\nЗаголовки: {' | '.join(headers)}",
                        {"sheet_name": sheet.title, "row_number": row_no},
                    )
                else:
                    yield Block(
                        f"Лист: {sheet.title}; строка {row_no}\n{row_text(cells, headers)}",
                        {"sheet_name": sheet.title, "row_number": row_no},
                    )
    finally:
        values.close()
        if formulas is not None:
            formulas.close()


def legacy_excel(path):
    book = xlrd.open_workbook(str(path), on_demand=True)
    try:
        for sheet in book.sheets():
            headers = None
            for number in range(sheet.nrows):
                cells = []
                for cell in sheet.row(number):
                    value = cell.value
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        value = xlrd.xldate_as_datetime(value, book.datemode).isoformat()
                    cells.append(str(value) if value != "" else "")
                if not any(cells):
                    continue
                if headers is None:
                    headers = cells
                yield Block(
                    f"Лист: {sheet.name}; строка {number + 1}\n{row_text(cells, headers)}",
                    {"sheet_name": sheet.name, "row_number": number + 1},
                )
            book.unload_sheet(sheet.name)
    finally:
        book.release_resources()


def word(path):
    doc = Document(path)
    for item in doc.iter_inner_content():
        if isinstance(item, Paragraph) and item.text.strip():
            yield Block(item.text)
        elif isinstance(item, Table):
            for row in item.rows:
                text = " | ".join(cell.text for cell in row.cells)
                if text.strip(" |"):
                    yield Block(text)


def parse(path: Path, settings):
    suffix = path.suffix.lower()
    if suffix in {".xlsx", ".docx"}:
        safe_office(path, settings.max_unpacked_bytes)
    if suffix == ".xlsx":
        yield from excel(path)
    elif suffix == ".xls":
        yield from legacy_excel(path)
    elif suffix == ".docx":
        yield from word(path)
    elif suffix == ".doc":
        with tempfile.TemporaryDirectory(dir=path.parent) as folder:
            profile = Path(folder, "profile").as_uri()
            subprocess.run(
                [
                    "libreoffice",
                    f"-env:UserInstallation={profile}",
                    "--headless",
                    "--convert-to",
                    "docx",
                    "--outdir",
                    folder,
                    str(path),
                ],
                check=True,
                timeout=min(120, settings.document_timeout_seconds),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            converted = Path(folder, path.stem + ".docx")
            safe_office(converted, settings.max_unpacked_bytes)
            yield from word(converted)
    elif suffix == ".pdf":
        with pymupdf.open(path) as doc:
            found = False
            for number, page in enumerate(doc, 1):
                text = page.get_text(sort=True)
                if text.strip():
                    found = True
                    yield Block(text, {"page_number": number})
            if not found:
                raise ValueError("PDF contains no text; OCR is disabled")
    elif suffix == ".csv":
        with path.open(encoding=text_encoding(path), newline="") as stream:
            sample = stream.read(16384)
            stream.seek(0)
            try:
                dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
            except csv.Error:
                dialect = csv.excel
            rows = csv.reader(stream, dialect)
            headers = next(rows, [])
            yield Block("Заголовки: " + " | ".join(headers))
            for number, row in enumerate(rows, 2):
                if any(row):
                    yield Block(row_text(row, headers), {"row_number": number})
    elif suffix in {".txt", ".md"}:
        with path.open(encoding=text_encoding(path)) as stream:
            # Bounded reads also handle a text file with a single enormous line.
            while text := stream.read(65536):
                yield Block(text.replace("\x00", ""))
    else:
        raise ValueError("Unsupported extension")
