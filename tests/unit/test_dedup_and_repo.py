"""Unit tests for 5-tier cross-source deduplication and SQLite repository merges."""

from __future__ import annotations

from pathlib import Path

from get_paper.connectors.openalex import OpenAlexConnector
from get_paper.db.repository import Repository
from get_paper.models import Identifier
from get_paper.pipelines.dedup import Deduplicator
from tests.conftest import make_openalex_work


def test_five_tier_deduplication_and_merge(tmp_path: Path) -> None:
    conn = OpenAlexConnector()
    with Repository(tmp_path / "papers.sqlite") as repo:
        dedup = Deduplicator(repo)

        # Initial paper (P1 DOI)
        p1 = conn.normalize(
            make_openalex_work(
                wid="W1",
                doi="https://doi.org/10.1000/same-paper",
                title="Autonomous Agents for Literature Synthesis",
                year=2024,
                citations=10,
                no_abstract=True,
            )
        )
        r1 = dedup.ingest(p1)
        assert r1.action == "inserted"
        assert r1.match_level == "new"

        # Same DOI with uppercase + richer abstract + higher citation count -> P1 merge
        p1_dup = conn.normalize(
            make_openalex_work(
                wid="W1_ALT",
                doi="HTTPS://DOI.ORG/10.1000/SAME-PAPER",
                title="Autonomous Agents for Literature Synthesis",
                year=2024,
                citations=25,
                pmid="999888",
            )
        )
        r2 = dedup.ingest(p1_dup)
        assert r2.match_level == "P1_doi"
        assert r2.action == "updated"
        assert r2.paper_id == r1.paper_id
        merged = repo.get_paper(r1.paper_id)
        assert merged is not None
        assert merged.citation_count == 25
        assert merged.abstract is not None
        assert merged.get_identifier("pmid") == "999888"
        assert merged.get_identifier("openalex_id") in {"W1", "W1_ALT"}

        # P3 exact title + first author + year fingerprint without DOI -> auto-merge
        p3_no_doi = conn.normalize(
            make_openalex_work(
                wid="W3_NO_DOI",
                doi=None,
                title="Autonomous Agents for Literature Synthesis!",
                year=2024,
                citations=25,
            )
        )
        p3_no_doi.identifiers = [Identifier(id_type="scopus_id", id_value="SC99", source="scopus")]
        r3 = dedup.ingest(p3_no_doi)
        assert r3.match_level == "P3_fingerprint"
        assert r3.paper_id == r1.paper_id
        assert repo.count_papers() == 1

        # P4/P5 fuzzy near-duplicate: preprint in 2023 with slightly revised title and no matching ID
        p4_preprint = conn.normalize(
            make_openalex_work(
                wid="W4_PREPRINT",
                doi="https://doi.org/10.48550/arxiv.2312.00001",
                title="Autonomous LLM Agents for Literature Synthesis",
                year=2023,
                citations=3,
            )
        )
        r4 = dedup.ingest(p4_preprint)
        assert r4.action == "inserted"
        assert len(r4.flagged_candidates) == 1
        cand = r4.flagged_candidates[0]
        assert cand.status == "needs_review"
        assert repo.count_papers() == 2

        # Human confirms merge via repository -> back to 1 canonical paper with both DOIs preserved!
        assert repo.resolve_dedup_candidate(cand.id, "merge") is True
        assert repo.count_papers() == 1
        assert repo.resolve_paper_ref("10.48550/arxiv.2312.00001") is not None
        assert repo.resolve_paper_ref("10.1000/same-paper") is not None
    conn.close()
