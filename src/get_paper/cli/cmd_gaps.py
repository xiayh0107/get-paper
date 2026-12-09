"""`get-paper gaps` subcommands: inspect entitlement gaps and open them in the user's chosen browser."""

from __future__ import annotations

import shutil
import subprocess
import sys
import webbrowser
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
from get_paper.db.repository import Repository
from get_paper.models import FullTextRecord, PaperRecord
from get_paper.user_config import (
    UserConfigError,
    resolve_effective_browser_prefs,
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
) -> dict[str, Any]:
    """Recommend deterministic Layer-2 browser execution strategy honoring user's chosen app."""
    is_chromium = bool(resolved_app and resolved_app.lower() in CHROMIUM_BROWSERS)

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
    if mode == "opencli":
        return {
            "strategy": "opencli_in_configured_browser"
            if opencli_available
            else "system_browser_open",
            "fallback": "system_browser_open",
            "use_host_webview": False,
            "reason": (
                f"Drive running {resolved_app or 'browser'} via `opencli browser` to reuse institutional cookies; "
                f"fall back to `get-paper gaps open` in {resolved_app or 'the configured browser'} on attach/extension errors."
            ),
        }

    # mode == "agent": NEVER override an explicitly chosen desktop browser (e.g. Microsoft Edge)
    # with an isolated cookie-less webview that lacks institutional CARSI/library sessions!
    if resolved_app:
        if opencli_available and is_chromium:
            return {
                "strategy": "opencli_in_configured_browser",
                "fallback": "system_browser_open",
                "use_host_webview": False,
                "reason": (
                    f"User configured `{resolved_app}`: try `opencli browser` against the running "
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


def collect_gap_items(
    repo: Repository,
    *,
    tier: str = "must_read",
    paper_refs: list[str] | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Collect papers needing browser/institutional PDF retrieval with exact DOI URLs."""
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
        if ft is not None and ft.status == "fetched":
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
                "fetch_status": ft.status if ft else "unattempted",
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
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """List queued papers that still lack fetched full text, with DOI links and browser settings."""
    resolved_dir = project_dir.resolve()
    load_project_config(resolved_dir, as_json=json_output)

    try:
        b_prefs = resolve_effective_browser_prefs()
    except UserConfigError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    with Repository.for_project(resolved_dir) as repo:
        items = collect_gap_items(repo, tier=tier, limit=limit)

    resolved_app = resolve_browser_app_name(b_prefs.app)
    opencli_available = bool(shutil.which("opencli"))
    dispatch = compute_browser_dispatch(
        mode=b_prefs.mode,
        resolved_app=resolved_app,
        opencli_available=opencli_available,
    )
    dl_dir = b_prefs.downloads_dir or "~/Downloads"
    browser_flag = f' --browser "{resolved_app}"' if resolved_app else ""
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
            "opencli_available": opencli_available,
            "dispatch": dispatch,
            "open_command": open_command,
            "ingest_command": ingest_command,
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
    except UserConfigError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    with Repository.for_project(resolved_dir) as repo:
        items = collect_gap_items(repo, tier=tier, paper_refs=paper, limit=limit)

    opened: list[dict[str, Any]] = []
    errors: list[str] = []
    for it in items:
        url = it.get("url")
        if not url:
            errors.append(f"{it['citekey']}: no DOI or OA URL available.")
            continue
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
