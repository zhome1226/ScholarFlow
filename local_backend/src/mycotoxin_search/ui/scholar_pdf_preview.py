"""Local page images for browsers without a working native PDF viewer."""
from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
from contextlib import contextmanager
from threading import BoundedSemaphore, Event, Thread, Timer

from .scholar_pdf import MAX_PDF_BYTES, PdfError


MAX_PREVIEW_PAGES = 1000
MAX_PAGE_SIDE = 1500
MAX_INFO_BYTES = 128 * 1024
MAX_PNG_BYTES = 12 * 1024 * 1024
INFO_TIMEOUT = 10
RENDER_TIMEOUT = 15
_PNG_START = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"
_PNG_END = b"\x00\x00\x00\x00IEND\xaeB`\x82"


def _tool(name: str) -> str | None:
    filename = name + ".exe" if os.name == "nt" else name
    executable = shutil.which(filename)
    return os.path.abspath(executable) if executable else None


def _run(command: list[str], data: bytes, *, limit: int, timeout: float) -> bytes:
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        # Exact catalog bytes arrive on stdin. Never pass a caller-controlled path or
        # use a shell. Discard stderr, which can contain metadata or parser diagnostics.
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, creationflags=flags) as worker:
            assert worker.stdin is not None and worker.stdout is not None
            input_pipe, output_pipe = worker.stdin, worker.stdout
            timed_out = Event()

            def stop():
                try:
                    worker.kill()
                except OSError:
                    pass

            def feed():
                try:
                    with input_pipe:
                        input_pipe.write(data)
                except OSError:
                    # Some invalid inputs make the renderer exit before reading stdin.
                    pass

            def expire():
                if worker.poll() is None:
                    timed_out.set()
                    stop()

            feeder = Thread(target=feed, daemon=True)
            watchdog = Timer(timeout, expire)
            watchdog.daemon = True
            feeder.start()
            watchdog.start()
            try:
                # Read no more than a byte past the cap while the feeder writes stdin.
                output = output_pipe.read(limit + 1)
                if len(output) > limit:
                    stop()
                returncode = worker.wait()
            finally:
                watchdog.cancel()
                if worker.poll() is None:
                    stop()
                feeder.join()
    except OSError:
        raise PdfError("pdf_preview_unavailable", "本机 PDF 渲染器不可用；仍可保存原 PDF。", 503) from None

    if timed_out.is_set():
        raise PdfError("pdf_preview_timeout", "PDF 页面预览超时；仍可保存原 PDF。", 422)
    if len(output) > limit:
        raise PdfError("pdf_preview_limit", "PDF 页面预览超过本地大小限制；仍可保存原 PDF。", 422)
    if returncode != 0:
        raise PdfError("pdf_preview_failed", "无法生成 PDF 页面预览；文件可能受密码保护或损坏。", 422)
    return output


class ScholarPdfPreview:
    def __init__(self):
        self._pdfinfo = _tool("pdfinfo")
        self._pdftoppm = _tool("pdftoppm")
        self._slots = BoundedSemaphore(2)

    @property
    def available(self) -> bool:
        return bool(self._pdfinfo and self._pdftoppm)

    @contextmanager
    def _job(self, data: bytes):
        if not self.available:
            raise PdfError("pdf_preview_unavailable", "本机未找到 PDF 渲染器；仍可保存原 PDF。", 503)
        if len(data) > MAX_PDF_BYTES or not data.startswith(b"%PDF-"):
            raise PdfError("pdf_preview_invalid", "本地文件无有效 PDF 文件头或超出预览大小限制。", 422)
        if not self._slots.acquire(blocking=False):
            raise PdfError("pdf_preview_busy", "正在生成其他 PDF 页面，请稍后再试。", 429)
        try:
            yield
        finally:
            self._slots.release()

    def _page_count(self, data: bytes) -> int:
        assert self._pdfinfo is not None
        info = _run([self._pdfinfo, "-"], data, limit=MAX_INFO_BYTES, timeout=INFO_TIMEOUT)
        counts = re.findall(rb"(?m)^Pages:[ \t]+([0-9]{1,8})[ \t]*\r?$", info)
        if len(counts) != 1 or int(counts[0]) < 1:
            raise PdfError("pdf_preview_failed", "无法识别 PDF 页数；仍可保存原 PDF。", 422)
        count = int(counts[0])
        if count > MAX_PREVIEW_PAGES:
            raise PdfError("pdf_preview_limit", "PDF 页数超过本地预览限制；仍可保存原 PDF。", 422)
        return count

    def page_count(self, data: bytes) -> int:
        with self._job(data):
            return self._page_count(data)

    def render_page(self, data: bytes, page: int) -> bytes:
        if type(page) is not int or not 1 <= page <= MAX_PREVIEW_PAGES:
            raise PdfError("pdf_preview_page_missing", "该 PDF 页码不存在。", 404)
        with self._job(data):
            if page > self._page_count(data):
                raise PdfError("pdf_preview_page_missing", "该 PDF 页码不存在。", 404)
            assert self._pdftoppm is not None
            image = _run([self._pdftoppm, "-f", str(page), "-l", str(page), "-singlefile",
                          "-scale-to", str(MAX_PAGE_SIDE), "-png", "-"], data,
                         limit=MAX_PNG_BYTES, timeout=RENDER_TIMEOUT)
            if image.startswith(_PNG_START) and image.endswith(_PNG_END):
                width, height = struct.unpack_from(">II", image, len(_PNG_START))
                if 0 < width <= MAX_PAGE_SIDE and 0 < height <= MAX_PAGE_SIDE:
                    return image
            raise PdfError("pdf_preview_failed", "PDF 渲染器未生成有效的页面图像；仍可保存原 PDF。", 422)
