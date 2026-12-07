"""Unit & CLI tests for selectable browser config, content-aware PDF matching, and `get-paper gaps`."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from get_paper.cli.app import app
from get_paper.cli.cmd_gaps import resolve_browser_app_name
from get_paper.connectors import fulltext as ft_mod
from get_paper.connectors.fulltext import LocalPDFIndex, extract_dois_from_text
from get_paper.db.repository import Repository
from get_paper.models import FullTextRecord, Identifier, PaperDecision, PaperRecord
from get_paper.user_config import USER_CONFIG_ENV_VAR

runner = CliRunner()


def test_browser_user_config_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))
    monkeypatch.delenv("GET_PAPER_BROWSER_MODE", raising=False)
    monkeypatch.delenv("GET_PAPER_BROWSER_APP", raising=False)
    monkeypatch.delenv("GET_PAPER_DOWNLOADS_DIR", raising=False)

    assert runner.invoke(app, ["config", "set", "browser.mode", "opencli", "--json"]).exit_code == 0
    assert runner.invoke(app, ["config", "set", "browser.app", "Arc", "--json"]).exit_code == 0
    assert (
        runner.invoke(
            app, ["config", "set", "browser.downloads_dir", "~/Downloads", "--json"]
        ).exit_code
        == 0
    )

    # Invalid browser mode rejected with exit code 2
    assert (
        runner.invoke(app, ["config", "set", "browser.mode", "invalid_mode", "--json"]).exit_code
        == 2
    )

    res_show = runner.invoke(app, ["config", "show", "--json"])
    assert res_show.exit_code == 0, res_show.output
    b_eff = json.loads(res_show.output)["effective"]["browser"]
    assert b_eff["mode"] == "opencli"
    assert b_eff["app"] == "Arc"
    assert b_eff["downloads_dir"] == "~/Downloads"


def test_extract_dois_and_content_aware_pdf_matching_with_zotero_recursive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dois = extract_dois_from_text(
        "Bioinformatics, 2026. https://doi.org/10.1093/bioinformatics/btag102. Also see 10.1038/s41592-024-02525-x,"
    )
    assert "10.1093/bioinformatics/btag102" in dois
    assert "10.1038/s41592-024-02525-x" in dois

    # Simulate ~/Downloads + recursive ~/Zotero/storage/<KEY>/
    dl_dir = tmp_path / "Downloads"
    zotero_nested = tmp_path / "Zotero" / "storage" / "AB12CD34"
    dl_dir.mkdir(parents=True)
    zotero_nested.mkdir(parents=True)

    pdf_by_suffix = dl_dir / "s41592-024-02525-x.pdf"
    pdf_by_doi = dl_dir / "1-s2.0-S2667237526000421-main.pdf"
    pdf_by_title_zotero = zotero_nested / "arbitrary_filename.pdf"
    for p in (pdf_by_suffix, pdf_by_doi, pdf_by_title_zotero):
        p.write_bytes(b"%PDF-1.5 dummy")

    previews = {
        pdf_by_doi.resolve(): "Cell Reports Methods 2026 DOI: 10.1016/j.crmeth.2026.101503 IAN omics system",
        pdf_by_title_zotero.resolve(): "Bioinformatics 2026 SummArIzeR simplifying cross-database enrichment result clustering and annotation via large language models",
        pdf_by_suffix.resolve(): "Nature Methods 2024",
    }
    monkeypatch.setattr(
        ft_mod,
        "extract_preview_from_pdf_file",
        lambda path, max_pages=2: previews.get(path.resolve(), ""),
    )

    p_suffix = PaperRecord(
        id="doi:10.1038/s41592-024-02525-x",
        citekey="hu2024evaluation",
        title="Evaluation of large language models for discovery of gene set function",
        identifiers=[
            Identifier(id_type="doi", id_value="10.1038/s41592-024-02525-x", source="openalex")
        ],
    )
    p_doi = PaperRecord(
        id="doi:10.1016/j.crmeth.2026.101503",
        citekey="nagarajan2026ian",
        title="IAN, an intelligent system for omics data analysis and discovery",
        identifiers=[
            Identifier(id_type="doi", id_value="10.1016/j.crmeth.2026.101503", source="openalex")
        ],
    )
    p_title = PaperRecord(
        id="doi:10.1093/bioinformatics/btag102",
        citekey="brinkmann2026summarizer",
        title="SummArIzeR: simplifying cross-database enrichment result clustering and annotation via large language models",
        identifiers=[
            Identifier(id_type="doi", id_value="10.1093/bioinformatics/btag102", source="openalex")
        ],
    )

    idx = LocalPDFIndex([dl_dir, tmp_path / "Zotero" / "storage"], recursive=True)
    m1, method1 = idx.match(p_suffix)
    assert m1 == pdf_by_suffix.resolve() and method1 == "filename"

    m2, method2 = idx.match(p_doi)
    assert m2 == pdf_by_doi.resolve() and method2 == "pdf_first_page_doi"

    m3, method3 = idx.match(p_title)
    assert m3 == pdf_by_title_zotero.resolve() and method3 == "pdf_first_page_title"


def test_gaps_list_open_and_recursive_local_pdf_ingest_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))
    monkeypatch.delenv("GET_PAPER_BROWSER_MODE", raising=False)
    monkeypatch.delenv("GET_PAPER_BROWSER_APP", raising=False)
    monkeypatch.delenv("GET_PAPER_DOWNLOADS_DIR", raising=False)

    proj = tmp_path / "gaps-proj"
    assert (
        runner.invoke(app, ["init", str(proj), "--project", "gaps-proj", "--json"]).exit_code == 0
    )

    with Repository.for_project(proj) as repo:
        p_done = PaperRecord(
            id="doi:10.1038/s41592-025-02748-6",
            title="GeneAgent already fetched",
            identifiers=[
                Identifier(id_type="doi", id_value="10.1038/s41592-025-02748-6", source="openalex")
            ],
        )
        p_gap = PaperRecord(
            id="doi:10.1093/bioinformatics/btag102",
            title="SummArIzeR: simplifying cross-database enrichment result clustering",
            publication_year=2026,
            identifiers=[
                Identifier(
                    id_type="doi", id_value="10.1093/bioinformatics/btag102", source="openalex"
                )
            ],
        )
        id_done, _, _ = repo.upsert_paper(p_done)
        id_gap, _, _ = repo.upsert_paper(p_gap)
        repo.upsert_decision(
            PaperDecision(paper_id=id_done, tier="must_read", relevance_score=0.95)
        )
        repo.upsert_decision(PaperDecision(paper_id=id_gap, tier="must_read", relevance_score=0.90))
        repo.upsert_fulltext(
            FullTextRecord(
                paper_id=id_done,
                status="fetched",
                source="springer_openaccess",
                access_type="open_access",
                local_path="data/fulltext/done.txt",
                char_count=5000,
            )
        )
        repo.upsert_fulltext(
            FullTextRecord(
                paper_id=id_gap,
                status="entitlement_denied",
                source="openalex_oa",
                access_type="none",
                entitlement_note="HTTP 403",
            )
        )

    # 1. `gaps list` reports only the missing paper (excludes already fetched)
    res_list = runner.invoke(app, ["gaps", "list", "--project-dir", str(proj), "--json"])
    assert res_list.exit_code == 0, res_list.output
    list_data = json.loads(res_list.output)
    assert list_data["count"] == 1
    assert list_data["items"][0]["doi"] == "10.1093/bioinformatics/btag102"
    assert list_data["items"][0]["url"] == "https://doi.org/10.1093/bioinformatics/btag102"

    # 2. `gaps open --browser chrome --dry-run` resolves macOS alias & previews cleanly
    res_open = runner.invoke(
        app,
        ["gaps", "open", "--project-dir", str(proj), "--browser", "chrome", "--dry-run", "--json"],
    )
    assert res_open.exit_code == 0, res_open.output
    open_data = json.loads(res_open.output)
    assert open_data["ok"] is True
    assert open_data["dry_run"] is True
    assert len(open_data["items"]) == 1
    if sys.platform == "darwin":
        assert resolve_browser_app_name("chrome") == "Google Chrome"
        assert open_data["browser_app"] == "Google Chrome"

    # 3. Drop arbitrarily named PDF in nested Zotero-style dir -> `fetch --source local_pdf --recursive` ingests it!
    zot_sub = tmp_path / "zotero_storage" / "XYZ98765"
    zot_sub.mkdir(parents=True)
    raw_pdf = zot_sub / "paper_download_001.pdf"
    raw_pdf.write_bytes(b"%PDF-1.5 dummy")

    monkeypatch.setattr(
        ft_mod,
        "extract_preview_from_pdf_file",
        lambda path, max_pages=2: "DOI: 10.1093/bioinformatics/btag102 SummArIzeR",
    )
    monkeypatch.setattr(
        ft_mod,
        "extract_text_from_pdf_file",
        lambda path: "SummArIzeR full text extracted from Zotero storage PDF. " * 20,
    )

    res_ingest = runner.invoke(
        app,
        [
            "fetch",
            "--project-dir",
            str(proj),
            "--source",
            "local_pdf",
            "--pdfs-dir",
            str(tmp_path / "zotero_storage"),
            "--recursive",
            "--tier",
            "must_read",
            "--json",
        ],
    )
    assert res_ingest.exit_code == 0, res_ingest.output
    ing_data = json.loads(res_ingest.output)
    assert ing_data["metrics"]["fetched"] == 1
    assert any("pdf_first_page_doi" in it["entitlement_note"] for it in ing_data["items"])
