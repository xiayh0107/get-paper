"""`get-paper audit`, `get-paper review verify`, and `get-paper dedup` commands."""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.table import Table

from get_paper.cli.common import (
    EXIT_VALIDATION,
    console,
    emit_json,
    fail_cli,
    load_project_config,
    make_pubmed_connector,
)
from get_paper.config import CONFIG_FILENAME, load_config
from get_paper.db.repository import Repository
from get_paper.pipelines.audit import build_audit_report, verify_review_markdown
from get_paper.pipelines.verify import (
    audit_bibliography_refs,
    parse_reference_input,
    verify_claim,
)

review_app = typer.Typer(
    help="Citation-grounded review verification tools (anti-hallucination checks).",
    no_args_is_help=True,
)

dedup_app = typer.Typer(
    help="Inspect and resolve fuzzy duplicate candidates (P4/P5 human review queue).",
    no_args_is_help=True,
)


def audit_command(
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Display full transparency report: corpus gaps, runs, API usage, extractions, and dedup queue."""
    resolved_dir = project_dir.resolve()
    config = load_project_config(resolved_dir, as_json=json_output)

    with Repository.for_project(resolved_dir) as repo:
        report = build_audit_report(repo, config)

    if json_output:
        emit_json({"ok": True, **report})
        return

    corpus = report["corpus"]
    ft = report["full_text"]
    ext = report["extractions"]
    dedup = report["deduplication"]
    console.print(f"[bold]Audit Report — {report['project']}[/bold] (`{report['config_hash']}`)")
    console.print(
        f"  Corpus:      {corpus['total_papers']} papers | {corpus['open_access_papers']} OA | "
        f"{corpus['missing_abstract_papers']} missing abstract | {corpus['citation_edges']} citation edges"
    )
    console.print(
        f"  Full text:   {ft['fetched']} fetched | {ft['entitlement_denied']} entitlement-denied | "
        f"{ft['policy_restricted']} policy-restricted"
    )
    console.print(
        f"  Extractions: {ext['total_extracted_papers']} extracted | "
        f"{ext['human_reviewed']} human-reviewed | "
        f"{len(ext['low_confidence_unreviewed'])} low-confidence unreviewed"
    )
    console.print(f"  Dedup queue: {dedup['pending_review_count']} candidate(s) needing review")
    console.print(
        f"  Policy:      use_case={report['policy_profile']['use_case']}, "
        f"public_display={report['policy_profile']['public_display']}, "
        f"mining={report['policy_profile']['allow_full_text_mining']}"
    )

    if report["recent_runs"]:
        table = Table(title="Recent Runs", show_header=True)
        table.add_column("Run ID")
        table.add_column("Type")
        table.add_column("Status")
        table.add_column("Started")
        table.add_column("Warn/Err", justify="right")
        for r in report["recent_runs"][:8]:
            table.add_row(
                r["id"],
                r["run_type"],
                r["status"],
                r["started_at"],
                f"{r['warnings_count']}/{r['errors_count']}",
            )
        console.print(table)


@review_app.command("verify")
def review_verify(
    markdown_file: Path = typer.Argument(
        ..., help="Markdown draft (e.g. outputs/related_work_draft.md)."
    ),
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Verify every citation in a Markdown draft exists in papers.sqlite and report human-review backing."""
    resolved_dir = project_dir.resolve()
    load_project_config(resolved_dir, as_json=json_output)

    try:
        with Repository.for_project(resolved_dir) as repo:
            outcome = verify_review_markdown(repo, markdown_file.resolve())
    except FileNotFoundError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    payload = {
        "ok": outcome.passed,
        "markdown_path": outcome.markdown_path,
        "total_references": outcome.total_references,
        "verified_human_reviewed": outcome.verified_human_reviewed,
        "verified_machine_only": outcome.verified_machine_only,
        "verified_unextracted": outcome.verified_unextracted,
        "unresolved": outcome.unresolved,
        "items": [
            {
                "reference": i.reference,
                "kind": i.kind,
                "status": i.status,
                "paper_id": i.paper_id,
                "citekey": i.citekey,
                "title": i.title,
            }
            for i in outcome.items
        ],
    }

    if json_output:
        emit_json(payload)
    else:
        status_str = (
            "[bold green]PASSED[/bold green]" if outcome.passed else "[bold red]FAILED[/bold red]"
        )
        console.print(f"Citation Verification {status_str}: {outcome.markdown_path}")
        console.print(
            f"  Total refs: {outcome.total_references} | "
            f"Human-reviewed: {outcome.verified_human_reviewed} | "
            f"Machine-only: {outcome.verified_machine_only} | "
            f"Unextracted: {outcome.verified_unextracted} | "
            f"Unresolved: {len(outcome.unresolved)}"
        )
        for bad in outcome.unresolved:
            console.print(f"  [red]Unresolved citation:[/red] {bad}")

    if not outcome.passed:
        raise typer.Exit(code=EXIT_VALIDATION)


@review_app.command("refs")
def review_refs(
    input_file: Path | None = typer.Argument(
        None,
        help="Bibliography file to audit (.bib, .json, or plain text containing PMIDs).",
    ),
    pmids: list[str] | None = typer.Option(
        None,
        "--pmids",
        help="Inline PMID(s) to audit directly against NCBI PubMed (repeatable or comma-separated).",
    ),
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Optional path to write the JSON audit report."
    ),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass local PubMed cache."),
    project_dir: Path | None = typer.Option(
        None,
        "--project-dir",
        "-C",
        help="Optional project directory for cache/config lookup.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Audit a bibliography (.bib/.json) or PMID list against NCBI PubMed to catch fabricated or mismatched refs."""
    entries: list[dict[str, str]] = []
    if pmids:
        for raw in pmids:
            for tok in raw.replace(",", " ").split():
                t = tok.strip()
                if t:
                    entries.append({"citekey": t, "pmid": t})
    elif input_file is not None:
        try:
            entries = parse_reference_input(input_file.resolve())
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)
    else:
        fail_cli(
            "Provide either an input bibliography file or `--pmids <pmid>`.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    resolved_dir = project_dir.resolve() if project_dir is not None else None
    cfg = (
        load_config(resolved_dir)
        if (resolved_dir is not None and (resolved_dir / CONFIG_FILENAME).exists())
        else None
    )

    with make_pubmed_connector(
        resolved_dir if cfg else None,
        cfg,
        no_cache=no_cache,
        as_json=json_output,
    ) as pm_conn:
        report = audit_bibliography_refs(entries, pm_conn, force_refresh=no_cache)

    summary = report["summary"]
    payload = {"ok": bool(summary["submission_safe"]), **report}
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

    if json_output:
        emit_json(payload)
    else:
        badge = (
            "[bold green]SUBMISSION SAFE[/bold green]"
            if summary["submission_safe"]
            else "[bold red]ISSUES FOUND[/bold red]"
        )
        console.print(f"PubMed Reference Audit {badge}")
        console.print(
            f"  Total: {summary['n_total']} | Verified: {summary['n_verified']} | "
            f"Mismatch: {summary['n_mismatch']} | Fabricated: {summary['n_fabricated']} | "
            f"No PMID: {summary['n_no_pmid']} | Errors: {summary['n_error']}"
        )
        for rec in report["records"]:
            st = rec["status"]
            if st != "VERIFIED":
                detail = ", ".join(rec.get("mismatches", [])) or rec.get("reason", "")
                console.print(
                    f"  [yellow]{st}[/yellow] `{rec.get('citekey') or rec.get('pmid_input')}`: {detail}"
                )

    if not summary["submission_safe"]:
        raise typer.Exit(code=EXIT_VALIDATION)


@review_app.command("claim")
def review_claim(
    ref: str | None = typer.Option(
        None,
        "--ref",
        "--pmid",
        "-r",
        help="Paper reference to check against (PMID, citekey, DOI, or paper_id).",
    ),
    claim: str = typer.Option(
        ...,
        "--claim",
        "-c",
        help="Specific factual or numerical claim attributed to the cited paper.",
    ),
    project_dir: Path | None = typer.Option(
        None,
        "--project-dir",
        "-C",
        help="Optional project directory containing data/papers.sqlite & data/fulltext/.",
    ),
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Optional path to write the JSON verdict."
    ),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass local PubMed cache."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Verify whether a factual/numerical claim is supported by a paper's abstract or fetched full text."""
    if not ref or not ref.strip():
        fail_cli("Provide `--ref <pmid-or-citekey>` (or `--pmid <pmid>`).", as_json=json_output)

    resolved_dir = project_dir.resolve() if project_dir is not None else Path.cwd().resolve()
    has_proj = (resolved_dir / CONFIG_FILENAME).exists() and (
        resolved_dir / "data" / "papers.sqlite"
    ).exists()
    cfg = load_config(resolved_dir) if has_proj else None

    with make_pubmed_connector(
        resolved_dir if has_proj else None,
        cfg,
        no_cache=no_cache,
        as_json=json_output,
    ) as pm_conn:
        if has_proj:
            with Repository.for_project(resolved_dir) as repo:
                verdict_data = verify_claim(
                    ref.strip(),
                    claim,
                    repo=repo,
                    project_dir=resolved_dir,
                    pubmed_connector=pm_conn,
                    force_refresh=no_cache,
                )
        else:
            verdict_data = verify_claim(
                ref.strip(),
                claim,
                pubmed_connector=pm_conn,
                force_refresh=no_cache,
            )

    verdict = verdict_data.get("verdict", "NOT_SUPPORTED")
    payload = {"ok": verdict == "SUPPORTED", **verdict_data}
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

    if json_output:
        emit_json(payload)
    else:
        color = {"SUPPORTED": "bold green", "WEAK_SUPPORT": "bold yellow"}.get(verdict, "bold red")
        console.print(
            f"Claim Verification [{color}]{verdict}[/{color}] (`{verdict_data.get('ref')}`, "
            f"checked={verdict_data.get('checked_against', 'abstract')})"
        )
        console.print(f"  Reason: {verdict_data.get('reason', '')}")
        if verdict_data.get("numbers_missing"):
            console.print(
                f"  [red]Numbers missing from text:[/red] {', '.join(verdict_data['numbers_missing'])}"
            )
        if verdict_data.get("abstract_excerpt"):
            console.print(f"  [dim]Excerpt: {verdict_data['abstract_excerpt'][:300]}...[/dim]")

    if verdict != "SUPPORTED":
        raise typer.Exit(code=EXIT_VALIDATION)


@dedup_app.command("list")
def dedup_list(
    status: str = typer.Option(
        "needs_review", "--status", help="Filter status: needs_review | merged | distinct | all."
    ),
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """List fuzzy duplicate candidates awaiting human merge/distinct confirmation."""
    resolved_dir = project_dir.resolve()
    load_project_config(resolved_dir, as_json=json_output)

    with Repository.for_project(resolved_dir) as repo:
        candidates = repo.list_dedup_candidates(status=None if status == "all" else status)
        enriched = []
        for c in candidates:
            pa = repo.get_paper(c.paper_id_a)
            pb = repo.get_paper(c.paper_id_b)
            enriched.append(
                {
                    "id": c.id,
                    "status": c.status,
                    "match_level": c.match_level,
                    "similarity_score": c.similarity_score,
                    "reason": c.reason,
                    "paper_a": {
                        "id": c.paper_id_a,
                        "citekey": pa.citekey if pa else None,
                        "year": pa.publication_year if pa else None,
                        "title": pa.title if pa else "<deleted>",
                    },
                    "paper_b": {
                        "id": c.paper_id_b,
                        "citekey": pb.citekey if pb else None,
                        "year": pb.publication_year if pb else None,
                        "title": pb.title if pb else "<deleted>",
                    },
                }
            )

    if json_output:
        emit_json({"ok": True, "count": len(enriched), "candidates": enriched})
        return

    if not enriched:
        console.print(f"[green]No dedup candidates with status='{status}'.[/green]")
        return

    table = Table(title=f"Dedup Candidates ({status})", show_header=True)
    table.add_column("ID")
    table.add_column("Score", justify="right", width=6)
    table.add_column("Paper A (keep)")
    table.add_column("Paper B (drop on merge)")
    for item in enriched:
        table.add_row(
            item["id"],
            f"{item['similarity_score']:.2f}",
            f"{item['paper_a']['citekey']} ({item['paper_a']['year']}): {item['paper_a']['title']}",
            f"{item['paper_b']['citekey']} ({item['paper_b']['year']}): {item['paper_b']['title']}",
        )
    console.print(table)


@dedup_app.command("merge")
def dedup_merge(
    candidate_id: str = typer.Argument(..., help="Dedup candidate ID from `dedup list`."),
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Merge a confirmed duplicate pair (paper_b into paper_a) preserving all identifiers."""
    resolved_dir = project_dir.resolve()
    load_project_config(resolved_dir, as_json=json_output)

    with Repository.for_project(resolved_dir) as repo:
        ok = repo.resolve_dedup_candidate(candidate_id, "merge")

    if not ok:
        fail_cli(
            f"Dedup candidate '{candidate_id}' not found or could not be merged.",
            as_json=json_output,
        )

    if json_output:
        emit_json({"ok": True, "candidate_id": candidate_id, "action": "merged"})
    else:
        console.print(f"[bold green]Merged[/bold green] duplicate candidate `{candidate_id}`.")


@dedup_app.command("distinct")
def dedup_distinct(
    candidate_id: str = typer.Argument(..., help="Dedup candidate ID from `dedup list`."),
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Mark a candidate pair as distinct papers (will not be merged)."""
    resolved_dir = project_dir.resolve()
    load_project_config(resolved_dir, as_json=json_output)

    with Repository.for_project(resolved_dir) as repo:
        ok = repo.resolve_dedup_candidate(candidate_id, "distinct")

    if not ok:
        fail_cli(f"Dedup candidate '{candidate_id}' not found.", as_json=json_output)

    if json_output:
        emit_json({"ok": True, "candidate_id": candidate_id, "action": "distinct"})
    else:
        console.print(f"[bold green]Marked distinct[/bold green]: `{candidate_id}`.")
