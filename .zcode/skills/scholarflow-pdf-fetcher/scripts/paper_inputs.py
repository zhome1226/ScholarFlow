"""Read a bounded DOI list without evaluating spreadsheet formulas or following links."""
from __future__ import annotations

import csv
import io
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from publisher_api import normalize_doi


MAX_PAPERS = 200
MAX_BYTES = 8 * 1024 * 1024
TITLE_HEADERS = {"title", "article title", "paper title", "题名", "标题", "题目", "论文题目", "论文标题"}


def _xlsx_rows(data):
    from openpyxl import load_workbook

    try:
        with ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
    except BadZipFile:
        raise ValueError("invalid_xlsx") from None
    if len(members) > 512 or sum(m.file_size for m in members) > 32 * 1024 * 1024:
        raise ValueError("workbook_too_large")
    try:
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
        try:
            sheet = book.worksheets[0]
            sheet.reset_dimensions()  # Do not trust stale worksheet dimensions.
            for n, row in enumerate(sheet.iter_rows(max_col=128), 1):
                # Keep formulas distinguishable from both cached values and blank cells.
                yield n, [None if cell.data_type in ("f", "e") else
                          str(cell.value).strip() if cell.value is not None else "" for cell in row]
        finally:
            book.close()
    except Exception:
        raise ValueError("invalid_xlsx") from None


def _rows(path: Path):
    suffix = path.suffix.casefold()
    if suffix not in {".xlsx", ".csv", ".tsv", ".txt"}:
        raise ValueError("unsupported_input_format")
    if not path.is_file():
        raise ValueError("input_file_not_found")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("input_exceeds_8_MiB")
    if suffix == ".xlsx":
        yield from _xlsx_rows(data)
        return
    try:
        text = io.StringIO(data.decode("utf-8-sig"), newline="")
        reader = csv.reader(text, delimiter="," if suffix == ".csv" else "\t", strict=True)
        start = 1
        for row in reader:
            yield start, [value.strip() for value in row]
            start = reader.line_num + 1
    except (UnicodeError, csv.Error):
        raise ValueError("invalid_utf8_or_delimited_file") from None


def read_papers(*, doi: str | None = None, title: str = "", file: Path | None = None) -> list[dict]:
    """Return one record per nonblank input row; validate the whole list before any download."""
    if (doi is None) == (file is None) or (file is not None and title):
        raise ValueError("provide_one_doi_or_file")
    rows = _rows(Path(file)) if file is not None else [(1, [doi, title])]
    papers, seen = [], {}
    doi_col, title_col = 0, 1
    first = file is not None
    for n, cells in rows:
        if n > 10_000:
            raise ValueError("input_exceeds_10000_rows")
        if file is not None and all(cell == "" for cell in cells):
            continue
        if first:
            first = False
            headers = [(cell or "").casefold() for cell in cells]
            if "doi" in headers:
                if headers.count("doi") != 1:
                    raise ValueError("ambiguous_doi_header")
                doi_col = headers.index("doi")
                title_col = next((i for i, key in enumerate(headers) if key in TITLE_HEADERS), None)
                continue
        if len(papers) >= MAX_PAPERS:
            raise ValueError("input_exceeds_200_papers")
        raw = cells[doi_col] if doi_col < len(cells) else ""
        label = cells[title_col] if title_col is not None and title_col < len(cells) else ""
        item = dict(row=n, doi="", title="", status="invalid", reason="")
        papers.append(item)
        if raw is None or label is None or raw.startswith("=") or label.startswith("="):
            item["reason"] = "formula_or_cell_error"
            continue
        try:
            key = normalize_doi(raw)
        except ValueError:
            item["reason"] = "invalid_doi" if raw else "missing_doi"
            continue
        item["doi"] = key
        label = " ".join(label.split())
        if label and (not 5 <= len(label) <= 500 or any(ord(c) < 32 for c in label)):
            item["reason"] = "invalid_title"
        elif key in seen:
            item.update(status="duplicate", reason=f"duplicate_of_row_{seen[key]}")
        else:
            seen[key] = n
            item.update(status="ready", title=label)
    if not papers:
        raise ValueError("no_input_rows")
    return papers
