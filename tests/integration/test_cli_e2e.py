"""End-to-end CLI integration tests exercising every command via Typer CliRunner + respx."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import respx
from typer.testing import CliRunner

from get_paper.cli.app import app
from get_paper.connectors.openalex import OPENALEX_BASE_URL
from tests.conftest import make_openalex_work

runner = CliRunner()


@respx.mock
def test_full_7_step_cli_workflow_e2e(tmp_path: Path) -> None:
    proj = tmp_path / "llm-review"

    w1 = make_openalex_work(
        wid="W501",
        doi="https://doi.org/10.1000/llm-agent-501",
        title="LLM Agents for Literature Review Automation",
        year=2024,
        citations=80,
        referenced_works=["https://openalex.org/W502"],
    )
    w2 = make_openalex_work(
        wid="W502",
        doi="https://doi.org/10.1000/llm-agent-502",
        title="A Survey of Systematic Literature Screening",
        year=2023,
        doc_type="review",
        citations=140,
    )

    def openalex_router(request: httpx.Request) -> httpx.Response:
        flt = request.url.params.get("filter", "")
        if flt.startswith("openalex:"):
            return httpx.Response(200, json={"meta": {"count": 1}, "results": [w2]})
        if flt.startswith("cites:"):
            return httpx.Response(
                200, json={"meta": {"count": 0, "next_cursor": None}, "results": []}
            )
        return httpx.Response(
            200,
            json={"meta": {"count": 2, "next_cursor": None}, "results": [w1, w2]},
        )

    respx.get(f"{OPENALEX_BASE_URL}/works").mock(side_effect=openalex_router)

    # 1. init
    res_init = runner.invoke(
        app,
        [
            "init",
            str(proj),
            "--project",
            "llm-review",
            "--question",
            "How do LLM agents automate literature review?",
            "--query",
            '"LLM agent" "literature review"',
            "--since",
            "2022",
            "--json",
        ],
    )
    assert res_init.exit_code == 0, res_init.output
    assert json.loads(res_init.output)["ok"] is True
    assert (proj / "literature.yml").exists()
    assert (proj / "data" / "papers.sqlite").exists()

    # 2. search --dry-run
    res_search = runner.invoke(
        app,
        [
            "search",
            '"LLM agent"',
            "--since",
            "2022",
            "--dry-run",
            "--project-dir",
            str(proj),
            "--json",
        ],
    )
    assert res_search.exit_code == 0, res_search.output
    search_data = json.loads(res_search.output)
    assert search_data["total_remote_hits"] == 2
    assert search_data["returned"] == 0

    # 3. sync (first run adds 2 papers, second run is 100% idempotent)
    res_sync1 = runner.invoke(app, ["sync", "--project-dir", str(proj), "--json"])
    assert res_sync1.exit_code == 0, res_sync1.output
    sync1 = json.loads(res_sync1.output)
    assert sync1["ok"] is True
    assert sync1["metrics"]["added"] == 2
    assert (proj / "bibtex" / "references.bib").exists()
    assert (proj / "outputs" / "changes.md").exists()

    res_sync2 = runner.invoke(app, ["sync", "--project-dir", str(proj), "--no-cache", "--json"])
    assert res_sync2.exit_code == 0, res_sync2.output
    sync2 = json.loads(res_sync2.output)
    assert sync2["metrics"]["added"] == 0
    assert sync2["metrics"]["unchanged"] == 2

    # 4. queue
    res_queue = runner.invoke(app, ["queue", "--project-dir", str(proj), "--top", "10", "--json"])
    assert res_queue.exit_code == 0, res_queue.output
    q_data = json.loads(res_queue.output)
    assert q_data["total_ranked"] == 2
    assert (proj / "outputs" / "reading_queue.md").exists()

    # 5. extract prepare -> apply -> status -> import-csv
    res_prep = runner.invoke(
        app,
        ["extract", "prepare", "--project-dir", str(proj), "--tier", "must_read", "--json"],
    )
    assert res_prep.exit_code == 0, res_prep.output
    prep = json.loads(res_prep.output)
    assert prep["batch_count"] == 2
    first_paper = prep["papers"][0]

    extracted_file = tmp_path / "extracted.json"
    extracted_file.write_text(
        json.dumps(
            [
                {
                    "paper_id": first_paper["paper_id"],
                    "source_basis": "abstract",
                    "research_question": "Automating literature screening",
                    "method": "LLM agent pipeline",
                    "dataset": "not_reported_in_abstract",
                    "sample_size": "not_reported_in_abstract",
                    "baseline": "not_reported_in_abstract",
                    "main_finding": "High recall evidence extraction",
                    "limitation": "Abstract-level evidence only",
                    "relevance_to_project": "High",
                    "confidence": 0.78,
                    "claims": [
                        {
                            "claim": "Agents improve structured extraction recall.",
                            "evidence": "automate literature screening and structured evidence extraction with high recall.",
                            "section": "abstract",
                            "confidence": 0.78,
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
            str(extracted_file),
            "--model",
            "integration-test-agent",
            "--json",
        ],
    )
    assert res_apply.exit_code == 0, res_apply.output
    assert json.loads(res_apply.output)["saved_count"] == 1
    assert (proj / "outputs" / "review_matrix.csv").exists()
    assert (proj / "outputs" / "claims.json").exists()

    # 6. graph
    res_graph = runner.invoke(
        app,
        [
            "graph",
            "--project-dir",
            str(proj),
            "--seed",
            "10.1000/llm-agent-501",
            "--depth",
            "1",
            "--json",
        ],
    )
    assert res_graph.exit_code == 0, res_graph.output
    g_data = json.loads(res_graph.output)
    assert g_data["node_count"] == 2
    assert g_data["edge_count"] == 1
    assert (proj / "graphs" / "citation_graph.graphml").exists()

    # 7. review verify (pass & fail) + watch + audit + skill install
    draft = proj / "outputs" / "related_work_draft.md"
    draft.write_text(
        f"Recent work [@{first_paper['citekey']}] demonstrates agents.\n", encoding="utf-8"
    )
    res_ver = runner.invoke(
        app, ["review", "verify", str(draft), "--project-dir", str(proj), "--json"]
    )
    assert res_ver.exit_code == 0, res_ver.output
    assert json.loads(res_ver.output)["ok"] is True

    bad_draft = proj / "outputs" / "bad_draft.md"
    bad_draft.write_text("Claim supported by [@nonexistent2029fake].\n", encoding="utf-8")
    res_bad = runner.invoke(
        app, ["review", "verify", str(bad_draft), "--project-dir", str(proj), "--json"]
    )
    assert res_bad.exit_code == 2

    res_watch = runner.invoke(app, ["watch", "--project-dir", str(proj), "--weekly", "--json"])
    assert res_watch.exit_code == 0, res_watch.output
    assert (proj / "outputs" / "weekly_digest.md").exists()

    res_audit = runner.invoke(app, ["audit", "--project-dir", str(proj), "--json"])
    assert res_audit.exit_code == 0, res_audit.output
    audit_data = json.loads(res_audit.output)
    assert audit_data["corpus"]["total_papers"] == 2
    assert audit_data["extractions"]["total_extracted_papers"] == 1

    skill_dest = tmp_path / "installed-skill"
    res_skill = runner.invoke(app, ["skill", "install", "--dest", str(skill_dest), "--json"])
    assert res_skill.exit_code == 0, res_skill.output
    assert (skill_dest / "SKILL.md").exists()
    assert (skill_dest / "references" / "openalex-query-guide.md").exists()
