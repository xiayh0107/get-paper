"""`get-paper fetch` command: compliant full-text retrieval via institutional APIs, Europe PMC, OA, and local PDFs."""

from __future__ import annotations

from pathlib import Path

import typer
from rich.table import Table

from get_paper.cli.common import (
    EXIT_NETWORK,
    EXIT_QUOTA,
    EXIT_VALIDATION,
    console,
    emit_json,
    err_console,
    fail_cli,
    load_project_config,
    make_pubmed_connector,
    make_s2_connector,
    make_unpaywall_resolver,
)
from get_paper.connectors.elsevier import ElsevierConnector
from get_paper.connectors.fulltext import EuropePMCConnector, NCBIPMCConnector
from get_paper.connectors.oa_cascade import UnpaywallResolver
from get_paper.connectors.pubmed import PubMedConnector
from get_paper.connectors.semantic_scholar import SemanticScholarConnector
from get_paper.connectors.springer import SpringerNatureConnector
from get_paper.connectors.wiley import WileyTDMConnector
from get_paper.db.repository import Repository
from get_paper.pipelines.fetch import VALID_FETCH_SOURCES, run_fetch_pipeline
from get_paper.user_config import (
    UserConfigError,
    resolve_effective_browser_prefs,
    resolve_effective_elsevier_auth,
    resolve_effective_ncbi_auth,
    resolve_effective_springer_auth,
    resolve_effective_wiley_auth,
)


def fetch_command(
    project_dir: Path = typer.Option(
        Path("."),
        "--project-dir",
        "-C",
        help="Research project directory containing literature.yml.",
    ),
    tier: str = typer.Option(
        "must_read",
        "--tier",
        help="Queue tier to fetch: must_read | skim | check_entitlement | all.",
    ),
    paper: list[str] | None = typer.Option(
        None,
        "--paper",
        help="Specific paper DOI, citekey, or paper_id to fetch (repeatable; overrides --tier).",
    ),
    pdf: Path | None = typer.Option(
        None,
        "--pdf",
        help="Explicit local PDF file to attach (requires a single --paper reference).",
    ),
    pdfs_dir: Path | None = typer.Option(
        None,
        "--pdfs-dir",
        help="Directory to scan for user-downloaded PDFs (e.g. ~/Downloads or ~/Zotero/storage; default: <project-dir>/pdfs).",
    ),
    recursive: bool = typer.Option(
        False,
        "--recursive",
        "-r",
        help="Recursively scan subdirectories of --pdfs-dir (useful for ~/Zotero/storage).",
    ),
    source: str = typer.Option(
        "auto",
        "--source",
        "-s",
        help=(
            "Full-text channel: auto | arxiv | ncbi_pmc | elsevier | wiley | springer | "
            "europe_pmc | unpaywall | s2 | biorxiv | oa | local_pdf."
        ),
    ),
    limit: int = typer.Option(
        20,
        "--limit",
        "-n",
        min=1,
        max=200,
        help="Maximum papers to process in one fetch run.",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Re-fetch papers that already have a cached full text.",
    ),
    prefer_pdf: bool = typer.Option(
        False,
        "--prefer-pdf",
        help="Prefer direct OA PDFs (preserving figures in pdfs/) before XML-only channels.",
    ),
    include_si: bool = typer.Option(
        False,
        "--include-si",
        help=(
            "Also download publicly accessible supplementary materials into gitignored "
            "`pdfs/suppl/<citekey>/` (Nature/Springer ESM, Elsevier CDN, Europe PMC)."
        ),
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview which papers and channels would be queried without writing files.",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON output."),
) -> None:
    """Retrieve compliant full text via local PDFs, Europe PMC, Elsevier, Wiley TDM, Springer Nature, and OA URLs."""
    if source not in VALID_FETCH_SOURCES:
        fail_cli(
            f"Unsupported source '{source}'. Choose from: {', '.join(VALID_FETCH_SOURCES)}.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )
    if pdf is not None and (not paper or len(paper) != 1):
        fail_cli(
            "`--pdf` requires exactly one `--paper <citekey-or-doi>` argument.",
            as_json=json_output,
            code=EXIT_VALIDATION,
        )

    resolved_dir = project_dir.resolve()
    config = load_project_config(resolved_dir, as_json=json_output)

    try:
        els_auth = resolve_effective_elsevier_auth()
        wiley_auth = resolve_effective_wiley_auth()
        springer_auth = resolve_effective_springer_auth()
        ncbi_auth = resolve_effective_ncbi_auth()
        browser_prefs = resolve_effective_browser_prefs()
    except UserConfigError as exc:
        fail_cli(str(exc), as_json=json_output, code=EXIT_VALIDATION)

    extra_pdf_dirs: list[Path] = []
    if pdfs_dir is None and browser_prefs.downloads_dir:
        extra_pdf_dirs.append(Path(browser_prefs.downloads_dir).expanduser())
    elif pdfs_dir is not None:
        # Always include project pdfs/ alongside custom --pdfs-dir
        extra_pdf_dirs.append(resolved_dir / "pdfs")

    perm_warn = (
        els_auth.permission_warning
        or wiley_auth.permission_warning
        or springer_auth.permission_warning
    )
    if perm_warn and not json_output:
        err_console.print(f"[yellow]Warning:[/yellow] {perm_warn}")

    elsevier_conn: ElsevierConnector | None = None
    if els_auth.api_key and source in ("auto", "elsevier"):
        elsevier_conn = ElsevierConnector(
            api_key=els_auth.api_key,
            insttoken=els_auth.insttoken,
            requests_per_second=els_auth.requests_per_second,
        )
    wiley_conn: WileyTDMConnector | None = None
    if wiley_auth.tdm_token and source in ("auto", "wiley"):
        wiley_conn = WileyTDMConnector(
            tdm_token=wiley_auth.tdm_token,
            requests_per_second=wiley_auth.requests_per_second,
        )
    springer_conn: SpringerNatureConnector | None = None
    if springer_auth.has_any_key and source in ("auto", "springer"):
        springer_conn = SpringerNatureConnector(
            api_key=springer_auth.api_key,
            tdm_credential=springer_auth.tdm_credential,
            requests_per_second=springer_auth.requests_per_second,
        )
    pubmed_conn: PubMedConnector | None = None
    ncbi_pmc_conn: NCBIPMCConnector | None = None
    if source in ("auto", "ncbi_pmc"):
        pubmed_conn = make_pubmed_connector(resolved_dir, config, as_json=json_output)
        ncbi_pmc_conn = NCBIPMCConnector(
            email=ncbi_auth.email,
            api_key=ncbi_auth.api_key,
            requests_per_second=ncbi_auth.requests_per_second,
            pubmed=pubmed_conn,
        )
    epmc_conn: EuropePMCConnector | None = (
        EuropePMCConnector() if source in ("auto", "europe_pmc") else None
    )
    unpaywall_res: UnpaywallResolver | None = (
        make_unpaywall_resolver(resolved_dir, config, as_json=json_output)
        if source in ("auto", "unpaywall")
        else None
    )
    s2_conn: SemanticScholarConnector | None = (
        make_s2_connector(resolved_dir, config, as_json=json_output)
        if source in ("auto", "s2")
        else None
    )

    try:
        with Repository.for_project(resolved_dir) as repo:
            outcome = run_fetch_pipeline(
                project_dir=resolved_dir,
                config=config,
                repo=repo,
                elsevier=elsevier_conn,
                wiley=wiley_conn,
                springer=springer_conn,
                ncbi_pmc=ncbi_pmc_conn,
                europe_pmc=epmc_conn,
                unpaywall=unpaywall_res,
                s2=s2_conn,
                tier=tier,
                paper_refs=paper,
                explicit_pdf=pdf,
                pdfs_dir=pdfs_dir,
                extra_pdf_dirs=extra_pdf_dirs,
                recursive_pdfs=recursive,
                source=source,
                limit=limit,
                force=force,
                prefer_pdf=prefer_pdf,
                include_si=include_si,
                dry_run=dry_run,
            )
    finally:
        if elsevier_conn is not None:
            elsevier_conn.close()
        if wiley_conn is not None:
            wiley_conn.close()
        if springer_conn is not None:
            springer_conn.close()
        if ncbi_pmc_conn is not None:
            ncbi_pmc_conn.close()
        if pubmed_conn is not None:
            pubmed_conn.close()
        if epmc_conn is not None:
            epmc_conn.close()
        if unpaywall_res is not None:
            unpaywall_res.close()
        if s2_conn is not None:
            s2_conn.close()

    payload = {
        "ok": outcome.run.status == "succeeded",
        "run_id": outcome.run.id,
        "status": outcome.run.status,
        "source": source,
        "policy_allow_full_text_mining": config.policy_profile.allow_full_text_mining,
        "elsevier_configured": bool(els_auth.api_key),
        "elsevier_insttoken_configured": bool(els_auth.insttoken),
        "wiley_configured": bool(wiley_auth.tdm_token),
        "springer_configured": springer_auth.has_any_key,
        "springer_tdm_configured": bool(springer_auth.tdm_credential),
        "metrics": outcome.run.metrics,
        "warnings": outcome.run.warnings,
        "errors": outcome.run.errors,
        "artifacts": {
            "entitlement_gaps_md": (
                str(outcome.entitlement_gaps_path) if outcome.entitlement_gaps_path else None
            ),
            "run_json": str(outcome.run_artifact_path) if outcome.run_artifact_path else None,
        },
        "items": [
            {
                "paper_id": it.paper_id,
                "citekey": it.citekey,
                "doi": it.doi,
                "title": it.title,
                "status": it.status,
                "source": it.source,
                "access_type": it.access_type,
                "char_count": it.char_count,
                "local_path": it.local_path,
                "pdf_path": it.pdf_path,
                "abstract_backfilled": it.abstract_backfilled,
                "entitlement_note": it.entitlement_note,
                "supplements": it.supplements,
            }
            for it in outcome.items
        ],
    }

    if json_output:
        emit_json(payload)
    else:
        style = "bold green" if outcome.run.status == "succeeded" else "bold yellow"
        console.print(
            f"[{style}]Full-text fetch {outcome.run.status}[/{style}] (`{outcome.run.id}`)"
        )
        console.print(
            f"  Fetched: {outcome.fetched_count} | Cached: {outcome.skipped_cached_count} | "
            f"Denied: {outcome.entitlement_denied_count} | Policy-restricted: {outcome.policy_restricted_count} | "
            f"Not found: {outcome.not_found_count} | Failed: {outcome.failed_count}"
        )
        if outcome.abstracts_backfilled:
            console.print(f"  Backfilled missing abstracts: {outcome.abstracts_backfilled}")
        if outcome.supplements_count:
            console.print(f"  Supplements downloaded: {outcome.supplements_count}")
        if outcome.entitlement_gaps_path:
            console.print(f"  Entitlement gaps: {outcome.entitlement_gaps_path}")
        if outcome.run_artifact_path:
            console.print(f"  Audit: {outcome.run_artifact_path}")
        for w in outcome.run.warnings:
            console.print(f"  [yellow]Warning:[/yellow] {w}")
        for err in outcome.run.errors:
            console.print(f"  [red]Error:[/red] {err}")

        if outcome.items:
            table = Table(show_header=True, header_style="bold")
            table.add_column("Citekey")
            table.add_column("Status")
            table.add_column("Source")
            table.add_column("Access")
            table.add_column("Chars", justify="right")
            table.add_column("Note")
            for it in outcome.items:
                table.add_row(
                    it.citekey or it.paper_id,
                    it.status,
                    it.source,
                    it.access_type,
                    str(it.char_count) if it.char_count else "-",
                    it.entitlement_note[:90],
                )
            console.print(table)

    if outcome.quota_exceeded:
        raise typer.Exit(code=EXIT_QUOTA)
    if outcome.run.status == "failed":
        raise typer.Exit(code=EXIT_NETWORK)
