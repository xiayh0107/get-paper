"""Deterministic OpenAlex synchronization pipeline with Run auditing."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from get_paper.config import LiteratureConfig
from get_paper.connectors.openalex import OpenAlexConnector
from get_paper.db.repository import Repository
from get_paper.exporters.bibtex import export_bibtex
from get_paper.exporters.markdown import export_changes_md
from get_paper.models import PaperRecord, RunRecord
from get_paper.pipelines.dedup import Deduplicator
from get_paper.scheduler.rate_limiter import QuotaExceededError


@dataclass
class SyncOutcome:
    run: RunRecord
    run_artifact_path: Path | None = None
    bibtex_path: Path | None = None
    changes_path: Path | None = None
    added_papers: list[PaperRecord] = field(default_factory=list)
    updated_papers: list[tuple[PaperRecord, dict[str, Any]]] = field(default_factory=list)
    citation_movers: list[tuple[PaperRecord, int, int]] = field(default_factory=list)
    unchanged_count: int = 0
    fetched_count: int = 0
    total_remote_hits: int | None = None
    missing_abstract_count: int = 0
    flagged_dedup_count: int = 0
    quota_exceeded: bool = False


def run_sync(
    project_dir: Path,
    config: LiteratureConfig,
    repo: Repository,
    connector: OpenAlexConnector,
    *,
    dry_run: bool = False,
    max_records_override: int | None = None,
    run_type: str = "sync",
) -> SyncOutcome:
    """Execute paginated OpenAlex fetch, 5-tier dedup, SQLite persistence, and asset exports."""
    oa_cfg = config.sources.openalex
    max_records = (
        max_records_override
        if max_records_override is not None
        else config.sync.max_new_records_per_run
    )

    run = repo.start_run(
        project_id=config.project,
        run_type=run_type,
        source="openalex",
        query=oa_cfg.query,
        config_hash=config.config_hash(),
    )
    connector.run_id = run.id
    connector.usage_callback = repo.record_api_usage

    outcome = SyncOutcome(run=run)

    # Warn cleanly if unsupported commercial sources are enabled in literature.yml
    for extra_src in config.sources.extra_enabled_sources():
        run.warnings.append(
            f"Source '{extra_src}' is enabled in literature.yml but not yet implemented in v0.1; skipped."
        )

    if not oa_cfg.enabled:
        run.warnings.append("sources.openalex.enabled is false; nothing to synchronize.")
        run.status = "succeeded"
        outcome.run_artifact_path = repo.finish_run(run, None if dry_run else project_dir)
        return outcome

    if not oa_cfg.query.strip():
        run.errors.append("sources.openalex.query is empty; cannot sync.")
        run.status = "failed"
        outcome.run_artifact_path = repo.finish_run(run, None if dry_run else project_dir)
        return outcome

    dedup = Deduplicator(repo)
    cursor: str | None = "*"
    total_requests = 0
    total_cache_hits = 0
    fetched_raw: list[dict[str, Any]] = []

    try:
        while cursor and len(fetched_raw) < max_records:
            remaining = max_records - len(fetched_raw)
            per_page = min(200, remaining)
            batch = connector.search(
                oa_cfg.query,
                since=oa_cfg.since,
                until=oa_cfg.until,
                document_types=oa_cfg.document_types,
                extra_filters=oa_cfg.filters,
                cursor=cursor,
                per_page=per_page,
            )
            total_requests += batch.requests_made
            total_cache_hits += batch.cache_hits
            if outcome.total_remote_hits is None:
                outcome.total_remote_hits = batch.total_count
            if not batch.records:
                break
            fetched_raw.extend(batch.records[:remaining])
            cursor = batch.next_cursor

        if outcome.total_remote_hits is not None and outcome.total_remote_hits > max_records:
            run.warnings.append(
                f"Remote query matched {outcome.total_remote_hits} works; truncated at "
                f"max_new_records_per_run={max_records}. Narrow your query or increase limit."
            )

        outcome.fetched_count = len(fetched_raw)

        if not dry_run:
            for raw_work in fetched_raw:
                paper = connector.normalize(raw_work)
                if not paper.abstract:
                    outcome.missing_abstract_count += 1
                res = dedup.ingest(paper)
                stored = repo.get_paper(res.paper_id) or paper
                if res.action == "inserted":
                    outcome.added_papers.append(stored)
                elif res.action == "updated":
                    outcome.updated_papers.append((stored, res.field_changes))
                    if "citation_count" in res.field_changes:
                        old_c = res.field_changes["citation_count"]["old"] or 0
                        new_c = res.field_changes["citation_count"]["new"] or 0
                        if new_c > old_c:
                            outcome.citation_movers.append((stored, old_c, new_c))
                else:
                    outcome.unchanged_count += 1
                outcome.flagged_dedup_count += len(res.flagged_candidates)

        if outcome.missing_abstract_count > 0:
            run.warnings.append(
                f"{outcome.missing_abstract_count}/{outcome.fetched_count} fetched works lack "
                "OpenAlex abstract_inverted_index; abstract-level extraction will flag them."
            )
        if outcome.flagged_dedup_count > 0:
            run.warnings.append(
                f"{outcome.flagged_dedup_count} fuzzy duplicate candidate(s) queued for human review "
                "(`get-paper dedup list`)."
            )

        run.status = "succeeded"
    except QuotaExceededError as exc:
        outcome.quota_exceeded = True
        run.errors.append(str(exc))
        run.status = "partial" if outcome.fetched_count > 0 else "failed"
    except Exception as exc:
        run.errors.append(f"Sync failed: {exc}")
        run.status = "partial" if outcome.fetched_count > 0 else "failed"

    outcome.citation_movers.sort(key=lambda item: item[2] - item[1], reverse=True)
    run.metrics = {
        "dry_run": dry_run,
        "remote_total_hits": outcome.total_remote_hits,
        "fetched": outcome.fetched_count,
        "added": len(outcome.added_papers),
        "updated": len(outcome.updated_papers),
        "unchanged": outcome.unchanged_count,
        "missing_abstracts": outcome.missing_abstract_count,
        "flagged_dedup_candidates": outcome.flagged_dedup_count,
        "http_requests": total_requests,
        "cache_hits": total_cache_hits,
    }

    if not dry_run:
        outcome.run_artifact_path = repo.finish_run(run, project_dir)
        all_papers = repo.list_papers(include_stubs=False)
        outcome.bibtex_path = export_bibtex(all_papers, project_dir / "bibtex" / "references.bib")
        outcome.changes_path = export_changes_md(
            run=run,
            added=outcome.added_papers,
            updated=outcome.updated_papers,
            flagged_dedup_count=outcome.flagged_dedup_count,
            missing_abstract_count=outcome.missing_abstract_count,
            output_path=project_dir / "outputs" / "changes.md",
        )
    else:
        repo.finish_run(run, None)

    return outcome
