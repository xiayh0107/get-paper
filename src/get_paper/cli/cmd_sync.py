"""`get-paper sync` and `get-paper watch` commands."""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

import typer

from get_paper.cli.common import (
    EXIT_NETWORK,
    EXIT_QUOTA,
    console,
    emit_json,
    fail_cli,
    load_project_config,
    make_arxiv_connector,
    make_openalex_connector,
    make_pubmed_connector,
    make_s2_connector,
)
from get_paper.db.repository import Repository
from get_paper.pipelines.sync import run_sync
from get_paper.pipelines.watch import run_watch


def sync_command(
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    max_records: int | None = typer.Option(
        None, "--max-records", help="Override sync.max_new_records_per_run for this run."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Fetch and report stats without mutating SQLite or outputs."
    ),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass local API response cache."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Synchronize papers from OpenAlex per literature.yml, deduplicate, and export audit assets."""
    resolved_dir = project_dir.resolve()
    config = load_project_config(resolved_dir, as_json=json_output)

    pm_ctx = (
        make_pubmed_connector(resolved_dir, config, no_cache=no_cache, as_json=json_output)
        if config.sources.pubmed.enabled
        else nullcontext(None)
    )
    ax_ctx = (
        make_arxiv_connector(resolved_dir, config, no_cache=no_cache)
        if config.sources.arxiv.enabled
        else nullcontext(None)
    )
    s2_ctx = (
        make_s2_connector(resolved_dir, config, no_cache=no_cache, as_json=json_output)
        if config.sources.semantic_scholar.enabled
        else nullcontext(None)
    )
    with (
        Repository.for_project(resolved_dir) as repo,
        make_openalex_connector(
            resolved_dir, config, no_cache=no_cache, as_json=json_output
        ) as connector,
        pm_ctx as pm_connector,
        ax_ctx as ax_connector,
        s2_ctx as s2_connector,
    ):
        outcome = run_sync(
            project_dir=resolved_dir,
            config=config,
            repo=repo,
            connector=connector,
            pubmed_connector=pm_connector,
            arxiv_connector=ax_connector,
            s2_connector=s2_connector,
            dry_run=dry_run,
            max_records_override=max_records,
        )

    payload = {
        "ok": outcome.run.status == "succeeded",
        "run_id": outcome.run.id,
        "status": outcome.run.status,
        "metrics": outcome.run.metrics,
        "warnings": outcome.run.warnings,
        "errors": outcome.run.errors,
        "artifacts": {
            "run_json": str(outcome.run_artifact_path) if outcome.run_artifact_path else None,
            "bibtex": str(outcome.bibtex_path) if outcome.bibtex_path else None,
            "changes_md": str(outcome.changes_path) if outcome.changes_path else None,
        },
    }

    if json_output:
        emit_json(payload)
    else:
        style = "bold green" if outcome.run.status == "succeeded" else "bold yellow"
        console.print(f"[{style}]Sync {outcome.run.status}[/{style}] (`{outcome.run.id}`)")
        console.print(
            f"  Fetched: {outcome.fetched_count} (remote hits: {outcome.total_remote_hits}) | "
            f"Added: {len(outcome.added_papers)} | Updated: {len(outcome.updated_papers)} | "
            f"Unchanged: {outcome.unchanged_count}"
        )
        if outcome.bibtex_path:
            console.print(f"  BibTeX:  {outcome.bibtex_path}")
        if outcome.changes_path:
            console.print(f"  Changes: {outcome.changes_path}")
        if outcome.run_artifact_path:
            console.print(f"  Audit:   {outcome.run_artifact_path}")
        for w in outcome.run.warnings:
            console.print(f"  [yellow]Warning:[/yellow] {w}")
        for err in outcome.run.errors:
            console.print(f"  [red]Error:[/red] {err}")

    if outcome.quota_exceeded:
        raise typer.Exit(code=EXIT_QUOTA)
    if outcome.run.status == "failed":
        raise typer.Exit(code=EXIT_NETWORK)


def watch_command(
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    weekly: bool = typer.Option(
        True, "--weekly/--once", help="Generate weekly incremental digest output."
    ),
    max_records: int | None = typer.Option(
        None, "--max-records", help="Override sync.max_new_records_per_run for this run."
    ),
    since_days: int | None = typer.Option(
        None,
        "--since-days",
        min=1,
        max=3650,
        help="Restrict incremental watch window to the last N days (arXiv & OpenAlex).",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Simulate watch without writing files."),
    no_cache: bool = typer.Option(
        True, "--no-cache/--use-cache", help="Bypass cache by default for fresh incremental checks."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Run an incremental multi-source sync cycle and generate outputs/weekly_digest.md."""
    resolved_dir = project_dir.resolve()
    config = load_project_config(resolved_dir, as_json=json_output)

    pm_ctx = (
        make_pubmed_connector(resolved_dir, config, no_cache=no_cache, as_json=json_output)
        if config.sources.pubmed.enabled
        else nullcontext(None)
    )
    ax_ctx = (
        make_arxiv_connector(resolved_dir, config, no_cache=no_cache)
        if config.sources.arxiv.enabled
        else nullcontext(None)
    )
    s2_ctx = (
        make_s2_connector(resolved_dir, config, no_cache=no_cache, as_json=json_output)
        if config.sources.semantic_scholar.enabled
        else nullcontext(None)
    )

    with (
        Repository.for_project(resolved_dir) as repo,
        make_openalex_connector(
            resolved_dir, config, no_cache=no_cache, as_json=json_output
        ) as connector,
        pm_ctx as pm_connector,
        ax_ctx as ax_connector,
        s2_ctx as s2_connector,
    ):
        watch_out = run_watch(
            project_dir=resolved_dir,
            config=config,
            repo=repo,
            connector=connector,
            pubmed_connector=pm_connector,
            arxiv_connector=ax_connector,
            s2_connector=s2_connector,
            dry_run=dry_run,
            max_records_override=max_records,
            since_days_override=since_days,
        )

    sync_out = watch_out.sync_outcome
    payload = {
        "ok": sync_out.run.status == "succeeded",
        "mode": "weekly" if weekly else "once",
        "run_id": sync_out.run.id,
        "status": sync_out.run.status,
        "metrics": sync_out.run.metrics,
        "warnings": sync_out.run.warnings,
        "errors": sync_out.run.errors,
        "artifacts": {
            "weekly_digest": str(watch_out.digest_path) if watch_out.digest_path else None,
            "changes_md": str(sync_out.changes_path) if sync_out.changes_path else None,
            "run_json": str(sync_out.run_artifact_path) if sync_out.run_artifact_path else None,
        },
    }

    if json_output:
        emit_json(payload)
    else:
        console.print(
            f"[bold green]Watch cycle {sync_out.run.status}[/bold green] (`{sync_out.run.id}`)"
        )
        console.print(
            f"  New papers: {len(sync_out.added_papers)} | Citation movers: {len(sync_out.citation_movers)}"
        )
        if watch_out.digest_path:
            console.print(f"  Digest: {watch_out.digest_path}")

    if sync_out.quota_exceeded:
        fail_cli(
            "Quota exceeded during watch run.", as_json=False, code=EXIT_QUOTA
        ) if not json_output else None
        raise typer.Exit(code=EXIT_QUOTA)
    if sync_out.run.status == "failed":
        raise typer.Exit(code=EXIT_NETWORK)
