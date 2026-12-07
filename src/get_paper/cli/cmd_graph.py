"""`get-paper graph` command: seed-based local citation graph builder."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.table import Table

from get_paper.cli.common import (
    EXIT_NETWORK,
    EXIT_QUOTA,
    EXIT_VALIDATION,
    console,
    emit_json,
    load_project_config,
    make_openalex_connector,
)
from get_paper.db.repository import Repository
from get_paper.pipelines.graph import build_citation_graph


def graph_command(
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    seed: list[str] | None = typer.Option(
        None,
        "--seed",
        help="Seed paper DOI, citekey, or OpenAlex ID (repeatable; defaults to literature.yml or must_read).",
    ),
    depth: int | None = typer.Option(None, "--depth", min=1, max=3, help="Max BFS hop depth."),
    max_nodes: int | None = typer.Option(
        None, "--max-nodes", min=1, max=5000, help="Hard upper bound on graph nodes."
    ),
    direction: list[str] | None = typer.Option(
        None,
        "--direction",
        help="Expansion direction: references and/or cited_by (repeatable).",
    ),
    min_year: int | None = typer.Option(
        None, "--min-year", help="Stop-rule minimum publication year for expanded neighbors."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Simulate expansion without saving files."
    ),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass local API response cache."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Build a bounded seed-based local citation graph and export graphs/citation_graph.graphml."""
    resolved_dir = project_dir.resolve()
    config = load_project_config(resolved_dir, as_json=json_output)

    with (
        Repository.for_project(resolved_dir) as repo,
        make_openalex_connector(
            resolved_dir, config, no_cache=no_cache, as_json=json_output
        ) as connector,
    ):
        outcome = build_citation_graph(
            project_dir=resolved_dir,
            config=config,
            repo=repo,
            connector=connector,
            seed_refs=seed,
            max_depth=depth,
            max_nodes=max_nodes,
            directions=direction,
            min_year=min_year,
            dry_run=dry_run,
        )

    payload = {
        "ok": outcome.run.status == "succeeded",
        "run_id": outcome.run.id,
        "status": outcome.run.status,
        "seed_ids": outcome.seed_ids,
        "node_count": outcome.node_count,
        "edge_count": outcome.edge_count,
        "top_foundational": outcome.top_foundational,
        "top_bridges": outcome.top_bridges,
        "top_fast_growing": outcome.top_fast_growing,
        "errors": outcome.run.errors,
        "artifacts": {
            "graphml": str(outcome.graphml_path) if outcome.graphml_path else None,
            "run_json": str(outcome.run_artifact_path) if outcome.run_artifact_path else None,
        },
    }

    if json_output:
        emit_json(payload)
    else:
        if outcome.run.status == "succeeded":
            console.print(
                f"[bold green]Citation graph built[/bold green] (`{outcome.run.id}`): "
                f"{outcome.node_count} nodes, {outcome.edge_count} directed edges"
            )
            if outcome.graphml_path:
                console.print(f"  GraphML: {outcome.graphml_path}")
            if outcome.top_foundational:
                table = Table(title="Top Foundational / High In-Degree Nodes", show_header=True)
                table.add_column("Citekey")
                table.add_column("Year", width=6)
                table.add_column("InDeg", justify="right", width=6)
                table.add_column("Cites", justify="right", width=7)
                table.add_column("Role", width=12)
                table.add_column("Title")
                for n in outcome.top_foundational[:8]:
                    table.add_row(
                        str(n["citekey"] or n["paper_id"]),
                        str(n["year"] or "-"),
                        str(n["in_degree"]),
                        str(n["citation_count"] or 0),
                        str(n["role"]),
                        str(n["title"]),
                    )
                console.print(table)
        else:
            for err in outcome.run.errors:
                console.print(f"[red]Error:[/red] {err}")

    if outcome.quota_exceeded:
        raise typer.Exit(code=EXIT_QUOTA)
    if outcome.run.status == "failed":
        code = EXIT_VALIDATION if not outcome.seed_ids else EXIT_NETWORK
        raise typer.Exit(code=code)
