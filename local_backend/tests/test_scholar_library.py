"""Offline metadata-library tests; never touch real runs, keys or PDFs."""
from __future__ import annotations

import csv
from io import StringIO
import json
from pathlib import Path
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from mycotoxin_search.ui.scholar_library import LibraryError, ScholarLibrary
from mycotoxin_search.ui.settings import SEED_RELATIVE


def record(index=1, **changes):
    return {"title": f"Synthetic fixture {index}", "abstract": "Fixture abstract only.",
            "doi": f"10.9999/library-fixture-{index}", "pmid": str(9000000 + index),
            "year": "2025", "journal": "Synthetic Journal", "authors": ["Fixture Author"],
            "origins": [{"source": "europepmc", "native_id": f"MED:{9000000 + index}",
                         "query_id": "fixture.metabolism", "raw_ref": "private/should-not-escape.json"}],
            "screening": {"decision": "include", "reason_code": "modified_form", "rationale": "Fixture reason.",
                          "evidence_quote": "Fixture abstract", "basis": "title_abstract"},
            "source_run": r"D:\private\history", **changes}


@pytest.fixture
def seeded_root(tmp_path):
    root = tmp_path / "synthetic-project"
    seed = root / SEED_RELATIVE
    seed.parent.mkdir(parents=True)
    seed.write_text("".join(json.dumps(record(index)) + "\n" for index in range(100)), encoding="utf-8")
    return root


def test_local_seed_pagination_is_idempotent_and_preserves_stable_ids(seeded_root):
    library = ScholarLibrary(seeded_root)
    first = library.list()
    second = library.list(offset=50)
    assert first["total"] == second["total"] == 100
    assert len(first["papers"]) == len(second["papers"]) == 50
    assert [p["id"] for p in first["papers"] + second["papers"]] == list(range(1, 101))
    assert library.list(offset=100)["papers"] == []
    first_id = first["papers"][0]["id"]
    extra = library.import_paper(record(1000))
    assert extra["paper_id"] == 101
    # Initialization on a fresh instance does not re-seed, overwrite, or reset IDs.
    restarted = ScholarLibrary(seeded_root)
    restarted.initialize()
    assert restarted.list()["total"] == 101
    assert restarted.get(first_id)["title"] == "Synthetic fixture 0"
    assert restarted.get(101)["doi"] == "10.9999/library-fixture-1000"
    with sqlite3.connect(restarted.path) as db:
        assert len(db.execute("SELECT value FROM library_meta WHERE key='local_seed'").fetchone()[0]) == 64


def test_metadata_only_fields_are_honest_and_paths_never_escape(seeded_root):
    library = ScholarLibrary(seeded_root)
    paper = library.list()["papers"][0]
    assert paper["year"] == 2025 and isinstance(paper["id"], int)
    assert paper["status"] == "metadata_only" and paper["domain_score"] == 0
    assert paper["score_available"] is False
    assert paper["local_pdf_path"] is paper["local_text_path"] is None
    assert paper["reaction_evidence_confirmed"] is False and paper["fulltext_acquired"] is False
    assert paper["screening"]["decision"] == "include"
    assert paper["screening_basis"] == "title_abstract_only"
    assert paper["source_run"] == "local_seed"
    assert "raw_ref" not in json.dumps(paper) and "private" not in json.dumps(paper)
    assert json.loads(paper["authors_json"]) == ["Fixture Author"]
    malicious = record(1001, status="indexed", domain_score=0.99,
                       local_pdf_path=r"C:\private\document.pdf", local_text_path="/private/document.txt",
                       fulltext_acquired=True, reaction_evidence_confirmed=True, score_available=True)
    imported = library.import_paper(malicious)
    result = library.get(imported["paper_id"])
    assert result["status"] == "metadata_only" and not result["score_available"]
    assert result["local_pdf_path"] is result["local_text_path"] is None
    assert result["source_run"] == ""
    assert library.stats() == {"papers_total": 101, "chunks_total": 0,
                               "paper_status": [{"status": "metadata_only", "count": 101}]}


def test_normalized_identity_supplements_metadata_without_duplicate(tmp_path):
    library = ScholarLibrary(tmp_path)
    initial = record(1, doi="HTTPS://DOI.ORG/10.9999/LIBRARY-FIXTURE-1", pmcid="1234", abstract="", authors=[])
    first = library.import_paper(initial)
    second = library.import_paper(record(1, pmcid="PMC1234", authors=["Another Author"]))
    assert first["paper_id"] == second["paper_id"]
    assert library.list()["total"] == 1
    result = library.get(first["paper_id"])
    assert result["doi"] == "10.9999/library-fixture-1"
    assert result["pmcid"] == "PMC1234" and result["abstract"] == "Fixture abstract only."
    assert result["authors"] == ["Another Author"]


def test_identifier_bridge_and_inconsistent_primary_identifier_are_rejected(tmp_path):
    library = ScholarLibrary(tmp_path)
    a = library.import_paper(record(1))
    b = library.import_paper(record(2))
    for conflicting in (record(1, pmid="9000002"), record(1, pmid="9000999")):
        with pytest.raises(LibraryError) as caught:
            library.import_paper(conflicting)
        assert caught.value.code == "identifier_conflict" and caught.value.status == 409
    assert library.list()["total"] == 2
    assert library.get(a["paper_id"])["pmid"] == "9000001"
    assert library.get(b["paper_id"])["pmid"] == "9000002"
    matched = library.match_hits([record(1, pmid="9000002")])[0]
    assert matched["in_library"] is False and matched["library_conflict"] is True


def test_same_title_without_identity_does_not_merge_and_native_identity_does(tmp_path):
    library = ScholarLibrary(tmp_path)
    anonymous = {"title": "Identical fixture title"}
    a = library.import_paper(anonymous)
    b = library.import_paper(anonymous)
    assert a["paper_id"] != b["paper_id"]
    assert library.match_hits([anonymous])[0]["in_library"] is False
    native = {"title": "Native fixture", "origins": [{"source": "fixture", "native_id": "same-id", "query_id": "one"}]}
    c = library.import_paper(native)
    d = library.import_paper(native | {"origins": [{"source": "fixture", "native_id": "same-id", "query_id": "two"}]})
    assert c["paper_id"] == d["paper_id"]
    assert len(library.get(c["paper_id"])["origins"]) == 2


def test_metadata_discrepancy_preserves_original_and_records_conflict(tmp_path):
    library = ScholarLibrary(tmp_path)
    first = library.import_paper(record(1))
    library.import_paper(record(1, title="Different submitted title", year=2024, journal="Other Journal"))
    paper = library.get(first["paper_id"])
    assert paper["title"] == "Synthetic fixture 1" and paper["year"] == 2025
    assert set(paper["conflicts"]) == {"metadata_discrepancy:title", "metadata_discrepancy:year", "metadata_discrepancy:journal"}


def test_imported_ungrounded_screening_quote_is_not_promoted_to_evidence(tmp_path):
    library = ScholarLibrary(tmp_path)
    for index, quote in enumerate(("invented fixture quote", "")):
        raw = record(index, screening={"decision": "include", "reason_code": "modified_form",
                                      "rationale": "Submitted claim.", "evidence_quote": quote})
        result = library.import_paper(raw)
        screening = library.get(result["paper_id"])["screening"]
        assert screening["decision"] == "defer" and screening["reason_code"] == "ungrounded_quote"
        assert screening["evidence_quote"] == "" and screening["basis"] == "local_guard"


def test_flat_screening_provenance_is_normalized_without_losing_basis(tmp_path):
    library = ScholarLibrary(tmp_path)
    result = library.import_paper(record(1, screening=None, decision="include", reason_code="modified_form",
                                        rationale="Flat submitted reason.", evidence_quote="Fixture abstract", basis="title_abstract"))
    screening = library.get(result["paper_id"])["screening"]
    assert screening == {"decision": "include", "reason_code": "modified_form", "rationale": "Flat submitted reason.",
                         "evidence_quote": "Fixture abstract", "basis": "title_abstract"}


def test_match_hits_returns_stable_numeric_ids_without_mutating_input(tmp_path):
    library = ScholarLibrary(tmp_path)
    first = library.import_paper(record(1))
    hit = record(1) | {"in_library": False, "paper_id": None, "custom_public_field": "kept"}
    matched = library.match_hits([hit, record(2)])
    assert matched[0]["in_library"] is True and matched[0]["paper_id"] == first["paper_id"]
    assert matched[0]["library_status"] == "metadata_only" and matched[0]["custom_public_field"] == "kept"
    assert matched[1]["in_library"] is False and matched[1]["paper_id"] is None
    assert hit["in_library"] is False and hit["paper_id"] is None


def test_batch_partial_failures_are_reported_without_faking_success(tmp_path):
    library = ScholarLibrary(tmp_path)
    result = library.import_batch([record(1), {"title": ""}, record(2)])
    assert result["total"] == 3 and result["success_count"] == 2 and result["failed_count"] == 1
    assert result["results"][1]["success"] is False
    assert library.list()["total"] == 2
    for batch in ([], [record()] * 101, "not-a-list"):
        with pytest.raises(LibraryError):
            library.import_batch(batch)


@pytest.mark.parametrize("changes", [
    {"title": ""}, {"title": "x" * 3001}, {"title": 42}, {"abstract": "x" * 100001},
    {"doi": "not-a-doi"}, {"pmid": "wrong"}, {"pmcid": "PMC-no"}, {"year": True}, {"year": "recent"},
    {"authors": "string-not-list"}, {"authors_json": "not-json", "authors": None},
    {"url": "file:///private/document"}, {"pdf_url": "javascript:alert(1)"}, {"url": "https://user:password@example.invalid/a"},
    {"origins": "not-a-list"}, {"screening": {"decision": "confirmed"}},
])
def test_invalid_metadata_is_rejected_without_echoing_sensitive_fields(tmp_path, changes):
    library = ScholarLibrary(tmp_path)
    with pytest.raises(LibraryError) as caught:
        library.import_paper(record(**changes))
    assert "password" not in str(caught.value) and "private" not in str(caught.value)


@pytest.mark.parametrize("limit,offset", [(0, 0), (101, 0), (50, -1), (50, 1000001), (True, 0), (50, "0")])
def test_invalid_pagination_does_not_initialize_db(tmp_path, limit, offset):
    library = ScholarLibrary(tmp_path)
    with pytest.raises(LibraryError):
        library.list(limit, offset)
    assert not library.path.exists()


def test_three_exports_include_every_record_and_protect_csv_formulas(seeded_root):
    library = ScholarLibrary(seeded_root)
    library.import_paper(record(1000, title="=SYNTHETIC_FORMULA_FIXTURE", authors=["@fixture"],
                                abstract="Line one\nER  - attempted RIS field"))
    content, media = library.export("jsonl")
    rows = [json.loads(line) for line in content.decode().splitlines()]
    assert len(rows) == 101 and media == "application/x-ndjson"
    assert all(row["status"] == "metadata_only" for row in rows)
    assert "private" not in content.decode() and "raw_ref" not in content.decode()
    content, media = library.export("csv")
    rows = list(csv.DictReader(StringIO(content.decode("utf-8-sig"))))
    assert len(rows) == 101 and media.startswith("text/csv")
    assert rows[-1]["title"].startswith("'=") and rows[-1]["authors"].startswith("'@")
    content, media = library.export("ris")
    assert content.decode().count("TY  - JOUR\n") == 101
    assert content.decode().count("\nER  - \n") == 101
    assert "AB  - Line one ER  - attempted RIS field" in content.decode()
    assert media == "application/x-research-info-systems"
    with pytest.raises(LibraryError):
        library.export("pdf")


def test_concurrent_import_is_one_stable_record(tmp_path):
    library = ScholarLibrary(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as executor:
        ids = list(executor.map(lambda _: library.import_paper(record(1))["paper_id"], range(12)))
    assert len(set(ids)) == 1 and library.list()["total"] == 1
    # Independent instance connections obey the same unique identity transaction.
    other = ScholarLibrary(tmp_path)
    assert other.import_paper(record(1))["paper_id"] == ids[0]


def test_seed_read_only_and_new_documents_not_overwritten(seeded_root):
    seed = seeded_root / SEED_RELATIVE
    original = seed.read_bytes()
    library = ScholarLibrary(seeded_root)
    library.initialize()
    library.import_paper(record(1000))
    assert seed.read_bytes() == original
    assert not (seeded_root / "runs").exists()


def test_initialized_empty_library_does_not_later_seed(tmp_path):
    assert ScholarLibrary(tmp_path).list()["total"] == 0
    seed = tmp_path / SEED_RELATIVE
    seed.parent.mkdir(parents=True)
    seed.write_text(json.dumps(record(1)) + "\n", encoding="utf-8")
    assert ScholarLibrary(tmp_path).list()["total"] == 0


def test_imported_search_provenance_survives_get_and_all_exports(tmp_path):
    library = ScholarLibrary(tmp_path)
    run_id = "ui-search-" + "abcdef0123456789" * 2
    raw = record(1, run_id=run_id, conflicts=["fixture-source-discrepancy"])
    imported = library.import_paper(raw)
    paper = library.get(imported["paper_id"])
    assert paper["source_run"] == run_id
    assert paper["origins"] == [{"source": "europepmc", "native_id": "MED:9000001", "query_id": "fixture.metabolism"}]
    assert paper["conflicts"] == ["fixture-source-discrepancy"]
    for format in ("csv", "ris", "jsonl"):
        content, _ = library.export(format)
        text = content.decode("utf-8-sig")
        assert run_id in text and "fixture.metabolism" in text
        assert "fixture-source-discrepancy" in text
        assert "private" not in text and "raw_ref" not in text
    # A duplicate keeps the already stored provenance rather than overwriting it.
    library.import_batch([raw])
    assert library.get(imported["paper_id"])["source_run"] == run_id
    second_run = "ui-search-" + "fedcba9876543210" * 2
    library.import_paper(raw | {"run_id": second_run})
    assert library.get(imported["paper_id"])["source_runs"] == [run_id, second_run]
    assert library.get(imported["paper_id"])["source_run"] == run_id
    assert library.list()["total"] == 1


@pytest.mark.parametrize("run_id", [
    r"D:\private\must-not-return", "../../private/must-not-return", "ui-search-ABCDEF0123456789ABCDEF0123456789",
    "ui-search-short", "unrelated-run", 12,
])
def test_invalid_run_labels_and_paths_are_not_saved_or_returned(tmp_path, run_id):
    library = ScholarLibrary(tmp_path)
    imported = library.import_paper(record(1, run_id=run_id, source_run=r"C:\private\must-not-return"))
    paper = library.get(imported["paper_id"])
    assert paper["source_run"] == "" and "run_id" not in paper
    content, _ = library.export("jsonl")
    assert "must-not-return" not in content.decode() and "private" not in content.decode()


def test_bad_seed_rolls_back_imports_and_does_not_mark_complete(tmp_path):
    seed = tmp_path / "seed.jsonl"
    seed.write_text(json.dumps(record(1)) + "\n" + json.dumps({"title": ""}) + "\n", encoding="utf-8")
    library = ScholarLibrary(tmp_path, seed_path=seed)
    with pytest.raises(LibraryError):
        library.initialize()
    with sqlite3.connect(library.path) as db:
        assert db.execute("SELECT count(*) FROM library_papers").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM library_meta").fetchone()[0] == 0


def test_missing_paper_and_empty_stats_are_honest(tmp_path):
    library = ScholarLibrary(tmp_path)
    assert library.get(1) is None
    assert library.stats() == {"papers_total": 0, "chunks_total": 0, "paper_status": []}
    for paper_id in (0, -1, True, "1"):
        with pytest.raises(LibraryError):
            library.get(paper_id)
