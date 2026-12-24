"""Validate a staged article PDF using a bounded, isolated pypdf worker."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unicodedata

import pdf_worker as worker


MAX_BYTES = worker.MAX_PDF_BYTES
_TRAILER = re.compile(rb"startxref[\x00\t\n\f\r ]+([0-9]{1,12})[\x00\t\n\f\r ]+%%EOF[\x00\t\n\f\r ]*\Z")
_XREF = re.compile(rb"(?:xref\b|[0-9]+\s+[0-9]+\s+obj\b)")
_WORKER_ERRORS = {"needs_ocr", "encrypted_pdf", "invalid_pdf", "pdf_too_large", "pdf_parse_limit"}


def _extract_identity(data: bytes) -> dict:
    """Pass no credentials, file names or URLs to the parser."""
    allowed_env = {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed_env}
    failed = {"error": "pdf_worker_error"}
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(worker.__file__).resolve())],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=worker.MAX_EXTRACT_SECONDS, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
        )
        if result.returncode or len(result.stdout) > worker.MAX_WORKER_RESPONSE:
            return failed
        payload = json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        return {"error": "pdf_parse_timeout"}
    except (OSError, ValueError, RecursionError):
        return failed
    if not isinstance(payload, dict):
        return failed
    if "error" in payload:
        code = payload["error"]
        return {"error": code} if isinstance(code, str) and code in _WORKER_ERRORS else failed
    pages, first = payload.get("pages"), payload.get("first_page")
    if (type(pages) is not int or not 1 <= pages <= worker.MAX_PAGES
            or not isinstance(first, str) or len(first) > worker.MAX_PAGE_CHARS):
        return failed
    return {"pages": pages, "first_page": first}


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
    """Require a complete PDF, two or more pages and a first-page DOI and title match."""

    # pypdf can repair damaged files, so check the final revision before parsing.
    if not isinstance(data, bytes) or not 5 < len(data) <= MAX_BYTES or not data.startswith(b"%PDF-"):
        return {"status": "invalid_pdf", "reason": "文件格式或大小不符合 PDF 接收要求，未关联。"}
    tail = _TRAILER.search(data[-2048:])
    offset = int(tail[1]) if tail else -1
    if not 0 <= offset < len(data) or not _XREF.match(data, offset):
        return {"status": "invalid_pdf", "reason": "未找到完整、有效的 PDF 结尾和交叉引用位置，未关联。"}
    if not isinstance(doi, str) or not doi.strip() or not isinstance(title, str) or not title.strip():
        return {"status": "pending_identity", "reason": "missing_identity"}
    proof = _extract_identity(data)
    if "error" in proof:
        return {"status": "pending_identity", "reason": proof["error"]}
    if proof["pages"] < 2:
        return {"status": "pending_identity", "reason": "possible_preview"}
    first = proof["first_page"]
    if not _doi_in_text(doi.strip().casefold(), first) or not _title_in_text(title, first):
        return {"status": "pending_identity", "reason": "first_page_mismatch"}
    return {"status": "verified", "pages": proof["pages"], "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest()}
