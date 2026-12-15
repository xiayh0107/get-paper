"""`get-paper lookup` command: standalone universal paper metadata & citation lookup.

Supports PMIDs (with full NCBI provenance verification & fabrication detection), DOIs, arXiv IDs,
PMCIDs, OpenAlex W-IDs, and exact/fuzzy `--title` queries — zero workspace required.
"""

from __future__ import annotations

import csv
import io
import json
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
    make_arxiv_connector,
    make_openalex_connector,
    make_pubmed_connector,
    make_s2_connector,
)
from get_paper.config import CONFIG_FILENAME, load_config
from get_paper.connectors.arxiv import extract_arxiv_id_from_paper
from get_paper.connectors.pubmed import normalize_pmid
from get_paper.db.repository import generate_base_citekey
from get_paper.exporters.bibtex import format_bibtex_entry
from get_paper.models import PaperRecord, utc_now_iso
from get_paper.pipelines.add import (
    classify_ref,
    merge_paper_records,
    resolve_ref_across_sources,
    resolve_title_across_sources,
)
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


def _paper_to_lookup_dict(paper: PaperRecord, sources: list[str]) -> dict[str, Any]:
    ck = paper.citekey or generate_base_citekey(paper)
    authors = [a.display_name for a in sorted(paper.authors, key=lambda x: x.author_order)]
    return {
        "id": paper.id,
        "citekey": ck,
        "title": paper.title,
        "year": paper.publication_year,
        "authors": authors,
        "first_author": authors[0] if authors else "",
        "journal": paper.source_title,
        "document_type": paper.document_type,
        "citation_count": paper.citation_count,
        "doi": paper.get_identifier("doi"),
        "arxiv_id": extract_arxiv_id_from_paper(paper),
        "pmid": paper.get_identifier("pmid"),
        "pmcid": paper.get_identifier("pmcid"),
        "openalex_id": paper.get_identifier("openalex_id"),
        "is_oa": paper.is_oa,
        "oa_status": paper.oa_status,
        "oa_url": paper.oa_url,
        "abstract": paper.abstract,
        "sources": sources,
        "verified": True,
        "fetched_at": utc_now_iso(),
    }


def format_universal_records(papers: list[tuple[PaperRecord, list[str]]], fmt: str) -> str:
    if fmt == "md":
        if not papers:
            return "_No results._\n"
        lines = [
            "| ID | Year | First Author | Title | Venue | OA |",
            "| :--- | :---: | :--- | :--- | :--- | :---: |",
        ]
        for p, _ in papers:
            ident = (
                p.get_identifier("doi")
                or (
                    f"arXiv:{extract_arxiv_id_from_paper(p)}"
                    if extract_arxiv_id_from_paper(p)
                    else None
                )
                or (f"PMID:{p.get_identifier('pmid')}" if p.get_identifier("pmid") else None)
                or p.id
            )
            first = p.authors[0].display_name if p.authors else ""
            title = p.title.replace("|", "\\|")
            lines.append(
                f"| `{ident}` | {p.publication_year or ''} | {first} | {title} "
                f"| {p.source_title or ''} | {'yes' if p.is_oa else 'no'} |"
            )
        return "\n".join(lines) + "\n"

    if fmt == "bibtex":
        chunks: list[str] = []
        for p, _ in papers:
            p_ck = p if p.citekey else p.model_copy(update={"citekey": generate_base_citekey(p)})
            chunks.append(format_bibtex_entry(p_ck))
        return "\n\n".join(chunks) + ("\n" if chunks else "")

    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "citekey",
                "year",
                "first_author",
                "title",
                "venue",
                "doi",
                "arxiv_id",
                "pmid",
                "pmcid",
                "oa_url",
            ]
        )
        for p, _ in papers:
            ck = p.citekey or generate_base_citekey(p)
            first = p.authors[0].display_name if p.authors else ""
            writer.writerow(
                [
                    ck,
                    p.publication_year or "",
                    first,
                    p.title,
                    p.source_title or "",
                    p.get_identifier("doi") or "",
                    extract_arxiv_id_from_paper(p) or "",
                    p.get_identifier("pmid") or "",
                    p.get_identifier("pmcid") or "",
                    p.oa_url or "",
                ]
            )
        return buf.getvalue()

    lines = []
    for p, sources in papers:
        lines.append(f"Title: {p.title}")
        if p.authors:
            lines.append(
                "Authors: "
                + ", ".join(a.display_name for a in sorted(p.authors, key=lambda x: x.author_order))
            )
        lines.append(f"Venue: {p.source_title or ''} ({p.publication_year or ''})")
        if p.get_identifier("doi"):
            lines.append(f"DOI: {p.get_identifier('doi')}")
        if extract_arxiv_id_from_paper(p):
            lines.append(f"arXiv: {extract_arxiv_id_from_paper(p)}")
        if p.get_identifier("pmid"):
            lines.append(f"PMID: {p.get_identifier('pmid')}")
        if p.get_identifier("pmcid"):
            lines.append(f"PMCID: {p.get_identifier('pmcid')}")
        if p.oa_url:
            lines.append(f"OA URL: {p.oa_url}")
        if sources:
            lines.append(f"Sources: {', '.join(sources)}")
        if p.abstract:
            lines.append(f"Abstract: {p.abstract}")
        lines.append("")
    return "\n".join(lines)


def lookup_command(
    refs: list[str] | None = typer.Argument(
        None,
        help="One or more PMIDs, DOIs, arXiv IDs (e.g. 1706.03762), PMCIDs, or OpenAlex W-IDs.",
    ),
    title: list[str] | None = typer.Option(
        None,
        "--title",
        "-t",
        help="Resolve paper(s) by exact/near-exact title (repeatable).",
    ),
    fmt: str = typer.Option(
        "text",
        "--format",
        "-f",
        help="Output format when not using --json: text | md | bibtex | csv.",
    ),
    output: Path | None = typer.Option(None, "--output", "-o", help="Optional output file path."),
    no_cache: bool = typer.Option(False, "--no-cache", help="Force fresh fetch from remote APIs."),
    project_dir: Path | None = typer.Option(
        None,
        "--project-dir",
        "-C",
        help="Optional project directory for cache/config lookup.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Fetch verified metadata & abstracts by PMID, DOI, arXiv ID, PMCID, OpenAlex ID, or --title."""
    fmt_norm = fmt.lower().strip()
    if fmt_norm not in ("text", "md", "bibtex", "csv", "json"):
        fail_cli(
            f"Unsupported format '{fmt}'. Choose from: text, md, bibtex, csv, json.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    raw_tokens: list[str] = []
    for raw in refs or []:
        for tok in raw.replace(",", " ").split():
            if tok.strip():
                raw_tokens.append(tok.strip())
    cleaned_titles = [t.strip() for t in (title or []) if t and t.strip()]

    if not raw_tokens and not cleaned_titles:
        fail_cli(
            "Provide at least one PMID/DOI/arXiv ID/PMCID/OpenAlex ID or `--title`.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    resolved_dir = project_dir.resolve() if project_dir is not None else None
    cfg = (
        load_config(resolved_dir)
        if (resolved_dir is not None and (resolved_dir / CONFIG_FILENAME).exists())
        else None
    )

    # Fast, 100% backwards-compatible PubMed-only path when all inputs are numeric PMIDs (or invalid PMID tokens)
    classified = [classify_ref(tok) for tok in raw_tokens]
    is_pure_pubmed = (
        not cleaned_titles
        and bool(classified)
        and all(
            kind == "pmid" or (kind == "unknown" and tok.isdigit())
            for (kind, _), tok in zip(classified, raw_tokens, strict=True)
        )
    )

    if is_pure_pubmed:
        cleaned_pmids: list[str] = []
        invalid_inputs: list[str] = []
        for tok in raw_tokens:
            norm = normalize_pmid(tok)
            if norm:
                cleaned_pmids.append(norm)
            else:
                invalid_inputs.append(tok)

        if not cleaned_pmids:
            fail_cli(
                f"No valid numeric PMIDs supplied (invalid: {invalid_inputs}).",
                as_json=json_output,
                code=EXIT_VALIDATION,
            )

        try:
            with make_pubmed_connector(
                resolved_dir if cfg else None,
                cfg,
                no_cache=no_cache,
                as_json=json_output,
            ) as pm_conn:
                records, reqs, hits = pm_conn.fetch_raw_by_pmids(
                    cleaned_pmids, force_refresh=no_cache
                )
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
            "missing": all_missing,
            "http_requests": reqs,
            "cache_hits": hits,
            "records": records,
        }

        if json_output or fmt_norm == "json":
            if output is not None:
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
        return

    # Universal multi-source lookup path (DOI, arXiv ID, PMID, PMCID, OpenAlex ID, --title)
    resolved_papers: list[tuple[PaperRecord, list[str]]] = []
    missing_refs: list[str] = []

    try:
        with (
            make_openalex_connector(
                resolved_dir if cfg else None, cfg, no_cache=no_cache, as_json=json_output
            ) as oa_conn,
            make_pubmed_connector(
                resolved_dir if cfg else None, cfg, no_cache=no_cache, as_json=json_output
            ) as pm_conn,
            make_arxiv_connector(resolved_dir if cfg else None, cfg, no_cache=no_cache) as ax_conn,
            make_s2_connector(
                resolved_dir if cfg else None, cfg, no_cache=no_cache, as_json=json_output
            ) as s2_conn,
        ):
            for tok in raw_tokens:
                _, val, matched, sources = resolve_ref_across_sources(
                    tok,
                    openalex=oa_conn,
                    pubmed=pm_conn,
                    arxiv=ax_conn,
                    s2=s2_conn,
                )
                if not matched:
                    missing_refs.append(val or tok)
                    continue
                merged = matched[0]
                for extra in matched[1:]:
                    merged = merge_paper_records(merged, extra)
                resolved_papers.append((merged, sources))

            for title_q in cleaned_titles:
                rec, sources = resolve_title_across_sources(
                    title_q,
                    openalex=oa_conn,
                    s2=s2_conn,
                    arxiv=ax_conn,
                    mailto=oa_conn.mailto,
                )
                if rec is None:
                    missing_refs.append(title_q)
                    continue
                resolved_papers.append((rec, sources))
    except typer.Exit:
        raise
    except QuotaExceededError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_QUOTA)
    except Exception as exc:
        fail_cli(f"Lookup failed: {exc}", as_json=json_output, code=EXIT_NETWORK)

    records_out = [_paper_to_lookup_dict(p, srcs) for p, srcs in resolved_papers]
    payload = {
        "ok": len(missing_refs) == 0,
        "requested": len(raw_tokens) + len(cleaned_titles),
        "found": len(records_out),
        "missing": missing_refs,
        "missing_pmids": [m for m in missing_refs if m.isdigit()],
        "records": records_out,
    }

    if json_output or fmt_norm == "json":
        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
        emit_json(payload)
    else:
        rendered = format_universal_records(resolved_papers, fmt_norm)
        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(rendered, encoding="utf-8")
            console.print(f"[bold green]Wrote[/bold green] {output} ({len(records_out)} record(s))")
        else:
            typer.echo(rendered, nl=False)
        if missing_refs:
            console.print(
                f"[bold red]WARNING:[/bold red] {len(missing_refs)} reference(s) unresolved: "
                + ", ".join(missing_refs)
            )

    if missing_refs:
        raise typer.Exit(code=EXIT_VALIDATION)
