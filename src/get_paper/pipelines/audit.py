"""Project audit reporting and citation-grounding verifier (review verify)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from get_paper.config import LiteratureConfig
from get_paper.db.repository import Repository

CITEKEY_BRACKET_RE = re.compile(r"\[([^\]]*@[^\]]+)\]")
CITEKEY_TOKEN_RE = re.compile(r"@([A-Za-z][A-Za-z0-9_:-]{2,})")
DOI_INLINE_RE = re.compile(
    r"(?:https?://(?:dx\.)?doi\.org/|doi:)\s*(10\.\d{4,9}/[^\s\])>,;\"']+)", re.IGNORECASE
)
OPENALEX_INLINE_RE = re.compile(r"\bopenalex:(W\d+)\b", re.IGNORECASE)
PMID_INLINE_RE = re.compile(r"\bpmid[:\s]+(\d{7,9})\b", re.IGNORECASE)


def build_audit_report(repo: Repository, config: LiteratureConfig) -> dict[str, Any]:
    """Assemble full transparency & uncertainty report across corpus, runs, extractions, and dedup."""
    papers = repo.list_papers(include_stubs=False)
    stubs = repo.count_papers(include_stubs=True) - len(papers)
    missing_abstracts = [p for p in papers if not p.abstract]
    oa_papers = [p for p in papers if p.is_oa]

    decisions = repo.list_decisions()
    tier_counts: dict[str, int] = {}
    for d in decisions:
        tier_counts[d.tier] = tier_counts.get(d.tier, 0) + 1

    extractions = repo.list_latest_extractions()
    reviewed_count = sum(1 for e in extractions if e.reviewed_by_human)
    low_confidence = [
        {
            "paper_id": e.paper_id,
            "extraction_id": e.id,
            "confidence": e.confidence,
            "reviewed_by_human": e.reviewed_by_human,
            "model": e.model,
        }
        for e in extractions
        if e.confidence is not None and e.confidence < 0.7 and not e.reviewed_by_human
    ]

    pending_dedup = repo.list_dedup_candidates(status="needs_review")
    fulltexts = repo.list_fulltexts()
    ft_by_status: dict[str, int] = {}
    ft_by_source: dict[str, int] = {}
    ft_by_access: dict[str, int] = {}
    with_pdf_count = 0
    project_root = repo.db_path.parent.parent if repo.db_path.parent.name == "data" else None
    papers_by_id = {p.id: p for p in papers}
    for ft in fulltexts:
        ft_by_status[ft.status] = ft_by_status.get(ft.status, 0) + 1
        if ft.status == "fetched":
            ft_by_source[ft.source] = ft_by_source.get(ft.source, 0) + 1
            ft_by_access[ft.access_type] = ft_by_access.get(ft.access_type, 0) + 1
            has_pdf = bool(ft.pdf_path)
            if not has_pdf and project_root is not None:
                p_rec = papers_by_id.get(ft.paper_id)
                if (
                    p_rec
                    and p_rec.citekey
                    and (project_root / "pdfs" / f"{p_rec.citekey}.pdf").is_file()
                ):
                    has_pdf = True
            if has_pdf:
                with_pdf_count += 1
    edges = repo.list_citation_edges()
    runs = repo.list_runs(limit=10)
    api_usage = repo.api_usage_summary()

    fetched_total = ft_by_status.get("fetched", 0)
    return {
        "project": config.project,
        "config_hash": config.config_hash(),
        "policy_profile": config.policy_profile.model_dump(mode="json"),
        "corpus": {
            "total_papers": len(papers),
            "stub_papers": stubs,
            "open_access_papers": len(oa_papers),
            "missing_abstract_papers": len(missing_abstracts),
            "citation_edges": len(edges),
        },
        "reading_queue": tier_counts,
        "full_text": {
            "total_attempted": len(fulltexts),
            "fetched": fetched_total,
            "with_pdf": with_pdf_count,
            "text_only_without_pdf": max(0, fetched_total - with_pdf_count),
            "entitlement_denied": ft_by_status.get("entitlement_denied", 0),
            "policy_restricted": ft_by_status.get("policy_restricted", 0),
            "not_found": ft_by_status.get("not_found", 0),
            "failed": ft_by_status.get("failed", 0),
            "by_source": ft_by_source,
            "by_access_type": ft_by_access,
        },
        "extractions": {
            "total_extracted_papers": len(extractions),
            "human_reviewed": reviewed_count,
            "pending_human_review": len(extractions) - reviewed_count,
            "low_confidence_unreviewed": low_confidence,
        },
        "deduplication": {
            "pending_review_count": len(pending_dedup),
            "candidates": [c.model_dump(mode="json") for c in pending_dedup[:20]],
        },
        "api_usage": api_usage,
        "recent_runs": [
            {
                "id": r.id,
                "run_type": r.run_type,
                "status": r.status,
                "started_at": r.started_at,
                "metrics": r.metrics,
                "warnings_count": len(r.warnings),
                "errors_count": len(r.errors),
            }
            for r in runs
        ],
    }


@dataclass
class CitationCheckItem:
    reference: str
    kind: str  # citekey | doi | openalex_id
    status: (
        str  # verified_human_reviewed | verified_machine_only | verified_unextracted | unresolved
    )
    paper_id: str | None = None
    citekey: str | None = None
    title: str | None = None


@dataclass
class ReviewVerifyOutcome:
    markdown_path: str
    passed: bool
    total_references: int
    verified_human_reviewed: int
    verified_machine_only: int
    verified_unextracted: int
    unresolved: list[str] = field(default_factory=list)
    items: list[CitationCheckItem] = field(default_factory=list)


def verify_review_markdown(repo: Repository, markdown_path: Path) -> ReviewVerifyOutcome:
    """Verify every citation in a Markdown draft resolves to a real paper in papers.sqlite."""
    if not markdown_path.exists():
        raise FileNotFoundError(f"Markdown file not found: {markdown_path}")

    text = markdown_path.read_text(encoding="utf-8")
    extracted_refs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    # 1. Bracketed Pandoc citekeys like [@smith2024llm; @jones2023agent]
    for match in CITEKEY_BRACKET_RE.finditer(text):
        for key in CITEKEY_TOKEN_RE.findall(match.group(1)):
            pair = ("citekey", key)
            if pair not in seen:
                seen.add(pair)
                extracted_refs.append(pair)

    # 2. Inline DOIs
    for match in DOI_INLINE_RE.finditer(text):
        doi = match.group(1).rstrip(".,;:)").lower()
        pair = ("doi", doi)
        if pair not in seen:
            seen.add(pair)
            extracted_refs.append(pair)

    # 3. Explicit openalex:W... references
    for match in OPENALEX_INLINE_RE.finditer(text):
        wid = match.group(1)
        pair = ("openalex_id", wid)
        if pair not in seen:
            seen.add(pair)
            extracted_refs.append(pair)

    # 4. Explicit PMID: 12345678 / pmid:12345678 references
    for match in PMID_INLINE_RE.finditer(text):
        pmid = match.group(1)
        pair = ("pmid", pmid)
        if pair not in seen:
            seen.add(pair)
            extracted_refs.append(pair)

    items: list[CitationCheckItem] = []
    unresolved: list[str] = []
    human_ok = 0
    machine_only = 0
    unextracted = 0

    for kind, ref in extracted_refs:
        paper = repo.resolve_paper_ref(ref)
        if paper is None:
            unresolved.append(f"{kind}:{ref}")
            items.append(CitationCheckItem(reference=ref, kind=kind, status="unresolved"))
            continue

        ext = repo.get_latest_extraction(paper.id)
        if ext is None:
            status = "verified_unextracted"
            unextracted += 1
        elif ext.reviewed_by_human:
            status = "verified_human_reviewed"
            human_ok += 1
        else:
            status = "verified_machine_only"
            machine_only += 1

        items.append(
            CitationCheckItem(
                reference=ref,
                kind=kind,
                status=status,
                paper_id=paper.id,
                citekey=paper.citekey,
                title=paper.title,
            )
        )

    return ReviewVerifyOutcome(
        markdown_path=str(markdown_path),
        passed=(len(unresolved) == 0),
        total_references=len(extracted_refs),
        verified_human_reviewed=human_ok,
        verified_machine_only=machine_only,
        verified_unextracted=unextracted,
        unresolved=unresolved,
        items=items,
    )
