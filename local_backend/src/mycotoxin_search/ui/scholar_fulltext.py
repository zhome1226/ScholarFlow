"""Local reading and keyword indexing, keyed by the verified PDF's identity."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Lock

from . import _scholar_pdf_extract as worker


class FulltextError(Exception):
    def __init__(self, code: str, message: str, status: int = 422):
        super().__init__(message)
        self.code, self.status = code, status


_ERRORS = {
    "needs_ocr": ("未找到可读的文本层；如果是扫描件，需要先 OCR。原 PDF 仍可预览。", 422),
    "encrypted_pdf": ("PDF 已加密，无法在当前流程提取文本。", 422),
    "invalid_pdf": ("PDF 无法解析；请检查文件是否损坏。", 422),
    "pdf_too_large": ("PDF 超过本地处理大小上限。", 413),
    "pdf_parse_limit": ("PDF 结构、页数或解压文本超出本地处理上限。", 422),
    "pdf_digest_mismatch": ("PDF 内容与已核验的文件指纹不符。未读取或索引正文。", 409),
    "pdf_parse_timeout": ("PDF 提取超时并停止，可稍后手动重试。", 504),
    "pdf_worker_error": ("本地 PDF 提取进程未正常完成，可手动重试。", 500),
    "chunk_failed": ("切块失败，已提取的正文仍可阅读。可手动重试切块。", 500),
    "index_failed": ("关键词索引未写入，已提取的正文仍可阅读。可手动重试索引。", 500),
    "fulltext_store_error": ("本地全文记录暂不可读取，请稍后重试。", 503),
    "fulltext_busy": ("正在处理另一篇本地 PDF，请稍后重试。", 409),
    "fulltext_not_indexed": ("这篇文献尚未建立本地关键词索引。", 409),
    "invalid_keyword": ("请输入不超过 120 字符的有效关键词。", 422),
    "unsafe_fulltext_path": ("本地全文数据库位置不在当前项目内。", 409),
}
_WORKER_ERRORS = {"needs_ocr", "encrypted_pdf", "invalid_pdf", "pdf_too_large", "pdf_parse_limit"}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS fulltext_documents (
    paper_id INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    stage TEXT NOT NULL CHECK(stage IN ('pdf_downloaded','parsed','chunked','indexed')),
    page_count INTEGER NOT NULL DEFAULT 0,
    text_page_count INTEGER NOT NULL DEFAULT 0,
    chunks_count INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    PRIMARY KEY(paper_id, sha256)
);
CREATE TABLE IF NOT EXISTS fulltext_pages (
    paper_id INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    page INTEGER NOT NULL CHECK(page > 0),
    body TEXT NOT NULL,
    PRIMARY KEY(paper_id, sha256, page),
    FOREIGN KEY(paper_id, sha256) REFERENCES fulltext_documents(paper_id, sha256)
);
CREATE TABLE IF NOT EXISTS fulltext_chunks (
    id INTEGER PRIMARY KEY,
    paper_id INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    page INTEGER NOT NULL,
    chunk_index INTEGER NOT NULL CHECK(chunk_index > 0),
    body TEXT NOT NULL,
    UNIQUE(paper_id, sha256, page, chunk_index),
    FOREIGN KEY(paper_id, sha256, page) REFERENCES fulltext_pages(paper_id, sha256, page)
);
CREATE VIRTUAL TABLE IF NOT EXISTS fulltext_keywords USING fts5(
    body, content='fulltext_chunks', content_rowid='id', tokenize='trigram'
);
"""


def _error(code: str) -> FulltextError:
    message, status = _ERRORS[code]
    return FulltextError(code, message, status)


def _extract_pages(data: bytes) -> list[str]:
    # Use the installed venv interpreter. Do not inherit model/API secrets or
    # Python/user-site overrides. The child receives no file names or URLs.
    allowed_env = {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed_env}
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(worker.__file__).resolve())],
            input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=worker.MAX_EXTRACT_SECONDS, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
        )
    except subprocess.TimeoutExpired:
        raise _error("pdf_parse_timeout") from None
    except OSError:
        raise _error("pdf_worker_error") from None
    if result.returncode or len(result.stdout) > worker.MAX_WORKER_RESPONSE:
        raise _error("pdf_worker_error")
    try:
        payload = json.loads(result.stdout)
    except (UnicodeError, ValueError):
        raise _error("pdf_worker_error") from None
    if not isinstance(payload, dict):
        raise _error("pdf_worker_error")
    error = payload.get("error")
    if isinstance(error, str) and error in _WORKER_ERRORS:
        raise _error(error)
    pages = payload.get("pages")
    if (not isinstance(pages, list) or not 1 <= len(pages) <= worker.MAX_PAGES
            or any(not isinstance(page, str) or len(page) > worker.MAX_PAGE_CHARS for page in pages)
            or sum(map(len, pages)) > worker.MAX_TEXT_CHARS):
        raise _error("pdf_worker_error")
    return pages


def _chunks(page_text: str):
    # Keep each chunk strictly within one physical PDF page. Collapsing
    # whitespace makes phrases searchable across PDF line wraps.
    text = " ".join(page_text.split())
    if not text:
        return
    size, overlap = 950, 120
    start = 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            split = text.rfind(" ", end - overlap, end)
            if split > start:
                end = split
        yield text[start:end].strip()
        if end == len(text):
            return
        start = end - overlap


def _public(row: sqlite3.Row | None, running=None) -> dict:
    stage = row["stage"] if row else "pdf_downloaded"
    error_code = row["error_code"] if row else None
    if running:
        error_code = None
    return {
        "status": stage,
        "pipeline_step": running or ("failed" if error_code else "done" if stage == "indexed" else None),
        "pipeline_error": _ERRORS.get(error_code, (None,))[0],
        "fulltext_state": running or error_code or stage,
        "has_text": stage != "pdf_downloaded",
        "chunks_count": row["chunks_count"] if row else 0,
        "page_count": row["page_count"] if row else 0,
        "text_page_count": row["text_page_count"] if row else 0,
    }


class ScholarFulltext:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.path = self.root / "ui_state" / "scholar_fulltext.sqlite3"
        self._process_lock = Lock()
        self._activity_lock = Lock()
        self._activity: tuple[int, str, str] | None = None

    def _validate_paths(self) -> None:
        # SQLite can also open its companion files while connecting. Reject
        # paths that resolve out of the workspace before making directories
        # or opening any file.
        paths = [self.path, *(self.path.with_name(self.path.name + suffix)
                              for suffix in ("-wal", "-shm", "-journal"))]
        try:
            inside = all(path.resolve().is_relative_to(self.root) for path in paths)
        except (OSError, RuntimeError):
            inside = False
        if not inside:
            raise _error("unsafe_fulltext_path")

    @contextmanager
    def _db(self, *, write: bool = False):
        self._validate_paths()
        with closing(sqlite3.connect(self.path, timeout=4)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def initialize(self) -> None:
        self._validate_paths()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            try:
                db.executescript(_SCHEMA)
            except sqlite3.OperationalError as exc:
                if "no such module: fts5" in str(exc).lower():
                    raise RuntimeError("SQLite FTS5 is unavailable. Use a Python build with SQLite FTS5 enabled.") from None
                raise

    @staticmethod
    def _document(db, paper_id: int, sha256: str):
        return db.execute(
            "SELECT * FROM fulltext_documents WHERE paper_id=? AND sha256=?", (paper_id, sha256),
        ).fetchone()

    def summaries(self, hashes: dict[int, str]) -> dict[int, dict]:
        if not hashes:
            return {}
        try:
            rows = {}
            identities = list(hashes.items())
            with self._db() as db:
                for start in range(0, len(identities), 200):
                    subset = identities[start:start + 200]
                    binds = ",".join("(?,?)" for _ in subset)
                    result = db.execute(
                        "SELECT * FROM fulltext_documents WHERE (paper_id,sha256) IN (VALUES " + binds + ")",
                        tuple(value for pair in subset for value in pair),
                    )
                    rows.update((row["paper_id"], row) for row in result)
        except sqlite3.Error:
            raise _error("fulltext_store_error") from None
        with self._activity_lock:
            activity = self._activity
        return {paper_id: _public(rows.get(paper_id), activity[2] if activity and activity[:2] == (paper_id, digest) else None)
                for paper_id, digest in hashes.items()}

    def _step(self, paper_id: int, sha256: str, step: str) -> None:
        with self._activity_lock:
            self._activity = (paper_id, sha256, step)

    def _save_pages(self, paper_id: int, sha256: str, pages: list[str]):
        with self._db(write=True) as db:
            if self._document(db, paper_id, sha256)["stage"] != "pdf_downloaded":
                return
            db.executemany("INSERT INTO fulltext_pages VALUES (?,?,?,?)",
                           ((paper_id, sha256, index, text) for index, text in enumerate(pages, 1)))
            db.execute(
                "UPDATE fulltext_documents SET stage='parsed', page_count=?, text_page_count=?, error_code=NULL "
                "WHERE paper_id=? AND sha256=?",
                (len(pages), sum(bool(page) for page in pages), paper_id, sha256),
            )

    def _save_chunks(self, paper_id: int, sha256: str):
        with self._db(write=True) as db:
            if self._document(db, paper_id, sha256)["stage"] != "parsed":
                return
            pages = db.execute("SELECT page, body FROM fulltext_pages WHERE paper_id=? AND sha256=? ORDER BY page",
                               (paper_id, sha256)).fetchall()
            records = [(paper_id, sha256, row["page"], index, chunk) for row in pages
                       for index, chunk in enumerate(_chunks(row["body"]), 1)]
            if not records:
                raise _error("chunk_failed")
            db.executemany("INSERT INTO fulltext_chunks(paper_id,sha256,page,chunk_index,body) VALUES (?,?,?,?,?)", records)
            db.execute(
                "UPDATE fulltext_documents SET stage='chunked', chunks_count=?, error_code=NULL WHERE paper_id=? AND sha256=?",
                (len(records), paper_id, sha256),
            )

    def _save_index(self, paper_id: int, sha256: str):
        with self._db(write=True) as db:
            if self._document(db, paper_id, sha256)["stage"] != "chunked":
                return
            # The FTS update and the public 'indexed' state commit together.
            db.execute("INSERT INTO fulltext_keywords(rowid,body) SELECT id,body FROM fulltext_chunks WHERE paper_id=? AND sha256=?",
                       (paper_id, sha256))
            db.execute("UPDATE fulltext_documents SET stage='indexed', error_code=NULL WHERE paper_id=? AND sha256=?",
                       (paper_id, sha256))

    def _record_error(self, paper_id: int, sha256: str, stage: str, code: str) -> None:
        try:
            with self._db(write=True) as db:
                db.execute("UPDATE fulltext_documents SET error_code=? WHERE paper_id=? AND sha256=? AND stage=?",
                           (code, paper_id, sha256, stage))
        except sqlite3.Error:
            # If a failing database cannot write the error, preserve the
            # previous committed stage and return a sanitized error anyway.
            pass

    def process(self, paper_id: int, sha256: str, data: bytes) -> dict:
        if len(data) > worker.MAX_PDF_BYTES:
            raise _error("pdf_too_large")
        if not self._process_lock.acquire(blocking=False):
            raise _error("fulltext_busy")
        try:
            if hashlib.sha256(data).hexdigest() != sha256:
                raise _error("pdf_digest_mismatch")
            try:
                with self._db(write=True) as db:
                    db.execute("INSERT OR IGNORE INTO fulltext_documents(paper_id,sha256,stage) VALUES (?,?,'pdf_downloaded')",
                               (paper_id, sha256))
            except sqlite3.Error:
                raise _error("fulltext_store_error") from None

            while True:
                try:
                    with self._db() as db:
                        row = self._document(db, paper_id, sha256)
                except sqlite3.Error:
                    raise _error("fulltext_store_error") from None
                stage = row["stage"]
                if stage == "indexed":
                    return _public(row)
                if stage == "pdf_downloaded" and row["error_code"] in _WORKER_ERRORS:
                    # Same bytes cannot fix a missing layer, encryption, or a
                    # deterministic parse limit. A different verified PDF uses a new key.
                    raise _error(row["error_code"])
                step, fallback = {
                    "pdf_downloaded": ("parsing_pdf", "fulltext_store_error"),
                    "parsed": ("building_chunks", "chunk_failed"),
                    "chunked": ("indexing", "index_failed"),
                }[stage]
                self._step(paper_id, sha256, step)
                try:
                    if stage == "pdf_downloaded":
                        self._save_pages(paper_id, sha256, _extract_pages(data))
                    elif stage == "parsed":
                        self._save_chunks(paper_id, sha256)
                    elif stage == "chunked":
                        self._save_index(paper_id, sha256)
                except FulltextError as exc:
                    self._record_error(paper_id, sha256, stage, exc.code)
                    raise
                except sqlite3.Error:
                    self._record_error(paper_id, sha256, stage, fallback)
                    raise _error(fallback) from None
        finally:
            with self._activity_lock:
                self._activity = None
            self._process_lock.release()

    def text(self, paper_id: int, sha256: str) -> dict | None:
        try:
            with self._db() as db:
                row = self._document(db, paper_id, sha256)
                if row is None or row["stage"] == "pdf_downloaded":
                    return None
                pages = [{"page": page["page"], "text": page["body"]} for page in db.execute(
                    "SELECT page, body FROM fulltext_pages WHERE paper_id=? AND sha256=? ORDER BY page", (paper_id, sha256),
                )]
        except sqlite3.Error:
            raise _error("fulltext_store_error") from None
        return {
            "full_text": "\n\n".join(f"[PDF 第 {p['page']} 页]\n{p['text']}" for p in pages),
            "pages": pages, "total_chunks": row["chunks_count"],
            "empty_pages": [p["page"] for p in pages if not p["text"]],
            "indexed": row["stage"] == "indexed",
        }

    def search(self, paper_id: int, sha256: str, query: str, limit: int = 20) -> list[dict]:
        if (not isinstance(query, str) or len(query) > 120 or "\x00" in query
                or not 1 <= limit <= 20):
            raise _error("invalid_keyword")
        keyword = " ".join(query.split())
        if not keyword or re.search(r"[\x00-\x1f\ud800-\udfff]", keyword):
            raise _error("invalid_keyword")
        try:
            with self._db() as db:
                document = self._document(db, paper_id, sha256)
                if document is None or document["stage"] != "indexed":
                    raise _error("fulltext_not_indexed")
                if len(keyword) < 3:
                    # FTS trigrams need 3 characters; short terms only scan the
                    # selected paper and remain literal (useful for e.g. 酶解).
                    db.create_function("keyword_fold", 1, str.casefold, deterministic=True)
                    rows = db.execute(
                        "SELECT page, chunk_index, body FROM fulltext_chunks WHERE paper_id=? AND sha256=? "
                        "AND instr(keyword_fold(body), ?) > 0 ORDER BY page,chunk_index LIMIT ?",
                        (paper_id, sha256, keyword.casefold(), limit),
                    )
                else:
                    phrase = '"' + keyword.replace('"', '""') + '"'
                    rows = db.execute(
                        "SELECT c.page, c.chunk_index, c.body FROM fulltext_keywords JOIN fulltext_chunks c "
                        "ON c.id=fulltext_keywords.rowid WHERE fulltext_keywords MATCH ? AND c.paper_id=? AND c.sha256=? "
                        "ORDER BY c.page,c.chunk_index LIMIT ?", (phrase, paper_id, sha256, limit),
                    )
                return [{"page": row["page"], "chunk_index": row["chunk_index"], "text": row["body"]} for row in rows]
        except sqlite3.Error:
            raise _error("fulltext_store_error") from None
