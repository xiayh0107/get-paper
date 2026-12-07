"""Seed-based local citation graph builder with 50-ID batching and Brandes centrality."""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from get_paper.config import LiteratureConfig
from get_paper.connectors.openalex import OpenAlexConnector, normalize_doi, strip_openalex_prefix
from get_paper.db.repository import Repository
from get_paper.exporters.graphml import GraphNodeMetrics, export_graphml
from get_paper.models import CitationEdgeRecord, PaperRecord, RunRecord
from get_paper.pipelines.dedup import Deduplicator
from get_paper.scheduler.rate_limiter import QuotaExceededError


def compute_brandes_betweenness(
    node_ids: list[str],
    undirected_adj: dict[str, set[str]],
) -> dict[str, float]:
    """Pure-Python Brandes unweighted betweenness centrality (normalized to [0, 1])."""
    cb: dict[str, float] = {v: 0.0 for v in node_ids}
    n = len(node_ids)
    if n <= 2:
        return cb

    for s in node_ids:
        stack: list[str] = []
        pred: dict[str, list[str]] = {w: [] for w in node_ids}
        sigma: dict[str, float] = {w: 0.0 for w in node_ids}
        sigma[s] = 1.0
        dist: dict[str, int] = {w: -1 for w in node_ids}
        dist[s] = 0
        queue: deque[str] = deque([s])

        while queue:
            v = queue.popleft()
            stack.append(v)
            for w in undirected_adj.get(v, ()):
                if dist[w] < 0:
                    queue.append(w)
                    dist[w] = dist[v] + 1
                if dist[w] == dist[v] + 1:
                    sigma[w] += sigma[v]
                    pred[w].append(v)

        delta: dict[str, float] = {w: 0.0 for w in node_ids}
        while stack:
            w = stack.pop()
            for v in pred[w]:
                if sigma[w] > 0:
                    delta[v] += (sigma[v] / sigma[w]) * (1.0 + delta[w])
            if w != s:
                cb[w] += delta[w]

    # Undirected normalization factor: 2 / ((n - 1) * (n - 2)) after halving double counts
    scale = 1.0 / ((n - 1) * (n - 2))
    return {v: round(score * scale, 6) for v, score in cb.items()}


@dataclass
class GraphOutcome:
    run: RunRecord
    run_artifact_path: Path | None = None
    graphml_path: Path | None = None
    seed_ids: list[str] = field(default_factory=list)
    node_count: int = 0
    edge_count: int = 0
    top_foundational: list[dict[str, object]] = field(default_factory=list)
    top_bridges: list[dict[str, object]] = field(default_factory=list)
    top_fast_growing: list[dict[str, object]] = field(default_factory=list)
    quota_exceeded: bool = False


def _resolve_seed_papers(
    repo: Repository,
    connector: OpenAlexConnector,
    dedup: Deduplicator,
    seed_refs: list[str],
    config: LiteratureConfig,
) -> list[PaperRecord]:
    """Resolve seed papers from CLI refs, literature.yml seeds, or fallback to top must_read."""
    seeds: list[PaperRecord] = []
    seen_ids: set[str] = set()

    raw_refs: list[str] = list(seed_refs)
    if not raw_refs:
        for entry in config.citation_graph.seeds:
            if isinstance(entry, dict):
                for key in ("doi", "openalex_id", "citekey", "paper_id"):
                    if entry.get(key):
                        raw_refs.append(str(entry[key]))
                        break

    for ref in raw_refs:
        paper = repo.resolve_paper_ref(ref)
        if paper is None:
            # Try fetching remote seed from OpenAlex by W-ID or DOI
            cleaned_wid = strip_openalex_prefix(ref)
            fetched: PaperRecord | None = None
            if cleaned_wid and cleaned_wid.startswith("W") and cleaned_wid[1:].isdigit():
                batch = connector.fetch_by_ids([cleaned_wid])
                fetched = batch[0] if batch else None
            else:
                doi = normalize_doi(ref)
                if doi and "/" in doi:
                    fetched = connector.fetch_work_by_doi(doi)
            if fetched is not None:
                res = dedup.ingest(fetched)
                paper = repo.get_paper(res.paper_id)
        if paper is not None and paper.id not in seen_ids:
            seen_ids.add(paper.id)
            seeds.append(paper)

    # Fallback: use top 3 must_read papers if no explicit seeds provided
    if not seeds and not raw_refs:
        for dec in repo.list_decisions(tier="must_read")[:3]:
            paper = repo.get_paper(dec.paper_id)
            if paper is not None and paper.id not in seen_ids:
                seen_ids.add(paper.id)
                seeds.append(paper)

    return seeds


def build_citation_graph(
    project_dir: Path,
    config: LiteratureConfig,
    repo: Repository,
    connector: OpenAlexConnector,
    *,
    seed_refs: list[str] | None = None,
    max_depth: int | None = None,
    max_nodes: int | None = None,
    directions: list[str] | None = None,
    min_year: int | None = None,
    dry_run: bool = False,
) -> GraphOutcome:
    """Expand bounded seed-based citation graph via OpenAlex batch queries and export GraphML."""
    depth_limit = max_depth if max_depth is not None else config.citation_graph.max_depth
    node_limit = max_nodes if max_nodes is not None else config.citation_graph.max_nodes
    active_dirs = set(directions or config.citation_graph.direction)
    effective_min_year = min_year if min_year is not None else config.citation_graph.min_year

    run = repo.start_run(
        project_id=config.project,
        run_type="graph",
        source="openalex",
        query=f"seeds={seed_refs or config.citation_graph.seeds} depth={depth_limit} max_nodes={node_limit}",
        config_hash=config.config_hash(),
    )
    connector.run_id = run.id
    connector.usage_callback = repo.record_api_usage
    dedup = Deduplicator(repo)

    outcome = GraphOutcome(run=run)

    try:
        seeds = _resolve_seed_papers(repo, connector, dedup, seed_refs or [], config)
        if not seeds:
            run.errors.append(
                "No seed papers found. Pass `--seed <doi|citekey|W...>` or add seeds to literature.yml "
                "(or run `get-paper queue` first)."
            )
            run.status = "failed"
            outcome.run_artifact_path = repo.finish_run(run, None if dry_run else project_dir)
            return outcome

        outcome.seed_ids = [s.id for s in seeds]
        node_depth: dict[str, int] = {s.id: 0 for s in seeds}
        nodes_by_id: dict[str, PaperRecord] = {s.id: s for s in seeds}
        wid_to_pid: dict[str, str] = {}
        for s in seeds:
            wid = s.get_identifier("openalex_id")
            if wid:
                wid_to_pid[wid] = s.id

        edges_map: dict[tuple[str, str], CitationEdgeRecord] = {}

        frontier: list[PaperRecord] = list(seeds)
        for current_depth in range(depth_limit):
            if not frontier or len(nodes_by_id) >= node_limit:
                break

            next_frontier: list[PaperRecord] = []

            # 1. Forward references (batch hydrate 50 OpenAlex W-IDs per request!)
            if "references" in active_dirs and len(nodes_by_id) < node_limit:
                needed_wids: list[str] = []
                ref_links: list[tuple[str, str]] = []  # (citing_pid, target_wid)
                for node in frontier:
                    for ref_wid in node.referenced_openalex_ids:
                        ref_links.append((node.id, ref_wid))
                        if ref_wid not in wid_to_pid:
                            needed_wids.append(ref_wid)

                budget = max(0, node_limit - len(nodes_by_id))
                unique_needed = list(dict.fromkeys(needed_wids))[:budget]

                if unique_needed:
                    fetched_refs = connector.fetch_by_ids(unique_needed)
                    for ref_paper in fetched_refs:
                        if (
                            effective_min_year is not None
                            and ref_paper.publication_year is not None
                            and ref_paper.publication_year < effective_min_year
                        ):
                            continue
                        if len(nodes_by_id) >= node_limit:
                            break
                        if not dry_run:
                            res = dedup.ingest(ref_paper)
                            stored = repo.get_paper(res.paper_id) or ref_paper
                        else:
                            stored = ref_paper
                        r_wid = stored.get_identifier("openalex_id")
                        if r_wid:
                            wid_to_pid[r_wid] = stored.id
                        if stored.id not in nodes_by_id:
                            nodes_by_id[stored.id] = stored
                            node_depth[stored.id] = current_depth + 1
                            next_frontier.append(stored)

                # Materialize edges for all references whose target is now in the local graph
                for citing_pid, target_wid in ref_links:
                    target_pid = wid_to_pid.get(target_wid)
                    if target_pid and target_pid != citing_pid and target_pid in nodes_by_id:
                        edge = CitationEdgeRecord(
                            citing_paper_id=citing_pid,
                            cited_paper_id=target_pid,
                            source="openalex",
                        )
                        edges_map[(citing_pid, target_pid)] = edge
                        if not dry_run:
                            repo.upsert_citation_edge(edge)

            # 2. Backward citations (cited_by via filter=cites:W...)
            if "cited_by" in active_dirs and len(nodes_by_id) < node_limit:
                remaining_budget = max(0, node_limit - len(nodes_by_id))
                per_node_cap = max(5, min(50, remaining_budget // max(1, len(frontier)) + 5))
                for node in frontier:
                    if len(nodes_by_id) >= node_limit:
                        break
                    wid = node.get_identifier("openalex_id")
                    if not wid:
                        continue
                    budget_now = max(0, node_limit - len(nodes_by_id))
                    citers = connector.fetch_citing_works(
                        wid,
                        limit=min(per_node_cap, budget_now),
                        min_year=effective_min_year,
                    )
                    for citer in citers:
                        if len(nodes_by_id) >= node_limit and citer.id not in nodes_by_id:
                            break
                        if not dry_run:
                            res = dedup.ingest(citer)
                            stored = repo.get_paper(res.paper_id) or citer
                        else:
                            stored = citer
                        c_wid = stored.get_identifier("openalex_id")
                        if c_wid:
                            wid_to_pid[c_wid] = stored.id
                        if stored.id not in nodes_by_id:
                            nodes_by_id[stored.id] = stored
                            node_depth[stored.id] = current_depth + 1
                            next_frontier.append(stored)
                        if stored.id != node.id:
                            edge = CitationEdgeRecord(
                                citing_paper_id=stored.id,
                                cited_paper_id=node.id,
                                source="openalex",
                            )
                            edges_map[(stored.id, node.id)] = edge
                            if not dry_run:
                                repo.upsert_citation_edge(edge)

            frontier = next_frontier

        # Cross-wire any remaining internal references among hydrated graph nodes at zero API cost
        for pid, paper in nodes_by_id.items():
            for ref_wid in paper.referenced_openalex_ids:
                target_pid = wid_to_pid.get(ref_wid)
                if target_pid and target_pid != pid and target_pid in nodes_by_id:
                    key = (pid, target_pid)
                    if key not in edges_map:
                        edge = CitationEdgeRecord(
                            citing_paper_id=pid,
                            cited_paper_id=target_pid,
                            source="openalex",
                        )
                        edges_map[key] = edge
                        if not dry_run:
                            repo.upsert_citation_edge(edge)

        # Compute graph analytics
        in_deg: Counter[str] = Counter()
        out_deg: Counter[str] = Counter()
        undirected_adj: dict[str, set[str]] = defaultdict(set)
        all_edges = list(edges_map.values())

        for edge in all_edges:
            out_deg[edge.citing_paper_id] += 1
            in_deg[edge.cited_paper_id] += 1
            undirected_adj[edge.citing_paper_id].add(edge.cited_paper_id)
            undirected_adj[edge.cited_paper_id].add(edge.citing_paper_id)

        betweenness = compute_brandes_betweenness(list(nodes_by_id.keys()), undirected_adj)
        current_year = datetime.now(UTC).year
        seed_set = set(outcome.seed_ids)

        node_metrics: list[GraphNodeMetrics] = []
        for pid, paper in nodes_by_id.items():
            age = max(1, current_year - (paper.publication_year or current_year) + 1)
            recent_rate = round((paper.citation_count or 0) / age, 2)
            bw = betweenness.get(pid, 0.0)
            ind = in_deg.get(pid, 0)
            if pid in seed_set:
                role = "seed"
            elif bw >= 0.05:
                role = "bridge"
            elif ind >= 2:
                role = "foundational"
            elif (paper.publication_year or 0) >= current_year - 2 and recent_rate >= 10.0:
                role = "fast_growing"
            else:
                role = "context"
            node_metrics.append(
                GraphNodeMetrics(
                    paper=paper,
                    is_seed=(pid in seed_set),
                    depth=node_depth.get(pid, 0),
                    in_degree=ind,
                    out_degree=out_deg.get(pid, 0),
                    betweenness=bw,
                    recent_citation_rate=recent_rate,
                    role=role,
                )
            )

        def _summarize(nm: GraphNodeMetrics) -> dict[str, object]:
            return {
                "paper_id": nm.paper.id,
                "citekey": nm.paper.citekey,
                "title": nm.paper.title,
                "year": nm.paper.publication_year,
                "citation_count": nm.paper.citation_count,
                "in_degree": nm.in_degree,
                "betweenness": nm.betweenness,
                "recent_citation_rate": nm.recent_citation_rate,
                "role": nm.role,
            }

        non_seeds = [n for n in node_metrics if not n.is_seed]
        outcome.top_foundational = [
            _summarize(n)
            for n in sorted(
                non_seeds, key=lambda x: (x.in_degree, x.paper.citation_count or 0), reverse=True
            )[:10]
        ]
        outcome.top_bridges = [
            _summarize(n)
            for n in sorted(non_seeds, key=lambda x: x.betweenness, reverse=True)[:10]
            if n.betweenness > 0
        ]
        outcome.top_fast_growing = [
            _summarize(n)
            for n in sorted(non_seeds, key=lambda x: x.recent_citation_rate, reverse=True)[:10]
        ]
        outcome.node_count = len(node_metrics)
        outcome.edge_count = len(all_edges)

        if not dry_run:
            outcome.graphml_path = export_graphml(
                node_metrics,
                all_edges,
                project_dir / "graphs" / "citation_graph.graphml",
            )

        run.status = "succeeded"
    except QuotaExceededError as exc:
        outcome.quota_exceeded = True
        run.errors.append(str(exc))
        run.status = "partial" if outcome.node_count > 0 else "failed"
    except Exception as exc:
        run.errors.append(f"Graph expansion failed: {exc}")
        run.status = "partial" if outcome.node_count > 0 else "failed"

    run.metrics = {
        "dry_run": dry_run,
        "seed_count": len(outcome.seed_ids),
        "nodes": outcome.node_count,
        "edges": outcome.edge_count,
        "max_depth": depth_limit,
        "max_nodes": node_limit,
    }
    outcome.run_artifact_path = repo.finish_run(run, None if dry_run else project_dir)
    return outcome
