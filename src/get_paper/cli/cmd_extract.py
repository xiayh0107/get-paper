"""`get-paper extract` subcommands: prepare, apply, import-csv, status."""

from __future__ import annotations

import json
import sys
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
from get_paper.pipelines.extraction import (
    ExtractionValidationError,
    apply_extractions,
    import_review_matrix_csv,
    prepare_extraction_batch,
)

extract_app = typer.Typer(
    help="Zero-LLM-key structured extraction schema gatekeeper and CSV review sync.",
    no_args_is_help=True,
)


@extract_app.command("prepare")
def extract_prepare(
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    tier: str = typer.Option(
        "must_read",
        "--tier",
        help="Queue tier to sample: must_read | skim | check_entitlement | all.",
    ),
    batch_size: int = typer.Option(
        10, "--batch-size", "-n", min=1, max=100, help="Max papers per batch."
    ),
    include_extracted: bool = typer.Option(
        False, "--include-extracted", help="Include papers that already have an extraction."
    ),
    include_full_text: bool = typer.Option(
        False,
        "--include-full-text",
        help="Embed fetched compliant full-text excerpts from data/fulltext/ into the batch JSON.",
    ),
    max_full_text_chars: int = typer.Option(
        24000,
        "--max-full-text-chars",
        min=1000,
        max=200000,
        help="Max characters per paper when --include-full-text is enabled.",
    ),
    schema_name: str = typer.Option(
        "default", "--schema-name", help="Extraction schema namespace."
    ),
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Optional path to write the prepared JSON batch file."
    ),
    json_output: bool = typer.Option(
        True,
        "--json/--summary",
        help="Output full structured batch JSON (default) or brief summary.",
    ),
) -> None:
    """Export queued papers with dynamic JSON Schema and grounding rules for Agent extraction."""
    resolved_dir = project_dir.resolve()
    config = load_project_config(resolved_dir, as_json=json_output)

    with Repository.for_project(resolved_dir) as repo:
        packet = prepare_extraction_batch(
            repo,
            config,
            project_dir=resolved_dir,
            tier=tier,
            batch_size=batch_size,
            include_extracted=include_extracted,
            include_full_text=include_full_text,
            max_full_text_chars=max_full_text_chars,
            schema_name=schema_name,
        )

    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(packet, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if json_output:
        emit_json(packet)
        return

    console.print(
        f"[bold green]Prepared extraction batch[/bold green]: {packet['batch_count']} paper(s) "
        f"(tier=`{tier}`, schema=`{schema_name}`)"
    )
    if output:
        console.print(f"  Written to: {output}")


@extract_app.command("apply")
def extract_apply(
    input_path: str = typer.Option(
        ..., "--input", "-i", help="JSON file path containing extraction item(s), or '-' for stdin."
    ),
    model: str = typer.Option(
        ...,
        "--model",
        "-m",
        help="Agent/model identifier recorded for provenance (e.g. gemini-2.5-pro).",
    ),
    schema_name: str = typer.Option(
        "default", "--schema-name", help="Extraction schema namespace."
    ),
    human: bool = typer.Option(
        False, "--human", help="Mark submitted extractions as reviewed_by_human=1."
    ),
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Validate structured extraction JSON against schema + SQLite grounding and save assets."""
    resolved_dir = project_dir.resolve()
    config = load_project_config(resolved_dir, as_json=json_output)

    try:
        if input_path == "-":
            raw_text = sys.stdin.read()
        else:
            p = Path(input_path)
            if not p.exists():
                fail_cli(f"Input file not found: {p}", as_json=json_output, code=EXIT_VALIDATION)
            raw_text = p.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        fail_cli(f"Invalid JSON input: {exc}", as_json=json_output, code=EXIT_VALIDATION)

    try:
        with Repository.for_project(resolved_dir) as repo:
            outcome = apply_extractions(
                repo,
                config,
                resolved_dir,
                payload,
                model_name=model,
                schema_name=schema_name,
                reviewed_by_human=human,
            )
    except ExtractionValidationError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    resp = {
        "ok": True,
        "saved_count": outcome.saved_count,
        "extraction_ids": outcome.extraction_ids,
        "warnings": outcome.warnings,
        "artifacts": {
            "review_matrix_csv": str(outcome.matrix_csv_path) if outcome.matrix_csv_path else None,
            "claims_json": str(outcome.claims_json_path) if outcome.claims_json_path else None,
            "run_json": str(outcome.run_artifact_path) if outcome.run_artifact_path else None,
        },
    }

    if json_output:
        emit_json(resp)
        return

    console.print(
        f"[bold green]Saved {outcome.saved_count} validated extraction(s)[/bold green] (model=`{model}`)"
    )
    console.print(f"  Matrix: {outcome.matrix_csv_path}")
    console.print(f"  Claims: {outcome.claims_json_path}")
    for w in outcome.warnings:
        console.print(f"  [yellow]Warning:[/yellow] {w}")


@extract_app.command("import-csv")
def extract_import_csv(
    csv_path: Path | None = typer.Option(
        None,
        "--csv",
        help="Path to edited review_matrix.csv (defaults to outputs/review_matrix.csv).",
    ),
    schema_name: str = typer.Option(
        "default", "--schema-name", help="Extraction schema namespace."
    ),
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Import human edits from review_matrix.csv back into SQLite (sets reviewed_by_human=1)."""
    resolved_dir = project_dir.resolve()
    config = load_project_config(resolved_dir, as_json=json_output)
    target_csv = (csv_path or (resolved_dir / "outputs" / "review_matrix.csv")).resolve()

    try:
        with Repository.for_project(resolved_dir) as repo:
            outcome = import_review_matrix_csv(
                repo, config, resolved_dir, target_csv, schema_name=schema_name
            )
    except FileNotFoundError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    resp = {
        "ok": True,
        "updated_count": outcome.updated_count,
        "marked_reviewed_count": outcome.marked_reviewed_count,
        "unchanged_count": outcome.unchanged_count,
        "artifacts": {
            "review_matrix_csv": str(outcome.matrix_csv_path),
            "claims_json": str(outcome.claims_json_path),
        },
    }

    if json_output:
        emit_json(resp)
        return

    console.print(
        f"[bold green]Imported CSV edits[/bold green]: updated={outcome.updated_count}, "
        f"marked_reviewed={outcome.marked_reviewed_count}, unchanged={outcome.unchanged_count}"
    )


@extract_app.command("status")
def extract_status(
    schema_name: str = typer.Option(
        "default", "--schema-name", help="Extraction schema namespace."
    ),
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Show extraction coverage, confidence levels, and human review status."""
    resolved_dir = project_dir.resolve()
    load_project_config(resolved_dir, as_json=json_output)

    with Repository.for_project(resolved_dir) as repo:
        total_papers = repo.count_papers(include_stubs=False)
        extractions = repo.list_latest_extractions(schema_name=schema_name)
        papers_by_id = {p.id: p for p in repo.list_papers(include_stubs=True)}

    reviewed = sum(1 for e in extractions if e.reviewed_by_human)
    low_conf = sum(1 for e in extractions if e.confidence is not None and e.confidence < 0.7)

    payload = {
        "ok": True,
        "schema_name": schema_name,
        "total_papers": total_papers,
        "extracted_papers": len(extractions),
        "human_reviewed": reviewed,
        "pending_human_review": len(extractions) - reviewed,
        "low_confidence_count": low_conf,
        "items": [
            {
                "paper_id": e.paper_id,
                "citekey": papers_by_id[e.paper_id].citekey if e.paper_id in papers_by_id else None,
                "model": e.model,
                "confidence": e.confidence,
                "reviewed_by_human": e.reviewed_by_human,
                "updated_at": e.updated_at,
            }
            for e in extractions
        ],
    }

    if json_output:
        emit_json(payload)
        return

    console.print(
        f"[bold]Extraction Status[/bold] (`{schema_name}`): "
        f"{len(extractions)}/{total_papers} papers extracted | "
        f"{reviewed} human-reviewed | {low_conf} low-confidence (<0.7)"
    )
    if extractions:
        table = Table(show_header=True)
        table.add_column("Citekey")
        table.add_column("Model")
        table.add_column("Conf", justify="right", width=6)
        table.add_column("Reviewed", width=9)
        for item in payload["items"][:25]:
            table.add_row(
                str(item["citekey"] or item["paper_id"]),
                str(item["model"]),
                f"{item['confidence']:.2f}" if item["confidence"] is not None else "-",
                "yes" if item["reviewed_by_human"] else "no",
            )
        console.print(table)
