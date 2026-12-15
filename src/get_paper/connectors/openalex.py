"""OpenAlex SourceConnector with Polite Pool, inverted-index abstracts, and batch citation fetch."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from difflib import SequenceMatcher
from typing import Any

import httpx

from get_paper import __version__
from get_paper.connectors.base import RawRecordBatch, SourceConnector
from get_paper.models import (
    AffiliationRecord,
    ApiUsageRecord,
    AuthorRecord,
    Identifier,
    PaperRecord,
)
from get_paper.scheduler.cache import PolicyAwareCache
from get_paper.scheduler.rate_limiter import (
    QuotaExceededError,
    TokenBucketRateLimiter,
    parse_rate_limit_headers,
)

OPENALEX_BASE_URL = "https://api.openalex.org"
OPENALEX_BATCH_SIZE = 50


def normalize_doi(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip()
    cleaned = re.sub(r"^https?://(dx\.)?doi\.org/", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip().lower()
    return cleaned or None


def normalize_pmcid(raw: str | None) -> str | None:
    """Normalize any PMCID variant (URL, bare digits, lowercase) to canonical `PMC<digits>`."""
    if not raw:
        return None
    cleaned = raw.strip()
    cleaned = re.sub(
        r"^https?://(?:www\.|pmc\.)?ncbi\.nlm\.nih\.gov/(?:pmc/)?articles/",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = cleaned.strip().strip("/")
    m = re.fullmatch(r"(?:pmc)?(\d+)", cleaned, flags=re.IGNORECASE)
    if not m:
        return None
    return f"PMC{m.group(1)}"


def strip_openalex_prefix(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip()
    cleaned = re.sub(r"^https?://openalex\.org/", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip() or None


def strip_id_prefix(raw: str | None, pattern: str) -> str | None:
    if not raw:
        return None
    cleaned = re.sub(pattern, "", raw.strip(), flags=re.IGNORECASE).strip("/")
    return cleaned or None


def reconstruct_abstract(inverted_index: dict[str, list[int]] | None) -> tuple[str | None, str]:
    """Deterministically reconstruct plain-text abstract from OpenAlex abstract_inverted_index."""
    if not inverted_index or not isinstance(inverted_index, dict):
        return None, "missing"

    positioned: list[tuple[int, str]] = []
    for token, positions in inverted_index.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int) and pos >= 0:
                positioned.append((pos, str(token)))

    if not positioned:
        return None, "missing"

    positioned.sort(key=lambda item: item[0])
    text = " ".join(token for _, token in positioned).strip()
    text = re.sub(r"\s+", " ", text)
    if not text:
        return None, "missing"
    return text, "openalex_inverted"


class OpenAlexConnector(SourceConnector):
    """Production-ready OpenAlex connector honoring Polite Pool, caching, and batching."""

    source_name = "openalex"

    def __init__(
        self,
        *,
        mailto: str | None = None,
        api_key: str | None = None,
        requests_per_second: float = 5.0,
        cache: PolicyAwareCache | None = None,
        cache_ttl_seconds: int = 21600,
        rate_limiter: TokenBucketRateLimiter | None = None,
        client: httpx.Client | None = None,
        usage_callback: Callable[[ApiUsageRecord], None] | None = None,
        run_id: str | None = None,
        max_retries: int = 4,
    ) -> None:
        self.mailto = mailto
        self.api_key = api_key
        self.cache = cache
        self.cache_ttl_seconds = cache_ttl_seconds
        self.rate_limiter = rate_limiter or TokenBucketRateLimiter(requests_per_second)
        self.usage_callback = usage_callback
        self.run_id = run_id
        self.max_retries = max_retries
        self._owns_client = client is None

        ua = f"get-paper/{__version__}"
        if mailto:
            ua += f" (mailto:{mailto})"
        headers = {"Accept": "application/json", "User-Agent": ua}
        self._client = client or httpx.Client(
            base_url=OPENALEX_BASE_URL,
            headers=headers,
            timeout=30.0,
            follow_redirects=True,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> OpenAlexConnector:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _request_json(
        self,
        endpoint: str,
        params: dict[str, Any],
        *,
        api_name: str,
        ttl_override: int | None = None,
    ) -> tuple[dict[str, Any], bool, int | None]:
        """Execute a cached, rate-limited GET against OpenAlex.

        Returns `(payload, was_cache_hit, quota_remaining)`.
        """
        ttl = self.cache_ttl_seconds if ttl_override is None else ttl_override
        cache_params = {"endpoint": endpoint, **{k: v for k, v in params.items() if k != "api_key"}}

        if self.cache is not None and ttl > 0:
            cached = self.cache.get(self.source_name, api_name, cache_params, ttl)
            if cached is not None:
                return cached, True, None

        req_params = dict(params)
        if self.mailto:
            req_params["mailto"] = self.mailto
        if self.api_key:
            req_params["api_key"] = self.api_key

        url = endpoint if endpoint.startswith("http") else f"{OPENALEX_BASE_URL}{endpoint}"

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            self.rate_limiter.acquire()
            try:
                response = self._client.get(url, params=req_params)
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt)
                    continue
                raise RuntimeError(f"OpenAlex network error on {endpoint}: {exc}") from exc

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
                        f"OpenAlex quota exceeded on {api_name}", reset_epoch=rl.reset_epoch
                    )
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt, retry_after=rl.retry_after)
                    continue
                raise QuotaExceededError(
                    f"OpenAlex throttled (429) after {self.max_retries + 1} attempts on {api_name}",
                    reset_epoch=rl.reset_epoch,
                )

            if response.status_code >= 500:
                last_exc = RuntimeError(f"HTTP {response.status_code} from OpenAlex")
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt)
                    continue
                raise last_exc

            response.raise_for_status()
            payload = response.json()

            if self.cache is not None and ttl > 0:
                self.cache.set(
                    self.source_name,
                    api_name,
                    cache_params,
                    payload,
                    ttl_seconds=ttl,
                    quota_remaining=rl.remaining,
                )
            return payload, False, rl.remaining

        raise RuntimeError(f"OpenAlex request failed after retries: {last_exc}")

    @staticmethod
    def build_filter_string(
        *,
        since: int | None = None,
        until: int | None = None,
        document_types: list[str] | None = None,
        extra_filters: dict[str, Any] | None = None,
    ) -> str | None:
        parts: list[str] = []
        if since is not None:
            parts.append(f"from_publication_date:{since}-01-01")
        if until is not None:
            parts.append(f"to_publication_date:{until}-12-31")
        if document_types:
            cleaned_types = [t.strip().lower() for t in document_types if t.strip()]
            if cleaned_types:
                parts.append("type:" + "|".join(cleaned_types))
        if extra_filters:
            for key, value in sorted(extra_filters.items()):
                if isinstance(value, bool):
                    parts.append(f"{key}:{'true' if value else 'false'}")
                elif isinstance(value, list):
                    parts.append(f"{key}:{'|'.join(str(v) for v in value)}")
                elif value is not None:
                    parts.append(f"{key}:{value}")
        return ",".join(parts) if parts else None

    def search(
        self,
        query: str,
        *,
        since: int | None = None,
        until: int | None = None,
        document_types: list[str] | None = None,
        extra_filters: dict[str, Any] | None = None,
        cursor: str = "*",
        per_page: int = 200,
    ) -> RawRecordBatch:
        params: dict[str, Any] = {
            "per-page": max(1, min(per_page, 200)),
            "cursor": cursor,
        }
        if query.strip():
            params["search"] = query.strip()

        filter_str = self.build_filter_string(
            since=since,
            until=until,
            document_types=document_types,
            extra_filters=extra_filters,
        )
        if filter_str:
            params["filter"] = filter_str

        payload, cache_hit, quota_rem = self._request_json(
            "/works", params, api_name="openalex_works_search"
        )
        meta = payload.get("meta") or {}
        results = payload.get("results") or []
        return RawRecordBatch(
            records=results,
            total_count=meta.get("count"),
            next_cursor=meta.get("next_cursor"),
            api_name="openalex_works_search",
            requests_made=0 if cache_hit else 1,
            cache_hits=1 if cache_hit else 0,
            quota_remaining=quota_rem,
        )

    def fetch_by_ids(self, source_ids: list[str]) -> list[PaperRecord]:
        """Batch-fetch OpenAlex Works by W-IDs using 50-ID pipe-OR filters."""
        cleaned = [
            wid
            for raw in source_ids
            if (wid := strip_openalex_prefix(raw)) is not None and wid.startswith("W")
        ]
        # Preserve order while deduplicating
        unique_ids = list(dict.fromkeys(cleaned))
        papers: list[PaperRecord] = []

        for idx in range(0, len(unique_ids), OPENALEX_BATCH_SIZE):
            chunk = unique_ids[idx : idx + OPENALEX_BATCH_SIZE]
            params = {
                "filter": "openalex:" + "|".join(chunk),
                "per-page": len(chunk),
            }
            payload, _, _ = self._request_json("/works", params, api_name="openalex_works_batch")
            for raw_work in payload.get("results") or []:
                papers.append(self.normalize(raw_work))
        return papers

    def fetch_work_by_doi(self, doi: str) -> PaperRecord | None:
        norm = normalize_doi(doi)
        if not norm:
            return None
        params = {"filter": f"doi:https://doi.org/{norm}", "per-page": 1}
        payload, _, _ = self._request_json("/works", params, api_name="openalex_work_by_doi")
        results = payload.get("results") or []
        if not results:
            return None
        return self.normalize(results[0])

    def fetch_work_by_title(
        self, title: str, *, min_similarity: float = 0.85
    ) -> PaperRecord | None:
        """Resolve a paper by exact/near-exact title with a strict similarity guard."""
        cleaned = title.strip()
        if not cleaned:
            return None
        target_norm = re.sub(r"[^a-z0-9]+", " ", cleaned.lower()).strip()
        if not target_norm:
            return None

        # OpenAlex title.search filter rejects unescaped commas/colons cleanly when stripped
        safe_q = re.sub(r"[,:|]+", " ", cleaned).strip()
        params = {"filter": f"title.search:{safe_q}", "per-page": 5}
        try:
            payload, _, _ = self._request_json("/works", params, api_name="openalex_work_by_title")
        except Exception:
            return None
        results = payload.get("results") or []
        best_raw: dict[str, Any] | None = None
        best_sim = 0.0
        for raw in results:
            cand_title = str(raw.get("display_name") or raw.get("title") or "").strip()
            cand_norm = re.sub(r"[^a-z0-9]+", " ", cand_title.lower()).strip()
            if not cand_norm:
                continue
            sim = SequenceMatcher(None, target_norm, cand_norm).ratio()
            if cand_norm == target_norm:
                return self.normalize(raw)
            if sim > best_sim:
                best_sim = sim
                best_raw = raw
        if best_raw is not None and best_sim >= min_similarity:
            return self.normalize(best_raw)
        return None

    def fetch_citing_works(
        self,
        openalex_id: str,
        *,
        limit: int = 100,
        min_year: int | None = None,
    ) -> list[PaperRecord]:
        """Fetch works that cite `openalex_id` via `filter=cites:W...`."""
        wid = strip_openalex_prefix(openalex_id)
        if not wid:
            return []

        filters = [f"cites:{wid}"]
        if min_year is not None:
            filters.append(f"from_publication_date:{min_year}-01-01")

        collected: list[PaperRecord] = []
        cursor: str | None = "*"
        while cursor and len(collected) < limit:
            remaining = limit - len(collected)
            per_page = min(200, remaining)
            params = {
                "filter": ",".join(filters),
                "sort": "cited_by_count:desc",
                "per-page": per_page,
                "cursor": cursor,
            }
            payload, _, _ = self._request_json("/works", params, api_name="openalex_cited_by")
            results = payload.get("results") or []
            if not results:
                break
            for raw in results:
                collected.append(self.normalize(raw))
                if len(collected) >= limit:
                    break
            cursor = (payload.get("meta") or {}).get("next_cursor")

        return collected

    def normalize(self, raw_record: dict[str, Any]) -> PaperRecord:
        openalex_id = strip_openalex_prefix(raw_record.get("id"))
        ids_obj = raw_record.get("ids") or {}
        doi = normalize_doi(raw_record.get("doi") or ids_obj.get("doi"))
        pmid = strip_id_prefix(ids_obj.get("pmid"), r"^https?://pubmed\.ncbi\.nlm\.nih\.gov/")
        pmcid = normalize_pmcid(ids_obj.get("pmcid"))

        identifiers: list[Identifier] = []
        if doi:
            identifiers.append(Identifier(id_type="doi", id_value=doi, source=self.source_name))
        if openalex_id:
            identifiers.append(
                Identifier(id_type="openalex_id", id_value=openalex_id, source=self.source_name)
            )
        if pmid:
            identifiers.append(Identifier(id_type="pmid", id_value=pmid, source=self.source_name))
        if pmcid:
            identifiers.append(Identifier(id_type="pmcid", id_value=pmcid, source=self.source_name))

        title = (raw_record.get("display_name") or raw_record.get("title") or "Untitled").strip()
        abstract, abstract_source = reconstruct_abstract(raw_record.get("abstract_inverted_index"))

        pub_year = raw_record.get("publication_year")
        if pub_year is not None:
            try:
                pub_year = int(pub_year)
            except (TypeError, ValueError):
                pub_year = None

        primary_loc = raw_record.get("primary_location") or {}
        best_oa_loc = raw_record.get("best_oa_location") or {}
        all_locs = raw_record.get("locations") or []
        source_obj = primary_loc.get("source") or {}
        source_title = source_obj.get("display_name")
        license_str = primary_loc.get("license") or best_oa_loc.get("license")

        oa_obj = raw_record.get("open_access") or {}
        is_oa = bool(oa_obj.get("is_oa", False)) or bool(best_oa_loc.get("is_oa", False))
        oa_status = oa_obj.get("oa_status")

        # Prefer direct repository PDFs (arXiv / PMC / Zenodo / institutional repos) over flaky landings
        repo_pdf_url: str | None = None
        arxiv_url_hint: str | None = None
        for loc in [best_oa_loc, *all_locs, primary_loc]:
            if not isinstance(loc, dict):
                continue
            loc_pdf = loc.get("pdf_url")
            loc_land = loc.get("landing_page_url")
            for u in (loc_pdf, loc_land):
                if isinstance(u, str) and "arxiv.org/" in u.lower() and not arxiv_url_hint:
                    arxiv_url_hint = u
            loc_src = loc.get("source") or {}
            src_type = str(loc_src.get("type") or "").lower()
            if (
                not repo_pdf_url
                and isinstance(loc_pdf, str)
                and loc_pdf.startswith(("http://", "https://"))
                and (
                    src_type == "repository"
                    or any(
                        host in loc_pdf.lower()
                        for host in (
                            "arxiv.org/",
                            "ncbi.nlm.nih.gov/pmc",
                            "europepmc.org",
                            "zenodo.org",
                            "hal.",
                        )
                    )
                )
            ):
                repo_pdf_url = loc_pdf

        oa_url = (
            repo_pdf_url
            or best_oa_loc.get("pdf_url")
            or oa_obj.get("oa_url")
            or primary_loc.get("pdf_url")
            or best_oa_loc.get("landing_page_url")
            or primary_loc.get("landing_page_url")
        )

        # Auto-discover canonical arXiv ID from DataCite DOI (`10.48550/arXiv.*`) or arXiv locations
        arxiv_id_val: str | None = None
        if doi and doi.startswith("10.48550/arxiv."):
            arxiv_id_val = re.sub(r"^10\.48550/arxiv\.", "", doi, flags=re.IGNORECASE)
            arxiv_id_val = re.sub(r"v\d+$", "", arxiv_id_val, flags=re.IGNORECASE)
        elif arxiv_url_hint:
            m_ax = re.search(
                r"arxiv\.org/(?:abs|pdf|html)/([a-z\-]+(?:\.[a-z\-]+)?/\d{7}|\d{4}\.\d{4,5})",
                arxiv_url_hint,
                flags=re.IGNORECASE,
            )
            if m_ax:
                arxiv_id_val = m_ax.group(1).lower()
        if arxiv_id_val:
            identifiers.append(
                Identifier(id_type="arxiv_id", id_value=arxiv_id_val, source=self.source_name)
            )

        # Normalize authors & primary institution
        authors: list[AuthorRecord] = []
        seen_author_ids: set[str] = set()
        for order, authorship in enumerate(raw_record.get("authorships") or []):
            author_data = authorship.get("author") or {}
            author_name = (author_data.get("display_name") or "").strip()
            if not author_name:
                continue
            oa_author_id = strip_openalex_prefix(author_data.get("id"))
            orcid = strip_id_prefix(author_data.get("orcid"), r"^https?://orcid\.org/")
            canonical_author_id = (
                f"openalex:{oa_author_id}"
                if oa_author_id
                else (
                    f"orcid:{orcid}"
                    if orcid
                    else "name:"
                    + hashlib.sha1(author_name.lower().encode("utf-8")).hexdigest()[:12]
                )
            )
            if canonical_author_id in seen_author_ids:
                continue
            seen_author_ids.add(canonical_author_id)

            aff_record: AffiliationRecord | None = None
            insts = authorship.get("institutions") or []
            if insts:
                inst = insts[0] or {}
                inst_name = (inst.get("display_name") or "").strip()
                if inst_name:
                    oa_inst_id = strip_openalex_prefix(inst.get("id"))
                    ror = strip_id_prefix(inst.get("ror"), r"^https?://ror\.org/")
                    canonical_aff_id = (
                        f"openalex:{oa_inst_id}"
                        if oa_inst_id
                        else "aff:"
                        + hashlib.sha1(inst_name.lower().encode("utf-8")).hexdigest()[:12]
                    )
                    aff_record = AffiliationRecord(
                        id=canonical_aff_id,
                        display_name=inst_name,
                        country=inst.get("country_code"),
                        ror=ror,
                        openalex_affiliation_id=oa_inst_id,
                    )

            authors.append(
                AuthorRecord(
                    id=canonical_author_id,
                    display_name=author_name,
                    orcid=orcid,
                    openalex_author_id=oa_author_id,
                    affiliation=aff_record,
                    author_order=order,
                )
            )

        # Normalize referenced works list
        referenced_ids: list[str] = []
        for ref_url in raw_record.get("referenced_works") or []:
            wid = strip_openalex_prefix(ref_url)
            if wid:
                referenced_ids.append(wid)

        # Provisional primary ID (may be remapped by Deduplicator against existing SQLite records)
        if doi:
            provisional_id = f"doi:{doi}"
        elif openalex_id:
            provisional_id = f"openalex:{openalex_id}"
        else:
            title_hash = hashlib.sha1(f"{title.lower()}:{pub_year}".encode()).hexdigest()[:16]
            provisional_id = f"fp:{title_hash}"

        citation_count = raw_record.get("cited_by_count")
        if citation_count is not None:
            try:
                citation_count = int(citation_count)
            except (TypeError, ValueError):
                citation_count = None

        return PaperRecord(
            id=provisional_id,
            title=title,
            abstract=abstract,
            abstract_source=abstract_source,
            publication_year=pub_year,
            source_title=source_title,
            document_type=raw_record.get("type"),
            citation_count=citation_count,
            is_oa=is_oa,
            oa_status=oa_status,
            oa_url=oa_url,
            license=license_str,
            is_stub=False,
            raw_source=self.source_name,
            identifiers=identifiers,
            authors=authors,
            referenced_openalex_ids=referenced_ids,
        )
