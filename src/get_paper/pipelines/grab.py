"""Zero-workspace one-shot paper retrieval & legal OA PDF downloader (`get-paper grab`).

Resolves papers by DOI, arXiv ID, PMID, PMCID, OpenAlex ID, title, reference file, or live query
(arXiv / OpenAlex / PubMed / Semantic Scholar), downloads verified `%PDF-` files via the legal OA
cascade (arXiv -> Unpaywall -> PMC OA -> Semantic Scholar -> bioRxiv -> OpenAlex OA) plus optional
arXiv LaTeX source archives, and writes `meta.json` + `references.bib` — strictly ZERO PDF parsing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from get_paper.connectors.arxiv import ArxivConnector, extract_arxiv_id_from_paper
from get_paper.connectors.oa_cascade import (
    UnpaywallResolver,
    download_arxiv_latex_source,
    download_oa_pdf_cascade,
    nature_oa_pdf_url_for_doi,
)
from get_paper.connectors.openalex import OpenAlexConnector
from get_paper.connectors.pubmed import PubMedConnector
from get_paper.connectors.semantic_scholar import SemanticScholarConnector
from get_paper.connectors.supplements import (
    download_public_supplements,
    plan_supplement_channels,
)
from get_paper.db.repository import generate_base_citekey
from get_paper.exporters.bibtex import export_bibtex
from get_paper.models import Identifier, PaperRecord, utc_now_iso
from get_paper.pipelines.add import (
    merge_paper_records,
    resolve_ref_across_sources,
    resolve_title_across_sources,
)
from get_paper.redact import atomic_write_json, redact_url

_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_CNKI_URL_RE = re.compile(r"(?:^|\.)cnki\.(?:net|com\.cn)(?:[/:?#]|$)", re.IGNORECASE)


def looks_chinese_or_cnki(text: str) -> bool:
    """Return True when input contains CJK characters or points to a CNKI URL."""
    s = (text or "").strip()
    return bool(s and (_CJK_RE.search(s) or _CNKI_URL_RE.search(s)))


def _allocate_unique_citekey(paper: PaperRecord, used: set[str]) -> str:
    base = paper.citekey or generate_base_citekey(paper)
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("_") or "paper"
    cand = base
    idx = 0
    while cand in used:
        suffix = chr(ord("a") + (idx % 26))
        extra = "" if idx < 26 else str(idx // 26)
        cand = f"{base}{suffix}{extra}"
        idx += 1
    used.add(cand)
    return cand


def _paper_dedup_key(paper: PaperRecord) -> str:
    for id_type in ("doi", "arxiv_id", "pmid", "openalex_id", "s2_id"):
        val = paper.get_identifier(id_type)
        if val:
            return f"{id_type}:{val}"
    return paper.id


@dataclass
class GrabPaperItem:
    ref: str
    status: str  # downloaded | cached | metadata_only | blocked | not_found | dry_run
    citekey: str | None = None
    title: str = ""
    year: int | None = None
    doi: str | None = None
    arxiv_id: str | None = None
    pmid: str | None = None
    pmcid: str | None = None
    oa_source: str = "none"
    pdf_url: str | None = None
    pdf_path: str | None = None
    pdf_sha256: str | None = None
    pdf_bytes: int = 0
    latex_path: str | None = None
    si_status: str = "skipped"
    supplements: list[dict[str, Any]] = field(default_factory=list)
    external_links: list[str] = field(default_factory=list)
    sources_used: str = ""
    note: str = ""


@dataclass
class GrabOutcome:
    out_dir: Path
    items: list[GrabPaperItem] = field(default_factory=list)
    papers: list[PaperRecord] = field(default_factory=list)
    downloaded_count: int = 0
    cached_count: int = 0
    metadata_only_count: int = 0
    blocked_count: int = 0
    not_found_count: int = 0
    latex_count: int = 0
    si_files_count: int = 0
    meta_json_path: Path | None = None
    bibtex_path: Path | None = None
    warnings: list[str] = field(default_factory=list)


def run_grab_pipeline(
    *,
    out_dir: Path,
    refs: list[str] | None = None,
    titles: list[str] | None = None,
    query: str | None = None,
    search_source: str = "arxiv",
    categories: list[str] | None = None,
    author: str | None = None,
    since: int | None = None,
    until: int | None = None,
    since_days: int | None = None,
    sort: str = "submitted",
    limit: int = 10,
    download_pdf: bool = True,
    include_latex: bool = False,
    include_si: bool = False,
    force: bool = False,
    dry_run: bool = False,
    openalex: OpenAlexConnector | None = None,
    pubmed: PubMedConnector | None = None,
    arxiv: ArxivConnector | None = None,
    s2: SemanticScholarConnector | None = None,
    unpaywall: UnpaywallResolver | None = None,
    http_client: httpx.Client | None = None,
) -> GrabOutcome:
    """Resolve papers and download verified legal OA PDFs + `meta.json` + `references.bib`."""
    resolved_out = out_dir.expanduser().resolve()
    outcome = GrabOutcome(out_dir=resolved_out)

    resolved_pairs: list[tuple[str, PaperRecord, list[str]]] = []
    seen_keys: set[str] = set()

    def _add_candidate(ref_label: str, paper: PaperRecord, sources: list[str]) -> None:
        key = _paper_dedup_key(paper)
        if key in seen_keys:
            return
        seen_keys.add(key)
        resolved_pairs.append((ref_label, paper, sources))

    # 1. Explicit identifiers
    for raw in refs or []:
        if not raw or not raw.strip():
            continue
        if _CNKI_URL_RE.search(raw.strip()):
            outcome.not_found_count += 1
            msg = (
                "CNKI URL detected: retrieve Chinese literature via your institutional CNKI portal "
                "and ingest downloaded PDFs with `get-paper fetch --source local_pdf`."
            )
            outcome.warnings.append(f"{raw.strip()}: {msg}")
            outcome.items.append(GrabPaperItem(ref=raw.strip(), status="not_found", note=msg))
            continue
        _, val, matched, sources = resolve_ref_across_sources(
            raw,
            openalex=openalex,
            pubmed=pubmed,
            arxiv=arxiv,
            s2=s2,
        )
        if not matched:
            outcome.not_found_count += 1
            note_nf = "Could not resolve identifier across configured metadata sources."
            if looks_chinese_or_cnki(raw):
                note_nf += " Chinese literature detected — use your institutional CNKI portal."
            outcome.items.append(
                GrabPaperItem(
                    ref=val or raw.strip(),
                    status="not_found",
                    note=note_nf,
                )
            )
            continue
        merged = matched[0]
        for extra in matched[1:]:
            merged = merge_paper_records(merged, extra)
        _add_candidate(val or raw.strip(), merged, sources)

    # 2. Title lookups
    for t in titles or []:
        if not t or not t.strip():
            continue
        paper, sources = resolve_title_across_sources(
            t,
            openalex=openalex,
            s2=s2,
            arxiv=arxiv,
            mailto=openalex.mailto if openalex else None,
        )
        if paper is None:
            outcome.not_found_count += 1
            note_t = "No high-confidence title match found (>= 0.85 similarity)."
            if looks_chinese_or_cnki(t):
                note_t = (
                    "Chinese title not matched in international metadata APIs (OpenAlex/S2/arXiv). "
                    "Retrieve via your institutional CNKI portal and ingest with `get-paper fetch --source local_pdf`."
                )
                outcome.warnings.append(f"{t.strip()}: {note_t}")
            outcome.items.append(
                GrabPaperItem(
                    ref=t.strip(),
                    status="not_found",
                    note=note_t,
                )
            )
            continue
        _add_candidate(t.strip(), paper, sources)

    # 3. Search query mode
    if query and query.strip() or (search_source == "arxiv" and (categories or author)):
        src = search_source.lower().strip()
        q_str = (query or "").strip()
        if src == "arxiv" and arxiv is not None:
            batch = arxiv.search(
                q_str,
                categories=categories,
                author=author,
                since=since,
                until=until,
                since_days=since_days,
                sort=sort,
                per_page=limit,
            )
            for raw_rec in batch.records[:limit]:
                p = arxiv.normalize(raw_rec)
                _add_candidate(p.get_identifier("arxiv_id") or p.title, p, ["arxiv"])
        elif src == "openalex" and openalex is not None:
            batch = openalex.search(
                q_str,
                since=since,
                until=until,
                per_page=limit,
            )
            for raw_rec in batch.records[:limit]:
                p = openalex.normalize(raw_rec)
                _add_candidate(p.get_identifier("doi") or p.id, p, ["openalex"])
        elif src == "pubmed" and pubmed is not None:
            batch = pubmed.search(
                q_str,
                since=since,
                until=until,
                per_page=limit,
                fetch_details=True,
            )
            for raw_rec in batch.records[:limit]:
                p = pubmed.normalize(raw_rec)
                _add_candidate(p.get_identifier("pmid") or p.id, p, ["pubmed"])
        elif src in ("s2", "semantic_scholar") and s2 is not None:
            batch = s2.search(
                q_str,
                since=since,
                until=until,
                per_page=limit,
            )
            for raw_rec in batch.records[:limit]:
                p = s2.normalize(raw_rec)
                _add_candidate(p.get_identifier("doi") or p.id, p, ["semantic_scholar"])

    # Assign deterministic, unique citekeys and download OA PDFs (ZERO PDF parsing!)
    used_citekeys: set[str] = set()
    meta_entries: list[dict[str, Any]] = []

    for ref_label, paper, sources in resolved_pairs:
        ck = _allocate_unique_citekey(paper, used_citekeys)
        paper_ck = paper.model_copy(update={"citekey": ck})
        outcome.papers.append(paper_ck)

        doi = paper_ck.get_identifier("doi")
        arxiv_id = extract_arxiv_id_from_paper(paper_ck)
        pmid = paper_ck.get_identifier("pmid")
        pmcid = paper_ck.get_identifier("pmcid")

        if dry_run:
            planned_sources: list[str] = []
            if arxiv_id:
                planned_sources.append("arxiv")
            if doi and unpaywall is not None:
                planned_sources.append("unpaywall")
            if pmcid:
                planned_sources.append("pmc_oa")
            if s2 is not None:
                planned_sources.append("semantic_scholar")
            if nature_oa_pdf_url_for_doi(doi):
                planned_sources.append("nature_oa")
            if paper_ck.oa_url:
                planned_sources.append("openalex_oa")
            si_channels = plan_supplement_channels(paper_ck) if include_si else []
            si_note = f" SI channels: [{', '.join(si_channels) or 'none'}]." if include_si else ""
            outcome.items.append(
                GrabPaperItem(
                    ref=ref_label,
                    status="dry_run",
                    citekey=ck,
                    title=paper_ck.title,
                    year=paper_ck.publication_year,
                    doi=doi,
                    arxiv_id=arxiv_id,
                    pmid=pmid,
                    pmcid=pmcid,
                    oa_source=",".join(planned_sources) or "none",
                    pdf_path=str(resolved_out / f"{ck}.pdf") if download_pdf else None,
                    si_status="dry_run" if include_si else "skipped",
                    sources_used="+".join(sources),
                    note=(
                        f"Dry-run: would try OA cascade [{', '.join(planned_sources) or 'none'}]."
                        f"{si_note}"
                    ),
                )
            )
            continue

        pdf_path_str: str | None = None
        pdf_sha256: str | None = None
        pdf_size = 0
        pdf_url: str | None = None
        oa_source = "none"
        latex_path_str: str | None = None
        item_status = "metadata_only"
        note = "Metadata & BibTeX exported (--no-pdf)."

        if download_pdf:
            dest_pdf = resolved_out / f"{ck}.pdf"
            dl = download_oa_pdf_cascade(
                paper_ck,
                dest_pdf_path=dest_pdf,
                unpaywall=unpaywall,
                s2=s2,
                http_client=http_client,
                force=force,
            )
            # Attach any newly discovered IDs/abstracts back onto paper_ck for meta.json/BibTeX
            if dl.abstract_backfill and not paper_ck.abstract:
                paper_ck = paper_ck.model_copy(
                    update={"abstract": dl.abstract_backfill, "abstract_source": "oa_cascade"}
                )
                outcome.papers[-1] = paper_ck
            if dl.discovered_identifiers:
                existing_id_pairs = {(i.id_type, i.id_value) for i in paper_ck.identifiers}
                new_ids = list(paper_ck.identifiers)
                for id_type, id_val in dl.discovered_identifiers.items():
                    if (id_type, id_val) not in existing_id_pairs:
                        new_ids.append(
                            Identifier(
                                id_type=id_type, id_value=id_val, source=dl.source or "oa_cascade"
                            )
                        )
                paper_ck = paper_ck.model_copy(update={"identifiers": new_ids})
                outcome.papers[-1] = paper_ck
                arxiv_id = extract_arxiv_id_from_paper(paper_ck)
                pmcid = paper_ck.get_identifier("pmcid")
                pmid = paper_ck.get_identifier("pmid")

            oa_source = dl.source
            pdf_url = dl.url
            note = dl.note
            if dl.status == "downloaded":
                outcome.downloaded_count += 1
                item_status = "downloaded"
                pdf_path_str = str(dl.pdf_path) if dl.pdf_path else None
                pdf_sha256 = dl.sha256
                pdf_size = dl.size_bytes
            elif dl.status == "cached":
                outcome.cached_count += 1
                item_status = "cached"
                pdf_path_str = str(dl.pdf_path) if dl.pdf_path else None
                pdf_sha256 = dl.sha256
                pdf_size = dl.size_bytes
            elif dl.status == "blocked":
                outcome.blocked_count += 1
                item_status = "blocked"
            else:
                outcome.metadata_only_count += 1
                item_status = "metadata_only"
        else:
            outcome.metadata_only_count += 1

        if include_latex and arxiv_id:
            latex_dest = resolved_out / f"{ck}_src.tar.gz"
            ok_tex, saved_tex, tex_note = download_arxiv_latex_source(
                arxiv_id, latex_dest, client=http_client, force=force
            )
            if ok_tex and saved_tex is not None:
                outcome.latex_count += 1
                latex_path_str = str(saved_tex)
            else:
                outcome.warnings.append(f"{ck}: {tex_note}")

        si_status = "skipped"
        si_entries: list[dict[str, Any]] = []
        external_links: list[str] = []
        if include_si:
            si_dir = resolved_out / "suppl" / ck
            si_out = download_public_supplements(
                paper_ck,
                dest_dir=si_dir,
                client=http_client,
                force=force,
            )
            si_status = si_out.status
            si_entries = [sf.to_manifest_dict(base_dir=resolved_out) for sf in si_out.files]
            external_links = list(si_out.external_links)
            if si_out.files:
                outcome.si_files_count += len(si_out.files)
            for w in si_out.warnings:
                outcome.warnings.append(f"{ck} [SI]: {w}")

        outcome.items.append(
            GrabPaperItem(
                ref=ref_label,
                status=item_status,
                citekey=ck,
                title=paper_ck.title,
                year=paper_ck.publication_year,
                doi=doi,
                arxiv_id=arxiv_id,
                pmid=pmid,
                pmcid=pmcid,
                oa_source=oa_source,
                pdf_url=redact_url(pdf_url) if pdf_url else None,
                pdf_path=pdf_path_str,
                pdf_sha256=pdf_sha256,
                pdf_bytes=pdf_size,
                latex_path=latex_path_str,
                si_status=si_status,
                supplements=si_entries,
                external_links=external_links,
                sources_used="+".join(sources),
                note=note,
            )
        )

        meta_entries.append(
            {
                "citekey": ck,
                "title": paper_ck.title,
                "authors": [
                    a.display_name for a in sorted(paper_ck.authors, key=lambda x: x.author_order)
                ],
                "year": paper_ck.publication_year,
                "venue": paper_ck.source_title,
                "document_type": paper_ck.document_type,
                "citation_count": paper_ck.citation_count,
                "abstract": paper_ck.abstract,
                "identifiers": {i.id_type: i.id_value for i in paper_ck.identifiers},
                "is_oa": paper_ck.is_oa,
                "oa_status": paper_ck.oa_status,
                "oa_url": redact_url(paper_ck.oa_url) if paper_ck.oa_url else None,
                "download_status": item_status,
                "oa_source": oa_source,
                "pdf_url": redact_url(pdf_url) if pdf_url else None,
                "pdf_file": Path(pdf_path_str).name if pdf_path_str else None,
                "pdf_sha256": pdf_sha256,
                "pdf_bytes": pdf_size,
                "latex_file": Path(latex_path_str).name if latex_path_str else None,
                "si_status": si_status,
                "supplements": si_entries,
                "external_links": external_links,
                "metadata_sources": sources,
                "note": note,
            }
        )

    if not dry_run and outcome.papers:
        resolved_out.mkdir(parents=True, exist_ok=True)
        meta_path = resolved_out / "meta.json"
        meta_payload = {
            "generated_at": utc_now_iso(),
            "tool": "get-paper grab",
            "count": len(meta_entries),
            "papers": meta_entries,
        }
        atomic_write_json(meta_path, meta_payload, redact=True)
        outcome.meta_json_path = meta_path
        outcome.bibtex_path = export_bibtex(outcome.papers, resolved_out / "references.bib")

    return outcome
