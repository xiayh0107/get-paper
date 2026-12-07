"""Shared CLI helpers, JSON output formatting, and semantic exit codes."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import typer
from rich.console import Console

from get_paper.config import ConfigError, LiteratureConfig, load_config
from get_paper.connectors.openalex import OpenAlexConnector
from get_paper.scheduler.cache import PolicyAwareCache

EXIT_OK = 0
EXIT_VALIDATION = 2
EXIT_QUOTA = 3
EXIT_NETWORK = 4

console = Console()
err_console = Console(stderr=True)


def emit_json(data: Any) -> None:
    typer.echo(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def fail_cli(message: str, *, as_json: bool, code: int = EXIT_VALIDATION) -> None:
    if as_json:
        emit_json({"ok": False, "error": message, "exit_code": code})
    else:
        err_console.print(f"[bold red]Error:[/bold red] {message}")
    raise typer.Exit(code=code)


def load_project_config(project_dir: Path, *, as_json: bool) -> LiteratureConfig:
    try:
        return load_config(project_dir)
    except ConfigError as exc:
        fail_cli(str(exc), as_json=as_json, code=EXIT_VALIDATION)
        raise AssertionError("unreachable") from exc  # pragma: no cover


def make_openalex_connector(
    project_dir: Path | None,
    config: LiteratureConfig | None = None,
    *,
    mailto: str | None = None,
    no_cache: bool = False,
) -> OpenAlexConnector:
    if config is not None:
        oa_cfg = config.sources.openalex
        resolved_mailto = mailto or oa_cfg.resolved_mailto()
        api_key = oa_cfg.resolved_api_key()
        rps = oa_cfg.requests_per_second
        ttl = 0 if no_cache else config.sync.cache_ttl_seconds
        policy_name = config.policy_profile.use_case
    else:
        resolved_mailto = mailto or os.environ.get("OPENALEX_MAILTO")
        api_key = os.environ.get("OPENALEX_API_KEY")
        rps = 5.0
        ttl = 0 if no_cache else 3600
        policy_name = "academic_research"

    cache: PolicyAwareCache | None = None
    if project_dir is not None and ttl > 0:
        cache = PolicyAwareCache(project_dir / "data" / "cache", policy_profile=policy_name)

    return OpenAlexConnector(
        mailto=resolved_mailto,
        api_key=api_key,
        requests_per_second=rps,
        cache=cache,
        cache_ttl_seconds=ttl,
    )
