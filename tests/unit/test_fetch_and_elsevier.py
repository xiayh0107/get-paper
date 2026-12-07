"""Unit & CLI tests for compliant full-text fetch (Elsevier ScienceDirect, Europe PMC, local PDF) and DB v1->v2 migration."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from get_paper.cli.app import app
from get_paper.connectors.elsevier import (
    ELSEVIER_BASE_URL,
    ElsevierConnector,
    parse_elsevier_json,
    parse_elsevier_xml,
)
from get_paper.connectors.fulltext import EUROPE_PMC_BASE_URL, parse_jats_xml
from get_paper.db.migrations import SCHEMA_VERSION, apply_migrations
from get_paper.db.repository import Repository
from get_paper.models import Identifier, PaperDecision, PaperRecord
from get_paper.scheduler.rate_limiter import QuotaExceededError, TokenBucketRateLimiter
from get_paper.user_config import USER_CONFIG_ENV_VAR, set_user_config_value

runner = CliRunner()

SAMPLE_ELSEVIER_FULL_XML = """<?xml version="1.0" encoding="UTF-8"?>
<full-text-retrieval-response xmlns="http://www.elsevier.com/xml/svapi/article/dtd"
    xmlns:dc="http://purl.org/dc/elements/1.1/"
    xmlns:ce="http://www.elsevier.com/xml/common/dtd">
  <coredata>
    <dc:title>Computational Screening with Large Language Models</dc:title>
    <dc:description>We combine clusterProfiler pathway enrichment with large language models to interpret transcriptomic signatures across clinical cohorts.</dc:description>
    <openaccess>0</openaccess>
  </coredata>
  <originalText>
    <article>
      <body>
        <ce:sections>
          <ce:section>
            <ce:section-title>1. Introduction</ce:section-title>
            <ce:para>Functional enrichment analysis using clusterProfiler often produces hundreds of redundant Gene Ontology and KEGG terms that require manual curation by bioinformaticians.</ce:para>
          </ce:section>
          <ce:section>
            <ce:section-title>2. Methods and Results</ce:section-title>
            <ce:para>We evaluated 120 differential expression signatures from bulk and single-cell RNA-seq datasets. Compared against baseline term clustering, LLM-assisted biological interpretation improved coherence scores from 0.61 to 0.86 while preserving provenance to gene ratios and adjusted p-values.</ce:para>
          </ce:section>
        </ce:sections>
      </body>
    </article>
  </originalText>
</full-text-retrieval-response>
"""

SAMPLE_ELSEVIER_METADATA_ONLY_XML = """<?xml version="1.0" encoding="UTF-8"?>
<full-text-retrieval-response xmlns="http://www.elsevier.com/xml/svapi/article/dtd"
    xmlns:dc="http://purl.org/dc/elements/1.1/">
  <coredata>
    <dc:title>Closed Access Elsevier Article</dc:title>
    <dc:description>This abstract is returned without full-text entitlement.</dc:description>
    <openaccess>0</openaccess>
  </coredata>
</full-text-retrieval-response>
"""

SAMPLE_JATS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<article>
  <front>
    <article-meta>
      <title-group>
        <article-title>GeneAgent: Self-Verification Language Agent for Gene-Set Analysis</article-title>
      </title-group>
      <abstract>
        <p>GeneAgent integrates domain databases to verify LLM-generated biological process summaries for enriched gene sets.</p>
      </abstract>
    </article-meta>
  </front>
  <body>
    <sec>
      <title>Methods</title>
      <p>GeneAgent queries Gene Ontology, KEGG, and Reactome APIs to audit candidate pathway claims across 1,106 benchmark gene sets without hallucinated biological mechanisms.</p>
    </sec>
    <sec>
      <title>Results</title>
      <p>Self-verification reduced factual hallucination rates by 38 percent compared to standard GPT-4 prompting while maintaining high biological specificity across single-cell and bulk enrichment tasks.</p>
    </sec>
  </body>
</article>
"""


def test_parse_elsevier_xml_json_and_jats_xml() -> None:
    full_text, abstract, is_oa = parse_elsevier_xml(SAMPLE_ELSEVIER_FULL_XML)
    assert full_text is not None
    assert "## 1. Introduction" in full_text
    assert "## 2. Methods and Results" in full_text
    assert abstract and "clusterProfiler" in abstract
    assert is_oa is False

    no_body, meta_abs, _ = parse_elsevier_xml(SAMPLE_ELSEVIER_METADATA_ONLY_XML)
    assert no_body is None
    assert meta_abs and "without full-text entitlement" in meta_abs

    json_body, json_abs, json_oa = parse_elsevier_json(
        {
            "full-text-retrieval-response": {
                "coredata": {"dc:description": "Short abstract.", "openaccess": "1"},
                "originalText": "Full body content " * 40,
            }
        }
    )
    assert json_body is not None and len(json_body) > 500
    assert json_abs == "Short abstract."
    assert json_oa is True

    jats_text, jats_abs = parse_jats_xml(SAMPLE_JATS_XML)
    assert jats_text is not None
    assert "## Methods" in jats_text
    assert "## Results" in jats_text
    assert jats_abs and "GeneAgent" in jats_abs


@respx.mock
def test_elsevier_connector_entitlement_and_quota_exhaustion() -> None:
    limiter = TokenBucketRateLimiter(
        requests_per_second=100.0, clock_fn=lambda: 0.0, sleep_fn=lambda _: None
    )

    def _router(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("X-ELS-APIKey") == "els-test-key"
        assert request.headers.get("X-ELS-Insttoken") == "els-inst-token"
        url_str = str(request.url)
        if "10.1016/j.entitled.2025.01" in url_str:
            return httpx.Response(
                200,
                text=SAMPLE_ELSEVIER_FULL_XML,
                headers={
                    "Content-Type": "application/xml",
                    "X-RateLimit-Limit": "50000",
                    "X-RateLimit-Remaining": "49999",
                },
            )
        if "10.1016/j.metaonly.2025.02" in url_str:
            return httpx.Response(
                200,
                text=SAMPLE_ELSEVIER_METADATA_ONLY_XML,
                headers={"Content-Type": "application/xml"},
            )
        if "10.1016/j.denied.2025.03" in url_str:
            return httpx.Response(
                403,
                headers={"X-ELS-Status": "AUTHORIZATION_ERROR - Not entitled"},
            )
        if "10.1016/j.quota.2025.04" in url_str:
            return httpx.Response(
                429,
                headers={
                    "X-ELS-Status": "QUOTA_EXCEEDED - Quota Exceeded",
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": "1800000000",
                },
            )
        return httpx.Response(404)

    respx.get(url__startswith=f"{ELSEVIER_BASE_URL}/content/article/doi/").mock(side_effect=_router)

    usage_events = []
    with ElsevierConnector(
        api_key="els-test-key",
        insttoken="els-inst-token",
        rate_limiter=limiter,
        usage_callback=usage_events.append,
        run_id="run_test",
    ) as conn:
        ok = conn.fetch_article_by_doi("10.1016/j.entitled.2025.01")
        assert ok.status == "fetched"
        assert ok.access_type == "institutional_subscription"
        assert ok.text and "clusterProfiler" in ok.text
        assert usage_events[-1].quota_remaining == 49999

        meta_only = conn.fetch_article_by_doi("10.1016/j.metaonly.2025.02")
        assert meta_only.status == "entitlement_denied"
        assert meta_only.abstract_backfill is not None

        denied = conn.fetch_article_by_doi("10.1016/j.denied.2025.03")
        assert denied.status == "entitlement_denied"

        missing = conn.fetch_article_by_doi("10.1093/bioinformatics/other")
        assert missing.status == "not_found"

        with pytest.raises(QuotaExceededError):
            conn.fetch_article_by_doi("10.1016/j.quota.2025.04")


def test_sqlite_v1_to_v2_migration_preserves_existing_data(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(db_path)
    # Simulate a v1 database without paper_fulltexts
    conn.executescript(
        """
        CREATE TABLE papers (id TEXT PRIMARY KEY, title TEXT NOT NULL);
        INSERT INTO papers (id, title) VALUES ('doi:10.1016/legacy', 'Legacy Paper');
        PRAGMA user_version = 1;
        """
    )
    conn.commit()

    apply_migrations(conn)
    version = conn.execute("PRAGMA user_version;").fetchone()[0]
    assert version == SCHEMA_VERSION
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    assert "paper_fulltexts" in tables
    assert (
        conn.execute("SELECT title FROM papers WHERE id='doi:10.1016/legacy'").fetchone()[0]
        == "Legacy Paper"
    )
    conn.close()


@respx.mock
def test_fetch_cli_policy_elsevier_epmc_and_extract_integration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "user_config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))
    monkeypatch.delenv("ELSEVIER_API_KEY", raising=False)
    monkeypatch.delenv("ELSEVIER_INSTTOKEN", raising=False)
    set_user_config_value("elsevier.api_key", "els_test_api_key_9999", path=cfg_file)

    proj = tmp_path / "enrichment-review"
    res_init = runner.invoke(
        app,
        [
            "init",
            str(proj),
            "--project",
            "enrichment-review",
            "--question",
            "How do LLMs interpret clusterProfiler enrichment results?",
            "--query",
            "clusterProfiler LLM",
            "--json",
        ],
    )
    assert res_init.exit_code == 0, res_init.output
    gitignore_text = (proj / ".gitignore").read_text(encoding="utf-8")
    assert "data/fulltext/" in gitignore_text
    assert "pdfs/" in gitignore_text

    # Seed two papers: 1 non-OA Elsevier paper (missing abstract!), 1 OA Europe PMC paper
    with Repository.for_project(proj) as repo:
        p_els = PaperRecord(
            id="doi:10.1016/j.csbj.2025.01.001",
            title="Subscribed Elsevier Paper Missing Abstract",
            abstract=None,
            abstract_source="missing",
            publication_year=2025,
            source_title="CSBJ",
            document_type="article",
            citation_count=20,
            is_oa=False,
            identifiers=[
                Identifier(id_type="doi", id_value="10.1016/j.csbj.2025.01.001", source="openalex")
            ],
        )
        p_epmc = PaperRecord(
            id="doi:10.1038/s41592-025-02748-6",
            title="GeneAgent: Self-Verification Language Agent for Gene-Set Analysis",
            abstract="Short abstract.",
            abstract_source="openalex_inverted",
            publication_year=2025,
            source_title="Nature Methods",
            document_type="article",
            citation_count=167,
            is_oa=True,
            oa_status="gold",
            oa_url="https://example.org/geneagent.pdf",
            identifiers=[
                Identifier(id_type="doi", id_value="10.1038/s41592-025-02748-6", source="openalex")
            ],
        )
        els_id, _, _ = repo.upsert_paper(p_els)
        epmc_id, _, _ = repo.upsert_paper(p_epmc)
        repo.upsert_decision(PaperDecision(paper_id=els_id, tier="must_read", relevance_score=0.95))
        repo.upsert_decision(
            PaperDecision(paper_id=epmc_id, tier="must_read", relevance_score=0.90)
        )

    # Mock Europe PMC + Elsevier ScienceDirect
    def _epmc_search(request: httpx.Request) -> httpx.Response:
        q = request.url.params.get("query", "")
        if "10.1038/s41592-025-02748-6" in q:
            return httpx.Response(
                200,
                json={
                    "resultList": {
                        "result": [{"pmcid": "PMC1234567", "isOpenAccess": "Y", "inPMC": "Y"}]
                    }
                },
            )
        return httpx.Response(200, json={"resultList": {"result": []}})

    respx.get(f"{EUROPE_PMC_BASE_URL}/search").mock(side_effect=_epmc_search)
    respx.get(f"{EUROPE_PMC_BASE_URL}/PMC1234567/fullTextXML").mock(
        return_value=httpx.Response(200, text=SAMPLE_JATS_XML)
    )
    respx.get(f"{ELSEVIER_BASE_URL}/content/article/doi/10.1016/j.csbj.2025.01.001").mock(
        return_value=httpx.Response(
            200,
            text=SAMPLE_ELSEVIER_FULL_XML,
            headers={
                "Content-Type": "application/xml",
                "X-RateLimit-Limit": "50000",
                "X-RateLimit-Remaining": "49998",
            },
        )
    )

    # 1. Under default `allow_full_text_mining: oa_only`, Elsevier non-OA is policy_restricted while Europe PMC OA succeeds
    res_oa_only = runner.invoke(
        app, ["fetch", "--project-dir", str(proj), "--tier", "must_read", "--json"]
    )
    assert res_oa_only.exit_code == 0, res_oa_only.output
    data_oa = json.loads(res_oa_only.output)
    assert data_oa["metrics"]["fetched"] == 1
    assert data_oa["metrics"]["policy_restricted"] == 1
    assert (proj / "outputs" / "entitlement_gaps.md").exists()

    # 2. Switch literature.yml to `allow_full_text_mining: entitlement_required` -> Elsevier institutional full text succeeds & backfills abstract!
    lit_yml = proj / "literature.yml"
    lit_yml.write_text(
        lit_yml.read_text(encoding="utf-8").replace(
            "allow_full_text_mining: oa_only", "allow_full_text_mining: entitlement_required"
        ),
        encoding="utf-8",
    )

    res_ent = runner.invoke(
        app, ["fetch", "--project-dir", str(proj), "--tier", "must_read", "--json"]
    )
    assert res_ent.exit_code == 0, res_ent.output
    data_ent = json.loads(res_ent.output)
    assert data_ent["metrics"]["fetched"] == 1  # newly fetched Elsevier paper
    assert data_ent["metrics"]["skipped_cached"] == 1  # Europe PMC paper cached
    assert data_ent["metrics"]["abstracts_backfilled"] == 1

    # 3. `extract prepare --include-full-text` embeds both full texts and enables can_mine_text=True
    res_prep = runner.invoke(
        app,
        [
            "extract",
            "prepare",
            "--project-dir",
            str(proj),
            "--tier",
            "must_read",
            "--include-full-text",
            "--json",
        ],
    )
    assert res_prep.exit_code == 0, res_prep.output
    prep = json.loads(res_prep.output)
    assert len(prep["papers"]) == 2
    by_id = {p["paper_id"]: p for p in prep["papers"]}
    els_item = by_id["doi:10.1016/j.csbj.2025.01.001"]
    assert els_item["entitlement"]["can_mine_text"] is True
    assert els_item["full_text_status"]["source"] == "elsevier_sciencedirect"
    assert els_item["full_text_status"]["access_type"] == "institutional_subscription"
    assert "clusterProfiler" in els_item["full_text"]
    assert els_item["abstract"] is not None  # backfilled from Elsevier coredata!

    # 4. `extract apply` accepts `source_basis: "institutional_full_text"` and `audit` surfaces full_text stats
    ext_file = tmp_path / "ext.json"
    ext_file.write_text(
        json.dumps(
            [
                {
                    "paper_id": "doi:10.1016/j.csbj.2025.01.001",
                    "source_basis": "institutional_full_text",
                    "research_question": "Interpret clusterProfiler results with LLMs",
                    "method": "LLM-assisted pathway interpretation",
                    "dataset": "120 bulk and single-cell RNA-seq signatures",
                    "sample_size": "120 signatures",
                    "baseline": "Baseline term clustering",
                    "main_finding": "Improved coherence from 0.61 to 0.86",
                    "limitation": "Requires institutional API access",
                    "relevance_to_project": "High",
                    "confidence": 0.92,
                    "claims": [
                        {
                            "claim": "LLM interpretation raised coherence from 0.61 to 0.86.",
                            "evidence": "Reported in Section 2 Methods and Results.",
                            "section": "results",
                            "confidence": 0.92,
                        }
                    ],
                }
            ]
        ),
        encoding="utf-8",
    )
    res_apply = runner.invoke(
        app,
        [
            "extract",
            "apply",
            "--project-dir",
            str(proj),
            "--input",
            str(ext_file),
            "--model",
            "test-agent",
            "--json",
        ],
    )
    assert res_apply.exit_code == 0, res_apply.output

    res_audit = runner.invoke(app, ["audit", "--project-dir", str(proj), "--json"])
    assert res_audit.exit_code == 0, res_audit.output
    audit_data = json.loads(res_audit.output)
    assert audit_data["full_text"]["fetched"] == 2
    assert audit_data["full_text"]["by_source"]["elsevier_sciencedirect"] == 1
    assert audit_data["full_text"]["by_source"]["europe_pmc"] == 1
    assert audit_data["full_text"]["by_access_type"]["institutional_subscription"] == 1


def test_local_pdf_matching_and_attach_via_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from get_paper.connectors import fulltext as ft_mod

    proj = tmp_path / "pdf-review"
    assert (
        runner.invoke(app, ["init", str(proj), "--project", "pdf-review", "--json"]).exit_code == 0
    )

    with Repository.for_project(proj) as repo:
        p = PaperRecord(
            id="doi:10.1093/bioinformatics/btag102",
            title="SummArIzeR: simplifying cross-database enrichment result clustering",
            abstract="Summary abstract.",
            abstract_source="openalex_inverted",
            publication_year=2026,
            source_title="Bioinformatics",
            is_oa=False,
            identifiers=[
                Identifier(
                    id_type="doi", id_value="10.1093/bioinformatics/btag102", source="openalex"
                )
            ],
        )
        saved_id, _, _ = repo.upsert_paper(p)
        saved = repo.get_paper(saved_id)
        assert saved is not None and saved.citekey is not None
        citekey = saved.citekey
        repo.upsert_decision(
            PaperDecision(paper_id=saved_id, tier="must_read", relevance_score=0.9)
        )

    pdfs_dir = proj / "pdfs"
    pdfs_dir.mkdir(parents=True, exist_ok=True)
    fake_pdf = pdfs_dir / f"{citekey}.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4 dummy")

    monkeypatch.setattr(
        ft_mod,
        "extract_text_from_pdf_file",
        lambda path: "SummArIzeR full text content from institutional PDF. " * 20,
    )

    res = runner.invoke(
        app,
        [
            "fetch",
            "--project-dir",
            str(proj),
            "--source",
            "local_pdf",
            "--tier",
            "must_read",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)
    assert out["metrics"]["fetched"] == 1
    assert out["items"][0]["source"] == "local_pdf"
    assert out["items"][0]["access_type"] == "local_user_pdf"
    assert out["items"][0]["local_path"] is not None
    assert (proj / out["items"][0]["local_path"]).is_file()


@respx.mock
def test_wiley_tdm_connector_redirect_encoding_errors_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from get_paper.connectors import wiley as wiley_mod
    from get_paper.connectors.wiley import WILEY_TDM_BASE_URL, WileyTDMConnector

    limiter = TokenBucketRateLimiter(
        requests_per_second=100.0, clock_fn=lambda: 0.0, sleep_fn=lambda _: None
    )
    monkeypatch.setattr(
        wiley_mod,
        "extract_text_from_pdf_bytes",
        lambda raw: (
            "Wiley TDM full text PDF content about pathway enrichment interpretation. " * 20
        ),
    )

    # 1. Entitled article with mandatory 302 redirect to binary PDF server & %2F DOI encoding
    respx.get(f"{WILEY_TDM_BASE_URL}/articles/10.1111%2F1467-923x.12168").mock(
        return_value=httpx.Response(
            302, headers={"Location": "https://cdn.wiley.example/binary/12168.pdf"}
        )
    )
    respx.get("https://cdn.wiley.example/binary/12168.pdf").mock(
        return_value=httpx.Response(
            200,
            content=b"%PDF-1.5 fake wiley pdf bytes",
            headers={"Content-Type": "application/pdf"},
        )
    )
    # 2. Invalid token -> 403
    respx.get(f"{WILEY_TDM_BASE_URL}/articles/10.1002%2Fbad.token").mock(
        return_value=httpx.Response(403)
    )
    # 3. Off-campus / unsubscribed Wiley DOI -> 404 classified as entitlement_denied
    respx.get(f"{WILEY_TDM_BASE_URL}/articles/10.1002%2Funsubscribed.1").mock(
        return_value=httpx.Response(404)
    )
    # 4. Rate limit exceeded -> 429 raises QuotaExceededError
    respx.get(f"{WILEY_TDM_BASE_URL}/articles/10.1002%2Fthrottled.1").mock(
        return_value=httpx.Response(429, headers={"Retry-After": "1"})
    )

    with WileyTDMConnector(
        tdm_token="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        rate_limiter=limiter,
        max_retries=1,
    ) as conn:
        ok = conn.fetch_article_by_doi("10.1111/1467-923X.12168")
        assert ok.status == "fetched"
        assert ok.source == "wiley_tdm"
        assert ok.access_type == "institutional_subscription"
        assert ok.text and "pathway enrichment" in ok.text

        bad_tok = conn.fetch_article_by_doi("10.1002/bad.token")
        assert bad_tok.status == "entitlement_denied"
        assert "403" in bad_tok.entitlement_note

        unsub = conn.fetch_article_by_doi("10.1002/unsubscribed.1")
        assert unsub.status == "entitlement_denied"
        assert "404" in unsub.entitlement_note

        with pytest.raises(QuotaExceededError):
            conn.fetch_article_by_doi("10.1002/throttled.1")

    # End-to-end CLI `get-paper fetch --source wiley` honoring policy_profile
    cfg_file = tmp_path / "user_config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))
    monkeypatch.delenv("WILEY_TDM_CLIENT_TOKEN", raising=False)
    set_user_config_value("wiley.tdm_token", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", path=cfg_file)
    set_user_config_value("wiley.requests_per_second", "3.0", path=cfg_file)

    proj = tmp_path / "wiley-proj"
    assert (
        runner.invoke(app, ["init", str(proj), "--project", "wiley-proj", "--json"]).exit_code == 0
    )
    lit_yml = proj / "literature.yml"
    lit_yml.write_text(
        lit_yml.read_text(encoding="utf-8").replace(
            "allow_full_text_mining: oa_only", "allow_full_text_mining: entitlement_required"
        ),
        encoding="utf-8",
    )

    with Repository.for_project(proj) as repo:
        p = PaperRecord(
            id="doi:10.1111/1467-923x.12168",
            title="Wiley Subscribed Article",
            abstract="Abstract text.",
            abstract_source="openalex_inverted",
            publication_year=2025,
            source_title="Wiley Journal",
            is_oa=False,
            identifiers=[
                Identifier(id_type="doi", id_value="10.1111/1467-923x.12168", source="openalex")
            ],
        )
        pid, _, _ = repo.upsert_paper(p)
        repo.upsert_decision(PaperDecision(paper_id=pid, tier="must_read", relevance_score=0.9))

    res_cli = runner.invoke(
        app,
        ["fetch", "--project-dir", str(proj), "--source", "wiley", "--tier", "must_read", "--json"],
    )
    assert res_cli.exit_code == 0, res_cli.output
    data = json.loads(res_cli.output)
    assert data["wiley_configured"] is True
    assert data["metrics"]["fetched"] == 1
    assert data["items"][0]["source"] == "wiley_tdm"
    assert data["items"][0]["access_type"] == "institutional_subscription"


@respx.mock
def test_springer_nature_tdm_and_openaccess_jats_connector_and_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from get_paper.connectors.springer import SPRINGER_BASE_URL, SpringerNatureConnector

    article_xml = SAMPLE_JATS_XML.split("\n", 1)[1]
    wrapped_jats = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<response><result><total>1</total></result><records>{article_xml}</records></response>"
    )
    empty_jats = "<response><result><total>0</total></result><records/></response>"

    captured_urls: list[str] = []

    def _sp_router(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        captured_urls.append(url_str)
        if "/xmldata/jats" in url_str and "10.1038/s41592-024-02526-w" in url_str:
            assert "api_key=sp_secret_1234/UNI-METRIC" in url_str
            return httpx.Response(200, text=wrapped_jats)
        if "/openaccess/jats" in url_str and "10.1038/s41592-025-02748-6" in url_str:
            assert "api_key=sp_secret_1234" in url_str
            return httpx.Response(200, text=wrapped_jats)
        if "/xmldata/jats" in url_str and "10.1038/unsubscribed" in url_str:
            return httpx.Response(200, text=empty_jats)
        if "/openaccess/jats" in url_str and "10.1038/unsubscribed" in url_str:
            return httpx.Response(200, text=empty_jats)
        return httpx.Response(403)

    respx.get(url__startswith=SPRINGER_BASE_URL).mock(side_effect=_sp_router)

    limiter = TokenBucketRateLimiter(
        requests_per_second=100.0, clock_fn=lambda: 0.0, sleep_fn=lambda _: None
    )

    with SpringerNatureConnector(
        api_key="sp_secret_1234",
        tdm_credential="sp_secret_1234/UNI-METRIC",
        rate_limiter=limiter,
    ) as conn:
        # 1. Subscribed non-OA Nature paper fetched via /xmldata/jats on api.springernature.com
        res_tdm = conn.fetch_article_by_doi(
            "10.1038/s41592-024-02526-w", is_oa=False, allow_tdm=True
        )
        assert res_tdm.status == "fetched"
        assert res_tdm.source == "springer_tdm"
        assert res_tdm.access_type == "institutional_subscription"
        assert res_tdm.text and "## Methods" in res_tdm.text

        # 2. OA Nature paper fetched via free /openaccess/jats when allow_tdm=False
        res_oa = conn.fetch_article_by_doi(
            "10.1038/s41592-025-02748-6", is_oa=True, allow_tdm=False
        )
        assert res_oa.status == "fetched"
        assert res_oa.source == "springer_openaccess"
        assert res_oa.access_type == "open_access"

        # 3. Unsubscribed Springer DOI returns entitlement_denied
        res_unsub = conn.fetch_article_by_doi("10.1038/unsubscribed", is_oa=False, allow_tdm=True)
        assert res_unsub.status == "entitlement_denied"

    # End-to-end CLI `get-paper fetch --source springer`
    cfg_file = tmp_path / "user_config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))
    monkeypatch.delenv("SPRINGER_API_KEY", raising=False)
    monkeypatch.delenv("SPRINGER_TDM_API_KEY", raising=False)
    monkeypatch.delenv("SPRINGER_API_METRIC", raising=False)
    set_user_config_value("springer.api_key", "sp_secret_1234", path=cfg_file)
    set_user_config_value("springer.api_metric", "UNI-METRIC", path=cfg_file)

    proj = tmp_path / "springer-proj"
    assert (
        runner.invoke(app, ["init", str(proj), "--project", "springer-proj", "--json"]).exit_code
        == 0
    )
    lit_yml = proj / "literature.yml"
    lit_yml.write_text(
        lit_yml.read_text(encoding="utf-8").replace(
            "allow_full_text_mining: oa_only", "allow_full_text_mining: entitlement_required"
        ),
        encoding="utf-8",
    )

    with Repository.for_project(proj) as repo:
        p = PaperRecord(
            id="doi:10.1038/s41592-024-02526-w",
            title="Enhancing functional gene set analysis with large language models",
            abstract=None,
            abstract_source="missing",
            publication_year=2024,
            source_title="Nature Methods",
            is_oa=False,
            identifiers=[
                Identifier(id_type="doi", id_value="10.1038/s41592-024-02526-w", source="openalex")
            ],
        )
        pid, _, _ = repo.upsert_paper(p)
        repo.upsert_decision(PaperDecision(paper_id=pid, tier="must_read", relevance_score=0.95))

    res_cli = runner.invoke(
        app,
        [
            "fetch",
            "--project-dir",
            str(proj),
            "--source",
            "springer",
            "--tier",
            "must_read",
            "--json",
        ],
    )
    assert res_cli.exit_code == 0, res_cli.output
    out = json.loads(res_cli.output)
    assert out["springer_configured"] is True
    assert out["springer_tdm_configured"] is True
    assert out["metrics"]["fetched"] == 1
    assert out["metrics"]["abstracts_backfilled"] == 1
    assert out["items"][0]["source"] == "springer_tdm"
    assert out["items"][0]["access_type"] == "institutional_subscription"
