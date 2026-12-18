"""Tests for P1 upgrades: legal public supplementary materials (`--include-si`) across Nature/Springer, Elsevier CDN, and Europe PMC."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from get_paper.cli.app import app
from get_paper.connectors.openalex import OPENALEX_BASE_URL
from get_paper.connectors.supplements import (
    ELSEVIER_CDN_IMAGE_BASE,
    EUROPE_PMC_REST_BASE,
    detect_asset_kind,
    download_public_supplements,
    extract_springer_nature_esm_links,
    filename_from_content_disposition,
    is_external_repo_url,
    is_valid_supplement_file,
    sanitize_supplement_filename,
)
from get_paper.db.repository import Repository
from get_paper.models import FullTextRecord, Identifier, PaperDecision, PaperRecord
from get_paper.user_config import USER_CONFIG_ENV_VAR
from tests.conftest import make_openalex_work

runner = CliRunner()

FAKE_PDF = b"%PDF-1.6\n1 0 obj\n<< /Type /Catalog >>\nendobj\n" + (b"B" * 1500)


def _make_zip_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


FAKE_DOCX = _make_zip_bytes({"word/document.xml": b"<w:document>Figure S1</w:document>"})
FAKE_XLSX = _make_zip_bytes({"xl/workbook.xml": b"<workbook/>"})


def test_asset_magic_bytes_filenames_and_external_repo_filtering(tmp_path: Path) -> None:
    pdf_p = tmp_path / "s1.pdf"
    pdf_p.write_bytes(FAKE_PDF)
    assert is_valid_supplement_file(pdf_p) == (True, "pdf")

    docx_p = tmp_path / "mmc1.docx"
    docx_p.write_bytes(FAKE_DOCX)
    assert is_valid_supplement_file(docx_p) == (True, "office_zip")

    csv_p = tmp_path / "table_s1.csv"
    csv_p.write_text("gene,log2fc,padj\nTP53,2.4,0.001\n", encoding="utf-8")
    assert is_valid_supplement_file(csv_p) == (True, "text_data")

    html_p = tmp_path / "fake.docx"
    html_p.write_text(
        "<!DOCTYPE html><html><title>Just a moment...</title></html>", encoding="utf-8"
    )
    assert is_valid_supplement_file(html_p) == (False, "html_interstitial")
    assert detect_asset_kind(html_p) == "html_interstitial"

    empty_p = tmp_path / "empty.pdf"
    empty_p.write_bytes(b"")
    assert is_valid_supplement_file(empty_p) == (False, "empty")

    assert (
        filename_from_content_disposition("attachment; filename*=UTF-8''Table%20S1.xlsx")
        == "Table S1.xlsx"
    )
    assert filename_from_content_disposition('attachment; filename="mmc1.docx"') == "mmc1.docx"
    assert sanitize_supplement_filename("../../evil/path/Table S1.xlsx") == "Table_S1.xlsx"
    assert (
        sanitize_supplement_filename(
            "download",
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        == "download.xlsx"
    )

    assert is_external_repo_url("https://github.com/org/repo") is True
    assert is_external_repo_url("https://zenodo.org/records/12345") is True
    assert is_external_repo_url("https://media.springernature.com/original/MOESM1.pdf") is False


@respx.mock
def test_nature_esm_extraction_and_download_excludes_external_repos(tmp_path: Path) -> None:
    doi = "10.1038/s41592-025-02595-5"
    html_body = """
    <html><body>
      <a href="https://media.springernature.com/original/springer-static/esm/art%3A10.1038%2Fs41592-025-02595-5/MediaObjects/41592_2025_2595_MOESM1_ESM.pdf">Supplementary Information</a>
      <a href="https://media.springernature.com/original/springer-static/esm/art%3A10.1038%2Fs41592-025-02595-5/MediaObjects/41592_2025_2595_MOESM2_ESM.xlsx">Supplementary Table 1</a>
      <a href="https://media.springernature.com/lw685/springer-static/image/art%3A10.1038%2Fs41592-025-02595-5/MediaObjects/fig1.png">Fig 1 thumb</a>
      <a href="https://github.com/example/cool-method">Code availability</a>
    </body></html>
    """
    esm, ext = extract_springer_nature_esm_links(
        html_body, base_url="https://www.nature.com/articles/s41592-025-02595-5"
    )
    assert len(esm) == 2
    assert ext == ["https://github.com/example/cool-method"]

    respx.get("https://www.nature.com/articles/s41592-025-02595-5").mock(
        return_value=httpx.Response(200, text=html_body, headers={"Content-Type": "text/html"})
    )
    respx.get(esm[0][0]).mock(
        return_value=httpx.Response(
            200, content=FAKE_PDF, headers={"Content-Type": "application/pdf"}
        )
    )
    respx.get(esm[1][0]).mock(
        return_value=httpx.Response(
            200,
            content=FAKE_XLSX,
            headers={
                "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            },
        )
    )

    paper = PaperRecord(
        id=f"doi:{doi}",
        citekey="author2025nature",
        title="Nature Methods Paper",
        identifiers=[Identifier(id_type="doi", id_value=doi, source="openalex")],
    )
    si_dir = tmp_path / "suppl" / "author2025nature"
    out = download_public_supplements(paper, dest_dir=si_dir)
    assert out.status == "downloaded"
    assert len(out.files) == 2
    assert {f.kind for f in out.files} == {"pdf", "office_zip"}
    assert out.external_links == ["https://github.com/example/cool-method"]

    # Second run hits idempotent local cache
    out_cached = download_public_supplements(paper, dest_dir=si_dir)
    assert out_cached.status == "cached"
    assert len(out_cached.files) == 2


@respx.mock
def test_elsevier_cdn_extension_probe_and_pmc_zip_slip_guard(tmp_path: Path) -> None:
    doi = "10.1016/j.biomaterials.2026.124080"
    pii = "S0142961226001043"
    pmcid = "PMC12345678"

    # Elsevier CDN: mmc1.pdf -> 404, mmc1.docx -> 200 (HEAD + GET), mmc2.* -> 404 (stops!)
    respx.head(f"{ELSEVIER_CDN_IMAGE_BASE}/1-s2.0-{pii}-mmc1.pdf").mock(
        return_value=httpx.Response(404)
    )
    respx.head(f"{ELSEVIER_CDN_IMAGE_BASE}/1-s2.0-{pii}-mmc1.docx").mock(
        return_value=httpx.Response(
            200,
            headers={
                "Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            },
        )
    )
    respx.get(f"{ELSEVIER_CDN_IMAGE_BASE}/1-s2.0-{pii}-mmc1.docx").mock(
        return_value=httpx.Response(
            200,
            content=FAKE_DOCX,
            headers={
                "Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            },
        )
    )
    for ext in (".pdf", ".docx", ".xlsx", ".zip"):
        respx.head(f"{ELSEVIER_CDN_IMAGE_BASE}/1-s2.0-{pii}-mmc2{ext}").mock(
            return_value=httpx.Response(404)
        )

    # Europe PMC supplementaryFiles ZIP contains:
    #  - a duplicate of FAKE_DOCX (must be deduplicated by SHA-256!)
    #  - a unique extra Table_S2.xlsx (must be extracted!)
    #  - a zip-slip traversal entry ../../escape.txt (must be rejected!)
    pmc_zip = _make_zip_bytes(
        {
            "duplicate_mmc1.docx": FAKE_DOCX,
            "Table_S2.xlsx": FAKE_XLSX,
            "../../escape.txt": b"evil traversal payload",
        }
    )
    respx.get(f"{EUROPE_PMC_REST_BASE}/{pmcid}/supplementaryFiles").mock(
        return_value=httpx.Response(
            200, content=pmc_zip, headers={"Content-Type": "application/zip"}
        )
    )

    paper = PaperRecord(
        id=f"doi:{doi}",
        citekey="li2026hydrogel",
        title="Biomimetic Hydrogel",
        oa_url=f"https://www.sciencedirect.com/science/article/pii/{pii}",
        identifiers=[
            Identifier(id_type="doi", id_value=doi, source="openalex"),
            Identifier(id_type="pmcid", id_value=pmcid, source="pubmed"),
        ],
    )
    si_dir = tmp_path / "suppl" / "li2026hydrogel"
    out = download_public_supplements(paper, dest_dir=si_dir)
    assert out.status == "downloaded"
    names = {f.filename for f in out.files}
    assert f"1-s2.0-{pii}-mmc1.docx" in names
    assert "Table_S2.xlsx" in names
    assert len(out.files) == 2  # duplicate skipped, zip-slip blocked!
    assert any("unsafe ZIP member" in w for w in out.warnings)
    assert not (tmp_path / "escape.txt").exists()


@respx.mock
def test_cli_grab_and_fetch_include_si_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(tmp_path / "config.toml"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache_home"))

    doi = "10.1038/s41586-026-00001-x"
    oa_work = make_openalex_work(
        wid="W9990001",
        doi=f"https://doi.org/{doi}",
        title="Single-Cell Supplement Benchmark",
        year=2026,
    )
    oa_work["open_access"] = {"is_oa": True, "oa_status": "gold", "oa_url": None}
    oa_work["best_oa_location"] = None
    oa_work["primary_location"] = {
        "source": {"display_name": "Nature", "type": "journal"},
        "landing_page_url": "https://www.nature.com/articles/s41586-026-00001-x",
        "pdf_url": None,
    }
    oa_work["locations"] = []

    respx.get(f"{OPENALEX_BASE_URL}/works").mock(
        return_value=httpx.Response(200, json={"meta": {"count": 1}, "results": [oa_work]})
    )
    respx.get("https://api.unpaywall.org/v2/" + doi).mock(
        return_value=httpx.Response(200, json={"is_oa": False, "oa_locations": []})
    )
    respx.get("https://api.semanticscholar.org/graph/v1/paper/DOI:" + doi).mock(
        return_value=httpx.Response(404)
    )
    respx.get("https://www.nature.com/articles/s41586-026-00001-x.pdf").mock(
        return_value=httpx.Response(
            200, content=FAKE_PDF, headers={"Content-Type": "application/pdf"}
        )
    )
    esm_url = "https://media.springernature.com/original/springer-static/esm/art%3A10.1038%2Fs41586-026-00001-x/MediaObjects/41586_2026_1_MOESM1_ESM.pdf"
    respx.get("https://www.nature.com/articles/s41586-026-00001-x").mock(
        return_value=httpx.Response(
            200,
            text=f'<html><body><a href="{esm_url}">Supplementary Info</a></body></html>',
            headers={"Content-Type": "text/html"},
        )
    )
    respx.get(esm_url).mock(
        return_value=httpx.Response(
            200, content=FAKE_PDF, headers={"Content-Type": "application/pdf"}
        )
    )

    out_dir = tmp_path / "grab_si"
    res = runner.invoke(app, ["grab", doi, "--include-si", "--out", str(out_dir), "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["metrics"]["downloaded"] == 1
    assert data["metrics"]["si_files_downloaded"] == 1
    item = data["items"][0]
    assert item["oa_source"] == "nature_oa"
    assert item["si_status"] == "downloaded"
    assert len(item["supplements"]) == 1
    assert item["supplements"][0]["path"].startswith("suppl/")
    assert (out_dir / item["supplements"][0]["path"]).is_file()

    # Workspace `fetch --include-si` downloads public SI even when main full text is already cached!
    proj = tmp_path / "proj_si"
    assert runner.invoke(app, ["init", str(proj), "--project", "proj-si", "--json"]).exit_code == 0
    (proj / "data" / "fulltext").mkdir(parents=True, exist_ok=True)
    (proj / "data" / "fulltext" / "cached.txt").write_text(
        "Full text already cached " * 40, encoding="utf-8"
    )
    with Repository.for_project(proj) as repo:
        pid, _, _ = repo.upsert_paper(
            PaperRecord(
                id=f"doi:{doi}",
                citekey="bench2026si",
                title="Single-Cell Supplement Benchmark",
                identifiers=[Identifier(id_type="doi", id_value=doi, source="openalex")],
            )
        )
        repo.upsert_decision(PaperDecision(paper_id=pid, tier="must_read", relevance_score=0.95))
        repo.upsert_fulltext(
            FullTextRecord(
                paper_id=pid,
                status="fetched",
                source="springer_openaccess",
                access_type="open_access",
                local_path="data/fulltext/cached.txt",
                char_count=960,
            )
        )

    res_f = runner.invoke(
        app,
        ["fetch", "--project-dir", str(proj), "--tier", "must_read", "--include-si", "--json"],
    )
    assert res_f.exit_code == 0, res_f.output
    fdata = json.loads(res_f.output)
    assert fdata["metrics"]["supplements_downloaded"] == 1
    assert len(fdata["items"][0]["supplements"]) == 1
    assert fdata["items"][0]["supplements"][0]["path"].startswith("pdfs/suppl/")
