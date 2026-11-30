"""Read-only, bounded local PDF association and response tests."""
from __future__ import annotations

import csv
import hashlib
import io
from urllib.parse import unquote

import pytest
from pypdf import PdfWriter

from mycotoxin_search.ui.scholar_pdf import (
    CATALOG_RELATIVE, MAX_PDF_BYTES, PdfError, ScholarPdfCatalog, pdf_response,
)


PAPER = {"id": 7, "doi": "https://doi.org/10.9999/local-PDF", "title": "PDF 预览：示例 论文",
         "journal": "示例/期刊", "year": 2026, "pmcid": "PMC123"}


@pytest.fixture
def local_pdf(tmp_path):
    buffer = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(200, 200)
    writer.write(buffer)
    data = buffer.getvalue()
    index = tmp_path / CATALOG_RELATIVE
    index.parent.mkdir(parents=True)
    file = index.parent / "paper.pdf"
    file.write_bytes(data)
    row = {"doi": "10.9999/local-pdf", "title": "PDF 预览—示例 论文.", "file": file.name,
           "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data), "pmcid": "PMC123"}

    def write(rows):
        with index.open("w", encoding="utf-8-sig", newline="") as out:
            csv_writer = csv.DictWriter(out, fieldnames=list(row))
            csv_writer.writeheader()
            csv_writer.writerows(rows)

    write([row])
    return ScholarPdfCatalog(tmp_path), file, data, row, write


def test_catalog_is_bounded_trusted_metadata_match_and_unchanged(local_pdf):
    catalog, file, data, row, _ = local_pdf
    before = file.stat().st_mtime_ns
    catalog.initialize()
    assert catalog.dois() == (row['doi'],)
    entry = catalog.lookup(PAPER)
    assert entry is not None and entry.filename == file.name
    assert entry.sha256 == row["sha256"] and catalog.read(entry) == data
    assert file.stat().st_mtime_ns == before
    for override in ({"title": "wrong article"}, {"doi": "10.9999/other"}, {"pmcid": "PMC999"}):
        assert catalog.lookup(PAPER | override) is None


@pytest.mark.parametrize("override", [
    {"file": "../paper.pdf"}, {"file": "..\\paper.pdf"}, {"file": "C:paper.pdf"},
    {"file": "C:\\paper.pdf"}, {"file": "paper:alternate.pdf"}, {"file": "CON.pdf"},
    {"file": "paper.pdf "}, {"bytes": MAX_PDF_BYTES + 1}, {"sha256": "not-a-hash"},
])
def test_manifest_rejects_unsafe_rows(local_pdf, override):
    catalog, _, _, row, write = local_pdf
    write([row | override])
    catalog.initialize()
    assert not catalog.dois() and catalog.lookup(PAPER) is None


@pytest.mark.parametrize("override", [
    {"file": "../invalid.pdf", "sha256": "bad"},
    {"doi": "10.9999/other", "file": "PAPER.PDF", "sha256": "0" * 64},
    {"doi": "10.9999/other", "file": "other.pdf"},
])
def test_manifest_rejects_duplicate_doi_filename_content(local_pdf, override):
    catalog, _, _, row, write = local_pdf
    write([row, row | override])
    catalog.initialize()
    assert not catalog.dois() and catalog.lookup(PAPER) is None


def test_manifest_missing_and_linked_are_not_associated(tmp_path, local_pdf):
    catalog, file, data, _, _ = local_pdf
    assert not ScholarPdfCatalog(tmp_path / "empty").dois()
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(data)
    file.unlink()
    try:
        file.symlink_to(outside)
    except OSError:
        pytest.skip("filesystem does not permit synthetic symbolic links")
    catalog.initialize()
    assert catalog.lookup(PAPER) is None


def test_same_size_mutation_is_rejected_on_actual_read(local_pdf):
    catalog, file, data, _, _ = local_pdf
    catalog.initialize()
    entry = catalog.lookup(PAPER)
    assert entry
    file.write_bytes(data[:-4] + b"FAIL")
    with pytest.raises(PdfError) as exc:
        catalog.read(entry)
    assert exc.value.code == "local_pdf_changed" and exc.value.status == 409
    assert str(file.parent) not in str(exc.value)


def test_non_pdf_with_trusted_hash_is_not_served(local_pdf):
    catalog, file, data, row, write = local_pdf
    bad_pdf = b"<html>" + data[6:]
    file.write_bytes(bad_pdf)
    write([row | {"sha256": hashlib.sha256(bad_pdf).hexdigest()}])
    catalog.initialize()
    entry = catalog.lookup(PAPER)
    assert entry
    with pytest.raises(PdfError, match="PDF") as exc:
        catalog.read(entry)
    assert exc.value.code == "local_pdf_invalid" and exc.value.status == 422


def test_preview_and_save_response_headers_and_safe_name(local_pdf):
    _, file, data, _, _ = local_pdf
    paper = PAPER | {"journal": '示例\r\n/期刊', "title": '示例 "论文": 预览？'}
    inline = pdf_response(data, paper, download=False)
    save = pdf_response(data, paper, download=True)
    assert inline.status_code == save.status_code == 200 and inline.body == save.body == data
    assert inline.headers["content-type"] == "application/pdf"
    assert inline.headers["x-frame-options"] == "SAMEORIGIN"
    assert inline.headers["content-security-policy"] == "frame-ancestors 'self'"
    assert inline.headers["cross-origin-resource-policy"] == "same-origin"
    assert inline.headers["cache-control"] == "no-store"
    assert inline.headers["x-content-type-options"] == "nosniff"
    assert inline.headers["content-disposition"].startswith('inline; filename="')
    disposition = save.headers["content-disposition"]
    encoded_name = disposition.split("filename*=UTF-8''", 1)[1]
    assert disposition.startswith('attachment; filename="') and file.name not in disposition
    assert unquote(encoded_name).startswith("2026_示例 期刊_示例 论文 预览")
    assert not any(c in unquote(encoded_name) for c in '\r\n<>:"/\\|?*')
    assert pdf_response(data, paper | {"doi": "10.9999/other"}, download=True).headers["content-disposition"] != disposition


def test_single_pdf_ranges_and_head(local_pdf):
    _, _, data, _, _ = local_pdf
    total = len(data)
    for requested, expected, content_range in (
        ("bytes=0-4", data[:5], f"bytes 0-4/{total}"),
        ("bytes=-4", data[-4:], f"bytes {total-4}-{total-1}/{total}"),
        ("bytes=5-", data[5:], f"bytes 5-{total-1}/{total}"),
        ("bytes=5-9999999", data[5:], f"bytes 5-{total-1}/{total}"),
    ):
        result = pdf_response(data, PAPER, download=False, range_header=requested)
        assert result.status_code == 206 and result.body == expected
        assert result.headers["content-range"] == content_range
        assert result.headers["content-length"] == str(len(expected))
    for requested in ("bytes=9999999-", "bytes=-0", "bytes=4-2", "bytes=-", "bytes=stupid"):
        result = pdf_response(data, PAPER, download=False, range_header=requested)
        assert result.status_code == 416 and result.headers["content-range"] == f"bytes */{total}"
    for requested in ("bytes=0-1,5-6", "other=0-1"):
        result = pdf_response(data, PAPER, download=False, range_header=requested)
        assert result.status_code == 200 and result.body == data
    head = pdf_response(data, PAPER, download=False, head=True, range_header="bytes=0-4")
    assert head.status_code == 200 and not head.body and head.headers["content-length"] == str(total)
