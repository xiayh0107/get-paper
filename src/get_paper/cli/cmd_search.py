"""`get-paper search` command: exploratory query calibration & remote hit estimation."""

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
    fail_cli,
    make_openalex_connector,
    make_pubmed_connector,
)
from get_paper.config import CONFIG_FILENAME, load_config
from get_paper.scheduler.rate_limiter import QuotaExceededError


def search_command(
    query: str = typer.Argument(
        ..., help="Search query string (OpenAlex Boolean or PubMed MeSH/PICO syntax)."
    ),
    source: str = typer.Option(
        "openalex", "--source", "-s", help="Data source: openalex | pubmed."
    ),
    since: int | None = typer.Option(None, "--since", help="Start publication year (inclusive)."),
    until: int | None = typer.Option(None, "--until", help="End publication year (inclusive)."),
    doc_type: list[str] | None = typer.Option(
        None,
        "--type",
        help="Filter by document type (repeatable, e.g. --type article --type review --type rct).",
    ),
    limit: int = typer.Option(
        10, "--limit", "-n", min=1, max=200, help="Sample results to display."
    ),
    mailto: str | None = typer.Option(
        None, "--mailto", help="Email for OpenAlex Polite Pool / NCBI PubMed E-utilities."
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Estimate total remote hits without fetching full details.",
    ),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass local API response cache."),
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Optional project directory for cache/config lookup.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Run an exploratory search against OpenAlex or PubMed to calibrate recall/precision."""
    src_norm = source.lower().strip()
    if src_norm not in ("openalex", "pubmed"):
        fail_cli(
            f"Unsupported source '{source}'. Available sources: openalex, pubmed.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    resolved_dir = project_dir.resolve()
    cfg = load_config(resolved_dir) if (resolved_dir / CONFIG_FILENAME).exists() else None

    per_page = 1 if dry_run else min(limit, 200)
    try:
        if src_norm == "openalex":
            with make_openalex_connector(
                resolved_dir if cfg else None,
                cfg,
                mailto=mailto,
                no_cache=no_cache,
                as_json=json_output,
            ) as connector:
                batch = connector.search(
                    query,
                    since=since,
                    until=until,
                    document_types=doc_type,
                    per_page=per_page,
                )
                papers = [] if dry_run else [connector.normalize(r) for r in batch.records[:limit]]
        else:
            with make_pubmed_connector(
                resolved_dir if cfg else None,
                cfg,
                email=mailto,
                no_cache=no_cache,
                as_json=json_output,
            ) as pm_conn:
                batch = pm_conn.search(
                    query,
                    since=since,
                    until=until,
                    document_types=doc_type,
                    per_page=per_page,
                    fetch_details=not dry_run,
                )
                papers = [] if dry_run else [pm_conn.normalize(r) for r in batch.records[:limit]]
    except typer.Exit:
        raise
    except QuotaExceededError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_QUOTA)
    except Exception as exc:
        fail_cli(f"Search failed: {exc}", as_json=json_output, code=EXIT_NETWORK)

    payload = {
        "ok": True,
        "source": src_norm,
        "query": query,
        "since": since,
        "until": until,
        "document_types": doc_type or [],
        "dry_run": dry_run,
        "total_remote_hits": batch.total_count,
        "returned": len(papers),
        "cache_hit": batch.cache_hits > 0,
        "samples": [
            {
                "id": p.id,
                "doi": p.get_identifier("doi"),
                "pmid": p.get_identifier("pmid"),
                "pmcid": p.get_identifier("pmcid"),
                "openalex_id": p.get_identifier("openalex_id"),
                "title": p.title,
                "publication_year": p.publication_year,
                "source_title": p.source_title,
                "document_type": p.document_type,
                "citation_count": p.citation_count,
                "is_oa": p.is_oa,
                "has_abstract": bool(p.abstract),
                "first_author": p.authors[0].display_name if p.authors else None,
            }
            for p in papers
        ],
    }

    if json_output:
        emit_json(payload)
        return

    src_label = "PubMed" if src_norm == "pubmed" else "OpenAlex"
    console.print(
        f"[bold]{src_label} Query:[/bold] `{query}` — "
        f"[bold cyan]{batch.total_count if batch.total_count is not None else '?'}[/bold cyan] total hits"
        + (" [dim](cache hit)[/dim]" if batch.cache_hits else "")
    )
    if dry_run:
        return

    table = Table(show_header=True, header_style="bold")
    table.add_column("Year", width=6)
    table.add_column("Cites", justify="right", width=6)
    table.add_column("OA", width=4)
    table.add_column("Abs", width=4)
    table.add_column("Title")
    table.add_column("PMID / DOI / ID")

    for p in papers:
        pmid = p.get_identifier("pmid")
        doi = p.get_identifier("doi")
        ref = (
            f"PMID:{pmid}"
            if (src_norm == "pubmed" and pmid)
            else (doi or (f"PMID:{pmid}" if pmid else p.get_identifier("openalex_id") or p.id))
        )
        table.add_row(
            str(p.publication_year or "-"),
            str(p.citation_count if p.citation_count is not None else "-"),
            "yes" if p.is_oa else "no",
            "yes" if p.abstract else "no",
            p.title,
            ref,
        )
    console.print(table)
