"""`get-paper skill` subcommands: locate and install the bundled Agent Skill."""

from __future__ import annotations

import importlib.resources
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

import typer

from get_paper.cli.common import EXIT_VALIDATION, console, emit_json, fail_cli

SKILL_NAME = "get-paper"
TargetType = Literal["agents", "claude", "antigravity"]

skill_app = typer.Typer(
    help="Locate and install the publishable get-paper Agent Skill.",
    no_args_is_help=True,
)


@contextmanager
def open_skill_source_dir() -> Iterator[Path]:
    """Yield a filesystem directory containing SKILL.md (wheel bundle OR editable repo root)."""
    bundled = importlib.resources.files("get_paper").joinpath("bundled_skill", SKILL_NAME)
    if bundled.is_dir() and bundled.joinpath("SKILL.md").is_file():
        with importlib.resources.as_file(bundled) as path:
            yield Path(path)
        return

    # Editable local development checkout fallback: <repo>/skills/get-paper
    repo_candidate = Path(__file__).resolve().parents[3] / "skills" / SKILL_NAME
    if (repo_candidate / "SKILL.md").is_file():
        yield repo_candidate
        return

    raise FileNotFoundError(
        "Bundled get-paper Agent Skill directory could not be located in package or repo."
    )


def resolve_install_destination(
    *,
    target: str,
    global_install: bool,
    workspace_dir: Path,
    dest_override: Path | None,
) -> Path:
    if dest_override is not None:
        return dest_override.expanduser().resolve()

    home = Path.home()
    t = target.lower()
    if t == "agents":
        return (
            home / ".agents" / "skills" / SKILL_NAME
            if global_install
            else workspace_dir.resolve() / ".agents" / "skills" / SKILL_NAME
        )
    if t == "claude":
        return (
            home / ".claude" / "skills" / SKILL_NAME
            if global_install
            else workspace_dir.resolve() / ".claude" / "skills" / SKILL_NAME
        )
    if t == "antigravity":
        return (
            home / ".gemini" / "config" / "skills" / SKILL_NAME
            if global_install
            else workspace_dir.resolve() / ".agents" / "skills" / SKILL_NAME
        )
    raise ValueError(f"Unsupported target '{target}'. Choose one of: agents, claude, antigravity.")


@skill_app.command("path")
def skill_path(
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Print the path to the bundled get-paper Skill assets."""
    try:
        with open_skill_source_dir() as src:
            files = sorted(str(p.relative_to(src)) for p in src.rglob("*") if p.is_file())
            payload = {"ok": True, "skill_name": SKILL_NAME, "source_dir": str(src), "files": files}
    except FileNotFoundError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    if json_output:
        emit_json(payload)
    else:
        console.print(f"[bold]Bundled Skill:[/bold] {payload['source_dir']}")
        for rel in payload["files"]:
            console.print(f"  - {rel}")


@skill_app.command("install")
def skill_install(
    target: str = typer.Option(
        "agents",
        "--target",
        "-t",
        help="Target skill convention: agents (~/.agents/skills), claude (~/.claude/skills), or antigravity.",
    ),
    global_install: bool = typer.Option(
        True,
        "--global/--workspace",
        help="Install globally in user home (default) or into current workspace.",
    ),
    workspace_dir: Path = typer.Option(
        Path("."),
        "--workspace-dir",
        help="Workspace directory when using --workspace.",
    ),
    dest: Path | None = typer.Option(
        None,
        "--dest",
        help="Explicit destination directory override (skips target/global resolution).",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Overwrite an existing installed skill directory.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Install the version-locked get-paper Agent Skill for Antigravity, Claude Code, Codex, or Cursor."""
    try:
        destination = resolve_install_destination(
            target=target,
            global_install=global_install,
            workspace_dir=workspace_dir,
            dest_override=dest,
        )
    except ValueError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    if destination.exists() and not force:
        fail_cli(
            f"Skill already installed at {destination}. Pass --force to overwrite.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    try:
        with open_skill_source_dir() as src:
            if destination.exists():
                shutil.rmtree(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, destination)
            installed_files = sorted(
                str(p.relative_to(destination)) for p in destination.rglob("*") if p.is_file()
            )
    except FileNotFoundError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    payload = {
        "ok": True,
        "skill_name": SKILL_NAME,
        "target": target,
        "scope": "custom" if dest else ("global" if global_install else "workspace"),
        "destination": str(destination),
        "files": installed_files,
    }

    if json_output:
        emit_json(payload)
        return

    console.print(f"[bold green]Installed Agent Skill `{SKILL_NAME}`[/bold green] → {destination}")
    for rel in installed_files:
        console.print(f"  + {rel}")
