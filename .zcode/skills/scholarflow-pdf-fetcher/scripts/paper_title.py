"""Resolve a missing title using only public DOI registration metadata."""
from __future__ import annotations

from html.parser import HTMLParser
from http.client import HTTPException
import json
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

from publisher_api import normalize_doi


_LIMIT = 2 * 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class _TitleParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            raise ValueError("unusable_title")
        if tag in {"br", "p", "jats:p"}:
            self.parts.append(" ")

    def handle_data(self, data):
        self.parts.append(data)


def _extract(payload, doi, source):
    if source == "crossref":
        work = payload["message"]
        identifiers = [work["DOI"]]
        titles = work["title"]
    else:
        work = payload["data"]["attributes"]
        identifiers = [payload["data"]["id"], work.get("doi", doi)]
        titles = [item["title"] for item in work["titles"] if not item.get("titleType")]
    if any(not isinstance(value, str) or normalize_doi(value) != doi for value in identifiers):
        raise ValueError("wrong_doi")
    if not isinstance(titles, list) or not titles or not isinstance(titles[0], str) or len(titles[0]) > 4096:
        raise ValueError("unusable_title")
    parser = _TitleParser()
    parser.feed(titles[0])
    parser.close()
    title = " ".join("".join(parser.parts).split())
    if not title.isprintable() or len(title) > 500 or sum(c.isalnum() for c in title) < 5:
        raise ValueError("unusable_title")
    return title


def resolve_title(doi: str, *, opener=None) -> str:
    """Return a matching title or a stable error code; never echo remote errors."""
    doi = normalize_doi(doi)
    fetch = opener or build_opener(_NoRedirect()).open
    unavailable = False
    for source, base in (("crossref", "https://api.crossref.org/works/"),
                         ("datacite", "https://api.datacite.org/dois/")):
        req = Request(base + quote(doi, safe="/"), headers={
            "Accept": "application/json", "User-Agent": "ScholarFlow-PDF-Fetcher/1.0",
        })
        try:
            with fetch(req, timeout=10) as response:
                if response.status != 200:
                    unavailable |= response.status != 404
                    continue
                raw = response.read(_LIMIT + 1)
        except HTTPError as exc:
            unavailable |= exc.code != 404
            exc.close()
            continue
        except (OSError, HTTPException):
            unavailable = True
            continue
        if len(raw) > _LIMIT:
            continue
        try:
            return _extract(json.loads(raw), doi, source)
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError, AssertionError):
            # An invalid or mismatched registration can never supply a title.
            continue
    raise ValueError("metadata_unavailable" if unavailable else "title_not_found")
