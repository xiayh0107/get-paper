"""`get-paper gaps` subcommands: inspect entitlement gaps and open them in the user's chosen browser."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
import webbrowser
from dataclasses import replace
from pathlib import Path
from typing import Any

import typer
from rich.table import Table

from get_paper.cli.common import (
    EXIT_VALIDATION,
    console,
    emit_json,
    fail_cli,
    load_project_config,
)
from get_paper.connectors.browser_fetch import (
    BrowserPDFAttempt,
    candidate_pdf_urls_for_paper,
    save_pdf_via_assisted_browser,
    supports_native_browser_save,
)
from get_paper.connectors.cdp_fetch import (
    DEFAULT_CDP_URL,
    save_pdf_via_cdp_browser,
)
from get_paper.connectors.verification import DEFAULT_ASSIST_PLAN
from get_paper.db.repository import Repository
from get_paper.institution import apply_institution_proxy
from get_paper.models import FullTextRecord, PaperRecord
from get_paper.pipelines.fetch import run_fetch_pipeline
from get_paper.user_config import (
    UserConfigError,
    resolve_effective_browser_prefs,
    resolve_effective_institution_config,
)

gaps_app = typer.Typer(
    help="Inspect full-text entitlement gaps and open them in your preferred browser.",
    no_args_is_help=True,
)

MACOS_BROWSER_ALIASES: dict[str, str] = {
    "chrome": "Google Chrome",
    "google-chrome": "Google Chrome",
    "arc": "Arc",
    "safari": "Safari",
    "firefox": "Firefox",
    "edge": "Microsoft Edge",
    "microsoft-edge": "Microsoft Edge",
    "brave": "Brave Browser",
    "chromium": "Chromium",
    "dia": "Dia",
    "comet": "Comet",
}

CHROMIUM_BROWSERS: set[str] = {
    "google chrome",
    "microsoft edge",
    "brave browser",
    "arc",
    "chromium",
    "dia",
    "comet",
}


def compute_browser_dispatch(
    *,
    mode: str,
    resolved_app: str | None,
    opencli_available: bool,
    native_save_supported: bool | None = None,
    cdp_url: str | None = None,
    opencli_profile: str | None = None,
) -> dict[str, Any]:
    """Recommend deterministic Layer-2 browser execution strategy honoring user's chosen app."""
    is_chromium = bool(resolved_app and resolved_app.lower() in CHROMIUM_BROWSERS)
    can_native_save = (
        supports_native_browser_save(resolved_app)
        if native_save_supported is None
        else native_save_supported
    )
    profile_flag = f" --profile {opencli_profile}" if opencli_profile else ""

    if mode == "zotero":
        return {
            "strategy": "zotero_storage",
            "use_host_webview": False,
            "reason": "User configured Zotero storage; import BibTeX/PDFs into Zotero and ingest recursively.",
        }
    if mode == "system":
        return {
            "strategy": "system_browser_open",
            "use_host_webview": False,
            "reason": f"Open gap DOIs directly in {resolved_app or 'the system default browser'} using existing login cookies.",
        }
    if mode == "cdp":
        target_cdp = cdp_url or DEFAULT_CDP_URL
        return {
            "strategy": "cdp_browser_fetch",
            "fallback": "native_browser_fetch" if can_native_save else "system_browser_open",
            "use_host_webview": False,
            "reason": (
                f"User configured cross-platform CDP mode (`{target_cdp}`): run `get-paper gaps fetch "
                f"--cdp-url {target_cdp}` to stream verified PDFs via in-page same-origin fetch() "
                "without exporting cookies (works on macOS, Linux, and Windows)."
            ),
        }
    if mode == "opencli":
        return {
            "strategy": "opencli_in_configured_browser"
            if opencli_available
            else (
                "cdp_browser_fetch"
                if cdp_url
                else ("native_browser_fetch" if can_native_save else "system_browser_open")
            ),
            "fallback": "cdp_browser_fetch"
            if cdp_url
            else ("native_browser_fetch" if can_native_save else "system_browser_open"),
            "use_host_webview": False,
            "reason": (
                f"Drive running {resolved_app or 'browser'} via `opencli{profile_flag} browser` to reuse institutional cookies; "
                f"fall back to `get-paper gaps fetch` in {resolved_app or 'the configured browser'} on attach/extension errors."
            ),
        }

    # mode == "agent": NEVER override an explicitly chosen desktop browser (e.g. Microsoft Edge)
    # with an isolated cookie-less webview that lacks institutional CARSI/library sessions!
    if resolved_app or cdp_url:
        if can_native_save:
            return {
                "strategy": "native_browser_fetch",
                "fallback": "cdp_browser_fetch" if cdp_url else "system_browser_open",
                "use_host_webview": False,
                "reason": (
                    f'User configured `{resolved_app}` on macOS: run `get-paper gaps fetch --browser "{resolved_app}"` '
                    f"to automatically save entitled PDFs directly from `{resolved_app}` (reusing institutional cookies, "
                    "immune to opencli extension conflicts, zero manual clicking) and ingest into SQLite; "
                    f"only fall back to `get-paper gaps open` if a publisher truly requires interactive SSO login."
                ),
            }
        if cdp_url:
            return {
                "strategy": "cdp_browser_fetch",
                "fallback": "system_browser_open",
                "use_host_webview": False,
                "reason": (
                    f"Cross-platform CDP endpoint configured (`{cdp_url}`): run `get-paper gaps fetch "
                    f"--cdp-url {cdp_url}` to stream verified PDFs via same-origin fetch() inside your "
                    "authenticated Chromium session."
                ),
            }
        if opencli_available and is_chromium:
            return {
                "strategy": "opencli_in_configured_browser",
                "fallback": "system_browser_open",
                "use_host_webview": False,
                "reason": (
                    f"User configured `{resolved_app}`: try `opencli{profile_flag} browser` against the running "
                    f"`{resolved_app}` session first to reuse existing CARSI/institutional cookies; "
                    f"if `opencli` fails (e.g. attach_failed), immediately open tabs in `{resolved_app}` "
                    "via `get-paper gaps open` instead of an isolated cookie-less webview."
                ),
            }
        return {
            "strategy": "system_browser_open",
            "fallback": "host_browser_agent",
            "use_host_webview": False,
            "reason": (
                f"User configured `{resolved_app}`: launch gap DOIs directly in `{resolved_app}` "
                "via `get-paper gaps open` so institutional cookies and trusted browser fingerprint are preserved."
            ),
        }

    return {
        "strategy": "host_browser_agent",
        "fallback": "system_browser_open",
        "use_host_webview": True,
        "reason": "No specific desktop browser app configured; host browser subagent may be used sequentially.",
    }


def resolve_browser_app_name(raw_name: str | None) -> str | None:
    if not raw_name or not raw_name.strip():
        return None
    cleaned = raw_name.strip()
    if sys.platform == "darwin":
        return MACOS_BROWSER_ALIASES.get(cleaned.lower(), cleaned)
    return cleaned


def open_url_in_browser(url: str, browser_app: str | None = None) -> tuple[bool, str]:
    """Open a single URL in the user's chosen desktop browser without bypassing any auth."""
    resolved = resolve_browser_app_name(browser_app)
    if sys.platform == "darwin":
        cmd = ["open", "-a", resolved, url] if resolved else ["open", url]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            return True, resolved or "macOS default browser"
        stderr = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
        return False, f"Failed to launch '{resolved or 'default'}': {stderr}"

    if resolved:
        exe = shutil.which(resolved) or shutil.which(resolved.lower().replace(" ", "-"))
        if exe:
            subprocess.Popen([exe, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, resolved
        return False, f"Browser executable not found on PATH: {resolved}"

    ok = webbrowser.open(url)
    return bool(ok), "system default browser"


def _paper_has_archived_pdf(
    paper: PaperRecord,
    ft: FullTextRecord | None,
    project_dir: Path | None,
) -> bool:
    if ft is not None and ft.pdf_path:
        p = Path(ft.pdf_path)
        if p.is_absolute():
            if p.is_file():
                return True
        elif project_dir is not None and (project_dir / p).is_file():
            return True
    return bool(
        project_dir is not None
        and paper.citekey
        and (project_dir / "pdfs" / f"{paper.citekey}.pdf").is_file()
    )


def _best_attempt(attempts: list[BrowserPDFAttempt]) -> BrowserPDFAttempt:
    """Fold per-URL attempts into the single most informative outcome.

    Priority: a saved PDF always wins; otherwise prefer the status that tells the operator
    what to do next (a verification wall that needs a human beats a generic failure).
    """
    if not attempts:
        return BrowserPDFAttempt(status="not_pdf", note="No candidate URL was attempted.")
    for a in attempts:
        if a.status == "saved":
            return a
    for wanted in ("needs_human", "bot_check_blocked", "login_required", "unsupported"):
        for a in attempts:
            if a.status == wanted:
                return a
    return attempts[-1]


def collect_gap_items(
    repo: Repository,
    *,
    tier: str = "must_read",
    paper_refs: list[str] | None = None,
    limit: int = 20,
    project_dir: Path | None = None,
    missing_pdf: bool = False,
) -> list[dict[str, Any]]:
    """Collect papers needing browser/institutional PDF retrieval with exact DOI URLs.

    When `missing_pdf=True`, also includes papers whose full text was fetched via XML/HTML
    (`ncbi_pmc`, `springer_openaccess`, etc.) but still lack an archived `.pdf` with figures.
    """
    candidates: list[PaperRecord] = []
    if paper_refs:
        seen: set[str] = set()
        for ref in paper_refs:
            p = repo.resolve_paper_ref(ref)
            if p is not None and p.id not in seen:
                seen.add(p.id)
                candidates.append(p)
    else:
        decisions = repo.list_decisions(tier=None if tier == "all" else tier)
        if decisions:
            for dec in decisions:
                p = repo.get_paper(dec.paper_id)
                if p and not p.is_stub:
                    candidates.append(p)
        else:
            candidates = repo.list_papers(include_stubs=False)

    items: list[dict[str, Any]] = []
    for paper in candidates:
        ft: FullTextRecord | None = repo.get_fulltext(paper.id)
        has_text = bool(ft is not None and ft.status == "fetched")
        has_pdf = _paper_has_archived_pdf(paper, ft, project_dir)
        if missing_pdf:
            if has_pdf:
                continue
        elif has_text:
            continue
        doi = paper.get_identifier("doi")
        pmid = paper.get_identifier("pmid")
        pmcid = paper.get_identifier("pmcid")
        url = (
            f"https://doi.org/{doi}"
            if doi
            else (f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/" if pmcid else paper.oa_url)
        )
        ck = paper.citekey or paper.id
        items.append(
            {
                "paper_id": paper.id,
                "citekey": ck,
                "doi": doi,
                "pmid": pmid,
                "pmcid": pmcid,
                "oa_url": paper.oa_url,
                "url": url,
                "title": paper.title,
                "year": paper.publication_year,
                "source_title": paper.source_title,
                "is_oa": paper.is_oa,
                "has_text": has_text,
                "has_pdf": has_pdf,
                "fetch_status": (
                    "text_only_no_pdf"
                    if (has_text and not has_pdf)
                    else (ft.status if ft else "unattempted")
                ),
                "entitlement_note": ft.entitlement_note if ft else "Not yet fetched.",
                "expected_pdf": f"pdfs/{ck}.pdf",
            }
        )
        if len(items) >= limit:
            break
    return items


@gaps_app.command("list")
def gaps_list(
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    tier: str = typer.Option(
        "must_read",
        "--tier",
        help="Queue tier to inspect: must_read | skim | check_entitlement | all.",
    ),
    limit: int = typer.Option(20, "--limit", "-n", min=1, max=100, help="Max gap papers to list."),
    missing_pdf: bool = typer.Option(
        False,
        "--missing-pdf",
        help="Also include papers fetched as XML/text-only that still lack an archived `.pdf` with figures.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """List queued papers that still lack fetched full text (or archived PDFs with --missing-pdf)."""
    resolved_dir = project_dir.resolve()
    load_project_config(resolved_dir, as_json=json_output)

    try:
        b_prefs = resolve_effective_browser_prefs()
        inst_cfg = resolve_effective_institution_config()
    except UserConfigError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    with Repository.for_project(resolved_dir) as repo:
        items = collect_gap_items(
            repo,
            tier=tier,
            limit=limit,
            project_dir=resolved_dir,
            missing_pdf=missing_pdf,
        )

    if inst_cfg.proxy_url_template:
        for it in items:
            raw_u = it.get("url")
            if raw_u:
                it["proxied_url"] = apply_institution_proxy(raw_u, inst_cfg.proxy_url_template)

    resolved_app = resolve_browser_app_name(b_prefs.app)
    opencli_available = bool(shutil.which("opencli"))
    dispatch = compute_browser_dispatch(
        mode=b_prefs.mode,
        resolved_app=resolved_app,
        opencli_available=opencli_available,
        cdp_url=b_prefs.cdp_url,
        opencli_profile=b_prefs.opencli_profile,
    )
    dl_dir = b_prefs.downloads_dir or "~/Downloads"
    browser_flag = f' --browser "{resolved_app}"' if resolved_app else ""
    cdp_flag = (
        f" --cdp-url {b_prefs.cdp_url or DEFAULT_CDP_URL}"
        if dispatch["strategy"] == "cdp_browser_fetch"
        else ""
    )
    fetch_command = (
        f"get-paper gaps fetch --project-dir {resolved_dir}"
        f"{cdp_flag if dispatch['strategy'] == 'cdp_browser_fetch' else browser_flag} --limit 5 --json"
    )
    open_command = f"get-paper gaps open --project-dir {resolved_dir}{browser_flag} --limit 5"
    ingest_command = (
        f"get-paper fetch --project-dir {resolved_dir} --source local_pdf "
        f"--pdfs-dir {dl_dir} --tier all --json"
    )

    payload = {
        "ok": True,
        "tier": tier,
        "count": len(items),
        "browser": {
            "mode": b_prefs.mode,
            "mode_source": b_prefs.mode_source,
            "app": b_prefs.app,
            "resolved_app": resolved_app,
            "app_source": b_prefs.app_source,
            "downloads_dir": b_prefs.downloads_dir,
            "downloads_dir_source": b_prefs.downloads_dir_source,
            "cdp_url": b_prefs.cdp_url,
            "opencli_profile": b_prefs.opencli_profile,
            "opencli_available": opencli_available,
            "native_save_supported": supports_native_browser_save(resolved_app),
            "dispatch": dispatch,
            "fetch_command": fetch_command,
            "open_command": open_command,
            "ingest_command": ingest_command,
        },
        "institution": {
            "portal_url": inst_cfg.portal_url,
            "auth_type": inst_cfg.auth_type,
            "sso_domains": list(inst_cfg.sso_domains),
            "proxy_url_template": inst_cfg.proxy_url_template,
        },
        "items": items,
    }
    if json_output:
        emit_json(payload)
        return

    console.print(
        f"[bold]Full-Text Gaps[/bold] (tier=`{tier}`, count={len(items)}) | "
        f"browser.mode=`{b_prefs.mode}` | browser.app=`{b_prefs.app or 'system default'}`"
    )
    if not items:
        console.print("  [green]All papers in this tier already have fetched full text![/green]")
        return

    table = Table(show_header=True, header_style="bold")
    table.add_column("Citekey")
    table.add_column("Year", width=6)
    table.add_column("Status")
    table.add_column("URL")
    table.add_column("Title")
    for it in items:
        table.add_row(
            it["citekey"],
            str(it["year"] or "-"),
            it["fetch_status"],
            it["url"] or "-",
            it["title"][:70],
        )
    console.print(table)
    dl_hint = b_prefs.downloads_dir or "~/Downloads"
    console.print(
        f"  Next: open via `get-paper gaps open -C {resolved_dir}` (or your browser agent), "
        f"then ingest with `get-paper fetch -C {resolved_dir} --source local_pdf --pdfs-dir {dl_hint}`"
    )


@gaps_app.command("open")
def gaps_open(
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    tier: str = typer.Option(
        "must_read",
        "--tier",
        help="Queue tier to open gaps for: must_read | skim | check_entitlement | all.",
    ),
    paper: list[str] | None = typer.Option(
        None,
        "--paper",
        help="Specific paper citekey/DOI/paper_id to open (repeatable; overrides --tier).",
    ),
    browser: str | None = typer.Option(
        None,
        "--browser",
        "-b",
        help="Override desktop browser app (e.g. 'Google Chrome', 'Arc', 'Safari', 'Firefox', 'Edge').",
    ),
    limit: int = typer.Option(
        5,
        "--limit",
        "-n",
        min=1,
        max=10,
        help="Max tabs to open at once (hard-capped at 10 to prevent publisher flooding).",
    ),
    no_proxy: bool = typer.Option(
        False,
        "--no-proxy",
        help="Skip configured `institution.proxy_url_template` URL rewriting.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview which URLs and browser app would be opened without launching.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Open a bounded batch of entitlement-gap DOI URLs in your chosen desktop browser."""
    resolved_dir = project_dir.resolve()
    load_project_config(resolved_dir, as_json=json_output)

    try:
        b_prefs = resolve_effective_browser_prefs(cli_app=browser)
        inst_cfg = resolve_effective_institution_config()
    except UserConfigError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    with Repository.for_project(resolved_dir) as repo:
        items = collect_gap_items(repo, tier=tier, paper_refs=paper, limit=limit)

    proxy_tmpl = None if no_proxy else inst_cfg.proxy_url_template
    opened: list[dict[str, Any]] = []
    errors: list[str] = []
    for it in items:
        raw_url = it.get("url")
        if not raw_url:
            errors.append(f"{it['citekey']}: no DOI or OA URL available.")
            continue
        url = apply_institution_proxy(raw_url, proxy_tmpl)
        if dry_run:
            opened.append(
                {
                    "citekey": it["citekey"],
                    "url": url,
                    "browser": resolve_browser_app_name(b_prefs.app) or "system default",
                    "opened": False,
                    "dry_run": True,
                }
            )
            continue

        ok, detail = open_url_in_browser(url, b_prefs.app)
        opened.append(
            {
                "citekey": it["citekey"],
                "url": url,
                "browser": detail,
                "opened": ok,
                "dry_run": False,
            }
        )
        if not ok:
            errors.append(f"{it['citekey']}: {detail}")

    payload = {
        "ok": len(errors) == 0,
        "dry_run": dry_run,
        "browser_app": resolve_browser_app_name(b_prefs.app) or "system default",
        "opened_count": sum(1 for o in opened if o["opened"]),
        "items": opened,
        "errors": errors,
        "next_command": (
            f"get-paper fetch --project-dir {resolved_dir} --source local_pdf "
            f"--pdfs-dir {b_prefs.downloads_dir or '~/Downloads'}"
        ),
    }
    if json_output:
        emit_json(payload)
    else:
        verb = "Would open" if dry_run else "Opened"
        console.print(
            f"[bold green]{verb}[/bold green] {len(opened)} gap URL(s) in "
            f"`{payload['browser_app']}`:"
        )
        for o in opened:
            console.print(f"  - `{o['citekey']}` → {o['url']}")
        for err in errors:
            console.print(f"  [red]Error:[/red] {err}")
        console.print(f"  After downloading PDFs, run: `{payload['next_command']}`")

    if errors:
        raise typer.Exit(code=EXIT_VALIDATION)


@gaps_app.command("fetch")
def gaps_fetch(
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    tier: str = typer.Option(
        "must_read",
        "--tier",
        help="Queue tier to fetch gaps for: must_read | skim | check_entitlement | all.",
    ),
    paper: list[str] | None = typer.Option(
        None,
        "--paper",
        help="Specific paper citekey/DOI/paper_id to fetch via configured browser (repeatable; overrides --tier).",
    ),
    browser: str | None = typer.Option(
        None,
        "--browser",
        "-b",
        help="Override Chromium browser app on macOS (e.g. 'Microsoft Edge', 'Google Chrome', 'Brave Browser', 'Arc').",
    ),
    cdp_url: str | None = typer.Option(
        None,
        "--cdp-url",
        help=(
            "Cross-platform Chromium DevTools Protocol endpoint (e.g. 'http://127.0.0.1:9222'). "
            "Streams PDFs via in-page same-origin fetch() on macOS, Linux, and Windows."
        ),
    ),
    no_proxy: bool = typer.Option(
        False,
        "--no-proxy",
        help="Skip configured `institution.proxy_url_template` URL rewriting.",
    ),
    limit: int = typer.Option(
        5,
        "--limit",
        "-n",
        min=1,
        max=10,
        help="Max gap papers to fetch sequentially (hard-capped at 10 to stay polite).",
    ),
    delay: float = typer.Option(
        1.5,
        "--delay",
        min=0.5,
        max=15.0,
        help="Polite delay in seconds between consecutive browser tab requests.",
    ),
    missing_pdf: bool = typer.Option(
        False,
        "--missing-pdf",
        help="Also download original `.pdf` files (with figures) for papers that currently only have XML/text.",
    ),
    assist_wait: float = typer.Option(
        45.0,
        "--assist-wait",
        min=0.0,
        max=300.0,
        help="Seconds to keep a challenge tab alive while trying to clear a bot check before handing off.",
    ),
    no_click: bool = typer.Option(
        False,
        "--no-click",
        help="Detect and wait for verification walls, but never click the verification widget.",
    ),
    close_blocked_tabs: bool = typer.Option(
        False,
        "--close-blocked-tabs",
        help="Close the browser tab even when a verification wall still needs the human.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview candidate publisher PDF URLs without opening browser tabs or saving files.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Automatically save entitled gap PDFs, clearing verification walls where possible."""
    resolved_dir = project_dir.resolve()
    config = load_project_config(resolved_dir, as_json=json_output)

    try:
        b_prefs = resolve_effective_browser_prefs(cli_app=browser, cli_cdp_url=cdp_url)
        inst_cfg = resolve_effective_institution_config()
    except UserConfigError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    resolved_app = resolve_browser_app_name(b_prefs.app) or "Microsoft Edge"
    can_native = supports_native_browser_save(resolved_app)
    use_cdp = bool(cdp_url or b_prefs.mode == "cdp" or (not can_native and b_prefs.cdp_url))
    effective_cdp_url = b_prefs.cdp_url or DEFAULT_CDP_URL
    effective_proxy = None if no_proxy else inst_cfg.proxy_url_template

    if not dry_run and not use_cdp and not can_native:
        fail_cli(
            f"`get-paper gaps fetch` needs either macOS Chromium native save (got `{resolved_app}` "
            f"on `{sys.platform}`) or a cross-platform CDP endpoint (`--cdp-url http://127.0.0.1:9222` "
            "or `get-paper config set browser.cdp_url http://127.0.0.1:9222`). "
            "Alternatively, use `get-paper gaps open`.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    driver_label = f"CDP ({effective_cdp_url})" if use_cdp else resolved_app
    pdfs_dir = resolved_dir / "pdfs"
    results: list[dict[str, Any]] = []
    fetched_count = 0
    blocked_count = 0

    with Repository.for_project(resolved_dir) as repo:
        gap_items = collect_gap_items(
            repo,
            tier=tier,
            paper_refs=paper,
            limit=limit,
            project_dir=resolved_dir,
            missing_pdf=missing_pdf,
        )
        for idx, it in enumerate(gap_items):
            p_rec = repo.get_paper(it["paper_id"])
            if p_rec is None:
                continue
            ck = p_rec.citekey or p_rec.id
            candidates = [
                apply_institution_proxy(u, effective_proxy)
                for u in candidate_pdf_urls_for_paper(p_rec)
            ]

            if dry_run:
                results.append(
                    {
                        "citekey": ck,
                        "doi": p_rec.get_identifier("doi"),
                        "browser": driver_label,
                        "driver": "cdp" if use_cdp else "applescript",
                        "status": "dry_run",
                        "candidate_urls": candidates,
                        "dest_pdf": str(pdfs_dir / f"{ck}.pdf"),
                    }
                )
                continue

            if idx > 0:
                time.sleep(delay)

            if use_cdp:
                attempts = save_pdf_via_cdp_browser(
                    paper=p_rec,
                    dest_pdf_path=pdfs_dir / f"{ck}.pdf",
                    cdp_url=effective_cdp_url,
                    assist_wait_seconds=assist_wait,
                    keep_tab_on_failure=not close_blocked_tabs,
                    extra_sso_domains=inst_cfg.sso_domains,
                    proxy_url_template=effective_proxy,
                )
            else:
                attempts = save_pdf_via_assisted_browser(
                    paper=p_rec,
                    dest_pdf_path=pdfs_dir / f"{ck}.pdf",
                    browser_app=resolved_app,
                    plan=replace(DEFAULT_ASSIST_PLAN, wait_seconds=assist_wait),
                    allow_click=not no_click,
                    keep_tab_on_failure=not close_blocked_tabs,
                    extra_sso_domains=inst_cfg.sso_domains,
                    proxy_url_template=effective_proxy,
                )
            attempt = _best_attempt(attempts)

            if attempt.status in (
                "needs_human",
                "bot_check_blocked",
                "login_required",
                "ip_blocked",
            ):
                # Persist the block so `gaps resume` can retry it once the wall is cleared.
                repo.enqueue_verification(
                    paper_id=p_rec.id,
                    citekey=ck,
                    doi=p_rec.get_identifier("doi"),
                    attempted_url=attempt.attempted_url,
                    candidate_urls=candidates,
                    reason=attempt.note,
                )
            elif attempt.status == "saved":
                repo.clear_verification_queue_for_paper(p_rec.id)

            if attempt.status == "saved" and attempt.pdf_path is not None:
                existing_ft = repo.get_fulltext(p_rec.id)
                rel_pdf = str(Path("pdfs") / attempt.pdf_path.name)
                if (
                    existing_ft is not None
                    and existing_ft.status == "fetched"
                    and existing_ft.local_path
                    and (resolved_dir / existing_ft.local_path).is_file()
                ):
                    # Preserve crisp JATS XML text while attaching the archival PDF with figures!
                    repo.attach_pdf_path(p_rec.id, rel_pdf)
                    fetched_count += 1
                    results.append(
                        {
                            "citekey": ck,
                            "doi": p_rec.get_identifier("doi"),
                            "browser": driver_label,
                            "status": "pdf_archived",
                            "pdf_path": str(attempt.pdf_path),
                            "char_count": existing_ft.char_count,
                            "final_url": attempt.final_url,
                            "note": (
                                f"Archived original PDF via {driver_label} ({attempt.pdf_path.name}) "
                                f"alongside existing {existing_ft.source} full text ({existing_ft.char_count} chars)."
                            ),
                        }
                    )
                else:
                    ingest = run_fetch_pipeline(
                        project_dir=resolved_dir,
                        config=config,
                        repo=repo,
                        source="local_pdf",
                        paper_refs=[p_rec.id],
                        explicit_pdf=attempt.pdf_path,
                        limit=1,
                        force=True,
                    )
                    ingested_ok = ingest.fetched_count == 1
                    char_count = ingest.items[0].char_count if ingest.items else 0
                    if ingested_ok:
                        fetched_count += 1
                    results.append(
                        {
                            "citekey": ck,
                            "doi": p_rec.get_identifier("doi"),
                            "browser": driver_label,
                            "status": "fetched" if ingested_ok else "extract_failed",
                            "pdf_path": str(attempt.pdf_path),
                            "char_count": char_count,
                            "final_url": attempt.final_url,
                            "note": (
                                f"Saved via {driver_label} ({attempt.pdf_path.name}) and ingested ({char_count} chars)."
                                if ingested_ok
                                else (
                                    ingest.items[0].entitlement_note
                                    if ingest.items
                                    else "PDF saved but text extraction failed."
                                )
                            ),
                        }
                    )
            else:
                blocked_count += 1
                results.append(
                    {
                        "citekey": ck,
                        "doi": p_rec.get_identifier("doi"),
                        "browser": driver_label,
                        "status": attempt.status,
                        "pdf_path": None,
                        "char_count": 0,
                        "final_url": attempt.final_url,
                        "note": attempt.note,
                    }
                )

    payload = {
        "ok": True,
        "dry_run": dry_run,
        "browser_app": driver_label,
        "driver": "cdp" if use_cdp else "applescript",
        "requested": len(results),
        "fetched": fetched_count,
        "not_fetched": blocked_count,
        "items": results,
    }
    if json_output:
        emit_json(payload)
        return

    verb = "Dry-run preview" if dry_run else "Browser PDF fetch complete"
    console.print(
        f"[bold green]{verb}[/bold green] via `{driver_label}` "
        f"(requested={len(results)}, fetched={fetched_count}, remaining={blocked_count})"
    )
    if results:
        table = Table(show_header=True, header_style="bold")
        table.add_column("Citekey")
        table.add_column("Status")
        table.add_column("Chars", justify="right")
        table.add_column("Details")
        for r in results:
            detail = (
                ", ".join(r.get("candidate_urls", [])[:2]) if dry_run else str(r.get("note", ""))
            )
            table.add_row(
                r["citekey"],
                r["status"],
                str(r.get("char_count") or "-"),
                detail[:95],
            )
        console.print(table)


@gaps_app.command("verify")
def gaps_verify(
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    show_all: bool = typer.Option(
        False,
        "--all",
        help="Include resolved/abandoned entries, not just pending ones.",
    ),
    limit: int = typer.Option(50, "--limit", "-n", min=1, max=500, help="Max entries to show."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """List papers parked behind a human-verification wall, ready for `gaps resume`."""
    resolved_dir = project_dir.resolve()
    load_project_config(resolved_dir, as_json=json_output)

    with Repository.for_project(resolved_dir) as repo:
        entries = repo.list_verification_queue(status=None if show_all else "pending")[:limit]

    payload = {
        "ok": True,
        "project_dir": str(resolved_dir),
        "count": len(entries),
        "items": [
            {
                "id": e["id"],
                "citekey": e["citekey"],
                "doi": e["doi"],
                "status": e["status"],
                "attempts": e["attempts"],
                "attempted_url": e["attempted_url"],
                "reason": e["reason"],
                "updated_at": e["updated_at"],
            }
            for e in entries
        ],
        "next_command": f"get-paper gaps resume --project-dir {resolved_dir} --json",
    }
    if json_output:
        emit_json(payload)
        return

    if not entries:
        console.print("[bold green]No pending verification entries.[/bold green]")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("Citekey")
    table.add_column("Status")
    table.add_column("Tries", justify="right")
    table.add_column("Reason")
    for e in entries:
        table.add_row(e["citekey"], e["status"], str(e["attempts"]), str(e["reason"])[:80])
    console.print(table)
    console.print(f"  Next: resume with `{payload['next_command']}`")


@gaps_app.command("resume")
def gaps_resume(
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    browser: str | None = typer.Option(
        None,
        "--browser",
        "-b",
        help="Override Chromium browser app on macOS (e.g. 'Microsoft Edge', 'Google Chrome').",
    ),
    cdp_url: str | None = typer.Option(
        None,
        "--cdp-url",
        help="Cross-platform Chromium DevTools Protocol endpoint (e.g. 'http://127.0.0.1:9222').",
    ),
    no_proxy: bool = typer.Option(
        False,
        "--no-proxy",
        help="Skip configured `institution.proxy_url_template` URL rewriting.",
    ),
    limit: int = typer.Option(
        5,
        "--limit",
        "-n",
        min=1,
        max=10,
        help="Max queued papers to retry in this pass.",
    ),
    delay: float = typer.Option(
        1.5,
        "--delay",
        min=0.5,
        max=15.0,
        help="Polite delay in seconds between consecutive browser tab requests.",
    ),
    assist_wait: float = typer.Option(
        45.0,
        "--assist-wait",
        min=0.0,
        max=300.0,
        help="Seconds to keep a challenge tab alive while trying to clear a bot check.",
    ),
    no_click: bool = typer.Option(
        False,
        "--no-click",
        help="Detect and wait for verification walls, but never click the verification widget.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Retry papers parked in the verification queue, clearing walls and ingesting PDFs."""
    resolved_dir = project_dir.resolve()
    config = load_project_config(resolved_dir, as_json=json_output)

    try:
        b_prefs = resolve_effective_browser_prefs(cli_app=browser, cli_cdp_url=cdp_url)
        inst_cfg = resolve_effective_institution_config()
    except UserConfigError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    resolved_app = resolve_browser_app_name(b_prefs.app) or "Microsoft Edge"
    can_native = supports_native_browser_save(resolved_app)
    use_cdp = bool(cdp_url or b_prefs.mode == "cdp" or (not can_native and b_prefs.cdp_url))
    effective_cdp_url = b_prefs.cdp_url or DEFAULT_CDP_URL
    effective_proxy = None if no_proxy else inst_cfg.proxy_url_template

    if not use_cdp and not can_native:
        fail_cli(
            f"`get-paper gaps resume` requires macOS Chromium native save (got `{resolved_app}` "
            f"on `{sys.platform}`) or `--cdp-url http://127.0.0.1:9222`.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    driver_label = f"CDP ({effective_cdp_url})" if use_cdp else resolved_app
    pdfs_dir = resolved_dir / "pdfs"
    plan = replace(DEFAULT_ASSIST_PLAN, wait_seconds=assist_wait)
    results: list[dict[str, Any]] = []
    fetched_count = 0
    still_blocked = 0

    with Repository.for_project(resolved_dir) as repo:
        entries = repo.list_verification_queue(status="pending")[:limit]
        for idx, entry in enumerate(entries):
            p_rec = repo.get_paper(entry["paper_id"])
            if p_rec is None:
                repo.set_verification_status(
                    entry["id"], "orphaned", reason="Paper no longer exists."
                )
                continue
            ck = p_rec.citekey or p_rec.id
            if idx > 0:
                time.sleep(delay)

            if use_cdp:
                attempts = save_pdf_via_cdp_browser(
                    paper=p_rec,
                    dest_pdf_path=pdfs_dir / f"{ck}.pdf",
                    cdp_url=effective_cdp_url,
                    assist_wait_seconds=assist_wait,
                    extra_sso_domains=inst_cfg.sso_domains,
                    proxy_url_template=effective_proxy,
                )
            else:
                attempts = save_pdf_via_assisted_browser(
                    paper=p_rec,
                    dest_pdf_path=pdfs_dir / f"{ck}.pdf",
                    browser_app=resolved_app,
                    plan=plan,
                    allow_click=not no_click,
                    extra_sso_domains=inst_cfg.sso_domains,
                    proxy_url_template=effective_proxy,
                )
            attempt = _best_attempt(attempts)

            if attempt.status == "saved" and attempt.pdf_path is not None:
                ingest = run_fetch_pipeline(
                    project_dir=resolved_dir,
                    config=config,
                    repo=repo,
                    source="local_pdf",
                    paper_refs=[p_rec.id],
                    explicit_pdf=attempt.pdf_path,
                    limit=1,
                    force=True,
                )
                ingested_ok = ingest.fetched_count == 1
                char_count = ingest.items[0].char_count if ingest.items else 0
                if ingested_ok:
                    fetched_count += 1
                    repo.clear_verification_queue_for_paper(p_rec.id)
                results.append(
                    {
                        "citekey": ck,
                        "status": "fetched" if ingested_ok else "extract_failed",
                        "resolved_by": attempt.resolved_by,
                        "pdf_path": str(attempt.pdf_path),
                        "char_count": char_count,
                        "note": attempt.note,
                    }
                )
            else:
                still_blocked += 1
                repo.enqueue_verification(
                    paper_id=p_rec.id,
                    citekey=ck,
                    doi=p_rec.get_identifier("doi"),
                    attempted_url=attempt.attempted_url,
                    candidate_urls=candidate_pdf_urls_for_paper(p_rec),
                    reason=attempt.note,
                    status="pending" if attempt.status == "needs_human" else "failed",
                )
                results.append(
                    {
                        "citekey": ck,
                        "status": attempt.status,
                        "resolved_by": attempt.resolved_by,
                        "pdf_path": None,
                        "char_count": 0,
                        "note": attempt.note,
                    }
                )

    payload = {
        "ok": True,
        "browser_app": driver_label,
        "driver": "cdp" if use_cdp else "applescript",
        "attempted": len(results),
        "fetched": fetched_count,
        "still_blocked": still_blocked,
        "items": results,
    }
    if json_output:
        emit_json(payload)
        return

    console.print(
        f"[bold green]Verification resume complete[/bold green] via `{driver_label}` "
        f"(attempted={len(results)}, fetched={fetched_count}, still_blocked={still_blocked})"
    )
    if results:
        table = Table(show_header=True, header_style="bold")
        table.add_column("Citekey")
        table.add_column("Status")
        table.add_column("Cleared by")
        table.add_column("Chars", justify="right")
        table.add_column("Details")
        for r in results:
            table.add_row(
                r["citekey"],
                r["status"],
                r.get("resolved_by") or "-",
                str(r.get("char_count") or "-"),
                str(r.get("note", ""))[:70],
            )
        console.print(table)
