"""Compliant multi-source abstract & identifier enrichment pipeline (`get-paper enrich`).

Backfills missing abstracts and biomedical identifiers (`pmid`, `pmcid`) across local SQLite
papers using official, rate-limited APIs in deterministic priority order:
1. PubMed E-utilities batched `efetch` (existing PMIDs) & batched DOI→PMID lookup
2. bioRxiv / medRxiv official Content Detail API (`10.1101/`, `10.64898/`)
3. Crossref Works API (strips JATS XML tags)
4. Europe PMC Search API (short timeout)
5. Semantic Scholar Graph API (polite tail fallback, graceful on 429)
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

import httpx

from get_paper import __version__
from get_paper.config import LiteratureConfig
from get_paper.connectors.arxiv import (
    ARXIV_API_URL,
    extract_arxiv_id_from_paper,
    parse_arxiv_atom,
)
from get_paper.connectors.elsevier import NON_ELSEVIER_PREPRINT_PREFIXES
from get_paper.connectors.fulltext import EUROPE_PMC_BASE_URL
from get_paper.connectors.openalex import normalize_doi, normalize_pmcid
from get_paper.connectors.pubmed import PubMedConnector
from get_paper.db.repository import Repository
from get_paper.exporters.bibtex import export_bibtex
from get_paper.models import ApiUsageRecord, PaperRecord, RunRecord
from get_paper.scheduler.rate_limiter import QuotaExceededError, TokenBucketRateLimiter

BIORXIV_DOI_PREFIXES = ("10.1101/", "10.64898/")
NON_PUBMED_DOI_PREFIXES = NON_ELSEVIER_PREPRINT_PREFIXES + ("10.2139/",)


def _strip_markup(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = re.sub(r"<[^>]+>", " ", str(raw))
    cleaned = html.unescape(cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned if len(cleaned) >= 20 else None


@dataclass
class EnrichPaperItem:
    paper_id: str
    citekey: str | None
    doi: str | None
    abstract_filled: bool = False
    abstract_source: str | None = None
    ids_added: dict[str, str] = field(default_factory=dict)


@dataclass
class EnrichOutcome:
    run: RunRecord
    pmcids_normalized: int = 0
    missing_abstracts_before: int = 0
    missing_abstracts_after: int = 0
    abstracts_backfilled: int = 0
    pmids_added: int = 0
    pmcids_added: int = 0
    by_source: dict[str, int] = field(default_factory=dict)
    items: list[EnrichPaperItem] = field(default_factory=list)
    run_artifact_path: Path | None = None
    bibtex_path: Path | None = None


def _select_candidate_papers(
    repo: Repository,
    *,
    tier: str,
    limit: int,
) -> list[PaperRecord]:
    if tier == "all":
        return repo.list_papers(include_stubs=False)[:limit]

    decisions = repo.list_decisions(tier=tier)
    selected: list[PaperRecord] = []
    for dec in decisions:
        paper = repo.get_paper(dec.paper_id)
        if paper and not paper.is_stub:
            selected.append(paper)
        if len(selected) >= limit:
            break
    return selected


def run_enrich_pipeline(
    *,
    project_dir: Path,
    config: LiteratureConfig,
    repo: Repository,
    pubmed: PubMedConnector | None = None,
    http_client: httpx.Client | None = None,
    mailto: str | None = None,
    tier: str = "all",
    fill_ids: bool = False,
    include_s2: bool = True,
    limit: int = 500,
    dry_run: bool = False,
) -> EnrichOutcome:
    """Backfill missing abstracts and PMID/PMCID identifiers across SQLite papers."""
    run = repo.start_run(
        project_id=config.project,
        run_type="enrich",
        source="pubmed+biorxiv+crossref+europe_pmc" + ("+s2" if include_s2 else ""),
        query=f"tier={tier} fill_ids={fill_ids} limit={limit}",
        config_hash=config.config_hash(),
    )
    if pubmed is not None:
        pubmed.run_id = run.id
        pubmed.usage_callback = repo.record_api_usage

    outcome = EnrichOutcome(run=run)

    # 0. Upgrade legacy bare-digit PMCIDs (`11725441` -> `PMC11725441`)
    if not dry_run:
        outcome.pmcids_normalized = repo.normalize_stored_pmcids()

    candidates = _select_candidate_papers(repo, tier=tier, limit=limit)
    missing_abs_papers = [p for p in candidates if not (p.abstract and p.abstract.strip())]
    outcome.missing_abstracts_before = len(missing_abs_papers)

    if dry_run:
        missing_id_count = (
            sum(1 for p in candidates if p.get_identifier("doi") and not p.get_identifier("pmcid"))
            if fill_ids
            else 0
        )
        run.status = "succeeded"
        run.metrics = {
            "dry_run": True,
            "candidates_scanned": len(candidates),
            "missing_abstracts_before": outcome.missing_abstracts_before,
            "missing_pmcids_in_scope": missing_id_count,
        }
        repo.finish_run(run, None)
        outcome.missing_abstracts_after = outcome.missing_abstracts_before
        return outcome

    item_map: dict[str, EnrichPaperItem] = {}

    def _get_item(paper: PaperRecord) -> EnrichPaperItem:
        if paper.id not in item_map:
            item_map[paper.id] = EnrichPaperItem(
                paper_id=paper.id,
                citekey=paper.citekey,
                doi=paper.get_identifier("doi"),
            )
        return item_map[paper.id]

    def _apply_abstract(paper: PaperRecord, abstract: str | None, source_tag: str) -> bool:
        cleaned = _strip_markup(abstract)
        if not cleaned:
            return False
        if repo.update_paper_abstract_if_missing(paper.id, cleaned, source_tag):
            paper.abstract = cleaned
            paper.abstract_source = source_tag
            outcome.abstracts_backfilled += 1
            outcome.by_source[source_tag] = outcome.by_source.get(source_tag, 0) + 1
            it = _get_item(paper)
            it.abstract_filled = True
            it.abstract_source = source_tag
            return True
        return False

    def _apply_id(paper: PaperRecord, id_type: str, id_val: str | None, source_tag: str) -> bool:
        if not id_val:
            return False
        norm_val = normalize_pmcid(id_val) if id_type == "pmcid" else id_val.strip()
        if not norm_val:
            return False
        if paper.get_identifier(id_type) == norm_val:
            return False
        if repo.add_paper_identifier(paper.id, id_type, norm_val, source_tag):
            if id_type == "pmid":
                outcome.pmids_added += 1
            elif id_type == "pmcid":
                outcome.pmcids_added += 1
            _get_item(paper).ids_added[id_type] = norm_val
            return True
        return False

    def _record_usage(api_name: str) -> None:
        repo.record_api_usage(ApiUsageRecord(run_id=run.id, api_name=api_name, request_count=1))

    owns_client = http_client is None
    ua = f"get-paper/{__version__}" + (f" (mailto:{mailto})" if mailto else "")
    client = http_client or httpx.Client(
        headers={"User-Agent": ua, "Accept": "application/json"},
        timeout=httpx.Timeout(12.0, connect=5.0),
        follow_redirects=True,
    )

    try:
        # ------------------------------------------------------------------
        # Step 1: PubMed batch `efetch` for papers that already have a PMID
        # ------------------------------------------------------------------
        if pubmed is not None:
            pmid_targets: dict[str, list[PaperRecord]] = {}
            for p in candidates:
                pmid = p.get_identifier("pmid")
                if not pmid:
                    continue
                needs_abs = not (p.abstract and p.abstract.strip())
                needs_pmcid = fill_ids and not p.get_identifier("pmcid")
                if needs_abs or needs_pmcid:
                    pmid_targets.setdefault(pmid, []).append(p)

            if pmid_targets:
                recs, _, _ = pubmed.fetch_raw_by_pmids(list(pmid_targets.keys()))
                for rec in recs:
                    pmid_key = str(rec.get("pmid") or "")
                    for p in pmid_targets.get(pmid_key, []):
                        _apply_abstract(p, rec.get("abstract"), "pubmed_backfill")
                        _apply_id(p, "pmcid", rec.get("pmcid"), "pubmed")

            # ------------------------------------------------------------------
            # Step 2: PubMed batched DOI -> PMID -> efetch for DOI-only papers
            # ------------------------------------------------------------------
            doi_targets: dict[str, list[PaperRecord]] = {}
            for p in candidates:
                if p.get_identifier("pmid"):
                    continue
                doi = normalize_doi(p.get_identifier("doi"))
                if not doi or any(doi.startswith(pref) for pref in NON_PUBMED_DOI_PREFIXES):
                    continue
                needs_abs = not (p.abstract and p.abstract.strip())
                needs_ids = fill_ids and not p.get_identifier("pmcid")
                if needs_abs or needs_ids:
                    doi_targets.setdefault(doi, []).append(p)

            if doi_targets:
                by_doi, _, _ = pubmed.lookup_records_by_dois(list(doi_targets.keys()))
                for doi_key, rec in by_doi.items():
                    for p in doi_targets.get(doi_key, []):
                        _apply_abstract(p, rec.get("abstract"), "pubmed_backfill")
                        _apply_id(p, "pmid", rec.get("pmid"), "pubmed")
                        _apply_id(p, "pmcid", rec.get("pmcid"), "pubmed")

        # Refresh remaining missing-abstract list after PubMed
        still_missing = [p for p in candidates if not (p.abstract and p.abstract.strip())]

        # ------------------------------------------------------------------
        # Step 3: bioRxiv / medRxiv official API (`10.1101/`, `10.64898/`)
        # ------------------------------------------------------------------
        biorxiv_limiter = TokenBucketRateLimiter(3.0)
        for p in list(still_missing):
            doi = normalize_doi(p.get_identifier("doi"))
            if not doi or not any(doi.startswith(pref) for pref in BIORXIV_DOI_PREFIXES):
                continue
            for server in ("biorxiv", "medrxiv"):
                biorxiv_limiter.acquire()
                try:
                    resp = client.get(f"https://api.biorxiv.org/details/{server}/{doi}/na/json")
                    _record_usage("biorxiv_details")
                except httpx.HTTPError:
                    continue
                if resp.status_code != 200:
                    continue
                try:
                    coll = resp.json().get("collection") or []
                except ValueError:
                    continue
                if coll:
                    latest = coll[-1]
                    if _apply_abstract(p, latest.get("abstract"), f"{server}_api_backfill"):
                        break

        still_missing = [p for p in still_missing if not (p.abstract and p.abstract.strip())]

        # ------------------------------------------------------------------
        # Step 3b: arXiv Atom batch `id_list` backfill (`arxiv_id` / `10.48550/arXiv.*`)
        # ------------------------------------------------------------------
        arxiv_targets: dict[str, list[PaperRecord]] = {}
        for p in list(still_missing):
            aid = extract_arxiv_id_from_paper(p)
            if aid:
                arxiv_targets.setdefault(aid, []).append(p)
        if arxiv_targets:
            ax_ids = list(arxiv_targets.keys())
            ax_limiter = TokenBucketRateLimiter(0.34)
            for idx in range(0, len(ax_ids), 50):
                chunk = ax_ids[idx : idx + 50]
                ax_limiter.acquire()
                try:
                    resp = client.get(
                        ARXIV_API_URL,
                        params={
                            "id_list": ",".join(chunk),
                            "start": "0",
                            "max_results": str(len(chunk)),
                        },
                        timeout=15.0,
                    )
                    _record_usage("arxiv_enrich")
                except httpx.HTTPError:
                    continue
                if resp.status_code != 200:
                    continue
                parsed_ax, _ = parse_arxiv_atom(resp.text)
                for rec in parsed_ax:
                    aid_key = str(rec.get("arxiv_id") or "")
                    for p in arxiv_targets.get(aid_key, []):
                        _apply_abstract(p, rec.get("abstract"), "arxiv_api_backfill")
                        _apply_id(p, "arxiv_id", aid_key, "arxiv")

        still_missing = [p for p in still_missing if not (p.abstract and p.abstract.strip())]

        # ------------------------------------------------------------------
        # Step 4: Crossref Works API (free, fast, polite pool via mailto)
        # ------------------------------------------------------------------
        crossref_limiter = TokenBucketRateLimiter(5.0)
        for p in list(still_missing):
            doi = normalize_doi(p.get_identifier("doi"))
            if not doi:
                continue
            crossref_limiter.acquire()
            try:
                resp = client.get(f"https://api.crossref.org/works/{quote(doi, safe='/')}")
                _record_usage("crossref_works")
            except httpx.HTTPError:
                continue
            if resp.status_code != 200:
                continue
            try:
                msg = resp.json().get("message") or {}
            except ValueError:
                continue
            _apply_abstract(p, msg.get("abstract"), "crossref_backfill")

        still_missing = [p for p in still_missing if not (p.abstract and p.abstract.strip())]

        # ------------------------------------------------------------------
        # Step 5: Europe PMC Search API (short timeout, skips slow failures)
        # ------------------------------------------------------------------
        epmc_limiter = TokenBucketRateLimiter(3.0)
        epmc_consecutive_timeouts = 0
        for p in list(still_missing):
            if epmc_consecutive_timeouts >= 2:
                run.warnings.append(
                    "Europe PMC search timed out twice consecutively; skipped remaining Europe PMC fallback calls."
                )
                break
            doi = normalize_doi(p.get_identifier("doi"))
            pmid = p.get_identifier("pmid")
            if doi and not any(doi.startswith(pref) for pref in ("10.48550/", "10.2139/")):
                q = f'DOI:"{doi}"'
            elif pmid:
                q = f"EXT_ID:{pmid} AND SRC:MED"
            else:
                continue
            epmc_limiter.acquire()
            try:
                resp = client.get(
                    f"{EUROPE_PMC_BASE_URL}/search",
                    params={"query": q, "format": "json", "resultType": "core", "pageSize": 1},
                    timeout=8.0,
                )
                _record_usage("europe_pmc_enrich")
                epmc_consecutive_timeouts = 0
            except httpx.HTTPError:
                epmc_consecutive_timeouts += 1
                continue
            if resp.status_code != 200:
                continue
            try:
                res = resp.json().get("resultList", {}).get("result") or []
            except ValueError:
                continue
            if res:
                it = res[0]
                _apply_abstract(p, it.get("abstractText"), "europe_pmc_backfill")
                _apply_id(p, "pmcid", it.get("pmcid"), "europe_pmc")

        still_missing = [p for p in still_missing if not (p.abstract and p.abstract.strip())]

        # ------------------------------------------------------------------
        # Step 6: Semantic Scholar Graph API (polite tail fallback)
        # ------------------------------------------------------------------
        if include_s2 and still_missing:
            s2_limiter = TokenBucketRateLimiter(1.0)
            for p in list(still_missing):
                doi = normalize_doi(p.get_identifier("doi"))
                if not doi:
                    continue
                s2_limiter.acquire()
                try:
                    resp = client.get(
                        f"https://api.semanticscholar.org/graph/v1/paper/DOI:{quote(doi, safe='/')}",
                        params={"fields": "abstract"},
                        timeout=10.0,
                    )
                    _record_usage("semantic_scholar_enrich")
                except httpx.HTTPError:
                    continue
                if resp.status_code == 429:
                    run.warnings.append(
                        "Semantic Scholar returned HTTP 429; stopped S2 fallback gracefully."
                    )
                    break
                if resp.status_code != 200:
                    continue
                try:
                    payload = resp.json()
                except ValueError:
                    continue
                _apply_abstract(p, payload.get("abstract"), "semantic_scholar_backfill")

        run.status = "succeeded"
    except QuotaExceededError as exc:
        run.status = "partial"
        run.errors.append(str(exc))
    except Exception as exc:
        run.status = "failed"
        run.errors.append(f"Enrich pipeline failed: {exc}")
    finally:
        if owns_client:
            client.close()

    outcome.missing_abstracts_after = sum(
        1 for p in candidates if not (p.abstract and p.abstract.strip())
    )
    outcome.items = list(item_map.values())
    run.metrics = {
        "candidates_scanned": len(candidates),
        "pmcids_normalized": outcome.pmcids_normalized,
        "missing_abstracts_before": outcome.missing_abstracts_before,
        "missing_abstracts_after": outcome.missing_abstracts_after,
        "abstracts_backfilled": outcome.abstracts_backfilled,
        "pmids_added": outcome.pmids_added,
        "pmcids_added": outcome.pmcids_added,
        "by_source": outcome.by_source,
    }

    outcome.run_artifact_path = repo.finish_run(run, project_dir)
    if outcome.abstracts_backfilled > 0 or outcome.pmids_added > 0 or outcome.pmcids_added > 0:
        all_papers = repo.list_papers(include_stubs=False)
        outcome.bibtex_path = export_bibtex(all_papers, project_dir / "bibtex" / "references.bib")

    return outcome
