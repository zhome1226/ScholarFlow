from __future__ import annotations

from datetime import date
from hashlib import sha256
import json
from typing import Literal
from urllib.parse import unquote

from pydantic import BaseModel, ConfigDict, Field, model_validator


def digest(value: object) -> str:
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Entity(StrictModel):
    id: str = Field(min_length=1)
    names: list[str] = Field(min_length=1)


class Family(StrictModel):
    id: str = Field(min_length=1)
    terms: list[str] = Field(min_length=1)


class Protocol(StrictModel):
    protocol_id: str
    version: str
    start_date: date
    end_date: date
    toxins: list[Entity] = Field(min_length=1)
    families: list[Family] = Field(min_length=1)
    sources: list[Literal["pubmed", "europepmc"]] = Field(min_length=1)
    page_size: int = Field(default=5, ge=1, le=100)
    max_pages_per_query: int = Field(default=1, ge=1, le=10)
    max_queries: int = Field(default=4, ge=1, le=100)
    max_http_requests: int = Field(default=16, ge=1, le=1000)
    max_model_calls: int = Field(default=3, ge=0, le=100)
    max_model_input_chars: int = Field(default=12000, ge=1000, le=20000)
    max_model_output_tokens: int = Field(default=768, ge=256, le=2048)
    criteria: str = Field(min_length=20)

    @model_validator(mode="after")
    def coherent(self):
        if self.start_date > self.end_date:
            raise ValueError("Invalid date interval")
        for items in (self.toxins, self.families):
            if len({x.id for x in items}) != len(items):
                raise ValueError("Duplicate concept IDs")
        if len(set(self.sources)) != len(self.sources):
            raise ValueError("Duplicate sources")
        if len(self.toxins) * len(self.families) > self.max_queries:
            raise ValueError("Query family product exceeds max_queries; narrow protocol explicitly")
        for term in [s for x in self.toxins for s in x.names] + [s for x in self.families for s in x.terms]:
            if not term.strip() or any(c in term for c in ('"', '\n', '\r', '[', ']', ':')):
                raise ValueError("Unsafe query term syntax")
        return self


class Query(StrictModel):
    query_id: str
    toxin_id: str
    family_id: str
    names: list[str]
    terms: list[str]


class Origin(StrictModel):
    source: str
    native_id: str = Field(min_length=1)
    query_id: str
    raw_ref: str


class Paper(StrictModel):
    paper_id: str = ""
    title: str = Field(min_length=1)
    abstract: str = ""
    doi: str | None = None
    pmid: str | None = None
    pmcid: str | None = None
    year: str = ""
    journal: str = ""
    authors: list[str] = Field(default_factory=list)
    origins: list[Origin] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)


Reason = Literal[
    "relevant_transformation", "modified_form", "background_review", "out_of_scope",
    "insufficient_evidence", "missing_abstract", "not_screened", "budget_exhausted",
    "model_error", "invalid_model_output", "ungrounded_quote", "input_too_long",
]


class Decision(StrictModel):
    decision: Literal["include", "exclude", "defer"]
    reason_code: Reason
    rationale: str = Field(min_length=1, max_length=1500)
    evidence_quote: str = Field(default="", max_length=1000)
    basis: Literal["title_abstract", "local_guard"] = "title_abstract"

    @model_validator(mode="after")
    def consistent(self):
        if self.decision == "include" and self.reason_code not in {"relevant_transformation", "modified_form", "background_review"}:
            raise ValueError("Include/reason contradiction")
        if self.decision == "exclude" and self.reason_code != "out_of_scope":
            raise ValueError("Exclude/reason contradiction")
        return self


def normalize_doi(value: str | None) -> str | None:
    import re
    if not value:
        return None
    normalized = unquote(value.strip()).lower()
    normalized = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", normalized)
    return normalized if re.fullmatch(r"10\.\d{4,9}/\S+", normalized) else None


def plan(protocol: Protocol) -> list[Query]:
    return [Query(query_id=f"{t.id}.{f.id}", toxin_id=t.id, family_id=f.id, names=t.names, terms=f.terms)
            for t in protocol.toxins for f in protocol.families]


def compile_query(query: Query, protocol: Protocol, source: str) -> str:
    field = "[Title/Abstract]" if source == "pubmed" else ""
    prefix = "" if source == "pubmed" else "TITLE_ABS:"
    def block(terms):
        return "(" + " OR ".join(f'{prefix}"{t}"{field}' for t in terms) + ")"
    text = f"{block(query.names)} AND {block(query.terms)}"
    if source == "pubmed":
        text += f' AND ("{protocol.start_date}"[Date - Publication] : "{protocol.end_date}"[Date - Publication])'
    else:
        text += f" AND FIRST_PDATE:[{protocol.start_date} TO {protocol.end_date}]"
    return text
