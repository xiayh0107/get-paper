"""Compliant multi-channel full-text fetch pipeline (Local PDF · arXiv · PMC · TDM · Unpaywall · S2 · bioRxiv · OA)."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from get_paper.config import LiteratureConfig
from get_paper.connectors.arxiv import extract_arxiv_id_from_paper, fetch_arxiv_full_text
from get_paper.connectors.elsevier import ElsevierConnector, FullTextFetchResult
from get_paper.connectors.fulltext import (
    EuropePMCConnector,
    LocalPDFIndex,
    NCBIPMCConnector,
    fetch_openalex_oa_url,
    resolve_local_pdf,
)
from get_paper.connectors.oa_cascade import (
    BIORXIV_DOI_PREFIXES,
    UnpaywallResolver,
    fetch_oa_pdf_channel_full_text,
    resolve_biorxiv_oa_pdf,
)
from get_paper.connectors.openalex import normalize_doi
from get_paper.connectors.semantic_scholar import SemanticScholarConnector
from get_paper.connectors.springer import SpringerNatureConnector
from get_paper.connectors.supplements import download_public_supplements, plan_supplement_channels
from get_paper.connectors.wiley import WileyTDMConnector
from get_paper.db.repository import Repository
from get_paper.models import FullTextRecord, PaperRecord, RunRecord, utc_now_iso
from get_paper.scheduler.rate_limiter import QuotaExceededError

VALID_FETCH_SOURCES = (
    "auto",
    "arxiv",
    "ncbi_pmc",
    "elsevier",
    "wiley",
    "springer",
    "europe_pmc",
    "unpaywall",
    "s2",
    "biorxiv",
    "oa",
    "local_pdf",
)


def _safe_filename(paper: PaperRecord) -> str:
    base = paper.citekey or paper.id
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("_")
    digest = hashlib.sha256(paper.id.encode("utf-8")).hexdigest()[:8]
    return f"{slug[:48]}_{digest}.txt"


def _write_entitlement_gaps_md(
    project_dir: Path,
    config: LiteratureConfig,
    gaps: list[tuple[PaperRecord, FullTextRecord]],
) -> Path | None:
    out_path = project_dir / "outputs" / "entitlement_gaps.md"
    if not gaps:
        return None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# Full-Text Entitlement & Access Gaps — {config.project}",
        "",
        "Papers below could not be retrieved automatically via configured compliant APIs.",
        "If your institution subscribes to the publisher, download the PDF via your campus network /",
        "VPN / library proxy (or Zotero) and save it into `pdfs/<expected-filename>`, then re-run:",
        "",
        "```bash",
        "get-paper fetch --source local_pdf --tier all",
        "```",
        "",
        "| Citekey | Year | Status | DOI / Link | Expected Local PDF | Note |",
        "| :--- | :---: | :--- | :--- | :--- | :--- |",
    ]
    for paper, ft in gaps:
        ck = paper.citekey or paper.id
        doi = paper.get_identifier("doi")
        link = f"[{doi}](https://doi.org/{doi})" if doi else (paper.oa_url or paper.id)
        expected_pdf = f"`pdfs/{ck}.pdf`"
        note = ft.entitlement_note.replace("|", "\\|")
        lines.append(
            f"| `{ck}` | {paper.publication_year or '-'} | `{ft.status}` | {link} | {expected_pdf} | {note} |"
        )
    lines.append("")
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


@dataclass
class FetchPaperItem:
    paper_id: str
    citekey: str | None
    doi: str | None
    title: str
    status: str
    source: str
    access_type: str
    char_count: int
    local_path: str | None
    pdf_path: str | None = None
    abstract_backfilled: bool = False
    entitlement_note: str = ""
    supplements: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class FetchOutcome:
    run: RunRecord
    items: list[FetchPaperItem] = field(default_factory=list)
    fetched_count: int = 0
    skipped_cached_count: int = 0
    entitlement_denied_count: int = 0
    policy_restricted_count: int = 0
    not_found_count: int = 0
    failed_count: int = 0
    challenge_queued_count: int = 0
    abstracts_backfilled: int = 0
    supplements_count: int = 0
    quota_exceeded: bool = False
    entitlement_gaps_path: Path | None = None
    run_artifact_path: Path | None = None


def _select_target_papers(
    repo: Repository,
    *,
    tier: str,
    paper_refs: list[str] | None,
    limit: int,
) -> tuple[list[PaperRecord], list[str]]:
    missing_refs: list[str] = []
    if paper_refs:
        selected: list[PaperRecord] = []
        seen: set[str] = set()
        for ref in paper_refs:
            p = repo.resolve_paper_ref(ref)
            if p is None:
                missing_refs.append(ref)
            elif p.id not in seen:
                seen.add(p.id)
                selected.append(p)
        return selected[:limit], missing_refs

    decisions = repo.list_decisions(tier=None if tier == "all" else tier)
    selected = []
    if decisions:
        for dec in decisions:
            p = repo.get_paper(dec.paper_id)
            if p and not p.is_stub:
                selected.append(p)
            if len(selected) >= limit:
                break
        return selected, missing_refs

    # Fallback if queue hasn't been run yet
    return repo.list_papers(include_stubs=False)[:limit], missing_refs


def run_fetch_pipeline(
    *,
    project_dir: Path,
    config: LiteratureConfig,
    repo: Repository,
    elsevier: ElsevierConnector | None = None,
    wiley: WileyTDMConnector | None = None,
    springer: SpringerNatureConnector | None = None,
    ncbi_pmc: NCBIPMCConnector | None = None,
    europe_pmc: EuropePMCConnector | None = None,
    unpaywall: UnpaywallResolver | None = None,
    s2: SemanticScholarConnector | None = None,
    oa_client: Any = None,
    tier: str = "must_read",
    paper_refs: list[str] | None = None,
    explicit_pdf: Path | None = None,
    pdfs_dir: Path | None = None,
    extra_pdf_dirs: list[Path] | None = None,
    recursive_pdfs: bool = False,
    source: str = "auto",
    limit: int = 20,
    force: bool = False,
    prefer_pdf: bool = False,
    include_si: bool = False,
    dry_run: bool = False,
) -> FetchOutcome:
    """Resolve compliant full text for queued or named papers with policy & quota auditing."""
    if source not in VALID_FETCH_SOURCES:
        raise ValueError(
            f"Unsupported fetch source '{source}'. Choose from: {', '.join(VALID_FETCH_SOURCES)}"
        )

    resolved_pdfs_dir = pdfs_dir or (project_dir / "pdfs")
    pdf_search_dirs = [resolved_pdfs_dir]
    if extra_pdf_dirs:
        for d in extra_pdf_dirs:
            if d not in pdf_search_dirs:
                pdf_search_dirs.append(d)
    pdf_index = LocalPDFIndex(pdf_search_dirs, recursive=recursive_pdfs)
    fulltext_dir = project_dir / "data" / "fulltext"
    policy = config.policy_profile

    run = repo.start_run(
        project_id=config.project,
        run_type="fetch",
        source=source,
        query=f"tier={tier}" if not paper_refs else f"papers={','.join(paper_refs[:5])}",
        config_hash=config.config_hash(),
    )

    # Wire run_id & usage callbacks onto live connectors
    if elsevier is not None:
        elsevier.run_id = run.id
        elsevier.usage_callback = repo.record_api_usage
    if wiley is not None:
        wiley.run_id = run.id
        wiley.usage_callback = repo.record_api_usage
    if springer is not None:
        springer.run_id = run.id
        springer.usage_callback = repo.record_api_usage
    if ncbi_pmc is not None:
        ncbi_pmc.run_id = run.id
        ncbi_pmc.usage_callback = repo.record_api_usage
    if europe_pmc is not None:
        europe_pmc.run_id = run.id
        europe_pmc.usage_callback = repo.record_api_usage
    if unpaywall is not None:
        unpaywall.run_id = run.id
        unpaywall.usage_callback = repo.record_api_usage
    if s2 is not None:
        s2.run_id = run.id
        s2.usage_callback = repo.record_api_usage

    outcome = FetchOutcome(run=run)
    papers, missing_refs = _select_target_papers(
        repo, tier=tier, paper_refs=paper_refs, limit=limit
    )
    for ref in missing_refs:
        run.warnings.append(f"Paper reference not found in SQLite: {ref}")

    # Policy hard-stop if automated mining is completely disabled
    if policy.allow_full_text_mining == "disabled":
        msg = (
            "Full-text mining is disabled by literature.yml "
            "(policy_profile.allow_full_text_mining: disabled)."
        )
        run.warnings.append(msg)
        for p in papers:
            outcome.policy_restricted_count += 1
            outcome.items.append(
                FetchPaperItem(
                    paper_id=p.id,
                    citekey=p.citekey,
                    doi=p.get_identifier("doi"),
                    title=p.title,
                    status="policy_restricted",
                    source="none",
                    access_type="none",
                    char_count=0,
                    local_path=None,
                    abstract_backfilled=False,
                    entitlement_note=msg,
                )
            )
        run.status = "succeeded"
        run.metrics = {
            "requested": len(papers),
            "fetched": 0,
            "policy_restricted": outcome.policy_restricted_count,
            "dry_run": dry_run,
        }
        if not dry_run:
            outcome.run_artifact_path = repo.finish_run(run, project_dir)
        return outcome

    # Policy advisory if user configured institutional publisher keys but kept `oa_only`
    if policy.allow_full_text_mining == "oa_only" and (
        (elsevier is not None and source in ("auto", "elsevier"))
        or (wiley is not None and source in ("auto", "wiley"))
        or (springer is not None and springer.tdm_credential and source in ("auto", "springer"))
    ):
        run.warnings.append(
            "policy_profile.allow_full_text_mining is 'oa_only': institutional non-OA publisher "
            "retrieval (Elsevier/Wiley/Springer TDM) is restricted. Set allow_full_text_mining: "
            "entitlement_required in literature.yml to enable subscribed non-OA full-text retrieval."
        )

    gap_pairs: list[tuple[PaperRecord, FullTextRecord]] = []

    try:
        for paper in papers:
            existing_ft = repo.get_fulltext(paper.id)
            if (
                not force
                and existing_ft is not None
                and existing_ft.status == "fetched"
                and existing_ft.local_path
                and (project_dir / existing_ft.local_path).is_file()
                and (not prefer_pdf or bool(existing_ft.pdf_path))
            ):
                si_entries: list[dict[str, Any]] = []
                if include_si and not dry_run:
                    ck_si = paper.citekey or paper.id
                    si_out = download_public_supplements(
                        paper,
                        dest_dir=project_dir / "pdfs" / "suppl" / ck_si,
                        client=oa_client,
                        force=force,
                    )
                    si_entries = [sf.to_manifest_dict(base_dir=project_dir) for sf in si_out.files]
                    if si_out.files:
                        outcome.supplements_count += len(si_out.files)
                outcome.skipped_cached_count += 1
                outcome.items.append(
                    FetchPaperItem(
                        paper_id=paper.id,
                        citekey=paper.citekey,
                        doi=paper.get_identifier("doi"),
                        title=paper.title,
                        status="fetched",
                        source=existing_ft.source,
                        access_type=existing_ft.access_type,
                        char_count=existing_ft.char_count,
                        local_path=existing_ft.local_path,
                        pdf_path=existing_ft.pdf_path,
                        abstract_backfilled=False,
                        entitlement_note=f"Already fetched ({existing_ft.source}); pass --force to re-fetch.",
                        supplements=si_entries,
                    )
                )
                continue

            if dry_run:
                planned_channels: list[str] = []
                if source in ("auto", "local_pdf"):
                    planned_channels.append("local_pdf")
                if source in ("auto", "arxiv") and extract_arxiv_id_from_paper(paper):
                    planned_channels.append("arxiv")
                if source in ("auto", "ncbi_pmc") and ncbi_pmc is not None:
                    planned_channels.append("ncbi_pmc")
                if source in ("auto", "europe_pmc") and europe_pmc is not None:
                    planned_channels.append("europe_pmc")
                if (
                    source in ("auto", "elsevier")
                    and elsevier is not None
                    and (policy.allow_full_text_mining == "entitlement_required" or paper.is_oa)
                ):
                    planned_channels.append("elsevier_sciencedirect")
                if (
                    source in ("auto", "wiley")
                    and wiley is not None
                    and (
                        source == "wiley"
                        or WileyTDMConnector.is_wiley_doi(paper.get_identifier("doi"))
                    )
                    and (policy.allow_full_text_mining == "entitlement_required" or paper.is_oa)
                ):
                    planned_channels.append("wiley_tdm")
                if (
                    source in ("auto", "springer")
                    and springer is not None
                    and (
                        source == "springer"
                        or SpringerNatureConnector.is_springer_doi(paper.get_identifier("doi"))
                    )
                    and (
                        (
                            springer.tdm_credential
                            and policy.allow_full_text_mining == "entitlement_required"
                        )
                        or paper.is_oa
                    )
                ):
                    planned_channels.append("springer_nature")
                if (
                    source in ("auto", "unpaywall")
                    and unpaywall is not None
                    and paper.get_identifier("doi")
                ):
                    planned_channels.append("unpaywall")
                if source in ("auto", "s2") and s2 is not None:
                    planned_channels.append("semantic_scholar")
                if (
                    source in ("auto", "biorxiv")
                    and paper.get_identifier("doi")
                    and any(
                        (normalize_doi(paper.get_identifier("doi")) or "").startswith(p)
                        for p in BIORXIV_DOI_PREFIXES
                    )
                ):
                    planned_channels.append("biorxiv")
                if source in ("auto", "oa") and paper.is_oa and paper.oa_url:
                    planned_channels.append("openalex_oa")
                si_note = ""
                if include_si:
                    si_ch = plan_supplement_channels(paper)
                    si_note = f"; SI channels: {', '.join(si_ch) or 'none'}"
                outcome.items.append(
                    FetchPaperItem(
                        paper_id=paper.id,
                        citekey=paper.citekey,
                        doi=paper.get_identifier("doi"),
                        title=paper.title,
                        status="dry_run",
                        source=",".join(planned_channels) or "none",
                        access_type="none",
                        char_count=0,
                        local_path=None,
                        abstract_backfilled=False,
                        entitlement_note=(
                            f"Would attempt channels: {', '.join(planned_channels) or 'none'}{si_note}"
                        ),
                    )
                )
                continue

            # Resolve through compliant channels in deterministic priority order
            result = _resolve_single_paper(
                paper=paper,
                policy_mode=policy.allow_full_text_mining,
                source=source,
                pdfs_dir=resolved_pdfs_dir,
                pdf_index=pdf_index,
                explicit_pdf=explicit_pdf if len(papers) == 1 else None,
                elsevier=elsevier,
                wiley=wiley,
                springer=springer,
                ncbi_pmc=ncbi_pmc,
                europe_pmc=europe_pmc,
                unpaywall=unpaywall,
                s2=s2,
                oa_client=oa_client,
                prefer_pdf=prefer_pdf,
            )

            # Persist any newly discovered identifiers (e.g. pmid / pmcid from NCBI PubMed)
            for id_type, id_val in (result.discovered_identifiers or {}).items():
                repo.add_paper_identifier(paper.id, id_type, id_val, result.source)

            # Backfill missing abstract in SQLite if any source supplied one
            backfilled = False
            if result.abstract_backfill and not paper.abstract:
                backfilled = repo.update_paper_abstract_if_missing(
                    paper.id,
                    result.abstract_backfill,
                    f"{result.source}_backfill",
                )
                if backfilled:
                    outcome.abstracts_backfilled += 1

            local_rel: str | None = None
            pdf_rel: str | None = None
            digest: str | None = None
            char_count = 0

            if result.status == "fetched" and result.text:
                fulltext_dir.mkdir(parents=True, exist_ok=True)
                fname = _safe_filename(paper)
                abs_path = fulltext_dir / fname
                abs_path.write_text(result.text, encoding="utf-8")
                local_rel = str(Path("data") / "fulltext" / fname)
                digest = hashlib.sha256(result.text.encode("utf-8")).hexdigest()
                char_count = len(result.text)
                outcome.fetched_count += 1

                # Always archive downloaded PDF binaries (figures/tables intact!) into gitignored pdfs/
                if result.pdf_bytes and result.pdf_bytes[:5] == b"%PDF-":
                    proj_pdfs = project_dir / "pdfs"
                    proj_pdfs.mkdir(parents=True, exist_ok=True)
                    ck_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", paper.citekey or paper.id).strip("_")
                    dest_pdf = proj_pdfs / f"{ck_slug}.pdf"
                    if not dest_pdf.exists():
                        dest_pdf.write_bytes(result.pdf_bytes)
                    pdf_rel = str(Path("pdfs") / dest_pdf.name)
                elif result.pdf_path:
                    try:
                        rel_candidate = (
                            Path(result.pdf_path).resolve().relative_to(project_dir.resolve())
                        )
                        pdf_rel = str(rel_candidate)
                    except ValueError:
                        pdf_rel = str(result.pdf_path)
            elif result.status == "entitlement_denied":
                outcome.entitlement_denied_count += 1
                # A verification wall (Cloudflare/hCaptcha) is recoverable by the browser
                # path, so park the paper for `gaps resume` instead of dropping it silently.
                if getattr(result, "challenge_kind", "") == "bot_check":
                    repo.enqueue_verification(
                        paper_id=paper.id,
                        citekey=paper.citekey or paper.id,
                        doi=paper.get_identifier("doi"),
                        attempted_url=result.source_url or paper.oa_url,
                        candidate_urls=[result.source_url] if result.source_url else [],
                        reason=result.entitlement_note,
                    )
                    outcome.challenge_queued_count += 1
            elif result.status == "policy_restricted":
                outcome.policy_restricted_count += 1
            elif result.status == "not_found":
                outcome.not_found_count += 1
            else:
                outcome.failed_count += 1

            ft_rec = FullTextRecord(
                paper_id=paper.id,
                status=result.status,  # type: ignore[arg-type]
                source=result.source,
                access_type=result.access_type,
                content_format=result.content_format,
                local_path=local_rel,
                pdf_path=pdf_rel,
                sha256=digest,
                char_count=char_count,
                entitlement_note=result.entitlement_note,
                fetched_at=utc_now_iso(),
            )
            repo.upsert_fulltext(ft_rec)
            if ft_rec.status != "fetched":
                gap_pairs.append((paper, ft_rec))

            si_entries_item: list[dict[str, Any]] = []
            if include_si:
                ck_si = paper.citekey or paper.id
                si_out = download_public_supplements(
                    paper,
                    dest_dir=project_dir / "pdfs" / "suppl" / ck_si,
                    client=oa_client,
                    force=force,
                )
                si_entries_item = [sf.to_manifest_dict(base_dir=project_dir) for sf in si_out.files]
                if si_out.files:
                    outcome.supplements_count += len(si_out.files)
                for w in si_out.warnings:
                    run.warnings.append(f"{ck_si} [SI]: {w}")

            outcome.items.append(
                FetchPaperItem(
                    paper_id=paper.id,
                    citekey=paper.citekey,
                    doi=paper.get_identifier("doi"),
                    title=paper.title,
                    status=ft_rec.status,
                    source=ft_rec.source,
                    access_type=ft_rec.access_type,
                    char_count=ft_rec.char_count,
                    local_path=ft_rec.local_path,
                    pdf_path=ft_rec.pdf_path,
                    abstract_backfilled=backfilled,
                    entitlement_note=ft_rec.entitlement_note,
                    supplements=si_entries_item,
                )
            )

    except QuotaExceededError as exc:
        outcome.quota_exceeded = True
        run.status = "partial"
        run.errors.append(str(exc))
    except Exception as exc:
        run.status = "failed"
        run.errors.append(str(exc))
    else:
        run.status = "succeeded"

    run.metrics = {
        "requested": len(papers),
        "fetched": outcome.fetched_count,
        "skipped_cached": outcome.skipped_cached_count,
        "entitlement_denied": outcome.entitlement_denied_count,
        "policy_restricted": outcome.policy_restricted_count,
        "not_found": outcome.not_found_count,
        "failed": outcome.failed_count,
        "challenge_queued": outcome.challenge_queued_count,
        "abstracts_backfilled": outcome.abstracts_backfilled,
        "supplements_downloaded": outcome.supplements_count,
        "dry_run": dry_run,
    }

    if not dry_run:
        outcome.entitlement_gaps_path = _write_entitlement_gaps_md(project_dir, config, gap_pairs)
        outcome.run_artifact_path = repo.finish_run(run, project_dir)

    return outcome


def _resolve_single_paper(
    *,
    paper: PaperRecord,
    policy_mode: str,
    source: str,
    pdfs_dir: Path,
    pdf_index: LocalPDFIndex | None,
    explicit_pdf: Path | None,
    elsevier: ElsevierConnector | None,
    wiley: WileyTDMConnector | None,
    springer: SpringerNatureConnector | None,
    ncbi_pmc: NCBIPMCConnector | None,
    europe_pmc: EuropePMCConnector | None,
    unpaywall: UnpaywallResolver | None = None,
    s2: SemanticScholarConnector | None = None,
    oa_client: Any = None,
    prefer_pdf: bool = False,
) -> FullTextFetchResult:
    """Attempt compliant retrieval channels in priority order and preserve best diagnostic status."""
    best_abstract: str | None = None
    discovered_ids: dict[str, str] = {}
    attempts: list[FullTextFetchResult] = []
    oa_attempted_early = False

    # 1. Local user PDF (explicit --pdf or filename / first-page DOI+title match in pdfs/Downloads/Zotero)
    if source in ("auto", "local_pdf") or explicit_pdf is not None:
        res_pdf = resolve_local_pdf(
            paper,
            pdfs_dir,
            explicit_pdf=explicit_pdf,
            pdf_index=pdf_index,
        )
        if res_pdf.status == "fetched":
            return res_pdf
        if source == "local_pdf" or explicit_pdf is not None:
            return res_pdf
        attempts.append(res_pdf)

    # 1a. Direct arXiv HTML5 (zero PDF parsing) or arXiv OA PDF (fast, reliable, zero bot walls)
    if source in ("auto", "arxiv"):
        has_arxiv = extract_arxiv_id_from_paper(paper) is not None
        if source == "arxiv" or has_arxiv:
            res_ax = fetch_arxiv_full_text(paper, client=oa_client, prefer_pdf=prefer_pdf)
            if res_ax.discovered_identifiers:
                discovered_ids.update(res_ax.discovered_identifiers)
            if res_ax.status == "fetched":
                return res_ax
            if source == "arxiv":
                return res_ax
            attempts.append(res_ax)

    # 1b. When `--prefer-pdf` is requested, try direct PDF channels (Wiley TDM / OA PDF) before XML-only channels
    wiley_attempted_early = False
    if prefer_pdf and source == "auto":
        doi_early = paper.get_identifier("doi")
        if (
            wiley is not None
            and doi_early
            and WileyTDMConnector.is_wiley_doi(doi_early)
            and (policy_mode == "entitlement_required" or paper.is_oa)
        ):
            wiley_attempted_early = True
            res_w_early = wiley.fetch_article_by_doi(doi_early, is_oa=paper.is_oa)
            if res_w_early.status == "fetched" and res_w_early.pdf_bytes:
                return res_w_early
            attempts.append(res_w_early)
        if (
            paper.is_oa
            and paper.oa_url
            and any(tok in paper.oa_url.lower() for tok in (".pdf", "/pdf/", "/article-pdf/"))
        ):
            oa_attempted_early = True
            res_oa_early = fetch_openalex_oa_url(paper, client=oa_client)
            if res_oa_early.status == "fetched" and res_oa_early.pdf_bytes:
                return res_oa_early
            attempts.append(res_oa_early)

    # 2a. Official NCBI PMC E-utilities JATS XML (fast, reliable, covers OA + NIHMS author manuscripts)
    if source in ("auto", "ncbi_pmc") and ncbi_pmc is not None:
        res_pmc = ncbi_pmc.fetch_full_text(paper)
        if res_pmc.abstract_backfill and not best_abstract:
            best_abstract = res_pmc.abstract_backfill
        if res_pmc.discovered_identifiers:
            discovered_ids.update(res_pmc.discovered_identifiers)
        if res_pmc.status == "fetched":
            return res_pmc
        if source == "ncbi_pmc":
            return res_pmc
        attempts.append(res_pmc)

    # 2b. Europe PMC Open Access / PMC JATS XML (free fallback)
    if source in ("auto", "europe_pmc") and europe_pmc is not None:
        res_epmc = europe_pmc.fetch_full_text(paper)
        if res_epmc.abstract_backfill and not best_abstract:
            best_abstract = res_epmc.abstract_backfill
        if res_epmc.status == "fetched":
            res_epmc.discovered_identifiers.update(discovered_ids)
            return res_epmc
        if source == "europe_pmc":
            res_epmc.discovered_identifiers.update(discovered_ids)
            return res_epmc
        attempts.append(res_epmc)

    # 3. Elsevier ScienceDirect Article Retrieval API (institutional subscription or OA)
    if source in ("auto", "elsevier"):
        doi = paper.get_identifier("doi")
        if elsevier is None:
            if source == "elsevier":
                return FullTextFetchResult(
                    status="failed",
                    source="elsevier_sciencedirect",
                    access_type="none",
                    abstract_backfill=best_abstract,
                    entitlement_note=(
                        "Elsevier API key not configured. Run `get-paper config set elsevier.api_key`."
                    ),
                )
        elif not doi:
            if source == "elsevier":
                return FullTextFetchResult(
                    status="not_found",
                    source="elsevier_sciencedirect",
                    access_type="none",
                    abstract_backfill=best_abstract,
                    entitlement_note="Paper has no DOI for ScienceDirect lookup.",
                )
        elif policy_mode == "oa_only" and not paper.is_oa:
            res_pol = FullTextFetchResult(
                status="policy_restricted",
                source="elsevier_sciencedirect",
                access_type="none",
                abstract_backfill=best_abstract,
                entitlement_note=(
                    "Non-OA paper blocked under allow_full_text_mining='oa_only'. "
                    "Set policy_profile.allow_full_text_mining: entitlement_required in "
                    "literature.yml to query institutional ScienceDirect access."
                ),
            )
            if source == "elsevier":
                return res_pol
            attempts.append(res_pol)
        elif source == "elsevier" or (
            not ElsevierConnector.is_preprint_skip_doi(doi)
            and not WileyTDMConnector.is_wiley_doi(doi)
            and not SpringerNatureConnector.is_springer_doi(doi)
        ):
            res_els = elsevier.fetch_article_by_doi(doi)
            if res_els.abstract_backfill and not best_abstract:
                best_abstract = res_els.abstract_backfill
            if res_els.status == "fetched":
                return res_els
            if source == "elsevier":
                return res_els
            attempts.append(res_els)

    # 3b. Wiley TDM API (institutional subscription or OA PDFs; prefix-gated in auto mode)
    if source in ("auto", "wiley") and not wiley_attempted_early:
        doi = paper.get_identifier("doi")
        if wiley is None:
            if source == "wiley":
                return FullTextFetchResult(
                    status="failed",
                    source="wiley_tdm",
                    access_type="none",
                    abstract_backfill=best_abstract,
                    entitlement_note=(
                        "Wiley TDM token not configured. Run `get-paper config set wiley.tdm_token`."
                    ),
                )
        elif not doi:
            if source == "wiley":
                return FullTextFetchResult(
                    status="not_found",
                    source="wiley_tdm",
                    access_type="none",
                    abstract_backfill=best_abstract,
                    entitlement_note="Paper has no DOI for Wiley TDM lookup.",
                )
        elif source == "wiley" or WileyTDMConnector.is_wiley_doi(doi):
            if policy_mode == "oa_only" and not paper.is_oa:
                res_wpol = FullTextFetchResult(
                    status="policy_restricted",
                    source="wiley_tdm",
                    access_type="none",
                    abstract_backfill=best_abstract,
                    entitlement_note=(
                        "Non-OA Wiley paper blocked under allow_full_text_mining='oa_only'. "
                        "Set policy_profile.allow_full_text_mining: entitlement_required in "
                        "literature.yml to query institutional Wiley TDM access."
                    ),
                )
                if source == "wiley":
                    return res_wpol
                attempts.append(res_wpol)
            else:
                res_wiley = wiley.fetch_article_by_doi(doi, is_oa=paper.is_oa)
                if res_wiley.status == "fetched":
                    if not res_wiley.abstract_backfill and best_abstract:
                        res_wiley.abstract_backfill = best_abstract
                    return res_wiley
                if source == "wiley":
                    return res_wiley
                attempts.append(res_wiley)

    # 3c. Springer Nature API (institutional TDM `/xmldata/jats` + free OA `/openaccess/jats`)
    if source in ("auto", "springer"):
        doi = paper.get_identifier("doi")
        if springer is None:
            if source == "springer":
                return FullTextFetchResult(
                    status="failed",
                    source="springer_nature",
                    access_type="none",
                    abstract_backfill=best_abstract,
                    entitlement_note=(
                        "Springer Nature API key not configured. Run `get-paper config set springer.api_key` "
                        "(and `springer.api_metric` for institutional TDM `/xmldata/jats`)."
                    ),
                )
        elif not doi:
            if source == "springer":
                return FullTextFetchResult(
                    status="not_found",
                    source="springer_nature",
                    access_type="none",
                    abstract_backfill=best_abstract,
                    entitlement_note="Paper has no DOI for Springer Nature lookup.",
                )
        elif source == "springer" or SpringerNatureConnector.is_springer_doi(doi):
            allow_tdm = policy_mode == "entitlement_required" or paper.is_oa
            if policy_mode == "oa_only" and not paper.is_oa and springer.tdm_credential:
                res_spol = FullTextFetchResult(
                    status="policy_restricted",
                    source="springer_tdm",
                    access_type="none",
                    abstract_backfill=best_abstract,
                    entitlement_note=(
                        "Non-OA Springer Nature paper blocked under allow_full_text_mining='oa_only'. "
                        "Set policy_profile.allow_full_text_mining: entitlement_required in "
                        "literature.yml to query institutional Springer Nature TDM `/xmldata/jats`."
                    ),
                )
                if source == "springer":
                    return res_spol
                attempts.append(res_spol)
            else:
                res_sp = springer.fetch_article_by_doi(doi, is_oa=paper.is_oa, allow_tdm=allow_tdm)
                if res_sp.abstract_backfill and not best_abstract:
                    best_abstract = res_sp.abstract_backfill
                if res_sp.status == "fetched":
                    return res_sp
                if source == "springer":
                    return res_sp
                attempts.append(res_sp)

    # 3d. Unpaywall legal OA PDF discovery (repositories prioritized over publisher landings)
    if source in ("auto", "unpaywall") and unpaywall is not None:
        doi_uw = normalize_doi(paper.get_identifier("doi"))
        if doi_uw:
            try:
                uw_hit = unpaywall.lookup(doi_uw)
            except Exception:
                uw_hit = None
            uw_urls = (uw_hit.pdf_urls + uw_hit.landing_urls[:2]) if uw_hit else []
            if uw_urls:
                res_uw = fetch_oa_pdf_channel_full_text(
                    urls=uw_urls,
                    source_name="unpaywall",
                    abstract_backfill=best_abstract,
                    discovered_identifiers=discovered_ids,
                    client=oa_client,
                )
                if res_uw.status == "fetched":
                    return res_uw
                if source == "unpaywall":
                    return res_uw
                attempts.append(res_uw)
            elif source == "unpaywall":
                return FullTextFetchResult(
                    status="not_found",
                    source="unpaywall",
                    access_type="none",
                    abstract_backfill=best_abstract,
                    discovered_identifiers=discovered_ids,
                    entitlement_note="No Open Access PDF location listed in Unpaywall.",
                )
        elif source == "unpaywall":
            return FullTextFetchResult(
                status="not_found",
                source="unpaywall",
                access_type="none",
                abstract_backfill=best_abstract,
                entitlement_note="Paper has no DOI for Unpaywall lookup.",
            )

    # 3e. Semantic Scholar legal OA PDF (`openAccessPdf.url`)
    if source in ("auto", "s2") and s2 is not None:
        try:
            s2_pdf_url, s2_abs, s2_ids = s2.lookup_oa_pdf_url(paper)
        except Exception:
            s2_pdf_url, s2_abs, s2_ids = None, None, {}
        if s2_abs and not best_abstract:
            best_abstract = s2_abs
        if s2_ids:
            discovered_ids.update(s2_ids)
        if s2_pdf_url:
            res_s2 = fetch_oa_pdf_channel_full_text(
                urls=[s2_pdf_url],
                source_name="semantic_scholar",
                abstract_backfill=best_abstract,
                discovered_identifiers=discovered_ids,
                client=oa_client,
            )
            if res_s2.status == "fetched":
                return res_s2
            if source == "s2":
                return res_s2
            attempts.append(res_s2)
        elif source == "s2":
            return FullTextFetchResult(
                status="not_found",
                source="semantic_scholar",
                access_type="none",
                abstract_backfill=best_abstract,
                discovered_identifiers=discovered_ids,
                entitlement_note="No Open Access PDF URL returned by Semantic Scholar.",
            )

    # 3f. bioRxiv / medRxiv direct versioned OA PDF (`10.1101/`, `10.64898/`)
    if source in ("auto", "biorxiv"):
        doi_bio = normalize_doi(paper.get_identifier("doi"))
        if doi_bio and any(doi_bio.startswith(p) for p in BIORXIV_DOI_PREFIXES):
            import httpx as _httpx

            owns_bio_client = oa_client is None
            bio_client = oa_client or _httpx.Client(timeout=20.0, follow_redirects=True)
            try:
                bio_url, server_name, bio_abs = resolve_biorxiv_oa_pdf(doi_bio, client=bio_client)
            except Exception:
                bio_url, server_name, bio_abs = None, "biorxiv", None
            finally:
                if owns_bio_client:
                    bio_client.close()
            if bio_abs and not best_abstract:
                best_abstract = bio_abs
            if bio_url:
                res_bio = fetch_oa_pdf_channel_full_text(
                    urls=[bio_url],
                    source_name=server_name or "biorxiv",
                    abstract_backfill=best_abstract,
                    discovered_identifiers=discovered_ids,
                    client=oa_client,
                )
                if res_bio.status == "fetched":
                    return res_bio
                if source == "biorxiv":
                    return res_bio
                attempts.append(res_bio)
        elif source == "biorxiv":
            return FullTextFetchResult(
                status="not_found",
                source="biorxiv",
                access_type="none",
                abstract_backfill=best_abstract,
                entitlement_note="Paper DOI is not a bioRxiv / medRxiv preprint DOI.",
            )

    # 4. OpenAlex OA URL (PDF or clean OA HTML)
    if source in ("auto", "oa") and not oa_attempted_early:
        res_oa = fetch_openalex_oa_url(paper, client=oa_client)
        if res_oa.status == "fetched":
            if not res_oa.abstract_backfill and best_abstract:
                res_oa.abstract_backfill = best_abstract
            return res_oa
        if source == "oa":
            res_oa.abstract_backfill = res_oa.abstract_backfill or best_abstract
            return res_oa
        attempts.append(res_oa)

    # Prioritize the most actionable failure status when no channel succeeded
    for priority_status in ("policy_restricted", "entitlement_denied", "failed"):
        for att in attempts:
            if att.status == priority_status:
                att.abstract_backfill = att.abstract_backfill or best_abstract
                if discovered_ids:
                    att.discovered_identifiers.update(discovered_ids)
                return att

    # Non-OA paper with no institutional API configured
    if not paper.is_oa and policy_mode == "oa_only":
        return FullTextFetchResult(
            status="policy_restricted",
            source="none",
            access_type="none",
            abstract_backfill=best_abstract,
            discovered_identifiers=discovered_ids,
            entitlement_note=(
                "Non-OA paper under allow_full_text_mining='oa_only'. Set "
                "allow_full_text_mining: entitlement_required or drop a campus-downloaded PDF into pdfs/."
            ),
        )

    note = (
        "No full text found across configured channels. "
        "Download via institutional access into pdfs/<citekey>.pdf and re-run `get-paper fetch --source local_pdf`."
    )
    return FullTextFetchResult(
        status="not_found",
        source="none",
        access_type="none",
        abstract_backfill=best_abstract,
        discovered_identifiers=discovered_ids,
        entitlement_note=note,
    )
