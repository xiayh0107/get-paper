"""Multi-signal reading queue scorer and tier classifier (docs/06 Step 4)."""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from get_paper.config import LiteratureConfig
from get_paper.connectors.base import evaluate_entitlement
from get_paper.db.repository import Repository
from get_paper.exporters.markdown import export_reading_queue_md
from get_paper.models import PaperDecision, PaperRecord, TierType

TOKEN_STOPWORDS = {
    "a",
    "an",
    "the",
    "and",
    "or",
    "for",
    "of",
    "in",
    "on",
    "to",
    "with",
    "by",
    "from",
    "is",
    "are",
    "be",
    "that",
    "this",
    "what",
    "how",
    "can",
    "do",
    "we",
    "our",
    "their",
    "major",
    "using",
    "based",
    "via",
    "into",
}


def _tokenize(text: str) -> list[str]:
    return [tok for tok in re.findall(r"[a-z0-9]{2,}", text.lower()) if tok not in TOKEN_STOPWORDS]


def _compute_bm25_scores(query_terms: list[str], docs: list[list[str]]) -> list[float]:
    """Pure-Python Okapi BM25 over paper title+abstract documents."""
    n = len(docs)
    if n == 0 or not query_terms:
        return [0.0] * n

    doc_freqs: Counter[str] = Counter()
    doc_tfs: list[Counter[str]] = []
    total_len = 0
    for doc in docs:
        tf = Counter(doc)
        doc_tfs.append(tf)
        total_len += len(doc)
        for term in tf:
            doc_freqs[term] += 1

    avgdl = total_len / n if total_len > 0 else 1.0
    k1 = 1.5
    b = 0.75
    unique_query = list(dict.fromkeys(query_terms))

    scores: list[float] = []
    for doc, tf in zip(docs, doc_tfs, strict=True):
        dl = len(doc)
        score = 0.0
        for q in unique_query:
            f = tf.get(q, 0)
            if f == 0:
                continue
            df = doc_freqs.get(q, 0)
            idf = math.log(1.0 + (n - df + 0.5) / (df + 0.5))
            denom = f + k1 * (1.0 - b + b * (dl / avgdl))
            score += idf * (f * (k1 + 1.0)) / denom
        scores.append(score)
    return scores


@dataclass
class QueueOutcome:
    decisions: list[PaperDecision]
    tier_counts: dict[str, int]
    output_path: Path | None


def build_reading_queue(
    project_dir: Path,
    config: LiteratureConfig,
    repo: Repository,
    *,
    top_override: int | None = None,
    dry_run: bool = False,
) -> QueueOutcome:
    """Rank all non-stub papers across multi-signal rubric and emit reading_queue.md."""
    papers = repo.list_papers(include_stubs=False)
    if not papers:
        out_path = None
        if not dry_run:
            out_path = export_reading_queue_md(
                config.project,
                config.question,
                {},
                [],
                project_dir / "outputs" / "reading_queue.md",
            )
        return QueueOutcome(decisions=[], tier_counts={}, output_path=out_path)

    query_text = f"{config.question} {config.sources.openalex.query}"
    query_terms = _tokenize(query_text)

    # Weight title tokens 2x vs abstract tokens
    docs = [_tokenize(f"{p.title} {p.title} {p.abstract or ''}") for p in papers]
    raw_bm25 = _compute_bm25_scores(query_terms, docs)
    max_bm25 = max(raw_bm25) if raw_bm25 else 0.0

    # Citation normalization
    log_cites = [math.log1p(max(0, p.citation_count or 0)) for p in papers]
    max_log_cite = max(log_cites) if log_cites else 0.0

    # Recency normalization
    current_year = datetime.now(UTC).year
    valid_years = [p.publication_year for p in papers if p.publication_year is not None]
    min_year = min(valid_years) if valid_years else current_year - 10
    year_span = max(1, current_year - min_year)

    # Local citation graph in-degree bonus when edges exist
    in_degree: Counter[str] = Counter()
    for edge in repo.list_citation_edges():
        in_degree[edge.cited_paper_id] += 1
    max_in_deg = max(in_degree.values()) if in_degree else 0

    weights = dict(config.ranking.weights)
    active_signals = set(config.ranking.signals)

    scored: list[tuple[PaperRecord, float, dict[str, float], bool]] = []
    for p, bm25_val, lc in zip(papers, raw_bm25, log_cites, strict=True):
        sem = (bm25_val / max_bm25) if max_bm25 > 0 else 0.0
        cit = (lc / max_log_cite) if max_log_cite > 0 else 0.0
        if p.publication_year is not None:
            rec = max(0.0, min(1.0, (p.publication_year - min_year) / year_span))
        else:
            rec = 0.0

        is_review = (
            (p.document_type or "").lower() == "review"
            or "review" in p.title.lower()
            or "survey" in p.title.lower()
        )
        rev = 1.0 if is_review else 0.0

        breakdown: dict[str, float] = {}
        total_w = 0.0
        weighted_sum = 0.0
        signal_map = {
            "semantic_relevance": sem,
            "citation_count": cit,
            "recency": rec,
            "review_article": rev,
        }
        for sig_name, sig_val in signal_map.items():
            if sig_name in active_signals:
                w = float(weights.get(sig_name, 0.25))
                breakdown[sig_name] = round(sig_val, 4)
                weighted_sum += w * sig_val
                total_w += w

        score = (weighted_sum / total_w) if total_w > 0 else sem

        # Optional small bonus from local citation graph in-degree (up to +0.15)
        if max_in_deg > 0 and in_degree.get(p.id, 0) > 0:
            graph_boost = 0.15 * (in_degree[p.id] / max_in_deg)
            breakdown["graph_indegree_bonus"] = round(graph_boost, 4)
            score = min(1.0, score + graph_boost)

        entitlement = evaluate_entitlement(p, config.policy_profile)
        needs_entitlement_check = (not p.abstract) and (not entitlement.can_read_full_text)
        scored.append((p, round(score, 4), breakdown, needs_entitlement_check))

    scored.sort(key=lambda item: (item[1], item[0].citation_count or 0), reverse=True)

    must_read_limit = config.ranking.must_read_count
    skim_limit = config.ranking.skim_count
    if top_override is not None:
        must_read_limit = max(1, min(must_read_limit, top_override))
        skim_limit = max(0, top_override - must_read_limit)

    decisions: list[PaperDecision] = []
    must_read_assigned = 0
    skim_assigned = 0

    for p, score, breakdown, needs_entitlement_check in scored:
        tier: TierType
        if needs_entitlement_check:
            tier = "check_entitlement"
            reason = (
                "Abstract unavailable in OpenAlex and paper is non-OA; verify institutional "
                f"full-text entitlement or secondary source (score={score:.3f})."
            )
        elif must_read_assigned < must_read_limit:
            tier = "must_read"
            must_read_assigned += 1
            highlights = [f"{k}={v:.2f}" for k, v in breakdown.items() if v >= 0.5]
            reason = (
                f"Top-{must_read_limit} priority (score={score:.3f})"
                + (f"; strong {', '.join(highlights)}" if highlights else "")
                + "."
            )
        elif skim_assigned < skim_limit:
            tier = "skim"
            skim_assigned += 1
            reason = f"Secondary abstract skim candidate (score={score:.3f})."
        else:
            tier = "skip"
            reason = (
                f"Deferred below top-{must_read_limit + skim_limit} queue cutoff "
                f"(score={score:.3f})."
            )

        dec = PaperDecision(
            paper_id=p.id,
            tier=tier,
            read_status="unread",
            relevance_score=score,
            score_breakdown=breakdown,
            decision_reason=reason,
            decided_by="rule",
        )
        decisions.append(dec)
        if not dry_run:
            repo.upsert_decision(dec, preserve_human=True)

    # Re-read decisions from DB so human overrides are respected in the rendered queue
    final_decisions = repo.list_decisions() if not dry_run else decisions
    tier_counts: dict[str, int] = {}
    for d in final_decisions:
        tier_counts[d.tier] = tier_counts.get(d.tier, 0) + 1

    out_path: Path | None = None
    if not dry_run:
        papers_by_id = {p.id: p for p in papers}
        out_path = export_reading_queue_md(
            config.project,
            config.question,
            papers_by_id,
            final_decisions,
            project_dir / "outputs" / "reading_queue.md",
        )

    return QueueOutcome(decisions=final_decisions, tier_counts=tier_counts, output_path=out_path)
