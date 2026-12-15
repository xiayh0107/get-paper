"""Official arXiv Atom API connector (`export.arxiv.org/api/query`) and ID normalization.

Honors arXiv's polite rate limit (1 request per 3 seconds by default), policy-aware disk caching,
and supports keyword/category/author/date-range search, batch ID lookup, and legal arXiv HTML/PDF
full-text acquisition (without touching downstream PDF parsing).
"""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from get_paper import __version__
from get_paper.connectors.base import RawRecordBatch, SourceConnector
from get_paper.connectors.elsevier import FullTextFetchResult
from get_paper.connectors.openalex import normalize_doi
from get_paper.models import (
    ApiUsageRecord,
    AuthorRecord,
    Identifier,
    PaperRecord,
)
from get_paper.scheduler.cache import PolicyAwareCache
from get_paper.scheduler.rate_limiter import QuotaExceededError, TokenBucketRateLimiter

ARXIV_API_URL = "https://export.arxiv.org/api/query"
ARXIV_BATCH_SIZE = 50
ARXIV_DEFAULT_RPS = 0.34  # ~1 request per 3 seconds per arXiv API Terms of Use

_ATOM_NS = "{http://www.w3.org/2005/Atom}"
_OPENSEARCH_NS = "{http://a9.com/-/spec/opensearch/1.1/}"
_ARXIV_NS = "{http://arxiv.org/schemas/atom}"

# New-style (YYMM.NNNN[N][vN]) and legacy (archive[.sub]/YYMMNNN[vN]) arXiv IDs
_ARXIV_NEW_RE = re.compile(r"^(\d{4}\.\d{4,5})(v\d+)?$", re.IGNORECASE)
_ARXIV_OLD_RE = re.compile(r"^([a-z\-]+(?:\.[a-z\-]+)?/\d{7})(v\d+)?$", re.IGNORECASE)

ARXIV_SORT_MAP: dict[str, tuple[str, str]] = {
    "relevance": ("relevance", "descending"),
    "submitted": ("submittedDate", "descending"),
    "updated": ("lastUpdatedDate", "descending"),
    "newest": ("submittedDate", "descending"),
}


def normalize_arxiv_id(raw: str | None, *, keep_version: bool = False) -> str | None:
    """Normalize any arXiv ID, URL, or 10.48550/arXiv.* DOI to canonical form.

    By default strips version suffix (`1706.03762v7` -> `1706.03762`) for stable deduplication.
    Pass `keep_version=True` to retain `vN` when present.
    """
    if not raw:
        return None
    s = raw.strip()
    # Strip DataCite arXiv DOI prefix
    s = re.sub(
        r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?10\.48550/arxiv\.",
        "",
        s,
        flags=re.IGNORECASE,
    )
    # Strip arxiv.org URLs (abs, pdf, html, src, e-print)
    s = re.sub(
        r"^https?://(?:export\.|browse\.)?arxiv\.org/(?:abs|pdf|html|src|e-print)/",
        "",
        s,
        flags=re.IGNORECASE,
    )
    # Strip arXiv: prefix
    s = re.sub(r"^arxiv:\s*", "", s, flags=re.IGNORECASE)
    # Strip query/fragment and trailing .pdf / slash
    s = s.split("?", 1)[0].split("#", 1)[0].strip().rstrip("/")
    s = re.sub(r"\.pdf$", "", s, flags=re.IGNORECASE)

    m_new = _ARXIV_NEW_RE.match(s)
    if m_new:
        base, ver = m_new.group(1), m_new.group(2) or ""
        return f"{base}{ver.lower()}" if keep_version else base

    m_old = _ARXIV_OLD_RE.match(s)
    if m_old:
        base, ver = m_old.group(1).lower(), m_old.group(2) or ""
        return f"{base}{ver.lower()}" if keep_version else base

    return None


def extract_arxiv_id_from_paper(paper: PaperRecord) -> str | None:
    """Return canonical base arXiv ID from a PaperRecord's identifiers, DOI, or OA URL."""
    explicit = paper.get_identifier("arxiv_id")
    if explicit:
        norm = normalize_arxiv_id(explicit)
        if norm:
            return norm

    doi = paper.get_identifier("doi")
    if doi and doi.lower().startswith("10.48550/arxiv."):
        norm = normalize_arxiv_id(doi)
        if norm:
            return norm

    if paper.oa_url and "arxiv.org/" in paper.oa_url.lower():
        norm = normalize_arxiv_id(paper.oa_url)
        if norm:
            return norm

    return None


def _has_arxiv_field_prefix(query: str) -> bool:
    return bool(re.search(r"\b(?:ti|au|abs|co|jr|cat|rn|id|all|submittedDate):", query))


def _format_free_text_query(query: str) -> str:
    """Convert natural/Boolean query text into valid arXiv `search_query` syntax."""
    q = query.strip()
    if not q:
        return ""
    if _has_arxiv_field_prefix(q):
        return q
    # Preserve quoted phrases and simple keywords under `all:`
    tokens = re.findall(r'"[^"]+"|\bANDNOT\b|\bAND\b|\bOR\b|[^\s()]+', q)
    if not tokens:
        return ""
    parts: list[str] = []
    for tok in tokens:
        if tok in ("AND", "OR", "ANDNOT"):
            parts.append(tok)
        else:
            if parts and parts[-1] not in ("AND", "OR", "ANDNOT"):
                parts.append("AND")
            parts.append(f"all:{tok}")
    return " ".join(parts)


def build_arxiv_search_query(
    query: str = "",
    *,
    categories: list[str] | None = None,
    author: str | None = None,
    since: int | None = None,
    until: int | None = None,
    since_days: int | None = None,
    now_utc: datetime | None = None,
) -> str:
    """Build a valid arXiv API `search_query` string from keywords, categories, author, and dates."""
    clauses: list[str] = []

    q_clause = _format_free_text_query(query)
    if q_clause:
        clauses.append(q_clause)

    cleaned_cats = [c.strip() for c in (categories or []) if c and c.strip()]
    if cleaned_cats:
        if len(cleaned_cats) == 1:
            clauses.append(f"cat:{cleaned_cats[0]}")
        else:
            clauses.append("(" + " OR ".join(f"cat:{c}" for c in cleaned_cats) + ")")

    if author and author.strip():
        au = author.strip().strip('"')
        clauses.append(f'au:"{au}"')

    start_stamp: str | None = None
    end_stamp: str | None = None
    if since_days is not None and since_days > 0:
        ref_now = now_utc or datetime.now(UTC)
        start_dt = ref_now - timedelta(days=since_days)
        start_stamp = start_dt.strftime("%Y%m%d%H%M")
        end_stamp = ref_now.strftime("%Y%m%d2359")
    elif since is not None or until is not None:
        start_stamp = f"{since}01010000" if since is not None else "199101010000"
        end_stamp = f"{until}12312359" if until is not None else "209912312359"

    if start_stamp and end_stamp:
        clauses.append(f"submittedDate:[{start_stamp} TO {end_stamp}]")

    if len(clauses) > 1 and q_clause and " " in q_clause and not q_clause.startswith("("):
        clauses[0] = f"({q_clause})"

    return " AND ".join(clauses)


def _collapse_ws(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def parse_arxiv_atom(xml_text: str) -> tuple[list[dict[str, Any]], int | None]:
    """Parse arXiv Atom XML response into `(records, total_results)`."""
    if not xml_text or not xml_text.strip():
        return [], None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return [], None

    total_el = root.find(f"{_OPENSEARCH_NS}totalResults")
    total_count: int | None = None
    if total_el is not None and total_el.text and total_el.text.strip().isdigit():
        total_count = int(total_el.text.strip())

    records: list[dict[str, Any]] = []
    for entry in root.findall(f"{_ATOM_NS}entry"):
        raw_id = _collapse_ws(entry.findtext(f"{_ATOM_NS}id"))
        # arXiv returns a dummy error entry whose id ends with /api/errors#...
        if not raw_id or "/api/errors" in raw_id:
            continue

        versioned_id = normalize_arxiv_id(raw_id, keep_version=True)
        base_id = normalize_arxiv_id(raw_id, keep_version=False)
        if not base_id:
            continue

        title = _collapse_ws(entry.findtext(f"{_ATOM_NS}title"))
        abstract = _collapse_ws(entry.findtext(f"{_ATOM_NS}summary")) or None
        published = _collapse_ws(entry.findtext(f"{_ATOM_NS}published")) or None
        updated = _collapse_ws(entry.findtext(f"{_ATOM_NS}updated")) or None

        year: int | None = None
        if published and len(published) >= 4 and published[:4].isdigit():
            year = int(published[:4])

        authors: list[str] = []
        for au_el in entry.findall(f"{_ATOM_NS}author"):
            name = _collapse_ws(au_el.findtext(f"{_ATOM_NS}name"))
            if name:
                authors.append(name)

        primary_cat_el = entry.find(f"{_ARXIV_NS}primary_category")
        primary_category = (
            primary_cat_el.get("term", "").strip() if primary_cat_el is not None else ""
        ) or None
        categories = [
            cat_el.get("term", "").strip()
            for cat_el in entry.findall(f"{_ATOM_NS}category")
            if cat_el.get("term", "").strip()
        ]
        if not primary_category and categories:
            primary_category = categories[0]

        doi_raw = _collapse_ws(entry.findtext(f"{_ARXIV_NS}doi"))
        journal_doi = normalize_doi(doi_raw) if doi_raw else None
        journal_ref = _collapse_ws(entry.findtext(f"{_ARXIV_NS}journal_ref")) or None
        comment = _collapse_ws(entry.findtext(f"{_ARXIV_NS}comment")) or None

        pdf_url = f"https://arxiv.org/pdf/{base_id}.pdf"
        for link_el in entry.findall(f"{_ATOM_NS}link"):
            if (link_el.get("title") or "").lower() == "pdf" or (
                link_el.get("type") or ""
            ).lower() == "application/pdf":
                href = (link_el.get("href") or "").strip()
                if href:
                    pdf_url = href.replace("http://arxiv.org/", "https://arxiv.org/")
                    if not pdf_url.endswith(".pdf"):
                        pdf_url += ".pdf"
                    break

        records.append(
            {
                "arxiv_id": base_id,
                "arxiv_id_versioned": versioned_id or base_id,
                "doi": journal_doi,
                "title": title or f"Untitled arXiv preprint ({base_id})",
                "abstract": abstract,
                "authors": authors,
                "published": published,
                "updated": updated,
                "year": year,
                "primary_category": primary_category,
                "categories": categories,
                "journal_ref": journal_ref,
                "comment": comment,
                "abs_url": f"https://arxiv.org/abs/{base_id}",
                "pdf_url": pdf_url,
                "html_url": f"https://arxiv.org/html/{base_id}",
                "src_url": f"https://arxiv.org/e-print/{base_id}",
                "source": "arxiv",
            }
        )

    return records, total_count


class ArxivConnector(SourceConnector):
    """Official arXiv Atom API connector with polite rate limiting and disk caching."""

    source_name = "arxiv"

    def __init__(
        self,
        *,
        requests_per_second: float = ARXIV_DEFAULT_RPS,
        cache: PolicyAwareCache | None = None,
        cache_ttl_seconds: int = 21600,
        rate_limiter: TokenBucketRateLimiter | None = None,
        client: httpx.Client | None = None,
        usage_callback: Callable[[ApiUsageRecord], None] | None = None,
        run_id: str | None = None,
        max_retries: int = 3,
    ) -> None:
        self.cache = cache
        self.cache_ttl_seconds = cache_ttl_seconds
        self.rate_limiter = rate_limiter or TokenBucketRateLimiter(requests_per_second)
        self.usage_callback = usage_callback
        self.run_id = run_id
        self.max_retries = max_retries
        self._owns_client = client is None
        self._client = client or httpx.Client(
            headers={"User-Agent": f"get-paper/{__version__} (academic arXiv client)"},
            timeout=30.0,
            follow_redirects=True,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> ArxivConnector:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _request_atom(
        self,
        params: dict[str, Any],
        *,
        api_name: str,
    ) -> tuple[str, bool]:
        if self.cache is not None and self.cache_ttl_seconds > 0:
            cached = self.cache.get(self.source_name, api_name, params, self.cache_ttl_seconds)
            if isinstance(cached, dict) and isinstance(cached.get("xml"), str):
                return cached["xml"], True

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            self.rate_limiter.acquire()
            try:
                resp = self._client.get(ARXIV_API_URL, params=params)
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt)
                    continue
                raise RuntimeError(f"arXiv API network error: {exc}") from exc

            if self.usage_callback is not None and self.run_id is not None:
                self.usage_callback(
                    ApiUsageRecord(run_id=self.run_id, api_name=api_name, request_count=1)
                )

            if resp.status_code == 429:
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt)
                    continue
                raise QuotaExceededError("arXiv API rate limit (429) exceeded after retries.")

            if resp.status_code >= 500:
                last_exc = RuntimeError(f"HTTP {resp.status_code} from arXiv API")
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt)
                    continue
                raise last_exc

            resp.raise_for_status()
            xml_text = resp.text
            if self.cache is not None and self.cache_ttl_seconds > 0:
                self.cache.set(
                    self.source_name,
                    api_name,
                    params,
                    {"xml": xml_text},
                    ttl_seconds=self.cache_ttl_seconds,
                )
            return xml_text, False

        raise RuntimeError(f"arXiv request failed after retries: {last_exc}")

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
        categories: list[str] | None = None,
        author: str | None = None,
        since_days: int | None = None,
        sort: str = "relevance",
    ) -> RawRecordBatch:
        """Query the official arXiv Atom API with pagination and optional category/author/date filters."""
        start = 0 if cursor in ("*", "", None) else int(cursor)
        max_results = max(1, min(per_page, 200))

        eff_cats = list(categories or [])
        eff_author = author
        eff_since_days = since_days
        eff_sort = sort
        if extra_filters:
            if not eff_cats and extra_filters.get("categories"):
                raw_cats = extra_filters["categories"]
                eff_cats = raw_cats if isinstance(raw_cats, list) else [str(raw_cats)]
            if not eff_author and extra_filters.get("author"):
                eff_author = str(extra_filters["author"])
            if eff_since_days is None and extra_filters.get("since_days") is not None:
                eff_since_days = int(extra_filters["since_days"])
            if extra_filters.get("sort"):
                eff_sort = str(extra_filters["sort"])

        search_query = build_arxiv_search_query(
            query,
            categories=eff_cats or None,
            author=eff_author,
            since=since,
            until=until,
            since_days=eff_since_days,
        )
        if not search_query:
            return RawRecordBatch(records=[], total_count=0, api_name="arxiv_search")

        sort_by, sort_order = ARXIV_SORT_MAP.get(eff_sort.lower(), ("relevance", "descending"))
        params = {
            "search_query": search_query,
            "start": str(max(0, start)),
            "max_results": str(max_results),
            "sortBy": sort_by,
            "sortOrder": sort_order,
        }
        xml_text, cache_hit = self._request_atom(params, api_name="arxiv_search")
        records, total_count = parse_arxiv_atom(xml_text)

        next_offset = start + len(records)
        has_more = (
            bool(records)
            and (total_count is None or next_offset < total_count)
            and len(records) >= max_results
        )
        next_cursor = str(next_offset) if has_more else None

        return RawRecordBatch(
            records=records,
            total_count=total_count if total_count is not None else len(records),
            next_cursor=next_cursor,
            api_name="arxiv_search",
            requests_made=0 if cache_hit else 1,
            cache_hits=1 if cache_hit else 0,
        )

    def fetch_raw_by_ids(self, arxiv_ids: list[str]) -> tuple[list[dict[str, Any]], int, int]:
        """Batch-fetch parsed arXiv dicts by ID list, preserving input order."""
        cleaned = [aid for raw in arxiv_ids if (aid := normalize_arxiv_id(raw)) is not None]
        unique_ids = list(dict.fromkeys(cleaned))
        if not unique_ids:
            return [], 0, 0

        by_id: dict[str, dict[str, Any]] = {}
        requests_made = 0
        cache_hits = 0

        for idx in range(0, len(unique_ids), ARXIV_BATCH_SIZE):
            chunk = unique_ids[idx : idx + ARXIV_BATCH_SIZE]
            params = {
                "id_list": ",".join(chunk),
                "start": "0",
                "max_results": str(len(chunk)),
            }
            xml_text, hit = self._request_atom(params, api_name="arxiv_id_lookup")
            if hit:
                cache_hits += 1
            else:
                requests_made += 1
            parsed, _ = parse_arxiv_atom(xml_text)
            for rec in parsed:
                by_id[rec["arxiv_id"]] = rec

        ordered = [by_id[aid] for aid in unique_ids if aid in by_id]
        return ordered, requests_made, cache_hits

    def fetch_by_ids(self, source_ids: list[str]) -> list[PaperRecord]:
        """Batch-fetch arXiv preprints and normalize them into PaperRecords."""
        raw_records, _, _ = self.fetch_raw_by_ids(source_ids)
        return [self.normalize(r) for r in raw_records]

    def normalize(self, raw_record: dict[str, Any]) -> PaperRecord:
        """Convert a parsed arXiv Atom dict into a canonical PaperRecord."""
        arxiv_id = str(raw_record["arxiv_id"])
        doi = normalize_doi(raw_record.get("doi"))

        canonical_id = f"doi:{doi}" if doi else f"arxiv:{arxiv_id}"
        identifiers: list[Identifier] = [
            Identifier(id_type="arxiv_id", id_value=arxiv_id, source=self.source_name)
        ]
        if doi:
            identifiers.append(Identifier(id_type="doi", id_value=doi, source=self.source_name))

        authors: list[AuthorRecord] = []
        for idx, raw_name in enumerate(raw_record.get("authors") or []):
            name = str(raw_name).strip()
            if not name:
                continue
            auth_hash = hashlib.sha1(name.lower().encode("utf-8")).hexdigest()[:12]
            authors.append(
                AuthorRecord(
                    id=f"auth:arxiv:{auth_hash}",
                    display_name=name,
                    author_order=idx,
                )
            )

        primary_cat = raw_record.get("primary_category")
        journal_ref = raw_record.get("journal_ref")
        source_title = journal_ref or (f"arXiv ({primary_cat})" if primary_cat else "arXiv")
        pdf_url = raw_record.get("pdf_url") or f"https://arxiv.org/pdf/{arxiv_id}.pdf"
        abstract = raw_record.get("abstract")

        return PaperRecord(
            id=canonical_id,
            title=raw_record.get("title") or f"Untitled arXiv preprint ({arxiv_id})",
            abstract=abstract,
            abstract_source="arxiv_atom" if abstract else "missing",
            publication_year=raw_record.get("year"),
            source_title=source_title,
            document_type="preprint",
            citation_count=None,
            is_oa=True,
            oa_status="green",
            oa_url=pdf_url,
            license=None,
            is_stub=False,
            raw_source=self.source_name,
            identifiers=identifiers,
            authors=authors,
        )


def fetch_arxiv_full_text(
    paper: PaperRecord,
    *,
    client: httpx.Client | None = None,
    prefer_pdf: bool = False,
) -> FullTextFetchResult:
    """Retrieve official arXiv full text via native arXiv HTML5 (no PDF parsing) or direct OA PDF."""
    from get_paper.connectors.fulltext import (
        MAX_OA_DOWNLOAD_BYTES,
        _html_to_text,
        extract_text_from_pdf_bytes,
        http_get_with_retry,
    )

    arxiv_id = extract_arxiv_id_from_paper(paper)
    if not arxiv_id:
        return FullTextFetchResult(
            status="not_found",
            source="arxiv",
            access_type="none",
            entitlement_note="Paper has no arXiv ID for direct arXiv retrieval.",
        )

    owns_client = client is None
    http_client = client or httpx.Client(
        headers={"User-Agent": f"get-paper/{__version__} (academic arXiv fetcher)"},
        timeout=30.0,
        follow_redirects=True,
    )
    html_url = f"https://arxiv.org/html/{arxiv_id}"
    pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"

    try:
        # 1. Native arXiv HTML5 when not preferring archival PDF (zero PDF parsing!)
        if not prefer_pdf:
            resp_html, _ = http_get_with_retry(http_client, html_url)
            if (
                resp_html is not None
                and resp_html.status_code == 200
                and "html" in resp_html.headers.get("content-type", "").lower()
            ):
                text = _html_to_text(resp_html.text)
                if len(text) >= 1500 and "no html is available" not in text[:800].lower():
                    return FullTextFetchResult(
                        status="fetched",
                        source="arxiv_html",
                        access_type="open_access",
                        content_format="text",
                        text=text,
                        entitlement_note=f"Retrieved official arXiv HTML5 full text ({arxiv_id}).",
                        source_url=html_url,
                        discovered_identifiers={"arxiv_id": arxiv_id},
                    )

        # 2. Direct arXiv OA PDF (archives original PDF binary into pdfs/)
        resp_pdf, err = http_get_with_retry(http_client, pdf_url)
        if resp_pdf is None:
            return FullTextFetchResult(
                status="failed",
                source="arxiv",
                access_type="open_access",
                entitlement_note=err or f"Network error downloading arXiv PDF {arxiv_id}.",
                source_url=pdf_url,
                discovered_identifiers={"arxiv_id": arxiv_id},
            )
        if resp_pdf.status_code != 200:
            return FullTextFetchResult(
                status="not_found",
                source="arxiv",
                access_type="none",
                entitlement_note=f"arXiv PDF returned HTTP {resp_pdf.status_code} for {arxiv_id}.",
                source_url=pdf_url,
                discovered_identifiers={"arxiv_id": arxiv_id},
            )
        if len(resp_pdf.content) > MAX_OA_DOWNLOAD_BYTES:
            return FullTextFetchResult(
                status="failed",
                source="arxiv",
                access_type="open_access",
                entitlement_note=f"arXiv PDF exceeded {MAX_OA_DOWNLOAD_BYTES // (1024 * 1024)} MB safety cap.",
                source_url=pdf_url,
                discovered_identifiers={"arxiv_id": arxiv_id},
            )
        if resp_pdf.content[:5] != b"%PDF-":
            return FullTextFetchResult(
                status="failed",
                source="arxiv",
                access_type="open_access",
                entitlement_note=f"arXiv PDF endpoint did not return a valid PDF binary for {arxiv_id}.",
                source_url=pdf_url,
                discovered_identifiers={"arxiv_id": arxiv_id},
            )

        try:
            text = extract_text_from_pdf_bytes(resp_pdf.content)
        except Exception as exc:
            return FullTextFetchResult(
                status="failed",
                source="arxiv",
                access_type="open_access",
                entitlement_note=f"Downloaded arXiv PDF {arxiv_id} but text extraction failed: {exc}",
                source_url=pdf_url,
                discovered_identifiers={"arxiv_id": arxiv_id},
            )
        if len(text) < 400:
            return FullTextFetchResult(
                status="failed",
                source="arxiv",
                access_type="open_access",
                entitlement_note=f"arXiv PDF {arxiv_id} yielded <400 chars.",
                source_url=pdf_url,
                discovered_identifiers={"arxiv_id": arxiv_id},
            )
        return FullTextFetchResult(
            status="fetched",
            source="arxiv_pdf",
            access_type="open_access",
            content_format="pdf_text",
            text=text,
            entitlement_note=f"Downloaded and archived Open Access arXiv PDF ({arxiv_id}).",
            source_url=pdf_url,
            pdf_bytes=resp_pdf.content,
            discovered_identifiers={"arxiv_id": arxiv_id},
        )
    finally:
        if owns_client:
            http_client.close()
