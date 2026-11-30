"""Bounded metadata-only adapter for the original ScholarFlow search contract.

No model, translation, key access, full-text download or background retries are
reachable from this module. Each explicit search writes a new, auditable run.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timezone
from hashlib import sha256
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Callable, Literal
import uuid

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..dedup import merge_records
from ..models import Paper, Protocol, Query, digest
from ..native_http import NativePublicTransport
from ..sources import SourceClient
from ..store import Store

VERSION = "scholar-search-metadata-v1"
DICTIONARY_VERSION = "six-parents-topics-zh-en-v1"
SOURCE_NAMES = {"europe_pmc": "europepmc", "europepmc": "europepmc", "pubmed": "pubmed"}
LEGACY_NAMES = {"europepmc": "europe_pmc", "pubmed": "pubmed"}
MAX_RESULTS = 100
PAGE_SIZE = 25
MAX_PAGES = 4
DEADLINE_SECONDS = 90


class SearchError(RuntimeError):
    def __init__(self, code: str, message: str, status: int = 400):
        self.code, self.message, self.status = code, message, status
        super().__init__(message)


class SearchDeadlineExceeded(TimeoutError):
    pass


class ScholarSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    query: str | None = Field(default=None, max_length=1000)
    natural_query: str | None = Field(default=None, max_length=1000)
    sources: list[str] = Field(default_factory=lambda: ["europe_pmc"], min_length=1, max_length=8)
    max_results: int = Field(default=20, ge=1, le=MAX_RESULTS)
    max_total: int | None = Field(default=None, ge=1, le=MAX_RESULTS)
    sort_by: Literal["relevance", "year"] = "relevance"
    sort_order: Literal["asc", "desc"] = "desc"
    author: str | None = Field(default=None, max_length=200)
    journal: str | None = Field(default=None, max_length=200)
    preprint_sources: list[str] | None = Field(default=None, max_length=20)
    language: str | None = Field(default=None, max_length=30)

    @model_validator(mode="after")
    def one_input(self):
        self.query = self.query.strip() if self.query else None
        self.natural_query = self.natural_query.strip() if self.natural_query else None
        if bool(self.query) == bool(self.natural_query):
            raise ValueError("Supply exactly one nonempty query or natural_query")
        return self


# Scientific labels are retrieval vocabulary, not claims that all terms describe
# the same chemical entity/transformation. Matched concepts remain in QueryPlan.
PARENTS = [
    ("ZEN", ["zearalenone", "ZEN", "ZEA", "玉米赤霉烯酮"], ["zearalenone"]),
    ("OTA", ["ochratoxin A", "OTA", "赭曲霉毒素A", "赭曲霉毒素 A"], ["ochratoxin A"]),
    ("DON", ["deoxynivalenol", "vomitoxin", "DON", "脱氧雪腐镰刀菌烯醇", "呕吐毒素"], ["deoxynivalenol", "vomitoxin"]),
    ("T2", ["T-2 toxin", "T2 toxin", "T-2毒素", "T2毒素", "T-2 毒素"], ["T-2 toxin"]),
    ("AFB1", ["aflatoxin B1", "AFB1", "黄曲霉毒素B1", "黄曲霉毒素 B1"], ["aflatoxin B1"]),
    ("FB1", ["fumonisin B(1)", "fumonisin B1", "FB1", "伏马毒素B1", "伏马菌素B1", "伏马毒素 B1"], ["fumonisin B1", "fumonisin B(1)"]),
    ("mycotoxins", ["mycotoxins", "mycotoxin", "真菌毒素", "霉菌毒素"], ["mycotoxin", "mycotoxins"]),
]
TOPICS = [
    ("pathway", ["metabolic pathways", "metabolic pathway", "reaction steps", "代谢路径", "代谢途径", "代谢通路", "反应步骤"], ["metabolic pathway", "pathway", "reaction steps"]),
    ("biotransformation", ["(bio)transformation", "biotransformation", "bio-transformation", "生物转化", "生物转换"], ["biotransformation", "transformation"]),
    ("metabolism", ["metabolites/metabolism", "metabolites", "metabolite", "metabolism", "代谢产物", "代谢物", "代谢"], ["metabolism", "metabolite", "metabolites"]),
    ("masked", ["masked mycotoxins", "masked", "隐蔽型真菌毒素", "掩蔽型真菌毒素", "隐蔽型", "掩蔽型", "隐蔽性", "掩蔽性"], ["masked"]),
    ("modified", ["modified forms", "modified form", "modified", "修饰形式", "修饰型", "修饰产物"], ["modified", "conjugate", "conjugated"]),
    ("conversion", ["convert/conversion", "conversion", "convert", "转化", "转换"], ["conversion", "convert", "transformation"]),
    ("degradation", ["degradation", "degrade", "降解"], ["degradation", "degrade"]),
]
BOILERPLATE_ZH = ["请帮我", "帮我", "请", "检索", "查找", "搜索", "寻找", "相关的", "有关的", "相关", "有关", "关于", "方面", "文献", "论文", "研究", "文章", "资料", "以及", "和", "与", "或", "及", "的", "一下"]
CJK = re.compile(r"[\u3400-\u9fff]")
FORBIDDEN_SYNTAX = re.compile(r"[\[\]{}:\\*?<>~=;$%|&@!]")


def _error_syntax() -> SearchError:
    return SearchError("unsupported_query_syntax", "检索式仅支持英文关键词、双引号短语、AND/OR/NOT 和括号；暂不支持来源专用字段或通配符。")


def _parse_expression(value: str):
    """Small portable Boolean AST; implicit AND never invokes a query LLM."""
    if not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value) or FORBIDDEN_SYNTAX.search(value) or CJK.search(value):
        raise _error_syntax()
    tokens = []
    index = 0
    depth = 0
    pattern = re.compile(r'\s*("[^"\r\n]+"|\(|\)|[^\s()"]+)')
    while index < len(value):
        match = pattern.match(value, index)
        if not match:
            if value[index:].strip():
                raise _error_syntax()
            break
        token = match.group(1)
        if token == "(":
            depth += 1
            if depth > 8:
                raise _error_syntax()
        elif token == ")":
            depth -= 1
            if depth < 0:
                raise _error_syntax()
        if token not in ("(", ")") and token.upper() not in ("AND", "OR", "NOT"):
            term = token[1:-1] if token.startswith('"') else token
            if not term.strip() or len(term) > 200:
                raise _error_syntax()
            tokens.append(("TERM", term.strip()))
        else:
            tokens.append((token.upper(), token.upper()))
        index = match.end()
    if depth or not tokens or len(tokens) > 80:
        raise _error_syntax()
    position = 0

    def unary():
        nonlocal position
        if position >= len(tokens):
            raise _error_syntax()
        kind, term = tokens[position]
        position += 1
        if kind == "TERM":
            return ["term", term]
        if kind == "NOT":
            return ["not", unary()]
        if kind == "(":
            node = either()
            if position >= len(tokens) or tokens[position][0] != ")":
                raise _error_syntax()
            position += 1
            return node
        raise _error_syntax()

    def both():
        nonlocal position
        node = unary()
        while position < len(tokens) and tokens[position][0] not in ("OR", ")"):
            if tokens[position][0] == "AND":
                position += 1
            node = ["and", node, unary()]
        return node

    def either():
        nonlocal position
        node = both()
        while position < len(tokens) and tokens[position][0] == "OR":
            position += 1
            node = ["or", node, both()]
        return node

    result = either()
    if position != len(tokens):
        raise _error_syntax()

    def check_negative(node, allowed=False):
        if node[0] == "term":
            return
        if node[0] == "not":
            if not allowed or node[1][0] == "not":
                raise _error_syntax()
            check_negative(node[1])
        else:
            check_negative(node[1])
            check_negative(node[2], allowed=node[0] == "and")

    check_negative(result)
    return result


def _join(operator: str, nodes: list):
    node = nodes[0]
    for other in nodes[1:]:
        node = [operator, node, other]
    return node


def _vocabulary_expression(value: str) -> tuple[list, list[dict], list[str]]:
    """Deterministic Chinese/English concept mapping, rejecting unknown Chinese."""
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise _error_syntax()
    if re.search(r"\b(except|excluding|exclude|without|before|after|since|between|recent|latest)\b", value, re.I):
        raise SearchError("ambiguous_natural_query", "自然语言中的排除、时间或其他限制暂不能可靠解析，请改用明确英文关键词和布尔式。")
    remaining = value
    concepts = []
    parent_nodes, topic_nodes = [], []
    for category, entries, nodes in (("parent", PARENTS, parent_nodes), ("topic", TOPICS, topic_nodes)):
        # Longer Chinese phrases/aliases are consumed before shorter substrings.
        flattened = sorted([(alias, concept_id, terms) for concept_id, aliases, terms in entries for alias in aliases], key=lambda item: len(item[0]), reverse=True)
        matched = {}
        for alias, concept_id, terms in flattened:
            expression = re.escape(alias)
            if not CJK.search(alias):
                expression = r"(?<![A-Za-z0-9])" + expression + r"(?![A-Za-z0-9])"
            pattern = re.compile(expression, re.I)
            found = pattern.findall(remaining)
            if found:
                record = matched.setdefault(concept_id, {"category": category, "id": concept_id, "matched": [], "terms": terms})
                record["matched"].extend(found)
                remaining = pattern.sub(" ", remaining)
        for record in matched.values():
            concepts.append(record)
            nodes.append(_join("or", [["term", term] for term in record["terms"]]))
    # Natural-language "review" is retained as a keyword condition, not discarded.
    review = "综述" in remaining
    remaining = remaining.replace("综述", " ")
    for phrase in BOILERPLATE_ZH:
        remaining = remaining.replace(phrase, " ")
    remaining = re.sub(r"\b(please|find|search|look|for|about|on|papers|paper|literature|studies|study|research|articles|article)\b", " ", remaining, flags=re.I)
    remaining = re.sub(r"[，。！？、：；]", " ", remaining).strip()
    if CJK.search(remaining):
        raise SearchError("unrecognized_natural_query", "这段中文含有尚不能可靠解析的条件，请改为英文关键词/布尔式；不会自动替换成固定试点或调用付费模型。")
    nodes = []
    if parent_nodes:
        nodes.append(_join("or", parent_nodes))
    if topic_nodes:
        nodes.append(_join("or", topic_nodes))
    if review:
        nodes.append(["term", "review"])
    if remaining:
        # Explicit leftover Boolean operators around mapped concepts are ambiguous;
        # use keyword-query mode to preserve user-specified Boolean semantics.
        if re.search(r"\b(AND|OR|NOT)\b", remaining, re.I) and concepts:
            raise SearchError("ambiguous_natural_query", "含明确 AND/OR/NOT 的检索式请使用关键词检索，以保留原有布尔逻辑。")
        nodes.append(_parse_expression(remaining))
    if not nodes:
        raise SearchError("unrecognized_natural_query", "未解析到可检索概念，请输入明确的英文关键词。")
    notes = ["词典中同一概念的检索用语以 OR 连接；多个母体以 OR 连接，多个转化主题以 OR 连接，概念组之间用 AND。", "词典扩展是检索策略，不证明术语或化学实体完全等价；未知条件不会静默删除。"]
    return _join("and", nodes), concepts, notes


def _compile(node, source: str) -> str:
    if node[0] == "term":
        return f'"{node[1]}"[Title/Abstract]' if source == "pubmed" else f'TITLE_ABS:"{node[1]}"'
    if node[0] == "and" and node[2][0] == "not":
        # PubMed uses binary set exclusion; avoid unsupported standalone NOT.
        return f"({_compile(node[1], source)} NOT {_compile(node[2][1], source)})"
    return f"({_compile(node[1], source)} {node[0].upper()} {_compile(node[2], source)})"


def _terms(node) -> list[str]:
    if node[0] == "term":
        return [node[1]]
    return _terms(node[1]) if node[0] == "not" else _terms(node[1]) + _terms(node[2])


def build_query_plan(request: ScholarSearchRequest) -> dict:
    unsupported = [source for source in request.sources if source not in SOURCE_NAMES]
    if unsupported:
        raise SearchError("unsupported_source", "当前只接入 Europe PMC 和 PubMed；请选择这两个来源，其他来源尚未启用。")
    sources = [SOURCE_NAMES[source] for source in request.sources]
    if len(set(sources)) != len(sources):
        raise SearchError("duplicate_source", "来源重复：Europe PMC 的两种拼写表示同一接口。")
    if any((request.author, request.journal, request.language, request.preprint_sources)):
        raise SearchError("unsupported_filter", "作者、期刊、语言和 OpenAlex 预印本过滤尚未接入；请清空这些条件，不会静默忽略。")
    original = request.query or request.natural_query or ""
    if request.natural_query or CJK.search(original):
        node, concepts, notes = _vocabulary_expression(original)
        strategy = "deterministic_vocabulary"
    else:
        node, concepts, notes = _parse_expression(original), [], []
        strategy = "portable_boolean"
    keywords = list(dict.fromkeys(_terms(node)))
    return {"version": VERSION, "dictionary_version": DICTIONARY_VERSION,
            "original_input": original, "input_field": "natural_query" if request.natural_query else "query",
            "strategy": strategy, "ast": node, "concepts": concepts, "keywords": keywords,
            "sources": sources, "source_expressions": {source: _compile(node, source) for source in sources},
            "notes": notes, "model_calls": 0}


class ScholarSearchService:
    def __init__(self, root: Path, *, client_factory: Callable[[], httpx.Client] | None = None):
        self.root = Path(root).resolve()
        self.client_factory = client_factory or self._new_client
        self._thread_lock = threading.Lock()

    @staticmethod
    def _new_client() -> httpx.Client:
        transport = None
        if os.name == "nt":
            try:
                transport = NativePublicTransport()
            except ValueError:
                # No curl on this system; use normal verified HTTPS instead.
                pass
        return httpx.Client(timeout=httpx.Timeout(25, connect=8), follow_redirects=False,
                            transport=transport or httpx.HTTPTransport(retries=0),
                            headers={"User-Agent": "MycotoxinSearch/0.1 (bounded metadata compatibility)"})

    @contextmanager
    def _exclusive(self):
        if not self._thread_lock.acquire(blocking=False):
            raise SearchError("search_busy", "已有检索正在执行，请等待当前检索结束。", 409)
        stream = None
        locked = False
        try:
            directory = self.root / "ui_state"
            lock_path = directory / "scholar_search.lock"
            if not lock_path.resolve().is_relative_to(self.root):
                raise SearchError("unsafe_path", "检索锁位置不在当前项目内。", 409)
            directory.mkdir(parents=True, exist_ok=True)
            stream = lock_path.open("a+b")
            if os.name == "nt":
                import msvcrt
                if stream.seek(0, 2) == 0:
                    stream.write(b"0")
                    stream.flush()
                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError:
                    raise SearchError("search_busy", "另一个本机检索正在执行，请稍后再试。", 409) from None
            else:
                import fcntl
                try:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    raise SearchError("search_busy", "另一个本机检索正在执行，请稍后再试。", 409) from None
            locked = True
            yield
        finally:
            if stream is not None:
                if locked:
                    stream.seek(0)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                stream.close()
            self._thread_lock.release()

    def search(self, request: ScholarSearchRequest, progress: Callable[[dict], None] | None = None) -> dict:
        if not isinstance(request, ScholarSearchRequest):
            request = ScholarSearchRequest.model_validate(request)
        plan = build_query_plan(request)  # Reject unsupported conditions before disk/network work.
        with self._exclusive():
            return self._execute(request, plan, progress)

    def _execute(self, request, plan, progress):
        per_source = min(request.max_results, request.max_total or MAX_RESULTS)
        page_size = min(PAGE_SIZE, per_source)
        pages = min(MAX_PAGES, math.ceil(per_source / page_size))
        output_limit = min(MAX_RESULTS, request.max_total or request.max_results * len(plan["sources"]))
        protocol = Protocol(protocol_id=VERSION, version="1", start_date=date(1900, 1, 1),
                            end_date=datetime.now(timezone.utc).date(),
                            toxins=[{"id": "user", "names": ["user-supplied-query"]}],
                            families=[{"id": "input", "terms": ["metadata"]}],
                            sources=plan["sources"], page_size=page_size,
                            max_pages_per_query=pages, max_queries=1,
                            max_http_requests=len(plan["sources"]) * pages * 2, max_model_calls=0,
                            criteria="Metadata-only search; actual user expressions are recorded in QueryPlan. No model screening or full text.")
        # Protocol is only an HTTP-budget carrier here. It never replaces input:
        # every SourceClient call below supplies the real, audited expression.
        run_id = "ui-search-" + uuid.uuid4().hex
        run_dir = self.root / "runs" / run_id
        if not run_dir.resolve().is_relative_to(self.root):
            raise SearchError("unsafe_path", "检索记录位置不在当前项目内。", 409)
        signature = {"version": VERSION, "request": request.model_dump(), "query_plan": plan,
                     "protocol": protocol.model_dump(mode="json"), "max_attempts": 1,
                     "code_hashes": {p.name: sha256(p.read_bytes()).hexdigest() for p in
                                     (Path(__file__), Path(__file__).parents[1] / "sources.py",
                                      Path(__file__).parents[1] / "dedup.py", Path(__file__).parents[1] / "models.py")}}
        store = Store(run_dir, signature)
        client = source = None
        executions = []
        deadline = time.monotonic() + DEADLINE_SECONDS

        def deadline_check():
            if time.monotonic() >= deadline:
                raise SearchDeadlineExceeded()
            return False

        try:
            store.put("request", request.model_dump())
            store.put("query_plan", plan)
            store.event("plan", {"input_strategy": plan["strategy"], "model_calls": 0})
            query = Query(query_id="user." + digest(plan)[:12], toxin_id="user", family_id="input", names=["user-supplied-query"], terms=["metadata"])
            for index, provider in enumerate(plan["sources"]):
                execution = {"source": provider, "query_id": query.query_id,
                             "expression": plan["source_expressions"][provider], "status": "failed",
                             "records": [], "pages": 0, "total_hits": None, "truncated": True}
                try:
                    deadline_check()
                    if client is None:
                        client = self.client_factory()
                        source = SourceClient(store, protocol, client, stop_check=deadline_check, max_attempts=1)
                    execution = source.search(query, provider, expression=plan["source_expressions"][provider])
                except Exception as exc:
                    # Never return/persist arbitrary third-party exception strings.
                    execution["error_type"] = type(exc).__name__
                execution["fetched_count"] = len(execution["records"])
                if len(execution["records"]) > per_source:
                    execution["records"] = execution["records"][:per_source]
                    execution.update(truncated=True, stop_reason="per_source_limit")
                executions.append(execution)
                store.put("executions", executions)
                store.event("retrieve", {"source": provider, "status": execution["status"], "http_attempts": store.count("http")})
                if progress:
                    progress({"current": index + 1, "total": len(plan["sources"]),
                              "source": LEGACY_NAMES[provider], "source_count": len(execution["records"])})
            observations = [record for execution in executions for record in execution["records"]]
            papers, conflicts = merge_records(observations)
            ranks = {}
            for rank, raw in enumerate(observations):
                for origin in raw["origins"]:
                    ranks.setdefault((origin["source"], origin["native_id"]), rank)
            papers.sort(key=lambda paper: min(ranks[(origin.source, origin.native_id)] for origin in paper.origins))
            if request.sort_by == "year":
                papers.sort(key=lambda p: (_year(p.year) is None, -(_year(p.year) or 0) if request.sort_order == "desc" else (_year(p.year) or 0)))
            selected = papers[:output_limit]
            hits = [_hit(paper, run_id, plan["sources"]) for paper in selected]
            coverage = [{"source": LEGACY_NAMES[execution["source"]], "expression": execution["expression"],
                         "total_hits": execution["total_hits"], "fetched": execution["fetched_count"],
                         "eligible": len(execution["records"]),
                         "returned": sum(any(o.source == execution["source"] for o in p.origins) for p in selected),
                         "pages": execution["pages"], "status": execution["status"],
                         "truncated": execution["truncated"], "stop_reason": execution.get("stop_reason"),
                         "error_type": execution.get("error_type")} for execution in executions]
            errors = [f'{LEGACY_NAMES[e["source"]]}：本次来源未完成（{_public_error(e.get("error_type"))}），没有自动重试。' for e in executions if e["status"] != "complete"]
            notes = list(plan["notes"])
            if any(row["truncated"] for row in coverage):
                notes.append("部分来源达到页数、结果或时间上限，当前列表不是全部命中。")
            if len(selected) < len(papers):
                notes.append("合并去重后超过本次返回上限；完整已取记录仍在本地运行记录中。")
            if request.sort_by == "relevance":
                notes.append("未计算领域相关性分数；0仅为旧接口占位，保留首个来源的结果顺序，不代表低相关或科学排序。")
            failed = all(row["status"] != "complete" for row in coverage)
            status = "failed_sources" if failed and not hits else "completed_with_limits" if errors or any(row["truncated"] for row in coverage) or len(selected) < len(papers) else "completed"
            result = {"query": plan["original_input"], "sources": [LEGACY_NAMES[source] for source in plan["sources"]],
                      "retrieved_count": sum(execution["fetched_count"] for execution in executions), "deduplicated_count": len(papers), "returned_count": len(hits),
                      "keywords": plan["keywords"], "domain": "mycotoxin" if any(c["category"] == "parent" for c in plan["concepts"]) else None,
                      "sort_by": request.sort_by if request.sort_by == "year" else "source_order", "sort_order": request.sort_order,
                      "results": hits, "errors": errors, "notes": notes, "run_id": run_id,
                      "query_plan": plan, "coverage": coverage, "output_truncated": len(selected) < len(papers),
                      "status": status, "model_calls": 0, "http_attempts": store.count("http"),
                      "screening_status": "not_run", "fulltext_acquired": False, "scientific_performance_validated": False,
                      "score_available": False}
            store.put("papers", [paper.model_dump() for paper in papers])
            store.put("dedup_conflicts", conflicts)
            store.put("search_result", result)
            store.event("completed", {"status": status, "returned": len(hits), "model_calls": 0, "http_attempts": store.count("http")})
            return result
        finally:
            if source is not None:
                source.close()
            if client is not None:
                client.close()
            store.close()


def _year(value: str) -> int | None:
    return int(value) if re.fullmatch(r"[12]\d{3}", value or "") else None


def _public_error(error_type: str | None) -> str:
    if error_type in {"SearchDeadlineExceeded", "ReadTimeout", "ConnectTimeout"}:
        return "达到时间上限"
    if error_type == "SourceRateLimited":
        return "接口限流"
    if error_type == "BudgetExceeded":
        return "达到请求预算"
    if error_type == "NativeTlsError":
        return "TLS验证失败"
    return "连接、来源响应或解析失败"


def _hit(paper: Paper, run_id: str, source_order: list[str]) -> dict:
    source = LEGACY_NAMES[min(paper.origins, key=lambda origin: source_order.index(origin.source)).source]
    url = f"https://doi.org/{paper.doi}" if paper.doi else f"https://pubmed.ncbi.nlm.nih.gov/{paper.pmid}/" if paper.pmid else f"https://pmc.ncbi.nlm.nih.gov/articles/{paper.pmcid}/" if paper.pmcid else None
    return {"title": paper.title, "abstract": paper.abstract or None, "authors": paper.authors or None,
            "author_affiliations": None, "year": _year(paper.year), "journal": paper.journal or None,
            "doi": paper.doi, "pmid": paper.pmid, "pmcid": paper.pmcid, "source": source,
            "url": url, "pdf_url": None, "license": None, "is_open_access": 0,
            "open_access_status": "unknown", "citation_count": None, "domain_score": 0.0,
            "score_available": False, "in_library": False, "paper_id": None, "library_status": None,
            "tags": ["metadata_only", "not_screened"],
            "origins": [{"source": origin.source, "native_id": origin.native_id, "query_id": origin.query_id} for origin in paper.origins],
            "search_paper_id": paper.paper_id, "conflicts": paper.conflicts, "run_id": run_id,
            "decision": "defer", "reason_code": "not_screened"}
