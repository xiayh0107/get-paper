"""Semantic Scholar Academic Graph API connector (search, title match, ID lookup, OA PDF discovery).

Polite defaults: 1.0 req/s without an API key (5.0 req/s with `s2.api_key` / `S2_API_KEY`).
Degrades gracefully on HTTP 429 so caller workflows can fall back to OpenAlex / arXiv / PubMed.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import quote

import httpx

from get_paper import __version__
from get_paper.connectors.arxiv import normalize_arxiv_id
from get_paper.connectors.base import RawRecordBatch, SourceConnector
from get_paper.connectors.openalex import normalize_doi, normalize_pmcid
from get_paper.models import ApiUsageRecord, AuthorRecord, Identifier, PaperRecord
from get_paper.scheduler.cache import PolicyAwareCache
from get_paper.scheduler.rate_limiter import (
    QuotaExceededError,
    TokenBucketRateLimiter,
    parse_rate_limit_headers,
)

S2_BASE_URL = "https://api.semanticscholar.org/graph/v1"
S2_PAPER_FIELDS = (
    "paperId,externalIds,title,abstract,year,venue,citationCount,"
    "isOpenAccess,openAccessPdf,publicationTypes,authors,url"
)
S2_BATCH_SIZE = 100


def _norm_title_cmp(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


class SemanticScholarConnector(SourceConnector):
    """Semantic Scholar Academic Graph connector with caching and polite throttling."""

    source_name = "semantic_scholar"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        requests_per_second: float | None = None,
        cache: PolicyAwareCache | None = None,
        cache_ttl_seconds: int = 21600,
        rate_limiter: TokenBucketRateLimiter | None = None,
        client: httpx.Client | None = None,
        usage_callback: Callable[[ApiUsageRecord], None] | None = None,
        run_id: str | None = None,
        max_retries: int = 2,
    ) -> None:
        self.api_key = api_key
        self.cache = cache
        self.cache_ttl_seconds = cache_ttl_seconds
        default_rps = 5.0 if api_key else 1.0
        rps = requests_per_second if requests_per_second is not None else default_rps
        self.rate_limiter = rate_limiter or TokenBucketRateLimiter(rps)
        self.usage_callback = usage_callback
        self.run_id = run_id
        self.max_retries = max_retries
        self._owns_client = client is None

        headers = {"Accept": "application/json", "User-Agent": f"get-paper/{__version__}"}
        if api_key:
            headers["x-api-key"] = api_key

        self._client = client or httpx.Client(
            base_url=S2_BASE_URL,
            headers=headers,
            timeout=20.0,
            follow_redirects=True,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> SemanticScholarConnector:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _record_usage(self, api_name: str, response: httpx.Response | None = None) -> None:
        if self.usage_callback is not None and self.run_id is not None:
            rl = parse_rate_limit_headers(response.headers) if response is not None else None
            self.usage_callback(
                ApiUsageRecord(
                    run_id=self.run_id,
                    api_name=api_name,
                    request_count=1,
                    quota_limit=rl.limit if rl else None,
                    quota_remaining=rl.remaining if rl else None,
                    quota_reset_epoch=rl.reset_epoch if rl else None,
                )
            )

    def _request_json(
        self,
        endpoint: str,
        params: dict[str, Any],
        *,
        api_name: str,
        allow_404: bool = False,
        graceful_429: bool = False,
    ) -> tuple[dict[str, Any] | None, bool]:
        cache_params = {"endpoint": endpoint, **params}
        if self.cache is not None and self.cache_ttl_seconds > 0:
            cached = self.cache.get(
                self.source_name, api_name, cache_params, self.cache_ttl_seconds
            )
            if isinstance(cached, dict):
                return cached, True

        url = endpoint if endpoint.startswith("http") else f"{S2_BASE_URL}{endpoint}"
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            self.rate_limiter.acquire()
            try:
                resp = self._client.get(url, params=params)
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt)
                    continue
                if graceful_429:
                    return None, False
                raise RuntimeError(f"Semantic Scholar network error on {endpoint}: {exc}") from exc

            self._record_usage(api_name, resp)

            if resp.status_code == 404 and allow_404:
                return None, False

            if resp.status_code == 429:
                rl = parse_rate_limit_headers(resp.headers)
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt, retry_after=rl.retry_after)
                    continue
                if graceful_429:
                    return None, False
                raise QuotaExceededError(
                    "Semantic Scholar rate limit (429) exceeded. Configure `get-paper config set s2.api_key` "
                    "for dedicated quota, or retry later.",
                    reset_epoch=rl.reset_epoch,
                )

            if resp.status_code >= 500:
                last_exc = RuntimeError(f"HTTP {resp.status_code} from Semantic Scholar")
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt)
                    continue
                if graceful_429:
                    return None, False
                raise last_exc

            resp.raise_for_status()
            payload = resp.json()
            if isinstance(payload, dict) and self.cache is not None and self.cache_ttl_seconds > 0:
                self.cache.set(
                    self.source_name,
                    api_name,
                    cache_params,
                    payload,
                    ttl_seconds=self.cache_ttl_seconds,
                )
            return payload if isinstance(payload, dict) else None, False

        if graceful_429:
            return None, False
        raise RuntimeError(f"Semantic Scholar request failed after retries: {last_exc}")

    def search(
        self,
        query: str,
        *,
        since: int | None = None,
        until: int | None = None,
        document_types: list[str] | None = None,
        extra_filters: dict[str, Any] | None = None,
        cursor: str = "*",
        per_page: int = 50,
        open_access_only: bool = False,
    ) -> RawRecordBatch:
        """Search Semantic Scholar `/paper/search` with optional year and OA filters."""
        offset = 0 if cursor in ("*", "", None) else int(cursor)
        limit = max(1, min(per_page, 100))

        params: dict[str, Any] = {
            "query": query.strip(),
            "offset": offset,
            "limit": limit,
            "fields": S2_PAPER_FIELDS,
        }
        if since is not None or until is not None:
            start_y = str(since) if since is not None else ""
            end_y = str(until) if until is not None else ""
            params["year"] = f"{start_y}-{end_y}"
        if open_access_only or (extra_filters and extra_filters.get("open_access_only")):
            params["openAccessPdf"] = ""

        payload, cache_hit = self._request_json("/paper/search", params, api_name="s2_paper_search")
        if not payload:
            return RawRecordBatch(records=[], total_count=0, api_name="s2_paper_search")

        records = payload.get("data") or []
        total_count = payload.get("total")
        next_off = payload.get("next")
        next_cursor = str(next_off) if (next_off is not None and records) else None
        return RawRecordBatch(
            records=records,
            total_count=int(total_count) if total_count is not None else len(records),
            next_cursor=next_cursor,
            api_name="s2_paper_search",
            requests_made=0 if cache_hit else 1,
            cache_hits=1 if cache_hit else 0,
        )

    def fetch_raw_paper(
        self, paper_ref: str, *, graceful: bool = True
    ) -> tuple[dict[str, Any] | None, bool]:
        """Fetch a single S2 paper by `DOI:...`, `ARXIV:...`, `PMID:...`, `PMCID:...`, or S2 ID."""
        encoded = quote(paper_ref.strip(), safe=":/")
        return self._request_json(
            f"/paper/{encoded}",
            {"fields": S2_PAPER_FIELDS},
            api_name="s2_paper_detail",
            allow_404=True,
            graceful_429=graceful,
        )

    def fetch_paper_for_record(self, paper: PaperRecord) -> dict[str, Any] | None:
        """Resolve an existing PaperRecord against Semantic Scholar using its best external ID."""
        doi = normalize_doi(paper.get_identifier("doi"))
        if doi:
            rec, _ = self.fetch_raw_paper(f"DOI:{doi}", graceful=True)
            if rec:
                return rec
        arxiv_id = normalize_arxiv_id(paper.get_identifier("arxiv_id"))
        if arxiv_id:
            rec, _ = self.fetch_raw_paper(f"ARXIV:{arxiv_id}", graceful=True)
            if rec:
                return rec
        pmid = paper.get_identifier("pmid")
        if pmid:
            rec, _ = self.fetch_raw_paper(f"PMID:{pmid}", graceful=True)
            if rec:
                return rec
        s2_id = paper.get_identifier("s2_id")
        if s2_id:
            rec, _ = self.fetch_raw_paper(s2_id, graceful=True)
            if rec:
                return rec
        return None

    def lookup_oa_pdf_url(
        self, paper: PaperRecord
    ) -> tuple[str | None, str | None, dict[str, str]]:
        """Return `(oa_pdf_url, abstract_backfill, discovered_ids)` from Semantic Scholar."""
        raw = self.fetch_paper_for_record(paper)
        if not raw:
            return None, None, {}
        oa_obj = raw.get("openAccessPdf") or {}
        pdf_url = str(oa_obj.get("url") or "").strip() or None
        abstract = str(raw.get("abstract") or "").strip() or None
        discovered: dict[str, str] = {}
        ext = raw.get("externalIds") or {}
        if ext.get("ArXiv"):
            aid = normalize_arxiv_id(str(ext["ArXiv"]))
            if aid:
                discovered["arxiv_id"] = aid
        if ext.get("PubMed"):
            discovered["pmid"] = str(ext["PubMed"]).strip()
        if ext.get("PubMedCentral"):
            pmcid = normalize_pmcid(str(ext["PubMedCentral"]))
            if pmcid:
                discovered["pmcid"] = pmcid
        if raw.get("paperId"):
            discovered["s2_id"] = str(raw["paperId"]).strip()
        return pdf_url, abstract, discovered

    def match_title(self, title: str, *, min_similarity: float = 0.85) -> PaperRecord | None:
        """Resolve an exact or near-exact paper title via `/paper/search/match` with similarity guard."""
        cleaned = title.strip()
        if not cleaned:
            return None
        payload, _ = self._request_json(
            "/paper/search/match",
            {"query": cleaned, "fields": S2_PAPER_FIELDS},
            api_name="s2_title_match",
            allow_404=True,
            graceful_429=True,
        )
        if not payload:
            return None
        candidates = payload.get("data") or []
        if not candidates:
            return None
        best = candidates[0]
        target_norm = _norm_title_cmp(cleaned)
        cand_norm = _norm_title_cmp(str(best.get("title") or ""))
        if not cand_norm:
            return None
        sim = SequenceMatcher(None, target_norm, cand_norm).ratio()
        if sim < min_similarity and target_norm not in cand_norm:
            return None
        return self.normalize(best)

    def fetch_by_ids(self, source_ids: list[str]) -> list[PaperRecord]:
        """Fetch papers by S2 IDs or prefixed IDs (`DOI:...`, `ARXIV:...`, `PMID:...`)."""
        unique_ids = list(dict.fromkeys(s.strip() for s in source_ids if s and s.strip()))
        records: list[PaperRecord] = []
        for sid in unique_ids:
            raw, _ = self.fetch_raw_paper(sid, graceful=True)
            if raw:
                records.append(self.normalize(raw))
        return records

    def normalize(self, raw_record: dict[str, Any]) -> PaperRecord:
        """Convert a Semantic Scholar paper JSON dict into a canonical PaperRecord."""
        ext = raw_record.get("externalIds") or {}
        doi = normalize_doi(ext.get("DOI"))
        arxiv_id = normalize_arxiv_id(ext.get("ArXiv"))
        pmid = str(ext.get("PubMed") or "").strip() or None
        pmcid = normalize_pmcid(ext.get("PubMedCentral"))
        s2_id = str(raw_record.get("paperId") or "").strip() or None

        identifiers: list[Identifier] = []
        if doi:
            identifiers.append(Identifier(id_type="doi", id_value=doi, source=self.source_name))
        if arxiv_id:
            identifiers.append(
                Identifier(id_type="arxiv_id", id_value=arxiv_id, source=self.source_name)
            )
        if pmid and pmid.isdigit():
            identifiers.append(Identifier(id_type="pmid", id_value=pmid, source=self.source_name))
        if pmcid:
            identifiers.append(Identifier(id_type="pmcid", id_value=pmcid, source=self.source_name))
        if s2_id:
            identifiers.append(Identifier(id_type="s2_id", id_value=s2_id, source=self.source_name))

        title = (
            str(raw_record.get("title") or "").strip()
            or f"Untitled S2 paper ({s2_id or 'unknown'})"
        )
        abstract = str(raw_record.get("abstract") or "").strip() or None
        year_raw = raw_record.get("year")
        year = int(year_raw) if isinstance(year_raw, int) else None
        cit_raw = raw_record.get("citationCount")
        citation_count = int(cit_raw) if isinstance(cit_raw, int) else None

        oa_obj = raw_record.get("openAccessPdf") or {}
        oa_pdf_url = str(oa_obj.get("url") or "").strip() or None
        is_oa = bool(raw_record.get("isOpenAccess")) or bool(oa_pdf_url) or bool(arxiv_id)
        oa_url = oa_pdf_url or (f"https://arxiv.org/pdf/{arxiv_id}.pdf" if arxiv_id else None)
        oa_status = "green" if (arxiv_id or pmcid) else ("gold" if oa_pdf_url else "closed")

        pub_types = [str(pt).lower() for pt in (raw_record.get("publicationTypes") or [])]
        if any("review" in pt for pt in pub_types):
            doc_type = "review"
        elif arxiv_id and not doi:
            doc_type = "preprint"
        else:
            doc_type = "article"

        authors: list[AuthorRecord] = []
        for idx, au in enumerate(raw_record.get("authors") or []):
            name = str(au.get("name") or "").strip()
            if not name:
                continue
            au_id = str(au.get("authorId") or "").strip()
            ah = hashlib.sha1(name.lower().encode("utf-8")).hexdigest()[:12]
            authors.append(
                AuthorRecord(
                    id=f"auth:s2:{au_id}" if au_id else f"auth:s2name:{ah}",
                    display_name=name,
                    author_order=idx,
                )
            )

        if doi:
            canonical_id = f"doi:{doi}"
        elif arxiv_id:
            canonical_id = f"arxiv:{arxiv_id}"
        elif pmid and pmid.isdigit():
            canonical_id = f"pmid:{pmid}"
        elif s2_id:
            canonical_id = f"s2:{s2_id}"
        else:
            th = hashlib.sha1(f"{title.lower()}:{year}".encode()).hexdigest()[:16]
            canonical_id = f"fp:{th}"

        return PaperRecord(
            id=canonical_id,
            title=title,
            abstract=abstract,
            abstract_source="semantic_scholar" if abstract else "missing",
            publication_year=year,
            source_title=str(raw_record.get("venue") or "").strip() or None,
            document_type=doc_type,
            citation_count=citation_count,
            is_oa=is_oa,
            oa_status=oa_status,
            oa_url=oa_url,
            license=None,
            is_stub=False,
            raw_source=self.source_name,
            identifiers=identifiers,
            authors=authors,
        )
