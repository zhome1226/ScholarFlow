"""Local metadata-only compatibility store for the original ScholarFlow UI.

The numeric UI identity is independent of the immutable discovery run IDs.  This
module does not acquire PDFs, parse text, contact a model, or follow supplied URLs.
"""
from __future__ import annotations

from contextlib import closing
import csv
from datetime import datetime, timezone
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re
import sqlite3
import threading
from urllib.parse import urlsplit

from ..export import csv_safe, one_line
from ..models import normalize_doi
from .settings import SEED_RELATIVE


SEED_LABEL = "local_seed"
MAX_BATCH = 100
EVIDENCE_NOTE = "Title/abstract metadata only; no PDF, full-text or reaction evidence confirmation."


class LibraryError(Exception):
    def __init__(self, code: str, message: str, status: int = 422):
        super().__init__(message)
        self.code, self.status = code, status


def _text(value: object, maximum: int, *, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str) or len(value) > maximum or "\x00" in value:
        raise LibraryError("invalid_metadata", "文献元数据格式或长度无效。")
    value = value.strip()
    if required and not value:
        raise LibraryError("invalid_metadata", "文献题名不能为空。")
    return value


def _strings(value: object, *, maximum: int = 200, item_length: int = 500) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > maximum:
        raise LibraryError("invalid_metadata", "文献列表字段格式或长度无效。")
    return list(dict.fromkeys(_text(item, item_length) for item in value if item is not None))


def _url(value: object) -> str | None:
    text = _text(value, 4000)
    if not text:
        return None
    try:
        parts = urlsplit(text)
        if parts.scheme not in {"http", "https"} or not parts.netloc or parts.username or parts.password:
            raise ValueError
    except ValueError:
        raise LibraryError("invalid_metadata", "仅接受不含认证信息的HTTP文献链接。") from None
    return text


def _normalize(raw: dict, *, source_run: str = "") -> dict:
    if not isinstance(raw, dict):
        raise LibraryError("invalid_metadata", "文献元数据必须是对象。")
    if not source_run and isinstance(raw.get("run_id"), str) and re.fullmatch(r"ui-search-[a-f0-9]{32}", raw["run_id"]):
        # Provenance is a generated run label, never a caller-supplied file path.
        source_run = raw["run_id"]
    title = _text(raw.get("title_display") or raw.get("title"), 3000, required=True)
    doi_input = _text(raw.get("doi"), 1000)
    doi = normalize_doi(doi_input)
    if doi_input and not doi:
        raise LibraryError("invalid_identifier", "DOI格式无效。")
    pmid = _text(raw.get("pmid"), 20) or None
    pmcid = _text(raw.get("pmcid"), 24).upper() or None
    if pmid and not re.fullmatch(r"[0-9]{1,20}", pmid):
        raise LibraryError("invalid_identifier", "PMID格式无效。")
    if pmcid:
        if not re.fullmatch(r"(?:PMC)?[0-9]{1,20}", pmcid):
            raise LibraryError("invalid_identifier", "PMCID格式无效。")
        pmcid = pmcid if pmcid.startswith("PMC") else "PMC" + pmcid
    year_raw = raw.get("year")
    if year_raw in (None, ""):
        year = None
    elif type(year_raw) is int or isinstance(year_raw, str) and re.fullmatch(r"[0-9]{4}", year_raw):
        year = int(year_raw)
        if not 1000 <= year <= 9999:
            raise LibraryError("invalid_metadata", "文献年份格式无效。")
    else:
        raise LibraryError("invalid_metadata", "文献年份格式无效。")
    authors_raw = raw.get("authors")
    if authors_raw is None and raw.get("authors_json"):
        try:
            authors_raw = json.loads(_text(raw.get("authors_json"), 100_000))
        except (ValueError, TypeError):
            raise LibraryError("invalid_metadata", "作者字段格式无效。") from None
    authors = _strings(authors_raw)
    origins_raw = raw.get("origins", [])
    if not isinstance(origins_raw, list) or len(origins_raw) > 100:
        raise LibraryError("invalid_metadata", "来源字段格式或长度无效。")
    origins = []
    for origin in origins_raw:
        if not isinstance(origin, dict):
            raise LibraryError("invalid_metadata", "来源字段格式无效。")
        # raw_ref and arbitrary local paths are deliberately not exposed to the UI.
        public = {key: _text(origin.get(key), 500) for key in ("source", "native_id", "query_id")}
        if public not in origins:
            origins.append(public)
    sources = list(dict.fromkeys(o["source"] for o in origins if o["source"]))
    source = _text(raw.get("source"), 500) or ";".join(sources)
    screening_raw = raw.get("screening") or {}
    if not isinstance(screening_raw, dict):
        raise LibraryError("invalid_metadata", "初筛字段格式无效。")
    decision = screening_raw.get("decision", raw.get("decision", "defer"))
    if decision not in {"include", "exclude", "defer"}:
        raise LibraryError("invalid_metadata", "初筛状态无效。")
    screening = {
        "decision": decision,
        "reason_code": _text(screening_raw.get("reason_code", raw.get("reason_code", "not_screened")), 100),
        "rationale": _text(screening_raw.get("rationale", raw.get("rationale", "尚未完成题名/摘要初筛。")), 3000),
        "evidence_quote": _text(screening_raw.get("evidence_quote", raw.get("evidence_quote", "")), 3000),
        "basis": "title_abstract" if screening_raw.get("basis", raw.get("basis")) == "title_abstract" else "local_guard",
    }
    abstract = _text(raw.get("abstract"), 100_000)
    quote = screening["evidence_quote"]
    original_title = _text(raw.get("title"), 3000)
    if (screening["decision"] != "defer" and not quote) or (quote and not any(quote in text for text in (title, original_title, abstract))):
        screening = {"decision": "defer", "reason_code": "ungrounded_quote",
                     "rationale": "导入的初筛引文未逐字匹配题名或摘要，保留待人工复核。",
                     "evidence_quote": "", "basis": "local_guard"}
    # A caller cannot turn imported metadata into downloaded/parsed/indexed evidence.
    return {
        "title": title, "abstract": abstract,
        "doi": doi, "doi_url": f"https://doi.org/{doi}" if doi else None,
        "pmid": pmid, "pmcid": pmcid, "year": year,
        "journal": _text(raw.get("journal"), 1000) or None,
        "authors": authors, "authors_json": json.dumps(authors, ensure_ascii=False),
        "source": source or None, "url": _url(raw.get("url")), "pdf_url": _url(raw.get("pdf_url")),
        "license": _text(raw.get("license"), 1000) or None,
        "is_open_access": 1 if raw.get("is_open_access") in (1, True) else 0,
        "status": "metadata_only", "domain_score": 0.0, "score_available": False,
        "local_pdf_path": None, "local_text_path": None, "pipeline_step": None, "pipeline_error": None,
        "origins": origins, "tags": _strings(raw.get("tags") or raw.get("toxin_families"), maximum=100),
        "conflicts": _strings(raw.get("conflicts"), maximum=100, item_length=2000),
        "screening": screening, "screening_basis": "title_abstract_only",
        "reaction_evidence_confirmed": False, "fulltext_acquired": False,
        "source_run": source_run, "source_runs": [source_run] if source_run else [], "evidence_note": EVIDENCE_NOTE,
    }


def _identifiers(paper: dict) -> list[tuple[str, str]]:
    keys = [(key, paper[key]) for key in ("doi", "pmid", "pmcid") if paper.get(key)]
    keys += [("native:" + origin["source"], origin["native_id"])
             for origin in paper["origins"] if origin["source"] and origin["native_id"]]
    return list(dict.fromkeys(keys))


class ScholarLibrary:
    def __init__(self, root: Path, *, seed_path: Path | None = None):
        self.root = Path(root).resolve()
        self.path = self.root / "ui_state" / "scholar_library.sqlite3"
        self.seed_path = Path(seed_path) if seed_path is not None else self.root / SEED_RELATIVE
        self._initialized = False
        self._lock = threading.RLock()

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def initialize(self) -> None:
        with self._lock:
            if self._initialized:
                return
            if not self.path.resolve().is_relative_to(self.root):
                raise LibraryError("unsafe_path", "文库位置不在当前项目内。", 409)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(self._connect()) as db:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS library_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS library_papers (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL,
                        created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS library_identifiers (
                        kind TEXT NOT NULL, value TEXT NOT NULL, paper_id INTEGER NOT NULL,
                        PRIMARY KEY(kind,value), FOREIGN KEY(paper_id) REFERENCES library_papers(id));
                """)
                db.execute("BEGIN IMMEDIATE")
                try:
                    initialized = db.execute("SELECT value FROM library_meta WHERE key='local_seed'").fetchone()
                    if not initialized:
                        marker = "empty"
                        if self.seed_path.is_file():
                            if not self.seed_path.resolve().is_relative_to(self.root):
                                raise LibraryError("invalid_seed", "本地种子清单必须在当前项目内。", 409)
                            with self.seed_path.open("rb") as stream:
                                content = stream.read(16_000_001)
                            if len(content) > 16_000_000:
                                raise LibraryError("invalid_seed", "本地种子清单超过大小上限。", 409)
                            try:
                                records = [json.loads(line) for line in content.decode("utf-8-sig").splitlines() if line.strip()]
                            except (UnicodeError, ValueError):
                                raise LibraryError("invalid_seed", "本地种子清单编码或 JSON 格式无效。", 409) from None
                            if len(records) > 1000:
                                raise LibraryError("invalid_seed", "本地种子清单超过文库初始化上限。", 409)
                            for raw in records:
                                self._upsert(db, _normalize(raw, source_run=SEED_LABEL))
                            marker = sha256(content).hexdigest()
                        db.execute("INSERT INTO library_meta VALUES('local_seed',?)", (marker,))
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
            self._initialized = True

    @staticmethod
    def _read(row) -> dict:
        paper = json.loads(row["payload"])
        paper.setdefault("source_runs", [paper["source_run"]] if paper.get("source_run") else [])
        return paper | {"id": row["id"], "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def _find(self, db, paper: dict) -> int | None:
        ids = set()
        for kind, value in _identifiers(paper):
            match = db.execute("SELECT paper_id FROM library_identifiers WHERE kind=? AND value=?", (kind, value)).fetchone()
            if match:
                ids.add(match[0])
        if len(ids) > 1:
            raise LibraryError("identifier_conflict", "文献标识指向不同已入库记录，需人工核对，未自动合并。", 409)
        if not ids:
            return None
        paper_id = next(iter(ids))
        existing = json.loads(db.execute("SELECT payload FROM library_papers WHERE id=?", (paper_id,)).fetchone()[0])
        if any(existing.get(key) and paper.get(key) and existing[key] != paper[key] for key in ("doi", "pmid", "pmcid")):
            raise LibraryError("identifier_conflict", "文献标识互相冲突，需人工核对，未自动合并。", 409)
        return paper_id

    def _upsert(self, db, paper: dict) -> tuple[int, bool]:
        paper_id = self._find(db, paper)
        now = datetime.now(timezone.utc).isoformat()
        created = paper_id is None
        if created:
            cursor = db.execute("INSERT INTO library_papers(payload,created_at,updated_at) VALUES(?,?,?)",
                                (json.dumps(paper, ensure_ascii=False), now, now))
            paper_id = cursor.lastrowid
        else:
            existing = json.loads(db.execute("SELECT payload FROM library_papers WHERE id=?", (paper_id,)).fetchone()[0])
            previous = json.dumps(existing, ensure_ascii=False, sort_keys=True)
            existing.setdefault("source_runs", [existing["source_run"]] if existing.get("source_run") else [])
            for key in ("doi", "doi_url", "pmid", "pmcid", "abstract", "journal", "year", "source", "url", "pdf_url", "license", "source_run"):
                if not existing.get(key) and paper.get(key):
                    existing[key] = paper[key]
            for key in ("origins", "tags", "conflicts", "authors", "source_runs"):
                for value in paper[key]:
                    if value not in existing[key]:
                        existing[key].append(value)
            existing["authors_json"] = json.dumps(existing["authors"], ensure_ascii=False)
            if existing["screening"]["reason_code"] == "not_screened" and paper["screening"]["reason_code"] != "not_screened":
                existing["screening"] = paper["screening"]
            for key in ("title", "year", "journal"):
                if existing.get(key) and paper.get(key) and str(existing[key]).casefold() != str(paper[key]).casefold():
                    marker = "metadata_discrepancy:" + key
                    if marker not in existing["conflicts"]:
                        existing["conflicts"].append(marker)
            if json.dumps(existing, ensure_ascii=False, sort_keys=True) != previous:
                db.execute("UPDATE library_papers SET payload=?,updated_at=? WHERE id=?", (json.dumps(existing, ensure_ascii=False), now, paper_id))
        for kind, value in _identifiers(paper):
            db.execute("INSERT OR IGNORE INTO library_identifiers(kind,value,paper_id) VALUES(?,?,?)", (kind, value, paper_id))
        return paper_id, created

    def list(self, limit: int = 50, offset: int = 0) -> dict:
        if type(limit) is not int or type(offset) is not int or not 1 <= limit <= 100 or not 0 <= offset <= 1_000_000:
            raise LibraryError("invalid_pagination", "分页范围无效。")
        self.initialize()
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            total = db.execute("SELECT COUNT(*) FROM library_papers").fetchone()[0]
            papers = [self._read(row) for row in db.execute("SELECT * FROM library_papers ORDER BY id LIMIT ? OFFSET ?", (limit, offset))]
        return {"papers": papers, "total": total, "limit": limit, "offset": offset}

    def get(self, paper_id: int) -> dict | None:
        if type(paper_id) is not int or paper_id < 1:
            raise LibraryError("invalid_id", "文库编号无效。")
        self.initialize()
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM library_papers WHERE id=?", (paper_id,)).fetchone()
        return self._read(row) if row else None

    def get_many(self, paper_ids: list[int]) -> list[dict]:
        """Look up a bounded result page without changing its metadata."""
        if not paper_ids:
            return []
        if len(paper_ids) > MAX_BATCH or any(type(i) is not int or i < 1 for i in paper_ids):
            raise LibraryError("invalid_batch", "文库编号范围无效。")
        self.initialize()
        slots = ",".join("?" for _ in paper_ids)
        with closing(self._connect()) as db:
            return [self._read(row) for row in db.execute(
                f"SELECT * FROM library_papers WHERE id IN ({slots})", paper_ids)]

    def by_dois(self, dois: tuple[str, ...]) -> list[dict]:
        """Efficiently inspect only DOI candidates from the local PDF catalog."""
        if not dois:
            return []
        self.initialize()
        papers = []
        with closing(self._connect()) as db:
            for start in range(0, len(dois), 500):
                batch = dois[start:start + 500]
                slots = ",".join("?" for _ in batch)
                rows = db.execute(f"""SELECT p.* FROM library_papers p
                    JOIN library_identifiers i ON i.paper_id=p.id
                    WHERE i.kind='doi' AND i.value IN ({slots})""", batch)
                papers.extend(self._read(row) for row in rows)
        return papers

    def stats(self) -> dict:
        self.initialize()
        with closing(self._connect()) as db:
            total = db.execute("SELECT COUNT(*) FROM library_papers").fetchone()[0]
        return {"papers_total": total, "chunks_total": 0, "paper_status": [{"status": "metadata_only", "count": total}] if total else []}

    def import_paper(self, raw: dict) -> dict:
        paper = _normalize(raw)
        self.initialize()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                paper_id, created = self._upsert(db, paper)
                saved = json.loads(db.execute("SELECT payload FROM library_papers WHERE id=?", (paper_id,)).fetchone()[0])
                db.commit()
            except Exception:
                db.rollback()
                raise
        return {"paper_id": paper_id, "title": saved["title"], "doi": saved["doi"], "status": "metadata_only",
                "message": "元数据已入库；未启动下载或全文处理。" if created else "文献已在库中，已保留原记录并补充缺失元数据。"}

    def import_batch(self, papers: list[dict]) -> dict:
        if not isinstance(papers, list) or not 1 <= len(papers) <= MAX_BATCH:
            raise LibraryError("invalid_batch", "批量入库每次限1至100篇。")
        results = []
        for raw in papers:
            try:
                result = self.import_paper(raw)
                results.append({"success": True, "paper_id": result["paper_id"], "title": result["title"]})
            except LibraryError as exc:
                results.append({"success": False, "error": str(exc), "error_type": exc.code})
        success = sum(item["success"] for item in results)
        return {"total": len(papers), "success_count": success, "failed_count": len(papers) - success, "results": results}

    def match_hits(self, hits: list[dict]) -> list[dict]:
        if not isinstance(hits, list) or len(hits) > 100:
            raise LibraryError("invalid_batch", "检索结果数量超过兼容接口上限。")
        self.initialize()
        matched = []
        with closing(self._connect()) as db:
            for hit in hits:
                public = dict(hit) | {"in_library": False, "paper_id": None, "library_status": None}
                try:
                    paper_id = self._find(db, _normalize(hit))
                    if paper_id:
                        public.update(in_library=True, paper_id=paper_id, library_status="metadata_only")
                except LibraryError as exc:
                    public["library_match_note"] = str(exc)
                    public["library_conflict"] = exc.code == "identifier_conflict"
                matched.append(public)
        return matched

    def export(self, format: str) -> tuple[bytes, str]:
        if format not in {"csv", "ris", "jsonl"}:
            raise LibraryError("unsupported_format", "仅支持CSV、RIS或JSONL元数据清单。", 404)
        self.initialize()
        with closing(self._connect()) as db:
            papers = [self._read(row) for row in db.execute("SELECT * FROM library_papers ORDER BY id")]
        if format == "jsonl":
            return "".join(json.dumps(paper, ensure_ascii=False) + "\n" for paper in papers).encode(), "application/x-ndjson"
        output = StringIO(newline="")
        if format == "csv":
            fields = ["id", "title", "abstract", "journal", "year", "doi", "doi_url", "pmid", "pmcid", "authors", "source", "status", "source_run", "source_runs", "origins_json", "conflicts", "decision", "reason_code", "rationale", "evidence_quote", "evidence_note"]
            writer = csv.DictWriter(output, fieldnames=fields)
            writer.writeheader()
            for paper in papers:
                row = paper | paper["screening"] | {"authors": "; ".join(paper["authors"]),
                    "source_runs": "; ".join(paper["source_runs"]),
                    "origins_json": json.dumps(paper["origins"], ensure_ascii=False), "conflicts": "; ".join(paper["conflicts"])}
                writer.writerow({field: csv_safe(row.get(field)) for field in fields})
            return output.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8"
        for paper in papers:
            fields = [("TY", "JOUR"), ("ID", str(paper["id"])), ("TI", paper["title"]), ("AB", paper["abstract"]),
                      ("T2", paper["journal"]), ("PY", paper["year"]), ("DO", paper["doi"]), ("AN", paper["pmid"])]
            fields += [("AU", author) for author in paper["authors"]]
            fields += [("N1", EVIDENCE_NOTE), ("N1", "Source runs: " + ";".join(paper["source_runs"])),
                       ("N1", "Sources: " + (paper["source"] or "")),
                       ("N1", "Queries: " + ";".join(sorted({origin["query_id"] for origin in paper["origins"] if origin["query_id"]}))),
                       ("N1", "Conflicts: " + ";".join(paper["conflicts"]))]
            for tag, value in fields:
                if value:
                    output.write(f"{tag}  - {one_line(str(value))}\n")
            output.write("ER  - \n\n")
        return output.getvalue().encode(), "application/x-research-info-systems"
