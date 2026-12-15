"""Main Typer CLI entrypoint for `get-paper` / `litp`."""

from __future__ import annotations

import typer

from get_paper import __version__
from get_paper.cli.cmd_add import add_command
from get_paper.cli.cmd_audit import audit_command, dedup_app, review_app
from get_paper.cli.cmd_config import config_app
from get_paper.cli.cmd_enrich import enrich_command
from get_paper.cli.cmd_extract import extract_app
from get_paper.cli.cmd_fetch import fetch_command
from get_paper.cli.cmd_gaps import gaps_app
from get_paper.cli.cmd_grab import grab_command
from get_paper.cli.cmd_graph import graph_command
from get_paper.cli.cmd_init import init_command
from get_paper.cli.cmd_lookup import lookup_command
from get_paper.cli.cmd_queue import queue_command
from get_paper.cli.cmd_search import search_command
from get_paper.cli.cmd_skill import skill_app
from get_paper.cli.cmd_sync import sync_command, watch_command

app = typer.Typer(
    name="get-paper",
    help=(
        "Literature as Code: OpenAlex-first deterministic CLI for reproducible, "
        "auditable literature workflows and Agent Skill orchestration."
    ),
    no_args_is_help=True,
    add_completion=False,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"get-paper {__version__}")
        raise typer.Exit()


@app.callback()
def root_callback(
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Show get-paper version and exit.",
    ),
) -> None:
    """Literature as Code CLI."""


app.command("init")(init_command)
app.command("search")(search_command)
app.command("lookup")(lookup_command)
app.command("grab")(grab_command)
app.command("add")(add_command)
app.command("sync")(sync_command)
app.command("enrich")(enrich_command)
app.command("queue")(queue_command)
app.command("fetch")(fetch_command)
app.command("graph")(graph_command)
app.command("watch")(watch_command)
app.command("audit")(audit_command)

app.add_typer(extract_app, name="extract")
app.add_typer(review_app, name="review")
app.add_typer(dedup_app, name="dedup")
app.add_typer(gaps_app, name="gaps")
app.add_typer(config_app, name="config")
app.add_typer(skill_app, name="skill")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
