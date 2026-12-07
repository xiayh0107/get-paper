"""Unit & CLI tests for PubMed E-utilities connector, multi-source sync, PMID lookup, and L3 verification."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from get_paper.cli.app import app
from get_paper.connectors.openalex import OPENALEX_BASE_URL
from get_paper.connectors.pubmed import (
    PUBMED_BASE_URL,
    PubMedConnector,
    build_pubmed_term,
    parse_pubmed_xml,
)
from get_paper.db.repository import Repository
from get_paper.models import FullTextRecord, Identifier, PaperRecord
from get_paper.scheduler.cache import PolicyAwareCache
from get_paper.scheduler.rate_limiter import TokenBucketRateLimiter
from get_paper.user_config import (
    USER_CONFIG_ENV_VAR,
    resolve_effective_ncbi_auth,
    set_user_config_value,
)
from tests.conftest import make_openalex_work

runner = CliRunner()

SAMPLE_PUBMED_XML = """<?xml version="1.0" encoding="UTF-8"?>
<PubmedArticleSet>
  <PubmedArticle>
    <MedlineCitation>
      <PMID>37292480</PMID>
      <Article>
        <Journal>
          <Title>Nature Methods</Title>
          <JournalIssue>
            <PubDate><Year>2025</Year></PubDate>
          </JournalIssue>
        </Journal>
        <ArticleTitle>GeneAgent: self-verification language agent for gene-set analysis using domain databases.</ArticleTitle>
        <Abstract>
          <AbstractText Label="BACKGROUND">Gene-set analysis identifies biological mechanisms for gene lists.</AbstractText>
          <AbstractText Label="RESULTS">Across 1,106 gene sets, GeneAgent reduced hallucinations by 38% compared to GPT-4.</AbstractText>
        </Abstract>
        <AuthorList>
          <Author>
            <LastName>Wang</LastName>
            <ForeName>Zhizheng</ForeName>
            <Initials>Z</Initials>
            <Identifier Source="ORCID">0000-0002-1111-2222</Identifier>
            <AffiliationInfo><Affiliation>National Center for Biotechnology Information</Affiliation></AffiliationInfo>
          </Author>
        </AuthorList>
        <PublicationTypeList>
          <PublicationType>Journal Article</PublicationType>
        </PublicationTypeList>
      </Article>
      <MeshHeadingList>
        <MeshHeading><DescriptorName>Gene Ontology</DescriptorName></MeshHeading>
        <MeshHeading><DescriptorName>Large Language Models</DescriptorName></MeshHeading>
      </MeshHeadingList>
    </MedlineCitation>
    <PubmedData>
      <ArticleIdList>
        <ArticleId IdType="pubmed">37292480</ArticleId>
        <ArticleId IdType="doi">10.1038/s41592-025-02748-6</ArticleId>
        <ArticleId IdType="pmc">PMC11999999</ArticleId>
      </ArticleIdList>
    </PubmedData>
  </PubmedArticle>
</PubmedArticleSet>
"""


def test_parse_pubmed_xml_and_build_term() -> None:
    recs = parse_pubmed_xml(SAMPLE_PUBMED_XML)
    assert len(recs) == 1
    r = recs[0]
    assert r["pmid"] == "37292480"
    assert r["doi"] == "10.1038/s41592-025-02748-6"
    assert r["pmcid"] == "PMC11999999"
    assert r["year"] == 2025
    assert r["journal"] == "Nature Methods"
    assert r["first_author"] == "Wang Z"
    assert "BACKGROUND:" in r["abstract"] and "RESULTS:" in r["abstract"]
    assert "Gene Ontology" in r["mesh_terms"]

    term = build_pubmed_term(
        '"metformin"[MeSH Terms]',
        since=2020,
        until=2025,
        document_types=["rct", "review"],
    )
    assert '("2020/01/01"[dp] : "2025/12/31"[dp])' in term
    assert '"Randomized Controlled Trial"[pt]' in term
    assert '"Review"[pt]' in term


def test_ncbi_user_config_email_fallback_and_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    monkeypatch.delenv("NCBI_EMAIL", raising=False)

    set_user_config_value("openalex.mailto", "shared@westlake.edu.cn", path=cfg_file)
    eff_no_key = resolve_effective_ncbi_auth(config_path=cfg_file)
    assert eff_no_key.email == "shared@westlake.edu.cn"
    assert eff_no_key.email_source == "user_config:openalex.mailto"
    assert eff_no_key.requests_per_second == 2.8

    res_set = runner.invoke(
        app, ["config", "set", "ncbi.api_key", "ncbi_secret_key_123456", "--json"]
    )
    assert res_set.exit_code == 0, res_set.output
    assert "ncbi_secret_key_123456" not in res_set.output
    eff_with_key = resolve_effective_ncbi_auth(config_path=cfg_file)
    assert eff_with_key.api_key == "ncbi_secret_key_123456"
    assert eff_with_key.requests_per_second == 9.0


@respx.mock
def test_pubmed_connector_search_cache_and_cli_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(tmp_path / "config.toml"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache_home"))
    monkeypatch.delenv("NCBI_API_KEY", raising=False)

    esearch_route = respx.get(f"{PUBMED_BASE_URL}/esearch.fcgi").mock(
        return_value=httpx.Response(
            200, json={"esearchresult": {"count": "1", "idlist": ["37292480"]}}
        )
    )
    efetch_route = respx.get(f"{PUBMED_BASE_URL}/efetch.fcgi").mock(
        return_value=httpx.Response(200, text=SAMPLE_PUBMED_XML)
    )

    cache = PolicyAwareCache(tmp_path / "pm_cache")
    limiter = TokenBucketRateLimiter(100.0, clock_fn=lambda: 0.0, sleep_fn=lambda _: None)
    with PubMedConnector(cache=cache, rate_limiter=limiter) as conn:
        batch = conn.search("GeneAgent", per_page=10)
        assert batch.total_count == 1
        assert len(batch.records) == 1
        paper = conn.normalize(batch.records[0])
        assert paper.id == "doi:10.1038/s41592-025-02748-6"
        assert paper.get_identifier("pmid") == "37292480"
        assert paper.get_identifier("pmcid") == "PMC11999999"
        assert paper.is_oa is True

        # Second PMID fetch hits per-PMID cache (0 additional efetch calls)
        recs2, reqs2, hits2 = conn.fetch_raw_by_pmids(["37292480"])
        assert len(recs2) == 1 and reqs2 == 0 and hits2 == 1

    assert esearch_route.call_count == 1
    assert efetch_route.call_count == 1

    # CLI `get-paper search --source pubmed`
    res_search = runner.invoke(
        app, ["search", "GeneAgent", "--source", "pubmed", "--limit", "5", "--json"]
    )
    assert res_search.exit_code == 0, res_search.output
    s_data = json.loads(res_search.output)
    assert s_data["source"] == "pubmed"
    assert s_data["samples"][0]["pmid"] == "37292480"
    assert s_data["samples"][0]["pmcid"] == "PMC11999999"

    # CLI `get-paper lookup` BibTeX provenance + fabricated PMID detection
    res_bib = runner.invoke(app, ["lookup", "37292480", "--format", "bibtex"])
    assert res_bib.exit_code == 0, res_bib.output
    assert "verified    = {true}" in res_bib.output
    assert "verified_by = {pubmed-eutils}" in res_bib.output

    res_fab = runner.invoke(app, ["lookup", "37292480", "999999999", "--json"])
    assert res_fab.exit_code == 2
    fab_data = json.loads(res_fab.output)
    assert fab_data["ok"] is False
    assert "999999999" in fab_data["missing_pmids"]


@respx.mock
def test_multi_source_sync_openalex_and_pubmed_cross_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(tmp_path / "config.toml"))
    proj = tmp_path / "hybrid-review"
    assert (
        runner.invoke(
            app,
            [
                "init",
                str(proj),
                "--project",
                "hybrid-review",
                "--question",
                "GeneAgent evaluation",
                "--query",
                "GeneAgent",
                "--json",
            ],
        ).exit_code
        == 0
    )

    # Enable PubMed alongside OpenAlex in literature.yml
    lit = proj / "literature.yml"
    lit.write_text(
        lit.read_text(encoding="utf-8").replace(
            "    requests_per_second: 5.0\n",
            "    requests_per_second: 5.0\n  pubmed:\n    enabled: true\n    query: 'GeneAgent[tiab]'\n",
            1,
        ),
        encoding="utf-8",
    )

    # OpenAlex returns same DOI WITHOUT abstract; PubMed returns same DOI WITH abstract + PMID + PMCID
    oa_work = make_openalex_work(
        wid="W9999",
        doi="https://doi.org/10.1038/s41592-025-02748-6",
        title="GeneAgent: self-verification language agent for gene-set analysis using domain databases",
        no_abstract=True,
        year=2025,
    )
    respx.get(f"{OPENALEX_BASE_URL}/works").mock(
        return_value=httpx.Response(
            200, json={"meta": {"count": 1, "next_cursor": None}, "results": [oa_work]}
        )
    )
    respx.get(f"{PUBMED_BASE_URL}/esearch.fcgi").mock(
        return_value=httpx.Response(
            200, json={"esearchresult": {"count": "1", "idlist": ["37292480"]}}
        )
    )
    respx.get(f"{PUBMED_BASE_URL}/efetch.fcgi").mock(
        return_value=httpx.Response(200, text=SAMPLE_PUBMED_XML)
    )

    res_sync = runner.invoke(app, ["sync", "--project-dir", str(proj), "--json"])
    assert res_sync.exit_code == 0, res_sync.output
    sync_data = json.loads(res_sync.output)
    assert sync_data["ok"] is True
    # Deduplicated into 1 paper: inserted by OpenAlex, enriched with abstract + PMID/PMCID by PubMed!
    with Repository.for_project(proj) as repo:
        papers = repo.list_papers()
        assert len(papers) == 1
        p = papers[0]
        assert p.abstract and "1,106 gene sets" in p.abstract
        assert p.get_identifier("pmid") == "37292480"
        assert p.get_identifier("pmcid") == "PMC11999999"


@respx.mock
def test_review_refs_and_review_claim_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(tmp_path / "config.toml"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache_home"))

    respx.get(f"{PUBMED_BASE_URL}/efetch.fcgi").mock(
        return_value=httpx.Response(200, text=SAMPLE_PUBMED_XML)
    )

    # 1. Bibliography audit with 1 VERIFIED, 1 METADATA_MISMATCH, 1 FABRICATED
    bib_file = tmp_path / "manuscript.bib"
    bib_file.write_text(
        """
@article{wang2025good,
  author = {Wang Z},
  title = {GeneAgent: self-verification language agent for gene-set analysis using domain databases},
  year = {2025},
  pmid = {37292480}
}
@article{wang2021mismatch,
  author = {Smith A},
  title = {Completely Unrelated Paper Title About Quantum Mechanics},
  year = {2021},
  pmid = {37292480}
}
@article{fake2026hallucinated,
  author = {Ghost B},
  title = {Hallucinated Citation},
  year = {2026},
  pmid = {999999999}
}
""",
        encoding="utf-8",
    )

    res_refs = runner.invoke(app, ["review", "refs", str(bib_file), "--json"])
    assert res_refs.exit_code == 2
    refs_data = json.loads(res_refs.output)
    assert refs_data["ok"] is False
    assert refs_data["summary"]["n_verified"] == 1
    assert refs_data["summary"]["n_mismatch"] == 1
    assert refs_data["summary"]["n_fabricated"] == 1
    assert refs_data["summary"]["submission_safe"] is False

    # 2. Claim verification against PubMed abstract (SUPPORTED vs NOT_SUPPORTED on fabricated number)
    res_ok = runner.invoke(
        app,
        [
            "review",
            "claim",
            "--pmid",
            "37292480",
            "--claim",
            "Across 1,106 gene sets GeneAgent reduced hallucinations by 38% compared to GPT-4",
            "--json",
        ],
    )
    assert res_ok.exit_code == 0, res_ok.output
    ok_data = json.loads(res_ok.output)
    assert ok_data["verdict"] == "SUPPORTED"
    assert "38%" in ok_data["numbers_matched"]

    res_bad = runner.invoke(
        app,
        [
            "review",
            "claim",
            "--pmid",
            "37292480",
            "--claim",
            "GeneAgent reduced hallucinations by 95% across 5,000 gene sets",
            "--json",
        ],
    )
    assert res_bad.exit_code == 2
    bad_data = json.loads(res_bad.output)
    assert bad_data["verdict"] == "NOT_SUPPORTED"
    assert "95%" in bad_data["numbers_missing"]

    # 3. Local workspace claim check inspects BOTH abstract and fetched full text!
    proj = tmp_path / "ft-claim-proj"
    assert runner.invoke(app, ["init", str(proj), "--project", "ft-claim", "--json"]).exit_code == 0
    ft_file = proj / "data" / "fulltext" / "wang2025.txt"
    ft_file.parent.mkdir(parents=True, exist_ok=True)
    ft_file.write_text(
        "Section Results: On melanoma cell lines B2905, precision reached 91.4% across 7 novel sets.",
        encoding="utf-8",
    )
    with Repository.for_project(proj) as repo:
        pid, _, _ = repo.upsert_paper(
            PaperRecord(
                id="doi:10.1038/s41592-025-02748-6",
                title="GeneAgent",
                abstract="Short abstract without the precision number.",
                abstract_source="pubmed_xml",
                identifiers=[Identifier(id_type="pmid", id_value="37292480", source="pubmed")],
            )
        )
        repo.upsert_fulltext(
            FullTextRecord(
                paper_id=pid,
                status="fetched",
                source="springer_openaccess",
                access_type="open_access",
                local_path="data/fulltext/wang2025.txt",
                char_count=90,
            )
        )

    res_ft_claim = runner.invoke(
        app,
        [
            "review",
            "claim",
            "--project-dir",
            str(proj),
            "--ref",
            "37292480",
            "--claim",
            "On melanoma cell lines B2905 precision reached 91.4%",
            "--json",
        ],
    )
    assert res_ft_claim.exit_code == 0, res_ft_claim.output
    ft_data = json.loads(res_ft_claim.output)
    assert ft_data["verdict"] == "SUPPORTED"
    assert ft_data["checked_against"] == "full_text+abstract"
    assert "91.4%" in ft_data["numbers_matched"]
