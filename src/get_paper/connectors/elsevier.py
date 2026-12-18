"""Elsevier ScienceDirect Article Retrieval & Entitlement Connector (docs/04 & docs/05)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from get_paper import __version__
from get_paper.connectors.openalex import normalize_doi
from get_paper.models import ApiUsageRecord
from get_paper.scheduler.rate_limiter import (
    QuotaExceededError,
    TokenBucketRateLimiter,
    parse_rate_limit_headers,
)

ELSEVIER_BASE_URL = "https://api.elsevier.com"

#: Elsevier & clinical imprint DOI prefixes hosted on ScienceDirect.
ELSEVIER_DOI_PREFIXES: tuple[str, ...] = (
    "10.1016/",  # Elsevier / Cell Press / Lancet
    "10.1053/",  # W.B. Saunders / Elsevier
    "10.1067/",  # Mosby / Elsevier
    "10.1072/",  # Elsevier
    "10.1097/",  # Clinical imprint overlaps
    "10.1205/",  # IChemE / Elsevier
    "10.1383/",  # Medicine Publishing / Elsevier
    "10.1532/",  # Elsevier
    "10.1588/",  # Elsevier
    "10.1600/",  # Elsevier
    "10.1618/",  # Elsevier
    "10.2016/",  # Elsevier
    "10.3168/",  # Journal of Dairy Science / Elsevier
)

# Preprint-only DOI prefixes never hosted on ScienceDirect (skip in auto mode to save quota)
NON_ELSEVIER_PREPRINT_PREFIXES = (
    "10.48550/",  # arXiv
    "10.1101/",  # bioRxiv / medRxiv
    "10.21203/",  # Research Square
    "10.64898/",  # bioRxiv (new prefix)
    "10.20944/",  # Preprints.org
    "10.31219/",  # OSF Preprints
)


@dataclass
class FullTextFetchResult:
    """Normalized outcome of attempting to retrieve a paper's full text from any compliant channel."""

    status: str  # fetched | entitlement_denied | not_found | policy_restricted | failed
    source: str  # local_pdf | europe_pmc | openalex_oa | elsevier_sciencedirect | none
    access_type: str  # local_user_pdf | open_access | institutional_subscription | none
    content_format: str = "none"  # pdf_text | xml_parsed | text | none
    text: str | None = None
    abstract_backfill: str | None = None
    entitlement_note: str = ""
    source_url: str | None = None
    pdf_bytes: bytes | None = None
    pdf_path: str | None = None
    discovered_identifiers: dict[str, str] = field(default_factory=dict)
    #: Set when the block is a verification wall (not a plain permission denial), so the
    #: caller can queue the paper for browser-assisted resolution instead of giving up.
    challenge_kind: str = ""
    challenge_marker: str = ""
    #: True when the failure is transient throttling that a backoff retry may clear.
    retryable: bool = False


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _iter_text(elem: ET.Element) -> str:
    return _collapse_ws("".join(elem.itertext()))


def parse_elsevier_xml(xml_text: str) -> tuple[str | None, str | None, bool]:
    """Parse ScienceDirect Article Retrieval XML into `(full_text, abstract, is_oa)`.

    Returns `full_text = None` when Elsevier only returned `coredata` (not entitled).
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None, None, False

    abstract: str | None = None
    title: str | None = None
    is_oa = False
    sections: list[str] = []
    raw_fallback: str | None = None

    for elem in root.iter():
        lname = _local_name(elem.tag)
        if lname == "coredata":
            for child in elem:
                cname = _local_name(child.tag)
                if cname == "description" and not abstract:
                    val = _iter_text(child)
                    if val:
                        abstract = val
                elif cname == "title" and not title:
                    val = _iter_text(child)
                    if val:
                        title = val
                elif cname in ("openaccess", "openaccessArticle"):
                    val = _iter_text(child).lower()
                    if val in ("1", "true", "yes"):
                        is_oa = True
        elif lname == "rawtext" and not raw_fallback:
            val = _iter_text(elem)
            if val:
                raw_fallback = val

    # Walk structured sections inside <body> / <sections> when present
    body_elems = [e for e in root.iter() if _local_name(e.tag) == "body"]
    for body in body_elems:
        for sec in body.iter():
            sname = _local_name(sec.tag)
            if sname == "section":
                heading = ""
                paras: list[str] = []
                for child in sec:
                    cname = _local_name(child.tag)
                    if cname == "section-title":
                        heading = _iter_text(child)
                    elif cname in ("para", "simple-para"):
                        p_text = _iter_text(child)
                        if p_text:
                            paras.append(p_text)
                if heading or paras:
                    block_parts: list[str] = []
                    if heading:
                        block_parts.append(f"## {heading}")
                    block_parts.extend(paras)
                    sections.append("\n\n".join(block_parts))

    if sections:
        parts: list[str] = []
        if title:
            parts.append(f"# {title}")
        if abstract:
            parts.append(f"## Abstract\n\n{abstract}")
        parts.extend(sections)
        full_text = "\n\n".join(parts).strip()
        return (full_text if len(full_text) >= 400 else None), abstract, is_oa

    # Fallback to <rawtext> or <originalText> text if structured <section> tags weren't present
    if raw_fallback and len(raw_fallback) >= 500:
        if abstract and len(raw_fallback) <= len(abstract) + 120:
            return None, abstract, is_oa
        return raw_fallback, abstract, is_oa

    for elem in root.iter():
        if _local_name(elem.tag) == "originalText":
            orig = _iter_text(elem)
            if orig and len(orig) >= 500 and (not abstract or len(orig) > len(abstract) + 150):
                return orig, abstract, is_oa

    return None, abstract, is_oa


def parse_elsevier_json(payload: dict[str, Any]) -> tuple[str | None, str | None, bool]:
    """Parse ScienceDirect JSON response into `(full_text, abstract, is_oa)`."""
    resp = payload.get("full-text-retrieval-response")
    if not isinstance(resp, dict):
        return None, None, False

    coredata = resp.get("coredata") or {}
    abstract_raw = coredata.get("dc:description")
    abstract = _collapse_ws(str(abstract_raw)) if abstract_raw else None
    oa_val = (
        str(coredata.get("openaccess") or coredata.get("openaccessArticle") or "").strip().lower()
    )
    is_oa = oa_val in ("1", "true", "yes")

    orig = resp.get("originalText")
    if isinstance(orig, str):
        cleaned = _collapse_ws(orig)
        if len(cleaned) >= 500 and (not abstract or len(cleaned) > len(abstract) + 150):
            return cleaned, abstract, is_oa
    return None, abstract, is_oa


class ElsevierConnector:
    """Quota-aware ScienceDirect Article Retrieval & Entitlement client."""

    source_name = "elsevier_sciencedirect"

    def __init__(
        self,
        *,
        api_key: str,
        insttoken: str | None = None,
        requests_per_second: float = 5.0,
        rate_limiter: TokenBucketRateLimiter | None = None,
        client: httpx.Client | None = None,
        usage_callback: Callable[[ApiUsageRecord], None] | None = None,
        run_id: str | None = None,
        max_retries: int = 3,
    ) -> None:
        self.api_key = api_key
        self.insttoken = insttoken
        self.rate_limiter = rate_limiter or TokenBucketRateLimiter(requests_per_second)
        self.usage_callback = usage_callback
        self.run_id = run_id
        self.max_retries = max_retries
        self._owns_client = client is None

        headers = {
            "X-ELS-APIKey": api_key,
            "User-Agent": f"get-paper/{__version__}",
        }
        if insttoken:
            headers["X-ELS-Insttoken"] = insttoken

        self._client = client or httpx.Client(
            base_url=ELSEVIER_BASE_URL,
            headers=headers,
            timeout=30.0,
            follow_redirects=True,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> ElsevierConnector:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _get(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        accept: str = "application/xml",
        api_name: str = "elsevier_article_retrieval",
    ) -> httpx.Response:
        url = endpoint if endpoint.startswith("http") else f"{ELSEVIER_BASE_URL}{endpoint}"
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            self.rate_limiter.acquire()
            try:
                response = self._client.get(
                    url,
                    params=params,
                    headers={"Accept": accept},
                )
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt)
                    continue
                raise RuntimeError(f"Elsevier network error on {endpoint}: {exc}") from exc

            rl = parse_rate_limit_headers(response.headers)
            if self.usage_callback is not None and self.run_id is not None:
                self.usage_callback(
                    ApiUsageRecord(
                        run_id=self.run_id,
                        api_name=api_name,
                        request_count=1,
                        quota_limit=rl.limit,
                        quota_remaining=rl.remaining,
                        quota_reset_epoch=rl.reset_epoch,
                    )
                )

            if response.status_code == 429:
                if rl.quota_exceeded:
                    raise QuotaExceededError(
                        f"Elsevier quota exceeded on {api_name}",
                        reset_epoch=rl.reset_epoch,
                    )
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt, retry_after=rl.retry_after)
                    continue
                raise QuotaExceededError(
                    f"Elsevier throttled (429) after {self.max_retries + 1} attempts on {api_name}",
                    reset_epoch=rl.reset_epoch,
                )

            if response.status_code >= 500:
                last_exc = RuntimeError(f"HTTP {response.status_code} from Elsevier")
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt)
                    continue
                raise last_exc

            return response

        raise RuntimeError(f"Elsevier request failed after retries: {last_exc}")

    @staticmethod
    def is_elsevier_doi(doi: str | None) -> bool:
        norm = normalize_doi(doi) or ""
        return any(norm.startswith(prefix) for prefix in ELSEVIER_DOI_PREFIXES)

    @staticmethod
    def is_preprint_skip_doi(doi: str) -> bool:
        norm = normalize_doi(doi) or ""
        return any(norm.startswith(prefix) for prefix in NON_ELSEVIER_PREPRINT_PREFIXES)

    def check_entitlement(self, doi: str) -> tuple[bool | None, str]:
        """Query ScienceDirect Article Entitlement API for a DOI."""
        norm = normalize_doi(doi)
        if not norm:
            return None, "Invalid or missing DOI."
        encoded = quote(norm, safe="/")
        resp = self._get(
            f"/content/article/entitlement/doi/{encoded}",
            accept="application/json",
            api_name="elsevier_entitlement",
        )
        els_status = resp.headers.get("X-ELS-Status", "")
        if resp.status_code == 404:
            return None, "Not hosted on ScienceDirect (404)."
        if resp.status_code in (401, 403):
            return (
                False,
                f"Entitlement check unauthorized ({resp.status_code}): {els_status}".strip(),
            )
        if resp.status_code != 200:
            return None, f"Entitlement check returned HTTP {resp.status_code}."
        try:
            data = resp.json()
            ent = data.get("entitlement-response", {})
            entitled_raw = ent.get("entitled")
            if isinstance(entitled_raw, bool):
                return entitled_raw, str(
                    ent.get("message") or ("Entitled" if entitled_raw else "Not entitled")
                )
            if isinstance(entitled_raw, str):
                entitled = entitled_raw.strip().lower() == "true"
                return entitled, str(
                    ent.get("message") or ("Entitled" if entitled else "Not entitled")
                )
        except Exception:
            pass
        return None, "Could not parse entitlement payload."

    def fetch_article_by_doi(self, doi: str) -> FullTextFetchResult:
        """Fetch full text from ScienceDirect Article Retrieval API honoring institutional entitlement."""
        norm = normalize_doi(doi)
        if not norm:
            return FullTextFetchResult(
                status="not_found",
                source=self.source_name,
                access_type="none",
                entitlement_note="Paper has no DOI.",
            )

        encoded = quote(norm, safe="/")
        endpoint = f"/content/article/doi/{encoded}"
        resp = self._get(
            endpoint,
            params={"view": "FULL"},
            accept="application/xml",
            api_name="elsevier_article_retrieval",
        )
        els_status = resp.headers.get("X-ELS-Status", "").strip()
        source_url = f"{ELSEVIER_BASE_URL}{endpoint}"

        if resp.status_code == 404:
            return FullTextFetchResult(
                status="not_found",
                source=self.source_name,
                access_type="none",
                entitlement_note="Article not found on ScienceDirect (404).",
                source_url=source_url,
            )

        if resp.status_code in (401, 403):
            hint = (
                "Ensure you are on your campus/institutional network or configure "
                "`elsevier.insttoken` via `get-paper config set elsevier.insttoken`."
            )
            detail = f" ({els_status})" if els_status else ""
            return FullTextFetchResult(
                status="entitlement_denied",
                source=self.source_name,
                access_type="none",
                entitlement_note=f"ScienceDirect HTTP {resp.status_code}{detail}. {hint}",
                source_url=source_url,
            )

        if resp.status_code != 200:
            return FullTextFetchResult(
                status="failed",
                source=self.source_name,
                access_type="none",
                entitlement_note=f"ScienceDirect returned HTTP {resp.status_code} ({els_status}).",
                source_url=source_url,
            )

        ctype = resp.headers.get("content-type", "").lower()
        if "json" in ctype:
            try:
                full_text, abstract, is_oa = parse_elsevier_json(resp.json())
            except ValueError:
                full_text, abstract, is_oa = None, None, False
            fmt = "text"
        else:
            full_text, abstract, is_oa = parse_elsevier_xml(resp.text)
            fmt = "xml_parsed"

        if full_text:
            return FullTextFetchResult(
                status="fetched",
                source=self.source_name,
                access_type="open_access" if is_oa else "institutional_subscription",
                content_format=fmt,
                text=full_text,
                abstract_backfill=abstract,
                entitlement_note=(
                    "Retrieved Open Access full text via ScienceDirect API."
                    if is_oa
                    else "Retrieved entitled institutional subscription full text via ScienceDirect API."
                ),
                source_url=source_url,
            )

        # HTTP 200 with metadata/abstract only = institution does not have full-text access (or off-campus IP)
        return FullTextFetchResult(
            status="entitlement_denied",
            source=self.source_name,
            access_type="none",
            abstract_backfill=abstract,
            entitlement_note=(
                "ScienceDirect returned metadata/abstract only (no full-text body). "
                "Verify campus network / VPN, TDM agreement acceptance, or configure `elsevier.insttoken`."
            ),
            source_url=source_url,
        )
