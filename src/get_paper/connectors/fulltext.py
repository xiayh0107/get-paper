"""Compliant full-text resolvers: Local User PDFs, Europe PMC JATS XML, and OpenAlex OA URLs."""

from __future__ import annotations

import html
import io
import re
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from get_paper import __version__
from get_paper.connectors.elsevier import NON_ELSEVIER_PREPRINT_PREFIXES, FullTextFetchResult
from get_paper.connectors.openalex import normalize_doi, normalize_pmcid
from get_paper.connectors.pubmed import PUBMED_BASE_URL, PUBMED_TOOL_NAME, PubMedConnector
from get_paper.connectors.verification import (
    TRANSIENT_HTTP_STATUSES,
    detect_challenge,
)
from get_paper.models import ApiUsageRecord, PaperRecord
from get_paper.scheduler.rate_limiter import TokenBucketRateLimiter

EUROPE_PMC_BASE_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest"
MAX_OA_DOWNLOAD_BYTES = 25 * 1024 * 1024  # 25 MB safety cap
PDF_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"'<>)\],;]+)", re.IGNORECASE)

# Common non-article interstitial/bot-check/paywall signatures we must never treat as full text
INTERSTITIAL_MARKERS = (
    "just a moment...",
    "enable javascript and cookies",
    "checking your browser",
    "verify you are human",
    "access denied",
    "subscribe to read the full article",
    "purchase pdf",
    "institutional sign in",
    "captcha",
)


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _clean_plain_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    cleaned = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


# ---------------------------------------------------------------------------
# PDF Text Extraction (pypdf if installed, otherwise pdftotext CLI)
# ---------------------------------------------------------------------------


def extract_text_from_pdf_file(pdf_path: Path) -> str:
    """Extract plain text from a local PDF via pypdf (if installed) or pdftotext."""
    if not pdf_path.is_file():
        raise FileNotFoundError(f"PDF file not found: {pdf_path}")

    # 1. Try pypdf if available in environment
    try:
        import pypdf  # type: ignore[import-not-found]

        reader = pypdf.PdfReader(str(pdf_path))
        pages = [page.extract_text() or "" for page in reader.pages]
        text = _clean_plain_text("\n\n".join(pages))
        if text:
            return text
    except ImportError:
        pass
    except Exception:
        # Fall through to pdftotext if pypdf fails on a malformed PDF
        pass

    # 2. Fallback to poppler `pdftotext` CLI
    pdftotext_bin = shutil.which("pdftotext")
    if pdftotext_bin:
        proc = subprocess.run(
            [pdftotext_bin, "-enc", "UTF-8", str(pdf_path), "-"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode == 0:
            text = _clean_plain_text(proc.stdout)
            if text:
                return text
        stderr = (proc.stderr or "").strip()
        raise RuntimeError(f"pdftotext failed on {pdf_path.name}: {stderr or 'empty output'}")

    raise RuntimeError(
        "No PDF extractor available. Install `poppler` (`brew install poppler` for `pdftotext`) "
        "or `pypdf` (`pip install pypdf`)."
    )


def extract_text_from_pdf_bytes(pdf_bytes: bytes) -> str:
    """Extract plain text from in-memory PDF bytes."""
    try:
        import pypdf  # type: ignore[import-not-found]

        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        pages = [page.extract_text() or "" for page in reader.pages]
        text = _clean_plain_text("\n\n".join(pages))
        if text:
            return text
    except ImportError:
        pass
    except Exception:
        pass

    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=True) as tmp:
        tmp.write(pdf_bytes)
        tmp.flush()
        return extract_text_from_pdf_file(Path(tmp.name))


# ---------------------------------------------------------------------------
# Local User PDFs Resolver (`<project_dir>/pdfs/`)
# ---------------------------------------------------------------------------


def extract_preview_from_pdf_file(pdf_path: Path, *, max_pages: int = 2) -> str:
    """Fast preview extraction of only the first `max_pages` pages for DOI/title auto-matching."""
    if not pdf_path.is_file():
        return ""
    try:
        import pypdf  # type: ignore[import-not-found]

        reader = pypdf.PdfReader(str(pdf_path))
        pages = [page.extract_text() or "" for page in reader.pages[:max_pages]]
        text = _clean_plain_text("\n\n".join(pages))
        if text:
            return text
    except Exception:
        pass

    pdftotext_bin = shutil.which("pdftotext")
    if pdftotext_bin:
        try:
            proc = subprocess.run(
                [
                    pdftotext_bin,
                    "-f",
                    "1",
                    "-l",
                    str(max_pages),
                    "-enc",
                    "UTF-8",
                    str(pdf_path),
                    "-",
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                return _clean_plain_text(proc.stdout)
        except Exception:
            pass

    return ""


def extract_dois_from_text(text: str) -> set[str]:
    """Extract normalized lowercase DOIs from PDF header/first-page text."""
    dois: set[str] = set()
    for match in PDF_DOI_RE.finditer(text or ""):
        cleaned = match.group(1).rstrip(".,;:)]}>").lower()
        norm = normalize_doi(cleaned)
        if norm and "/" in norm:
            dois.add(norm)
    return dois


def _norm_title_alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


@dataclass
class _IndexedPDF:
    path: Path
    stem_lower: str
    dois: set[str] = field(default_factory=set)
    header_dois: set[str] = field(default_factory=set)
    header_norm: str = ""
    header_tokens: set[str] = field(default_factory=set)


class LocalPDFIndex:
    """Two-pass local PDF matcher: fast filename stem match + lazy first-page DOI/title scan.

    Works seamlessly with `<project>/pdfs/`, `~/Downloads`, and recursive `~/Zotero/storage/`.
    """

    def __init__(
        self,
        search_dirs: list[Path],
        *,
        recursive: bool = False,
        max_scan_files: int = 200,
    ) -> None:
        self.search_dirs = [d.expanduser().resolve() for d in search_dirs if d is not None]
        self.recursive = recursive
        self.max_scan_files = max_scan_files
        self._pdf_paths: list[Path] | None = None
        self._content_indexed: list[_IndexedPDF] | None = None

    def _discover_pdfs(self) -> list[Path]:
        if self._pdf_paths is not None:
            return self._pdf_paths

        found: list[Path] = []
        seen: set[Path] = set()
        for root in self.search_dirs:
            if not root.is_dir():
                continue
            iterator = root.rglob("*.pdf") if self.recursive else root.glob("*.pdf")
            for p in iterator:
                if not p.is_file():
                    continue
                resolved = p.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(resolved)

        # Sort newest first so recent downloads in ~/Downloads are prioritized
        def _mtime(p: Path) -> float:
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0

        found.sort(key=_mtime, reverse=True)
        self._pdf_paths = found[: self.max_scan_files]
        return self._pdf_paths

    def _ensure_content_index(self) -> list[_IndexedPDF]:
        if self._content_indexed is not None:
            return self._content_indexed

        indexed: list[_IndexedPDF] = []
        for pdf_path in self._discover_pdfs():
            preview = extract_preview_from_pdf_file(pdf_path, max_pages=2)
            preview_head = preview[:3500]
            # Titles & article DOIs live in the top header block of page 1 — NEVER match
            # loose bag-of-words across the abstract/introduction where cited papers appear.
            title_region = preview[:900]
            header_norm = _norm_title_alnum(title_region)
            header_tokens = {t for t in header_norm.split() if len(t) >= 3}
            indexed.append(
                _IndexedPDF(
                    path=pdf_path,
                    stem_lower=pdf_path.stem.lower(),
                    dois=extract_dois_from_text(preview_head),
                    header_dois=extract_dois_from_text(preview[:1200]),
                    header_norm=header_norm,
                    header_tokens=header_tokens,
                )
            )
        self._content_indexed = indexed
        return indexed

    @staticmethod
    def _candidate_stems(paper: PaperRecord) -> set[str]:
        stems: set[str] = set()
        if paper.citekey:
            stems.add(paper.citekey.lower())
        doi = paper.get_identifier("doi")
        if doi:
            norm = normalize_doi(doi) or doi
            stems.add(norm.replace("/", "_").lower())
            stems.add(norm.replace("/", "-").lower())
            stems.add(re.sub(r"[^A-Za-z0-9._-]+", "_", norm).lower())
            # Also match publisher suffix-only downloads (e.g. `s41592-024-02525-x.pdf`, `btag102.pdf`)
            suffix = norm.rsplit("/", 1)[-1].lower()
            if len(suffix) >= 6:
                stems.add(suffix)
        oa_id = paper.get_identifier("openalex_id")
        if oa_id:
            stems.add(oa_id.lower())
        pmid = paper.get_identifier("pmid")
        if pmid:
            stems.add(f"pmid{pmid}".lower())
            stems.add(pmid.lower())
        return stems

    def match(self, paper: PaperRecord) -> tuple[Path | None, str]:
        """Return `(matched_pdf_path, match_method)` via filename stem or first-page DOI/title."""
        paths = self._discover_pdfs()
        if not paths:
            return None, "none"

        # Pass 1: Fast filename stem match (no PDF parsing needed)
        stems = self._candidate_stems(paper)
        for p in paths:
            if p.stem.lower() in stems:
                return p, "filename"

        # Pass 2: Content-aware match on page 1-2 (DOI exact match -> page-1 header title match)
        indexed = self._ensure_content_index()
        paper_doi = normalize_doi(paper.get_identifier("doi"))
        if paper_doi:
            for item in indexed:
                if paper_doi in item.dois:
                    return item.path, "pdf_first_page_doi"

        norm_title = _norm_title_alnum(paper.title)
        if len(norm_title) >= 24:
            for item in indexed:
                if norm_title in item.header_norm:
                    return item.path, "pdf_first_page_title"

        # Strict fuzzy title fallback: ONLY against page-1 header (<=900 chars) AND never
        # against a PDF whose own page-1 header declares a different article DOI.
        title_tokens = {t for t in norm_title.split() if len(t) >= 3}
        if len(title_tokens) >= 5:
            best_path: Path | None = None
            best_ratio = 0.0
            for item in indexed:
                if not item.header_tokens:
                    continue
                if paper_doi and item.header_dois and paper_doi not in item.header_dois:
                    continue
                ratio = len(title_tokens & item.header_tokens) / len(title_tokens)
                if ratio >= 0.85 and ratio > best_ratio:
                    best_ratio = ratio
                    best_path = item.path
            if best_path is not None:
                return best_path, "pdf_first_page_title_fuzzy"

        return None, "none"


def find_local_pdf(
    paper: PaperRecord,
    pdfs_dir: Path,
    *,
    recursive: bool = False,
) -> Path | None:
    """Locate a user-downloaded local PDF matching filename or first-page DOI/title."""
    path, _ = LocalPDFIndex([pdfs_dir], recursive=recursive).match(paper)
    return path


def resolve_local_pdf(
    paper: PaperRecord,
    pdfs_dir: Path,
    *,
    explicit_pdf: Path | None = None,
    pdf_index: LocalPDFIndex | None = None,
    recursive: bool = False,
) -> FullTextFetchResult:
    """Extract full text from an explicit PDF or a matched file inside `<project_dir>/pdfs/` or Downloads/Zotero."""
    if explicit_pdf is not None:
        pdf_path: Path | None = explicit_pdf.expanduser().resolve()
        match_method = "explicit_pdf"
    elif pdf_index is not None:
        pdf_path, match_method = pdf_index.match(paper)
    else:
        pdf_path, match_method = LocalPDFIndex([pdfs_dir], recursive=recursive).match(paper)

    if pdf_path is None:
        return FullTextFetchResult(
            status="not_found",
            source="local_pdf",
            access_type="none",
            entitlement_note=f"No matching PDF found in {pdfs_dir}.",
        )

    try:
        text = extract_text_from_pdf_file(pdf_path)
    except Exception as exc:
        return FullTextFetchResult(
            status="failed",
            source="local_pdf",
            access_type="local_user_pdf",
            entitlement_note=f"Failed to extract text from local PDF {pdf_path.name}: {exc}",
            source_url=str(pdf_path),
        )

    if len(text) < 200:
        return FullTextFetchResult(
            status="failed",
            source="local_pdf",
            access_type="local_user_pdf",
            entitlement_note=f"Local PDF {pdf_path.name} yielded <200 chars (may be scanned image without OCR).",
            source_url=str(pdf_path),
        )

    return FullTextFetchResult(
        status="fetched",
        source="local_pdf",
        access_type="local_user_pdf",
        content_format="pdf_text",
        text=text,
        entitlement_note=(
            f"Extracted full text from user-supplied local PDF ({pdf_path.name}, matched via {match_method})."
        ),
        source_url=str(pdf_path),
        pdf_path=str(pdf_path),
    )


# ---------------------------------------------------------------------------
# Europe PMC Open Access / PMC Full-Text JATS XML Resolver
# ---------------------------------------------------------------------------


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def parse_jats_xml(xml_text: str) -> tuple[str | None, str | None]:
    """Parse JATS fullTextXML (Europe PMC / PMC) into section-structured text and abstract."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None, None

    title: str | None = None
    abstract_parts: list[str] = []
    body_blocks: list[str] = []

    for elem in root.iter():
        lname = _local_name(elem.tag)
        if lname == "article-title" and not title:
            val = _collapse_ws("".join(elem.itertext()))
            if val:
                title = val
        elif lname == "abstract" and not abstract_parts:
            for p in elem.iter():
                if _local_name(p.tag) == "p":
                    pt = _collapse_ws("".join(p.itertext()))
                    if pt:
                        abstract_parts.append(pt)
            if not abstract_parts:
                at = _collapse_ws("".join(elem.itertext()))
                if at:
                    abstract_parts.append(at)

    abstract = "\n\n".join(abstract_parts).strip() or None

    body = next((e for e in root.iter() if _local_name(e.tag) == "body"), None)
    if body is not None:
        for sec in body.iter():
            if _local_name(sec.tag) == "sec":
                heading = ""
                paras: list[str] = []
                for child in sec:
                    cname = _local_name(child.tag)
                    if cname == "title":
                        heading = _collapse_ws("".join(child.itertext()))
                    elif cname == "p":
                        pt = _collapse_ws("".join(child.itertext()))
                        if pt:
                            paras.append(pt)
                if heading or paras:
                    parts: list[str] = []
                    if heading:
                        parts.append(f"## {heading}")
                    parts.extend(paras)
                    body_blocks.append("\n\n".join(parts))

        if not body_blocks:
            flat_paras = [
                _collapse_ws("".join(p.itertext()))
                for p in body.iter()
                if _local_name(p.tag) == "p"
            ]
            body_blocks = [p for p in flat_paras if p]

    if not body_blocks:
        return None, abstract

    out_parts: list[str] = []
    if title:
        out_parts.append(f"# {title}")
    if abstract:
        out_parts.append(f"## Abstract\n\n{abstract}")
    out_parts.extend(body_blocks)
    full_text = "\n\n".join(out_parts).strip()
    return (full_text if len(full_text) >= 400 else None), abstract


class EuropePMCConnector:
    """Zero-key resolver for legal Open Access / PMC JATS fullTextXML via Europe PMC."""

    source_name = "europe_pmc"

    def __init__(
        self,
        *,
        requests_per_second: float = 5.0,
        rate_limiter: TokenBucketRateLimiter | None = None,
        client: httpx.Client | None = None,
        usage_callback: Callable[[ApiUsageRecord], None] | None = None,
        run_id: str | None = None,
    ) -> None:
        self.rate_limiter = rate_limiter or TokenBucketRateLimiter(requests_per_second)
        self.usage_callback = usage_callback
        self.run_id = run_id
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=EUROPE_PMC_BASE_URL,
            headers={"User-Agent": f"get-paper/{__version__}"},
            timeout=httpx.Timeout(10.0, connect=5.0),
            follow_redirects=True,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> EuropePMCConnector:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _record_usage(self, api_name: str) -> None:
        if self.usage_callback is not None and self.run_id is not None:
            self.usage_callback(
                ApiUsageRecord(run_id=self.run_id, api_name=api_name, request_count=1)
            )

    def lookup_pmcid(self, paper: PaperRecord) -> tuple[str | None, str | None, bool]:
        """Find `(pmcid, abstract_backfill, is_open_access)` via Europe PMC search."""
        existing_pmcid = normalize_pmcid(paper.get_identifier("pmcid"))
        if existing_pmcid:
            return existing_pmcid, None, True

        doi = paper.get_identifier("doi")
        pmid = paper.get_identifier("pmid")
        norm_doi = normalize_doi(doi)
        if norm_doi and any(norm_doi.startswith(p) for p in ("10.48550/", "10.2139/")):
            return None, None, False
        if norm_doi:
            query = f'DOI:"{norm_doi}"'
        elif pmid:
            query = f"EXT_ID:{pmid} AND SRC:MED"
        else:
            return None, None, False

        self.rate_limiter.acquire()
        try:
            resp = self._client.get(
                f"{EUROPE_PMC_BASE_URL}/search",
                params={"query": query, "format": "json", "resultType": "core", "pageSize": 1},
            )
            self._record_usage("europe_pmc_search")
        except httpx.HTTPError:
            return None, None, False

        if resp.status_code != 200:
            return None, None, False

        try:
            results = resp.json().get("resultList", {}).get("result", [])
        except ValueError:
            return None, None, False

        if not results:
            return None, None, False

        item = results[0]
        pmcid = normalize_pmcid(item.get("pmcid"))
        abstract_raw = item.get("abstractText")
        abstract = (
            _collapse_ws(re.sub(r"<[^>]+>", " ", str(abstract_raw))) if abstract_raw else None
        )
        is_oa = str(item.get("isOpenAccess", "")).upper() == "Y"
        in_pmc = str(item.get("inPMC", "")).upper() == "Y"
        return (pmcid if pmcid and (is_oa or in_pmc) else None), abstract, (is_oa or in_pmc)

    def fetch_full_text(self, paper: PaperRecord) -> FullTextFetchResult:
        """Fetch legal OA/PMC JATS full-text XML from Europe PMC when available."""
        pmcid, abstract_meta, available = self.lookup_pmcid(paper)
        if not pmcid or not available:
            return FullTextFetchResult(
                status="not_found",
                source=self.source_name,
                access_type="none",
                abstract_backfill=abstract_meta,
                entitlement_note="No Open Access full text in Europe PMC.",
            )

        xml_url = f"{EUROPE_PMC_BASE_URL}/{pmcid}/fullTextXML"
        self.rate_limiter.acquire()
        try:
            resp = self._client.get(xml_url)
            self._record_usage("europe_pmc_fulltext")
        except httpx.HTTPError as exc:
            return FullTextFetchResult(
                status="failed",
                source=self.source_name,
                access_type="open_access",
                abstract_backfill=abstract_meta,
                entitlement_note=f"Europe PMC network error for {pmcid}: {exc}",
                source_url=xml_url,
            )

        if resp.status_code != 200:
            return FullTextFetchResult(
                status="not_found",
                source=self.source_name,
                access_type="none",
                abstract_backfill=abstract_meta,
                entitlement_note=f"Europe PMC fullTextXML returned HTTP {resp.status_code} for {pmcid}.",
                source_url=xml_url,
            )

        full_text, abstract_xml = parse_jats_xml(resp.text)
        best_abs = abstract_xml or abstract_meta
        if not full_text:
            return FullTextFetchResult(
                status="not_found",
                source=self.source_name,
                access_type="none",
                abstract_backfill=best_abs,
                entitlement_note=f"Europe PMC {pmcid} XML contained no extractable body sections.",
                source_url=xml_url,
            )

        return FullTextFetchResult(
            status="fetched",
            source=self.source_name,
            access_type="open_access",
            content_format="xml_parsed",
            text=full_text,
            abstract_backfill=best_abs,
            entitlement_note=f"Retrieved Open Access JATS full-text XML from Europe PMC ({pmcid}).",
            source_url=xml_url,
        )


# ---------------------------------------------------------------------------
# NCBI PMC Official E-utilities JATS Full-Text XML Resolver (`db=pmc`)
# ---------------------------------------------------------------------------


class NCBIPMCConnector:
    """Official NCBI E-utilities PMC JATS XML full-text resolver (`efetch.fcgi?db=pmc`).

    Covers both PMC Open Access subset AND NIHMS/author manuscripts where full XML is
    officially served via E-utilities, and can auto-resolve missing `pmcid` via PubMed.
    """

    source_name = "ncbi_pmc"

    def __init__(
        self,
        *,
        email: str | None = None,
        api_key: str | None = None,
        requests_per_second: float | None = None,
        pubmed: PubMedConnector | None = None,
        rate_limiter: TokenBucketRateLimiter | None = None,
        client: httpx.Client | None = None,
        usage_callback: Callable[[ApiUsageRecord], None] | None = None,
        run_id: str | None = None,
    ) -> None:
        self.email = email
        self.api_key = api_key
        self.pubmed = pubmed
        default_rps = 9.0 if api_key else 2.8
        rps = requests_per_second if requests_per_second is not None else default_rps
        self.rate_limiter = rate_limiter or TokenBucketRateLimiter(rps)
        self.usage_callback = usage_callback
        self.run_id = run_id
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=PUBMED_BASE_URL,
            headers={"User-Agent": f"get-paper/{__version__}"},
            timeout=25.0,
            follow_redirects=True,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> NCBIPMCConnector:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _record_usage(self, api_name: str) -> None:
        if self.usage_callback is not None and self.run_id is not None:
            self.usage_callback(
                ApiUsageRecord(run_id=self.run_id, api_name=api_name, request_count=1)
            )

    def _resolve_pmcid(self, paper: PaperRecord) -> tuple[str | None, str | None, dict[str, str]]:
        """Resolve `(pmcid, abstract_backfill, discovered_ids)` using existing IDs or PubMed."""
        discovered: dict[str, str] = {}
        existing_pmcid = normalize_pmcid(paper.get_identifier("pmcid"))
        if existing_pmcid:
            return existing_pmcid, None, discovered

        if self.pubmed is None:
            return None, None, discovered

        if self.run_id and not self.pubmed.run_id:
            self.pubmed.run_id = self.run_id
        if self.usage_callback and self.pubmed.usage_callback is None:
            self.pubmed.usage_callback = self.usage_callback

        pmid = paper.get_identifier("pmid")
        if pmid:
            try:
                recs, _, _ = self.pubmed.fetch_raw_by_pmids([pmid])
            except Exception:
                recs = []
            if recs:
                rec = recs[0]
                pmcid = normalize_pmcid(rec.get("pmcid"))
                if pmcid:
                    discovered["pmcid"] = pmcid
                return pmcid, rec.get("abstract"), discovered
            return None, None, discovered

        doi = normalize_doi(paper.get_identifier("doi"))
        if not doi or any(doi.startswith(p) for p in NON_ELSEVIER_PREPRINT_PREFIXES):
            return None, None, discovered
        if doi.startswith("10.2139/"):  # SSRN
            return None, None, discovered

        try:
            by_doi, _, _ = self.pubmed.lookup_records_by_dois([doi])
        except Exception:
            by_doi = {}
        rec = by_doi.get(doi)
        if not rec:
            return None, None, discovered

        if rec.get("pmid"):
            discovered["pmid"] = str(rec["pmid"])
        pmcid = normalize_pmcid(rec.get("pmcid"))
        if pmcid:
            discovered["pmcid"] = pmcid
        return pmcid, rec.get("abstract"), discovered

    def fetch_full_text(self, paper: PaperRecord) -> FullTextFetchResult:
        """Fetch official PMC JATS full-text XML via NCBI E-utilities (`db=pmc`)."""
        pmcid, abstract_meta, discovered = self._resolve_pmcid(paper)
        if not pmcid:
            return FullTextFetchResult(
                status="not_found",
                source=self.source_name,
                access_type="none",
                abstract_backfill=abstract_meta,
                entitlement_note="No PMCID available for NCBI PMC full-text retrieval.",
                discovered_identifiers=discovered,
            )

        params = {
            "db": "pmc",
            "id": pmcid,
            "retmode": "xml",
            "tool": PUBMED_TOOL_NAME,
        }
        if self.email:
            params["email"] = self.email
        if self.api_key:
            params["api_key"] = self.api_key

        url = f"{PUBMED_BASE_URL}/efetch.fcgi"
        self.rate_limiter.acquire()
        try:
            resp = self._client.get(url, params=params)
            self._record_usage("ncbi_pmc_fulltext")
        except httpx.HTTPError as exc:
            return FullTextFetchResult(
                status="failed",
                source=self.source_name,
                access_type="open_access",
                abstract_backfill=abstract_meta,
                entitlement_note=f"NCBI PMC network error for {pmcid}: {exc}",
                source_url=f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/",
                discovered_identifiers=discovered,
            )

        pmc_web_url = f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/"
        if resp.status_code != 200:
            return FullTextFetchResult(
                status="not_found",
                source=self.source_name,
                access_type="none",
                abstract_backfill=abstract_meta,
                entitlement_note=f"NCBI PMC efetch returned HTTP {resp.status_code} for {pmcid}.",
                source_url=pmc_web_url,
                discovered_identifiers=discovered,
            )

        full_text, abstract_xml = parse_jats_xml(resp.text)
        best_abs = abstract_xml or abstract_meta
        if not full_text:
            restricted_hint = (
                "Publisher restricts PMC XML distribution for this article."
                if "does not allow downloading of the full text in XML form" in resp.text
                else f"NCBI PMC {pmcid} XML contained no extractable body sections."
            )
            return FullTextFetchResult(
                status="not_found",
                source=self.source_name,
                access_type="none",
                abstract_backfill=best_abs,
                entitlement_note=restricted_hint,
                source_url=pmc_web_url,
                discovered_identifiers=discovered,
            )

        return FullTextFetchResult(
            status="fetched",
            source=self.source_name,
            access_type="open_access",
            content_format="xml_parsed",
            text=full_text,
            abstract_backfill=best_abs,
            entitlement_note=f"Retrieved JATS full-text XML via official NCBI PMC E-utilities ({pmcid}).",
            source_url=pmc_web_url,
            discovered_identifiers=discovered,
        )


# ---------------------------------------------------------------------------
# OpenAlex Open Access URL Resolver (OA PDF / OA HTML)
# ---------------------------------------------------------------------------


def _html_to_text(raw_html: str) -> str:
    cleaned = re.sub(
        r"<(script|style|nav|header|footer|aside|noscript)\b[^>]*>.*?</\1>",
        " ",
        raw_html,
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned = re.sub(
        r"</?(p|div|section|article|h[1-6]|li|br|tr)\b[^>]*>", "\n", cleaned, flags=re.I
    )
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    return _clean_plain_text(cleaned)


DEFAULT_RETRY_ATTEMPTS = 3
DEFAULT_RETRY_BASE_SECONDS = 1.5
DEFAULT_RETRY_MAX_SECONDS = 20.0


def _retry_delay(resp: httpx.Response | None, attempt: int) -> float:
    """Honor `Retry-After` when present, else exponential backoff with a hard ceiling."""
    if resp is not None:
        raw = resp.headers.get("retry-after")
        if raw:
            try:
                return min(max(float(raw.strip()), 0.0), DEFAULT_RETRY_MAX_SECONDS)
            except ValueError:
                pass
    return min(DEFAULT_RETRY_BASE_SECONDS * (2 ** (attempt - 1)), DEFAULT_RETRY_MAX_SECONDS)


def http_get_with_retry(
    client: httpx.Client,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    attempts: int = DEFAULT_RETRY_ATTEMPTS,
    sleep: Callable[[float], None] | None = None,
) -> tuple[httpx.Response | None, str]:
    """GET a URL, retrying transient throttling (429/5xx) with backoff.

    Returns `(response, error)`. A response is returned for any non-retryable status so the
    caller keeps full control of classification; `response is None` means every attempt
    raised a transport error or stayed throttled.
    """
    wait = sleep or time.sleep
    last_error = ""
    resp: httpx.Response | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            resp = client.get(url, headers=headers) if headers else client.get(url)
        except httpx.HTTPError as exc:
            last_error = f"Network error fetching {url}: {exc}"
            if attempt >= attempts:
                return None, last_error
            wait(_retry_delay(None, attempt))
            continue
        if resp.status_code in TRANSIENT_HTTP_STATUSES and attempt < attempts:
            wait(_retry_delay(resp, attempt))
            continue
        return resp, ""
    return resp, last_error


def fetch_openalex_oa_url(
    paper: PaperRecord,
    *,
    client: httpx.Client | None = None,
) -> FullTextFetchResult:
    """Download an Open Access PDF or clean OA HTML page from paper.oa_url."""
    if not paper.is_oa or not paper.oa_url:
        return FullTextFetchResult(
            status="not_found",
            source="openalex_oa",
            access_type="none",
            entitlement_note="Paper is not Open Access or lacks oa_url.",
        )

    owns_client = client is None
    http_client = client or httpx.Client(
        headers={
            "User-Agent": f"get-paper/{__version__} (academic research OA fetcher)",
            "Accept": "application/pdf, text/html, text/plain;q=0.9, */*;q=0.5",
        },
        timeout=30.0,
        follow_redirects=True,
    )
    try:
        resp, net_error = http_get_with_retry(http_client, paper.oa_url)
        if resp is None:
            return FullTextFetchResult(
                status="failed",
                source="openalex_oa",
                access_type="open_access",
                entitlement_note=net_error,
                source_url=paper.oa_url,
            )

        if resp.status_code in (401, 403, 406, 451):
            # A verification wall (Cloudflare/hCaptcha) is a different problem from a real
            # permission denial: the browser path can clear the former automatically.
            body_sample = ""
            try:
                body_sample = resp.text[:8000]
            except Exception:
                body_sample = ""
            verdict = detect_challenge(
                url=str(resp.url), body_sample=body_sample, http_status=resp.status_code
            )
            return FullTextFetchResult(
                status="entitlement_denied",
                source="openalex_oa",
                access_type="none",
                entitlement_note=(
                    f"OA URL returned HTTP {resp.status_code} "
                    f"(verification wall `{verdict.marker}`; browser pass may resolve)"
                    if verdict.is_bot_check
                    else f"OA URL returned HTTP {resp.status_code} (host blocked or requires browser auth)."
                ),
                source_url=paper.oa_url,
                challenge_kind=verdict.kind if verdict.is_blocked else "",
                challenge_marker=verdict.marker,
            )
        if resp.status_code == 429 or resp.status_code in TRANSIENT_HTTP_STATUSES:
            return FullTextFetchResult(
                status="failed",
                source="openalex_oa",
                access_type="open_access",
                entitlement_note=(
                    f"OA URL stayed throttled after {DEFAULT_RETRY_ATTEMPTS} attempts "
                    f"(HTTP {resp.status_code}); retry later."
                ),
                source_url=paper.oa_url,
                retryable=True,
            )
        if resp.status_code != 200:
            return FullTextFetchResult(
                status="not_found",
                source="openalex_oa",
                access_type="none",
                entitlement_note=f"OA URL returned HTTP {resp.status_code}.",
                source_url=paper.oa_url,
            )

        if len(resp.content) > MAX_OA_DOWNLOAD_BYTES:
            return FullTextFetchResult(
                status="failed",
                source="openalex_oa",
                access_type="open_access",
                entitlement_note=f"OA download exceeded {MAX_OA_DOWNLOAD_BYTES // (1024 * 1024)} MB safety limit.",
                source_url=paper.oa_url,
            )

        ctype = resp.headers.get("content-type", "").lower()
        is_pdf = "application/pdf" in ctype or resp.content[:5] == b"%PDF-"
        source_url_used = paper.oa_url

        # If an OA landing page (e.g. ACL Anthology / repository) advertises <meta name="citation_pdf_url">,
        # follow the official PDF link instead of treating the metadata HTML page as full text.
        if not is_pdf and "html" in ctype:
            m_pdf = re.search(
                r'<meta\b[^>]*name=["\']citation_pdf_url["\'][^>]*content=["\']([^"\']+)["\']',
                resp.text[:25000],
                flags=re.IGNORECASE,
            ) or re.search(
                r'<meta\b[^>]*content=["\']([^"\']+)["\'][^>]*name=["\']citation_pdf_url["\']',
                resp.text[:25000],
                flags=re.IGNORECASE,
            )
            if m_pdf:
                cand_pdf_url = html.unescape(m_pdf.group(1).strip())
                if cand_pdf_url.startswith(("http://", "https://")):
                    try:
                        pdf_resp = http_client.get(cand_pdf_url)
                        if (
                            pdf_resp.status_code == 200
                            and len(pdf_resp.content) <= MAX_OA_DOWNLOAD_BYTES
                            and (
                                "application/pdf"
                                in pdf_resp.headers.get("content-type", "").lower()
                                or pdf_resp.content[:5] == b"%PDF-"
                            )
                        ):
                            resp = pdf_resp
                            is_pdf = True
                            source_url_used = cand_pdf_url
                    except httpx.HTTPError:
                        pass
    finally:
        if owns_client:
            http_client.close()

    if is_pdf:
        try:
            text = extract_text_from_pdf_bytes(resp.content)
        except Exception as exc:
            return FullTextFetchResult(
                status="failed",
                source="openalex_oa",
                access_type="open_access",
                entitlement_note=f"Failed to extract text from OA PDF: {exc}",
                source_url=source_url_used,
            )
        if len(text) < 400:
            return FullTextFetchResult(
                status="failed",
                source="openalex_oa",
                access_type="open_access",
                entitlement_note="OA PDF yielded too little text (<400 chars).",
                source_url=source_url_used,
            )
        return FullTextFetchResult(
            status="fetched",
            source="openalex_oa",
            access_type="open_access",
            content_format="pdf_text",
            text=text,
            entitlement_note="Downloaded and extracted Open Access PDF via oa_url.",
            source_url=source_url_used,
            pdf_bytes=resp.content,
        )

    # Plain text or HTML OA page (skip anti-bot / paywall landing pages)
    text = _clean_plain_text(resp.text) if "text/plain" in ctype else _html_to_text(resp.text)
    lower = text[:4000].lower()
    if any(marker in lower for marker in INTERSTITIAL_MARKERS):
        return FullTextFetchResult(
            status="entitlement_denied",
            source="openalex_oa",
            access_type="none",
            entitlement_note="OA URL returned a bot-check or login/paywall landing page rather than full text.",
            source_url=paper.oa_url,
        )
    if len(text) < 1500:
        return FullTextFetchResult(
            status="not_found",
            source="openalex_oa",
            access_type="none",
            entitlement_note="OA landing page did not contain full article text (<1500 chars).",
            source_url=paper.oa_url,
        )
    return FullTextFetchResult(
        status="fetched",
        source="openalex_oa",
        access_type="open_access",
        content_format="text",
        text=text,
        entitlement_note="Extracted Open Access article text via oa_url.",
        source_url=paper.oa_url,
    )
