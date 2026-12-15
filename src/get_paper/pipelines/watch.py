"""Incremental monitoring pipeline generating outputs/weekly_digest.md."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from get_paper.config import LiteratureConfig
from get_paper.connectors.arxiv import ArxivConnector
from get_paper.connectors.openalex import OpenAlexConnector
from get_paper.connectors.pubmed import PubMedConnector
from get_paper.connectors.semantic_scholar import SemanticScholarConnector
from get_paper.db.repository import Repository
from get_paper.exporters.markdown import export_weekly_digest_md
from get_paper.pipelines.sync import SyncOutcome, run_sync


@dataclass
class WatchOutcome:
    sync_outcome: SyncOutcome
    digest_path: Path | None = None


def run_watch(
    project_dir: Path,
    config: LiteratureConfig,
    repo: Repository,
    connector: OpenAlexConnector,
    *,
    pubmed_connector: PubMedConnector | None = None,
    arxiv_connector: ArxivConnector | None = None,
    s2_connector: SemanticScholarConnector | None = None,
    dry_run: bool = False,
    max_records_override: int | None = None,
    since_days_override: int | None = None,
) -> WatchOutcome:
    sync_out = run_sync(
        project_dir=project_dir,
        config=config,
        repo=repo,
        connector=connector,
        pubmed_connector=pubmed_connector,
        arxiv_connector=arxiv_connector,
        s2_connector=s2_connector,
        dry_run=dry_run,
        max_records_override=max_records_override,
        since_days_override=since_days_override,
        run_type="watch",
    )

    digest_path: Path | None = None
    if not dry_run:
        total_papers = repo.count_papers(include_stubs=False)
        extractions = repo.list_latest_extractions()
        unreviewed = sum(1 for e in extractions if not e.reviewed_by_human)
        pending_dedup = len(repo.list_dedup_candidates(status="needs_review"))
        digest_path = export_weekly_digest_md(
            project=config.project,
            run=sync_out.run,
            added=sync_out.added_papers,
            citation_movers=sync_out.citation_movers,
            total_papers=total_papers,
            unreviewed_extractions=unreviewed,
            pending_dedup=pending_dedup,
            output_path=project_dir / "outputs" / "weekly_digest.md",
        )

    return WatchOutcome(sync_outcome=sync_out, digest_path=digest_path)
