"""`get-paper init` command: scaffold a Git-versioned Literature as Code workspace."""

from __future__ import annotations

from pathlib import Path

import typer

from get_paper.cli.common import EXIT_VALIDATION, console, emit_json, fail_cli
from get_paper.config import CONFIG_FILENAME, render_default_config
from get_paper.db.repository import Repository

WORKSPACE_SUBDIRS = ("data/cache", "outputs", "bibtex", "graphs", "runs")
GITIGNORE_LINES = [
    "# get-paper runtime caches & copyrighted full texts (keep data/papers.sqlite and outputs/ versioned as needed)",
    "data/cache/",
    "data/fulltext/",
    "pdfs/",
    "*.sqlite-wal",
    "*.sqlite-shm",
]


def init_command(
    directory: Path = typer.Argument(
        Path("."),
        help="Target project directory to initialize (created if missing).",
    ),
    project: str | None = typer.Option(
        None,
        "--project",
        "-p",
        help="Project identifier (defaults to target directory name).",
    ),
    question: str | None = typer.Option(
        None,
        "--question",
        "-q",
        help="Research question to write into literature.yml.",
    ),
    query: str | None = typer.Option(
        None,
        "--query",
        help="Initial OpenAlex search query.",
    ),
    since: int = typer.Option(2020, "--since", help="Initial publication year lower bound."),
    mailto: str | None = typer.Option(
        None,
        "--mailto",
        help="Email for OpenAlex Polite Pool (or set OPENALEX_MAILTO).",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite existing literature.yml if present.",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit machine-readable JSON output.",
    ),
) -> None:
    """Initialize a Literature as Code research repository, SQLite DB, and literature.yml."""
    target_dir = directory.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    project_name = project or target_dir.name

    cfg_path = target_dir / CONFIG_FILENAME
    if cfg_path.exists() and not force:
        fail_cli(
            f"{cfg_path} already exists. Pass --force to overwrite.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    for sub in WORKSPACE_SUBDIRS:
        (target_dir / sub).mkdir(parents=True, exist_ok=True)

    cfg_content = render_default_config(
        project=project_name,
        question=question,
        query=query,
        since=since,
        mailto=mailto,
    )
    cfg_path.write_text(cfg_content, encoding="utf-8")

    # Initialize SQLite database with full schema
    with Repository.for_project(target_dir) as repo:
        db_path = repo.db_path

    # Ensure .gitignore excludes volatile API caches
    gitignore_path = target_dir / ".gitignore"
    existing_gi = gitignore_path.read_text(encoding="utf-8") if gitignore_path.exists() else ""
    if "data/cache/" not in existing_gi:
        prefix = "\n" if existing_gi and not existing_gi.endswith("\n") else ""
        gitignore_path.write_text(
            existing_gi + prefix + "\n".join(GITIGNORE_LINES) + "\n", encoding="utf-8"
        )

    payload = {
        "ok": True,
        "project": project_name,
        "directory": str(target_dir),
        "config_path": str(cfg_path),
        "database_path": str(db_path),
        "directories": [str(target_dir / d) for d in WORKSPACE_SUBDIRS],
    }

    if json_output:
        emit_json(payload)
        return

    console.print(
        f"[bold green]Initialized Literature as Code project[/bold green] `{project_name}`"
    )
    console.print(f"  Config:   {cfg_path}")
    console.print(f"  Database: {db_path}")
    console.print('  Next:     edit `literature.yml` or run `get-paper search "<query>" --dry-run`')
