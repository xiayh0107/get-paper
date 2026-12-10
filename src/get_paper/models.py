"""Core domain models for Literature as Code (aligned with docs/02 & docs/03)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class Identifier(BaseModel):
    id_type: str
    id_value: str
    source: str


class AffiliationRecord(BaseModel):
    id: str
    display_name: str
    country: str | None = None
    ror: str | None = None
    openalex_affiliation_id: str | None = None
    scopus_affiliation_id: str | None = None


class AuthorRecord(BaseModel):
    id: str
    display_name: str
    orcid: str | None = None
    openalex_author_id: str | None = None
    scopus_author_id: str | None = None
    affiliation: AffiliationRecord | None = None
    author_order: int = 0


class PaperRecord(BaseModel):
    id: str
    citekey: str | None = None
    title: str
    abstract: str | None = None
    abstract_source: str = "missing"
    publication_year: int | None = None
    source_title: str | None = None
    document_type: str | None = None
    citation_count: int | None = None
    is_oa: bool = False
    oa_status: str | None = None
    oa_url: str | None = None
    license: str | None = None
    is_stub: bool = False
    raw_source: str = "openalex"
    identifiers: list[Identifier] = Field(default_factory=list)
    authors: list[AuthorRecord] = Field(default_factory=list)
    referenced_openalex_ids: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)

    def get_identifier(self, id_type: str) -> str | None:
        for ident in self.identifiers:
            if ident.id_type == id_type:
                return ident.id_value
        return None


class CitationEdgeRecord(BaseModel):
    citing_paper_id: str
    cited_paper_id: str
    source: str
    observed_at: str = Field(default_factory=utc_now_iso)


class EntitlementStatus(BaseModel):
    paper_id: str
    is_oa: bool = False
    oa_status: str | None = None
    oa_url: str | None = None
    license: str | None = None
    can_read_full_text: bool = False
    can_mine_text: bool = False
    can_public_display: bool = False
    reason: str = ""


FullTextStatusType = Literal[
    "fetched", "entitlement_denied", "not_found", "policy_restricted", "failed"
]


class FullTextRecord(BaseModel):
    paper_id: str
    status: FullTextStatusType
    source: str = "none"
    access_type: str = "none"
    content_format: str = "none"
    local_path: str | None = None
    pdf_path: str | None = None
    sha256: str | None = None
    char_count: int = 0
    entitlement_note: str = ""
    fetched_at: str = Field(default_factory=utc_now_iso)


class ExtractionClaim(BaseModel):
    claim: str = Field(min_length=1)
    evidence: str = Field(min_length=1)
    section: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0)


class ExtractionRecord(BaseModel):
    id: str
    paper_id: str
    schema_name: str = "default"
    model: str
    content: dict[str, Any]
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    reviewed_by_human: bool = False
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)


TierType = Literal["must_read", "skim", "skip", "check_entitlement"]
ReadStatusType = Literal["unread", "reading", "read", "excluded"]


class PaperDecision(BaseModel):
    paper_id: str
    tier: TierType = "skim"
    read_status: ReadStatusType = "unread"
    relevance_score: float = 0.0
    score_breakdown: dict[str, float] = Field(default_factory=dict)
    decision_reason: str = ""
    decided_by: Literal["rule", "agent", "human"] = "rule"
    updated_at: str = Field(default_factory=utc_now_iso)


class DedupCandidate(BaseModel):
    id: str
    paper_id_a: str
    paper_id_b: str
    match_level: str
    similarity_score: float
    reason: dict[str, Any] = Field(default_factory=dict)
    status: Literal["needs_review", "merged", "distinct"] = "needs_review"
    created_at: str = Field(default_factory=utc_now_iso)
    resolved_at: str | None = None


class ApiUsageRecord(BaseModel):
    run_id: str
    api_name: str
    request_count: int = 1
    quota_limit: int | None = None
    quota_remaining: int | None = None
    quota_reset_epoch: int | None = None
    recorded_at: str = Field(default_factory=utc_now_iso)


RunStatusType = Literal["running", "succeeded", "partial", "failed"]


class RunRecord(BaseModel):
    id: str
    project_id: str
    run_type: str
    source: str
    query: str
    config_hash: str = ""
    started_at: str = Field(default_factory=utc_now_iso)
    finished_at: str | None = None
    status: RunStatusType = "running"
    metrics: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
