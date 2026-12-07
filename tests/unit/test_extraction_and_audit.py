"""Unit tests for extraction schema gatekeeper, CSV human round-trip, and citation verifier."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from get_paper.config import LiteratureConfig
from get_paper.connectors.openalex import OpenAlexConnector
from get_paper.db.repository import Repository
from get_paper.pipelines.audit import verify_review_markdown
from get_paper.pipelines.dedup import Deduplicator
from get_paper.pipelines.extraction import (
    ExtractionValidationError,
    apply_extractions,
    import_review_matrix_csv,
    prepare_extraction_batch,
)
from get_paper.pipelines.ranking import build_reading_queue
from tests.conftest import make_openalex_work


def _setup_sample_project(tmp_path: Path) -> tuple[LiteratureConfig, Repository, str, str]:
    config = LiteratureConfig(
        project="test-lit",
        question="How do LLM agents perform structured literature extraction?",
        extraction_schema=["method", "dataset", "main_finding", "limitation"],
    )
    repo = Repository.for_project(tmp_path)
    repo.initialize()
    conn = OpenAlexConnector()
    dedup = Deduplicator(repo)

    p_abs = conn.normalize(
        make_openalex_work(
            wid="W10",
            doi="https://doi.org/10.1000/with-abstract",
            title="Structured Evidence Extraction with LLM Agents",
            year=2024,
            citations=60,
        )
    )
    p_no_abs = conn.normalize(
        make_openalex_work(
            wid="W11",
            doi="https://doi.org/10.1000/no-abstract",
            title="Closed Access Survey on Agents",
            year=2023,
            citations=5,
            no_abstract=True,
            is_oa=False,
        )
    )
    r1 = dedup.ingest(p_abs)
    r2 = dedup.ingest(p_no_abs)
    conn.close()
    return config, repo, r1.paper_id, r2.paper_id


def test_extraction_gatekeeper_rejects_hallucinations_and_roundtrips_csv(tmp_path: Path) -> None:
    config, repo, pid_abs, pid_no_abs = _setup_sample_project(tmp_path)
    try:
        q_out = build_reading_queue(tmp_path, config, repo)
        assert q_out.tier_counts.get("must_read") == 1
        assert q_out.tier_counts.get("check_entitlement") == 1

        batch = prepare_extraction_batch(repo, config, tier="all", batch_size=10)
        assert batch["batch_count"] == 2
        no_abs_item = next(p for p in batch["papers"] if p["paper_id"] == pid_no_abs)
        assert any("ABSTRACT_UNAVAILABLE" in w for w in no_abs_item["warnings"])

        # Reject unknown paper_id
        with pytest.raises(ExtractionValidationError) as exc1:
            apply_extractions(
                repo,
                config,
                tmp_path,
                [
                    {
                        "paper_id": "doi:10.9999/ghost",
                        "method": "x",
                        "dataset": "y",
                        "main_finding": "z",
                        "limitation": "w",
                    }
                ],
                model_name="test-agent",
            )
        assert "does not exist" in str(exc1.value)

        # Reject fabricated abstract claim on a paper lacking an abstract
        with pytest.raises(ExtractionValidationError) as exc2:
            apply_extractions(
                repo,
                config,
                tmp_path,
                [
                    {
                        "paper_id": pid_no_abs,
                        "method": "not_reported_in_abstract",
                        "dataset": "not_reported_in_abstract",
                        "main_finding": "not_reported_in_abstract",
                        "limitation": "not_reported_in_abstract",
                        "claims": [
                            {
                                "claim": "Fabricated claim",
                                "evidence": "Quote",
                                "section": "abstract",
                                "confidence": 0.9,
                            }
                        ],
                    }
                ],
                model_name="test-agent",
            )
        assert "NO abstract in SQLite" in str(exc2.value)

        # Valid grounded extraction succeeds
        apply_out = apply_extractions(
            repo,
            config,
            tmp_path,
            [
                {
                    "paper_id": pid_abs,
                    "source_basis": "abstract",
                    "method": "Multi-agent schema extraction",
                    "dataset": "PubMed benchmark",
                    "main_finding": "Improves recall significantly",
                    "limitation": "Abstracts only",
                    "confidence": 0.82,
                    "claims": [
                        {
                            "claim": "Agents automate screening with high recall.",
                            "evidence": "automate literature screening ... with high recall.",
                            "section": "abstract",
                            "confidence": 0.82,
                        }
                    ],
                }
            ],
            model_name="test-agent",
        )
        assert apply_out.saved_count == 1
        assert apply_out.matrix_csv_path and apply_out.matrix_csv_path.exists()
        assert apply_out.claims_json_path and apply_out.claims_json_path.exists()

        # Simulate human editing review_matrix.csv
        csv_path = apply_out.matrix_csv_path
        rows = list(csv.DictReader(csv_path.open("r", encoding="utf-8")))
        assert len(rows) == 1
        assert rows[0]["reviewed_by_human"] == "no"
        rows[0]["limitation"] = "Evaluated on English abstracts only (human verified)"
        with csv_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)

        imp = import_review_matrix_csv(repo, config, tmp_path, csv_path)
        assert imp.updated_count == 1
        assert imp.marked_reviewed_count == 1

        ext = repo.get_latest_extraction(pid_abs)
        assert ext is not None
        assert ext.reviewed_by_human is True
        assert "human verified" in ext.content["limitation"]

        # Citation-grounded review verify: pass on real citekey, fail on hallucinated citekey
        p_stored = repo.get_paper(pid_abs)
        assert p_stored is not None and p_stored.citekey
        good_md = tmp_path / "outputs" / "good_review.md"
        good_md.write_text(f"Prior work [@{p_stored.citekey}] improves recall.\n", encoding="utf-8")
        v_good = verify_review_markdown(repo, good_md)
        assert v_good.passed is True
        assert v_good.verified_human_reviewed == 1

        bad_md = tmp_path / "outputs" / "bad_review.md"
        bad_md.write_text(
            f"Valid [@{p_stored.citekey}] and fake [@hallucinated2025paper].\n", encoding="utf-8"
        )
        v_bad = verify_review_markdown(repo, bad_md)
        assert v_bad.passed is False
        assert "citekey:hallucinated2025paper" in v_bad.unresolved
    finally:
        repo.close()
