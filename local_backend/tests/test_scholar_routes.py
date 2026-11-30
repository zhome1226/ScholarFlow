"""Original-page contract integration, synthetic/offline only."""
from __future__ import annotations

import csv
from hashlib import sha256
import io
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from mycotoxin_search.ui.app import ADAPTER_REVISION, _configured_port, create_app
from mycotoxin_search.ui.settings import CATALOG_RELATIVE, SEED_RELATIVE


class FixtureSearch:
    calls = 0

    def search(self, request, progress=None):
        self.calls += 1
        if progress:
            progress({"current": 1, "total": 1, "source": "europe_pmc", "source_count": 1})
        return {"query": request.query or request.natural_query, "sources": request.sources,
                "retrieved_count": 1, "deduplicated_count": 1, "keywords": [], "domain": None,
                "results": [{"title": "Synthetic fixture 0", "doi": "10.9999/route-fixture-0",
                             "year": 2025, "domain_score": 0, "score_available": False,
                             "source": "europe_pmc", "in_library": False, "paper_id": None}], "errors": []}


def _pdf(*sentences: str) -> bytes:
    out = io.BytesIO()
    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    for sentence in sentences:
        page = writer.add_blank_page(600, 800)
        if sentence:
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
            contents = DecodedStreamObject()
            contents.set_data(f"BT /F1 14 Tf 50 750 Td ({sentence}) Tj ET".encode("ascii"))
            page[NameObject("/Contents")] = writer._add_object(contents)
    writer.write(out)
    return out.getvalue()


@pytest.fixture
def original_ui(tmp_path, request):
    root = tmp_path / "project"
    seed = root / SEED_RELATIVE
    seed.parent.mkdir(parents=True)
    records = [{"paper_id": f"fixture_{i}", "title": f"Synthetic fixture {i}",
                "doi": f"10.9999/route-fixture-{i}", "journal": "Fixture Journal", "year": "2025",
                "abstract": "Synthetic fixture only; no research evidence.", "authors": ["Fixture Author"],
                "origins": [{"source": "europepmc", "native_id": str(i), "query_id": "FIXTURE.metabolism",
                             "raw_ref": "C:/PRIVATE_MUST_NOT_BE_RETURNED/raw.json"}],
                "source_run": "C:/PRIVATE_MUST_NOT_BE_RETURNED",
                "screening": {"decision": "include", "rationale": "Synthetic reason",
                              "evidence_quote": "Synthetic", "basis": "title_abstract"}}
               for i in range(100)]
    seed.write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    if getattr(request, "param", False):
        catalog = root / CATALOG_RELATIVE
        catalog.parent.mkdir(parents=True)
        with catalog.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["doi", "file", "title", "bytes", "sha256"])
            for index, data in enumerate((_pdf("Distinctive first page.", "Searchable second page."), _pdf(""),
                                          _pdf("Third file is a separate article."), b"%PDF-1.7\nnot really a PDF")):
                name = f"fixture-{index}.pdf"
                (catalog.parent / name).write_bytes(data)
                writer.writerow([records[index]["doi"], name, records[index]["title"], len(data), sha256(data).hexdigest()])
    dist = root / "static"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html>SYNTHETIC_STATIC_MARKER", encoding="utf-8")
    search = FixtureSearch()
    app = create_app(project_root=root, search_service=search, static_dir=dist)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        yield client, app, search


def test_fresh_app_is_empty_and_has_no_model_or_job_routes(tmp_path):
    app = create_app(project_root=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/papers").json()["total"] == 0
        assert client.get("/stats").json()["chunks_total"] == 0
        assert client.get("/health").json()["llm"]["provider"] == "disabled"
        assert client.get("/api/mycotoxin/jobs").status_code == 404
        assert client.post("/api/mycotoxin/jobs", json={}).status_code in {404, 405}
    assert not (tmp_path / "runs").exists()
    assert not (tmp_path / "local_data").exists()


def test_configured_port_keeps_exact_loopback_host_and_origin(tmp_path, monkeypatch):
    for invalid in ("", "1023", "65536", "1.2", "１２３４"):
        monkeypatch.setenv("SCHOLARFLOW_LOCAL_PORT", invalid)
        with pytest.raises(ValueError, match="SCHOLARFLOW_LOCAL_PORT"):
            _configured_port()
    with pytest.raises(ValueError, match="SCHOLARFLOW_LOCAL_PORT"):
        create_app(project_root=tmp_path, port=0)

    monkeypatch.setenv("SCHOLARFLOW_LOCAL_PORT", "8876")
    app = create_app(project_root=tmp_path, port=_configured_port())
    with TestClient(app, base_url="http://127.0.0.1:8876") as client:
        assert client.get("/health").status_code == 200
        assert client.get("/health", headers={"Host": "localhost:8876"}).status_code == 200
        for host in ("127.0.0.1:8765", "wrong.invalid:8876"):
            assert client.get("/health", headers={"Host": host}).status_code == 400
        body = {"title": "Synthetic port fixture"}
        for origin in ("http://127.0.0.1:8765", "http://wrong.invalid:8876"):
            assert client.post("/papers/import", json=body, headers={"Origin": origin}).status_code == 403
        assert client.get("/papers").json()["total"] == 0
        assert client.post("/papers/import", json=body, headers={"Origin": "http://127.0.0.1:8876"}).status_code == 200


def test_original_library_numeric_id_pagination_and_honest_detail(original_ui):
    client, _, search = original_ui
    first = client.get("/papers?limit=50&offset=0").json()
    second = client.get("/papers?limit=50&offset=50").json()
    assert first["total"] == second["total"] == 100
    assert len(first["papers"]) == len(second["papers"]) == 50
    identifiers = [p["id"] for p in first["papers"] + second["papers"]]
    assert len(set(identifiers)) == 100 and all(isinstance(i, int) for i in identifiers)
    paper = client.get(f"/papers/{identifiers[0]}").json()
    assert paper["status"] == "metadata_only" and not paper["score_available"]
    assert paper["local_pdf_path"] is None and paper["local_text_path"] is None
    assert "PRIVATE_MUST_NOT_BE_RETURNED" not in json.dumps(paper)
    assert client.get(f"/papers/{identifiers[0]}/text").status_code == 409
    assert client.get(f"/papers/{identifiers[0]}/pdf").status_code == 404
    assert client.post(f"/papers/{identifiers[0]}/process", json={}).status_code == 409
    assert client.get("/papers/987654321").status_code == 404
    assert client.get("/stats").json()["papers_total"] == 100
    assert client.get("/stats").json()["chunks_total"] == 0
    assert search.calls == 0


def test_original_search_json_and_root_sse_contract(original_ui):
    client, _, search = original_ui
    body = {"query": "Synthetic fixture", "sources": ["europe_pmc"], "max_results": 10}
    result = client.post("/search", json=body).json()
    assert result["results"][0]["in_library"] is True
    assert isinstance(result["results"][0]["paper_id"], int)
    stream = client.post("/search/stream", json=body)
    assert stream.status_code == 200 and "text/event-stream" in stream.headers["content-type"]
    events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
    assert events[0] == {"type": "progress", "current": 1, "total": 1, "source": "europe_pmc", "source_count": 1}
    assert events[-1]["type"] == "result" and events[-1]["results"][0]["in_library"]
    assert "payload" not in events[-1] and stream.text.endswith("\n\n")
    assert search.calls == 2


def test_original_import_batch_and_all_exports(original_ui):
    client, _, _ = original_ui
    body = {"title": "New synthetic fixture", "abstract": "A" * 10000,
            "doi": "10.9999/new-route-fixture", "year": 2025, "domain_score": 0,
            "source": "europe_pmc", "authors": ["Synthetic Author"]}
    first = client.post("/papers/import", json=body)
    assert first.status_code == 200 and first.json()["status"] == "metadata_only"
    again = client.post("/papers/import-batch", json={"papers": [body]})
    assert again.status_code == 200 and again.json()["success_count"] == 1
    assert again.json()["results"][0]["paper_id"] == first.json()["paper_id"]
    assert client.get("/papers").json()["total"] == 101
    csv_response = client.get("/papers/export/csv")
    assert len(list(csv.DictReader(io.StringIO(csv_response.text.lstrip("\ufeff"))))) == 101
    jsonl_response = client.get("/papers/export/jsonl")
    assert len(jsonl_response.text.splitlines()) == 101
    assert client.get("/papers/export/ris").text.count("ER  -") == 101


@pytest.mark.parametrize("endpoint,method", [
    ("/translate", "post"), ("/ask", "post"), ("/review", "post"), ("/agent/sessions", "get"),
    ("/papers/process-batch", "post"),
    ("/papers/upload-pdf", "post"), ("/admin/clear-all", "post"), ("/papers/1", "delete"),
])
def test_original_unavailable_actions_never_fake_success(original_ui, endpoint, method):
    client, _, search = original_ui
    kwargs = {} if method == "get" else {"json": {}}
    response = client.request(method.upper(), endpoint, **kwargs)
    assert response.status_code == 501 and "detail" in response.json()
    assert client.get("/stats").json()["papers_total"] == 100
    assert search.calls == 0


def test_original_limits_security_capabilities_and_reserved_routes(original_ui):
    client, _, search = original_ui
    capabilities = client.get("/capabilities").json()
    assert all(capabilities[key] for key in ("search", "library", "process", "pdf", "text_search"))
    assert not any(capabilities[key] for key in ("translate", "model_screening", "process_batch", "upload_pdf"))
    assert client.get("/health").json()["adapter_revision"] == ADAPTER_REVISION
    assert client.get("/").status_code == 200
    for path in ("/api/unknown", "/search/unknown", "/papers/1/unknown", "/agent/unknown"):
        response = client.get(path)
        assert response.status_code in (404, 501) and "SYNTHETIC_STATIC_MARKER" not in response.text
    assert client.post("/search", json={}, headers={"Origin": "https://evil.invalid"}).status_code == 403
    assert client.get("/papers", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get("/papers", headers={"Host": "wrong.invalid:8765"}).status_code == 400
    assert client.post("/search", content="not-json").status_code == 415
    response = client.post("/search", json={"api_key": "SENTINEL_SECRET_NOT_ECHOED"})
    assert response.status_code == 422 and "SENTINEL_SECRET" not in response.text
    assert client.post("/papers/import", json={"title": "T", "abstract": "A" * 131072}).status_code == 413
    # Even an absent/dishonest content-length cannot bypass the actual body cap.
    assert client.post("/search", content=" " * 9000, headers={"Content-Type": "application/json", "Content-Length": "0"}).status_code == 413
    assert client.get("/papers?limit=0").status_code == 422
    assert client.get("/papers?offset=-1").status_code == 422
    assert search.calls == 0


def test_original_search_errors_are_redacted(original_ui):
    client, app, _ = original_ui
    def fail(*_a, **_k):
        raise RuntimeError("SENTINEL_SECRET C:/private/credentials")
    app.state.scholar_search.search = fail
    body = {"query": "synthetic fixture", "sources": ["europe_pmc"], "max_results": 10}
    response = client.post("/search", json=body)
    assert response.status_code == 500 and "SENTINEL" not in response.text
    response = client.post("/search/stream", json=body)
    assert "SENTINEL" not in response.text and '"error_type": "search_failed"' in response.text


def test_original_search_blocks_concurrent_search_until_completion(original_ui):
    client, app, search = original_ui
    entered, release = Event(), Event()
    original_search = search.search

    def hold(request, progress=None):
        entered.set()
        assert release.wait(5)
        return original_search(request, progress=progress)

    app.state.scholar_search.search = hold
    body = {"query": "synthetic fixture", "sources": ["europe_pmc"], "max_results": 10}
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(client.post, "/search", json=body)
        try:
            assert entered.wait(5)
            response = client.post("/search", json=body)
            assert response.status_code == 409 and response.json()["error_type"] == "single_job_limit"
            response = client.post("/search/stream", json=body)
            result = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")][-1]
            assert result["type"] == "result" and result["errors"] and result["error_type"] == "single_job_limit"
        finally:
            release.set()
        assert future.result(timeout=5).status_code == 200


@pytest.mark.parametrize("original_ui", [True], indirect=True)
def test_local_pdf_inline_attachment_only_from_catalog(original_ui):
    client, app, search = original_ui
    paper = client.get("/papers/1").json()
    assert paper["has_pdf"] and not paper["has_text"] and paper["status"] == "pdf_downloaded"
    assert paper["local_pdf_path"] == "fixture-0.pdf"
    assert client.get("/papers/1/text").status_code == 409
    preview = client.get("/papers/1/pdf")
    assert preview.status_code == 200 and preview.headers["content-type"] == "application/pdf"
    assert preview.headers["content-disposition"].startswith("inline;")
    assert preview.content.startswith(b"%PDF-")
    download = client.get("/papers/1/pdf/download")
    assert download.headers["content-disposition"].startswith("attachment;")
    assert "2025_Fixture Journal_Synthetic fixture 0_" in download.headers["content-disposition"]
    assert download.content == preview.content
    partial = client.get("/papers/1/pdf", headers={"Range": "bytes=0-4"})
    assert partial.status_code == 206 and partial.content == b"%PDF-"
    head = client.head("/papers/1/pdf")
    assert head.status_code == 200 and not head.content and int(head.headers["content-length"]) == len(preview.content)
    assert client.get("/papers/1/pdf", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get("/papers/1/text", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.post("/papers/1/process", json={"path": "PRIVATE_SENTINEL"}).status_code == 422
    assert client.get("/stats").json()["chunks_total"] == 0
    assert client.get("/papers/9/pdf").status_code == 404
    assert search.calls == 0
    # Even replacing a catalog file with an equal-length local file cannot bypass its digest.
    path = app.state.library.root / CATALOG_RELATIVE.parent / "fixture-0.pdf"
    path.write_bytes(preview.content[:-1] + b"X")
    assert client.get("/papers/1/pdf").status_code == 409
    assert client.post("/papers/1/process", json={}).status_code == 409


@pytest.mark.parametrize("original_ui", [True], indirect=True)
def test_original_page_can_preview_pdf_as_same_origin_image(original_ui):
    client, _, search = original_ui
    if not client.get("/capabilities").json()["pdf_page_preview"]:
        assert client.get("/papers/1/pdf/preview").status_code == 503
        return
    assert client.get("/papers/1/pdf/preview").json()["page_count"] == 2
    page = client.get("/papers/1/pdf/preview/2")
    assert page.status_code == 200 and page.headers["content-type"] == "image/png"
    assert page.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert client.get("/papers/1/pdf/preview/0").status_code == 422
    assert client.get("/papers/1/pdf/preview/1", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get("/papers/9/pdf/preview").status_code == 404
    assert client.get("/stats").json()["chunks_total"] == 0
    assert search.calls == 0


@pytest.mark.parametrize("original_ui", [True], indirect=True)
def test_explicit_local_process_enables_page_reading_and_keyword_search(original_ui):
    client, _, search = original_ui
    assert client.get("/papers/1/text/search?q=Searchable").status_code == 409
    assert client.post("/papers/1/process", json={}).json()["status"] == "indexed"
    row = client.get("/papers/1").json()
    assert row["status"] == "indexed" and row["has_text"] and row["chunks_count"] >= 2
    text = client.get("/papers/1/text").json()
    assert text["paper_id"] == 1 and text["total_chunks"] == row["chunks_count"]
    assert [page["page"] for page in text["pages"]] == [1, 2]
    assert "Searchable second" in text["pages"][1]["text"]
    assert "Synthetic fixture only" not in text["full_text"]  # Not the metadata abstract.
    hits = client.get("/papers/1/text/search?q=Searchable").json()["hits"]
    assert hits and {hit["page"] for hit in hits} == {2}
    assert client.get("/papers/1/text/search?q=third").json()["hits"] == []
    assert client.get("/stats").json()["chunks_total"] == row["chunks_count"]
    assert client.post("/papers/1/process", json={}).status_code == 200
    assert client.get("/stats").json()["chunks_total"] == row["chunks_count"]
    assert search.calls == 0


@pytest.mark.parametrize("original_ui", [True], indirect=True)
def test_no_text_and_bad_pdf_are_not_indexed(original_ui):
    client, _, search = original_ui
    response = client.post("/papers/2/process", json={})
    assert response.status_code == 422 and response.json()["error_type"] == "needs_ocr"
    response = client.post("/papers/4/process", json={})
    assert response.status_code == 422 and "detail" in response.json()
    for paper_id in (2, 4):
        row = client.get(f"/papers/{paper_id}").json()
        assert row["has_pdf"] and not row["has_text"] and row["status"] != "indexed"
        assert client.get(f"/papers/{paper_id}/text").status_code == 409
    assert client.get("/stats").json()["chunks_total"] == 0
    assert search.calls == 0
