"""Explicit paper ingestion & resolution pipeline (`get-paper add` & shared ref/title resolver).

Supports DOIs, arXiv IDs (new & legacy), PMIDs, PMCIDs, OpenAlex W-IDs, exact/fuzzy paper titles,
and automatic identifier extraction from text/Markdown/HTML/BibTeX files.
"""

from __future__ import annotations

import hashlib
import html
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import quote

import httpx

from get_paper import __version__
from get_paper.config import LiteratureConfig
from get_paper.connectors.arxiv import ArxivConnector, normalize_arxiv_id
from get_paper.connectors.openalex import (
    OpenAlexConnector,
    normalize_doi,
    normalize_pmcid,
    strip_openalex_prefix,
)
from get_paper.connectors.pubmed import PubMedConnector, normalize_pmid
from get_paper.connectors.semantic_scholar import SemanticScholarConnector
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
ARXIV_EXTRACT_RE = re.compile(
    r"(?:arxiv[:\s]+|https?://(?:export\.|browse\.)?arxiv\.org/(?:abs|pdf|html)/)"
    r"([a-z\-]+(?:\.[a-z\-]+)?/\d{7}(?:v\d+)?|\d{4}\.\d{4,5}(?:v\d+)?)",
    re.IGNORECASE,
)


def parse_paper_refs_from_text(text: str) -> list[str]:
    """Extract unique normalized DOIs, arXiv IDs, PMIDs, and OpenAlex IDs from raw text/MD/BibTeX/HTML."""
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

    for m in ARXIV_EXTRACT_RE.finditer(text):
        norm_ax = normalize_arxiv_id(m.group(1))
        if norm_ax:
            _add(f"arXiv:{norm_ax}")

    for m in PMID_EXTRACT_RE.finditer(text):
        _add(f"pmid:{m.group(1)}")

    for m in OPENALEX_EXTRACT_RE.finditer(text):
        _add(m.group(1).upper())

    return found


def classify_ref(raw: str) -> tuple[str, str]:
    """Classify a CLI reference token into `('doi' | 'arxiv_id' | 'pmid' | 'pmcid' | 'openalex_id' | 'unknown', value)`."""
    s = raw.strip().rstrip(".,;:")
    if not s:
        return "unknown", ""

    if re.match(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)?10\.\d{4,9}/", s, flags=re.IGNORECASE):
        cleaned = re.sub(r"^doi:\s*", "", s, flags=re.IGNORECASE)
        norm = normalize_doi(cleaned)
        if norm:
            return "doi", norm

    # Check arXiv IDs / URLs before PMID/unknown (never collides with numeric PMIDs)
    ax = normalize_arxiv_id(s)
    if ax:
        return "arxiv_id", ax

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
    return _crossref_message_to_paper(msg, fallback_doi=doi)


def _fetch_crossref_by_title(
    title: str, *, mailto: str | None = None, min_similarity: float = 0.85
) -> PaperRecord | None:
    """Resolve a paper by title via Crossref Works API with strict normalized title similarity."""
    cleaned = title.strip()
    if not cleaned:
        return None
    target_norm = re.sub(r"[^a-z0-9]+", " ", cleaned.lower()).strip()
    ua = f"get-paper/{__version__}" + (f" (mailto:{mailto})" if mailto else "")
    try:
        with httpx.Client(
            headers={"User-Agent": ua}, timeout=12.0, follow_redirects=True
        ) as client:
            resp = client.get(
                "https://api.crossref.org/works",
                params={"query.title": cleaned, "rows": 5},
            )
            if resp.status_code != 200:
                return None
            items = (resp.json().get("message") or {}).get("items") or []
    except Exception:
        return None

    best_msg: dict | None = None
    best_sim = 0.0
    for msg in items:
        titles = msg.get("title") or []
        cand_title = str(titles[0]).strip() if titles else ""
        cand_norm = re.sub(r"[^a-z0-9]+", " ", cand_title.lower()).strip()
        if not cand_norm:
            continue
        sim = SequenceMatcher(None, target_norm, cand_norm).ratio()
        if cand_norm == target_norm:
            return _crossref_message_to_paper(msg)
        if sim > best_sim:
            best_sim = sim
            best_msg = msg
    if best_msg is not None and best_sim >= min_similarity:
        return _crossref_message_to_paper(best_msg)
    return None


def _crossref_message_to_paper(msg: dict, *, fallback_doi: str | None = None) -> PaperRecord | None:
    doi = normalize_doi(str(msg.get("DOI") or "") or fallback_doi)
    if not doi:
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

    identifiers = [Identifier(id_type="doi", id_value=doi, source="crossref")]
    if doi.startswith("10.48550/arxiv."):
        ax = normalize_arxiv_id(doi)
        if ax:
            identifiers.append(Identifier(id_type="arxiv_id", id_value=ax, source="crossref"))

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
        identifiers=identifiers,
        authors=authors,
    )


def merge_paper_records(primary: PaperRecord, secondary: PaperRecord) -> PaperRecord:
    """Merge complementary metadata & identifiers from two source PaperRecords in-memory."""
    merged_ids: list[Identifier] = list(primary.identifiers)
    seen_ids = {(i.id_type, i.id_value) for i in merged_ids}
    for ident in secondary.identifiers:
        key = (ident.id_type, ident.id_value)
        if key not in seen_ids:
            seen_ids.add(key)
            merged_ids.append(ident)

    citations = primary.citation_count
    if secondary.citation_count is not None:
        citations = (
            max(citations, secondary.citation_count)
            if citations is not None
            else secondary.citation_count
        )

    return primary.model_copy(
        update={
            "abstract": primary.abstract or secondary.abstract,
            "abstract_source": (
                primary.abstract_source if primary.abstract else secondary.abstract_source
            ),
            "publication_year": primary.publication_year or secondary.publication_year,
            "source_title": primary.source_title or secondary.source_title,
            "citation_count": citations,
            "is_oa": bool(primary.is_oa or secondary.is_oa),
            "oa_status": primary.oa_status or secondary.oa_status,
            "oa_url": primary.oa_url or secondary.oa_url,
            "license": primary.license or secondary.license,
            "identifiers": merged_ids,
            "authors": primary.authors or secondary.authors,
        }
    )


def resolve_title_across_sources(
    title: str,
    *,
    openalex: OpenAlexConnector | None = None,
    s2: SemanticScholarConnector | None = None,
    arxiv: ArxivConnector | None = None,
    mailto: str | None = None,
) -> tuple[PaperRecord | None, list[str]]:
    """Resolve a paper title across OpenAlex, Semantic Scholar, arXiv, and Crossref with similarity guard."""
    sources: list[str] = []
    oa_rec = openalex.fetch_work_by_title(title) if openalex is not None else None
    if oa_rec:
        sources.append("openalex")

    s2_rec: PaperRecord | None = None
    if s2 is not None and (oa_rec is None or not oa_rec.abstract or not oa_rec.is_oa):
        s2_rec = s2.match_title(title)
        if s2_rec:
            sources.append("semantic_scholar")

    if oa_rec and s2_rec:
        return merge_paper_records(oa_rec, s2_rec), sources
    if oa_rec:
        return oa_rec, sources
    if s2_rec:
        return s2_rec, sources

    if arxiv is not None:
        cleaned = title.strip()
        target_norm = re.sub(r"[^a-z0-9]+", " ", cleaned.lower()).strip()
        try:
            batch = arxiv.search(f'ti:"{cleaned}"', per_page=5)
            for raw in batch.records:
                cand_norm = re.sub(r"[^a-z0-9]+", " ", str(raw.get("title") or "").lower()).strip()
                if cand_norm and SequenceMatcher(None, target_norm, cand_norm).ratio() >= 0.85:
                    return arxiv.normalize(raw), ["arxiv"]
        except Exception:
            pass

    cr_rec = _fetch_crossref_by_title(title, mailto=mailto)
    if cr_rec:
        return cr_rec, ["crossref"]

    return None, []


def resolve_ref_across_sources(
    raw_ref: str,
    *,
    openalex: OpenAlexConnector | None = None,
    pubmed: PubMedConnector | None = None,
    arxiv: ArxivConnector | None = None,
    s2: SemanticScholarConnector | None = None,
    pm_by_doi: dict[str, dict] | None = None,
    pm_by_pmid: dict[str, dict] | None = None,
    arxiv_by_id: dict[str, dict] | None = None,
) -> tuple[str, str, list[PaperRecord], list[str]]:
    """Resolve one identifier token into `(kind, norm_val, matched_records, source_names)`."""
    kind, val = classify_ref(raw_ref)
    if not val or kind == "unknown":
        return kind, val, [], []

    records: list[PaperRecord] = []
    sources: list[str] = []

    if kind == "doi":
        oa_rec = openalex.fetch_work_by_doi(val) if openalex is not None else None
        if oa_rec:
            records.append(oa_rec)
            sources.append("openalex")

        if val.startswith("10.48550/arxiv.") and arxiv is not None:
            aid = normalize_arxiv_id(val)
            if aid:
                ax_raw = (arxiv_by_id or {}).get(aid)
                if ax_raw is None:
                    ax_list, _, _ = arxiv.fetch_raw_by_ids([aid])
                    ax_raw = ax_list[0] if ax_list else None
                if ax_raw:
                    records.append(arxiv.normalize(ax_raw))
                    sources.append("arxiv")

        pm_raw = (pm_by_doi or {}).get(val)
        if pm_raw is None and pubmed is not None and pm_by_doi is None:
            by_doi, _, _ = pubmed.lookup_records_by_dois([val])
            pm_raw = by_doi.get(val)
        if pm_raw and pubmed is not None:
            records.append(pubmed.normalize(pm_raw))
            sources.append("pubmed")

        if not records and s2 is not None:
            s2_raw, _ = s2.fetch_raw_paper(f"DOI:{val}", graceful=True)
            if s2_raw:
                records.append(s2.normalize(s2_raw))
                sources.append("semantic_scholar")

        if not records:
            cr_rec = _fetch_crossref_fallback(val, mailto=openalex.mailto if openalex else None)
            if cr_rec:
                records.append(cr_rec)
                sources.append("crossref")

    elif kind == "arxiv_id":
        ax_rec: PaperRecord | None = None
        if arxiv is not None:
            ax_raw = (arxiv_by_id or {}).get(val)
            if ax_raw is None:
                ax_list, _, _ = arxiv.fetch_raw_by_ids([val])
                ax_raw = ax_list[0] if ax_list else None
            if ax_raw:
                ax_rec = arxiv.normalize(ax_raw)
                records.append(ax_rec)
                sources.append("arxiv")

        if openalex is not None:
            lookup_doi = (
                ax_rec.get_identifier("doi") if ax_rec else None
            ) or f"10.48550/arxiv.{val}"
            oa_rec = openalex.fetch_work_by_doi(lookup_doi)
            if oa_rec:
                records.append(oa_rec)
                sources.append("openalex")

        if not records and s2 is not None:
            s2_raw, _ = s2.fetch_raw_paper(f"ARXIV:{val}", graceful=True)
            if s2_raw:
                records.append(s2.normalize(s2_raw))
                sources.append("semantic_scholar")

    elif kind == "pmid":
        pm_raw = (pm_by_pmid or {}).get(val)
        if pm_raw is None and pubmed is not None and pm_by_pmid is None:
            recs, _, _ = pubmed.fetch_raw_by_pmids([val])
            pm_raw = recs[0] if recs else None
        if pm_raw and pubmed is not None:
            pm_rec = pubmed.normalize(pm_raw)
            doi = pm_rec.get_identifier("doi")
            if doi and openalex is not None:
                oa_rec = openalex.fetch_work_by_doi(doi)
                if oa_rec:
                    records.append(oa_rec)
                    sources.append("openalex")
            records.append(pm_rec)
            sources.append("pubmed")

    elif kind == "openalex_id":
        if openalex is not None:
            batch = openalex.fetch_by_ids([val])
            oa_rec = batch[0] if batch else None
            if oa_rec:
                records.append(oa_rec)
                sources.append("openalex")
                doi = oa_rec.get_identifier("doi")
                if doi and pubmed is not None:
                    pm_hit, _, _ = pubmed.lookup_records_by_dois([doi])
                    if doi in pm_hit:
                        records.append(pubmed.normalize(pm_hit[doi]))
                        sources.append("pubmed")

    elif kind == "pmcid" and pubmed is not None:
        pmids, _, _ = pubmed.esearch(f'"{val}"[pmc]', retmax=1)
        if pmids:
            recs, _, _ = pubmed.fetch_raw_by_pmids(pmids)
            if recs:
                pm_rec = pubmed.normalize(recs[0])
                doi = pm_rec.get_identifier("doi")
                if doi and openalex is not None:
                    oa_rec = openalex.fetch_work_by_doi(doi)
                    if oa_rec:
                        records.append(oa_rec)
                        sources.append("openalex")
                records.append(pm_rec)
                sources.append("pubmed")

    return kind, val, records, sources


@dataclass
class AddPaperItem:
    ref: str
    kind: str
    status: str  # added | updated | unchanged | not_found | dry_run
    paper_id: str | None = None
    citekey: str | None = None
    doi: str | None = None
    arxiv_id: str | None = None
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
    titles: list[str] | None = None,
    openalex: OpenAlexConnector,
    pubmed: PubMedConnector | None = None,
    arxiv: ArxivConnector | None = None,
    s2: SemanticScholarConnector | None = None,
    dry_run: bool = False,
) -> AddOutcome:
    """Resolve and ingest explicit DOIs, arXiv IDs, PMIDs, PMCIDs, OpenAlex W-IDs, or titles into SQLite."""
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

    cleaned_titles = [t.strip() for t in (titles or []) if t and t.strip()]

    run = repo.start_run(
        project_id=config.project,
        run_type="add",
        source="openalex+pubmed+arxiv+crossref",
        query=f"refs={len(classified)} titles={len(cleaned_titles)}",
        config_hash=config.config_hash(),
    )
    openalex.run_id = run.id
    openalex.usage_callback = repo.record_api_usage
    if pubmed is not None:
        pubmed.run_id = run.id
        pubmed.usage_callback = repo.record_api_usage
    if arxiv is not None:
        arxiv.run_id = run.id
        arxiv.usage_callback = repo.record_api_usage
    if s2 is not None:
        s2.run_id = run.id
        s2.usage_callback = repo.record_api_usage

    outcome = AddOutcome(run=run)
    if dry_run:
        for raw, kind, val in classified:
            outcome.items.append(
                AddPaperItem(ref=val or raw, kind=kind, status="dry_run", sources_used="planned")
            )
        for t in cleaned_titles:
            outcome.items.append(
                AddPaperItem(ref=t, kind="title", status="dry_run", sources_used="planned")
            )
        run.status = "succeeded"
        run.metrics = {"dry_run": True, "requested": len(classified) + len(cleaned_titles)}
        repo.finish_run(run, None)
        return outcome

    dedup = Deduplicator(repo)

    # Batch-resolve PubMed & arXiv upfront for speed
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

    arxiv_by_id: dict[str, dict] = {}
    if arxiv is not None:
        ax_ids = [val for _, kind, val in classified if kind == "arxiv_id"]
        for _, kind, val in classified:
            if kind == "doi" and val.startswith("10.48550/arxiv."):
                aid = normalize_arxiv_id(val)
                if aid and aid not in ax_ids:
                    ax_ids.append(aid)
        if ax_ids:
            ax_recs, _, _ = arxiv.fetch_raw_by_ids(ax_ids)
            for rec in ax_recs:
                arxiv_by_id[str(rec["arxiv_id"])] = rec

    def _ingest_resolved(
        ref_label: str, kind: str, matched: list[PaperRecord], sources: list[str]
    ) -> None:
        if not matched:
            outcome.not_found_count += 1
            outcome.items.append(
                AddPaperItem(ref=ref_label, kind=kind, status="not_found", sources_used="none")
            )
            return

        res = dedup.ingest(matched[0])
        for extra in matched[1:]:
            res2 = dedup.ingest(extra)
            if res.action == "unchanged" and res2.action == "updated":
                res = res2

        stored = repo.get_paper(res.paper_id) or matched[0]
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
                ref=ref_label,
                kind=kind,
                status=status,
                paper_id=stored.id,
                citekey=stored.citekey,
                doi=stored.get_identifier("doi"),
                arxiv_id=stored.get_identifier("arxiv_id"),
                pmid=stored.get_identifier("pmid"),
                pmcid=stored.get_identifier("pmcid"),
                has_abstract=bool(stored.abstract and stored.abstract.strip()),
                sources_used="+".join(sources),
                title=stored.title,
            )
        )

    try:
        for raw, kind, val in classified:
            _, _, matched, sources = resolve_ref_across_sources(
                raw,
                openalex=openalex,
                pubmed=pubmed,
                arxiv=arxiv,
                s2=s2,
                pm_by_doi=pm_by_doi,
                pm_by_pmid=pm_by_pmid,
                arxiv_by_id=arxiv_by_id,
            )
            _ingest_resolved(val or raw, kind, matched, sources)

        for title_q in cleaned_titles:
            rec, sources = resolve_title_across_sources(
                title_q,
                openalex=openalex,
                s2=s2,
                arxiv=arxiv,
                mailto=openalex.mailto,
            )
            _ingest_resolved(title_q, "title", [rec] if rec else [], sources)

        run.status = "succeeded"
    except Exception as exc:
        run.status = "failed"
        run.errors.append(f"Add pipeline failed: {exc}")

    run.metrics = {
        "requested": len(classified) + len(cleaned_titles),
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
