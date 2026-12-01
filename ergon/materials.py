"""Bounded attachment readers for the local agent."""
import base64
import csv
import io
import json
import mimetypes
import re
import zipfile
from itertools import islice
from pathlib import Path
from xml.etree import ElementTree

MAX_FILE = 8 * 1024 * 1024
READ_BYTES = 54_000


def attachment_references(inventory, identifiers):
    return [{"path": f"inputs/{key}", "name": inventory[key]} for key in identifiers]


def attachment_list(workspace, offset=0, limit=20, query="", *, preview=None):
    if offset < 0 or limit < 1:
        raise ValueError("Use a non-negative offset and a positive limit.")
    inventory = workspace.input_storage(preview)[0] if preview else workspace.inventory()
    term = query.strip().casefold()
    matching = [key for key in reversed(inventory) if term in inventory[key].casefold()]
    end = offset + min(limit, 60)
    return {"inputs": attachment_references(inventory, matching[offset:end]),
            "next_offset": end if len(matching) > end else None}


def unpack(files):
    if not isinstance(files, list) or len(files) > 12:
        raise ValueError("You can attach up to 12 files at a time.")
    items = {}
    for index, file in enumerate(files, 1):
        name = file["name"]
        if not isinstance(name, str) or not name or len(name) > 200:
            raise ValueError("Invalid file name.")
        data = base64.b64decode(file["base64"], validate=True)
        if not data or len(data) > MAX_FILE:
            raise ValueError(f"{name} is empty or exceeds 8 MiB.")
        items[str(index)] = (Path(name).name, data)
    return items


def workbook_page(data, start_line, line_count, sheet=None):
    import openpyxl

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(info.file_size for info in archive.infolist()) > 64 * MAX_FILE:
                raise ValueError("The uncompressed workbook is too large.")
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except (zipfile.BadZipFile, KeyError, ElementTree.ParseError, openpyxl.utils.exceptions.InvalidFileException) as exc:
        raise ValueError("Could not read this Excel workbook. The original attachment is still available.") from exc
    try:
        sheets = [{"name": item.title, "rows": item.max_row, "columns": item.max_column}
                  for item in book.worksheets]
        if sheet is not None and sheet not in book.sheetnames:
            raise ValueError("Choose a sheet from this workbook: " + ", ".join(book.sheetnames))

        def rows():
            if sheet is not None:
                yield from book[sheet].iter_rows(min_row=start_line, values_only=True)
            else:
                for item in book.worksheets:
                    yield ("Sheet", item.title)
                    yield from item.iter_rows(values_only=True)

        offset = start_line - 1 if sheet is None else 0
        content = io.StringIO()
        row_text = io.StringIO()
        writer = csv.writer(row_text)
        bytes_used = 0
        next_line = None
        for index, row in enumerate(islice(rows(), offset, offset + line_count + 1), start_line):
            if index == start_line + line_count:
                next_line = index
                break
            row_text.seek(0)
            row_text.truncate()
            writer.writerow(row)
            value = row_text.getvalue()
            byte_count = len(json.dumps(value, ensure_ascii=False).encode()) - 2
            if bytes_used + byte_count > READ_BYTES:
                if bytes_used == 0:
                    raise ValueError("This spreadsheet row is too wide. Use shell to read the needed columns.")
                next_line = index
                break
            content.write(value)
            bytes_used += byte_count
        return {"content": content.getvalue(), "next_line": next_line, "sheets": sheets}
    finally:
        book.close()


def text_from_file(name, data):
    suffix = Path(name).suffix.lower()
    if data.startswith(b"%PDF-"):
        import pymupdf
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            return "\n\n".join(f"[Page {page.number + 1}]\n{page.get_text()}"
                               for page in doc)
    if suffix in {".docx", ".pptx"}:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = ["word/document.xml"] if suffix == ".docx" else sorted(
                (n for n in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                key=lambda n: int(re.search(r"(\d+)\.xml$", n)[1]))
            parts = []
            for entry in names:
                if archive.getinfo(entry).file_size > MAX_FILE:
                    raise ValueError("The document content is too large.")
                tree = ElementTree.fromstring(archive.read(entry))
                parts.append("\n".join(node.text or "" for node in tree.iter() if node.tag.endswith("}t")))
            return "\n\n".join(parts)
    if b"\x00" in data[:2000]:
        raise ValueError("The original file is available. Text extraction is unavailable for this format.")
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("The original file is available. Text extraction is unavailable for this format.")


def attachment_rows(name, data, start_line=1, line_count=1, sheet=None):
    if start_line < 1 or not 1 <= line_count <= 100:
        raise ValueError("Choose a starting row of at least 1 and request up to 100 rows.")
    suffix = Path(name).suffix.lower()
    if suffix == ".xlsx":
        if not sheet:
            raise ValueError("Choose a sheet to open rows from an Excel workbook.")
        output = workbook_page(data, start_line, line_count, sheet)
        rows = list(csv.reader(io.StringIO(output["content"])))
        return {"name": name, "sheet": sheet, "start_line": start_line,
                "rows": rows, "next_line": output["next_line"]}
    if suffix not in {".csv", ".tsv"} or sheet is not None:
        raise ValueError("Row previews use CSV, TSV, or a selected Excel sheet.")
    reader = csv.reader(io.StringIO(text_from_file(name, data), newline=""),
                        delimiter="\t" if suffix == ".tsv" else ",")
    requested = islice(reader, start_line - 1, start_line + line_count)
    rows = []
    bytes_used = 0
    for row in requested:
        bytes_used += len(json.dumps(row, ensure_ascii=False).encode())
        if len(rows) == line_count or bytes_used > READ_BYTES:
            if not rows:
                raise ValueError("This source row is too wide. Open the original attachment to see it.")
            return {"name": name, "start_line": start_line, "rows": rows, "next_line": start_line + len(rows)}
        rows.append(row)
    return {"name": name, "start_line": start_line, "rows": rows, "next_line": None}


def vision(name, data, page):
    if data.startswith(b"%PDF-"):
        import pymupdf
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            if not 1 <= page <= len(doc):
                raise ValueError("The PDF page number is out of range.")
            target = doc[page - 1]
            scale = min(2.0, 1600 / max(target.rect.width, target.rect.height))
            data = target.get_pixmap(matrix=pymupdf.Matrix(scale, scale)).tobytes("png")
        return "image/png", data
    mime, _ = mimetypes.guess_type(name)
    if mime not in {"image/png", "image/jpeg", "image/gif", "image/webp"} or page != 1:
        raise ValueError("Image reading supports PNG, JPEG, GIF, WebP, and one PDF page at a time.")
    return mime, data
