"""Lightweight, zero-browser official publisher API & OA PDF fetcher + local keystore.

Security & compliance boundaries:
- Only calls documented official publisher APIs (Elsevier, Wiley TDM, Springer Nature)
  and legal OA metadata (Unpaywall) over HTTPS.
- Keys live in an explicit local JSON file (never inside a public git repo) or
  environment variables; raw secrets are NEVER logged, printed, or returned in status.
- Never bypasses paywalls, CAPTCHAs, or institutional access controls.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen


MAX_API_PDF_BYTES = 25 * 1024 * 1024
DOI_RE = re.compile(r"10\.[0-9]{4,9}/[-a-z0-9._;()/:+]{1,220}", re.ASCII)
KEYS_FILENAME = "publisher_keys.json"
USER_AGENT = "ScholarFlow-Local/0.2 (authorized-academic-client)"

# Publisher family classification and allowed official article domains (HTTPS only).
PUBLISHER_FAMILIES: dict[str, dict] = {
    "elsevier": {
        "prefixes": ("10.1016/",),
        "hosts": ["www.sciencedirect.com", "sciencedirect.com", "linkinghub.elsevier.com"],
        "fast_script": "sciencedirect_iab",
    },
    "wiley": {
        "prefixes": ("10.1002/", "10.1111/"),
        "hosts": ["onlinelibrary.wiley.com", "wiley.com"],
        "fast_script": None,
    },
    "springer_nature": {
        "prefixes": ("10.1007/", "10.1038/", "10.1186/"),
        "hosts": ["link.springer.com", "www.nature.com", "nature.com", "springeropen.com", "biomedcentral.com"],
        "fast_script": None,
    },
    "acs": {
        "prefixes": ("10.1021/",),
        "hosts": ["pubs.acs.org"],
        "fast_script": None,
    },
    "tandf": {
        "prefixes": ("10.1080/",),
        "hosts": ["www.tandfonline.com", "tandfonline.com"],
        "fast_script": None,
    },
    "rsc": {
        "prefixes": ("10.1039/",),
        "hosts": ["pubs.rsc.org"],
        "fast_script": None,
    },
    "mdpi": {
        "prefixes": ("10.3390/",),
        "hosts": ["www.mdpi.com", "mdpi.com"],
        "fast_script": None,
    },
    "oup": {
        "prefixes": ("10.1093/",),
        "hosts": ["academic.oup.com"],
        "fast_script": None,
    },
    "frontiers": {
        "prefixes": ("10.3389/",),
        "hosts": ["www.frontiersin.org", "frontiersin.org"],
        "fast_script": None,
    },
    "plos": {
        "prefixes": ("10.1371/",),
        "hosts": ["journals.plos.org"],
        "fast_script": None,
    },
    "sage": {
        "prefixes": ("10.1177/",),
        "hosts": ["journals.sagepub.com"],
        "fast_script": None,
    },
}

KEY_SPECS: tuple[dict, ...] = (
    {
        "id": "elsevier_api_key",
        "label": "Elsevier / ScienceDirect API Key",
        "publisher": "elsevier",
        "env": "ELSEVIER_API_KEY",
        "secret": True,
        "apply_url": "https://dev.elsevier.com/apikey/manage",
        "note": "配合校园网/机构 IP，可直接经官方 Article Retrieval API 获取 10.1016/ 全文 PDF，不走浏览器。",
    },
    {
        "id": "elsevier_insttoken",
        "label": "Elsevier InstToken（可选）",
        "publisher": "elsevier",
        "env": "ELSEVIER_INSTTOKEN",
        "secret": True,
        "apply_url": "https://dev.elsevier.com/support.html",
        "note": "校外网络或机构要求额外认证时使用，一般校园网内留空即可。",
    },
    {
        "id": "wiley_tdm_token",
        "label": "Wiley TDM Client Token",
        "publisher": "wiley",
        "env": "WILEY_TDM_CLIENT_TOKEN",
        "secret": True,
        "apply_url": "https://onlinelibrary.wiley.com/library-info/resources/text-and-datamining",
        "note": "用于 10.1002/、10.1111/ 期刊官方 TDM PDF 接口。",
    },
    {
        "id": "springer_api_key",
        "label": "Springer Nature API Key",
        "publisher": "springer_nature",
        "env": "SPRINGER_API_KEY",
        "secret": True,
        "apply_url": "https://dev.springernature.com/",
        "note": "用于 10.1007/、10.1038/、10.1186/ 官方元数据与开放获取 PDF 解析。",
    },
    {
        "id": "unpaywall_email",
        "label": "Unpaywall 联系邮箱（免费 OA）",
        "publisher": "oa",
        "env": "UNPAYWALL_EMAIL",
        "secret": False,
        "apply_url": "https://unpaywall.org/products/api",
        "note": "填入学术邮箱即可查询全出版社合法 OA PDF 直链，无需申请 Key。",
    },
)
VALID_KEY_IDS = {spec["id"] for spec in KEY_SPECS}


def normalize_doi(raw: str) -> str:
    doi = raw.strip().casefold()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "doi:"):
        if doi.startswith(prefix):
            doi = doi[len(prefix):].strip()
    if not DOI_RE.fullmatch(doi):
        raise ValueError("invalid_doi")
    return doi


def classify_doi(doi: str) -> dict:
    norm = normalize_doi(doi)
    for family, meta in PUBLISHER_FAMILIES.items():
        if any(norm.startswith(p) for p in meta["prefixes"]):
            return {
                "publisher": family,
                "allowed_article_hosts": list(meta["hosts"]),
                "fast_script": meta["fast_script"],
            }
    return {
        "publisher": "other",
        "allowed_article_hosts": [],
        "fast_script": None,
    }


def _mask_value(value: str, *, secret: bool) -> str:
    if not value:
        return ""
    if not secret:
        return value if len(value) <= 48 else value[:45] + "..."
    if len(value) <= 4:
        return "****"
    return "****" + value[-4:]


def _keys_path(state_dir: Path) -> Path:
    return state_dir / KEYS_FILENAME


def _read_file_keys(state_dir: Path | None) -> dict[str, str]:
    if state_dir is None:
        return {}
    path = _keys_path(state_dir)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {k: v.strip() for k, v in raw.items() if k in VALID_KEY_IDS and isinstance(v, str) and v.strip()}


def resolve_keys(state_dir: Path | None = None) -> dict[str, tuple[str, str]]:
    """Return {key_id: (value, source)} preferring saved local file over env vars."""
    saved = _read_file_keys(state_dir)
    resolved: dict[str, tuple[str, str]] = {}
    for spec in KEY_SPECS:
        kid = spec["id"]
        if kid in saved:
            resolved[kid] = (saved[kid], "file")
        else:
            env_val = os.environ.get(spec["env"], "").strip()
            if env_val:
                resolved[kid] = (env_val, "env")
    return resolved


def get_masked_key_status(state_dir: Path | None = None) -> list[dict]:
    """Safe for UI display and logs: never returns raw secrets."""
    resolved = resolve_keys(state_dir)
    rows = []
    for spec in KEY_SPECS:
        kid = spec["id"]
        value, source = resolved.get(kid, ("", "none"))
        rows.append({
            "id": kid,
            "label": spec["label"],
            "publisher": spec["publisher"],
            "secret": spec["secret"],
            "apply_url": spec["apply_url"],
            "note": spec["note"],
            "configured": bool(value),
            "source": source,
            "hint": _mask_value(value, secret=spec["secret"]),
        })
    return rows


def save_keys(state_dir: Path, updates: dict[str, str | None]) -> list[dict]:
    """Update or clear keys atomically. Empty string or None clears the saved value."""
    state_dir.mkdir(parents=True, exist_ok=True)
    current = _read_file_keys(state_dir)
    for kid, val in updates.items():
        if kid not in VALID_KEY_IDS:
            raise ValueError(f"unknown_key_id:{kid}")
        if val is None or (isinstance(val, str) and not val.strip()):
            current.pop(kid, None)
        else:
            cleaned = val.strip()
            if len(cleaned) > 256 or any(ord(c) < 32 for c in cleaned):
                raise ValueError(f"invalid_key_value:{kid}")
            current[kid] = cleaned
    target = _keys_path(state_dir)
    fd, tmp_name = tempfile.mkstemp(prefix=".keys-", suffix=".tmp", dir=str(state_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(current, fh, ensure_ascii=True, indent=2)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return get_masked_key_status(state_dir)


def _http_get(url: str, headers: dict[str, str], *, timeout: int = 25, opener=None) -> tuple[int, str, bytes]:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("https_required")
    req = Request(url, headers={"User-Agent": USER_AGENT})
    for name, value in headers.items():
        if name.lower() == "accept":
            req.add_header(name, value)
        else:
            # Publisher credentials must not follow redirects to PDF hosts.
            req.add_unredirected_header(name, value)
    fn = opener or urlopen
    with fn(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        ctype = resp.headers.get("Content-Type", "")
        data = resp.read(MAX_API_PDF_BYTES + 1)
    return status, ctype, data


def _is_full_pdf_bytes(data: bytes, ctype: str) -> bool:
    if not data or len(data) > MAX_API_PDF_BYTES:
        return False
    if not data.startswith(b"%PDF-"):
        return False
    if b"%%EOF" not in data[-2048:]:
        return False
    if ctype and "html" in ctype.lower():
        return False
    return True


def _write_atomic(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".dl-", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_path, dest)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _try_unpaywall(doi: str, email: str, delivery_path: Path, opener=None) -> dict:
    meta_url = f"https://api.unpaywall.org/v2/{quote(doi, safe='/')}?email={quote(email, safe='@.+_-')}"
    try:
        status, _, raw = _http_get(meta_url, {"Accept": "application/json"}, opener=opener)
        if status != 200:
            return {"fetched": False, "route": "unpaywall", "reason": f"http_{status}"}
        meta = json.loads(raw.decode("utf-8", errors="replace"))
        best = meta.get("best_oa_location") or {}
        pdf_url = best.get("url_for_pdf") or ""
        if not pdf_url.startswith("https://"):
            return {"fetched": False, "route": "unpaywall", "reason": "no_oa_pdf"}
        p_status, p_ctype, data = _http_get(pdf_url, {"Accept": "application/pdf"}, opener=opener)
        if p_status == 200 and _is_full_pdf_bytes(data, p_ctype):
            _write_atomic(delivery_path, data)
            return {"fetched": True, "route": "unpaywall_oa", "bytes": len(data)}
        return {"fetched": False, "route": "unpaywall", "reason": "non_pdf_response"}
    except HTTPError as exc:
        return {"fetched": False, "route": "unpaywall", "reason": f"http_{exc.code}"}
    except (URLError, OSError, ValueError):
        return {"fetched": False, "route": "unpaywall", "reason": "network_or_parse_error"}


def _try_elsevier(doi: str, api_key: str, insttoken: str, delivery_path: Path, opener=None) -> dict:
    url = f"https://api.elsevier.com/content/article/doi/{quote(doi, safe='/')}?httpAccept=application/pdf"
    headers = {"X-ELS-APIKey": api_key, "Accept": "application/pdf"}
    if insttoken:
        headers["X-ELS-Insttoken"] = insttoken
    try:
        status, ctype, data = _http_get(url, headers, opener=opener)
        if status != 200:
            return {"fetched": False, "route": "elsevier_api", "reason": f"http_{status}"}
        if not _is_full_pdf_bytes(data, ctype):
            return {"fetched": False, "route": "elsevier_api", "reason": "non_pdf_response"}
        # Guard against Elsevier 1-page first-page-only preview returned when IP lacks entitlement.
        if len(data) < 25_000 and data.count(b"/Type /Page") <= 1:
            return {"fetched": False, "route": "elsevier_api", "reason": "preview_only_no_entitlement"}
        _write_atomic(delivery_path, data)
        return {"fetched": True, "route": "elsevier_api", "bytes": len(data)}
    except HTTPError as exc:
        return {"fetched": False, "route": "elsevier_api", "reason": f"http_{exc.code}"}
    except (URLError, OSError, ValueError):
        return {"fetched": False, "route": "elsevier_api", "reason": "network_error"}


def _try_wiley(doi: str, token: str, delivery_path: Path, opener=None) -> dict:
    url = f"https://api.wiley.com/onlinelibrary/tdm/v1/articles/{quote(doi, safe='')}"
    headers = {"Wiley-TDM-Client-Token": token, "Accept": "application/pdf"}
    try:
        status, ctype, data = _http_get(url, headers, opener=opener)
        if status == 200 and _is_full_pdf_bytes(data, ctype):
            _write_atomic(delivery_path, data)
            return {"fetched": True, "route": "wiley_tdm_api", "bytes": len(data)}
        return {"fetched": False, "route": "wiley_tdm_api", "reason": f"http_{status}_or_non_pdf"}
    except HTTPError as exc:
        return {"fetched": False, "route": "wiley_tdm_api", "reason": f"http_{exc.code}"}
    except (URLError, OSError, ValueError):
        return {"fetched": False, "route": "wiley_tdm_api", "reason": "network_error"}


def _try_springer(doi: str, api_key: str, delivery_path: Path, opener=None) -> dict:
    meta_url = f"https://api.springernature.com/meta/v2/json?q=doi:{quote(doi, safe='/')}&api_key={quote(api_key, safe='')}"
    try:
        status, _, raw = _http_get(meta_url, {"Accept": "application/json"}, opener=opener)
        if status != 200:
            return {"fetched": False, "route": "springer_api", "reason": f"http_{status}"}
        payload = json.loads(raw.decode("utf-8", errors="replace"))
        records = payload.get("records") or []
        if not records:
            return {"fetched": False, "route": "springer_api", "reason": "not_found"}
        rec = records[0]
        if str(rec.get("openaccess", "")).lower() != "true":
            return {"fetched": False, "route": "springer_api", "reason": "not_open_access"}
        pdf_url = next(
            (u.get("value") for u in (rec.get("url") or []) if u.get("format") == "pdf" and str(u.get("value", "")).startswith("https://")),
            None,
        )
        if not pdf_url:
            return {"fetched": False, "route": "springer_api", "reason": "no_pdf_url"}
        p_status, p_ctype, data = _http_get(pdf_url, {"Accept": "application/pdf"}, opener=opener)
        if p_status == 200 and _is_full_pdf_bytes(data, p_ctype):
            _write_atomic(delivery_path, data)
            return {"fetched": True, "route": "springer_api", "bytes": len(data)}
        return {"fetched": False, "route": "springer_api", "reason": "non_pdf_response"}
    except HTTPError as exc:
        return {"fetched": False, "route": "springer_api", "reason": f"http_{exc.code}"}
    except (URLError, OSError, ValueError):
        return {"fetched": False, "route": "springer_api", "reason": "network_or_parse_error"}


def fetch_via_official_api(doi: str, delivery_path: Path, *, state_dir: Path | None = None, opener=None) -> dict:
    """Try zero-browser legal OA / configured publisher APIs before touching any browser."""
    norm = normalize_doi(doi)
    info = classify_doi(norm)
    keys = resolve_keys(state_dir)
    tried: list[dict] = []

    if "unpaywall_email" in keys:
        res = _try_unpaywall(norm, keys["unpaywall_email"][0], delivery_path, opener=opener)
        tried.append(res)
        if res["fetched"]:
            return {**res, "publisher": info["publisher"], "tried": tried}

    pub = info["publisher"]
    if pub == "elsevier":
        if "elsevier_api_key" in keys:
            inst = keys.get("elsevier_insttoken", ("", ""))[0]
            res = _try_elsevier(norm, keys["elsevier_api_key"][0], inst, delivery_path, opener=opener)
            tried.append(res)
            if res["fetched"]:
                return {**res, "publisher": pub, "tried": tried}
        else:
            tried.append({"fetched": False, "route": "elsevier_api", "reason": "key_not_configured"})
    elif pub == "wiley":
        if "wiley_tdm_token" in keys:
            res = _try_wiley(norm, keys["wiley_tdm_token"][0], delivery_path, opener=opener)
            tried.append(res)
            if res["fetched"]:
                return {**res, "publisher": pub, "tried": tried}
        else:
            tried.append({"fetched": False, "route": "wiley_tdm_api", "reason": "key_not_configured"})
    elif pub == "springer_nature":
        if "springer_api_key" in keys:
            res = _try_springer(norm, keys["springer_api_key"][0], delivery_path, opener=opener)
            tried.append(res)
            if res["fetched"]:
                return {**res, "publisher": pub, "tried": tried}
        else:
            tried.append({"fetched": False, "route": "springer_api", "reason": "key_not_configured"})
    else:
        tried.append({"fetched": False, "route": "publisher_api", "reason": "no_official_pdf_api"})

    return {"fetched": False, "publisher": pub, "reason": "fallback_to_browser", "tried": tried}
