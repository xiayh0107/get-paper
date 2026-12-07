"""Unit tests for Brandes betweenness centrality and OpenAlex batched citation graph builder."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import respx

from get_paper.config import LiteratureConfig
from get_paper.connectors.openalex import OPENALEX_BASE_URL, OpenAlexConnector
from get_paper.db.repository import Repository
from get_paper.pipelines.dedup import Deduplicator
from get_paper.pipelines.graph import build_citation_graph, compute_brandes_betweenness
from get_paper.scheduler.rate_limiter import TokenBucketRateLimiter
from tests.conftest import make_openalex_work


def test_brandes_betweenness_identifies_bridge_node() -> None:
    # Two triangles (A,B,C) and (D,E,F) linked exclusively through bridge node C-D
    nodes = ["A", "B", "C", "D", "E", "F"]
    adj = {
        "A": {"B", "C"},
        "B": {"A", "C"},
        "C": {"A", "B", "D"},
        "D": {"C", "E", "F"},
        "E": {"D", "F"},
        "F": {"D", "E"},
    }
    scores = compute_brandes_betweenness(nodes, adj)
    assert scores["C"] == scores["D"]
    assert scores["C"] > scores["A"]
    assert scores["A"] == 0.0


@respx.mock
def test_seed_citation_graph_batches_references_and_exports_graphml(tmp_path: Path) -> None:
    seed_work = make_openalex_work(
        wid="W100",
        doi="https://doi.org/10.1000/seed",
        title="Seed Paper on Literature Agents",
        year=2024,
        citations=30,
        referenced_works=["https://openalex.org/W201", "https://openalex.org/W202"],
    )
    ref1 = make_openalex_work(
        wid="W201",
        doi="https://doi.org/10.1000/ref1",
        title="Foundational Retrieval Paper",
        year=2021,
        citations=500,
    )
    ref2 = make_openalex_work(
        wid="W202",
        doi="https://doi.org/10.1000/ref2",
        title="Old Paper Filtered by Min Year",
        year=2010,
        citations=100,
    )
    citer = make_openalex_work(
        wid="W301",
        doi="https://doi.org/10.1000/citer1",
        title="Follow-up Multi-Agent Review Paper",
        year=2025,
        citations=12,
        referenced_works=["https://openalex.org/W100", "https://openalex.org/W201"],
    )

    batch_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal batch_calls
        flt = request.url.params.get("filter", "")
        if flt.startswith("openalex:"):
            batch_calls += 1
            return httpx.Response(200, json={"meta": {"count": 2}, "results": [ref1, ref2]})
        if flt.startswith("cites:W100"):
            return httpx.Response(
                200, json={"meta": {"count": 1, "next_cursor": None}, "results": [citer]}
            )
        return httpx.Response(200, json={"meta": {"count": 0, "next_cursor": None}, "results": []})

    respx.get(f"{OPENALEX_BASE_URL}/works").mock(side_effect=handler)

    config = LiteratureConfig(project="graph-test", question="Test citation graph")
    limiter = TokenBucketRateLimiter(100.0, clock_fn=lambda: 0.0, sleep_fn=lambda _: None)

    with (
        Repository.for_project(tmp_path) as repo,
        OpenAlexConnector(rate_limiter=limiter) as connector,
    ):
        dedup = Deduplicator(repo)
        seed_res = dedup.ingest(connector.normalize(seed_work))

        out = build_citation_graph(
            tmp_path,
            config,
            repo,
            connector,
            seed_refs=[seed_res.paper_id],
            max_depth=1,
            max_nodes=50,
            min_year=2015,
        )

    assert out.run.status == "succeeded"
    assert batch_calls == 1  # Both W201 & W202 hydrated in a single batched pipe-OR query!
    # W202 (year 2010) filtered out by min_year=2015 -> 3 nodes: W100, W201, W301
    assert out.node_count == 3
    # Edges: W100->W201, W301->W100, plus zero-cost cross-wire W301->W201!
    assert out.edge_count == 3
    assert out.graphml_path is not None and out.graphml_path.exists()

    tree = ET.parse(out.graphml_path)
    root = tree.getroot()
    ns = {"g": "http://graphml.graphdrawing.org/xmlns"}
    assert len(root.findall(".//g:node", ns)) == 3
    assert len(root.findall(".//g:edge", ns)) == 3
