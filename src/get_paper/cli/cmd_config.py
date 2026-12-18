"""`get-paper config` subcommands: manage XDG user config & credentials (`~/.config/get-paper/config.toml`)."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.table import Table

from get_paper.cli.common import EXIT_VALIDATION, console, emit_json, fail_cli
from get_paper.config import CONFIG_FILENAME, ConfigError, load_config
from get_paper.institution import infer_institution_from_url
from get_paper.user_config import (
    SUPPORTED_CONFIG_KEYS,
    UserConfigError,
    check_config_permissions,
    init_user_config,
    load_user_config,
    mask_secret,
    resolve_effective_browser_prefs,
    resolve_effective_elsevier_auth,
    resolve_effective_institution_config,
    resolve_effective_ncbi_auth,
    resolve_effective_openalex_auth,
    resolve_effective_s2_auth,
    resolve_effective_springer_auth,
    resolve_effective_unpaywall_email,
    resolve_effective_wiley_auth,
    save_user_config,
    set_user_config_value,
    unset_user_config_value,
    user_config_path,
)

config_app = typer.Typer(
    help="Manage user-level credentials & defaults in ~/.config/get-paper/config.toml (chmod 600).",
    no_args_is_help=True,
)


@config_app.command("path")
def config_path(
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Print the active user config.toml path."""
    target = user_config_path()
    try:
        exists = target.exists()
        perm_warn = check_config_permissions(target) if exists else None
    except PermissionError as exc:
        fail_cli(
            f"Permission denied accessing user config {target}: {exc}",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )
    payload = {
        "ok": True,
        "path": str(target),
        "exists": exists,
        "permission_warning": perm_warn,
    }
    if json_output:
        emit_json(payload)
        return
    console.print(str(target))
    if not exists:
        console.print("[dim](not created yet — run `get-paper config init`)[/dim]")
    if perm_warn:
        console.print(f"[yellow]Warning:[/yellow] {perm_warn}")


@config_app.command("init")
def config_init(
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Overwrite an existing user config.toml with a fresh blank template.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Create a private starter ~/.config/get-paper/config.toml (chmod 600)."""
    try:
        target, created = init_user_config(force=force)
    except OSError as exc:
        fail_cli(
            f"Failed to initialize user config: {exc}", as_json=json_output, code=EXIT_VALIDATION
        )
    if not created:
        fail_cli(
            f"User config already exists at {target}. Edit it directly, use `get-paper config set`, "
            "or pass --force to reset.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    payload = {
        "ok": True,
        "path": str(target),
        "created": True,
        "supported_keys": sorted(SUPPORTED_CONFIG_KEYS),
    }
    if json_output:
        emit_json(payload)
        return

    console.print(f"[bold green]Initialized private user config[/bold green] → {target}")
    console.print("  Permissions: 0600 (owner read/write only; stored outside Git)")
    console.print("  Edit directly or run:")
    console.print('    get-paper config set openalex.mailto "you@institution.edu"')
    console.print(
        "    get-paper config set openalex.api_key   # prompts securely without shell history"
    )
    console.print(
        "    get-paper config set elsevier.api_key   # institutional ScienceDirect full-text TDM"
    )
    console.print(
        "    get-paper config set wiley.tdm_token    # institutional Wiley TDM PDF access"
    )
    console.print("    get-paper config set springer.api_key   # Springer Nature OA / TDM JATS XML")
    console.print(
        "    get-paper config set ncbi.api_key       # PubMed E-utilities (10 req/s with free key)"
    )
    console.print(
        '    get-paper config set browser.app "Google Chrome"  # preferred browser for entitlement gaps'
    )
    console.print(
        "    get-paper config set s2.api_key         # optional Semantic Scholar API key (5 req/s)"
    )
    console.print(
        '    get-paper config set unpaywall.email "you@institution.edu"  # defaults to openalex.mailto'
    )


@config_app.command("set")
def config_set(
    key: str = typer.Argument(
        ...,
        help="Dotted config key (openalex.*, elsevier.*, wiley.*, springer.*, ncbi.*, browser.*).",
    ),
    value: str | None = typer.Argument(
        None,
        help="Value to store (omit for secret keys to prompt securely without shell history).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Set a value in ~/.config/get-paper/config.toml (chmod 600)."""
    spec = SUPPORTED_CONFIG_KEYS.get(key)
    if spec is None:
        valid = ", ".join(sorted(SUPPORTED_CONFIG_KEYS))
        fail_cli(
            f"Unsupported config key '{key}'. Supported keys: {valid}",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    resolved_value = value
    if resolved_value is None:
        if json_output:
            fail_cli(
                f"Missing value argument for '{key}' in --json mode.",
                as_json=True,
                code=EXIT_VALIDATION,
            )
        resolved_value = typer.prompt(
            f"Enter value for {key}",
            hide_input=bool(spec["secret"]),
        )

    try:
        target, updated = set_user_config_value(key, resolved_value)
    except (UserConfigError, OSError) as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    section_obj = getattr(updated, spec["section"])
    stored_raw = getattr(section_obj, spec["field"])
    display_val = mask_secret(stored_raw) if spec["secret"] else stored_raw

    payload = {
        "ok": True,
        "path": str(target),
        "key": key,
        "value": display_val,
        "masked": bool(spec["secret"] and stored_raw is not None),
    }
    if json_output:
        emit_json(payload)
        return

    console.print(f"[bold green]Updated[/bold green] `{key}` in {target}")
    console.print(f"  Value: {display_val if display_val is not None else '(unset)'}")


@config_app.command("unset")
def config_unset(
    key: str = typer.Argument(
        ...,
        help="Dotted config key to clear (openalex.*, elsevier.*, wiley.*, springer.*, ncbi.*, browser.*).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Clear a value from ~/.config/get-paper/config.toml."""
    try:
        target, _ = unset_user_config_value(key)
    except (UserConfigError, OSError) as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    payload = {"ok": True, "path": str(target), "key": key, "value": None}
    if json_output:
        emit_json(payload)
        return
    console.print(f"[bold green]Cleared[/bold green] `{key}` in {target}")


@config_app.command("show")
def config_show(
    project_dir: Path | None = typer.Option(
        None,
        "--project-dir",
        "-C",
        help="Optional project directory containing literature.yml to inspect effective precedence.",
    ),
    reveal: bool = typer.Option(
        False,
        "--reveal",
        help="Show unmasked secret values (avoid in shared terminals or agent logs).",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Inspect user config.toml and effective OpenAlex authentication sources (masked by default)."""
    target = user_config_path()
    try:
        user_cfg = load_user_config(target)
    except UserConfigError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    proj_mailto: str | None = None
    proj_api_key_env = "OPENALEX_API_KEY"
    proj_rps: float | None = None
    loaded_project_config: str | None = None

    candidate_dir = project_dir.resolve() if project_dir is not None else Path.cwd().resolve()
    if (candidate_dir / CONFIG_FILENAME).exists():
        try:
            proj_cfg = load_config(candidate_dir)
            proj_mailto = proj_cfg.sources.openalex.mailto
            proj_api_key_env = proj_cfg.sources.openalex.api_key_env
            proj_rps = proj_cfg.sources.openalex.requests_per_second
            loaded_project_config = str(candidate_dir / CONFIG_FILENAME)
        except ConfigError as exc:
            if project_dir is not None:
                fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    eff = resolve_effective_openalex_auth(
        project_mailto=proj_mailto,
        project_api_key_env=proj_api_key_env,
        project_rps=proj_rps,
        user_config=user_cfg,
        config_path=target,
    )
    eff_els = resolve_effective_elsevier_auth(
        user_config=user_cfg,
        config_path=target,
    )
    eff_wiley = resolve_effective_wiley_auth(
        user_config=user_cfg,
        config_path=target,
    )
    eff_springer = resolve_effective_springer_auth(
        user_config=user_cfg,
        config_path=target,
    )
    eff_ncbi = resolve_effective_ncbi_auth(
        user_config=user_cfg,
        config_path=target,
    )
    eff_browser = resolve_effective_browser_prefs(
        user_config=user_cfg,
        config_path=target,
    )
    eff_inst = resolve_effective_institution_config(
        user_config=user_cfg,
        config_path=target,
    )
    eff_s2 = resolve_effective_s2_auth(
        user_config=user_cfg,
        config_path=target,
    )
    eff_unpaywall = resolve_effective_unpaywall_email(
        project_mailto=proj_mailto,
        user_config=user_cfg,
        config_path=target,
    )

    stored_key = user_cfg.openalex.api_key if reveal else mask_secret(user_cfg.openalex.api_key)
    eff_key = eff.api_key if reveal else mask_secret(eff.api_key)
    stored_els_key = user_cfg.elsevier.api_key if reveal else mask_secret(user_cfg.elsevier.api_key)
    eff_els_key = eff_els.api_key if reveal else mask_secret(eff_els.api_key)
    stored_els_inst = (
        user_cfg.elsevier.insttoken if reveal else mask_secret(user_cfg.elsevier.insttoken)
    )
    eff_els_inst = eff_els.insttoken if reveal else mask_secret(eff_els.insttoken)
    stored_wiley_tok = user_cfg.wiley.tdm_token if reveal else mask_secret(user_cfg.wiley.tdm_token)
    eff_wiley_tok = eff_wiley.tdm_token if reveal else mask_secret(eff_wiley.tdm_token)
    stored_sp_key = user_cfg.springer.api_key if reveal else mask_secret(user_cfg.springer.api_key)
    eff_sp_key = eff_springer.api_key if reveal else mask_secret(eff_springer.api_key)
    stored_sp_tdm = (
        user_cfg.springer.tdm_api_key if reveal else mask_secret(user_cfg.springer.tdm_api_key)
    )
    eff_sp_tdm = eff_springer.tdm_api_key if reveal else mask_secret(eff_springer.tdm_api_key)
    stored_ncbi_key = user_cfg.ncbi.api_key if reveal else mask_secret(user_cfg.ncbi.api_key)
    eff_ncbi_key = eff_ncbi.api_key if reveal else mask_secret(eff_ncbi.api_key)
    stored_s2_key = user_cfg.s2.api_key if reveal else mask_secret(user_cfg.s2.api_key)
    eff_s2_key = eff_s2.api_key if reveal else mask_secret(eff_s2.api_key)

    perm_warn = (
        eff.permission_warning
        or eff_els.permission_warning
        or eff_wiley.permission_warning
        or eff_springer.permission_warning
        or eff_ncbi.permission_warning
        or eff_s2.permission_warning
    )

    payload = {
        "ok": True,
        "path": str(target),
        "exists": target.exists(),
        "project_config": loaded_project_config,
        "permission_warning": perm_warn,
        "user_config": {
            "openalex": {
                "mailto": user_cfg.openalex.mailto,
                "api_key": stored_key,
                "api_key_set": bool(user_cfg.openalex.api_key),
                "requests_per_second": user_cfg.openalex.requests_per_second,
            },
            "elsevier": {
                "api_key": stored_els_key,
                "api_key_set": bool(user_cfg.elsevier.api_key),
                "insttoken": stored_els_inst,
                "insttoken_set": bool(user_cfg.elsevier.insttoken),
                "requests_per_second": user_cfg.elsevier.requests_per_second,
            },
            "wiley": {
                "tdm_token": stored_wiley_tok,
                "tdm_token_set": bool(user_cfg.wiley.tdm_token),
                "requests_per_second": user_cfg.wiley.requests_per_second,
            },
            "springer": {
                "api_key": stored_sp_key,
                "api_key_set": bool(user_cfg.springer.api_key),
                "tdm_api_key": stored_sp_tdm,
                "tdm_api_key_set": bool(user_cfg.springer.tdm_api_key),
                "api_metric": user_cfg.springer.api_metric,
                "requests_per_second": user_cfg.springer.requests_per_second,
            },
            "ncbi": {
                "email": user_cfg.ncbi.email,
                "api_key": stored_ncbi_key,
                "api_key_set": bool(user_cfg.ncbi.api_key),
                "requests_per_second": user_cfg.ncbi.requests_per_second,
            },
            "browser": {
                "mode": user_cfg.browser.mode,
                "app": user_cfg.browser.app,
                "downloads_dir": user_cfg.browser.downloads_dir,
                "cdp_url": user_cfg.browser.cdp_url,
                "opencli_profile": user_cfg.browser.opencli_profile,
            },
            "institution": {
                "portal_url": user_cfg.institution.portal_url,
                "auth_type": user_cfg.institution.auth_type,
                "sso_domains": list(user_cfg.institution.sso_domains),
                "proxy_url_template": user_cfg.institution.proxy_url_template,
            },
            "s2": {
                "api_key": stored_s2_key,
                "api_key_set": bool(user_cfg.s2.api_key),
                "requests_per_second": user_cfg.s2.requests_per_second,
            },
            "unpaywall": {
                "email": user_cfg.unpaywall.email,
            },
        },
        "effective": {
            "openalex": {
                "mailto": eff.mailto,
                "mailto_source": eff.mailto_source,
                "api_key": eff_key,
                "api_key_set": bool(eff.api_key),
                "api_key_source": eff.api_key_source,
                "requests_per_second": eff.requests_per_second,
                "requests_per_second_source": eff.requests_per_second_source,
            },
            "elsevier": {
                "api_key": eff_els_key,
                "api_key_set": bool(eff_els.api_key),
                "api_key_source": eff_els.api_key_source,
                "insttoken": eff_els_inst,
                "insttoken_set": bool(eff_els.insttoken),
                "insttoken_source": eff_els.insttoken_source,
                "requests_per_second": eff_els.requests_per_second,
                "requests_per_second_source": eff_els.requests_per_second_source,
            },
            "wiley": {
                "tdm_token": eff_wiley_tok,
                "tdm_token_set": bool(eff_wiley.tdm_token),
                "tdm_token_source": eff_wiley.tdm_token_source,
                "requests_per_second": eff_wiley.requests_per_second,
                "requests_per_second_source": eff_wiley.requests_per_second_source,
            },
            "springer": {
                "api_key": eff_sp_key,
                "api_key_set": bool(eff_springer.api_key),
                "api_key_source": eff_springer.api_key_source,
                "tdm_api_key": eff_sp_tdm,
                "tdm_api_key_set": bool(eff_springer.tdm_api_key),
                "tdm_api_key_source": eff_springer.tdm_api_key_source,
                "api_metric": eff_springer.api_metric,
                "api_metric_source": eff_springer.api_metric_source,
                "tdm_ready": bool(eff_springer.tdm_credential),
                "requests_per_second": eff_springer.requests_per_second,
                "requests_per_second_source": eff_springer.requests_per_second_source,
            },
            "ncbi": {
                "email": eff_ncbi.email,
                "email_source": eff_ncbi.email_source,
                "api_key": eff_ncbi_key,
                "api_key_set": bool(eff_ncbi.api_key),
                "api_key_source": eff_ncbi.api_key_source,
                "requests_per_second": eff_ncbi.requests_per_second,
                "requests_per_second_source": eff_ncbi.requests_per_second_source,
            },
            "browser": {
                "mode": eff_browser.mode,
                "mode_source": eff_browser.mode_source,
                "app": eff_browser.app,
                "app_source": eff_browser.app_source,
                "downloads_dir": eff_browser.downloads_dir,
                "downloads_dir_source": eff_browser.downloads_dir_source,
                "cdp_url": eff_browser.cdp_url,
                "cdp_url_source": eff_browser.cdp_url_source,
                "opencli_profile": eff_browser.opencli_profile,
                "opencli_profile_source": eff_browser.opencli_profile_source,
            },
            "institution": {
                "portal_url": eff_inst.portal_url,
                "portal_url_source": eff_inst.portal_url_source,
                "auth_type": eff_inst.auth_type,
                "auth_type_source": eff_inst.auth_type_source,
                "sso_domains": list(eff_inst.sso_domains),
                "sso_domains_source": eff_inst.sso_domains_source,
                "proxy_url_template": eff_inst.proxy_url_template,
                "proxy_url_template_source": eff_inst.proxy_url_template_source,
            },
            "s2": {
                "api_key": eff_s2_key,
                "api_key_set": bool(eff_s2.api_key),
                "api_key_source": eff_s2.api_key_source,
                "requests_per_second": eff_s2.requests_per_second,
                "requests_per_second_source": eff_s2.requests_per_second_source,
            },
            "unpaywall": {
                "email": eff_unpaywall.email,
                "email_source": eff_unpaywall.email_source,
            },
        },
    }

    if json_output:
        emit_json(payload)
        return

    console.print(
        f"[bold]User Config:[/bold] {target} ({'exists' if target.exists() else 'not created'})"
    )
    if loaded_project_config:
        console.print(f"[bold]Project Config:[/bold] {loaded_project_config}")
    if perm_warn:
        console.print(f"[yellow]Warning:[/yellow] {perm_warn}")

    table = Table(show_header=True, header_style="bold")
    table.add_column("Setting")
    table.add_column("Effective Value")
    table.add_column("Source")
    table.add_column("In config.toml")

    table.add_row(
        "openalex.mailto",
        eff.mailto or "(unset)",
        eff.mailto_source,
        user_cfg.openalex.mailto or "(unset)",
    )
    table.add_row(
        "openalex.api_key",
        eff_key or "(unset)",
        eff.api_key_source,
        stored_key or "(unset)",
    )
    table.add_row(
        "openalex.requests_per_second",
        str(eff.requests_per_second),
        eff.requests_per_second_source,
        str(user_cfg.openalex.requests_per_second)
        if user_cfg.openalex.requests_per_second is not None
        else "(unset)",
    )
    table.add_row(
        "elsevier.api_key",
        eff_els_key or "(unset)",
        eff_els.api_key_source,
        stored_els_key or "(unset)",
    )
    table.add_row(
        "elsevier.insttoken",
        eff_els_inst or "(unset)",
        eff_els.insttoken_source,
        stored_els_inst or "(unset)",
    )
    table.add_row(
        "elsevier.requests_per_second",
        str(eff_els.requests_per_second),
        eff_els.requests_per_second_source,
        str(user_cfg.elsevier.requests_per_second)
        if user_cfg.elsevier.requests_per_second is not None
        else "(unset)",
    )
    table.add_row(
        "wiley.tdm_token",
        eff_wiley_tok or "(unset)",
        eff_wiley.tdm_token_source,
        stored_wiley_tok or "(unset)",
    )
    table.add_row(
        "wiley.requests_per_second",
        str(eff_wiley.requests_per_second),
        eff_wiley.requests_per_second_source,
        str(user_cfg.wiley.requests_per_second)
        if user_cfg.wiley.requests_per_second is not None
        else "(unset)",
    )
    table.add_row(
        "springer.api_key",
        eff_sp_key or "(unset)",
        eff_springer.api_key_source,
        stored_sp_key or "(unset)",
    )
    table.add_row(
        "springer.tdm_api_key",
        eff_sp_tdm or "(unset)",
        eff_springer.tdm_api_key_source,
        stored_sp_tdm or "(unset)",
    )
    table.add_row(
        "springer.api_metric",
        eff_springer.api_metric or "(unset)",
        eff_springer.api_metric_source,
        user_cfg.springer.api_metric or "(unset)",
    )
    table.add_row(
        "springer.requests_per_second",
        str(eff_springer.requests_per_second),
        eff_springer.requests_per_second_source,
        str(user_cfg.springer.requests_per_second)
        if user_cfg.springer.requests_per_second is not None
        else "(unset)",
    )
    table.add_row(
        "ncbi.email",
        eff_ncbi.email or "(unset)",
        eff_ncbi.email_source,
        user_cfg.ncbi.email or "(unset)",
    )
    table.add_row(
        "ncbi.api_key",
        eff_ncbi_key or "(unset)",
        eff_ncbi.api_key_source,
        stored_ncbi_key or "(unset)",
    )
    table.add_row(
        "ncbi.requests_per_second",
        str(eff_ncbi.requests_per_second),
        eff_ncbi.requests_per_second_source,
        str(user_cfg.ncbi.requests_per_second)
        if user_cfg.ncbi.requests_per_second is not None
        else "(unset)",
    )
    table.add_row(
        "browser.mode",
        eff_browser.mode,
        eff_browser.mode_source,
        user_cfg.browser.mode or "(unset)",
    )
    table.add_row(
        "browser.app",
        eff_browser.app or "(system default)",
        eff_browser.app_source,
        user_cfg.browser.app or "(unset)",
    )
    table.add_row(
        "browser.downloads_dir",
        eff_browser.downloads_dir or "(unset)",
        eff_browser.downloads_dir_source,
        user_cfg.browser.downloads_dir or "(unset)",
    )
    table.add_row(
        "browser.cdp_url",
        eff_browser.cdp_url or "(unset)",
        eff_browser.cdp_url_source,
        user_cfg.browser.cdp_url or "(unset)",
    )
    table.add_row(
        "browser.opencli_profile",
        eff_browser.opencli_profile or "(unset)",
        eff_browser.opencli_profile_source,
        user_cfg.browser.opencli_profile or "(unset)",
    )
    table.add_row(
        "institution.portal_url",
        eff_inst.portal_url or "(unset)",
        eff_inst.portal_url_source,
        user_cfg.institution.portal_url or "(unset)",
    )
    table.add_row(
        "institution.auth_type",
        eff_inst.auth_type or "(unset)",
        eff_inst.auth_type_source,
        user_cfg.institution.auth_type or "(unset)",
    )
    table.add_row(
        "institution.sso_domains",
        ", ".join(eff_inst.sso_domains) if eff_inst.sso_domains else "(unset)",
        eff_inst.sso_domains_source,
        ", ".join(user_cfg.institution.sso_domains)
        if user_cfg.institution.sso_domains
        else "(unset)",
    )
    table.add_row(
        "institution.proxy_url_template",
        eff_inst.proxy_url_template or "(unset)",
        eff_inst.proxy_url_template_source,
        user_cfg.institution.proxy_url_template or "(unset)",
    )
    table.add_row(
        "s2.api_key",
        eff_s2_key or "(unset)",
        eff_s2.api_key_source,
        stored_s2_key or "(unset)",
    )
    table.add_row(
        "s2.requests_per_second",
        str(eff_s2.requests_per_second),
        eff_s2.requests_per_second_source,
        str(user_cfg.s2.requests_per_second)
        if user_cfg.s2.requests_per_second is not None
        else "(unset)",
    )
    table.add_row(
        "unpaywall.email",
        eff_unpaywall.email or "(unset)",
        eff_unpaywall.email_source,
        user_cfg.unpaywall.email or "(unset)",
    )
    console.print(table)


@config_app.command("infer-institution")
def config_infer_institution(
    url: str = typer.Argument(
        ...,
        help="Your institution's library portal, CAS/CARSI login, EZproxy, or WebVPN URL.",
    ),
    save: bool = typer.Option(
        False,
        "--save",
        help="Persist inferred `[institution]` settings into ~/.config/get-paper/config.toml.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Infer institutional auth type, SSO domains, and proxy template from a library resource URL."""
    try:
        inferred = infer_institution_from_url(url)
    except ValueError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    saved_path: str | None = None
    if save:
        try:
            target = user_config_path()
            cfg = load_user_config(target)
            cfg.institution.portal_url = inferred.resource_entry_url
            cfg.institution.auth_type = inferred.auth_type
            cfg.institution.sso_domains = list(inferred.sso_domains)
            if inferred.proxy_url_template:
                cfg.institution.proxy_url_template = inferred.proxy_url_template
            save_user_config(cfg, target)
            saved_path = str(target)
        except (UserConfigError, OSError) as exc:
            fail_cli(
                f"Failed to save institution config: {exc}",
                as_json=json_output,
                code=EXIT_VALIDATION,
            )

    payload = {
        "ok": True,
        "saved": bool(saved_path),
        "path": saved_path,
        "inferred": inferred.to_dict(),
    }
    if json_output:
        emit_json(payload)
        return

    header = (
        f"[bold green]Saved inferred institutional config[/bold green] → {saved_path}"
        if saved_path
        else "[bold]Inferred Institutional Access Route[/bold] (pass `--save` to persist)"
    )
    console.print(header)
    console.print(f"  Entry Type:     {inferred.entry_type}")
    console.print(f"  Auth Type:      {inferred.auth_type}")
    console.print(f"  SSO Domains:    {', '.join(inferred.sso_domains) or '(none)'}")
    if inferred.service_host:
        console.print(f"  Callback Host:  {inferred.service_host}")
    if inferred.proxy_url_template:
        console.print(f"  Proxy Template: {inferred.proxy_url_template}")
    console.print(f"  Note:           {inferred.notes}")
