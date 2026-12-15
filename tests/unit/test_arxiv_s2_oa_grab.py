"""Comprehensive tests for arXiv, Semantic Scholar, Unpaywall/OA cascade, grab, lookup, and watch."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from get_paper.cli.app import app
from get_paper.connectors.arxiv import (
    ARXIV_API_URL,
    ArxivConnector,
    build_arxiv_search_query,
    normalize_arxiv_id,
    parse_arxiv_atom,
)
from get_paper.connectors.oa_cascade import (
    UNPAYWALL_BASE_URL,
    UnpaywallResolver,
    download_oa_pdf_cascade,
)
from get_paper.connectors.openalex import OPENALEX_BASE_URL, OpenAlexConnector
from get_paper.connectors.semantic_scholar import S2_BASE_URL, SemanticScholarConnector
from get_paper.db.repository import Repository
from get_paper.exporters.bibtex import format_bibtex_entry
from get_paper.models import Identifier, PaperDecision, PaperRecord
from get_paper.pipelines.add import classify_ref, parse_paper_refs_from_text
from get_paper.scheduler.cache import PolicyAwareCache
from get_paper.scheduler.rate_limiter import TokenBucketRateLimiter
from get_paper.user_config import (
    USER_CONFIG_ENV_VAR,
    resolve_effective_s2_auth,
    resolve_effective_unpaywall_email,
    set_user_config_value,
)
from tests.conftest import make_openalex_work

runner = CliRunner()

FAKE_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n" + (b"x" * 1200)
FAKE_TAR_GZ_BYTES = b"\x1f\x8b\x08\x00fake-latex-tar-gz-archive-content"

SAMPLE_ARXIV_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"
      xmlns:arxiv="http://arxiv.org/schemas/atom">
  <opensearch:totalResults>1</opensearch:totalResults>
  <entry>
    <id>http://arxiv.org/abs/1706.03762v7</id>
    <updated>2023-08-02T00:41:18Z</updated>
    <published>2017-06-12T17:57:34Z</published>
    <title>Attention Is All You Need</title>
    <summary>The dominant sequence transduction models are based on complex recurrent or convolutional neural networks. We propose a new simple network architecture, the Transformer, based solely on attention mechanisms.</summary>
    <author><name>Ashish Vaswani</name></author>
    <author><name>Noam Shazeer</name></author>
    <arxiv:primary_category term="cs.CL"/>
    <category term="cs.CL"/>
    <category term="cs.LG"/>
    <link title="pdf" href="http://arxiv.org/pdf/1706.03762v7" rel="related" type="application/pdf"/>
  </entry>
</feed>
"""

SAMPLE_ARXIV_HTML = (
    "<html><body><article><h1>Attention Is All You Need</h1>"
    "<section><h2>1 Introduction</h2><p>"
    + (
        "Recurrent models typically factor computation along symbol positions of input and output sequences. "
        * 30
    )
    + "</p></section></article></body></html>"
)


def test_arxiv_id_normalization_and_query_builder() -> None:
    assert normalize_arxiv_id("1706.03762") == "1706.03762"
    assert normalize_arxiv_id("1706.03762v7") == "1706.03762"
    assert normalize_arxiv_id("1706.03762v7", keep_version=True) == "1706.03762v7"
    assert normalize_arxiv_id("arXiv:2301.07041v2") == "2301.07041"
    assert normalize_arxiv_id("https://arxiv.org/abs/1706.03762v7") == "1706.03762"
    assert normalize_arxiv_id("https://arxiv.org/pdf/1706.03762.pdf") == "1706.03762"
    assert normalize_arxiv_id("https://arxiv.org/html/2401.12345v1") == "2401.12345"
    assert normalize_arxiv_id("10.48550/arXiv.1706.03762") == "1706.03762"
    assert normalize_arxiv_id("hep-th/9901001v3") == "hep-th/9901001"
    assert normalize_arxiv_id("37292480") is None
    assert normalize_arxiv_id("10.1038/s41586-021-03819-2") is None

    q = build_arxiv_search_query(
        '"quantum machine learning"',
        categories=["quant-ph", "cs.LG"],
        author="Vaswani",
        since_days=7,
        now_utc=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
    )
    assert 'all:"quantum machine learning"' in q
    assert "(cat:quant-ph OR cat:cs.LG)" in q
    assert 'au:"Vaswani"' in q
    assert "submittedDate:[202612071200 TO 202612142359]" in q

    # Preserve already-fielded arXiv queries intact
    assert (
        build_arxiv_search_query('ti:"Transformer" AND cat:cs.CL')
        == 'ti:"Transformer" AND cat:cs.CL'
    )

    # Ref classifier & file extraction
    assert classify_ref("1706.03762") == ("arxiv_id", "1706.03762")
    assert classify_ref("https://arxiv.org/abs/2301.07041v2") == ("arxiv_id", "2301.07041")
    assert classify_ref("hep-th/9901001") == ("arxiv_id", "hep-th/9901001")
    extracted = parse_paper_refs_from_text(
        "Read https://arxiv.org/abs/1706.03762v7 and arXiv:2301.07041 and 10.1038/s41586-021-03819-2"
    )
    assert "arXiv:1706.03762" in extracted
    assert "arXiv:2301.07041" in extracted
    assert "10.1038/s41586-021-03819-2" in extracted


def test_parse_arxiv_atom_and_bibtex_and_openalex_multi_oa() -> None:
    recs, total = parse_arxiv_atom(SAMPLE_ARXIV_ATOM)
    assert total == 1
    assert len(recs) == 1
    r = recs[0]
    assert r["arxiv_id"] == "1706.03762"
    assert r["arxiv_id_versioned"] == "1706.03762v7"
    assert r["year"] == 2017
    assert r["primary_category"] == "cs.CL"
    assert r["pdf_url"].endswith(".pdf")

    with ArxivConnector() as ax:
        paper = ax.normalize(r)
    assert paper.id == "arxiv:1706.03762"
    assert paper.get_identifier("arxiv_id") == "1706.03762"
    assert paper.is_oa is True
    bib = format_bibtex_entry(paper.model_copy(update={"citekey": "vaswani2017attention"}))
    assert "eprint = {1706.03762}" in bib
    assert "archivePrefix = {arXiv}" in bib

    # OpenAlex multi-location OA prefers repository PDF & extracts arxiv_id from 10.48550/arXiv.*
    raw_oa = make_openalex_work(
        wid="W2963403868",
        doi="https://doi.org/10.48550/arxiv.1706.03762",
        title="Attention Is All You Need",
        year=2017,
    )
    raw_oa["primary_location"] = {
        "source": {"display_name": "Publisher", "type": "journal"},
        "landing_page_url": "https://publisher.example/landing",
        "pdf_url": None,
    }
    raw_oa["locations"] = [
        {
            "source": {"display_name": "arXiv", "type": "repository"},
            "pdf_url": "https://arxiv.org/pdf/1706.03762.pdf",
            "landing_page_url": "https://arxiv.org/abs/1706.03762",
        }
    ]
    with OpenAlexConnector() as oa:
        oa_paper = oa.normalize(raw_oa)
    assert oa_paper.get_identifier("arxiv_id") == "1706.03762"
    assert oa_paper.oa_url == "https://arxiv.org/pdf/1706.03762.pdf"


def test_user_config_s2_and_unpaywall_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))
    monkeypatch.delenv("S2_API_KEY", raising=False)
    monkeypatch.delenv("UNPAYWALL_EMAIL", raising=False)
    monkeypatch.delenv("OPENALEX_MAILTO", raising=False)

    set_user_config_value("openalex.mailto", "lab@westlake.edu.cn", path=cfg_file)
    uw = resolve_effective_unpaywall_email(config_path=cfg_file)
    assert uw.email == "lab@westlake.edu.cn"
    assert uw.email_source == "user_config:openalex.mailto"

    set_user_config_value("unpaywall.email", "oa@westlake.edu.cn", path=cfg_file)
    uw2 = resolve_effective_unpaywall_email(config_path=cfg_file)
    assert uw2.email == "oa@westlake.edu.cn"
    assert uw2.email_source == "user_config"

    s2_default = resolve_effective_s2_auth(config_path=cfg_file)
    assert s2_default.api_key is None
    assert s2_default.requests_per_second == 1.0

    res = runner.invoke(app, ["config", "set", "s2.api_key", "s2_secret_token_9999", "--json"])
    assert res.exit_code == 0, res.output
    assert "s2_secret_token_9999" not in res.output
    s2_authed = resolve_effective_s2_auth(config_path=cfg_file)
    assert s2_authed.api_key == "s2_secret_token_9999"
    assert s2_authed.requests_per_second == 5.0


@respx.mock
def test_unpaywall_repository_ranking_and_oa_pdf_cascade(tmp_path: Path) -> None:
    doi = "10.1038/s41586-021-03819-2"
    respx.get(f"{UNPAYWALL_BASE_URL}/{doi}").mock(
        return_value=httpx.Response(
            200,
            json={
                "is_oa": True,
                "oa_status": "gold",
                "best_oa_location": {
                    "host_type": "publisher",
                    "url_for_pdf": "https://publisher.example/blocked.pdf",
                    "url_for_landing_page": "https://publisher.example/article",
                    "license": "cc-by",
                },
                "oa_locations": [
                    {
                        "host_type": "publisher",
                        "url_for_pdf": "https://publisher.example/blocked.pdf",
                    },
                    {
                        "host_type": "repository",
                        "url_for_pdf": "https://repo.example/alphafold.pdf",
                    },
                ],
            },
        )
    )
    respx.get("https://repo.example/alphafold.pdf").mock(
        return_value=httpx.Response(
            200, content=FAKE_PDF_BYTES, headers={"Content-Type": "application/pdf"}
        )
    )

    cache = PolicyAwareCache(tmp_path / "uw_cache")
    limiter = TokenBucketRateLimiter(100.0, clock_fn=lambda: 0.0, sleep_fn=lambda _: None)
    paper = PaperRecord(
        id=f"doi:{doi}",
        citekey="jumper2021highly",
        title="Highly accurate protein structure prediction with AlphaFold",
        publication_year=2021,
        is_oa=True,
        identifiers=[Identifier(id_type="doi", id_value=doi, source="openalex")],
    )
    dest = tmp_path / "papers" / "jumper2021highly.pdf"

    with UnpaywallResolver(email="lab@westlake.edu.cn", cache=cache, rate_limiter=limiter) as uw:
        # Repository PDF should be ranked ahead of publisher PDF
        info = uw.lookup(doi)
        assert info is not None
        assert info.pdf_urls[0] == "https://repo.example/alphafold.pdf"

        dl = download_oa_pdf_cascade(paper, dest_pdf_path=dest, unpaywall=uw)
        assert dl.status == "downloaded"
        assert dl.source == "unpaywall"
        assert dl.pdf_path == dest
        assert dest.read_bytes() == FAKE_PDF_BYTES

        # Second call hits local idempotent cache without re-downloading
        dl2 = download_oa_pdf_cascade(paper, dest_pdf_path=dest, unpaywall=uw)
        assert dl2.status == "cached"
        assert dl2.source == "local_cache"


@respx.mock
def test_s2_title_match_guard_and_oa_pdf_fallback(tmp_path: Path) -> None:
    respx.get(f"{S2_BASE_URL}/paper/search/match").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {
                        "paperId": "s2_abc123",
                        "title": "Attention Is All You Need",
                        "year": 2017,
                        "venue": "NeurIPS",
                        "citationCount": 120000,
                        "isOpenAccess": True,
                        "openAccessPdf": {"url": "https://s2-mirror.example/attention.pdf"},
                        "externalIds": {"ArXiv": "1706.03762"},
                        "authors": [{"authorId": "1", "name": "Ashish Vaswani"}],
                    }
                ]
            },
        )
    )
    limiter = TokenBucketRateLimiter(100.0, clock_fn=lambda: 0.0, sleep_fn=lambda _: None)
    with SemanticScholarConnector(rate_limiter=limiter) as s2:
        matched = s2.match_title("Attention Is All You Need")
        assert matched is not None
        assert matched.get_identifier("arxiv_id") == "1706.03762"
        assert matched.get_identifier("s2_id") == "s2_abc123"

        # Completely unrelated title must be rejected by similarity guard!
        rejected = s2.match_title("Single-Cell Chromatin Accessibility in Mouse Liver")
        assert rejected is None


@respx.mock
def test_cli_grab_arxiv_latex_and_query_and_universal_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(tmp_path / "config.toml"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache_home"))

    respx.get(ARXIV_API_URL).mock(return_value=httpx.Response(200, text=SAMPLE_ARXIV_ATOM))
    respx.get(f"{OPENALEX_BASE_URL}/works").mock(
        return_value=httpx.Response(200, json={"meta": {"count": 0}, "results": []})
    )
    respx.get("https://arxiv.org/pdf/1706.03762.pdf").mock(
        return_value=httpx.Response(
            200, content=FAKE_PDF_BYTES, headers={"Content-Type": "application/pdf"}
        )
    )
    respx.get("https://arxiv.org/e-print/1706.03762").mock(
        return_value=httpx.Response(
            200, content=FAKE_TAR_GZ_BYTES, headers={"Content-Type": "application/x-eprint-tar"}
        )
    )

    out_dir = tmp_path / "grabbed"
    res = runner.invoke(
        app,
        ["grab", "1706.03762", "--include-latex", "--out", str(out_dir), "--json"],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["ok"] is True
    assert data["metrics"]["downloaded"] == 1
    assert data["metrics"]["latex_downloaded"] == 1
    item = data["items"][0]
    assert item["arxiv_id"] == "1706.03762"
    assert item["oa_source"] == "arxiv"
    assert Path(item["pdf_path"]).read_bytes() == FAKE_PDF_BYTES
    assert Path(item["latex_path"]).read_bytes() == FAKE_TAR_GZ_BYTES

    meta = json.loads((out_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["count"] == 1
    assert meta["papers"][0]["identifiers"]["arxiv_id"] == "1706.03762"
    bib = (out_dir / "references.bib").read_text(encoding="utf-8")
    assert "eprint = {1706.03762}" in bib
    assert "archivePrefix = {arXiv}" in bib

    # Re-running grab hits local PDF cache idempotently
    res_cached = runner.invoke(app, ["grab", "1706.03762", "--out", str(out_dir), "--json"])
    assert res_cached.exit_code == 0, res_cached.output
    assert json.loads(res_cached.output)["metrics"]["cached"] == 1

    # Query-mode grab (--query --source arxiv --category)
    out_q = tmp_path / "grabbed_q"
    res_q = runner.invoke(
        app,
        [
            "grab",
            "--query",
            "Attention Transformer",
            "--source",
            "arxiv",
            "--category",
            "cs.CL",
            "--limit",
            "5",
            "--out",
            str(out_q),
            "--json",
        ],
    )
    assert res_q.exit_code == 0, res_q.output
    assert json.loads(res_q.output)["metrics"]["downloaded"] == 1

    # Universal lookup with arXiv ID -> BibTeX
    res_lk = runner.invoke(app, ["lookup", "1706.03762", "--format", "bibtex"])
    assert res_lk.exit_code == 0, res_lk.output
    assert "archivePrefix = {arXiv}" in res_lk.output

    # Search --source arxiv
    res_s = runner.invoke(
        app,
        ["search", "Transformer", "--source", "arxiv", "--category", "cs.CL", "--json"],
    )
    assert res_s.exit_code == 0, res_s.output
    s_data = json.loads(res_s.output)
    assert s_data["source"] == "arxiv"
    assert s_data["samples"][0]["arxiv_id"] == "1706.03762"


@respx.mock
def test_multi_source_sync_watch_and_arxiv_html_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(tmp_path / "config.toml"))
    proj = tmp_path / "arxiv-watch"
    assert (
        runner.invoke(
            app,
            [
                "init",
                str(proj),
                "--project",
                "arxiv-watch",
                "--question",
                "Transformer architectures",
                "--query",
                "Attention Is All You Need",
                "--json",
            ],
        ).exit_code
        == 0
    )

    # Enable arXiv alongside OpenAlex in literature.yml
    lit = proj / "literature.yml"
    lit.write_text(
        lit.read_text(encoding="utf-8").replace(
            "    requests_per_second: 5.0\n",
            "    requests_per_second: 5.0\n  arxiv:\n    enabled: true\n    query: 'Transformer'\n    categories:\n      - cs.CL\n    requests_per_second: 5.0\n",
            1,
        ),
        encoding="utf-8",
    )

    oa_work = make_openalex_work(
        wid="W2963403868",
        doi="https://doi.org/10.48550/arxiv.1706.03762",
        title="Attention Is All You Need",
        year=2017,
        no_abstract=True,
    )
    respx.get(f"{OPENALEX_BASE_URL}/works").mock(
        return_value=httpx.Response(
            200, json={"meta": {"count": 1, "next_cursor": None}, "results": [oa_work]}
        )
    )
    respx.get(ARXIV_API_URL).mock(return_value=httpx.Response(200, text=SAMPLE_ARXIV_ATOM))
    respx.get("https://arxiv.org/html/1706.03762").mock(
        return_value=httpx.Response(
            200, text=SAMPLE_ARXIV_HTML, headers={"Content-Type": "text/html; charset=utf-8"}
        )
    )

    # Multi-source watch (OpenAlex + arXiv) deduplicates via arxiv_id and fills missing abstract!
    res_watch = runner.invoke(
        app,
        ["watch", "--project-dir", str(proj), "--weekly", "--since-days", "7", "--json"],
    )
    assert res_watch.exit_code == 0, res_watch.output
    w_data = json.loads(res_watch.output)
    assert w_data["ok"] is True
    assert (proj / "outputs" / "weekly_digest.md").is_file()

    with Repository.for_project(proj) as repo:
        papers = repo.list_papers()
        assert len(papers) == 1
        p = papers[0]
        assert p.get_identifier("arxiv_id") == "1706.03762"
        assert p.abstract and "Transformer" in p.abstract
        assert repo.resolve_paper_ref("1706.03762") is not None
        repo.upsert_decision(PaperDecision(paper_id=p.id, tier="must_read", relevance_score=0.99))

    # Workspace `fetch --source arxiv` grabs native arXiv HTML5 directly (zero PDF parsing!)
    res_fetch = runner.invoke(
        app,
        ["fetch", "--project-dir", str(proj), "--tier", "must_read", "--source", "arxiv", "--json"],
    )
    assert res_fetch.exit_code == 0, res_fetch.output
    f_data = json.loads(res_fetch.output)
    assert f_data["metrics"]["fetched"] == 1
    assert f_data["items"][0]["source"] == "arxiv_html"
