"""Invented source responses; no live bibliographic records are used."""
import pytest

from mycotoxin_search.models import Protocol


@pytest.fixture
def protocol():
    return Protocol.model_validate({
        "protocol_id": "synthetic-test-only", "version": "1", "start_date": "1900-01-01", "end_date": "2026-01-01",
        "toxins": [{"id": "FB1", "names": ["fumonisin B1"]}],
        "families": [{"id": "metabolism", "terms": ["metabolism", "metabolite"]}],
        "sources": ["pubmed", "europepmc"], "page_size": 2, "max_pages_per_query": 1,
        "max_queries": 1, "max_http_requests": 8, "max_model_calls": 0,
        "criteria": "Synthetic fixtures only: test software behaviour, not scientific findings."
    })


@pytest.fixture
def pubmed_xml():
    return b'''<PubmedArticleSet><PubmedArticle><MedlineCitation><PMID>990000001</PMID><Article>
      <ArticleTitle>Synthetic <i>fumonisin</i> fixture</ArticleTitle>
      <Abstract><AbstractText Label="RESULTS">Synthetic metabolism abstract for software tests only.</AbstractText></Abstract>
      <Journal><Title>Fixture Journal</Title><JournalIssue><PubDate><Year>2025</Year></PubDate></JournalIssue></Journal>
      <AuthorList><Author><LastName>Fixture</LastName><ForeName>Author</ForeName></Author></AuthorList>
      </Article></MedlineCitation><PubmedData><ArticleIdList>
      <ArticleId IdType="doi">10.0000/fixture-only</ArticleId><ArticleId IdType="pmc">PMC990000001</ArticleId>
      </ArticleIdList></PubmedData></PubmedArticle></PubmedArticleSet>'''


@pytest.fixture
def europe_payload():
    return {"hitCount": 1, "resultList": {"result": [{"source": "MED", "id": "990000001", "pmid": "990000001",
        "doi": "https://doi.org/10.0000/FIXTURE-ONLY", "pmcid": "PMC990000001",
        "title": "Synthetic fumonisin fixture", "abstractText": "<p>Synthetic metabolism abstract for software tests only.</p>",
        "pubYear": "2025", "journalInfo": {"journal": {"title": "Fixture Journal"}}}]}}
