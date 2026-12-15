"""`get-paper search` command: multi-source exploratory query calibration & remote hit estimation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import typer
from rich.table import Table

from get_paper.cli.common import (
    EXIT_NETWORK,
    EXIT_QUOTA,
    EXIT_VALIDATION,
    console,
    emit_json,
    fail_cli,
    make_arxiv_connector,
    make_openalex_connector,
    make_pubmed_connector,
    make_s2_connector,
)
from get_paper.config import CONFIG_FILENAME, load_config
from get_paper.connectors.arxiv import extract_arxiv_id_from_paper
from get_paper.scheduler.rate_limiter import QuotaExceededError


def search_command(
    query: str = typer.Argument(
        "",
        help="Search query string (OpenAlex Boolean, PubMed MeSH/PICO, arXiv keywords/fields, or S2 query).",
    ),
    source: str = typer.Option(
        "openalex",
        "--source",
        "-s",
        help="Data source: openalex | pubmed | arxiv | s2.",
    ),
    since: int | None = typer.Option(None, "--since", help="Start publication year (inclusive)."),
    until: int | None = typer.Option(None, "--until", help="End publication year (inclusive)."),
    since_days: int | None = typer.Option(
        None,
        "--since-days",
        min=1,
        max=3650,
        help="Restrict results to papers published/submitted in the last N days (arXiv / OpenAlex).",
    ),
    doc_type: list[str] | None = typer.Option(
        None,
        "--type",
        help="Filter by document type (repeatable, e.g. --type article --type review --type rct).",
    ),
    category: list[str] | None = typer.Option(
        None,
        "--category",
        help="arXiv subject category filter (repeatable, e.g. --category cs.AI --category q-bio.GN).",
    ),
    author: str | None = typer.Option(
        None,
        "--author",
        help="Author filter (supported by --source arxiv).",
    ),
    sort: str = typer.Option(
        "relevance",
        "--sort",
        help="Sort order for arXiv search: relevance | submitted | updated.",
    ),
    oa_only: bool = typer.Option(
        False,
        "--oa-only",
        help="Restrict OpenAlex / Semantic Scholar results to Open Access works only.",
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
    """Run an exploratory search against OpenAlex, PubMed, arXiv, or Semantic Scholar."""
    src_norm = source.lower().strip()
    if src_norm == "semantic_scholar":
        src_norm = "s2"
    if src_norm not in ("openalex", "pubmed", "arxiv", "s2"):
        fail_cli(
            f"Unsupported source '{source}'. Available sources: openalex, pubmed, arxiv, s2.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    if not query.strip() and not (src_norm == "arxiv" and (category or author)):
        fail_cli(
            "Provide a non-empty search query (or `--category` / `--author` with `--source arxiv`).",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    resolved_dir = project_dir.resolve()
    cfg = load_config(resolved_dir) if (resolved_dir / CONFIG_FILENAME).exists() else None

    per_page = 1 if dry_run else min(limit, 200)
    try:
        if src_norm == "openalex":
            extra_filters: dict[str, Any] = {}
            if oa_only:
                extra_filters["is_oa"] = True
            if since_days is not None:
                start_date = (datetime.now(UTC) - timedelta(days=since_days)).strftime("%Y-%m-%d")
                extra_filters["from_publication_date"] = start_date
            with make_openalex_connector(
                resolved_dir if cfg else None,
                cfg,
                mailto=mailto,
                no_cache=no_cache,
                as_json=json_output,
            ) as connector:
                batch = connector.search(
                    query,
                    since=since if since_days is None else None,
                    until=until,
                    document_types=doc_type,
                    extra_filters=extra_filters or None,
                    per_page=per_page,
                )
                papers = [] if dry_run else [connector.normalize(r) for r in batch.records[:limit]]
        elif src_norm == "pubmed":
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
        elif src_norm == "arxiv":
            with make_arxiv_connector(
                resolved_dir if cfg else None,
                cfg,
                no_cache=no_cache,
            ) as ax_conn:
                batch = ax_conn.search(
                    query,
                    categories=category,
                    author=author,
                    since=since,
                    until=until,
                    since_days=since_days,
                    sort=sort,
                    per_page=per_page,
                )
                papers = [] if dry_run else [ax_conn.normalize(r) for r in batch.records[:limit]]
        else:
            with make_s2_connector(
                resolved_dir if cfg else None,
                cfg,
                no_cache=no_cache,
                as_json=json_output,
            ) as s2_conn:
                batch = s2_conn.search(
                    query,
                    since=since,
                    until=until,
                    open_access_only=oa_only,
                    per_page=min(per_page, 100),
                )
                papers = [] if dry_run else [s2_conn.normalize(r) for r in batch.records[:limit]]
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
        "since_days": since_days,
        "categories": category or [],
        "author": author,
        "sort": sort,
        "document_types": doc_type or [],
        "dry_run": dry_run,
        "total_remote_hits": batch.total_count,
        "returned": len(papers),
        "cache_hit": batch.cache_hits > 0,
        "samples": [
            {
                "id": p.id,
                "doi": p.get_identifier("doi"),
                "arxiv_id": extract_arxiv_id_from_paper(p),
                "pmid": p.get_identifier("pmid"),
                "pmcid": p.get_identifier("pmcid"),
                "openalex_id": p.get_identifier("openalex_id"),
                "title": p.title,
                "publication_year": p.publication_year,
                "source_title": p.source_title,
                "document_type": p.document_type,
                "citation_count": p.citation_count,
                "is_oa": p.is_oa,
                "oa_url": p.oa_url,
                "has_abstract": bool(p.abstract),
                "first_author": p.authors[0].display_name if p.authors else None,
            }
            for p in papers
        ],
    }

    if json_output:
        emit_json(payload)
        return

    src_labels = {
        "openalex": "OpenAlex",
        "pubmed": "PubMed",
        "arxiv": "arXiv",
        "s2": "Semantic Scholar",
    }
    src_label = src_labels[src_norm]
    console.print(
        f"[bold]{src_label} Query:[/bold] `{query or ','.join(category or [])}` — "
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
    table.add_column("arXiv / PMID / DOI / ID")

    for p in papers:
        pmid = p.get_identifier("pmid")
        doi = p.get_identifier("doi")
        arxiv_id = extract_arxiv_id_from_paper(p)
        ref = (
            f"arXiv:{arxiv_id}"
            if (src_norm == "arxiv" and arxiv_id)
            else (
                f"PMID:{pmid}"
                if (src_norm == "pubmed" and pmid)
                else (
                    doi
                    or (f"arXiv:{arxiv_id}" if arxiv_id else None)
                    or (f"PMID:{pmid}" if pmid else None)
                    or p.get_identifier("openalex_id")
                    or p.id
                )
            )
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
