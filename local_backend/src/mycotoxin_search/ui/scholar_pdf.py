"""Read-only access to the project's existing, SHA-256 indexed local PDFs."""
from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import stat
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from urllib.parse import quote

from fastapi.responses import Response

from ..models import normalize_doi
from .settings import CATALOG_RELATIVE


MAX_PDF_BYTES = 64 * 1024 * 1024
MAX_CATALOG_BYTES = 1024 * 1024
MAX_CATALOG_ROWS = 1024
_SHA256 = re.compile(r"[0-9a-f]{64}")
_BAD_FILENAME = '<>:"/\\|?*'
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class PdfError(Exception):
    def __init__(self, code: str, message: str, status: int):
        super().__init__(message)
        self.code, self.status = code, status


@dataclass(frozen=True)
class LocalPdf:
    doi: str
    filename: str
    sha256: str
    size: int
    title_key: str
    pmcid: str | None


def _title_key(value: object) -> str:
    if not isinstance(value, str) or len(value) > 3000:
        return ""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return " ".join("".join(c if c.isalnum() else " " for c in normalized).split())


def _pmcid(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(?:PMC)?([0-9]{1,20})", value.strip().upper())
    return "PMC" + match[1] if match else None


def _catalog_filename(value: str) -> bool:
    return (
        4 < len(value) <= 240
        and value == value.strip()
        and value.lower().endswith(".pdf")
        and not PureWindowsPath(value).is_reserved()
        and not any(c in _BAD_FILENAME or unicodedata.category(c).startswith("C") for c in value)
    )


def _plain(stat_result: os.stat_result, *, directory: bool = False) -> bool:
    """Reject junctions and all other reparse points, not just POSIX symlinks."""
    typ = stat.S_ISDIR if directory else stat.S_ISREG
    return typ(stat_result.st_mode) and not getattr(stat_result, "st_file_attributes", 0) & _REPARSE_POINT


class ScholarPdfCatalog:
    def __init__(self, root: Path):
        self._root = root.resolve()
        self._entries: dict[str, LocalPdf] = {}

    def _locate(self, relative: Path) -> tuple[Path, os.stat_result]:
        # Only call with the fixed catalog path or with an approved single basename
        # under its directory. Do not follow links even within that directory.
        location = self._root
        for idx, part in enumerate(relative.parts, start=1):
            location /= part
            info = location.lstat()
            if not _plain(info, directory=idx < len(relative.parts)):
                raise OSError("Not a regular path")
        return location, info

    def initialize(self) -> None:
        """Load one bounded snapshot; absence/invalid data never takes down the library."""
        self._entries = {}
        required = {"doi", "file", "title", "bytes", "sha256"}
        try:
            path, info = self._locate(CATALOG_RELATIVE)
            if info.st_size > MAX_CATALOG_BYTES:
                return
            with path.open("rb") as stream:
                data = stream.read(MAX_CATALOG_BYTES + 1)
            if len(data) > MAX_CATALOG_BYTES:
                return
            rows = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
            fields = rows.fieldnames or []
            if len(fields) != len(set(fields)) or not required.issubset(fields):
                return
            candidates: list[LocalPdf] = []
            dois, names, hashes = Counter(), Counter(), Counter()
            for idx, row in enumerate(rows, start=1):
                if idx > MAX_CATALOG_ROWS:
                    return
                doi = normalize_doi(row.get("doi"))
                filename = row.get("file") or ""
                title = _title_key(row.get("title"))
                digits = row.get("bytes") or ""
                sha256 = (row.get("sha256") or "").lower()
                if doi:
                    dois[doi] += 1
                if filename:
                    names[filename.casefold()] += 1
                if sha256:
                    hashes[sha256] += 1
                if (None in row or not doi or not title or not _catalog_filename(filename)
                        or not _SHA256.fullmatch(sha256) or not re.fullmatch(r"[0-9]{1,9}", digits)):
                    continue
                size = int(digits)
                if not 5 < size <= MAX_PDF_BYTES:
                    continue
                candidates.append(LocalPdf(doi, filename, sha256, size, title, _pmcid(row.get("pmcid"))))
        except (OSError, ValueError, csv.Error):
            return
        # Ambiguous rows fail closed even when one of the competing rows is malformed.
        self._entries = {entry.doi: entry for entry in candidates
                         if dois[entry.doi] == names[entry.filename.casefold()] == hashes[entry.sha256] == 1}

    def dois(self) -> tuple[str, ...]:
        return tuple(self._entries)

    def _file(self, entry: LocalPdf) -> tuple[Path, os.stat_result]:
        if self._entries.get(entry.doi) != entry:
            raise PdfError("local_pdf_missing", "未找到已关联的本地 PDF。", 404)
        try:
            path, info = self._locate(CATALOG_RELATIVE.parent / entry.filename)
        except (OSError, ValueError):
            raise PdfError("local_pdf_missing", "已关联的本地 PDF 不可用，未尝试联网获取。", 404) from None
        if info.st_size != entry.size:
            raise PdfError("local_pdf_changed", "本地 PDF 大小与清单不符，未读取文件。", 409)
        return path, info

    def lookup(self, paper: dict) -> LocalPdf | None:
        doi = paper.get("doi")
        entry = self._entries.get(normalize_doi(doi)) if isinstance(doi, str) else None
        # Do not attach PDFs based on file names, fuzzy titles, or caller-supplied paths.
        if entry is None or _title_key(paper.get("title")) != entry.title_key:
            return None
        pmcid = _pmcid(paper.get("pmcid"))
        if pmcid and entry.pmcid and pmcid != entry.pmcid:
            return None
        try:
            self._file(entry)
        except PdfError:
            return None
        return entry

    def read(self, entry: LocalPdf) -> bytes:
        """Return exactly the checked bytes, not a path which a response would reopen."""
        path, before = self._file(entry)
        try:
            with path.open("rb") as stream:
                opened = os.fstat(stream.fileno())
                if not _plain(opened) or opened.st_size != entry.size:
                    raise PdfError("local_pdf_changed", "本地 PDF 已变化，请核对原文件。", 409)
                data = stream.read(entry.size + 1)
                _, after = self._file(entry)
                if not os.path.samestat(before, after) or (
                    before.st_mtime_ns != after.st_mtime_ns
                ):
                    raise PdfError("local_pdf_changed", "本地 PDF 已变化，请核对原文件。", 409)
        except OSError:
            raise PdfError("local_pdf_unreadable", "无法读取已关联的本地 PDF。", 404) from None
        if len(data) != entry.size or hashlib.sha256(data).hexdigest() != entry.sha256:
            raise PdfError("local_pdf_changed", "本地 PDF 与清单的 SHA-256 不符，未使用文件。", 409)
        if not data.startswith(b"%PDF-"):
            raise PdfError("local_pdf_invalid", "本地文件不是有效的 PDF 文件格式。", 422)
        return data


def _filename_piece(value: object, max_chars: int, fallback: str) -> str:
    if not isinstance(value, str):
        return fallback
    normalized = unicodedata.normalize("NFC", value)
    safe = " ".join("".join(" " if (
        c in _BAD_FILENAME or unicodedata.category(c).startswith("C")
    ) else c for c in normalized).split())
    return safe[:max_chars].strip(" ._") or fallback


def _disposition(paper: dict, *, download: bool) -> str:
    year = str(paper.get("year") or "")
    year = year if re.fullmatch(r"[0-9]{4}", year) else "未标年"
    journal = _filename_piece(paper.get("journal"), 36, "未知期刊")
    title = _filename_piece(paper.get("title"), 78, "论文")
    key = str(paper.get("doi") or paper.get("id") or title)
    suffix = hashlib.sha256(key.encode("utf-8", errors="replace")).hexdigest()[:10]
    filename = f"{year}_{journal}_{title}_{suffix}.pdf"
    ascii_stem = re.sub(r"[^a-zA-Z0-9 ._-]+", "", unicodedata.normalize("NFKD", filename[:-4])).strip(" ._")
    ascii_name = f"{ascii_stem or 'paper-' + suffix}.pdf"
    mode = "attachment" if download else "inline"
    return f'{mode}; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(filename, safe="")}'


def _byte_range(header: str, size: int) -> tuple[int, int] | None:
    # A server may ignore unsupported units and multi-range requests. A single range
    # covers browser PDF viewers without introducing multipart amplification.
    unit, sep, spec = header.strip().partition("=")
    if not sep or unit.lower() != "bytes" or "," in spec:
        return None
    match = re.fullmatch(r"([0-9]{0,19})-([0-9]{0,19})", spec.strip())
    if not match or not (match[1] or match[2]) or size == 0:
        raise ValueError("Invalid range")
    if not match[1]:
        count = int(match[2])
        if not count:
            raise ValueError("Invalid suffix range")
        return max(size - count, 0), size - 1
    start = int(match[1])
    end = min(int(match[2]), size - 1) if match[2] else size - 1
    if start > end:
        raise ValueError("Unsatisfiable range")
    return start, end


def pdf_response(data: bytes, paper: dict, *, download: bool,
                 range_header: str | None = None, head: bool = False) -> Response:
    headers = {
        "Content-Disposition": _disposition(paper, download=download),
        "Accept-Ranges": "bytes", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "SAMEORIGIN", "Content-Security-Policy": "frame-ancestors 'self'",
        "Cross-Origin-Resource-Policy": "same-origin",
    }
    size = len(data)
    if range_header and not head:
        try:
            selected = _byte_range(range_header, size)
        except ValueError:
            headers.pop("Content-Disposition")
            headers["Content-Range"] = f"bytes */{size}"
            return Response(status_code=416, headers=headers)
        if selected:
            start, end = selected
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            return Response(data[start:end + 1], status_code=206, media_type="application/pdf", headers=headers)
    headers["Content-Length"] = str(size)
    return Response(b"" if head else data, media_type="application/pdf", headers=headers)
