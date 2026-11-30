from __future__ import annotations

import json
import re
import time
from typing import Callable

from defusedxml import ElementTree as ET
import httpx

from .control import RunStopped, StopCheck, check_stopped
from .models import Origin, Paper, Protocol, Query, compile_query, digest, normalize_doi
from .store import Store
from .native_http import NativePublicTransport, NativeTlsError

PUBMED_SEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
PUBMED_FETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
EUROPEPMC_SEARCH = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
ALLOWED = {PUBMED_SEARCH, PUBMED_FETCH, EUROPEPMC_SEARCH}


class SourceRateLimited(RuntimeError):
    pass


class SourceUnavailable(RuntimeError):
    pass


def text(node) -> str:
    return " ".join("".join(node.itertext()).split()) if node is not None else ""


def plain_abstract(value: str) -> str:
    # Europe PMC emits XML-like inline markup. Do not execute HTML or fetch entities.
    from html import unescape
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", value)).split())


def pubmed_papers(body: bytes, query_id: str, raw_ref: str) -> list[Paper]:
    root = ET.fromstring(body)
    out = []
    for article in root.findall(".//PubmedArticle"):
        pmid = text(article.find("./MedlineCitation/PMID"))
        entry = article.find("./MedlineCitation/Article")
        if entry is None:
            raise ValueError("PubMed missing Article")
        ids = {x.attrib.get("IdType"): text(x) for x in article.findall("./PubmedData/ArticleIdList/ArticleId")}
        abstract = []
        for part in entry.findall("./Abstract/AbstractText"):
            label = part.attrib.get("Label", "")
            abstract.append((label + ": " if label else "") + text(part))
        authors = []
        for author in entry.findall("./AuthorList/Author"):
            name = " ".join(filter(None, [text(author.find("LastName")), text(author.find("ForeName"))]))
            authors.append(name or text(author.find("CollectiveName")))
        year = text(entry.find("./Journal/JournalIssue/PubDate/Year"))
        if not year:
            match = re.search(r"\b\d{4}\b", text(entry.find("./Journal/JournalIssue/PubDate/MedlineDate")))
            year = match.group() if match else ""
        doi = ids.get("doi") or next((text(x) for x in entry.findall("./ELocationID") if x.attrib.get("EIdType") == "doi"), "")
        out.append(Paper(title=text(entry.find("ArticleTitle")), abstract="\n".join(abstract),
                         doi=normalize_doi(doi), pmid=pmid or None, pmcid=ids.get("pmc"), year=year,
                         journal=text(entry.find("./Journal/Title")), authors=[a for a in authors if a],
                         origins=[Origin(source="pubmed", native_id=pmid, query_id=query_id, raw_ref=raw_ref)]))
    for article in root.findall(".//PubmedBookArticle"):
        entry = article.find("BookDocument")
        if entry is None:
            raise ValueError("PubMed missing BookDocument")
        pmid = text(entry.find("PMID"))
        ids = {x.attrib.get("IdType"): text(x) for x in entry.findall("./ArticleIdList/ArticleId")}
        out.append(Paper(title=text(entry.find("ArticleTitle")) or text(entry.find("./Book/BookTitle")),
            abstract="\n".join(text(x) for x in entry.findall("./Abstract/AbstractText")),
            pmid=pmid or None, doi=normalize_doi(ids.get("doi")), pmcid=ids.get("pmc"),
            year=text(entry.find("./Book/PubDate/Year")),
            origins=[Origin(source="pubmed", native_id=pmid, query_id=query_id, raw_ref=raw_ref)]))
    return out


def europepmc_papers(payload: dict, query_id: str, raw_ref: str) -> list[Paper]:
    if any(not x.get("id") or not x.get("source") for x in payload.get("resultList", {}).get("result", [])):
        raise ValueError("Europe PMC missing source/native identifier")
    return [Paper(title=plain_abstract(x.get("title", "")), abstract=plain_abstract(x.get("abstractText", "")),
                  doi=normalize_doi(x.get("doi")), pmid=x.get("pmid") or (x.get("id") if x.get("source") == "MED" else None),
                  pmcid=x.get("pmcid"), year=str(x.get("pubYear") or ""),
                  journal=x.get("journalInfo", {}).get("journal", {}).get("title", ""),
                  authors=([a["fullName"] for a in x.get("authorList", {}).get("author", []) if a.get("fullName")]
                           or ([x.get("authorString")] if x.get("authorString") else [])),
                  origins=[Origin(source="europepmc", native_id=f'{x.get("source", "")}:{x.get("id", "")}', query_id=query_id, raw_ref=raw_ref)])
            for x in payload.get("resultList", {}).get("result", [])]


class SourceClient:
    def __init__(self, store: Store, protocol: Protocol, client: httpx.Client | None = None,
                 sleep: Callable = time.sleep, transport: str = "httpx",
                 stop_check: StopCheck | None = None, max_attempts: int = 2):
        if max_attempts not in (1, 2):
            raise ValueError("Public HTTP attempts must be 1 or 2")
        self.store, self.protocol = store, protocol
        self.stop_check = stop_check
        self.max_attempts = max_attempts
        self.client = client or httpx.Client(timeout=30, follow_redirects=False,
            transport=NativePublicTransport() if transport == "curl" else None,
            headers={"User-Agent": "MycotoxinSearch/0.1 (bounded academic metadata pilot)"})
        self.owned = client is None
        self.sleep = sleep
        self.last_request = 0.0

    def close(self):
        if self.owned:
            self.client.close()

    def fetch(self, url: str, params: dict, suffix: str) -> tuple[bytes, str]:
        check_stopped(self.stop_check)
        if url not in ALLOWED or any(k.lower() in {"api_key", "key", "token"} for k in params):
            raise ValueError("Source URL/credential parameters not allowed")
        key = digest({"url": url, "params": params})
        cached = self.store.cached_http(key)
        if cached:
            return self.store.read_artifact(cached), cached
        # Every network attempt is durably reserved. No SDK/transport automatic retries.
        last_error = None
        for attempt in range(self.max_attempts):
            delay = 0.4 - (time.monotonic() - self.last_request)
            if delay > 0:
                self.sleep(delay)
            check_stopped(self.stop_check)
            request_id = self.store.reserve("http", self.protocol.max_http_requests, key)
            try:
                self.last_request = time.monotonic()
                response = self.client.get(url, params=params)
                ref = self.store.archive(response.content, suffix)
                request_record = {"url": url, "params": params, "status_code": response.status_code,
                                  "raw_ref": ref, "request_id": request_id}
                self.store.put(f"request.{request_id}", request_record)
                if response.status_code == 429 or response.status_code >= 500:
                    self.store.finish(request_id, "rate_limited" if response.status_code == 429 else "server_error", ref)
                    last_error = SourceRateLimited() if response.status_code == 429 else SourceUnavailable()
                    if attempt + 1 < self.max_attempts:
                        self.sleep(1)
                        continue
                    raise last_error
                response.raise_for_status()
                self.store.finish(request_id, "ok", ref)
                return response.content, ref
            except RunStopped:
                # Preserve an unknown in-flight request rather than labelling a
                # user pause as a source failure.
                raise
            except NativeTlsError:
                self.store.finish(request_id, "tls_error")
                raise  # Certificate failures are not automatically retried or bypassed.
            except httpx.TransportError as exc:
                self.store.finish(request_id, type(exc).__name__)
                last_error = exc
                if attempt + 1 < self.max_attempts:
                    self.sleep(1)
                    continue
                raise
            except (SourceRateLimited, SourceUnavailable):
                raise
            except Exception:
                # Archive is retained. Never persist exception strings containing URLs/credentials.
                self.store.finish(request_id, "failed")
                raise
        raise last_error or RuntimeError("source_failed")

    def search(self, query: Query, source: str, *, expression: str | None = None) -> dict:
        """Fetch bounded pages, optionally using an adapter-validated expression.

        The default query-family compiler and HTTP retry policy remain unchanged.
        A caller supplying an expression must include it in its run signature.
        """
        check_stopped(self.stop_check)
        if expression is not None and (not isinstance(expression, str) or not expression.strip() or len(expression) > 12000):
            raise ValueError("Invalid explicit source expression")
        execution_key = f"execution.{query.query_id}.{source}"
        previous = self.store.get(execution_key)
        if previous is not None:
            if expression is not None and previous.get("expression") != expression:
                raise ValueError("Source expression changed; use a new query ID or run")
            return previous
        expression = expression if expression is not None else compile_query(query, self.protocol, source)
        result = {"query_id": query.query_id, "source": source, "expression": expression,
                  "status": "complete", "total_hits": None, "truncated": False,
                  "records": [], "raw_refs": [], "warnings": [], "pages": 0}
        try:
            cursor = "*"
            for page in range(self.protocol.max_pages_per_query):
                check_stopped(self.stop_check)
                if source == "pubmed":
                    offset = page * self.protocol.page_size
                    if offset >= 9999:
                        result["truncated"] = True
                        break
                    body, ref = self.fetch(PUBMED_SEARCH, {"db": "pubmed", "term": expression,
                        "retmode": "json", "retmax": self.protocol.page_size, "retstart": offset,
                        "tool": "mycotoxin_search"}, "json")
                    result["raw_refs"].append(ref)
                    payload = json.loads(body)["esearchresult"]
                    if payload.get("ERROR"):
                        raise ValueError("PubMed query error")
                    result["warnings"].append({"translation": payload.get("querytranslation", ""),
                        "warninglist": payload.get("warninglist", {}), "errorlist": payload.get("errorlist", {})})
                    result["total_hits"] = int(payload["count"])
                    ids = payload.get("idlist", [])
                    if not ids:
                        break
                    body, ref = self.fetch(PUBMED_FETCH, {"db": "pubmed", "id": ",".join(ids), "retmode": "xml", "tool": "mycotoxin_search"}, "xml")
                    result["raw_refs"].append(ref)
                    papers = pubmed_papers(body, query.query_id, ref)
                    if {p.pmid for p in papers} != set(ids):
                        raise ValueError("PubMed fetch did not return all requested IDs")
                else:
                    body, ref = self.fetch(EUROPEPMC_SEARCH, {"query": expression, "format": "json",
                        "resultType": "core", "pageSize": self.protocol.page_size, "cursorMark": cursor}, "json")
                    result["raw_refs"].append(ref)
                    payload = json.loads(body)
                    if "hitCount" not in payload:
                        raise ValueError("Europe PMC missing hitCount")
                    result["total_hits"] = int(payload["hitCount"])
                    papers = europepmc_papers(payload, query.query_id, ref)
                    next_cursor = payload.get("nextCursorMark")
                result["records"].extend(p.model_dump() for p in papers)
                result["pages"] += 1
                if not papers or len(result["records"]) >= result["total_hits"]:
                    break
                if source == "europepmc":
                    if not next_cursor or next_cursor == cursor:
                        break
                    cursor = next_cursor
            result["truncated"] = result["total_hits"] is not None and len(result["records"]) < result["total_hits"]
            if result["truncated"]:
                result["stop_reason"] = "scan_depth_reached"
        except RunStopped:
            # Do not cache a failed/complete execution for a paused query. On
            # resume, successful page responses are reused from the raw cache.
            raise
        except Exception as exc:
            result["status"] = ("budget_exhausted" if type(exc).__name__ == "BudgetExceeded" else
                                "rate_limited" if isinstance(exc, SourceRateLimited) else "failed")
            result["error_type"] = type(exc).__name__
            result["truncated"] = True
        self.store.put(execution_key, result)
        return result
