"""Transactional SQLite repository for Literature as Code state and audit logs."""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
import uuid
from pathlib import Path
from typing import Any

from get_paper.db.migrations import apply_migrations
from get_paper.models import (
    AffiliationRecord,
    ApiUsageRecord,
    AuthorRecord,
    CitationEdgeRecord,
    DedupCandidate,
    ExtractionRecord,
    FullTextRecord,
    Identifier,
    PaperDecision,
    PaperRecord,
    RunRecord,
    utc_now_iso,
)

CITEKEY_STOPWORDS = {
    "a",
    "an",
    "the",
    "of",
    "for",
    "on",
    "in",
    "to",
    "with",
    "using",
    "via",
    "and",
    "or",
    "from",
    "by",
    "towards",
    "toward",
    "study",
    "analysis",
    "survey",
}


def _ascii_slug(text: str) -> str:
    normalized = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "", normalized.lower())


def generate_base_citekey(paper: PaperRecord) -> str:
    surname = "anon"
    if paper.authors:
        ordered = sorted(paper.authors, key=lambda a: a.author_order)
        parts = ordered[0].display_name.strip().split()
        if parts:
            cand = _ascii_slug(parts[-1])
            if cand:
                surname = cand[:18]

    year = str(paper.publication_year) if paper.publication_year else "nd"

    keyword = "paper"
    for token in re.findall(r"[A-Za-z0-9]+", paper.title):
        slug = _ascii_slug(token)
        if len(slug) >= 3 and slug not in CITEKEY_STOPWORDS:
            keyword = slug[:14]
            break

    return f"{surname}{year}{keyword}"


class Repository:
    """Single-source-of-truth SQLite wrapper for a research project."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None

    @classmethod
    def for_project(cls, project_dir: Path) -> Repository:
        return cls(project_dir / "data" / "papers.sqlite")

    def connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA journal_mode = WAL;")
            self._conn = conn
        return self._conn

    def initialize(self) -> None:
        conn = self.connect()
        apply_migrations(conn)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> Repository:
        self.initialize()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Papers, identifiers, authors & affiliations
    # ------------------------------------------------------------------

    def find_paper_id_by_identifier(self, id_type: str, id_value: str) -> str | None:
        conn = self.connect()
        row = conn.execute(
            "SELECT paper_id FROM paper_identifiers WHERE id_type = ? AND id_value = ?",
            (id_type, id_value),
        ).fetchone()
        return row["paper_id"] if row else None

    def resolve_paper_ref(self, ref: str) -> PaperRecord | None:
        """Resolve a paper by internal ID, citekey, DOI, or OpenAlex ID."""
        cleaned = ref.strip()
        paper = self.get_paper(cleaned)
        if paper:
            return paper

        conn = self.connect()
        row = conn.execute("SELECT id FROM papers WHERE citekey = ?", (cleaned,)).fetchone()
        if row:
            return self.get_paper(row["id"])

        doi_norm = re.sub(r"^https?://(dx\.)?doi\.org/", "", cleaned, flags=re.IGNORECASE).lower()
        pmid_norm = re.sub(r"^pmid:\s*", "", cleaned, flags=re.IGNORECASE).strip()
        arxiv_norm = re.sub(
            r"^(?:https?://(?:export\.|browse\.)?arxiv\.org/(?:abs|pdf|html)/|arxiv:\s*|10\.48550/arxiv\.)",
            "",
            cleaned,
            flags=re.IGNORECASE,
        ).strip()
        arxiv_norm = re.sub(r"(?:v\d+)?(?:\.pdf)?$", "", arxiv_norm, flags=re.IGNORECASE).strip("/")
        pmcid_match = re.fullmatch(
            r"(?:https?://(?:www\.|pmc\.)?ncbi\.nlm\.nih\.gov/(?:pmc/)?articles/)?(?:pmc)?(\d+)/?",
            cleaned,
            flags=re.IGNORECASE,
        )
        pmcid_norm = f"PMC{pmcid_match.group(1)}" if pmcid_match else ""
        for id_type, val in (
            ("doi", doi_norm),
            ("openalex_id", cleaned.removeprefix("https://openalex.org/")),
            ("pmid", pmid_norm),
            ("arxiv_id", arxiv_norm),
            ("pmcid", pmcid_norm),
        ):
            if not val:
                continue
            pid = self.find_paper_id_by_identifier(id_type, val)
            if pid:
                return self.get_paper(pid)
        return None

    def _allocate_citekey(self, paper: PaperRecord, existing_paper_id: str | None = None) -> str:
        conn = self.connect()
        if existing_paper_id:
            row = conn.execute(
                "SELECT citekey FROM papers WHERE id = ?", (existing_paper_id,)
            ).fetchone()
            if row and row["citekey"]:
                return row["citekey"]

        base = paper.citekey or generate_base_citekey(paper)
        candidate = base
        suffix_idx = 0
        while True:
            row = conn.execute("SELECT id FROM papers WHERE citekey = ?", (candidate,)).fetchone()
            if row is None or (existing_paper_id and row["id"] == existing_paper_id):
                return candidate
            suffix = chr(ord("a") + (suffix_idx % 26))
            extra = "" if suffix_idx < 26 else str(suffix_idx // 26)
            candidate = f"{base}{suffix}{extra}"
            suffix_idx += 1

    def upsert_paper(self, paper: PaperRecord) -> tuple[str, str, dict[str, Any]]:
        """Insert or update a paper atomically.

        Returns `(paper_id, action, field_changes)` where action is `'inserted' | 'updated' | 'unchanged'`.
        """
        conn = self.connect()
        now = utc_now_iso()
        existing = conn.execute("SELECT * FROM papers WHERE id = ?", (paper.id,)).fetchone()
        changes: dict[str, Any] = {}

        if existing is None:
            citekey = self._allocate_citekey(paper)
            conn.execute(
                """
                INSERT INTO papers (
                  id, citekey, title, abstract, abstract_source, publication_year,
                  source_title, document_type, citation_count, is_oa, oa_status, oa_url,
                  license, is_stub, raw_source, referenced_ids_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    paper.id,
                    citekey,
                    paper.title,
                    paper.abstract,
                    paper.abstract_source,
                    paper.publication_year,
                    paper.source_title,
                    paper.document_type,
                    paper.citation_count,
                    int(paper.is_oa),
                    paper.oa_status,
                    paper.oa_url,
                    paper.license,
                    int(paper.is_stub),
                    paper.raw_source,
                    json.dumps(paper.referenced_openalex_ids),
                    paper.created_at or now,
                    now,
                ),
            )
            action = "inserted"
        else:
            # Merge incoming metadata without overwriting richer existing fields with blanks
            merged_title = paper.title if (paper.title and not paper.is_stub) else existing["title"]
            merged_abstract = paper.abstract or existing["abstract"]
            merged_abstract_source = (
                paper.abstract_source if paper.abstract else existing["abstract_source"]
            )
            merged_year = paper.publication_year or existing["publication_year"]
            merged_source_title = paper.source_title or existing["source_title"]
            merged_doc_type = paper.document_type or existing["document_type"]
            merged_citations = (
                max(paper.citation_count, existing["citation_count"])
                if paper.citation_count is not None and existing["citation_count"] is not None
                else (
                    paper.citation_count
                    if paper.citation_count is not None
                    else existing["citation_count"]
                )
            )
            merged_is_oa = int(bool(paper.is_oa) or bool(existing["is_oa"]))
            merged_oa_status = paper.oa_status or existing["oa_status"]
            merged_oa_url = paper.oa_url or existing["oa_url"]
            merged_license = paper.license or existing["license"]
            merged_is_stub = int(bool(paper.is_stub) and bool(existing["is_stub"]))

            existing_refs = json.loads(existing["referenced_ids_json"] or "[]")
            merged_refs = sorted(set(existing_refs) | set(paper.referenced_openalex_ids))

            new_values = {
                "title": merged_title,
                "abstract": merged_abstract,
                "abstract_source": merged_abstract_source,
                "publication_year": merged_year,
                "source_title": merged_source_title,
                "document_type": merged_doc_type,
                "citation_count": merged_citations,
                "is_oa": merged_is_oa,
                "oa_status": merged_oa_status,
                "oa_url": merged_oa_url,
                "license": merged_license,
                "is_stub": merged_is_stub,
                "referenced_ids_json": json.dumps(merged_refs),
            }
            for col, val in new_values.items():
                if existing[col] != val:
                    changes[col] = {"old": existing[col], "new": val}

            if changes:
                conn.execute(
                    """
                    UPDATE papers
                    SET title = ?, abstract = ?, abstract_source = ?, publication_year = ?,
                        source_title = ?, document_type = ?, citation_count = ?,
                        is_oa = ?, oa_status = ?, oa_url = ?, license = ?,
                        is_stub = ?, referenced_ids_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        merged_title,
                        merged_abstract,
                        merged_abstract_source,
                        merged_year,
                        merged_source_title,
                        merged_doc_type,
                        merged_citations,
                        merged_is_oa,
                        merged_oa_status,
                        merged_oa_url,
                        merged_license,
                        merged_is_stub,
                        new_values["referenced_ids_json"],
                        now,
                        paper.id,
                    ),
                )
                action = "updated"
            else:
                action = "unchanged"

        # Upsert identifiers
        for ident in paper.identifiers:
            conn.execute(
                """
                INSERT OR IGNORE INTO paper_identifiers (paper_id, id_type, id_value, source)
                VALUES (?, ?, ?, ?)
                """,
                (paper.id, ident.id_type, ident.id_value, ident.source),
            )

        # Upsert authors & affiliations
        for author in paper.authors:
            aff_id: str | None = None
            if author.affiliation is not None:
                aff = author.affiliation
                aff_id = aff.id
                conn.execute(
                    """
                    INSERT INTO affiliations (
                      id, display_name, country, ror, openalex_affiliation_id, scopus_affiliation_id
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                      display_name = COALESCE(NULLIF(excluded.display_name, ''), affiliations.display_name),
                      country = COALESCE(excluded.country, affiliations.country),
                      ror = COALESCE(excluded.ror, affiliations.ror),
                      openalex_affiliation_id = COALESCE(excluded.openalex_affiliation_id, affiliations.openalex_affiliation_id),
                      scopus_affiliation_id = COALESCE(excluded.scopus_affiliation_id, affiliations.scopus_affiliation_id)
                    """,
                    (
                        aff.id,
                        aff.display_name,
                        aff.country,
                        aff.ror,
                        aff.openalex_affiliation_id,
                        aff.scopus_affiliation_id,
                    ),
                )

            conn.execute(
                """
                INSERT INTO authors (
                  id, display_name, orcid, openalex_author_id, scopus_author_id
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  display_name = COALESCE(NULLIF(excluded.display_name, ''), authors.display_name),
                  orcid = COALESCE(excluded.orcid, authors.orcid),
                  openalex_author_id = COALESCE(excluded.openalex_author_id, authors.openalex_author_id),
                  scopus_author_id = COALESCE(excluded.scopus_author_id, authors.scopus_author_id)
                """,
                (
                    author.id,
                    author.display_name,
                    author.orcid,
                    author.openalex_author_id,
                    author.scopus_author_id,
                ),
            )

            conn.execute(
                """
                INSERT INTO paper_authors (paper_id, author_id, affiliation_id, author_order)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(paper_id, author_id) DO UPDATE SET
                  affiliation_id = COALESCE(excluded.affiliation_id, paper_authors.affiliation_id),
                  author_order = excluded.author_order
                """,
                (paper.id, author.id, aff_id, author.author_order),
            )

        conn.commit()
        return paper.id, action, changes

    def _row_to_paper(self, row: sqlite3.Row) -> PaperRecord:
        conn = self.connect()
        pid = row["id"]

        ident_rows = conn.execute(
            "SELECT id_type, id_value, source FROM paper_identifiers WHERE paper_id = ?",
            (pid,),
        ).fetchall()
        identifiers = [
            Identifier(id_type=r["id_type"], id_value=r["id_value"], source=r["source"])
            for r in ident_rows
        ]

        author_rows = conn.execute(
            """
            SELECT a.id, a.display_name, a.orcid, a.openalex_author_id, a.scopus_author_id,
                   pa.author_order,
                   af.id AS aff_id, af.display_name AS aff_name, af.country AS aff_country,
                   af.ror AS aff_ror, af.openalex_affiliation_id AS aff_oa_id,
                   af.scopus_affiliation_id AS aff_sc_id
            FROM paper_authors pa
            JOIN authors a ON a.id = pa.author_id
            LEFT JOIN affiliations af ON af.id = pa.affiliation_id
            WHERE pa.paper_id = ?
            ORDER BY pa.author_order ASC
            """,
            (pid,),
        ).fetchall()
        authors: list[AuthorRecord] = []
        for r in author_rows:
            aff = None
            if r["aff_id"]:
                aff = AffiliationRecord(
                    id=r["aff_id"],
                    display_name=r["aff_name"],
                    country=r["aff_country"],
                    ror=r["aff_ror"],
                    openalex_affiliation_id=r["aff_oa_id"],
                    scopus_affiliation_id=r["aff_sc_id"],
                )
            authors.append(
                AuthorRecord(
                    id=r["id"],
                    display_name=r["display_name"],
                    orcid=r["orcid"],
                    openalex_author_id=r["openalex_author_id"],
                    scopus_author_id=r["scopus_author_id"],
                    affiliation=aff,
                    author_order=r["author_order"],
                )
            )

        return PaperRecord(
            id=pid,
            citekey=row["citekey"],
            title=row["title"],
            abstract=row["abstract"],
            abstract_source=row["abstract_source"],
            publication_year=row["publication_year"],
            source_title=row["source_title"],
            document_type=row["document_type"],
            citation_count=row["citation_count"],
            is_oa=bool(row["is_oa"]),
            oa_status=row["oa_status"],
            oa_url=row["oa_url"],
            license=row["license"],
            is_stub=bool(row["is_stub"]),
            raw_source=row["raw_source"],
            identifiers=identifiers,
            authors=authors,
            referenced_openalex_ids=json.loads(row["referenced_ids_json"] or "[]"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get_paper(self, paper_id: str) -> PaperRecord | None:
        conn = self.connect()
        row = conn.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
        if row is None:
            return None
        return self._row_to_paper(row)

    def list_papers(self, include_stubs: bool = False) -> list[PaperRecord]:
        conn = self.connect()
        query = "SELECT * FROM papers"
        if not include_stubs:
            query += " WHERE is_stub = 0"
        query += " ORDER BY COALESCE(publication_year, 0) DESC, COALESCE(citation_count, 0) DESC"
        rows = conn.execute(query).fetchall()
        return [self._row_to_paper(r) for r in rows]

    def count_papers(self, include_stubs: bool = False) -> int:
        conn = self.connect()
        if include_stubs:
            return conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
        return conn.execute("SELECT COUNT(*) FROM papers WHERE is_stub = 0").fetchone()[0]

    def merge_papers(self, keep_id: str, drop_id: str) -> bool:
        """Merge duplicate `drop_id` into `keep_id`, preserving all external identifiers & links."""
        if keep_id == drop_id:
            return False
        keep = self.get_paper(keep_id)
        drop = self.get_paper(drop_id)
        if keep is None or drop is None:
            return False

        conn = self.connect()
        now = utc_now_iso()

        # Enrich keep metadata from drop where missing
        merged_abstract = keep.abstract or drop.abstract
        merged_abstract_source = keep.abstract_source if keep.abstract else drop.abstract_source
        merged_year = keep.publication_year or drop.publication_year
        merged_source = keep.source_title or drop.source_title
        merged_type = keep.document_type or drop.document_type
        merged_cit = (
            max(keep.citation_count, drop.citation_count)
            if keep.citation_count is not None and drop.citation_count is not None
            else (keep.citation_count if keep.citation_count is not None else drop.citation_count)
        )
        merged_refs = sorted(set(keep.referenced_openalex_ids) | set(drop.referenced_openalex_ids))

        conn.execute(
            """
            UPDATE papers
            SET abstract = ?, abstract_source = ?, publication_year = ?,
                source_title = ?, document_type = ?, citation_count = ?,
                is_oa = ?, oa_status = COALESCE(oa_status, ?),
                oa_url = COALESCE(oa_url, ?), license = COALESCE(license, ?),
                referenced_ids_json = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                merged_abstract,
                merged_abstract_source,
                merged_year,
                merged_source,
                merged_type,
                merged_cit,
                int(keep.is_oa or drop.is_oa),
                drop.oa_status,
                drop.oa_url,
                drop.license,
                json.dumps(merged_refs),
                now,
                keep_id,
            ),
        )

        # Re-point identifiers
        conn.execute(
            "UPDATE OR IGNORE paper_identifiers SET paper_id = ? WHERE paper_id = ?",
            (keep_id, drop_id),
        )
        conn.execute("DELETE FROM paper_identifiers WHERE paper_id = ?", (drop_id,))

        # Re-point authors
        conn.execute(
            """
            INSERT OR IGNORE INTO paper_authors (paper_id, author_id, affiliation_id, author_order)
            SELECT ?, author_id, affiliation_id, author_order FROM paper_authors WHERE paper_id = ?
            """,
            (keep_id, drop_id),
        )
        conn.execute("DELETE FROM paper_authors WHERE paper_id = ?", (drop_id,))

        # Re-point citation edges (skip self-loops)
        conn.execute(
            """
            INSERT OR IGNORE INTO citation_edges (citing_paper_id, cited_paper_id, source, observed_at)
            SELECT ?, cited_paper_id, source, observed_at
            FROM citation_edges WHERE citing_paper_id = ? AND cited_paper_id != ?
            """,
            (keep_id, drop_id, keep_id),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO citation_edges (citing_paper_id, cited_paper_id, source, observed_at)
            SELECT citing_paper_id, ?, source, observed_at
            FROM citation_edges WHERE cited_paper_id = ? AND citing_paper_id != ?
            """,
            (keep_id, drop_id, keep_id),
        )
        conn.execute(
            "DELETE FROM citation_edges WHERE citing_paper_id = ? OR cited_paper_id = ?",
            (drop_id, drop_id),
        )

        # Re-point extractions
        conn.execute("UPDATE extractions SET paper_id = ? WHERE paper_id = ?", (keep_id, drop_id))

        # Preserve fetched full-text record if keep lacked one
        keep_ft = conn.execute(
            "SELECT status FROM paper_fulltexts WHERE paper_id = ?", (keep_id,)
        ).fetchone()
        drop_ft = conn.execute(
            "SELECT * FROM paper_fulltexts WHERE paper_id = ?", (drop_id,)
        ).fetchone()
        if drop_ft is not None and (keep_ft is None or keep_ft["status"] != "fetched"):
            conn.execute("DELETE FROM paper_fulltexts WHERE paper_id = ?", (keep_id,))
            conn.execute(
                """
                INSERT INTO paper_fulltexts (
                  paper_id, status, source, access_type, content_format,
                  local_path, sha256, char_count, entitlement_note, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    keep_id,
                    drop_ft["status"],
                    drop_ft["source"],
                    drop_ft["access_type"],
                    drop_ft["content_format"],
                    drop_ft["local_path"],
                    drop_ft["sha256"],
                    drop_ft["char_count"],
                    drop_ft["entitlement_note"],
                    drop_ft["fetched_at"],
                ),
            )
        conn.execute("DELETE FROM paper_fulltexts WHERE paper_id = ?", (drop_id,))

        # Preserve human decision if drop had one and keep didn't
        keep_dec = conn.execute(
            "SELECT decided_by FROM paper_decisions WHERE paper_id = ?", (keep_id,)
        ).fetchone()
        drop_dec = conn.execute(
            "SELECT * FROM paper_decisions WHERE paper_id = ?", (drop_id,)
        ).fetchone()
        if drop_dec is not None and (
            keep_dec is None
            or (keep_dec["decided_by"] != "human" and drop_dec["decided_by"] == "human")
        ):
            conn.execute("DELETE FROM paper_decisions WHERE paper_id = ?", (keep_id,))
            conn.execute(
                """
                INSERT INTO paper_decisions (
                  paper_id, tier, read_status, relevance_score, score_breakdown_json,
                  decision_reason, decided_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    keep_id,
                    drop_dec["tier"],
                    drop_dec["read_status"],
                    drop_dec["relevance_score"],
                    drop_dec["score_breakdown_json"],
                    drop_dec["decision_reason"],
                    drop_dec["decided_by"],
                    now,
                ),
            )
        conn.execute("DELETE FROM paper_decisions WHERE paper_id = ?", (drop_id,))

        # Mark any matching dedup candidates merged before deleting drop paper
        conn.execute(
            """
            UPDATE dedup_candidates
            SET status = 'merged', resolved_at = ?
            WHERE (paper_id_a = ? AND paper_id_b = ?) OR (paper_id_a = ? AND paper_id_b = ?)
            """,
            (now, keep_id, drop_id, drop_id, keep_id),
        )
        conn.execute("DELETE FROM papers WHERE id = ?", (drop_id,))
        conn.commit()
        return True

    # ------------------------------------------------------------------
    # Citation edges
    # ------------------------------------------------------------------

    def upsert_citation_edge(self, edge: CitationEdgeRecord) -> bool:
        if edge.citing_paper_id == edge.cited_paper_id:
            return False
        conn = self.connect()
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO citation_edges (citing_paper_id, cited_paper_id, source, observed_at)
            VALUES (?, ?, ?, ?)
            """,
            (edge.citing_paper_id, edge.cited_paper_id, edge.source, edge.observed_at),
        )
        conn.commit()
        return cur.rowcount > 0

    def list_citation_edges(self) -> list[CitationEdgeRecord]:
        conn = self.connect()
        rows = conn.execute("SELECT * FROM citation_edges").fetchall()
        return [
            CitationEdgeRecord(
                citing_paper_id=r["citing_paper_id"],
                cited_paper_id=r["cited_paper_id"],
                source=r["source"],
                observed_at=r["observed_at"],
            )
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Runs & API usage
    # ------------------------------------------------------------------

    def start_run(
        self,
        project_id: str,
        run_type: str,
        source: str,
        query: str,
        config_hash: str = "",
    ) -> RunRecord:
        run = RunRecord(
            id=f"run_{uuid.uuid4().hex[:12]}",
            project_id=project_id,
            run_type=run_type,
            source=source,
            query=query,
            config_hash=config_hash,
            started_at=utc_now_iso(),
            status="running",
        )
        conn = self.connect()
        conn.execute(
            """
            INSERT INTO sync_runs (
              id, project_id, run_type, source, query, config_hash,
              started_at, finished_at, status, metrics_json, warnings_json, errors_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run.id,
                run.project_id,
                run.run_type,
                run.source,
                run.query,
                run.config_hash,
                run.started_at,
                run.finished_at,
                run.status,
                json.dumps(run.metrics),
                json.dumps(run.warnings),
                json.dumps(run.errors),
            ),
        )
        conn.commit()
        return run

    def finish_run(self, run: RunRecord, project_dir: Path | None = None) -> Path | None:
        run.finished_at = utc_now_iso()
        conn = self.connect()
        conn.execute(
            """
            UPDATE sync_runs
            SET finished_at = ?, status = ?, metrics_json = ?, warnings_json = ?, errors_json = ?
            WHERE id = ?
            """,
            (
                run.finished_at,
                run.status,
                json.dumps(run.metrics),
                json.dumps(run.warnings),
                json.dumps(run.errors),
                run.id,
            ),
        )
        conn.commit()

        if project_dir is None:
            return None

        runs_dir = project_dir / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        date_prefix = run.started_at[:10]
        short_id = run.id.removeprefix("run_")[:8]
        out_path = runs_dir / f"{date_prefix}-{run.run_type}-{short_id}.json"

        usage_rows = conn.execute(
            "SELECT api_name, request_count, quota_limit, quota_remaining, quota_reset_epoch, recorded_at "
            "FROM api_usage WHERE run_id = ?",
            (run.id,),
        ).fetchall()
        payload = run.model_dump(mode="json")
        payload["api_usage"] = [dict(r) for r in usage_rows]
        out_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        return out_path

    def record_api_usage(self, usage: ApiUsageRecord) -> None:
        conn = self.connect()
        conn.execute(
            """
            INSERT INTO api_usage (
              run_id, api_name, request_count, quota_limit, quota_remaining,
              quota_reset_epoch, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                usage.run_id,
                usage.api_name,
                usage.request_count,
                usage.quota_limit,
                usage.quota_remaining,
                usage.quota_reset_epoch,
                usage.recorded_at,
            ),
        )
        conn.commit()

    def list_runs(self, limit: int = 20, run_type: str | None = None) -> list[RunRecord]:
        conn = self.connect()
        if run_type:
            rows = conn.execute(
                "SELECT * FROM sync_runs WHERE run_type = ? ORDER BY started_at DESC LIMIT ?",
                (run_type, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM sync_runs ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            RunRecord(
                id=r["id"],
                project_id=r["project_id"],
                run_type=r["run_type"],
                source=r["source"],
                query=r["query"],
                config_hash=r["config_hash"],
                started_at=r["started_at"],
                finished_at=r["finished_at"],
                status=r["status"],
                metrics=json.loads(r["metrics_json"] or "{}"),
                warnings=json.loads(r["warnings_json"] or "[]"),
                errors=json.loads(r["errors_json"] or "[]"),
            )
            for r in rows
        ]

    def api_usage_summary(self) -> list[dict[str, Any]]:
        conn = self.connect()
        rows = conn.execute(
            """
            SELECT api_name,
                   SUM(request_count) AS total_requests,
                   MIN(quota_remaining) AS min_quota_remaining,
                   MAX(recorded_at) AS last_called_at
            FROM api_usage
            GROUP BY api_name
            ORDER BY total_requests DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Decisions (Reading Queue)
    # ------------------------------------------------------------------

    def upsert_decision(self, decision: PaperDecision, preserve_human: bool = True) -> None:
        conn = self.connect()
        if preserve_human and decision.decided_by != "human":
            existing = conn.execute(
                "SELECT decided_by, read_status FROM paper_decisions WHERE paper_id = ?",
                (decision.paper_id,),
            ).fetchone()
            if existing and existing["decided_by"] == "human":
                return

        conn.execute(
            """
            INSERT INTO paper_decisions (
              paper_id, tier, read_status, relevance_score, score_breakdown_json,
              decision_reason, decided_by, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(paper_id) DO UPDATE SET
              tier = excluded.tier,
              read_status = CASE
                WHEN paper_decisions.read_status != 'unread' AND excluded.decided_by != 'human'
                THEN paper_decisions.read_status
                ELSE excluded.read_status
              END,
              relevance_score = excluded.relevance_score,
              score_breakdown_json = excluded.score_breakdown_json,
              decision_reason = excluded.decision_reason,
              decided_by = excluded.decided_by,
              updated_at = excluded.updated_at
            """,
            (
                decision.paper_id,
                decision.tier,
                decision.read_status,
                decision.relevance_score,
                json.dumps(decision.score_breakdown),
                decision.decision_reason,
                decision.decided_by,
                decision.updated_at or utc_now_iso(),
            ),
        )
        conn.commit()

    def list_decisions(self, tier: str | None = None) -> list[PaperDecision]:
        conn = self.connect()
        if tier:
            rows = conn.execute(
                "SELECT * FROM paper_decisions WHERE tier = ? ORDER BY relevance_score DESC",
                (tier,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM paper_decisions ORDER BY relevance_score DESC"
            ).fetchall()
        return [
            PaperDecision(
                paper_id=r["paper_id"],
                tier=r["tier"],
                read_status=r["read_status"],
                relevance_score=r["relevance_score"],
                score_breakdown=json.loads(r["score_breakdown_json"] or "{}"),
                decision_reason=r["decision_reason"],
                decided_by=r["decided_by"],
                updated_at=r["updated_at"],
            )
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Extractions
    # ------------------------------------------------------------------

    def upsert_extraction(self, extraction: ExtractionRecord) -> ExtractionRecord:
        conn = self.connect()
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO extractions (
              id, paper_id, schema_name, model, content_json, confidence,
              reviewed_by_human, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              model = excluded.model,
              content_json = excluded.content_json,
              confidence = excluded.confidence,
              reviewed_by_human = excluded.reviewed_by_human,
              updated_at = excluded.updated_at
            """,
            (
                extraction.id,
                extraction.paper_id,
                extraction.schema_name,
                extraction.model,
                json.dumps(extraction.content, ensure_ascii=False),
                extraction.confidence,
                int(extraction.reviewed_by_human),
                extraction.created_at or now,
                now,
            ),
        )
        conn.commit()
        return extraction

    def list_latest_extractions(self, schema_name: str = "default") -> list[ExtractionRecord]:
        conn = self.connect()
        rows = conn.execute(
            """
            SELECT e.*
            FROM extractions e
            INNER JOIN (
              SELECT paper_id, MAX(updated_at) AS max_u
              FROM extractions
              WHERE schema_name = ?
              GROUP BY paper_id
            ) latest ON latest.paper_id = e.paper_id AND latest.max_u = e.updated_at
            WHERE e.schema_name = ?
            ORDER BY e.updated_at DESC
            """,
            (schema_name, schema_name),
        ).fetchall()
        # Deduplicate in case two rows share exact second timestamp
        seen: set[str] = set()
        results: list[ExtractionRecord] = []
        for r in rows:
            if r["paper_id"] in seen:
                continue
            seen.add(r["paper_id"])
            results.append(
                ExtractionRecord(
                    id=r["id"],
                    paper_id=r["paper_id"],
                    schema_name=r["schema_name"],
                    model=r["model"],
                    content=json.loads(r["content_json"]),
                    confidence=r["confidence"],
                    reviewed_by_human=bool(r["reviewed_by_human"]),
                    created_at=r["created_at"],
                    updated_at=r["updated_at"],
                )
            )
        return results

    def get_latest_extraction(
        self, paper_id: str, schema_name: str = "default"
    ) -> ExtractionRecord | None:
        conn = self.connect()
        row = conn.execute(
            """
            SELECT * FROM extractions
            WHERE paper_id = ? AND schema_name = ?
            ORDER BY updated_at DESC LIMIT 1
            """,
            (paper_id, schema_name),
        ).fetchone()
        if row is None:
            return None
        return ExtractionRecord(
            id=row["id"],
            paper_id=row["paper_id"],
            schema_name=row["schema_name"],
            model=row["model"],
            content=json.loads(row["content_json"]),
            confidence=row["confidence"],
            reviewed_by_human=bool(row["reviewed_by_human"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    # ------------------------------------------------------------------
    # Deduplication review queue
    # ------------------------------------------------------------------

    def add_dedup_candidate(
        self,
        paper_id_a: str,
        paper_id_b: str,
        match_level: str,
        similarity_score: float,
        reason: dict[str, Any],
    ) -> DedupCandidate:
        a, b = sorted((paper_id_a, paper_id_b))
        conn = self.connect()
        existing = conn.execute(
            """
            SELECT * FROM dedup_candidates
            WHERE paper_id_a = ? AND paper_id_b = ?
            """,
            (a, b),
        ).fetchone()
        if existing:
            return DedupCandidate(
                id=existing["id"],
                paper_id_a=existing["paper_id_a"],
                paper_id_b=existing["paper_id_b"],
                match_level=existing["match_level"],
                similarity_score=existing["similarity_score"],
                reason=json.loads(existing["reason_json"] or "{}"),
                status=existing["status"],
                created_at=existing["created_at"],
                resolved_at=existing["resolved_at"],
            )

        cand = DedupCandidate(
            id=f"dup_{uuid.uuid4().hex[:10]}",
            paper_id_a=a,
            paper_id_b=b,
            match_level=match_level,
            similarity_score=similarity_score,
            reason=reason,
            status="needs_review",
            created_at=utc_now_iso(),
        )
        conn.execute(
            """
            INSERT INTO dedup_candidates (
              id, paper_id_a, paper_id_b, match_level, similarity_score,
              reason_json, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cand.id,
                cand.paper_id_a,
                cand.paper_id_b,
                cand.match_level,
                cand.similarity_score,
                json.dumps(cand.reason),
                cand.status,
                cand.created_at,
            ),
        )
        conn.commit()
        return cand

    def list_dedup_candidates(self, status: str | None = "needs_review") -> list[DedupCandidate]:
        conn = self.connect()
        if status:
            rows = conn.execute(
                "SELECT * FROM dedup_candidates WHERE status = ? ORDER BY similarity_score DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM dedup_candidates ORDER BY created_at DESC"
            ).fetchall()
        return [
            DedupCandidate(
                id=r["id"],
                paper_id_a=r["paper_id_a"],
                paper_id_b=r["paper_id_b"],
                match_level=r["match_level"],
                similarity_score=r["similarity_score"],
                reason=json.loads(r["reason_json"] or "{}"),
                status=r["status"],
                created_at=r["created_at"],
                resolved_at=r["resolved_at"],
            )
            for r in rows
        ]

    def resolve_dedup_candidate(self, candidate_id: str, action: str) -> bool:
        """Resolve a candidate as `'merge'` (keeps paper_id_a) or `'distinct'`."""
        conn = self.connect()
        row = conn.execute(
            "SELECT * FROM dedup_candidates WHERE id = ?", (candidate_id,)
        ).fetchone()
        if row is None:
            return False
        if action == "merge":
            return self.merge_papers(row["paper_id_a"], row["paper_id_b"])
        if action == "distinct":
            conn.execute(
                "UPDATE dedup_candidates SET status = 'distinct', resolved_at = ? WHERE id = ?",
                (utc_now_iso(), candidate_id),
            )
            conn.commit()
            return True
        raise ValueError(f"Unsupported dedup resolution action: {action}")

    # ------------------------------------------------------------------
    # Full-text records & abstract backfill
    # ------------------------------------------------------------------

    def update_paper_abstract_if_missing(self, paper_id: str, abstract: str, source: str) -> bool:
        """Backfill paper.abstract ONLY when currently missing in SQLite."""
        cleaned = abstract.strip()
        if not cleaned:
            return False
        conn = self.connect()
        cur = conn.execute(
            """
            UPDATE papers
            SET abstract = ?, abstract_source = ?, updated_at = ?
            WHERE id = ? AND (abstract IS NULL OR TRIM(abstract) = '')
            """,
            (cleaned, source, utc_now_iso(), paper_id),
        )
        conn.commit()
        return cur.rowcount > 0

    def add_paper_identifier(self, paper_id: str, id_type: str, id_value: str, source: str) -> bool:
        """Persist a newly discovered identifier (e.g. `pmid` or `pmcid`) without clobbering."""
        cleaned = id_value.strip()
        if not cleaned:
            return False
        conn = self.connect()
        if id_type == "pmcid":
            # Upgrade legacy unprefixed numeric PMCID rows (e.g. '11725441' -> 'PMC11725441')
            digits = cleaned.upper().removeprefix("PMC")
            if digits.isdigit():
                cleaned = f"PMC{digits}"
                conn.execute(
                    "DELETE FROM paper_identifiers WHERE paper_id = ? AND id_type = 'pmcid' AND id_value = ?",
                    (paper_id, digits),
                )
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO paper_identifiers (paper_id, id_type, id_value, source)
            VALUES (?, ?, ?, ?)
            """,
            (paper_id, id_type, cleaned, source),
        )
        conn.commit()
        return cur.rowcount > 0

    def normalize_stored_pmcids(self) -> int:
        """Normalize legacy bare-digit PMCID rows in `paper_identifiers` to `PMC<digits>`."""
        conn = self.connect()
        rows = conn.execute(
            "SELECT paper_id, id_value, source FROM paper_identifiers WHERE id_type = 'pmcid'"
        ).fetchall()
        updated = 0
        for row in rows:
            val = str(row["id_value"] or "").strip()
            if val.isdigit():
                norm = f"PMC{val}"
                conn.execute(
                    "DELETE FROM paper_identifiers WHERE paper_id = ? AND id_type = 'pmcid' AND id_value = ?",
                    (row["paper_id"], val),
                )
                conn.execute(
                    "INSERT OR IGNORE INTO paper_identifiers (paper_id, id_type, id_value, source) VALUES (?, 'pmcid', ?, ?)",
                    (row["paper_id"], norm, row["source"]),
                )
                updated += 1
        if updated:
            conn.commit()
        return updated

    def upsert_fulltext(self, rec: FullTextRecord) -> None:
        conn = self.connect()
        conn.execute(
            """
            INSERT INTO paper_fulltexts (
              paper_id, status, source, access_type, content_format,
              local_path, pdf_path, sha256, char_count, entitlement_note, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(paper_id) DO UPDATE SET
              status = excluded.status,
              source = excluded.source,
              access_type = excluded.access_type,
              content_format = excluded.content_format,
              local_path = excluded.local_path,
              pdf_path = COALESCE(excluded.pdf_path, paper_fulltexts.pdf_path),
              sha256 = excluded.sha256,
              char_count = excluded.char_count,
              entitlement_note = excluded.entitlement_note,
              fetched_at = excluded.fetched_at
            """,
            (
                rec.paper_id,
                rec.status,
                rec.source,
                rec.access_type,
                rec.content_format,
                rec.local_path,
                rec.pdf_path,
                rec.sha256,
                rec.char_count,
                rec.entitlement_note,
                rec.fetched_at,
            ),
        )
        conn.commit()

    def attach_pdf_path(self, paper_id: str, pdf_path: str) -> bool:
        """Attach an archived local PDF path to an existing full-text row without overwriting XML text."""
        conn = self.connect()
        cur = conn.execute(
            "UPDATE paper_fulltexts SET pdf_path = ? WHERE paper_id = ?",
            (pdf_path, paper_id),
        )
        conn.commit()
        return cur.rowcount > 0

    def _row_to_fulltext(self, row: sqlite3.Row) -> FullTextRecord:
        keys = row.keys()
        return FullTextRecord(
            paper_id=row["paper_id"],
            status=row["status"],
            source=row["source"],
            access_type=row["access_type"],
            content_format=row["content_format"],
            local_path=row["local_path"],
            pdf_path=row["pdf_path"] if "pdf_path" in keys else None,
            sha256=row["sha256"],
            char_count=row["char_count"],
            entitlement_note=row["entitlement_note"],
            fetched_at=row["fetched_at"],
        )

    def get_fulltext(self, paper_id: str) -> FullTextRecord | None:
        conn = self.connect()
        row = conn.execute(
            "SELECT * FROM paper_fulltexts WHERE paper_id = ?", (paper_id,)
        ).fetchone()
        return self._row_to_fulltext(row) if row else None

    def list_fulltexts(self, status: str | None = None) -> list[FullTextRecord]:
        conn = self.connect()
        if status:
            rows = conn.execute(
                "SELECT * FROM paper_fulltexts WHERE status = ? ORDER BY fetched_at DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM paper_fulltexts ORDER BY fetched_at DESC").fetchall()
        return [self._row_to_fulltext(r) for r in rows]

    # ------------------------------------------------------------------
    # Verification queue (human-verification hand-off & auto-resume)
    # ------------------------------------------------------------------

    def enqueue_verification(
        self,
        *,
        paper_id: str,
        citekey: str,
        doi: str | None,
        attempted_url: str | None,
        candidate_urls: list[str],
        reason: str,
        status: str = "pending",
    ) -> None:
        """Record (or refresh) a paper that is blocked by a verification wall."""
        conn = self.connect()
        now = utc_now_iso()
        conn.execute(
            """
            INSERT INTO verification_queue (
              paper_id, citekey, doi, attempted_url, candidate_urls_json,
              status, reason, attempts, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT(paper_id, attempted_url) DO UPDATE SET
              status = excluded.status,
              reason = excluded.reason,
              candidate_urls_json = excluded.candidate_urls_json,
              attempts = verification_queue.attempts + 1,
              updated_at = excluded.updated_at
            """,
            (
                paper_id,
                citekey,
                doi,
                attempted_url,
                json.dumps(candidate_urls),
                status,
                reason,
                now,
                now,
            ),
        )
        conn.commit()

    def list_verification_queue(self, status: str | None = "pending") -> list[dict[str, Any]]:
        conn = self.connect()
        if status:
            rows = conn.execute(
                "SELECT * FROM verification_queue WHERE status = ? ORDER BY updated_at DESC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM verification_queue ORDER BY updated_at DESC"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            try:
                item["candidate_urls"] = json.loads(item.pop("candidate_urls_json") or "[]")
            except (TypeError, ValueError):
                item["candidate_urls"] = []
            out.append(item)
        return out

    def set_verification_status(self, entry_id: int, status: str, *, reason: str = "") -> bool:
        conn = self.connect()
        cur = conn.execute(
            "UPDATE verification_queue SET status = ?, reason = ?, updated_at = ? WHERE id = ?",
            (status, reason, utc_now_iso(), entry_id),
        )
        conn.commit()
        return cur.rowcount > 0

    def clear_verification_queue(self, status: str | None = "pending") -> int:
        conn = self.connect()
        if status:
            cur = conn.execute("DELETE FROM verification_queue WHERE status = ?", (status,))
        else:
            cur = conn.execute("DELETE FROM verification_queue")
        conn.commit()
        return cur.rowcount

    def clear_verification_queue_for_paper(self, paper_id: str) -> int:
        """Drop every queue entry for a paper (used once its PDF is successfully ingested)."""
        conn = self.connect()
        cur = conn.execute("DELETE FROM verification_queue WHERE paper_id = ?", (paper_id,))
        conn.commit()
        return cur.rowcount
