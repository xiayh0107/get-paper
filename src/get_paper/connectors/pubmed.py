"""NCBI PubMed E-utilities SourceConnector (`esearch` + `efetch` XML, MeSH/PICO, caching).

Integrates PubMed research workflows into Literature as Code:
- Supports full PubMed query syntax (Boolean, MeSH `[MeSH Terms]`, `[tiab]`, `[pt]`, PICO).
- Auto-throttles safely below NCBI limits (2.8 req/s without key, 9.0 req/s with `NCBI_API_KEY`).
- Extracts structured labeled abstracts, DOI, PMID, PMCID (linking directly to Europe PMC),
  MeSH terms, publication types, and author affiliations/ORCIDs.
"""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any

import httpx

from get_paper import __version__
from get_paper.connectors.base import RawRecordBatch, SourceConnector
from get_paper.connectors.openalex import normalize_doi, normalize_pmcid
from get_paper.models import (
    AffiliationRecord,
    ApiUsageRecord,
    AuthorRecord,
    Identifier,
    PaperRecord,
    utc_now_iso,
)
from get_paper.scheduler.cache import PolicyAwareCache
from get_paper.scheduler.rate_limiter import (
    QuotaExceededError,
    TokenBucketRateLimiter,
    parse_rate_limit_headers,
)

PUBMED_BASE_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
PUBMED_TOOL_NAME = "get-paper"
PUBMED_BATCH_SIZE = 50

PUBMED_DOC_TYPE_MAP: dict[str, str] = {
    "article": '"Journal Article"[pt]',
    "review": '"Review"[pt]',
    "systematic-review": '"Systematic Review"[pt]',
    "meta-analysis": '"Meta-Analysis"[pt]',
    "rct": '"Randomized Controlled Trial"[pt]',
    "clinical-trial": '"Clinical Trial"[pt]',
    "preprint": '"Preprint"[pt]',
}


def normalize_pmid(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = re.sub(
        r"^(?:pmid:|https?://pubmed\.ncbi\.nlm\.nih\.gov/)", "", raw.strip(), flags=re.I
    )
    cleaned = cleaned.strip().strip("/")
    return cleaned if cleaned.isdigit() else None


def _elem_text(el: ET.Element | None) -> str:
    if el is None:
        return ""
    return " ".join("".join(el.itertext()).split())


def parse_pubmed_xml(xml_text: str) -> list[dict[str, Any]]:
    """Parse NCBI `PubmedArticleSet` XML into structured PubMed record dicts."""
    if not xml_text or not xml_text.strip():
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    records: list[dict[str, Any]] = []
    now = utc_now_iso()

    for article in root.findall(".//PubmedArticle"):
        med = article.find("MedlineCitation")
        if med is None:
            continue

        pmid = _elem_text(med.find("PMID"))
        if not pmid:
            continue

        art = med.find("Article")
        title = _elem_text(art.find("ArticleTitle")) if art is not None else ""
        title = title.rstrip(".") if title.endswith("..") else title

        # Structured labeled abstracts (BACKGROUND:, METHODS:, RESULTS:, etc.)
        abstract_parts: list[str] = []
        if art is not None:
            for ab in art.findall("Abstract/AbstractText"):
                label = (ab.get("Label") or "").strip()
                txt = _elem_text(ab)
                if not txt:
                    continue
                if label and label.upper() != "UNLABELLED":
                    abstract_parts.append(f"{label}: {txt}")
                else:
                    abstract_parts.append(txt)
        abstract = " ".join(abstract_parts).strip() or None

        # Authors with optional ORCID & affiliation
        authors: list[dict[str, Any]] = []
        if art is not None:
            for idx, au in enumerate(art.findall("AuthorList/Author")):
                last = _elem_text(au.find("LastName"))
                fore = _elem_text(au.find("ForeName"))
                initials = _elem_text(au.find("Initials"))
                collective = _elem_text(au.find("CollectiveName"))
                if last:
                    display = f"{fore} {last}".strip() if fore else f"{last} {initials}".strip()
                    short_name = f"{last} {initials}".strip()
                elif collective:
                    display = collective
                    short_name = collective
                else:
                    continue

                orcid: str | None = None
                for ident in au.findall("Identifier"):
                    if (ident.get("Source") or "").upper() == "ORCID":
                        val = _elem_text(ident)
                        if val:
                            orcid = val
                            break

                aff_el = au.find("AffiliationInfo/Affiliation")
                affiliation = _elem_text(aff_el) if aff_el is not None else None
                authors.append(
                    {
                        "display_name": display,
                        "short_name": short_name,
                        "orcid": orcid,
                        "affiliation": affiliation,
                        "order": idx,
                    }
                )

        # Journal & publication year
        journal = ""
        year: int | None = None
        if art is not None:
            j = art.find("Journal")
            if j is not None:
                journal = _elem_text(j.find("Title")) or _elem_text(j.find("ISOAbbreviation"))
                y_el = j.find(".//PubDate/Year")
                if y_el is not None and y_el.text and y_el.text.strip().isdigit():
                    year = int(y_el.text.strip())
                else:
                    md_el = j.find(".//PubDate/MedlineDate")
                    if md_el is not None and md_el.text:
                        m = re.search(r"\b(18|19|20)\d{2}\b", md_el.text)
                        if m:
                            year = int(m.group(0))

        # DOI & PMCID — strictly read the article's own PubmedData/ArticleIdList,
        # NOT descendant ReferenceList/Reference/ArticleIdList elements!
        doi: str | None = None
        pmcid: str | None = None
        for aid in article.findall("./PubmedData/ArticleIdList/ArticleId"):
            id_type = (aid.get("IdType") or "").lower()
            val = (aid.text or "").strip()
            if id_type == "doi" and val and not doi:
                doi = normalize_doi(val)
            elif id_type == "pmc" and val and not pmcid:
                pmcid = normalize_pmcid(val)

        if not doi and art is not None:
            for eloc in art.findall("./ELocationID"):
                if (eloc.get("EIdType") or "").lower() == "doi":
                    val = _elem_text(eloc)
                    if val:
                        doi = normalize_doi(val)
                        break

        # MeSH terms & Publication types
        mesh_terms = [
            mh.text.strip()
            for mh in med.findall("MeshHeadingList/MeshHeading/DescriptorName")
            if mh.text and mh.text.strip()
        ]
        pub_types: list[str] = []
        if art is not None:
            pub_types = [
                pt.text.strip()
                for pt in art.findall("PublicationTypeList/PublicationType")
                if pt.text and pt.text.strip()
            ]

        records.append(
            {
                "pmid": pmid,
                "doi": doi,
                "pmcid": pmcid,
                "title": title or f"Untitled PubMed record ({pmid})",
                "abstract": abstract,
                "authors": authors,
                "first_author": authors[0]["short_name"] if authors else "",
                "journal": journal or None,
                "year": year,
                "mesh_terms": mesh_terms,
                "pub_types": pub_types,
                "fetched_at": now,
                "source": "pubmed",
            }
        )

    return records


def build_pubmed_term(
    query: str,
    *,
    since: int | None = None,
    until: int | None = None,
    document_types: list[str] | None = None,
) -> str:
    """Append PubMed `[dp]` date bounds and `[pt]` publication type filters to a base query."""
    term = query.strip()
    clauses: list[str] = [f"({term})"] if term else []

    if since is not None or until is not None:
        start = f"{since}/01/01" if since is not None else "1800/01/01"
        end = f"{until}/12/31" if until is not None else "3000/12/31"
        clauses.append(f'("{start}"[dp] : "{end}"[dp])')

    if document_types:
        pt_clauses: list[str] = []
        for raw_t in document_types:
            key = raw_t.strip().lower()
            if not key:
                continue
            if key in PUBMED_DOC_TYPE_MAP:
                pt_clauses.append(PUBMED_DOC_TYPE_MAP[key])
            elif "[pt]" in key or "[publication type]" in key:
                pt_clauses.append(raw_t.strip())
            else:
                pt_clauses.append(f'"{raw_t.strip()}"[pt]')
        if pt_clauses:
            clauses.append("(" + " OR ".join(pt_clauses) + ")")

    return " AND ".join(clauses)


class PubMedConnector(SourceConnector):
    """Production NCBI E-utilities connector with rate limiting, XML parsing, and caching."""

    source_name = "pubmed"

    def __init__(
        self,
        *,
        email: str | None = None,
        api_key: str | None = None,
        requests_per_second: float | None = None,
        cache: PolicyAwareCache | None = None,
        cache_ttl_seconds: int = 86400,
        rate_limiter: TokenBucketRateLimiter | None = None,
        client: httpx.Client | None = None,
        usage_callback: Callable[[ApiUsageRecord], None] | None = None,
        run_id: str | None = None,
        max_retries: int = 3,
    ) -> None:
        self.email = email
        self.api_key = api_key
        self.cache = cache
        self.cache_ttl_seconds = cache_ttl_seconds
        default_rps = 9.0 if api_key else 2.8
        rps = requests_per_second if requests_per_second is not None else default_rps
        self.rate_limiter = rate_limiter or TokenBucketRateLimiter(rps)
        self.usage_callback = usage_callback
        self.run_id = run_id
        self.max_retries = max_retries
        self._owns_client = client is None

        self._client = client or httpx.Client(
            base_url=PUBMED_BASE_URL,
            headers={"User-Agent": f"get-paper/{__version__}"},
            timeout=30.0,
            follow_redirects=True,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> PubMedConnector:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _base_params(self) -> dict[str, str]:
        params = {"tool": PUBMED_TOOL_NAME}
        if self.email:
            params["email"] = self.email
        if self.api_key:
            params["api_key"] = self.api_key
        return params

    def _request(
        self,
        endpoint: str,
        params: dict[str, str],
        *,
        api_name: str,
        as_json: bool = False,
    ) -> tuple[Any, bool]:
        cache_params = {"endpoint": endpoint, **{k: v for k, v in params.items() if k != "api_key"}}
        if self.cache is not None and self.cache_ttl_seconds > 0:
            cached = self.cache.get(
                self.source_name, api_name, cache_params, self.cache_ttl_seconds
            )
            if cached is not None:
                return (
                    cached["data"] if isinstance(cached, dict) and "data" in cached else cached
                ), True

        req_params = {**self._base_params(), **params}
        url = endpoint if endpoint.startswith("http") else f"{PUBMED_BASE_URL}{endpoint}"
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
                raise RuntimeError(f"PubMed network error on {endpoint}: {exc}") from exc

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
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt, retry_after=rl.retry_after)
                    continue
                raise QuotaExceededError(
                    f"NCBI PubMed rate limit (429) exceeded after {self.max_retries + 1} attempts. "
                    "Configure a free NCBI API key via `get-paper config set ncbi.api_key` (10 req/s).",
                    reset_epoch=rl.reset_epoch,
                )

            if response.status_code >= 500:
                last_exc = RuntimeError(f"HTTP {response.status_code} from NCBI PubMed")
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt)
                    continue
                raise last_exc

            response.raise_for_status()
            data = response.json() if as_json else response.text

            if self.cache is not None and self.cache_ttl_seconds > 0:
                self.cache.set(
                    self.source_name,
                    api_name,
                    cache_params,
                    {"data": data},
                    ttl_seconds=self.cache_ttl_seconds,
                )
            return data, False

        raise RuntimeError(f"PubMed request failed after retries: {last_exc}")

    def esearch(
        self,
        term: str,
        *,
        retstart: int = 0,
        retmax: int = 50,
        sort: str = "relevance",
    ) -> tuple[list[str], int, bool]:
        """Run `esearch.fcgi` and return `(pmids, total_count, cache_hit)`."""
        payload, cache_hit = self._request(
            "/esearch.fcgi",
            {
                "db": "pubmed",
                "term": term,
                "retstart": str(max(0, retstart)),
                "retmax": str(max(0, retmax)),
                "retmode": "json",
                "sort": sort,
            },
            api_name="pubmed_esearch",
            as_json=True,
        )
        res = payload.get("esearchresult") or {}
        if "ERROR" in res:
            raise RuntimeError(f"PubMed esearch error: {res['ERROR']}")
        idlist = [str(p) for p in (res.get("idlist") or [])]
        count_raw = res.get("count")
        total = (
            int(count_raw) if count_raw is not None and str(count_raw).isdigit() else len(idlist)
        )
        return idlist, total, cache_hit

    def fetch_raw_by_pmids(
        self,
        pmids: list[str],
        *,
        force_refresh: bool = False,
    ) -> tuple[list[dict[str, Any]], int, int]:
        """Fetch raw parsed PubMed dicts for PMIDs using per-PMID cache + batched `efetch.fcgi`.

        Returns `(records_in_input_order, requests_made, cache_hits)`.
        """
        cleaned = [p for raw in pmids if (p := normalize_pmid(raw)) is not None]
        unique_pmids = list(dict.fromkeys(cleaned))
        if not unique_pmids:
            return [], 0, 0

        by_pmid: dict[str, dict[str, Any]] = {}
        to_fetch: list[str] = []
        cache_hits = 0
        requests_made = 0

        for pmid in unique_pmids:
            if not force_refresh and self.cache is not None and self.cache_ttl_seconds > 0:
                cached = self.cache.get(
                    self.source_name, "pubmed_record", {"pmid": pmid}, self.cache_ttl_seconds
                )
                if isinstance(cached, dict) and cached.get("pmid"):
                    rec = dict(cached)
                    rec["_from_cache"] = True
                    by_pmid[pmid] = rec
                    cache_hits += 1
                    continue
            to_fetch.append(pmid)

        for idx in range(0, len(to_fetch), PUBMED_BATCH_SIZE):
            chunk = to_fetch[idx : idx + PUBMED_BATCH_SIZE]
            # Call efetch directly without duplicating batch cache since we store per-PMID below
            saved_cache = self.cache
            self.cache = None
            try:
                xml_text, _ = self._request(
                    "/efetch.fcgi",
                    {
                        "db": "pubmed",
                        "id": ",".join(chunk),
                        "rettype": "abstract",
                        "retmode": "xml",
                    },
                    api_name="pubmed_efetch",
                    as_json=False,
                )
                requests_made += 1
            finally:
                self.cache = saved_cache

            parsed = parse_pubmed_xml(str(xml_text))
            for rec in parsed:
                pmid_key = rec["pmid"]
                if self.cache is not None and self.cache_ttl_seconds > 0:
                    self.cache.set(
                        self.source_name,
                        "pubmed_record",
                        {"pmid": pmid_key},
                        rec,
                        ttl_seconds=self.cache_ttl_seconds,
                    )
                rec_copy = dict(rec)
                rec_copy["_from_cache"] = False
                by_pmid[pmid_key] = rec_copy

        ordered = [by_pmid[p] for p in unique_pmids if p in by_pmid]
        return ordered, requests_made, cache_hits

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
        fetch_details: bool = True,
    ) -> RawRecordBatch:
        """Run PubMed `esearch` (+ batched `efetch` XML when `fetch_details=True`)."""
        retstart = 0 if cursor in ("*", "", None) else int(cursor)
        retmax = max(0, min(per_page, 200))
        term = build_pubmed_term(
            query,
            since=since,
            until=until,
            document_types=document_types,
        )
        pmids, total_count, search_hit = self.esearch(
            term,
            retstart=retstart,
            retmax=retmax if fetch_details else 0,
        )
        requests_made = 0 if search_hit else 1
        cache_hits = 1 if search_hit else 0

        records: list[dict[str, Any]] = []
        if fetch_details and pmids:
            records, ef_reqs, ef_hits = self.fetch_raw_by_pmids(pmids)
            requests_made += ef_reqs
            cache_hits += ef_hits

        next_offset = retstart + len(pmids)
        next_cursor = str(next_offset) if (pmids and next_offset < total_count) else None
        return RawRecordBatch(
            records=records,
            total_count=total_count,
            next_cursor=next_cursor,
            api_name="pubmed_esearch",
            requests_made=requests_made,
            cache_hits=cache_hits,
        )

    def normalize(self, raw_record: dict[str, Any]) -> PaperRecord:
        """Convert a parsed PubMed record dict into a canonical PaperRecord."""
        pmid = str(raw_record["pmid"])
        doi = normalize_doi(raw_record.get("doi"))
        pmcid = raw_record.get("pmcid")

        canonical_id = f"doi:{doi}" if doi else f"pmid:{pmid}"
        identifiers: list[Identifier] = [Identifier(id_type="pmid", id_value=pmid, source="pubmed")]
        if doi:
            identifiers.append(Identifier(id_type="doi", id_value=doi, source="pubmed"))
        if pmcid:
            identifiers.append(Identifier(id_type="pmcid", id_value=str(pmcid), source="pubmed"))

        authors: list[AuthorRecord] = []
        for idx, au in enumerate(raw_record.get("authors") or []):
            name = au.get("display_name") or au.get("short_name") or ""
            if not name:
                continue
            orcid = au.get("orcid")
            aff_text = au.get("affiliation")
            aff_rec: AffiliationRecord | None = None
            if aff_text:
                aff_hash = hashlib.sha1(aff_text.lower().encode("utf-8")).hexdigest()[:12]
                aff_rec = AffiliationRecord(id=f"aff:pm:{aff_hash}", display_name=aff_text)
            auth_hash = hashlib.sha1(name.lower().encode("utf-8")).hexdigest()[:12]
            authors.append(
                AuthorRecord(
                    id=f"auth:orcid:{orcid}" if orcid else f"auth:pm:{auth_hash}",
                    display_name=name,
                    orcid=orcid,
                    affiliation=aff_rec,
                    author_order=au.get("order", idx),
                )
            )

        pub_types_lower = [pt.lower() for pt in (raw_record.get("pub_types") or [])]
        if any("review" in pt or "meta-analysis" in pt for pt in pub_types_lower):
            doc_type = "review"
        elif any("preprint" in pt for pt in pub_types_lower):
            doc_type = "preprint"
        else:
            doc_type = "article"

        is_oa = bool(pmcid)
        oa_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/" if pmcid else None
        abstract = raw_record.get("abstract")

        return PaperRecord(
            id=canonical_id,
            title=raw_record.get("title") or f"Untitled PubMed record ({pmid})",
            abstract=abstract,
            abstract_source="pubmed_xml" if abstract else "missing",
            publication_year=raw_record.get("year"),
            source_title=raw_record.get("journal"),
            document_type=doc_type,
            citation_count=None,
            is_oa=is_oa,
            oa_status="green" if pmcid else "closed",
            oa_url=oa_url,
            license=None,
            is_stub=False,
            raw_source="pubmed",
            identifiers=identifiers,
            authors=authors,
        )

    def lookup_records_by_dois(
        self,
        dois: list[str],
        *,
        batch_size: int = 20,
    ) -> tuple[dict[str, dict[str, Any]], int, int]:
        """Batch-resolve normalized DOIs to parsed PubMed records via `esearch` OR-batches + `efetch`.

        Only returns exact normalized DOI matches to guarantee zero false positives.
        Returns `(records_by_norm_doi, requests_made, cache_hits)`.
        """
        norm_dois = list(dict.fromkeys(d for raw in dois if (d := normalize_doi(raw)) is not None))
        if not norm_dois:
            return {}, 0, 0

        target_set = set(norm_dois)
        matched_pmids: list[str] = []
        requests_made = 0
        cache_hits = 0

        for idx in range(0, len(norm_dois), batch_size):
            chunk = norm_dois[idx : idx + batch_size]
            term = " OR ".join(f'"{doi}"[doi]' for doi in chunk)
            try:
                pmids, _, hit = self.esearch(term, retmax=len(chunk) * 2)
            except Exception:
                continue
            if hit:
                cache_hits += 1
            else:
                requests_made += 1
            matched_pmids.extend(pmids)

        if not matched_pmids:
            return {}, requests_made, cache_hits

        recs, ef_reqs, ef_hits = self.fetch_raw_by_pmids(matched_pmids)
        requests_made += ef_reqs
        cache_hits += ef_hits

        by_doi: dict[str, dict[str, Any]] = {}
        for rec in recs:
            rec_doi = normalize_doi(rec.get("doi"))
            if rec_doi and rec_doi in target_set and rec_doi not in by_doi:
                by_doi[rec_doi] = rec
        return by_doi, requests_made, cache_hits

    def fetch_by_ids(self, source_ids: list[str]) -> list[PaperRecord]:
        """Batch-fetch PubMed articles by PMIDs and normalize to PaperRecords."""
        raw_records, _, _ = self.fetch_raw_by_pmids(source_ids)
        return [self.normalize(r) for r in raw_records]
