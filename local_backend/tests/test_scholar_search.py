"""Synthetic metadata contract tests; no real interfaces, models or downloads."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import threading

import httpx
import pytest
from pydantic import ValidationError

from mycotoxin_search.models import plan as family_plan
from mycotoxin_search.sources import EUROPEPMC_SEARCH, PUBMED_FETCH, PUBMED_SEARCH, SourceClient
from mycotoxin_search.store import Store
from mycotoxin_search.ui import scholar_search as search_module
from mycotoxin_search.ui.scholar_search import (
    ScholarSearchRequest, ScholarSearchService, SearchError, build_query_plan,
)


def no_boundary(*_args, **_kwargs):
    pytest.fail("Unexpected network/model/key boundary")


def make_service(root, handler):
    return ScholarSearchService(root, client_factory=lambda: httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=False, timeout=1))


def read_run(root, result):
    with sqlite3.connect(Path(root) / "runs" / result["run_id"] / "registry.sqlite") as database:
        values = {key: json.loads(value) for key, value in database.execute("SELECT key,payload FROM kv")}
        requests = database.execute("SELECT kind,status FROM requests").fetchall()
    return values, requests


@pytest.mark.parametrize("body", [
    {}, {"query": " "}, {"query": "DON", "natural_query": "DON"},
    {"query": "x" * 1001}, {"query": "DON", "max_results": 101},
    {"query": "DON", "max_total": 101}, {"query": "DON", "max_results": True},
    {"query": "DON", "api_key": "synthetic-not-a-key"},
])
def test_request_is_strict_and_bounded(body):
    with pytest.raises(ValidationError):
        ScholarSearchRequest.model_validate(body)


@pytest.mark.parametrize("body,code", [
    ({"sources": ["openalex"]}, "unsupported_source"),
    ({"sources": ["europe_pmc", "europepmc"]}, "duplicate_source"),
    ({"author": "Synthetic Author"}, "unsupported_filter"),
    ({"journal": "Synthetic Journal"}, "unsupported_filter"),
    ({"language": "en"}, "unsupported_filter"),
    ({"preprint_sources": ["arxiv"]}, "unsupported_filter"),
])
def test_unsupported_conditions_fail_before_disk_or_network(tmp_path, body, code):
    service = ScholarSearchService(tmp_path, client_factory=no_boundary)
    with pytest.raises(SearchError) as caught:
        service.search(ScholarSearchRequest(query="DON", **body))
    assert caught.value.code == code
    assert not (tmp_path / "runs").exists()


def test_boolean_keyword_input_preserves_input_and_source_expressions():
    text = '"fumonisin B1" AND (metabolism OR biotransformation) NOT adsorption'
    request = ScholarSearchRequest(query=text, sources=["europe_pmc", "pubmed"])
    plan = build_query_plan(request)
    assert plan["original_input"] == text
    assert plan["strategy"] == "portable_boolean"
    assert plan["source_expressions"]["pubmed"] == '(("fumonisin B1"[Title/Abstract] AND ("metabolism"[Title/Abstract] OR "biotransformation"[Title/Abstract])) NOT "adsorption"[Title/Abstract])'
    assert 'TITLE_ABS:"fumonisin B1"' in plan["source_expressions"]["europepmc"]
    assert "(NOT " not in plan["source_expressions"]["pubmed"]
    assert "deoxynivalenol" not in plan["keywords"]
    assert plan["model_calls"] == 0


@pytest.mark.parametrize("value", [
    "DON[Title/Abstract]", "TITLE_ABS:DON", "DON*", "DON?", "DON AND", "AND DON",
    '"DON', "DON (metabolism", "DON OR NOT mice", "NOT mice", "DON NOT NOT mice",
    "(" * 9 + "DON" + ")" * 9, "DON\nmetabolism", "DON\\metabolism",
])
def test_unsupported_boolean_syntax_is_rejected_before_search(value):
    with pytest.raises(SearchError) as caught:
        build_query_plan(ScholarSearchRequest(query=value))
    assert caught.value.code == "unsupported_query_syntax"


def test_arbitrary_english_keywords_are_not_replaced_by_preset():
    plan = build_query_plan(ScholarSearchRequest(query="microplastic oxidation wheat"))
    assert plan["keywords"] == ["microplastic", "oxidation", "wheat"]
    assert "fumonisin" not in str(plan)
    assert "deoxynivalenol" not in str(plan)


def test_chinese_dictionary_plan_keeps_matched_parents_topics_and_extra_words():
    request = ScholarSearchRequest(natural_query="请帮我检索呕吐毒素和伏马毒素B1的代谢物相关文献 wheat", sources=["pubmed"])
    plan = build_query_plan(request)
    assert plan["strategy"] == "deterministic_vocabulary"
    assert {record["id"] for record in plan["concepts"]} == {"DON", "FB1", "metabolism"}
    expression = plan["source_expressions"]["pubmed"]
    assert '"deoxynivalenol"[Title/Abstract]' in expression
    assert '"fumonisin B1"[Title/Abstract]' in expression
    assert '"wheat"[Title/Abstract]' in expression
    assert "aflatoxin" not in expression
    assert plan["original_input"] == request.natural_query


@pytest.mark.parametrize("text,term", [
    ("玉米赤霉烯酮代谢路径综述", "zearalenone"),
    ("赭曲霉毒素A生物转化", "ochratoxin A"),
    ("黄曲霉毒素B1修饰形式", "aflatoxin B1"),
    ("T-2毒素降解", "T-2 toxin"),
    ("masked mycotoxins metabolic pathway reaction steps (bio)transformation modified forms metabolites/metabolism convert/conversion", "mycotoxin"),
])
def test_dictionary_covers_six_parent_vocabulary_without_paid_planning(text, term):
    plan = build_query_plan(ScholarSearchRequest(natural_query=text))
    assert term in plan["keywords"]
    assert plan["dictionary_version"]
    assert plan["model_calls"] == 0
    if "综述" in text:
        assert "review" in plan["keywords"]


@pytest.mark.parametrize("text", [
    "请查找一种未知毒素在玉米中的代谢", "最近三年DON代谢", "DON代谢但排除动物研究",
    "DON metabolism excluding mice", "DON AND metabolism",
])
def test_unknown_or_constrained_natural_language_is_not_silently_dropped(tmp_path, text):
    service = ScholarSearchService(tmp_path, client_factory=no_boundary)
    with pytest.raises(SearchError):
        service.search(ScholarSearchRequest(natural_query=text))
    assert not (tmp_path / "runs").exists()


def test_two_sources_dedup_full_contract_progress_and_auditable_run(
        tmp_path, pubmed_xml, europe_payload):
    seen = []

    def handle(request):
        seen.append(request)
        endpoint = str(request.url.copy_with(query=None))
        if endpoint == PUBMED_SEARCH:
            assert '"fumonisin"[Title/Abstract]' in request.url.params["term"]
            return httpx.Response(200, json={"esearchresult": {"count": "1", "idlist": ["990000001"]}})
        if endpoint == PUBMED_FETCH:
            return httpx.Response(200, content=pubmed_xml)
        assert endpoint == EUROPEPMC_SEARCH
        assert request.url.params["query"] == '(TITLE_ABS:"fumonisin" AND TITLE_ABS:"B1")'
        return httpx.Response(200, json=europe_payload)

    events = []
    result = make_service(tmp_path, handle).search(
        ScholarSearchRequest(query="fumonisin B1", sources=["europe_pmc", "pubmed"], max_results=10), events.append)
    assert result["retrieved_count"] == 2
    assert result["deduplicated_count"] == result["returned_count"] == 1
    assert result["model_calls"] == 0
    assert result["http_attempts"] == len(seen) == 3
    assert result["status"] == "completed"
    hit = result["results"][0]
    required = {"title", "abstract", "authors", "author_affiliations", "year", "journal", "doi", "pmid", "pmcid", "source", "url", "pdf_url", "license", "is_open_access", "citation_count", "domain_score", "in_library", "paper_id", "library_status", "tags"}
    assert required <= hit.keys()
    assert hit["year"] == 2025 and isinstance(hit["year"], int)
    assert hit["domain_score"] == 0 and hit["score_available"] is False
    assert hit["paper_id"] is None and hit["in_library"] is False
    assert hit["source"] == "europe_pmc"
    assert hit["pdf_url"] is None and hit["open_access_status"] == "unknown"
    assert len(hit["origins"]) == 2
    assert all(set(origin) == {"source", "native_id", "query_id"} for origin in hit["origins"])
    assert "raw_ref" not in json.dumps(result)
    assert hit["decision"] == "defer" and hit["reason_code"] == "not_screened"
    assert events == [{"current": 1, "total": 2, "source": "europe_pmc", "source_count": 1},
                      {"current": 2, "total": 2, "source": "pubmed", "source_count": 1}]
    values, requests = read_run(tmp_path, result)
    assert values["query_plan"]["original_input"] == "fumonisin B1"
    assert values["manifest"]["max_attempts"] == 1
    assert len(values["executions"]) == 2
    assert all("raw_ref" in origin for origin in values["papers"][0]["origins"])
    assert requests == [("http", "ok")] * 3
    assert len(list((tmp_path / "runs" / result["run_id"] / "raw").iterdir())) == 3


def test_pagination_reports_total_fetched_eligible_and_truncated_separately(tmp_path):
    cursors = []

    def handle(request):
        cursor = request.url.params["cursorMark"]
        cursors.append(cursor)
        start = 0 if cursor == "*" else 25
        records = [{"source": "MED", "id": str(990000000 + i), "title": f"Synthetic fixture {i}",
                    "abstractText": "Synthetic metadata only", "pubYear": "2025"} for i in range(start, start + 25)]
        return httpx.Response(200, json={"hitCount": 123, "nextCursorMark": "second" if start == 0 else "third", "resultList": {"result": records}})

    result = make_service(tmp_path, handle).search(ScholarSearchRequest(query="DON", max_results=30))
    assert cursors == ["*", "second"]
    assert len(result["results"]) == 30
    row = result["coverage"][0]
    assert row["total_hits"] == 123
    assert row["fetched"] == 50 and row["eligible"] == row["returned"] == 30
    assert row["pages"] == 2 and row["truncated"] is True
    assert result["retrieved_count"] == 50
    assert result["status"] == "completed_with_limits"
    assert result["model_calls"] == 0


@pytest.mark.parametrize("failure", ["429", "503", "transport"])
def test_failures_are_not_zero_results_or_automatic_retries(tmp_path, failure):
    calls = []

    def handle(request):
        calls.append(request)
        if failure == "transport":
            raise httpx.ConnectError("SYNTHETIC_PRIVATE_ERROR", request=request)
        return httpx.Response(int(failure), json={"synthetic": "unavailable"})

    result = make_service(tmp_path, handle).search(ScholarSearchRequest(query="DON"))
    assert len(calls) == result["http_attempts"] == 1
    assert result["status"] == "failed_sources"
    assert result["coverage"][0]["status"] != "complete"
    assert result["errors"] and result["coverage"][0]["truncated"] is True
    assert "SYNTHETIC_PRIVATE_ERROR" not in json.dumps(result)
    values, requests = read_run(tmp_path, result)
    assert len(requests) == 1
    assert "SYNTHETIC_PRIVATE_ERROR" not in json.dumps(values)


def test_real_zero_hits_are_distinct_from_source_failure(tmp_path):
    result = make_service(tmp_path, lambda _: httpx.Response(200, json={"hitCount": 0, "resultList": {"result": []}})).search(ScholarSearchRequest(query="arbitrary fixture"))
    assert result["status"] == "completed"
    assert result["errors"] == [] and result["results"] == []
    assert result["coverage"][0]["total_hits"] == 0
    assert result["coverage"][0]["truncated"] is False


def test_total_cap_does_not_delete_other_retrieved_records(tmp_path, pubmed_xml, europe_payload):
    europe_payload["resultList"]["result"][0]["doi"] = "10.0000/epmc-only-fixture"
    europe_payload["resultList"]["result"][0]["id"] = "990000002"
    europe_payload["resultList"]["result"][0]["pmid"] = "990000002"
    europe_payload["resultList"]["result"][0]["pmcid"] = "PMC990000002"

    def handle(request):
        endpoint = str(request.url.copy_with(query=None))
        if endpoint == PUBMED_SEARCH:
            return httpx.Response(200, json={"esearchresult": {"count": "1", "idlist": ["990000001"]}})
        if endpoint == PUBMED_FETCH:
            return httpx.Response(200, content=pubmed_xml)
        return httpx.Response(200, json=europe_payload)

    result = make_service(tmp_path, handle).search(ScholarSearchRequest(query="fixture", sources=["europe_pmc", "pubmed"], max_total=1))
    assert len(result["results"]) == result["returned_count"] == 1
    assert result["deduplicated_count"] == 2 and result["output_truncated"] is True
    values, _ = read_run(tmp_path, result)
    assert len(values["papers"]) == 2
    assert len(values["executions"]) == 2


def test_deadline_prevents_even_first_network_call(tmp_path, monkeypatch):
    monkeypatch.setattr(search_module, "DEADLINE_SECONDS", 0)
    result = ScholarSearchService(tmp_path, client_factory=no_boundary).search(ScholarSearchRequest(query="fixture"))
    assert result["http_attempts"] == 0 and result["model_calls"] == 0
    assert result["status"] == "failed_sources"
    assert result["coverage"][0]["error_type"] == "SearchDeadlineExceeded"


@pytest.mark.parametrize("same_instance", [True, False])
def test_single_concurrency_across_threads_and_service_instances(tmp_path, same_instance):
    entered, release = threading.Event(), threading.Event()

    def handle(_request):
        entered.set()
        assert release.wait(timeout=5)
        return httpx.Response(200, json={"hitCount": 0, "resultList": {"result": []}})

    first = make_service(tmp_path, handle)
    second = first if same_instance else ScholarSearchService(tmp_path, client_factory=no_boundary)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(first.search, ScholarSearchRequest(query="fixture"))
        assert entered.wait(timeout=5)
        try:
            with pytest.raises(SearchError) as caught:
                second.search(ScholarSearchRequest(query="another fixture"))
            assert caught.value.code == "search_busy" and caught.value.status == 409
        finally:
            release.set()
        assert pending.result(timeout=5)["status"] == "completed"


def test_each_explicit_search_uses_new_dedicated_run(tmp_path):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json={"hitCount": 0, "resultList": {"result": []}})

    service = make_service(tmp_path, handle)
    request = ScholarSearchRequest(query="fixture")
    first, second = service.search(request), service.search(request)
    assert first["run_id"] != second["run_id"]
    assert first["run_id"].startswith("ui-search-")
    assert len(calls) == 2
    assert not (tmp_path / "runs" / "legacy").exists()


def test_explicit_expression_reuses_core_cache_and_refuses_expression_drift(tmp_path, protocol, europe_payload):
    store = Store(tmp_path / "core-cache-only", {"synthetic": True})
    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: (calls.append(request), httpx.Response(200, json=europe_payload))[1])) as client:
        source = SourceClient(store, protocol, client, sleep=lambda _seconds: None, max_attempts=1)
        query = family_plan(protocol)[0]
        first = source.search(query, "europepmc", expression='TITLE_ABS:"different user input"')
        assert first == source.search(query, "europepmc", expression='TITLE_ABS:"different user input"')
        assert len(calls) == store.count("http") == 1
        with pytest.raises(ValueError, match="expression changed"):
            source.search(query, "europepmc", expression='TITLE_ABS:"changed"')
        assert first["expression"] == 'TITLE_ABS:"different user input"'
    store.close()


@pytest.mark.parametrize("attempts,expected", [(None, 2), (1, 1), (2, 2)])
def test_default_core_retry_policy_is_unchanged_and_adapter_can_disable_it(tmp_path, protocol, attempts, expected):
    store = Store(tmp_path, {"synthetic": True})
    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: (calls.append(request), httpx.Response(429))[1])) as client:
        kwargs = {} if attempts is None else {"max_attempts": attempts}
        source = SourceClient(store, protocol, client, sleep=lambda _seconds: None, **kwargs)
        result = source.search(family_plan(protocol)[0], "europepmc")
        assert result["status"] == "rate_limited"
        assert len(calls) == store.count("http") == expected
    store.close()
