"""Five-tier cross-source identity resolution and deduplication (docs/03 Section 2)."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from get_paper.db.repository import Repository
from get_paper.models import DedupCandidate, PaperRecord

P2_ID_PRIORITY = (
    "scopus_id",
    "eid",
    "pmid",
    "pubmed_id",
    "arxiv_id",
    "pii",
    "openalex_id",
    "pmcid",
    "s2_id",
)


def normalize_title(title: str) -> str:
    folded = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-z0-9\s]+", " ", folded.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def first_author_surname(paper: PaperRecord) -> str:
    if not paper.authors:
        return ""
    ordered = sorted(paper.authors, key=lambda a: a.author_order)
    parts = ordered[0].display_name.strip().split()
    if not parts:
        return ""
    folded = unicodedata.normalize("NFKD", parts[-1]).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", folded.lower())


def author_surname_set(paper: PaperRecord) -> set[str]:
    surnames: set[str] = set()
    for author in paper.authors:
        parts = author.display_name.strip().split()
        if parts:
            folded = (
                unicodedata.normalize("NFKD", parts[-1]).encode("ascii", "ignore").decode("ascii")
            )
            cleaned = re.sub(r"[^a-z0-9]+", "", folded.lower())
            if cleaned:
                surnames.add(cleaned)
    return surnames


def make_title_author_year_fingerprint(paper: PaperRecord) -> str:
    norm_t = normalize_title(paper.title)
    surname = first_author_surname(paper)
    year = str(paper.publication_year or "")
    raw = f"{norm_t}|{surname}|{year}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def resolve_paper_identity(paper: PaperRecord) -> str:
    """Compute canonical identity string for a single PaperRecord (P1 -> P2 -> P3)."""
    doi = paper.get_identifier("doi")
    if doi:
        return f"doi:{doi}"

    for key in P2_ID_PRIORITY:
        val = paper.get_identifier(key)
        if val:
            return f"{key}:{val}"

    return f"fingerprint:{make_title_author_year_fingerprint(paper)}"


@dataclass
class _IndexedPaper:
    paper_id: str
    norm_title: str
    year: int | None
    surname: str
    author_surnames: set[str]
    fingerprint: str


@dataclass
class IngestResult:
    paper_id: str
    action: str  # inserted | updated | unchanged
    match_level: str  # new | P1_doi | P2_<type> | P3_fingerprint
    field_changes: dict[str, Any] = field(default_factory=dict)
    flagged_candidates: list[DedupCandidate] = field(default_factory=list)


class Deduplicator:
    """Rule-first five-tier deduplicator backed by SQLite + in-memory candidate index."""

    def __init__(
        self,
        repo: Repository,
        *,
        title_high_threshold: float = 0.88,
        title_medium_threshold: float = 0.80,
        author_jaccard_threshold: float = 0.50,
    ) -> None:
        self.repo = repo
        self.title_high_threshold = title_high_threshold
        self.title_medium_threshold = title_medium_threshold
        self.author_jaccard_threshold = author_jaccard_threshold
        self._by_fingerprint: dict[str, str] = {}
        self._indexed: dict[str, _IndexedPaper] = {}
        self._load_existing_index()

    def _index_paper(self, paper: PaperRecord) -> None:
        norm_t = normalize_title(paper.title)
        surname = first_author_surname(paper)
        fp = make_title_author_year_fingerprint(paper)
        entry = _IndexedPaper(
            paper_id=paper.id,
            norm_title=norm_t,
            year=paper.publication_year,
            surname=surname,
            author_surnames=author_surname_set(paper),
            fingerprint=fp,
        )
        self._indexed[paper.id] = entry
        if norm_t and surname and paper.publication_year is not None:
            self._by_fingerprint.setdefault(fp, paper.id)

    def _load_existing_index(self) -> None:
        for existing in self.repo.list_papers(include_stubs=True):
            self._index_paper(existing)

    def _find_fuzzy_matches(self, paper: PaperRecord) -> list[tuple[str, float, dict[str, Any]]]:
        norm_t = normalize_title(paper.title)
        if len(norm_t) < 12:
            return []
        surnames = author_surname_set(paper)
        matches: list[tuple[str, float, dict[str, Any]]] = []

        for existing in self._indexed.values():
            if existing.paper_id == paper.id or not existing.norm_title:
                continue
            # Fast year filter: allow ±1 year drift (Online First vs issue year) or missing year
            if (
                paper.publication_year is not None
                and existing.year is not None
                and abs(paper.publication_year - existing.year) > 1
            ):
                continue
            # Fast length-ratio filter before SequenceMatcher
            max_len = max(len(norm_t), len(existing.norm_title))
            if abs(len(norm_t) - len(existing.norm_title)) / max_len > 0.35:
                continue

            title_sim = SequenceMatcher(None, norm_t, existing.norm_title).ratio()
            if title_sim < self.title_medium_threshold:
                continue

            if surnames and existing.author_surnames:
                union = surnames | existing.author_surnames
                author_jaccard = len(surnames & existing.author_surnames) / len(union)
            else:
                author_jaccard = 0.0

            if title_sim >= self.title_high_threshold or (
                title_sim >= self.title_medium_threshold
                and author_jaccard >= self.author_jaccard_threshold
            ):
                combined = round(0.75 * title_sim + 0.25 * author_jaccard, 4)
                matches.append(
                    (
                        existing.paper_id,
                        combined,
                        {
                            "title_similarity": round(title_sim, 4),
                            "author_jaccard": round(author_jaccard, 4),
                            "year_a": existing.year,
                            "year_b": paper.publication_year,
                        },
                    )
                )
        return matches

    def ingest(self, paper: PaperRecord) -> IngestResult:
        """Resolve paper identity via P1 -> P2 -> P3, upsert, and queue P4/P5 fuzzy matches."""
        matched_id: str | None = None
        match_level = "new"

        # P1: Standard normalized DOI
        doi = paper.get_identifier("doi")
        if doi:
            matched_id = self.repo.find_paper_id_by_identifier("doi", doi)
            if matched_id:
                match_level = "P1_doi"

        # P2: Source database stable IDs
        if matched_id is None:
            for id_type in P2_ID_PRIORITY:
                val = paper.get_identifier(id_type)
                if val:
                    matched_id = self.repo.find_paper_id_by_identifier(id_type, val)
                    if matched_id:
                        match_level = f"P2_{id_type}"
                        break

        # P3: Exact normalized title + first author surname + exact year
        if matched_id is None:
            fp = make_title_author_year_fingerprint(paper)
            if (
                normalize_title(paper.title)
                and first_author_surname(paper)
                and paper.publication_year
            ):
                cand_id = self._by_fingerprint.get(fp)
                if cand_id:
                    matched_id = cand_id
                    match_level = "P3_fingerprint"

        target_id = matched_id or resolve_paper_identity(paper)
        paper_to_store = paper.model_copy(update={"id": target_id})

        # P4/P5: Check fuzzy near-duplicates ONLY when inserting a brand-new record
        fuzzy_hits: list[tuple[str, float, dict[str, Any]]] = []
        if matched_id is None:
            fuzzy_hits = self._find_fuzzy_matches(paper_to_store)

        paper_id, action, field_changes = self.repo.upsert_paper(paper_to_store)
        self._index_paper(paper_to_store)

        flagged: list[DedupCandidate] = []
        for other_id, score, reason in fuzzy_hits:
            cand = self.repo.add_dedup_candidate(
                paper_id_a=other_id,
                paper_id_b=paper_id,
                match_level="P4_fuzzy_title_author",
                similarity_score=score,
                reason=reason,
            )
            flagged.append(cand)

        return IngestResult(
            paper_id=paper_id,
            action=action,
            match_level=match_level,
            field_changes=field_changes,
            flagged_candidates=flagged,
        )
