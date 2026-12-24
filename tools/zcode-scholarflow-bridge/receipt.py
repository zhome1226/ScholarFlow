"""Validate a staged PDF using ScholarFlow's bounded local text extractor."""
from __future__ import annotations

import hashlib
import re
import unicodedata

from mycotoxin_search.ui.scholar_fulltext import FulltextError, _extract_pages


MAX_BYTES = 25 * 1024 * 1024
_TRAILER = re.compile(rb"startxref[\x00\t\n\f\r ]+([0-9]{1,12})[\x00\t\n\f\r ]+%%EOF[\x00\t\n\f\r ]*\Z")
_XREF = re.compile(rb"(?:xref\b|[0-9]+\s+[0-9]+\s+obj\b)")


def _normalize_compact(value: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def _normalize_words(value: str) -> str:
    clean = unicodedata.normalize("NFKC", value).casefold().replace("\u00ad", "")
    clean = re.sub(r"(?<=\w)[-\u2010]\s*\n\s*(?=\w)", "", clean)
    return " " + " ".join(re.findall(r"[^\W_]+", clean)) + " "


def _doi_in_text(doi: str, text: str) -> bool:
    clean = unicodedata.normalize("NFKC", text).casefold().replace("\u00ad", "")
    pattern = r"(?<![a-z0-9])" + re.escape(doi).replace("/", r"/\s*") + r"(?![a-z0-9/+_-]|[.;:][a-z0-9])"
    return bool(re.search(pattern, clean))


def _title_in_text(title: str, text: str) -> bool:
    expected_compact = _normalize_compact(title)
    if len(expected_compact) < 5:
        return False
    if expected_compact in _normalize_compact(text):
        return True
    expected_words = _normalize_words(title)
    if len(expected_words.strip()) >= 10 and expected_words in _normalize_words(text):
        return True
    return False


def check_pdf(data: bytes, doi: str, title: str) -> dict:
    """Check structure and identity without opening or changing the library."""

    # The extraction worker can repair some damaged PDFs for text indexing. Admission
    # requires a complete final revision and a usable cross-reference pointer as well.
    if not isinstance(data, bytes) or not 5 < len(data) <= MAX_BYTES or not data.startswith(b"%PDF-"):
        return {"status": "invalid_pdf", "reason": "文件格式或大小不符合 PDF 接收要求，未关联。"}
    tail = _TRAILER.search(data[-2048:])
    offset = int(tail[1]) if tail else -1
    if not 0 <= offset < len(data) or not _XREF.match(data, offset):
        return {"status": "invalid_pdf", "reason": "未找到完整、有效的 PDF 结尾和交叉引用位置，未关联。"}
    try:
        pages = _extract_pages(data)
    except FulltextError as exc:
        return {"status": "pending_identity", "reason": exc.code}
    if len(pages) < 2:
        return {"status": "pending_identity", "reason": "possible_preview"}
    if not _doi_in_text(doi, pages[0]) or not _title_in_text(title, pages[0]):
        return {"status": "pending_identity", "reason": "first_page_mismatch"}
    return {"status": "verified", "pages": len(pages), "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest()}
