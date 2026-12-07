"""Unified SourceConnector contract and Entitlement Layer (docs/02 & docs/05)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from get_paper.config import PolicyProfile
from get_paper.models import EntitlementStatus, PaperRecord


@dataclass
class RawRecordBatch:
    records: list[dict[str, Any]] = field(default_factory=list)
    total_count: int | None = None
    next_cursor: str | None = None
    api_name: str = ""
    requests_made: int = 0
    cache_hits: int = 0
    quota_remaining: int | None = None


def evaluate_entitlement(paper: PaperRecord, policy: PolicyProfile) -> EntitlementStatus:
    """Apply policy_profile guardrails to determine full-text & display rights."""
    can_read_full_text = bool(paper.is_oa and paper.oa_url)

    if policy.allow_full_text_mining == "disabled":
        can_mine = False
        reason = "Full-text mining disabled by policy_profile."
    elif policy.allow_full_text_mining == "oa_only":
        can_mine = can_read_full_text
        reason = (
            "Open Access full text available for mining."
            if can_mine
            else "Non-OA or missing OA URL; restricted to abstract-level analysis."
        )
    else:
        # entitlement_required: OpenAlex does not provide publisher subscriber tokens
        can_mine = can_read_full_text
        reason = (
            "Open Access full text available."
            if can_mine
            else "Requires institutional publisher entitlement check; abstract-only fallback."
        )

    can_public_display = bool(policy.public_display) and (
        policy.use_case == "institutional_repository" or paper.raw_source == "openalex"
    )

    return EntitlementStatus(
        paper_id=paper.id,
        is_oa=paper.is_oa,
        oa_status=paper.oa_status,
        oa_url=paper.oa_url,
        license=paper.license,
        can_read_full_text=can_read_full_text,
        can_mine_text=can_mine,
        can_public_display=can_public_display,
        reason=reason,
    )


class SourceConnector(ABC):
    """Plugin interface decoupling academic source APIs from downstream pipelines."""

    source_name: str

    @abstractmethod
    def search(
        self,
        query: str,
        *,
        since: int | None = None,
        until: int | None = None,
        document_types: list[str] | None = None,
        extra_filters: dict[str, Any] | None = None,
        cursor: str = "*",
        per_page: int = 200,
    ) -> RawRecordBatch:
        """Execute a single paginated search request and return raw records."""

    @abstractmethod
    def normalize(self, raw_record: dict[str, Any]) -> PaperRecord:
        """Convert a source-specific raw JSON object into a canonical PaperRecord."""

    @abstractmethod
    def fetch_by_ids(self, source_ids: list[str]) -> list[PaperRecord]:
        """Batch-fetch works by source-native identifiers."""

    def check_entitlement(self, paper: PaperRecord, policy: PolicyProfile) -> EntitlementStatus:
        return evaluate_entitlement(paper, policy)

    def fetch_full_text(self, paper: PaperRecord, policy: PolicyProfile) -> str | None:
        status = self.check_entitlement(paper, policy)
        if not status.can_read_full_text:
            return None
        return status.oa_url
