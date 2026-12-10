"""Tests for PubMed XML ReferenceList isolation, PMCID normalization, NCBI PMC fulltext, and enrich."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
from typer.testing import CliRunner

from get_paper.cli.app import app
from get_paper.config import load_config, render_default_config
from get_paper.connectors.fulltext import NCBIPMCConnector
from get_paper.connectors.openalex import OpenAlexConnector, normalize_pmcid
from get_paper.connectors.pubmed import PubMedConnector, parse_pubmed_xml
from get_paper.db.repository import Repository
from get_paper.models import Identifier, PaperRecord
from get_paper.pipelines.enrich import run_enrich_pipeline
from get_paper.pipelines.fetch import run_fetch_pipeline

PUBMED_XML_WITH_REFLIST = """<?xml version="1.0" ?>
<PubmedArticleSet>
  <PubmedArticle>
    <MedlineCitation>
      <PMID>41766346</PMID>
      <Article>
        <Journal>
          <Title>Bioinformatics</Title>
          <JournalIssue><PubDate><Year>2026</Year></PubDate></JournalIssue>
        </Journal>
        <ArticleTitle>SummArIzeR: simplifying cross-database enrichment result clustering.</ArticleTitle>
        <Abstract>
          <AbstractText Label="MOTIVATION">Enrichment tools output redundant term lists.</AbstractText>
          <AbstractText Label="RESULTS">SummArIzeR clusters terms and annotates them with LLMs.</AbstractText>
        </Abstract>
      </Article>
    </MedlineCitation>
    <PubmedData>
      <ArticleIdList>
        <ArticleId IdType="pubmed">41766346</ArticleId>
        <ArticleId IdType="pmc">PMC13005729</ArticleId>
        <ArticleId IdType="doi">10.1093/bioinformatics/btag102</ArticleId>
      </ArticleIdList>
      <ReferenceList>
        <Reference>
          <ArticleIdList>
            <ArticleId IdType="pubmed">30944313</ArticleId>
            <ArticleId IdType="pmc">PMC6447622</ArticleId>
            <ArticleId IdType="doi">10.1038/s41467-019-09234-6</ArticleId>
          </ArticleIdList>
        </Reference>
      </ReferenceList>
    </PubmedData>
  </PubmedArticle>
</PubmedArticleSet>
"""

SAMPLE_PMC_JATS = """<?xml version="1.0" ?>
<pmc-articleset>
  <article>
    <front>
      <article-meta>
        <title-group><article-title>SummArIzeR full article</article-title></title-group>
        <abstract><p>Abstract text describing cross-database enrichment clustering.</p></abstract>
      </article-meta>
    </front>
    <body>
      <sec>
        <title>Introduction</title>
        <p>Gene set enrichment analysis routinely returns hundreds of redundant pathway terms across GO, KEGG, and Reactome, making manual biological interpretation difficult and time-consuming for bench scientists.</p>
      </sec>
      <sec>
        <title>Methods</title>
        <p>SummArIzeR computes gene overlap similarity, clusters redundant terms, pools statistical significance across databases, and queries large language models to synthesize concise biological labels with provenance.</p>
      </sec>
    </body>
  </article>
</pmc-articleset>
"""


def test_parse_pubmed_xml_ignores_reference_list_ids() -> None:
    """Regression test: ReferenceList/Reference/ArticleIdList must never overwrite article DOI/PMCID."""
    records = parse_pubmed_xml(PUBMED_XML_WITH_REFLIST)
    assert len(records) == 1
    rec = records[0]
    assert rec["pmid"] == "41766346"
    assert rec["pmcid"] == "PMC13005729"
    assert rec["doi"] == "10.1093/bioinformatics/btag102"
    assert "MOTIVATION:" in (rec["abstract"] or "")


def test_normalize_pmcid_and_openalex_normalization() -> None:
    assert normalize_pmcid("11725441") == "PMC11725441"
    assert normalize_pmcid("pmc11725441") == "PMC11725441"
    assert normalize_pmcid("https://www.ncbi.nlm.nih.gov/pmc/articles/11725441") == "PMC11725441"
    assert normalize_pmcid("https://pmc.ncbi.nlm.nih.gov/articles/PMC11725441/") == "PMC11725441"
    assert normalize_pmcid("not-a-pmc") is None

    oa = OpenAlexConnector()
    try:
        paper = oa.normalize(
            {
                "id": "https://openalex.org/W12345",
                "doi": "https://doi.org/10.1038/s41592-024-02525-x",
                "display_name": "Evaluation of large language models",
                "ids": {
                    "pmid": "https://pubmed.ncbi.nlm.nih.gov/39609565",
                    "pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/11725441",
                },
                "publication_year": 2024,
            }
        )
    finally:
        oa.close()

    assert paper.get_identifier("pmcid") == "PMC11725441"
    assert paper.get_identifier("pmid") == "39609565"


def test_ncbi_pmc_connector_auto_resolves_doi_and_fetches_jats(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "esearch.fcgi" in url:
            return httpx.Response(
                200, json={"esearchresult": {"count": "1", "idlist": ["41766346"]}}
            )
        if "efetch.fcgi" in url and "db=pubmed" in url:
            return httpx.Response(200, text=PUBMED_XML_WITH_REFLIST)
        if "efetch.fcgi" in url and "db=pmc" in url:
            assert "id=PMC13005729" in url
            return httpx.Response(200, text=SAMPLE_PMC_JATS)
        return httpx.Response(404)

    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    (tmp_path / "literature.yml").write_text(
        render_default_config(project="pmc-test", question="Test question", query="test"),
        encoding="utf-8",
    )
    config = load_config(tmp_path)

    with (
        PubMedConnector(client=mock_client, requests_per_second=100.0) as pm,
        NCBIPMCConnector(pubmed=pm, client=mock_client, requests_per_second=100.0) as ncbi_pmc,
        Repository.for_project(tmp_path) as repo,
    ):
        paper = PaperRecord(
            id="doi:10.1093/bioinformatics/btag102",
            citekey="brinkmann2026summarizer",
            title="SummArIzeR: simplifying cross-database enrichment result clustering",
            abstract=None,
            abstract_source="missing",
            publication_year=2026,
            is_oa=True,
            identifiers=[
                Identifier(
                    id_type="doi",
                    id_value="10.1093/bioinformatics/btag102",
                    source="openalex",
                )
            ],
        )
        repo.upsert_paper(paper)
        outcome = run_fetch_pipeline(
            project_dir=tmp_path,
            config=config,
            repo=repo,
            ncbi_pmc=ncbi_pmc,
            source="ncbi_pmc",
            paper_refs=["brinkmann2026summarizer"],
        )

        assert outcome.fetched_count == 1
        assert outcome.abstracts_backfilled == 1
        updated = repo.get_paper(paper.id)
        assert updated is not None
        assert updated.get_identifier("pmid") == "41766346"
        assert updated.get_identifier("pmcid") == "PMC13005729"
        assert updated.abstract is not None and "clustering" in updated.abstract


def test_enrich_pipeline_backfills_abstracts_and_normalizes_pmcids(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "efetch.fcgi" in url and "db=pubmed" in url:
            return httpx.Response(200, text=PUBMED_XML_WITH_REFLIST)
        if "esearch.fcgi" in url:
            return httpx.Response(200, json={"esearchresult": {"count": "0", "idlist": []}})
        if "api.crossref.org/works/10.1007/nonpm-demo" in url:
            return httpx.Response(
                200,
                json={
                    "message": {
                        "abstract": "<jats:p>Crossref JATS abstract recovered cleanly for a non-PubMed paper.</jats:p>"
                    }
                },
            )
        if "europepmc" in url:
            return httpx.Response(200, json={"resultList": {"result": []}})
        return httpx.Response(404)

    mock_client = httpx.Client(transport=httpx.MockTransport(handler))
    (tmp_path / "literature.yml").write_text(
        render_default_config(project="enrich-test", question="Test question", query="test"),
        encoding="utf-8",
    )
    config = load_config(tmp_path)

    with (
        PubMedConnector(client=mock_client, requests_per_second=100.0) as pm,
        Repository.for_project(tmp_path) as repo,
    ):
        p1 = PaperRecord(
            id="doi:10.1093/bioinformatics/btag102",
            citekey="brinkmann2026summarizer",
            title="SummArIzeR",
            abstract=None,
            abstract_source="missing",
            publication_year=2026,
            identifiers=[
                Identifier(
                    id_type="doi", id_value="10.1093/bioinformatics/btag102", source="openalex"
                ),
                Identifier(id_type="pmid", id_value="41766346", source="openalex"),
                Identifier(
                    id_type="pmcid", id_value="13005729", source="openalex"
                ),  # legacy bare digits
            ],
        )
        p2 = PaperRecord(
            id="doi:10.1007/nonpm-demo",
            citekey="demo2025conf",
            title="Non-PubMed conference paper",
            abstract=None,
            abstract_source="missing",
            publication_year=2025,
            identifiers=[
                Identifier(id_type="doi", id_value="10.1007/nonpm-demo", source="openalex"),
            ],
        )
        repo.upsert_paper(p1)
        repo.upsert_paper(p2)

        outcome = run_enrich_pipeline(
            project_dir=tmp_path,
            config=config,
            repo=repo,
            pubmed=pm,
            http_client=mock_client,
            include_s2=False,
        )

        assert outcome.pmcids_normalized == 1
        assert outcome.missing_abstracts_before == 2
        assert outcome.missing_abstracts_after == 0
        assert outcome.abstracts_backfilled == 2
        assert outcome.by_source == {"pubmed_backfill": 1, "crossref_backfill": 1}

        stored_p1 = repo.get_paper(p1.id)
        stored_p2 = repo.get_paper(p2.id)
        assert stored_p1 is not None and stored_p1.get_identifier("pmcid") == "PMC13005729"
        assert stored_p2 is not None and "Crossref JATS abstract" in (stored_p2.abstract or "")


def test_enrich_cli_dry_run(tmp_path: Path) -> None:
    (tmp_path / "literature.yml").write_text(
        render_default_config(project="cli-enrich", question="Test question", query="test"),
        encoding="utf-8",
    )
    with Repository.for_project(tmp_path) as repo:
        repo.upsert_paper(
            PaperRecord(
                id="doi:10.1038/test1",
                citekey="test2025paper",
                title="Test paper missing abstract",
                abstract=None,
                abstract_source="missing",
                publication_year=2025,
                identifiers=[
                    Identifier(id_type="doi", id_value="10.1038/test1", source="openalex")
                ],
            )
        )

    runner = CliRunner()
    res = runner.invoke(app, ["enrich", "-C", str(tmp_path), "--dry-run", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["ok"] is True
    assert data["metrics"]["missing_abstracts_before"] == 1


def test_local_pdf_index_does_not_false_match_different_doi_paper_in_body(
    tmp_path: Path, monkeypatch
) -> None:
    """Regression test: a different-DOI PDF mentioning cited paper's title keywords in body must NOT match."""
    from get_paper.connectors import fulltext as ft_mod

    pdf_file = tmp_path / "s41586-025-09422-z.pdf"
    pdf_file.write_bytes(b"%PDF-1.4\nfake")

    fake_preview = (
        "Article DeepSeek-R1 incentivizes reasoning in LLMs through reinforcement learning "
        "https://doi.org/10.1038/s41586-025-09422-z "
        + ("background text " * 60)
        + " Prior work showed that chain of thought prompting elicits reasoning in large language models."
    )
    monkeypatch.setattr(
        ft_mod, "extract_preview_from_pdf_file", lambda _p, max_pages=2: fake_preview
    )

    cot_paper = PaperRecord(
        id="doi:10.52202/068431-1800",
        citekey="wei2022chain",
        title="Chain-Of-Thought Prompting Elicits Reasoning in Large Language Models",
        publication_year=2022,
        identifiers=[Identifier(id_type="doi", id_value="10.52202/068431-1800", source="openalex")],
    )
    matched, method = ft_mod.LocalPDFIndex([tmp_path]).match(cot_paper)
    assert matched is None
    assert method == "none"


def test_compute_browser_dispatch_honors_configured_edge() -> None:
    """When user explicitly configured Microsoft Edge, agent mode must NEVER swap to cookie-less webview."""
    from get_paper.cli.cmd_gaps import compute_browser_dispatch
    from get_paper.connectors.browser_fetch import candidate_pdf_urls_for_paper

    d_native = compute_browser_dispatch(
        mode="agent",
        resolved_app="Microsoft Edge",
        opencli_available=True,
        native_save_supported=True,
    )
    assert d_native["strategy"] == "native_browser_fetch"
    assert d_native["fallback"] == "system_browser_open"
    assert d_native["use_host_webview"] is False

    d_with_opencli = compute_browser_dispatch(
        mode="agent",
        resolved_app="Microsoft Edge",
        opencli_available=True,
        native_save_supported=False,
    )
    assert d_with_opencli["strategy"] == "opencli_in_configured_browser"
    assert d_with_opencli["fallback"] == "system_browser_open"
    assert d_with_opencli["use_host_webview"] is False

    d_no_opencli = compute_browser_dispatch(
        mode="agent",
        resolved_app="Microsoft Edge",
        opencli_available=False,
        native_save_supported=False,
    )
    assert d_no_opencli["strategy"] == "system_browser_open"
    assert d_no_opencli["use_host_webview"] is False

    d_unset = compute_browser_dispatch(
        mode="agent",
        resolved_app=None,
        opencli_available=False,
        native_save_supported=False,
    )
    assert d_unset["strategy"] == "host_browser_agent"
    assert d_unset["use_host_webview"] is True

    # Verify deterministic publisher PDF URL resolution
    nature_p = PaperRecord(
        id="doi:10.1038/nprot.2008.211",
        title="DAVID protocol",
        identifiers=[Identifier(id_type="doi", id_value="10.1038/nprot.2008.211", source="oa")],
    )
    assert candidate_pdf_urls_for_paper(nature_p) == [
        "https://www.nature.com/articles/nprot.2008.211.pdf"
    ]
    biorxiv_p = PaperRecord(
        id="doi:10.64898/2026.09.06.749570",
        title="iGEA",
        identifiers=[Identifier(id_type="doi", id_value="10.64898/2026.09.06.749570", source="oa")],
    )
    assert candidate_pdf_urls_for_paper(biorxiv_p) == [
        "https://www.biorxiv.org/content/10.64898/2026.09.06.749570v1.full.pdf"
    ]

    from get_paper.connectors.browser_fetch import format_elsevier_pii

    science_p = PaperRecord(
        id="doi:10.1126/science.adt8307",
        title="Hippocampus aging",
        identifiers=[Identifier(id_type="doi", id_value="10.1126/science.adt8307", source="oa")],
    )
    assert candidate_pdf_urls_for_paper(science_p) == [
        "https://www.science.org/doi/pdf/10.1126/science.adt8307"
    ]
    assert format_elsevier_pii("S0092867426010779") == (
        "S0092867426010779",
        "S0092-8674(26)01077-9",
    )


def test_parse_paper_refs_and_add_cli_dry_run(tmp_path: Path) -> None:
    """Verify DOI/PMID extraction from messy WeChat/HTML text and `get-paper add --file --dry-run`."""
    from get_paper.pipelines.add import classify_ref, parse_paper_refs_from_text

    messy_html = (
        r"doi:10.1038/s41586-026-11362-1.\x3c/span\x3e "
        "https://doi.org/10.1016/j.cell.2026.08.012. "
        "PMID: 43161474 openalex:W123456789"
    )
    refs = parse_paper_refs_from_text(messy_html)
    assert "10.1038/s41586-026-11362-1" in refs
    assert "10.1016/j.cell.2026.08.012" in refs
    assert "pmid:43161474" in refs
    assert "W123456789" in refs

    assert classify_ref("https://doi.org/10.1126/science.adt8307") == (
        "doi",
        "10.1126/science.adt8307",
    )
    assert classify_ref("PMC13005729") == ("pmcid", "PMC13005729")

    ref_file = tmp_path / "wechat.html"
    ref_file.write_text(messy_html, encoding="utf-8")
    (tmp_path / "literature.yml").write_text(
        render_default_config(project="add-test", question="Test", query="test"),
        encoding="utf-8",
    )
    runner = CliRunner()
    res = runner.invoke(
        app, ["add", "-C", str(tmp_path), "--file", str(ref_file), "--dry-run", "--json"]
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["ok"] is True
    assert data["metrics"]["requested"] == 4


def test_missing_pdf_gap_selection_and_audit_pdf_counts(tmp_path: Path) -> None:
    """XML-fetched papers without an archived PDF must appear under --missing-pdf and audit counts."""
    from get_paper.cli.cmd_gaps import collect_gap_items
    from get_paper.models import FullTextRecord
    from get_paper.pipelines.audit import build_audit_report

    (tmp_path / "literature.yml").write_text(
        render_default_config(project="pdf-audit", question="Test", query="test"),
        encoding="utf-8",
    )
    config = load_config(tmp_path)
    with Repository.for_project(tmp_path) as repo:
        p_xml = PaperRecord(
            id="doi:10.1038/xml-only",
            citekey="lee2026age",
            title="XML only paper",
            publication_year=2026,
            identifiers=[Identifier(id_type="doi", id_value="10.1038/xml-only", source="oa")],
        )
        p_pdf = PaperRecord(
            id="doi:10.1016/has-pdf",
            citekey="xie2026single",
            title="Has archived PDF",
            publication_year=2026,
            identifiers=[Identifier(id_type="doi", id_value="10.1016/has-pdf", source="oa")],
        )
        repo.upsert_paper(p_xml)
        repo.upsert_paper(p_pdf)
        (tmp_path / "pdfs").mkdir(parents=True, exist_ok=True)
        (tmp_path / "pdfs" / "xie2026single.pdf").write_bytes(b"%PDF-1.4\n" + b"0" * 1200)

        repo.upsert_fulltext(
            FullTextRecord(
                paper_id=p_xml.id,
                status="fetched",
                source="ncbi_pmc",
                access_type="open_access",
                content_format="xml_parsed",
                local_path="data/fulltext/lee2026age.txt",
                pdf_path=None,
                char_count=5000,
            )
        )
        repo.upsert_fulltext(
            FullTextRecord(
                paper_id=p_pdf.id,
                status="fetched",
                source="local_pdf",
                access_type="local_user_pdf",
                content_format="pdf_text",
                local_path="data/fulltext/xie2026single.txt",
                pdf_path="pdfs/xie2026single.pdf",
                char_count=8000,
            )
        )

        # Classic gap mode: both have fetched text -> 0 gaps
        assert collect_gap_items(repo, tier="all", project_dir=tmp_path, missing_pdf=False) == []

        # --missing-pdf mode: lee2026age appears as text_only_no_pdf
        pdf_gaps = collect_gap_items(repo, tier="all", project_dir=tmp_path, missing_pdf=True)
        assert len(pdf_gaps) == 1
        assert pdf_gaps[0]["citekey"] == "lee2026age"
        assert pdf_gaps[0]["fetch_status"] == "text_only_no_pdf"

        report = build_audit_report(repo, config)
        assert report["full_text"]["fetched"] == 2
        assert report["full_text"]["with_pdf"] == 1
        assert report["full_text"]["text_only_without_pdf"] == 1

        # Attaching PDF path brings with_pdf to 2
        (tmp_path / "pdfs" / "lee2026age.pdf").write_bytes(b"%PDF-1.4\n" + b"0" * 1200)
        assert repo.attach_pdf_path(p_xml.id, "pdfs/lee2026age.pdf") is True
        report2 = build_audit_report(repo, config)
        assert report2["full_text"]["with_pdf"] == 2
        assert report2["full_text"]["text_only_without_pdf"] == 0
