"""Original ScholarFlow HTTP/SSE contract plus explicit local PDF reading."""
from __future__ import annotations

import asyncio
from collections import Counter
import json
from threading import BoundedSemaphore, Lock
from typing import Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .scholar_library import ScholarLibrary
from .scholar_fulltext import FulltextError, ScholarFulltext
from .scholar_pdf import PdfError, ScholarPdfCatalog, pdf_response
from .scholar_pdf_preview import MAX_PREVIEW_PAGES, ScholarPdfPreview
from .scholar_search import ScholarSearchRequest, SearchError


CAPABILITIES = {
    "search": True, "library": True, "import": True, "export": True,
    "translate": False, "process": True, "pdf": True, "agent": False,
    "process_batch": False, "text_search": True,
    "ask": False, "review": False, "delete": False, "upload_pdf": False,
    "sources": ["europe_pmc", "pubmed"],
    "model_screening": False,
    "notes": "元数据检索独立运行；已有本地PDF可预览和保存，显式处理后可逐页阅读与关键词检索。不会从网上获取全文、翻译或调用模型。",
}


class BatchImport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    papers: list[dict] = Field(min_length=1, max_length=100)


class ProcessPaper(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class LocalReading:
    """Derive display state from the read-only catalog and the separate text store."""

    def __init__(self, library: ScholarLibrary, catalog: ScholarPdfCatalog, fulltext: ScholarFulltext):
        self.library, self.catalog, self.fulltext = library, catalog, fulltext

    def describe(self, papers: list[dict]) -> list[dict]:
        matches = {paper["id"]: self.catalog.lookup(paper) for paper in papers}
        hashes = {paper_id: entry.sha256 for paper_id, entry in matches.items() if entry is not None}
        states = self.fulltext.summaries(hashes) if hashes else {}
        described = []
        for paper in papers:
            record = dict(paper, has_pdf=False, has_text=False, chunks_count=0, fulltext_state="no_pdf")
            entry = matches[paper["id"]]
            if entry is not None:
                record.update(
                    has_pdf=True, status="pdf_downloaded", local_pdf_path=entry.filename,
                    fulltext_acquired=True, fulltext_state="pdf_ready",
                    evidence_note="已有本地PDF；原初筛仍只基于题名和摘要，不代表全文证据已确认。",
                )
                record.update(states.get(paper["id"], {}))
            described.append(record)
        return described

    def stats(self) -> dict:
        total = self.library.stats()["papers_total"]
        matched = [p for p in self.describe(self.library.by_dois(self.catalog.dois())) if p["has_pdf"]]
        counts = Counter(p["status"] for p in matched)
        counts["metadata_only"] = max(0, total - len(matched))
        return {"papers_total": total, "chunks_total": sum(p["chunks_count"] for p in matched),
                "paper_status": [{"status": s, "count": n} for s, n in sorted(counts.items()) if n]}

    def match_hits(self, hits: list[dict]) -> list[dict]:
        matched = self.library.match_hits(hits)
        ids = list(dict.fromkeys(hit["paper_id"] for hit in matched if hit["paper_id"] is not None))
        states = {p["id"]: p["status"] for p in self.describe(self.library.get_many(ids))}
        for hit in matched:
            if hit["paper_id"] in states:
                hit["library_status"] = states[hit["paper_id"]]
        return matched


def _unavailable(message: str = "此功能尚未接入当前轻量后端，未执行模型调用、下载或数据删除。", status: int = 501):
    raise HTTPException(status_code=status, detail=message)


def make_router(reading: LocalReading, search, preview: ScholarPdfPreview) -> APIRouter:
    """`search` is a guarded synchronous callable; callbacks are thread-safe via queue."""
    router = APIRouter()
    library, catalog, fulltext = reading.library, reading.catalog, reading.fulltext
    process_lock = Lock()
    pdf_slots = BoundedSemaphore(2)

    def require_paper(paper_id: int):
        paper = library.get(paper_id)
        if paper is None:
            raise HTTPException(404, "文献不存在。")
        return paper

    def require_pdf(paper: dict, status: int = 404):
        entry = catalog.lookup(paper)
        if entry is None:
            raise PdfError("local_pdf_unavailable", "没有与该文献核对匹配的本地PDF；未尝试联网获取。", status)
        return entry

    def read_pdf(paper: dict) -> bytes:
        entry = require_pdf(paper)
        if not pdf_slots.acquire(blocking=False):
            raise PdfError("pdf_busy", "本地PDF正在读取，请稍后重试。", 429)
        try:
            return catalog.read(entry)
        finally:
            pdf_slots.release()

    def open_pdf(paper: dict, request: Request, *, download: bool):
        data = read_pdf(paper)
        # No Last-Modified/ETag is asserted for this verified local snapshot.
        range_header = request.headers.get("range") if "if-range" not in request.headers else None
        return pdf_response(data, paper, download=download, range_header=range_header,
                            head=request.method == "HEAD")

    @router.get("/capabilities")
    def capabilities():
        return CAPABILITIES | {"pdf_page_preview": preview.available}

    @router.get("/papers")
    def papers(limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
        page = library.list(limit=limit, offset=offset)
        return page | {"papers": reading.describe(page["papers"])}

    @router.get("/stats")
    def stats():
        return reading.stats()

    @router.get("/papers/export/{format}")
    def export(format: Literal["csv", "ris", "jsonl"]):
        content, media_type = library.export(format)
        return Response(content, media_type=media_type, headers={
            "Content-Disposition": f'attachment; filename="scholarflow-metadata.{format}"',
            "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
        })

    @router.post("/papers/import")
    def import_paper(body: dict):
        result = library.import_paper(body)
        paper = require_paper(result["paper_id"])
        return result | {"status": reading.describe([paper])[0]["status"]}

    @router.post("/papers/import-batch")
    def import_batch(body: BatchImport):
        return library.import_batch(body.papers)

    @router.post("/search")
    def search_json(body: ScholarSearchRequest):
        return search(body)

    @router.post("/search/stream")
    async def search_stream(body: ScholarSearchRequest):
        async def events():
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue = asyncio.Queue()

            def progress(value: dict):
                loop.call_soon_threadsafe(queue.put_nowait, {"type": "progress", **value})

            def work():
                try:
                    result = search(body, progress=progress)
                except SearchError as exc:
                    result = {"query": body.query or body.natural_query or "", "sources": body.sources,
                              "retrieved_count": 0, "deduplicated_count": 0, "keywords": None,
                              "domain": None, "results": [], "errors": [str(exc)], "error_type": exc.code}
                except Exception:
                    # Do not expose transport exceptions, paths, request headers or raw responses.
                    result = {"query": "", "sources": [], "retrieved_count": 0, "deduplicated_count": 0,
                              "keywords": None, "domain": None, "results": [],
                              "errors": ["检索未完成，已保留本地记录；未调用模型或自动重试。"],
                              "error_type": "search_failed"}
                loop.call_soon_threadsafe(queue.put_nowait, {"type": "result", **result})

            # A disconnected browser must not trigger a replay. The bounded metadata request
            # finishes in its thread and preserves its artifacts; there are no paid calls here.
            task = asyncio.create_task(asyncio.to_thread(work))
            try:
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15)
                    except asyncio.TimeoutError:
                        yield ": keep-alive\n\n"
                        continue
                    yield "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                    if event["type"] == "result":
                        break
                await task
            finally:
                # Retrieving exceptions prevents an abandoned SSE consumer from leaking task
                # warnings; canceling the waiter does not cancel/retry the HTTP thread itself.
                if not task.done():
                    task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)

        return StreamingResponse(events(), media_type="text/event-stream", headers={
            "Cache-Control": "no-store", "X-Accel-Buffering": "no",
        })

    @router.get("/papers/{paper_id}")
    def detail(paper_id: int):
        return reading.describe([require_paper(paper_id)])[0]

    @router.get("/papers/{paper_id}/text")
    def text(paper_id: int, response: Response):
        paper = require_paper(paper_id)
        entry = require_pdf(paper, 409)
        transcript = fulltext.text(paper_id, entry.sha256)
        if transcript is None:
            state = fulltext.summaries({paper_id: entry.sha256}).get(paper_id, {})
            raise FulltextError(state.get("fulltext_state") or "text_not_parsed",
                                state.get("pipeline_error") or "尚未提取PDF正文；摘要不会冒充全文。", 409)
        response.headers["Cache-Control"] = "no-store"
        return transcript | {"paper_id": paper_id, "paper_title": paper["title"]}

    @router.get("/papers/{paper_id}/text/search")
    def search_text(paper_id: int, response: Response, q: str = Query(min_length=1, max_length=120),
                    limit: int = Query(20, ge=1, le=20)):
        paper = require_paper(paper_id)
        entry = require_pdf(paper, 409)
        hits = fulltext.search(paper_id, entry.sha256, q, limit)
        response.headers["Cache-Control"] = "no-store"
        return {"paper_id": paper_id, "query": q.strip(), "hits": hits}

    @router.api_route("/papers/{paper_id}/pdf", methods=["GET", "HEAD"])
    def pdf(paper_id: int, request: Request):
        return open_pdf(require_paper(paper_id), request, download=False)

    @router.api_route("/papers/{paper_id}/pdf/download", methods=["GET", "HEAD"])
    def download_pdf(paper_id: int, request: Request):
        return open_pdf(require_paper(paper_id), request, download=True)

    @router.get("/papers/{paper_id}/pdf/preview")
    def preview_pdf_info(paper_id: int, response: Response):
        if not preview.available:
            raise PdfError("pdf_preview_unavailable", "本地逐页预览不可用，可用支持 PDF 的浏览器打开原件。", 503)
        count = preview.page_count(read_pdf(require_paper(paper_id)))
        response.headers["Cache-Control"] = "no-store"
        return {"page_count": count}

    @router.get("/papers/{paper_id}/pdf/preview/{page}")
    def preview_pdf_page(paper_id: int, page: int = Path(ge=1, le=MAX_PREVIEW_PAGES)):
        if not preview.available:
            raise PdfError("pdf_preview_unavailable", "本地逐页预览不可用，可用支持 PDF 的浏览器打开原件。", 503)
        png = preview.render_page(read_pdf(require_paper(paper_id)), page)
        return Response(png, media_type="image/png", headers={
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Cross-Origin-Resource-Policy": "same-origin",
        })

    @router.post("/papers/{paper_id}/process")
    def process_pdf(paper_id: int, _body: ProcessPaper):
        paper = require_paper(paper_id)
        entry = require_pdf(paper, 409)
        if not process_lock.acquire(blocking=False):
            raise FulltextError("fulltext_busy", "已有一篇PDF正在处理，请完成后再试。", 409)
        try:
            state = fulltext.process(paper_id, entry.sha256, catalog.read(entry))
        finally:
            process_lock.release()
        if state.get("status") != "indexed":
            raise FulltextError(state.get("fulltext_state") or "fulltext_process_failed",
                                state.get("pipeline_error") or "全文处理未完成，可查看详情后重试。", 422)
        return state | {"paper_id": paper_id, "title": paper["title"],
                        "message": "本地正文可逐页阅读，关键词索引已就绪。"}

    @router.api_route("/papers/process-batch", methods=["POST"])
    @router.api_route("/papers/upload-pdf", methods=["POST"])
    @router.api_route("/papers/{paper_id}/upload-pdf", methods=["POST"])
    @router.api_route("/papers/{paper_id}", methods=["DELETE"])
    @router.api_route("/translate", methods=["POST"])
    @router.api_route("/ask", methods=["POST"])
    @router.api_route("/review", methods=["POST"])
    @router.api_route("/agent/{path:path}", methods=["GET", "POST", "DELETE"])
    @router.api_route("/admin/{path:path}", methods=["POST", "DELETE"])
    def unavailable():
        _unavailable()

    return router
