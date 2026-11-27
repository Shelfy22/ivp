import zipfile
from datetime import datetime, timezone

import openpyxl
import pymupdf
import pytest
from docx import Document

from ivp_indexer.chunking import chunks
from ivp_indexer.parsers import Block, parse
from ivp_indexer.sftp import RemoteFile, exclusion
from ivp_indexer.sync import decision


def test_filter_144_files_106_supported(settings):
    names = [
        f"{ext}{i}.{ext}"
        for ext, count in [
            ("xlsx", 40),
            ("docx", 32),
            ("pdf", 32),
            ("csv", 2),
            ("png", 18),
            ("mp4", 17),
            ("webm", 1),
            ("zip", 2),
        ]
        for i in range(count)
    ]
    files = [RemoteFile(n, "/" + n, 1, datetime.now(timezone.utc)) for n in names]
    assert len(files) == 144
    assert sum(exclusion(f, settings, {"active": True}) is None for f in files) == 106
    assert exclusion(files[0], settings, None) == "allowlist"
    assert exclusion(RemoteFile("~$file.XLSX", "/a", 1, files[0].modified), settings, {}) == "extension"
    assert (
        exclusion(RemoteFile("link.pdf", "/a", 1, files[0].modified, False), settings, {})
        == "not_regular_file"
    )


def test_new_updated_unchanged(settings):
    file = RemoteFile("a.pdf", "/a.pdf", 123, datetime.now(timezone.utc))
    assert decision(file, None, "meta")[0] == "NEW"
    state = {
        "indexed_at": file.modified,
        "status": "UNCHANGED",
        "sftp_modified": file.modified,
        "sftp_size": 123,
        "metadata_sha256": "meta",
    }
    assert decision(file, state, "meta")[0] == "UNCHANGED"
    assert decision(file, state, "changed")[1] == "source_metadata"
    assert decision(file, {**state, "sftp_size": 124}, "meta")[0] == "UPDATED"
    assert decision(file, {**state, "status": "ERROR"}, "meta")[1] == "retry_error"


def test_large_excel_all_sheets_and_leading_zeroes(tmp_path, settings):
    path = tmp_path / "large.xlsx"
    wb = openpyxl.Workbook(write_only=True)
    sheet = wb.create_sheet("Товары")
    sheet.append(["Код", "Описание"])
    for i in range(100_001):
        sheet.append([f"{i:08}", "Товар " + str(i)])
    other = wb.create_sheet("Справочник")
    other.append(["Код", "Значение"])
    other.append(["00009", "Последняя строка"])
    wb.save(path)
    count, last, sheets = 0, "", set()
    for block in parse(path, settings):
        count += 1
        last = block.text
        sheets.add(block.metadata["sheet_name"])
    assert count == 100_004
    assert "00009" in last and "Последняя строка" in last
    assert sheets == {"Товары", "Справочник"}


def test_inflated_excel_dimensions_and_formula(tmp_path, settings):
    path = tmp_path / "inflated.xlsx"
    wb = openpyxl.Workbook()
    wb.active.append(["Код", "Формула"])
    wb.active.append([9, "=1+1"])
    wb.active["A2"].number_format = "00000"
    wb.save(path)
    with zipfile.ZipFile(path) as z:
        contents = {name: z.read(name) for name in z.namelist()}
    name = "xl/worksheets/sheet1.xml"
    contents[name] = contents[name].replace(b'ref="A1:B2"', b'ref="A1:XFD1048576"')
    with zipfile.ZipFile(path, "w") as z:
        for name, value in contents.items():
            z.writestr(name, value)
    blocks = list(parse(path, settings))
    assert len(blocks) == 2 and "00009" in blocks[1].text and "без кеша" in blocks[1].text


def test_docx_order_and_tables(tmp_path, settings):
    path = tmp_path / "word.docx"
    doc = Document()
    doc.add_heading("Начало", 1)
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "Таблица"
    doc.add_paragraph("Конец")
    doc.save(path)
    assert [b.text for b in parse(path, settings)] == ["Начало", "Таблица", "Конец"]


def test_pdf_page_numbers_and_empty_scan(tmp_path, settings):
    path = tmp_path / "pages.pdf"
    with pymupdf.open() as doc:
        for number in range(3):
            doc.new_page().insert_text((40, 40), f"Page {number + 1}")
        doc.save(path)
    assert [b.metadata["page_number"] for b in parse(path, settings)] == [1, 2, 3]
    empty = tmp_path / "scan.pdf"
    with pymupdf.open() as doc:
        doc.new_page()
        doc.save(empty)
    with pytest.raises(ValueError, match="no text"):
        list(parse(empty, settings))


def test_csv_windows_1251(tmp_path, settings):
    path = tmp_path / "data.csv"
    path.write_bytes("Код;Описание\n00001;Привет мир\n".encode("cp1251"))
    assert "Код: 00001 | Описание: Привет мир" in list(parse(path, settings))[-1].text


def test_chunk_boundary_overlap_no_text_loss():
    text = "".join(f"word{i} " for i in range(12000))
    result = list(chunks((Block(text[i : i + 77]) for i in range(0, len(text), 77)), 900, 120))
    assert all(len(c.text) <= 900 for c in result)
    # Block boundaries add newlines, but every original non-whitespace character survives.
    joined = result[0].text + "".join(c.text[120:] for c in result[1:])
    assert "".join(joined.split()) == "".join(text.split())


def test_zip_safety(tmp_path, settings):
    path = tmp_path / "bad.xlsx"
    wb = openpyxl.Workbook()
    wb.save(path)
    settings = settings.model_copy(update={"max_unpacked_bytes": 10})
    with pytest.raises(ValueError, match="MAX_UNPACKED"):
        list(parse(path, settings))
