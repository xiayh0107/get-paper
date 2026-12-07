"""`get-paper lookup` command: standalone PubMed PMID fetch & verified citation formatter."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any

import typer

from get_paper.cli.common import (
    EXIT_NETWORK,
    EXIT_QUOTA,
    EXIT_VALIDATION,
    console,
    emit_json,
    fail_cli,
    make_pubmed_connector,
)
from get_paper.config import CONFIG_FILENAME, load_config
from get_paper.connectors.pubmed import normalize_pmid
from get_paper.scheduler.rate_limiter import QuotaExceededError


def format_pubmed_records(records: list[dict[str, Any]], fmt: str) -> str:
    if fmt == "md":
        if not records:
            return "_No results._\n"
        lines = [
            "| PMID | Year | First Author | Title | Journal | DOI |",
            "| :--- | :---: | :--- | :--- | :--- | :--- |",
        ]
        for r in records:
            pmid = r.get("pmid", "")
            title = (r.get("title") or "").replace("|", "\\|")
            lines.append(
                f"| [{pmid}](https://pubmed.ncbi.nlm.nih.gov/{pmid}/) "
                f"| {r.get('year') or ''} "
                f"| {r.get('first_author') or ''} "
                f"| {title} "
                f"| {r.get('journal') or ''} "
                f"| {r.get('doi') or ''} |"
            )
        return "\n".join(lines) + "\n"

    if fmt == "bibtex":
        chunks: list[str] = []
        for r in records:
            pmid = r.get("pmid", "")
            first = (
                r.get("first_author", "").split()[0].lower() if r.get("first_author") else "anon"
            )
            year = str(r.get("year") or "nd")
            citekey = f"{first}{year}_pmid{pmid}"
            author_names = [
                a.get("short_name") or a.get("display_name") or ""
                for a in (r.get("authors") or [])
                if isinstance(a, dict)
            ]
            authors_str = " and ".join(n for n in author_names if n) or "Unknown"
            title = (r.get("title") or "").replace("{", "\\{").replace("}", "\\}")
            fields = [
                f"  author      = {{{authors_str}}}",
                f"  title       = {{{title}}}",
                f"  journal     = {{{r.get('journal') or ''}}}",
                f"  year        = {{{year}}}",
                f"  pmid        = {{{pmid}}}",
            ]
            if r.get("doi"):
                fields.append(f"  doi         = {{{r['doi']}}}")
            if r.get("pmcid"):
                fields.append(f"  pmcid       = {{{r['pmcid']}}}")
            fields.append("  verified    = {true}")
            fields.append("  verified_by = {pubmed-eutils}")
            fields.append(f"  verified_on = {{{(r.get('fetched_at') or '')[:10]}}}")
            chunks.append("@article{" + citekey + ",\n" + ",\n".join(fields) + "\n}")
        return "\n\n".join(chunks) + ("\n" if chunks else "")

    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            ["pmid", "year", "first_author", "title", "journal", "doi", "pmcid", "pub_types"]
        )
        for r in records:
            writer.writerow(
                [
                    r.get("pmid", ""),
                    r.get("year") or "",
                    r.get("first_author") or "",
                    r.get("title") or "",
                    r.get("journal") or "",
                    r.get("doi") or "",
                    r.get("pmcid") or "",
                    "; ".join(r.get("pub_types") or []),
                ]
            )
        return buf.getvalue()

    # plain text (MEDLINE-like)
    lines = []
    for r in records:
        lines.append(f"PMID: {r.get('pmid', '')}")
        lines.append(f"Title: {r.get('title', '')}")
        names = [
            a.get("display_name") or a.get("short_name") or ""
            for a in (r.get("authors") or [])
            if isinstance(a, dict)
        ]
        lines.append(f"Authors: {', '.join(n for n in names if n)}")
        lines.append(f"Journal: {r.get('journal') or ''} ({r.get('year') or ''})")
        if r.get("doi"):
            lines.append(f"DOI: {r['doi']}")
        if r.get("pmcid"):
            lines.append(f"PMCID: {r['pmcid']}")
        if r.get("abstract"):
            lines.append(f"Abstract: {r['abstract']}")
        lines.append("")
    return "\n".join(lines)


def lookup_command(
    pmids: list[str] = typer.Argument(..., help="One or more PubMed PMIDs to fetch and verify."),
    fmt: str = typer.Option(
        "text",
        "--format",
        "-f",
        help="Output format when not using --json: text | md | bibtex | csv.",
    ),
    output: Path | None = typer.Option(None, "--output", "-o", help="Optional output file path."),
    no_cache: bool = typer.Option(False, "--no-cache", help="Force fresh fetch from NCBI PubMed."),
    project_dir: Path | None = typer.Option(
        None,
        "--project-dir",
        "-C",
        help="Optional project directory for cache/config lookup.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Fetch verified PubMed metadata & abstracts by PMID and flag unresolved/fabricated IDs."""
    fmt_norm = fmt.lower().strip()
    if fmt_norm not in ("text", "md", "bibtex", "csv", "json"):
        fail_cli(
            f"Unsupported format '{fmt}'. Choose from: text, md, bibtex, csv, json.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    cleaned_pmids: list[str] = []
    invalid_inputs: list[str] = []
    for raw in pmids:
        for tok in raw.replace(",", " ").split():
            norm = normalize_pmid(tok)
            if norm:
                cleaned_pmids.append(norm)
            elif tok.strip():
                invalid_inputs.append(tok.strip())

    if not cleaned_pmids:
        fail_cli(
            f"No valid numeric PMIDs supplied (invalid: {invalid_inputs}).",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    resolved_dir = project_dir.resolve() if project_dir is not None else None
    cfg = (
        load_config(resolved_dir)
        if (resolved_dir is not None and (resolved_dir / CONFIG_FILENAME).exists())
        else None
    )

    try:
        with make_pubmed_connector(
            resolved_dir if cfg else None,
            cfg,
            no_cache=no_cache,
            as_json=json_output,
        ) as pm_conn:
            records, reqs, hits = pm_conn.fetch_raw_by_pmids(cleaned_pmids, force_refresh=no_cache)
    except typer.Exit:
        raise
    except QuotaExceededError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_QUOTA)
    except Exception as exc:
        fail_cli(f"PubMed lookup failed: {exc}", as_json=json_output, code=EXIT_NETWORK)

    found_set = {r["pmid"] for r in records}
    missing = [p for p in cleaned_pmids if p not in found_set]
    all_missing = missing + invalid_inputs

    payload = {
        "ok": len(all_missing) == 0,
        "requested": len(cleaned_pmids),
        "found": len(records),
        "missing_pmids": all_missing,
        "http_requests": reqs,
        "cache_hits": hits,
        "records": records,
    }

    if json_output or fmt_norm == "json":
        if output is not None:
            import json

            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
        emit_json(payload)
    else:
        rendered = format_pubmed_records(records, fmt_norm)
        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(rendered, encoding="utf-8")
            console.print(f"[bold green]Wrote[/bold green] {output} ({len(records)} record(s))")
        else:
            typer.echo(rendered, nl=False)
        if all_missing:
            console.print(
                f"[bold red]WARNING:[/bold red] {len(all_missing)} PMID(s) unresolved (possible fabrication): "
                + ", ".join(all_missing)
            )

    if all_missing:
        raise typer.Exit(code=EXIT_VALIDATION)
