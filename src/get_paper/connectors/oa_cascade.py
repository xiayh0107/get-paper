"""Legal multi-source Open Access PDF & full-text cascade (Unpaywall, arXiv, PMC, S2, bioRxiv, OA).

Strictly compliant: queries only official legal OA endpoints and open repositories (no Sci-Hub).
Zero downstream PDF parsing in `download_oa_pdf_cascade`: verifies `%PDF-` magic bytes and writes
clean archival PDFs (plus optional arXiv LaTeX sources) directly to disk.
"""

from __future__ import annotations

import hashlib
import html
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from get_paper import __version__
from get_paper.connectors.arxiv import extract_arxiv_id_from_paper
from get_paper.connectors.elsevier import FullTextFetchResult
from get_paper.connectors.fulltext import (
    MAX_OA_DOWNLOAD_BYTES,
    extract_text_from_pdf_bytes,
    http_get_with_retry,
)
from get_paper.connectors.openalex import normalize_doi, normalize_pmcid
from get_paper.connectors.semantic_scholar import SemanticScholarConnector
from get_paper.connectors.verification import detect_challenge
from get_paper.models import ApiUsageRecord, PaperRecord
from get_paper.scheduler.cache import PolicyAwareCache
from get_paper.scheduler.rate_limiter import TokenBucketRateLimiter

UNPAYWALL_BASE_URL = "https://api.unpaywall.org/v2"
PMC_OA_SERVICE_URL = "https://www.ncbi.nlm.nih.gov/pmc/utils/oa/oa.fcgi"
EUROPE_PMC_PDF_RENDER_URL = "https://europepmc.org/backend/ptpmcrender.fcgi"
BIORXIV_DOI_PREFIXES = ("10.1101/", "10.64898/")

_DEFAULT_UNPAYWALL_EMAIL = "get-paper@users.noreply.github.com"


@dataclass
class UnpaywallLookup:
    doi: str
    is_oa: bool = False
    oa_status: str | None = None
    pdf_urls: list[str] = field(default_factory=list)
    landing_urls: list[str] = field(default_factory=list)
    license: str | None = None


class UnpaywallResolver:
    """Legal Unpaywall v2 OA location resolver with caching and repository-first ranking."""

    source_name = "unpaywall"

    def __init__(
        self,
        *,
        email: str | None = None,
        requests_per_second: float = 5.0,
        cache: PolicyAwareCache | None = None,
        cache_ttl_seconds: int = 86400,
        rate_limiter: TokenBucketRateLimiter | None = None,
        client: httpx.Client | None = None,
        usage_callback: Callable[[ApiUsageRecord], None] | None = None,
        run_id: str | None = None,
    ) -> None:
        self.email = (email or "").strip() or _DEFAULT_UNPAYWALL_EMAIL
        self.cache = cache
        self.cache_ttl_seconds = cache_ttl_seconds
        self.rate_limiter = rate_limiter or TokenBucketRateLimiter(requests_per_second)
        self.usage_callback = usage_callback
        self.run_id = run_id
        self._owns_client = client is None
        self._client = client or httpx.Client(
            headers={"User-Agent": f"get-paper/{__version__} (mailto:{self.email})"},
            timeout=15.0,
            follow_redirects=True,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> UnpaywallResolver:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _record_usage(self) -> None:
        if self.usage_callback is not None and self.run_id is not None:
            self.usage_callback(
                ApiUsageRecord(run_id=self.run_id, api_name="unpaywall_lookup", request_count=1)
            )

    def lookup(self, doi: str) -> UnpaywallLookup | None:
        """Query Unpaywall v2 for legal OA locations, ranking open repository PDFs first."""
        norm = normalize_doi(doi)
        if not norm:
            return None

        cache_params = {"doi": norm}
        payload: dict[str, Any] | None = None
        if self.cache is not None and self.cache_ttl_seconds > 0:
            cached = self.cache.get(
                self.source_name, "unpaywall_doi", cache_params, self.cache_ttl_seconds
            )
            if isinstance(cached, dict):
                payload = cached

        if payload is None:
            url = f"{UNPAYWALL_BASE_URL}/{quote(norm, safe='/')}"
            self.rate_limiter.acquire()
            try:
                resp = self._client.get(url, params={"email": self.email})
                self._record_usage()
            except httpx.HTTPError:
                return None

            if resp.status_code != 200:
                return None
            try:
                raw = resp.json()
            except ValueError:
                return None
            if not isinstance(raw, dict):
                return None
            payload = raw
            if self.cache is not None and self.cache_ttl_seconds > 0:
                self.cache.set(
                    self.source_name,
                    "unpaywall_doi",
                    cache_params,
                    payload,
                    ttl_seconds=self.cache_ttl_seconds,
                )

        is_oa = bool(payload.get("is_oa"))
        oa_status = str(payload.get("oa_status") or "").strip() or None
        best_loc = payload.get("best_oa_location") or {}
        all_locs = payload.get("oa_locations") or []
        license_str = str(best_loc.get("license") or "").strip() or None

        repo_pdfs: list[str] = []
        best_pdfs: list[str] = []
        publisher_pdfs: list[str] = []
        landings: list[str] = []

        def _append_unique(target: list[str], val: Any) -> None:
            u = str(val or "").strip()
            if u.startswith(("http://", "https://")) and u not in target:
                target.append(u)

        if isinstance(best_loc, dict):
            if best_loc.get("host_type") == "repository":
                _append_unique(repo_pdfs, best_loc.get("url_for_pdf"))
            else:
                _append_unique(best_pdfs, best_loc.get("url_for_pdf"))
            _append_unique(landings, best_loc.get("url_for_landing_page"))

        for loc in all_locs:
            if not isinstance(loc, dict):
                continue
            host_type = str(loc.get("host_type") or "").lower()
            if host_type == "repository":
                _append_unique(repo_pdfs, loc.get("url_for_pdf"))
            else:
                _append_unique(publisher_pdfs, loc.get("url_for_pdf"))
            _append_unique(landings, loc.get("url_for_landing_page"))

        ordered_pdfs: list[str] = []
        for group in (repo_pdfs, best_pdfs, publisher_pdfs):
            for u in group:
                if u not in ordered_pdfs:
                    ordered_pdfs.append(u)

        return UnpaywallLookup(
            doi=norm,
            is_oa=is_oa,
            oa_status=oa_status,
            pdf_urls=ordered_pdfs,
            landing_urls=landings,
            license=license_str,
        )


def resolve_biorxiv_oa_pdf(
    doi: str,
    *,
    client: httpx.Client,
) -> tuple[str | None, str | None, str | None]:
    """Resolve latest versioned bioRxiv / medRxiv OA PDF URL `(pdf_url, server, abstract)`."""
    norm = normalize_doi(doi)
    if not norm or not any(norm.startswith(p) for p in BIORXIV_DOI_PREFIXES):
        return None, None, None

    for server in ("biorxiv", "medrxiv"):
        try:
            resp = client.get(
                f"https://api.biorxiv.org/details/{server}/{norm}/na/json",
                timeout=12.0,
            )
        except httpx.HTTPError:
            continue
        if resp.status_code != 200:
            continue
        try:
            coll = resp.json().get("collection") or []
        except ValueError:
            continue
        if coll:
            latest = coll[-1]
            ver = str(latest.get("version") or "1").strip()
            abstract = str(latest.get("abstract") or "").strip() or None
            return f"https://www.{server}.org/content/{norm}v{ver}.full.pdf", server, abstract

    return f"https://www.biorxiv.org/content/{norm}v1.full.pdf", "biorxiv", None


def resolve_pmc_oa_pdf_urls(pmcid: str, *, client: httpx.Client) -> list[str]:
    """Return legal OA PDF URLs for a PMCID (NCBI PMC OA webservice + Europe PMC render fallback)."""
    norm = normalize_pmcid(pmcid)
    if not norm:
        return []

    urls: list[str] = []
    try:
        resp = client.get(PMC_OA_SERVICE_URL, params={"id": norm}, timeout=12.0)
        if resp.status_code == 200 and resp.text:
            root = ET.fromstring(resp.text)
            for link in root.findall(".//link"):
                fmt = (link.get("format") or "").lower()
                href = (link.get("href") or "").strip()
                if fmt == "pdf" and href:
                    https_href = re.sub(r"^ftp://", "https://", href, flags=re.IGNORECASE)
                    if https_href not in urls:
                        urls.append(https_href)
    except (httpx.HTTPError, ET.ParseError):
        pass

    epmc_pdf = f"{EUROPE_PMC_PDF_RENDER_URL}?accid={norm}&blobtype=pdf"
    if epmc_pdf not in urls:
        urls.append(epmc_pdf)
    return urls


def _extract_citation_pdf_url(html_text: str) -> str | None:
    sample = html_text[:30000]
    m = re.search(
        r'<meta\b[^>]*name=["\']citation_pdf_url["\'][^>]*content=["\']([^"\']+)["\']',
        sample,
        flags=re.IGNORECASE,
    ) or re.search(
        r'<meta\b[^>]*content=["\']([^"\']+)["\'][^>]*name=["\']citation_pdf_url["\']',
        sample,
        flags=re.IGNORECASE,
    )
    if not m:
        return None
    cand = html.unescape(m.group(1).strip())
    return cand if cand.startswith(("http://", "https://")) else None


def download_verified_pdf(
    url: str,
    *,
    client: httpx.Client,
    max_bytes: int = MAX_OA_DOWNLOAD_BYTES,
) -> tuple[bytes | None, str, str, bool]:
    """Download a verified `%PDF-` binary from `url` (following `<meta name="citation_pdf_url">`).

    Returns `(pdf_bytes_or_none, final_url, note, is_bot_or_auth_blocked)`.
    Strictly ZERO PDF parsing is performed here.
    """
    resp, net_err = http_get_with_retry(client, url)
    if resp is None:
        return None, url, net_err or f"Network error fetching {url}.", False

    final_url = str(resp.url)
    if resp.status_code in (401, 403, 406, 451):
        body_sample = ""
        try:
            body_sample = resp.text[:6000]
        except Exception:
            body_sample = ""
        verdict = detect_challenge(
            url=final_url, body_sample=body_sample, http_status=resp.status_code
        )
        note = (
            f"HTTP {resp.status_code} (verification wall `{verdict.marker}`)"
            if verdict.is_bot_check
            else f"HTTP {resp.status_code} (access denied / requires institutional login)"
        )
        return None, final_url, note, True

    if resp.status_code != 200:
        return None, final_url, f"HTTP {resp.status_code} from {final_url}", False

    if len(resp.content) > max_bytes:
        return None, final_url, f"PDF exceeded {max_bytes // (1024 * 1024)} MB safety limit.", False

    if resp.content[:5] == b"%PDF-":
        return resp.content, final_url, "Verified %PDF- binary downloaded.", False

    # Follow official <meta name="citation_pdf_url"> when an OA landing page is served
    ctype = resp.headers.get("content-type", "").lower()
    if "html" in ctype:
        cand = _extract_citation_pdf_url(resp.text)
        if cand and cand != url:
            resp2, net_err2 = http_get_with_retry(client, cand)
            if resp2 is not None and resp2.status_code == 200 and len(resp2.content) <= max_bytes:
                if resp2.content[:5] == b"%PDF-":
                    return (
                        resp2.content,
                        str(resp2.url),
                        "Verified %PDF- binary via citation_pdf_url.",
                        False,
                    )
            elif resp2 is not None and resp2.status_code in (401, 403, 406, 451):
                return (
                    None,
                    str(resp2.url),
                    f"citation_pdf_url returned HTTP {resp2.status_code}",
                    True,
                )
            elif net_err2:
                return None, cand, net_err2, False

    return (
        None,
        final_url,
        f"URL did not return a PDF binary (content-type: {ctype or 'unknown'}).",
        False,
    )


@dataclass
class OAPdfDownloadResult:
    """Outcome of attempting to download a legal OA PDF via the multi-source cascade."""

    status: str  # downloaded | cached | blocked | not_found | failed
    source: str = "none"
    url: str | None = None
    pdf_path: Path | None = None
    sha256: str | None = None
    size_bytes: int = 0
    note: str = ""
    tried_sources: list[str] = field(default_factory=list)
    abstract_backfill: str | None = None
    discovered_identifiers: dict[str, str] = field(default_factory=dict)


def download_oa_pdf_cascade(
    paper: PaperRecord,
    *,
    dest_pdf_path: Path,
    unpaywall: UnpaywallResolver | None = None,
    s2: SemanticScholarConnector | None = None,
    http_client: httpx.Client | None = None,
    force: bool = False,
) -> OAPdfDownloadResult:
    """Download a verified legal OA PDF into `dest_pdf_path` (strictly ZERO PDF parsing).

    Cascade order:
      1. Local cache check (`dest_pdf_path` already exists with `%PDF-`)
      2. arXiv direct PDF (`https://arxiv.org/pdf/<id>.pdf`)
      3. Unpaywall v2 (open repositories first, then publisher OA PDFs)
      4. Europe PMC / NCBI PMC OA PDF (when PMCID is known or discovered)
      5. Semantic Scholar `openAccessPdf.url`
      6. bioRxiv / medRxiv versioned `.full.pdf`
      7. OpenAlex / record `oa_url`
    """
    if not force and dest_pdf_path.is_file():
        try:
            existing = dest_pdf_path.read_bytes()
            if existing[:5] == b"%PDF-":
                return OAPdfDownloadResult(
                    status="cached",
                    source="local_cache",
                    pdf_path=dest_pdf_path,
                    sha256=hashlib.sha256(existing).hexdigest(),
                    size_bytes=len(existing),
                    note=f"Already downloaded ({dest_pdf_path.name}); pass --force to re-download.",
                )
        except OSError:
            pass

    owns_client = http_client is None
    client = http_client or httpx.Client(
        headers={
            "User-Agent": f"get-paper/{__version__} (legal academic OA fetcher)",
            "Accept": "application/pdf, text/html;q=0.8, */*;q=0.5",
        },
        timeout=30.0,
        follow_redirects=True,
    )

    tried_urls: set[str] = set()
    tried_sources: list[str] = []
    discovered_ids: dict[str, str] = {}
    best_abstract: str | None = None
    any_blocked = False
    last_note = "No legal Open Access PDF found across arXiv, Unpaywall, PMC, Semantic Scholar, bioRxiv, or OpenAlex."

    def _try_candidate(source_tag: str, url: str) -> OAPdfDownloadResult | None:
        nonlocal any_blocked, last_note
        if not url or url in tried_urls:
            return None
        tried_urls.add(url)
        if source_tag not in tried_sources:
            tried_sources.append(source_tag)
        pdf_bytes, final_url, note, is_blocked = download_verified_pdf(url, client=client)
        if pdf_bytes is not None:
            dest_pdf_path.parent.mkdir(parents=True, exist_ok=True)
            dest_pdf_path.write_bytes(pdf_bytes)
            return OAPdfDownloadResult(
                status="downloaded",
                source=source_tag,
                url=final_url,
                pdf_path=dest_pdf_path,
                sha256=hashlib.sha256(pdf_bytes).hexdigest(),
                size_bytes=len(pdf_bytes),
                note=f"Downloaded verified OA PDF via {source_tag}.",
                tried_sources=list(tried_sources),
                abstract_backfill=best_abstract,
                discovered_identifiers=dict(discovered_ids),
            )
        if is_blocked:
            any_blocked = True
        last_note = f"{source_tag}: {note}"
        return None

    try:
        # 1. arXiv direct PDF (fast, reliable, zero bot walls)
        arxiv_id = extract_arxiv_id_from_paper(paper)
        if arxiv_id:
            discovered_ids["arxiv_id"] = arxiv_id
            hit = _try_candidate("arxiv", f"https://arxiv.org/pdf/{arxiv_id}.pdf")
            if hit is not None:
                return hit

        # 2. Unpaywall legal OA locations (repositories prioritized over publisher landing pages)
        doi = normalize_doi(paper.get_identifier("doi"))
        if unpaywall is not None and doi:
            uw = unpaywall.lookup(doi)
            if uw is not None:
                for cand_url in uw.pdf_urls + uw.landing_urls[:2]:
                    hit = _try_candidate("unpaywall", cand_url)
                    if hit is not None:
                        return hit

        # 3. Europe PMC / NCBI PMC OA PDF (when PMCID is present)
        pmcid = normalize_pmcid(paper.get_identifier("pmcid"))
        if pmcid:
            for pmc_url in resolve_pmc_oa_pdf_urls(pmcid, client=client):
                hit = _try_candidate("pmc_oa", pmc_url)
                if hit is not None:
                    return hit

        # 4. Semantic Scholar `openAccessPdf.url` (also discovers arXiv/PMC IDs!)
        if s2 is not None:
            s2_pdf_url, s2_abs, s2_ids = s2.lookup_oa_pdf_url(paper)
            if s2_abs and not best_abstract:
                best_abstract = s2_abs
            discovered_ids.update(s2_ids)
            if not arxiv_id and s2_ids.get("arxiv_id"):
                hit = _try_candidate("arxiv", f"https://arxiv.org/pdf/{s2_ids['arxiv_id']}.pdf")
                if hit is not None:
                    return hit
            if not pmcid and s2_ids.get("pmcid"):
                for pmc_url in resolve_pmc_oa_pdf_urls(s2_ids["pmcid"], client=client):
                    hit = _try_candidate("pmc_oa", pmc_url)
                    if hit is not None:
                        return hit
            if s2_pdf_url:
                hit = _try_candidate("semantic_scholar", s2_pdf_url)
                if hit is not None:
                    return hit

        # 5. bioRxiv / medRxiv direct PDF
        if doi and any(doi.startswith(p) for p in BIORXIV_DOI_PREFIXES):
            bio_url, server_name, bio_abs = resolve_biorxiv_oa_pdf(doi, client=client)
            if bio_abs and not best_abstract:
                best_abstract = bio_abs
            if bio_url:
                hit = _try_candidate(server_name or "biorxiv", bio_url)
                if hit is not None:
                    return hit

        # 6. OpenAlex / PaperRecord `oa_url`
        if paper.oa_url:
            hit = _try_candidate("openalex_oa", paper.oa_url)
            if hit is not None:
                return hit

    finally:
        if owns_client:
            client.close()

    return OAPdfDownloadResult(
        status="blocked" if any_blocked else "not_found",
        source="none",
        note=last_note,
        tried_sources=tried_sources,
        abstract_backfill=best_abstract,
        discovered_identifiers=discovered_ids,
    )


def download_arxiv_latex_source(
    arxiv_id: str,
    dest_path: Path,
    *,
    client: httpx.Client | None = None,
    force: bool = False,
) -> tuple[bool, Path | None, str]:
    """Download arXiv LaTeX source archive (`https://arxiv.org/e-print/<id>`) into `dest_path`."""
    if not force and dest_path.is_file() and dest_path.stat().st_size > 0:
        return True, dest_path, f"LaTeX source already cached ({dest_path.name})."

    owns_client = client is None
    http_client = client or httpx.Client(
        headers={"User-Agent": f"get-paper/{__version__} (academic arXiv source fetcher)"},
        timeout=30.0,
        follow_redirects=True,
    )
    url = f"https://arxiv.org/e-print/{arxiv_id}"
    try:
        resp, err = http_get_with_retry(http_client, url)
        if resp is None:
            return False, None, err or f"Network error downloading LaTeX source for {arxiv_id}."
        if resp.status_code != 200:
            return False, None, f"arXiv e-print returned HTTP {resp.status_code} for {arxiv_id}."
        if len(resp.content) > MAX_OA_DOWNLOAD_BYTES:
            return False, None, "arXiv LaTeX source exceeded safety size limit."
        ctype = resp.headers.get("content-type", "").lower()
        if "html" in ctype or resp.content[:5] == b"%PDF-":
            return (
                False,
                None,
                f"arXiv e-print for {arxiv_id} is PDF-only (no LaTeX source available).",
            )
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(resp.content)
        return True, dest_path, f"Downloaded arXiv LaTeX source ({len(resp.content)} bytes)."
    finally:
        if owns_client:
            http_client.close()


def fetch_oa_pdf_channel_full_text(
    *,
    urls: list[str],
    source_name: str,
    abstract_backfill: str | None = None,
    discovered_identifiers: dict[str, str] | None = None,
    client: httpx.Client | None = None,
) -> FullTextFetchResult:
    """Fetch a legal OA PDF from candidate URLs for workspace `get-paper fetch` (reusing existing extractor)."""
    owns_client = client is None
    http_client = client or httpx.Client(
        headers={
            "User-Agent": f"get-paper/{__version__} (legal academic OA fetcher)",
            "Accept": "application/pdf, text/html;q=0.8, */*;q=0.5",
        },
        timeout=30.0,
        follow_redirects=True,
    )
    discovered = dict(discovered_identifiers or {})
    last_note = f"No downloadable OA PDF found via {source_name}."
    blocked_note: str | None = None
    blocked_url: str | None = None

    try:
        for url in urls:
            pdf_bytes, final_url, note, is_blocked = download_verified_pdf(url, client=http_client)
            if pdf_bytes is not None:
                try:
                    text = extract_text_from_pdf_bytes(pdf_bytes)
                except Exception as exc:
                    last_note = (
                        f"Downloaded PDF via {source_name} but text extraction failed: {exc}"
                    )
                    continue
                if len(text) < 400:
                    last_note = f"PDF from {source_name} yielded too little text (<400 chars)."
                    continue
                return FullTextFetchResult(
                    status="fetched",
                    source=source_name,
                    access_type="open_access",
                    content_format="pdf_text",
                    text=text,
                    abstract_backfill=abstract_backfill,
                    entitlement_note=f"Downloaded legal OA PDF via {source_name}.",
                    source_url=final_url,
                    pdf_bytes=pdf_bytes,
                    discovered_identifiers=discovered,
                )
            if is_blocked and blocked_note is None:
                blocked_note = note
                blocked_url = final_url
            last_note = note
    finally:
        if owns_client:
            http_client.close()

    if blocked_note is not None:
        return FullTextFetchResult(
            status="entitlement_denied",
            source=source_name,
            access_type="none",
            abstract_backfill=abstract_backfill,
            entitlement_note=f"{source_name} OA URL blocked: {blocked_note}",
            source_url=blocked_url,
            discovered_identifiers=discovered,
        )

    return FullTextFetchResult(
        status="not_found",
        source=source_name,
        access_type="none",
        abstract_backfill=abstract_backfill,
        entitlement_note=last_note,
        discovered_identifiers=discovered,
    )
