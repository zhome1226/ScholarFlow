from io import BytesIO
import json

import pytest

from paper_title import resolve_title


DOI = "10.1234/fixture.123"


class Response(BytesIO):
    status = 200


def response(body):
    return Response(json.dumps(body).encode())


def test_crossref_title_normalizes_markup_without_triggering_fallback():
    def fetch(req, timeout):
        assert req.full_url == f"https://api.crossref.org/works/{DOI}"
        assert 0 < timeout <= 15
        return response({"message": {"DOI": DOI.upper(), "title": [
            " Example <i>article</i>\nwith CO<sub>2</sub> &amp; water "
        ]}})

    assert resolve_title(f"https://doi.org/{DOI.upper()}", opener=fetch) == "Example article with CO2 & water"


def test_mismatched_crossref_uses_only_datacite_primary_title():
    def fetch(req, timeout):
        if req.host == "api.crossref.org":
            return response({"message": {"DOI": DOI + "a", "title": ["Different publication"]}})
        assert req.full_url == f"https://api.datacite.org/dois/{DOI}"
        return response({"data": {"id": DOI, "attributes": {"doi": DOI, "titles": [
            {"title": "Secondary title", "titleType": "Subtitle"},
            {"title": "Primary title"},
        ]}}})

    assert resolve_title(DOI, opener=fetch) == "Primary title"


@pytest.mark.parametrize("record", [
    {"message": {"DOI": DOI, "title": "invalid title field"}},
    {"message": {"DOI": DOI, "title": ["<i> </i>"]}},
    {"message": {"DOI": DOI + "x", "title": ["Wrong article"]}},
    {"data": {"id": DOI, "attributes": {"doi": DOI + "x", "titles": [{"title": "Wrong article"}]}}},
])
def test_untrusted_title_or_identifier_never_accepted(record):
    with pytest.raises(ValueError, match="^title_not_found$"):
        resolve_title(DOI, opener=lambda req, timeout: response(record))


def test_oversized_metadata_rejected_before_parsing():
    class Large(Response):
        def read(self, size=-1):
            assert 0 < size <= 2 * 1024 * 1024 + 1
            result = json.dumps({"message": {"DOI": DOI, "title": ["Ignored title"]}}).encode()
            return result.ljust(size)

    with pytest.raises(ValueError, match="^title_not_found$"):
        resolve_title(DOI, opener=lambda req, timeout: Large())


def test_lookup_failure_does_not_leak_exception_text():
    def timeout(req, timeout):
        raise TimeoutError("private network details")

    with pytest.raises(ValueError, match="^metadata_unavailable$"):
        resolve_title(DOI, opener=timeout)
