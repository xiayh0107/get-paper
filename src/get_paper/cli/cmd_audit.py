"""`get-paper audit`, `get-paper review verify`, and `get-paper dedup` commands."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.table import Table

from get_paper.cli.common import (
    EXIT_VALIDATION,
    console,
    emit_json,
    fail_cli,
    load_project_config,
)
from get_paper.db.repository import Repository
from get_paper.pipelines.audit import build_audit_report, verify_review_markdown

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
    ext = report["extractions"]
    dedup = report["deduplication"]
    console.print(f"[bold]Audit Report — {report['project']}[/bold] (`{report['config_hash']}`)")
    console.print(
        f"  Corpus:      {corpus['total_papers']} papers | {corpus['open_access_papers']} OA | "
        f"{corpus['missing_abstract_papers']} missing abstract | {corpus['citation_edges']} citation edges"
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
