"""Explicit paper ingestion pipeline (`get-paper add`): DOIs, PMIDs, OpenAlex W-IDs, or files."""

from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

import httpx

from get_paper import __version__
from get_paper.config import LiteratureConfig
from get_paper.connectors.openalex import (
    OpenAlexConnector,
    normalize_doi,
    normalize_pmcid,
    strip_openalex_prefix,
)
from get_paper.connectors.pubmed import PubMedConnector, normalize_pmid
from get_paper.db.repository import Repository
from get_paper.exporters.bibtex import export_bibtex
from get_paper.models import AuthorRecord, Identifier, PaperRecord, RunRecord
from get_paper.pipelines.dedup import Deduplicator

DOI_EXTRACT_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"'<>)\],;\\]+)", re.IGNORECASE)
PMID_EXTRACT_RE = re.compile(
    r"(?:pmid[:\s]+|https?://pubmed\.ncbi\.nlm\.nih\.gov/)(\d{6,9})\b", re.IGNORECASE
)
OPENALEX_EXTRACT_RE = re.compile(
    r"(?:https?://openalex\.org/|openalex:)(W\d{6,12})\b", re.IGNORECASE
)


def parse_paper_refs_from_text(text: str) -> list[str]:
    """Extract unique normalized DOIs, PMIDs, and OpenAlex IDs from raw text, Markdown, BibTeX, or HTML."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        if val not in seen:
            seen.add(val)
            found.append(val)

    for m in DOI_EXTRACT_RE.finditer(text):
        raw = html.unescape(m.group(1))
        # Strip trailing HTML/JS escapes and punctuation commonly glued in WeChat/web HTML
        raw = re.split(r"\\x3c|<|&lt;", raw, maxsplit=1)[0]
        raw = raw.rstrip(".,;:)]}>'\"")
        norm = normalize_doi(raw)
        if norm and "/" in norm and len(norm.split("/", 1)[1]) >= 2:
            _add(norm)

    for m in PMID_EXTRACT_RE.finditer(text):
        _add(f"pmid:{m.group(1)}")

    for m in OPENALEX_EXTRACT_RE.finditer(text):
        _add(m.group(1).upper())

    return found


def classify_ref(raw: str) -> tuple[str, str]:
    """Classify a single CLI reference token into `('doi' | 'pmid' | 'pmcid' | 'openalex_id' | 'unknown', value)`."""
    s = raw.strip().rstrip(".,;:")
    if not s:
        return "unknown", ""

    if re.match(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)?10\.\d{4,9}/", s, flags=re.IGNORECASE):
        cleaned = re.sub(r"^doi:\s*", "", s, flags=re.IGNORECASE)
        norm = normalize_doi(cleaned)
        if norm:
            return "doi", norm

    if re.match(r"^(?:https?://openalex\.org/|openalex:)?W\d{5,}$", s, flags=re.IGNORECASE):
        wid = strip_openalex_prefix(re.sub(r"^openalex:", "", s, flags=re.IGNORECASE))
        if wid:
            return "openalex_id", wid.upper()

    if re.match(
        r"^(?:https?://(?:www\.|pmc\.)?ncbi\.nlm\.nih\.gov/(?:pmc/)?articles/)?PMC\d+$",
        s,
        flags=re.IGNORECASE,
    ):
        pmcid = normalize_pmcid(s)
        if pmcid:
            return "pmcid", pmcid

    pmid = normalize_pmid(s)
    if pmid:
        return "pmid", pmid

    return "unknown", s


def _fetch_crossref_fallback(doi: str, *, mailto: str | None = None) -> PaperRecord | None:
    """Resolve a brand-new DOI via Crossref Works API when OpenAlex and PubMed have not indexed it yet."""
    ua = f"get-paper/{__version__}" + (f" (mailto:{mailto})" if mailto else "")
    try:
        with httpx.Client(
            headers={"User-Agent": ua}, timeout=12.0, follow_redirects=True
        ) as client:
            resp = client.get(f"https://api.crossref.org/works/{quote(doi, safe='/')}")
            if resp.status_code != 200:
                return None
            msg = resp.json().get("message") or {}
    except Exception:
        return None

    titles = msg.get("title") or []
    title = str(titles[0]).strip() if titles else f"Untitled ({doi})"
    abstract_raw = msg.get("abstract")
    abstract = (
        re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(abstract_raw)))).strip()
        if abstract_raw
        else None
    )

    year: int | None = None
    for date_key in ("published-online", "published-print", "issued", "created"):
        parts = (msg.get(date_key) or {}).get("date-parts") or []
        if parts and parts[0] and isinstance(parts[0][0], int):
            year = parts[0][0]
            break

    container = msg.get("container-title") or []
    source_title = str(container[0]).strip() if container else None

    authors: list[AuthorRecord] = []
    for idx, au in enumerate(msg.get("author") or []):
        given = str(au.get("given") or "").strip()
        family = str(au.get("family") or "").strip()
        name = f"{given} {family}".strip() or str(au.get("name") or "").strip()
        if not name:
            continue
        orcid = str(au.get("ORCID") or "").strip() or None
        if orcid:
            orcid = re.sub(r"^https?://orcid\.org/", "", orcid, flags=re.IGNORECASE)
        ah = hashlib.sha1(name.lower().encode("utf-8")).hexdigest()[:12]
        authors.append(
            AuthorRecord(
                id=f"auth:orcid:{orcid}" if orcid else f"auth:cr:{ah}",
                display_name=name,
                orcid=orcid,
                author_order=idx,
            )
        )

    return PaperRecord(
        id=f"doi:{doi}",
        title=title,
        abstract=abstract,
        abstract_source="crossref_fallback" if abstract else "missing",
        publication_year=year,
        source_title=source_title,
        document_type="article",
        is_oa=False,
        oa_url=f"https://doi.org/{doi}",
        raw_source="crossref",
        identifiers=[Identifier(id_type="doi", id_value=doi, source="crossref")],
        authors=authors,
    )


@dataclass
class AddPaperItem:
    ref: str
    kind: str
    status: str  # added | updated | unchanged | not_found
    paper_id: str | None = None
    citekey: str | None = None
    doi: str | None = None
    pmid: str | None = None
    pmcid: str | None = None
    has_abstract: bool = False
    sources_used: str = ""
    title: str = ""


@dataclass
class AddOutcome:
    run: RunRecord
    items: list[AddPaperItem] = field(default_factory=list)
    added_count: int = 0
    updated_count: int = 0
    unchanged_count: int = 0
    not_found_count: int = 0
    bibtex_path: Path | None = None
    run_artifact_path: Path | None = None


def run_add_pipeline(
    *,
    project_dir: Path,
    config: LiteratureConfig,
    repo: Repository,
    refs: list[str],
    openalex: OpenAlexConnector,
    pubmed: PubMedConnector | None = None,
    dry_run: bool = False,
) -> AddOutcome:
    """Resolve and ingest explicit DOIs, PMIDs, PMCIDs, or OpenAlex W-IDs into SQLite."""
    classified: list[tuple[str, str, str]] = []
    seen_keys: set[tuple[str, str]] = set()
    for raw in refs:
        kind, val = classify_ref(raw)
        if not val:
            continue
        key = (kind, val)
        if key not in seen_keys:
            seen_keys.add(key)
            classified.append((raw.strip(), kind, val))

    run = repo.start_run(
        project_id=config.project,
        run_type="add",
        source="openalex+pubmed+crossref",
        query=f"refs={len(classified)}",
        config_hash=config.config_hash(),
    )
    openalex.run_id = run.id
    openalex.usage_callback = repo.record_api_usage
    if pubmed is not None:
        pubmed.run_id = run.id
        pubmed.usage_callback = repo.record_api_usage

    outcome = AddOutcome(run=run)
    if dry_run:
        for raw, kind, val in classified:
            outcome.items.append(
                AddPaperItem(ref=val or raw, kind=kind, status="dry_run", sources_used="planned")
            )
        run.status = "succeeded"
        run.metrics = {"dry_run": True, "requested": len(classified)}
        repo.finish_run(run, None)
        return outcome

    dedup = Deduplicator(repo)

    # Batch-resolve PubMed records for all DOIs and PMIDs upfront (fast!)
    pm_by_doi: dict[str, dict] = {}
    pm_by_pmid: dict[str, dict] = {}
    if pubmed is not None:
        dois = [val for _, kind, val in classified if kind == "doi"]
        pmids = [val for _, kind, val in classified if kind == "pmid"]
        if dois:
            pm_by_doi, _, _ = pubmed.lookup_records_by_dois(dois)
        if pmids:
            recs, _, _ = pubmed.fetch_raw_by_pmids(pmids)
            for rec in recs:
                pm_by_pmid[str(rec["pmid"])] = rec

    try:
        for raw, kind, val in classified:
            oa_rec: PaperRecord | None = None
            pm_rec: PaperRecord | None = None
            cr_rec: PaperRecord | None = None
            sources: list[str] = []

            if kind == "doi":
                oa_rec = openalex.fetch_work_by_doi(val)
                if oa_rec:
                    sources.append("openalex")
                pm_raw = pm_by_doi.get(val)
                if pm_raw and pubmed is not None:
                    pm_rec = pubmed.normalize(pm_raw)
                    sources.append("pubmed")
                if oa_rec is None and pm_rec is None:
                    cr_rec = _fetch_crossref_fallback(val, mailto=openalex.mailto)
                    if cr_rec:
                        sources.append("crossref")
            elif kind == "pmid":
                pm_raw = pm_by_pmid.get(val)
                if pm_raw and pubmed is not None:
                    pm_rec = pubmed.normalize(pm_raw)
                    sources.append("pubmed")
                    if pm_rec.get_identifier("doi"):
                        oa_rec = openalex.fetch_work_by_doi(pm_rec.get_identifier("doi") or "")
                        if oa_rec:
                            sources.insert(0, "openalex")
            elif kind == "openalex_id":
                batch = openalex.fetch_by_ids([val])
                oa_rec = batch[0] if batch else None
                if oa_rec:
                    sources.append("openalex")
                    doi = oa_rec.get_identifier("doi")
                    if doi and pubmed is not None:
                        pm_hit, _, _ = pubmed.lookup_records_by_dois([doi])
                        if doi in pm_hit:
                            pm_rec = pubmed.normalize(pm_hit[doi])
                            sources.append("pubmed")
            elif kind == "pmcid" and pubmed is not None:
                pmids, _, _ = pubmed.esearch(f'"{val}"[pmc]', retmax=1)
                if pmids:
                    recs, _, _ = pubmed.fetch_raw_by_pmids(pmids)
                    if recs:
                        pm_rec = pubmed.normalize(recs[0])
                        sources.append("pubmed")
                        doi = pm_rec.get_identifier("doi")
                        if doi:
                            oa_rec = openalex.fetch_work_by_doi(doi)
                            if oa_rec:
                                sources.insert(0, "openalex")

            primary = oa_rec or pm_rec or cr_rec
            if primary is None:
                outcome.not_found_count += 1
                outcome.items.append(
                    AddPaperItem(ref=val or raw, kind=kind, status="not_found", sources_used="none")
                )
                continue

            res = dedup.ingest(primary)
            if oa_rec is not None and pm_rec is not None:
                res2 = dedup.ingest(pm_rec)
                if res.action == "unchanged" and res2.action == "updated":
                    res = res2

            stored = repo.get_paper(res.paper_id) or primary
            if res.action == "inserted":
                outcome.added_count += 1
                status = "added"
            elif res.action == "updated":
                outcome.updated_count += 1
                status = "updated"
            else:
                outcome.unchanged_count += 1
                status = "unchanged"

            outcome.items.append(
                AddPaperItem(
                    ref=val or raw,
                    kind=kind,
                    status=status,
                    paper_id=stored.id,
                    citekey=stored.citekey,
                    doi=stored.get_identifier("doi"),
                    pmid=stored.get_identifier("pmid"),
                    pmcid=stored.get_identifier("pmcid"),
                    has_abstract=bool(stored.abstract and stored.abstract.strip()),
                    sources_used="+".join(sources),
                    title=stored.title,
                )
            )
        run.status = "succeeded"
    except Exception as exc:
        run.status = "failed"
        run.errors.append(f"Add pipeline failed: {exc}")

    run.metrics = {
        "requested": len(classified),
        "added": outcome.added_count,
        "updated": outcome.updated_count,
        "unchanged": outcome.unchanged_count,
        "not_found": outcome.not_found_count,
    }
    outcome.run_artifact_path = repo.finish_run(run, project_dir)
    if outcome.added_count > 0 or outcome.updated_count > 0:
        all_papers = repo.list_papers(include_stubs=False)
        outcome.bibtex_path = export_bibtex(all_papers, project_dir / "bibtex" / "references.bib")
    return outcome
