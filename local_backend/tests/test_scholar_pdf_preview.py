"""Local viewer fallback: finite subprocess and single-page PNG validation."""
from __future__ import annotations

import io
import struct
import sys

import pytest
from pypdf import PdfWriter

from mycotoxin_search.ui import scholar_pdf_preview as preview_module
from mycotoxin_search.ui.scholar_pdf import PdfError
from mycotoxin_search.ui.scholar_pdf_preview import MAX_PAGE_SIDE, ScholarPdfPreview


@pytest.fixture
def pdf_bytes():
    target = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(300, 200)
    writer.add_blank_page(200, 300)
    writer.write(target)
    return target.getvalue()


def test_real_poppler_preview_bounds_and_distinguishes_pages(pdf_bytes):
    preview = ScholarPdfPreview()
    if not preview.available:
        pytest.skip("local Poppler tools not available")
    assert preview.page_count(pdf_bytes) == 2
    first = preview.render_page(pdf_bytes, 1)
    second = preview.render_page(pdf_bytes, 2)
    assert first.startswith(b"\x89PNG\r\n\x1a\n") and second.startswith(b"\x89PNG\r\n\x1a\n")
    width, height = struct.unpack_from(">II", first, 16)
    assert 0 < height < width <= MAX_PAGE_SIDE
    width, height = struct.unpack_from(">II", second, 16)
    assert 0 < width < height <= MAX_PAGE_SIDE
    with pytest.raises(PdfError) as exc:
        preview.render_page(pdf_bytes, 3)
    assert (exc.value.code, exc.value.status) == ("pdf_preview_page_missing", 404)


def test_unavailable_and_invalid_page_are_explicit(pdf_bytes, monkeypatch):
    monkeypatch.setattr(preview_module, "_tool", lambda _name: None)
    preview = ScholarPdfPreview()
    assert not preview.available
    with pytest.raises(PdfError) as exc:
        preview.page_count(pdf_bytes)
    assert (exc.value.code, exc.value.status) == ("pdf_preview_unavailable", 503)
    for invalid in (0, -1, True, 1001):
        with pytest.raises(PdfError) as exc:
            preview.render_page(pdf_bytes, invalid)
        assert exc.value.status == 404


def test_invalid_file_invalid_png_and_over_limit_not_served(pdf_bytes, monkeypatch):
    monkeypatch.setattr(preview_module, "_tool", lambda name: name)
    preview = ScholarPdfPreview()
    with pytest.raises(PdfError) as exc:
        preview.page_count(b"<html>Not a PDF")
    assert exc.value.status == 422 and exc.value.code == "pdf_preview_invalid"
    monkeypatch.setattr(preview_module, "_run", lambda *args, **kwargs: b"Pages: 1001\r\n")
    with pytest.raises(PdfError) as exc:
        preview.page_count(pdf_bytes)
    assert exc.value.status == 422 and exc.value.code == "pdf_preview_limit"
    monkeypatch.setattr(preview_module, "_run", lambda cmd, *args, **kwargs: (
        b"Pages: 1\r\n" if cmd[0] == "pdfinfo" else b"not an image"
    ))
    with pytest.raises(PdfError) as exc:
        preview.render_page(pdf_bytes, 1)
    assert exc.value.status == 422 and exc.value.code == "pdf_preview_failed"


def test_worker_timeout_output_cap_and_private_diagnostics():
    for script, limit, timeout, code in (
        ("import time; time.sleep(20)", 1024, 0.25, "pdf_preview_timeout"),
        ("import sys; sys.stdout.buffer.write(b'x' * 50000)", 1024, 4, "pdf_preview_limit"),
        ("import sys; sys.stderr.write('PRIVATE MARKER'); sys.exit(2)", 1024, 4, "pdf_preview_failed"),
    ):
        with pytest.raises(PdfError) as exc:
            preview_module._run([sys.executable, "-c", script], b"", limit=limit, timeout=timeout)
        assert exc.value.code == code and "PRIVATE MARKER" not in str(exc.value)
