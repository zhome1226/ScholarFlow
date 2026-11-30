"""Same-origin, loopback-only API for the original ScholarFlow frontend."""
from __future__ import annotations

from contextlib import asynccontextmanager
import os
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse

from .. import __version__
from . import settings
from .scholar_fulltext import FulltextError, ScholarFulltext
from .scholar_library import LibraryError, ScholarLibrary
from .scholar_pdf import PdfError, ScholarPdfCatalog
from .scholar_pdf_preview import ScholarPdfPreview
from .scholar_routes import CAPABILITIES, LocalReading, make_router
from .scholar_search import ScholarSearchService, SearchError


DEFAULT_PORT = 8765
ADAPTER_REVISION = "local-reading-portable-v1"
_API_ROOTS = {"api", "papers", "search", "stats", "capabilities", "agent", "ask", "review", "translate", "admin"}
_BODY_LIMITS = {"/papers/import": 128 * 1024, "/papers/import-batch": 2 * 1024 * 1024}
_PORT_ERROR = "SCHOLARFLOW_LOCAL_PORT must be an integer from 1024 to 65535."


def _validate_port(port: int) -> int:
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError(_PORT_ERROR)
    return port


def _configured_port() -> int:
    value = os.environ.get("SCHOLARFLOW_LOCAL_PORT")
    if value is None:
        return DEFAULT_PORT
    if not (1 <= len(value) <= 5 and value.isascii() and value.isdigit()):
        raise ValueError(_PORT_ERROR)
    return _validate_port(int(value))


def create_app(*, project_root: Path | None = None, static_dir: Path | None = None,
               search_service: ScholarSearchService | None = None, port: int = DEFAULT_PORT) -> FastAPI:
    port = _validate_port(port)
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    origins = {f"http://{host}" for host in hosts}
    root = (project_root or settings.project_root()).resolve()
    library = ScholarLibrary(root)
    catalog = ScholarPdfCatalog(root)
    preview = ScholarPdfPreview()
    fulltext = ScholarFulltext(root)
    reading = LocalReading(library, catalog, fulltext)
    scholar_search = search_service if search_service is not None else ScholarSearchService(root)
    execution_lock = Lock()
    frontend = (static_dir or root.parent / "frontend" / "dist").resolve()

    @asynccontextmanager
    async def lifespan(_app):
        library.initialize()
        catalog.initialize()
        fulltext.initialize()
        yield

    application = FastAPI(title="ScholarFlow — local reading", version=__version__,
                          docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    application.state.library = library
    application.state.scholar_search = scholar_search
    application.state.pdf_catalog = catalog
    application.state.fulltext = fulltext

    def guarded_search(body, progress=None):
        if not execution_lock.acquire(blocking=False):
            raise SearchError("single_job_limit", "已有检索任务运行，请等待完成。", status=409)
        try:
            result = scholar_search.search(body, progress=progress)
            return result | {"results": reading.match_hits(result["results"])}
        except (SearchError, LibraryError, PdfError, FulltextError):
            raise
        except Exception:
            raise SearchError("search_failed", "检索未完成，已保留本地记录；未调用模型或自动重试。", status=500) from None
        finally:
            execution_lock.release()

    @application.middleware("http")
    async def local_only(request: Request, call_next):
        if request.headers.get("host", "").lower() not in hosts:
            return JSONResponse({"detail": "仅接受配置端口的本机访问。"}, status_code=400)
        origin = request.headers.get("origin")
        cross_site = (origin is not None and origin not in origins) or request.headers.get("sec-fetch-site") == "cross-site"
        if cross_site and request.url.path.lstrip("/").split("/", 1)[0] in _API_ROOTS:
            return JSONResponse({"detail": "拒绝跨站访问本地接口。"}, status_code=403)
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            if cross_site:
                return JSONResponse({"detail": "拒绝跨站任务请求。"}, status_code=403)
            if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
                return JSONResponse({"detail": "写入操作必须显式使用 JSON。"}, status_code=415)
            limit = _BODY_LIMITS.get(request.url.path, 8192)
            length = request.headers.get("content-length", "0")
            if not length.isascii() or not length.isdigit() or len(length) > 12 or int(length) > limit:
                return JSONResponse({"detail": "请求体过大。"}, status_code=413)
            parts, size = [], 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    return JSONResponse({"detail": "请求体过大。"}, status_code=413)
                parts.append(chunk)
            # Forward the same bounded payload to FastAPI, independent of the client header.
            request._body = b"".join(parts)
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
        return response

    @application.exception_handler(SearchError)
    @application.exception_handler(LibraryError)
    @application.exception_handler(PdfError)
    @application.exception_handler(FulltextError)
    async def scholar_error(_request, exc):
        return JSONResponse({"detail": str(exc), "error_type": exc.code}, status_code=exc.status)

    @application.exception_handler(RequestValidationError)
    async def invalid_request(_request, _exc):
        # Never echo pasted data from rejected requests.
        return JSONResponse({"detail": "请求字段或日期无效，请按界面重新填写。", "error_type": "invalid_request"}, status_code=422)

    @application.get("/health")
    def health():
        return {"app_id": settings.APP_ID, "status": "ok", "version": __version__,
                "llm": {"provider": "disabled", "model": "未启用", "status": "not_configured"},
                "embedding": {"provider": "disabled", "model": "未启用"},
                "capabilities": CAPABILITIES | {"pdf_page_preview": preview.available},
                "adapter_revision": ADAPTER_REVISION}

    application.include_router(make_router(reading, guarded_search, preview))

    @application.get("/{path:path}", include_in_schema=False)
    def frontend_file(path: str):
        if path.split("/", 1)[0] in _API_ROOTS:
            raise HTTPException(404, "Not found")
        target = (frontend / path).resolve()
        if not target.is_relative_to(frontend):
            raise HTTPException(404, "Not found")
        if path and target.is_file():
            return FileResponse(target)
        index = frontend / "index.html"
        if not Path(path).suffix and index.is_file():
            return FileResponse(index)
        if not index.is_file():
            raise HTTPException(503, "前端尚未构建；本机 API 已就绪。")
        raise HTTPException(404, "Not found")

    return application


app = create_app(port=_configured_port())
