"""`get-paper grab` command: zero-workspace one-shot paper resolver & legal OA PDF downloader."""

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
    make_arxiv_connector,
    make_openalex_connector,
    make_pubmed_connector,
    make_s2_connector,
    make_unpaywall_resolver,
)
from get_paper.pipelines.add import parse_paper_refs_from_text
from get_paper.pipelines.grab import run_grab_pipeline
from get_paper.scheduler.rate_limiter import QuotaExceededError


def grab_command(
    refs: list[str] | None = typer.Argument(
        None,
        help="One or more DOIs, arXiv IDs (e.g. 1706.03762), PMIDs, PMCIDs, OpenAlex IDs, or URLs.",
    ),
    title: list[str] | None = typer.Option(
        None,
        "--title",
        "-t",
        help="Resolve paper(s) by title (repeatable; guarded by >=0.85 similarity).",
    ),
    file: Path | None = typer.Option(
        None,
        "--file",
        "-f",
        help="Extract DOIs, arXiv IDs, PMIDs, and OpenAlex IDs from a text/MD/HTML/BibTeX file.",
    ),
    query: str | None = typer.Option(
        None,
        "--query",
        "-q",
        help="Search and download top matching papers directly (zero workspace required).",
    ),
    source: str = typer.Option(
        "arxiv",
        "--source",
        "-s",
        help="Search source when using --query / --category: arxiv | openalex | pubmed | s2.",
    ),
    category: list[str] | None = typer.Option(
        None,
        "--category",
        help="arXiv subject category filter (repeatable, e.g. --category cs.AI --category q-bio.GN).",
    ),
    author: str | None = typer.Option(
        None,
        "--author",
        help="Optional author filter for arXiv search mode.",
    ),
    since: int | None = typer.Option(None, "--since", help="Start publication year (inclusive)."),
    until: int | None = typer.Option(None, "--until", help="End publication year (inclusive)."),
    since_days: int | None = typer.Option(
        None,
        "--since-days",
        min=1,
        max=3650,
        help="Restrict arXiv search to papers submitted within the last N days.",
    ),
    sort: str = typer.Option(
        "submitted",
        "--sort",
        help="Sort order for arXiv search mode: submitted | relevance | updated.",
    ),
    limit: int = typer.Option(
        10,
        "--limit",
        "-n",
        min=1,
        max=100,
        help="Maximum papers to grab in --query search mode.",
    ),
    out: Path = typer.Option(
        Path("./papers"),
        "--out",
        "-o",
        help="Output directory for verified PDFs, meta.json, and references.bib.",
    ),
    no_pdf: bool = typer.Option(
        False,
        "--no-pdf",
        help="Export metadata (`meta.json`) and `references.bib` only without downloading PDFs.",
    ),
    include_latex: bool = typer.Option(
        False,
        "--include-latex",
        help="Also download arXiv LaTeX source archives (`<citekey>_src.tar.gz`) when available.",
    ),
    include_si: bool = typer.Option(
        False,
        "--include-si",
        help=(
            "Also download publicly accessible supplementary materials into `suppl/<citekey>/` "
            "(Nature/Springer ESM, Elsevier open CDN, Europe PMC)."
        ),
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Re-download PDFs even if already present in `--out`.",
    ),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass local API metadata cache."),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Resolve metadata and preview planned OA sources without downloading PDFs or writing files.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """One-shot zero-workspace paper downloader: legal OA PDFs + meta.json + references.bib (zero PDF parsing)."""
    src_norm = source.lower().strip()
    if src_norm not in ("arxiv", "openalex", "pubmed", "s2", "semantic_scholar"):
        fail_cli(
            f"Unsupported search source '{source}'. Choose from: arxiv, openalex, pubmed, s2.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    collected_refs: list[str] = list(refs or [])
    if file is not None:
        fpath = file.expanduser().resolve()
        if not fpath.is_file():
            fail_cli(
                f"Reference file not found: {fpath}", as_json=json_output, code=EXIT_VALIDATION
            )
        collected_refs.extend(
            parse_paper_refs_from_text(fpath.read_text(encoding="utf-8", errors="ignore"))
        )

    has_query_mode = bool(
        (query and query.strip()) or (src_norm == "arxiv" and (category or author))
    )
    if not collected_refs and not title and not has_query_mode:
        fail_cli(
            "Provide at least one DOI/arXiv ID/PMID argument, `--title`, `--file`, or `--query`.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    try:
        with (
            make_openalex_connector(None, None, no_cache=no_cache, as_json=json_output) as oa_conn,
            make_pubmed_connector(None, None, no_cache=no_cache, as_json=json_output) as pm_conn,
            make_arxiv_connector(None, None, no_cache=no_cache) as ax_conn,
            make_s2_connector(None, None, no_cache=no_cache, as_json=json_output) as s2_conn,
            make_unpaywall_resolver(None, None, no_cache=no_cache, as_json=json_output) as uw_res,
        ):
            outcome = run_grab_pipeline(
                out_dir=out,
                refs=collected_refs,
                titles=title,
                query=query,
                search_source=src_norm,
                categories=category,
                author=author,
                since=since,
                until=until,
                since_days=since_days,
                sort=sort,
                limit=limit,
                download_pdf=not no_pdf,
                include_latex=include_latex,
                include_si=include_si,
                force=force,
                dry_run=dry_run,
                openalex=oa_conn,
                pubmed=pm_conn,
                arxiv=ax_conn,
                s2=s2_conn,
                unpaywall=uw_res,
            )
    except typer.Exit:
        raise
    except QuotaExceededError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_QUOTA)
    except Exception as exc:
        fail_cli(f"Grab failed: {exc}", as_json=json_output, code=EXIT_NETWORK)

    payload = {
        "ok": True,
        "dry_run": dry_run,
        "out_dir": str(outcome.out_dir),
        "metrics": {
            "total": len(outcome.items),
            "downloaded": outcome.downloaded_count,
            "cached": outcome.cached_count,
            "metadata_only": outcome.metadata_only_count,
            "blocked": outcome.blocked_count,
            "not_found": outcome.not_found_count,
            "latex_downloaded": outcome.latex_count,
            "si_files_downloaded": outcome.si_files_count,
        },
        "warnings": outcome.warnings,
        "artifacts": {
            "meta_json": str(outcome.meta_json_path) if outcome.meta_json_path else None,
            "bibtex": str(outcome.bibtex_path) if outcome.bibtex_path else None,
        },
        "items": [
            {
                "ref": it.ref,
                "status": it.status,
                "citekey": it.citekey,
                "title": it.title,
                "year": it.year,
                "doi": it.doi,
                "arxiv_id": it.arxiv_id,
                "pmid": it.pmid,
                "pmcid": it.pmcid,
                "oa_source": it.oa_source,
                "pdf_url": it.pdf_url,
                "pdf_path": it.pdf_path,
                "pdf_sha256": it.pdf_sha256,
                "pdf_bytes": it.pdf_bytes,
                "latex_path": it.latex_path,
                "si_status": it.si_status,
                "supplements": it.supplements,
                "external_links": it.external_links,
                "sources": it.sources_used,
                "note": it.note,
            }
            for it in outcome.items
        ],
    }

    if json_output:
        emit_json(payload)
        return

    verb = "Dry-run preview" if dry_run else "Grab complete"
    console.print(f"[bold green]{verb}[/bold green] → {outcome.out_dir}")
    console.print(
        f"  Downloaded: {outcome.downloaded_count} | Cached: {outcome.cached_count} | "
        f"Metadata-only: {outcome.metadata_only_count} | Blocked: {outcome.blocked_count} | "
        f"Not found: {outcome.not_found_count}"
        + (f" | Supplements: {outcome.si_files_count}" if include_si else "")
    )
    if outcome.meta_json_path:
        console.print(f"  Metadata: {outcome.meta_json_path}")
    if outcome.bibtex_path:
        console.print(f"  BibTeX:   {outcome.bibtex_path}")
    for w in outcome.warnings:
        console.print(f"  [yellow]Warning:[/yellow] {w}")

    if outcome.items:
        table = Table(show_header=True, header_style="bold")
        table.add_column("Citekey")
        table.add_column("Status")
        table.add_column("OA Source")
        table.add_column("ID")
        table.add_column("Title")
        for it in outcome.items:
            ident = it.arxiv_id or it.doi or (f"PMID:{it.pmid}" if it.pmid else it.ref)
            table.add_row(
                it.citekey or "-",
                it.status,
                it.oa_source,
                str(ident)[:32],
                (it.title or it.ref)[:60],
            )
        console.print(table)
