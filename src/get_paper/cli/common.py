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
from get_paper.connectors.pubmed import PubMedConnector
from get_paper.scheduler.cache import PolicyAwareCache
from get_paper.user_config import (
    UserConfigError,
    resolve_effective_ncbi_auth,
    resolve_effective_openalex_auth,
)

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
    as_json: bool = False,
) -> OpenAlexConnector:
    try:
        if config is not None:
            oa_cfg = config.sources.openalex
            auth = resolve_effective_openalex_auth(
                cli_mailto=mailto,
                project_mailto=oa_cfg.mailto,
                project_api_key_env=oa_cfg.api_key_env,
                project_rps=oa_cfg.requests_per_second,
            )
            ttl = 0 if no_cache else config.sync.cache_ttl_seconds
            policy_name = config.policy_profile.use_case
        else:
            auth = resolve_effective_openalex_auth(cli_mailto=mailto)
            ttl = 0 if no_cache else 3600
            policy_name = "academic_research"
    except UserConfigError as exc:
        fail_cli(str(exc), as_json=as_json, code=EXIT_VALIDATION)

    if auth.permission_warning and not as_json:
        err_console.print(f"[yellow]Warning:[/yellow] {auth.permission_warning}")

    cache: PolicyAwareCache | None = None
    if project_dir is not None and ttl > 0:
        cache = PolicyAwareCache(project_dir / "data" / "cache", policy_profile=policy_name)

    return OpenAlexConnector(
        mailto=auth.mailto,
        api_key=auth.api_key,
        requests_per_second=auth.requests_per_second,
        cache=cache,
        cache_ttl_seconds=ttl,
    )


def make_pubmed_connector(
    project_dir: Path | None,
    config: LiteratureConfig | None = None,
    *,
    email: str | None = None,
    no_cache: bool = False,
    as_json: bool = False,
) -> PubMedConnector:
    """Create a configured PubMedConnector honoring ~/.config/get-paper/config.toml & cache."""
    try:
        if config is not None:
            pm_cfg = config.sources.pubmed
            auth = resolve_effective_ncbi_auth(
                cli_email=email,
                project_email=pm_cfg.email,
                api_key_env=pm_cfg.api_key_env,
                project_rps=pm_cfg.requests_per_second,
            )
            ttl = 0 if no_cache else max(config.sync.cache_ttl_seconds, 86400)
            policy_name = config.policy_profile.use_case
        else:
            auth = resolve_effective_ncbi_auth(cli_email=email)
            ttl = 0 if no_cache else 86400
            policy_name = "academic_research"
    except UserConfigError as exc:
        fail_cli(str(exc), as_json=as_json, code=EXIT_VALIDATION)

    if auth.permission_warning and not as_json:
        err_console.print(f"[yellow]Warning:[/yellow] {auth.permission_warning}")

    cache: PolicyAwareCache | None = None
    if ttl > 0:
        if project_dir is not None:
            cache_dir = project_dir / "data" / "cache"
        else:
            xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
            base_cache = (
                Path(xdg_cache).expanduser().resolve() if xdg_cache else Path.home() / ".cache"
            )
            cache_dir = base_cache / "get-paper" / "pubmed"
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            cache = PolicyAwareCache(cache_dir, policy_profile=policy_name)
        except OSError:
            cache = None

    return PubMedConnector(
        email=auth.email,
        api_key=auth.api_key,
        requests_per_second=auth.requests_per_second,
        cache=cache,
        cache_ttl_seconds=ttl,
    )
