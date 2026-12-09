"""`get-paper enrich` command: backfill missing abstracts and PMID/PMCID identifiers."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.table import Table

from get_paper.cli.common import (
    EXIT_NETWORK,
    EXIT_VALIDATION,
    console,
    emit_json,
    fail_cli,
    load_project_config,
    make_pubmed_connector,
)
from get_paper.db.repository import Repository
from get_paper.pipelines.enrich import run_enrich_pipeline
from get_paper.pipelines.ranking import build_reading_queue
from get_paper.user_config import UserConfigError, resolve_effective_openalex_auth


def enrich_command(
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    tier: str = typer.Option(
        "all",
        "--tier",
        help="Scope of papers to enrich: all | must_read | skim | check_entitlement.",
    ),
    fill_ids: bool = typer.Option(
        False,
        "--fill-ids",
        help="Also resolve missing PMID/PMCID identifiers for papers that already have abstracts.",
    ),
    no_s2: bool = typer.Option(
        False,
        "--no-s2",
        help="Skip Semantic Scholar Graph API fallback for remaining non-PubMed missing abstracts.",
    ),
    requeue: bool = typer.Option(
        False,
        "--requeue",
        help="Re-run `get-paper queue` automatically when missing abstracts are backfilled.",
    ),
    limit: int = typer.Option(
        500,
        "--limit",
        "-n",
        min=1,
        max=2000,
        help="Maximum papers to scan.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview how many papers lack abstracts/IDs without calling APIs or writing DB.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Backfill missing abstracts & PMID/PMCID identifiers via PubMed, bioRxiv, Crossref, Europe PMC, and S2."""
    valid_tiers = ("all", "must_read", "skim", "check_entitlement")
    if tier not in valid_tiers:
        fail_cli(
            f"Unsupported tier '{tier}'. Choose from: {', '.join(valid_tiers)}.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    resolved_dir = project_dir.resolve()
    config = load_project_config(resolved_dir, as_json=json_output)

    try:
        oa_auth = resolve_effective_openalex_auth(project_mailto=config.sources.openalex.mailto)
    except UserConfigError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    pubmed_conn = make_pubmed_connector(resolved_dir, config, as_json=json_output)
    requeued = False
    tier_counts: dict[str, int] | None = None

    try:
        with Repository.for_project(resolved_dir) as repo:
            outcome = run_enrich_pipeline(
                project_dir=resolved_dir,
                config=config,
                repo=repo,
                pubmed=pubmed_conn,
                mailto=oa_auth.mailto,
                tier=tier,
                fill_ids=fill_ids,
                include_s2=not no_s2,
                limit=limit,
                dry_run=dry_run,
            )
            if requeue and not dry_run and outcome.abstracts_backfilled > 0:
                q_out = build_reading_queue(resolved_dir, config, repo)
                requeued = True
                tier_counts = q_out.tier_counts
    finally:
        pubmed_conn.close()

    payload = {
        "ok": outcome.run.status == "succeeded",
        "run_id": outcome.run.id,
        "status": outcome.run.status,
        "metrics": outcome.run.metrics,
        "requeued": requeued,
        "tier_counts": tier_counts,
        "warnings": outcome.run.warnings,
        "errors": outcome.run.errors,
        "artifacts": {
            "run_json": str(outcome.run_artifact_path) if outcome.run_artifact_path else None,
            "bibtex": str(outcome.bibtex_path) if outcome.bibtex_path else None,
        },
        "items": [
            {
                "paper_id": it.paper_id,
                "citekey": it.citekey,
                "doi": it.doi,
                "abstract_filled": it.abstract_filled,
                "abstract_source": it.abstract_source,
                "ids_added": it.ids_added,
            }
            for it in outcome.items
        ],
    }

    if json_output:
        emit_json(payload)
    else:
        style = "bold green" if outcome.run.status == "succeeded" else "bold yellow"
        console.print(f"[{style}]Enrich {outcome.run.status}[/{style}] (`{outcome.run.id}`)")
        console.print(
            f"  Missing abstracts: {outcome.missing_abstracts_before} → "
            f"{outcome.missing_abstracts_after} "
            f"(+{outcome.abstracts_backfilled} backfilled)"
        )
        if outcome.pmcids_normalized or outcome.pmids_added or outcome.pmcids_added:
            console.print(
                f"  Identifiers: +{outcome.pmids_added} PMID(s), "
                f"+{outcome.pmcids_added} PMCID(s), "
                f"{outcome.pmcids_normalized} legacy PMCID(s) normalized"
            )
        if outcome.by_source:
            src_summary = ", ".join(f"{k}={v}" for k, v in sorted(outcome.by_source.items()))
            console.print(f"  Backfill sources: {src_summary}")
        if requeued and tier_counts is not None:
            console.print(f"  Reading queue re-ranked: {tier_counts}")
        if outcome.run_artifact_path:
            console.print(f"  Audit: {outcome.run_artifact_path}")
        for w in outcome.run.warnings:
            console.print(f"  [yellow]Warning:[/yellow] {w}")
        for err in outcome.run.errors:
            console.print(f"  [red]Error:[/red] {err}")

        if outcome.items and not dry_run:
            table = Table(show_header=True, header_style="bold")
            table.add_column("Citekey")
            table.add_column("Abstract")
            table.add_column("IDs Added")
            for it in outcome.items[:30]:
                ids_str = ", ".join(f"{k}={v}" for k, v in it.ids_added.items()) or "-"
                table.add_row(
                    it.citekey or it.paper_id,
                    it.abstract_source if it.abstract_filled else "-",
                    ids_str,
                )
            console.print(table)
            if len(outcome.items) > 30:
                console.print(f"  ... and {len(outcome.items) - 30} more enriched paper(s).")

    if outcome.run.status == "failed":
        raise typer.Exit(code=EXIT_NETWORK)
