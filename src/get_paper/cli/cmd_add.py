"""`get-paper add` command: ingest explicit DOIs, PMIDs, PMCIDs, OpenAlex IDs, or reference files."""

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
    make_arxiv_connector,
    make_openalex_connector,
    make_pubmed_connector,
    make_s2_connector,
)
from get_paper.db.repository import Repository
from get_paper.pipelines.add import parse_paper_refs_from_text, run_add_pipeline
from get_paper.pipelines.ranking import build_reading_queue


def add_command(
    refs: list[str] | None = typer.Argument(
        None,
        help="One or more DOIs, arXiv IDs (e.g. 1706.03762), PMIDs, PMCIDs, or OpenAlex W-IDs to add.",
    ),
    title: list[str] | None = typer.Option(
        None,
        "--title",
        "-t",
        help="Optional paper title(s) to resolve and add (repeatable; guarded by >=0.85 similarity).",
    ),
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    file: Path | None = typer.Option(
        None,
        "--file",
        "-f",
        help="Optional text/Markdown/HTML/BibTeX file from which DOIs, arXiv IDs & PMIDs are extracted.",
    ),
    requeue: bool = typer.Option(
        False,
        "--requeue",
        help="Rebuild `outputs/reading_queue.md` after adding papers.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview extracted/classified identifiers without calling APIs or writing SQLite.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Resolve and add explicit DOIs, arXiv IDs, PMIDs, PMCIDs, OpenAlex IDs, titles, or file references."""
    collected: list[str] = list(refs or [])
    if file is not None:
        fpath = file.expanduser().resolve()
        if not fpath.is_file():
            fail_cli(
                f"Reference file not found: {fpath}", as_json=json_output, code=EXIT_VALIDATION
            )
        collected.extend(
            parse_paper_refs_from_text(fpath.read_text(encoding="utf-8", errors="ignore"))
        )

    cleaned_titles = [t.strip() for t in (title or []) if t and t.strip()]
    if not collected and not cleaned_titles:
        fail_cli(
            "Provide at least one DOI/arXiv ID/PMID/OpenAlex ID argument, `--title`, or `--file <path>`.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    resolved_dir = project_dir.resolve()
    config = load_project_config(resolved_dir, as_json=json_output)
    oa_conn = make_openalex_connector(resolved_dir, config, as_json=json_output)
    pm_conn = make_pubmed_connector(resolved_dir, config, as_json=json_output)
    ax_conn = make_arxiv_connector(resolved_dir, config)
    s2_conn = make_s2_connector(resolved_dir, config, as_json=json_output)
    tier_counts: dict[str, int] | None = None

    try:
        with Repository.for_project(resolved_dir) as repo:
            outcome = run_add_pipeline(
                project_dir=resolved_dir,
                config=config,
                repo=repo,
                refs=collected,
                titles=cleaned_titles,
                openalex=oa_conn,
                pubmed=pm_conn,
                arxiv=ax_conn,
                s2=s2_conn,
                dry_run=dry_run,
            )
            if requeue and not dry_run and (outcome.added_count > 0 or outcome.updated_count > 0):
                q_out = build_reading_queue(resolved_dir, config, repo)
                tier_counts = q_out.tier_counts
    finally:
        oa_conn.close()
        pm_conn.close()
        ax_conn.close()
        s2_conn.close()

    payload = {
        "ok": outcome.run.status == "succeeded",
        "run_id": outcome.run.id,
        "status": outcome.run.status,
        "dry_run": dry_run,
        "metrics": outcome.run.metrics,
        "tier_counts": tier_counts,
        "artifacts": {
            "bibtex": str(outcome.bibtex_path) if outcome.bibtex_path else None,
            "run_json": str(outcome.run_artifact_path) if outcome.run_artifact_path else None,
        },
        "items": [
            {
                "ref": it.ref,
                "kind": it.kind,
                "status": it.status,
                "paper_id": it.paper_id,
                "citekey": it.citekey,
                "doi": it.doi,
                "arxiv_id": it.arxiv_id,
                "pmid": it.pmid,
                "pmcid": it.pmcid,
                "has_abstract": it.has_abstract,
                "sources": it.sources_used,
                "title": it.title,
            }
            for it in outcome.items
        ],
    }

    if json_output:
        emit_json(payload)
    else:
        style = "bold green" if outcome.run.status == "succeeded" else "bold red"
        console.print(f"[{style}]Add {outcome.run.status}[/{style}] (`{outcome.run.id}`)")
        console.print(
            f"  Added: {outcome.added_count} | Updated: {outcome.updated_count} | "
            f"Unchanged: {outcome.unchanged_count} | Not found: {outcome.not_found_count}"
        )
        if outcome.bibtex_path:
            console.print(f"  BibTeX: {outcome.bibtex_path}")
        if outcome.items:
            table = Table(show_header=True, header_style="bold")
            table.add_column("Citekey")
            table.add_column("Status")
            table.add_column("Sources")
            table.add_column("Abs")
            table.add_column("Title")
            for it in outcome.items:
                table.add_row(
                    it.citekey or it.ref,
                    it.status,
                    it.sources_used or "-",
                    "Y" if it.has_abstract else "N",
                    (it.title or it.ref)[:70],
                )
            console.print(table)

    if outcome.run.status == "failed":
        raise typer.Exit(code=EXIT_NETWORK)
