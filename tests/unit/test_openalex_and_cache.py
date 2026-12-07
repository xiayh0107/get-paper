"""Unit tests for OpenAlex normalization, inverted-index abstracts, caching, and rate limiting."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from get_paper.connectors.openalex import (
    OPENALEX_BASE_URL,
    OpenAlexConnector,
    normalize_doi,
    reconstruct_abstract,
)
from get_paper.scheduler.cache import PolicyAwareCache
from get_paper.scheduler.rate_limiter import QuotaExceededError, TokenBucketRateLimiter
from tests.conftest import make_openalex_work


def test_reconstruct_abstract_handles_order_and_missing() -> None:
    inv = {"agents": [2], "LLM": [0], "assist": [1, 4], "review": [5], "and": [3]}
    text, source = reconstruct_abstract(inv)
    assert text == "LLM assist agents and assist review"
    assert source == "openalex_inverted"

    assert reconstruct_abstract(None) == (None, "missing")
    assert reconstruct_abstract({}) == (None, "missing")


def test_normalize_doi_variants() -> None:
    assert normalize_doi("https://doi.org/10.1016/J.EXAMPLE.2024.01") == "10.1016/j.example.2024.01"
    assert normalize_doi("http://dx.doi.org/10.1000/ABC ") == "10.1000/abc"
    assert normalize_doi("  ") is None


def test_policy_aware_cache_isolates_policy_profile(tmp_path: Path) -> None:
    cache_acad = PolicyAwareCache(tmp_path / "cache", policy_profile="academic_research")
    cache_repo = PolicyAwareCache(tmp_path / "cache", policy_profile="institutional_repository")

    params = {"endpoint": "/works", "search": "llm agents"}
    payload = {"meta": {"count": 5}, "results": []}
    cache_acad.set("openalex", "openalex_works_search", params, payload, ttl_seconds=3600)

    assert cache_acad.get("openalex", "openalex_works_search", params, ttl_seconds=3600) == payload
    # Must NOT cross-serve under a different compliance policy profile
    assert cache_repo.get("openalex", "openalex_works_search", params, ttl_seconds=3600) is None
    # Expired TTL returns None
    assert cache_acad.get("openalex", "openalex_works_search", params, ttl_seconds=0) is None


@respx.mock
def test_openalex_retry_on_transient_429_and_fail_on_quota_exceeded() -> None:
    sleeps: list[float] = []
    limiter = TokenBucketRateLimiter(
        requests_per_second=100.0,
        clock_fn=lambda: 0.0,
        sleep_fn=sleeps.append,
    )

    work = make_openalex_work(wid="W9001", pmid="39123456")
    route = respx.get(f"{OPENALEX_BASE_URL}/works").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "1"}),
            httpx.Response(
                200, json={"meta": {"count": 1, "next_cursor": None}, "results": [work]}
            ),
        ]
    )

    with OpenAlexConnector(mailto="dev@example.edu", rate_limiter=limiter) as conn:
        batch = conn.search("LLM agent")
        assert route.call_count == 2
        assert batch.total_count == 1
        assert sleeps  # backoff triggered
        paper = conn.normalize(batch.records[0])
        assert paper.get_identifier("openalex_id") == "W9001"
        assert paper.get_identifier("pmid") == "39123456"
        assert paper.get_identifier("doi") == "10.1000/agent-review-1"
        assert paper.abstract and "automate literature screening" in paper.abstract

    # Hard quota exhaustion raises QuotaExceededError immediately without wasting retries
    respx.get(f"{OPENALEX_BASE_URL}/works").mock(
        return_value=httpx.Response(
            429,
            headers={
                "X-ELS-Status": "QUOTA_EXCEEDED - Quota Exceeded",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "1800000000",
            },
        )
    )
    with (
        OpenAlexConnector(rate_limiter=limiter, max_retries=3) as conn,
        pytest.raises(QuotaExceededError) as exc_info,
    ):
        conn.search("LLM agent")
    assert exc_info.value.reset_epoch == 1800000000
