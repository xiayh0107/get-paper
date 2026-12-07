"""`get-paper queue` command: multi-signal reading queue generation."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.table import Table

from get_paper.cli.common import console, emit_json, load_project_config
from get_paper.db.repository import Repository
from get_paper.pipelines.ranking import build_reading_queue


def queue_command(
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    top: int | None = typer.Option(
        None, "--top", min=1, help="Total priority + skim budget (overrides config counts)."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Compute scores without saving decisions."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Rank ingested papers and emit tiered outputs/reading_queue.md."""
    resolved_dir = project_dir.resolve()
    config = load_project_config(resolved_dir, as_json=json_output)

    with Repository.for_project(resolved_dir) as repo:
        outcome = build_reading_queue(
            resolved_dir,
            config,
            repo,
            top_override=top,
            dry_run=dry_run,
        )
        papers_by_id = {p.id: p for p in repo.list_papers(include_stubs=False)}

    payload = {
        "ok": True,
        "dry_run": dry_run,
        "total_ranked": len(outcome.decisions),
        "tier_counts": outcome.tier_counts,
        "output_path": str(outcome.output_path) if outcome.output_path else None,
        "top_must_read": [
            {
                "paper_id": d.paper_id,
                "citekey": papers_by_id[d.paper_id].citekey if d.paper_id in papers_by_id else None,
                "title": papers_by_id[d.paper_id].title if d.paper_id in papers_by_id else "",
                "year": papers_by_id[d.paper_id].publication_year
                if d.paper_id in papers_by_id
                else None,
                "score": d.relevance_score,
                "reason": d.decision_reason,
            }
            for d in outcome.decisions
            if d.tier == "must_read"
        ],
    }

    if json_output:
        emit_json(payload)
        return

    console.print(
        f"[bold green]Reading queue generated[/bold green] ({len(outcome.decisions)} papers)"
    )
    console.print(f"  Tiers: {outcome.tier_counts}")
    if outcome.output_path:
        console.print(f"  File:  {outcome.output_path}")

    must_reads = payload["top_must_read"]
    if must_reads:
        table = Table(title="Priority Deep Read (must_read)", show_header=True)
        table.add_column("Citekey")
        table.add_column("Year", width=6)
        table.add_column("Score", justify="right", width=7)
        table.add_column("Title")
        for item in must_reads[:15]:
            table.add_row(
                str(item["citekey"] or item["paper_id"]),
                str(item["year"] or "-"),
                f"{item['score']:.3f}",
                str(item["title"]),
            )
        console.print(table)
