"""Springer Nature Open Access & TDM Full-Text JATS XML Connector (`api.springernature.com`).

Uses the post-August-2026 unified host `https://api.springernature.com`:
- Institutional TDM Full Text API: `/xmldata/jats?q=doi:{doi}&api_key={key}/{metric}`
- Free Open Access Full Text API:  `/openaccess/jats?q=doi:{doi}&api_key={key}`
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx

from get_paper import __version__
from get_paper.connectors.elsevier import FullTextFetchResult
from get_paper.connectors.fulltext import parse_jats_xml
from get_paper.connectors.openalex import normalize_doi
from get_paper.models import ApiUsageRecord
from get_paper.scheduler.rate_limiter import (
    QuotaExceededError,
    TokenBucketRateLimiter,
    parse_rate_limit_headers,
)

SPRINGER_BASE_URL = "https://api.springernature.com"

# Springer Nature / Nature Portfolio / BMC / Palgrave DOI prefixes for quota-safe auto routing
SPRINGER_DOI_PREFIXES = (
    "10.1038/",  # Nature Portfolio (Nature, Nature Methods, Nature Biotech, Nature Comms, Sci Rep)
    "10.1007/",  # Springer journals & books
    "10.1186/",  # BioMed Central / SpringerOpen (Genome Biology, BMC Bioinformatics, etc.)
    "10.1057/",  # Palgrave Macmillan
    "10.1065/",  # Springer ecomed
    "10.1245/",  # Annals of Surgical Oncology (Springer)
    "10.1365/",  # Springer Vieweg
    "10.1385/",  # Humana Press / Methods in Molecular Biology (Springer)
    "10.1617/",  # RILEM / Springer
)


class SpringerNatureConnector:
    """Rate-limited Springer Nature JATS XML full-text client (TDM `/xmldata/jats` + OA `/openaccess/jats`)."""

    source_name = "springer_nature"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        tdm_credential: str | None = None,
        requests_per_second: float = 2.0,
        rate_limiter: TokenBucketRateLimiter | None = None,
        client: httpx.Client | None = None,
        usage_callback: Callable[[ApiUsageRecord], None] | None = None,
        run_id: str | None = None,
        max_retries: int = 3,
    ) -> None:
        self.api_key = api_key
        self.tdm_credential = tdm_credential
        self.rate_limiter = rate_limiter or TokenBucketRateLimiter(requests_per_second)
        self.usage_callback = usage_callback
        self.run_id = run_id
        self.max_retries = max_retries
        self._owns_client = client is None

        self._client = client or httpx.Client(
            base_url=SPRINGER_BASE_URL,
            headers={
                "Accept": "application/xml, text/xml;q=0.9",
                "User-Agent": f"get-paper/{__version__}",
            },
            timeout=30.0,
            follow_redirects=True,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> SpringerNatureConnector:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @staticmethod
    def is_springer_doi(doi: str | None) -> bool:
        norm = normalize_doi(doi) or ""
        return any(norm.startswith(prefix) for prefix in SPRINGER_DOI_PREFIXES)

    def _query_jats(
        self,
        endpoint: str,
        *,
        doi: str,
        api_key_param: str,
        api_name: str,
    ) -> httpx.Response:
        # Springer Nature expects `api_key=KEY/METRIC` with literal '/' (not %2F)
        full_url = (
            f"{SPRINGER_BASE_URL}{endpoint}"
            f"?q={quote(f'doi:{doi}', safe=':/')}"
            f"&p=1"
            f"&api_key={quote(api_key_param, safe='/')}"
        )
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            self.rate_limiter.acquire()
            try:
                response = self._client.get(full_url)
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt)
                    continue
                raise RuntimeError(f"Springer Nature network error on {endpoint}: {exc}") from exc

            rl = parse_rate_limit_headers(response.headers)
            if self.usage_callback is not None and self.run_id is not None:
                self.usage_callback(
                    ApiUsageRecord(
                        run_id=self.run_id,
                        api_name=api_name,
                        request_count=1,
                        quota_limit=rl.limit,
                        quota_remaining=rl.remaining,
                        quota_reset_epoch=rl.reset_epoch,
                    )
                )

            if response.status_code == 429:
                if rl.quota_exceeded:
                    raise QuotaExceededError(
                        f"Springer Nature quota exceeded on {api_name}.",
                        reset_epoch=rl.reset_epoch,
                    )
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt, retry_after=rl.retry_after)
                    continue
                raise QuotaExceededError(
                    f"Springer Nature throttled (429) after {self.max_retries + 1} attempts on {api_name}.",
                    reset_epoch=rl.reset_epoch,
                )

            if response.status_code >= 500:
                last_exc = RuntimeError(f"HTTP {response.status_code} from Springer Nature")
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt)
                    continue
                raise last_exc

            return response

        raise RuntimeError(f"Springer Nature request failed after retries: {last_exc}")

    def fetch_article_by_doi(
        self,
        doi: str,
        *,
        is_oa: bool = False,
        allow_tdm: bool = True,
    ) -> FullTextFetchResult:
        """Fetch full-text JATS XML via Springer Nature TDM (`/xmldata/jats`) or Open Access (`/openaccess/jats`)."""
        norm = normalize_doi(doi)
        if not norm:
            return FullTextFetchResult(
                status="not_found",
                source=self.source_name,
                access_type="none",
                entitlement_note="Paper has no DOI.",
            )

        best_abstract: str | None = None
        last_denied: FullTextFetchResult | None = None

        # 1. Institutional TDM Full Text API (`/xmldata/jats`) when TDM key+metric configured and permitted
        if allow_tdm and self.tdm_credential:
            resp = self._query_jats(
                "/xmldata/jats",
                doi=norm,
                api_key_param=self.tdm_credential,
                api_name="springer_tdm_jats",
            )
            source_url = f"{SPRINGER_BASE_URL}/xmldata/jats?q=doi:{norm}"
            if resp.status_code in (401, 403):
                last_denied = FullTextFetchResult(
                    status="entitlement_denied",
                    source="springer_tdm",
                    access_type="none",
                    entitlement_note=(
                        f"Springer Nature TDM HTTP {resp.status_code}. Verify `springer.tdm_api_key` / "
                        "`springer.api_metric` (from Developer Portal eye icon) and institutional TDM license."
                    ),
                    source_url=source_url,
                )
            elif resp.status_code == 200:
                full_text, abstract = parse_jats_xml(resp.text)
                if abstract and not best_abstract:
                    best_abstract = abstract
                if full_text:
                    return FullTextFetchResult(
                        status="fetched",
                        source="springer_tdm",
                        access_type="open_access" if is_oa else "institutional_subscription",
                        content_format="xml_parsed",
                        text=full_text,
                        abstract_backfill=best_abstract,
                        entitlement_note=(
                            "Retrieved Open Access JATS XML via Springer Nature TDM API."
                            if is_oa
                            else "Retrieved entitled institutional JATS XML via Springer Nature TDM API (/xmldata/jats)."
                        ),
                        source_url=source_url,
                    )
                if self.is_springer_doi(norm) and not is_oa:
                    last_denied = FullTextFetchResult(
                        status="entitlement_denied",
                        source="springer_tdm",
                        access_type="none",
                        abstract_backfill=best_abstract,
                        entitlement_note=(
                            "Springer Nature TDM `/xmldata/jats` returned no full-text body for this DOI "
                            "(journal may not be covered by your institutional TDM package)."
                        ),
                        source_url=source_url,
                    )

        # 2. Free Open Access JATS API (`/openaccess/jats`) when standard api_key is configured
        oa_key = self.api_key
        if oa_key and "/" not in oa_key:
            resp = self._query_jats(
                "/openaccess/jats",
                doi=norm,
                api_key_param=oa_key,
                api_name="springer_openaccess_jats",
            )
            source_url = f"{SPRINGER_BASE_URL}/openaccess/jats?q=doi:{norm}"
            if resp.status_code in (401, 403):
                return FullTextFetchResult(
                    status="entitlement_denied",
                    source="springer_openaccess",
                    access_type="none",
                    abstract_backfill=best_abstract,
                    entitlement_note=(
                        f"Springer Nature Open Access API HTTP {resp.status_code}. "
                        "Verify `springer.api_key` via `get-paper config show`."
                    ),
                    source_url=source_url,
                )
            if resp.status_code == 200:
                full_text, abstract = parse_jats_xml(resp.text)
                if abstract and not best_abstract:
                    best_abstract = abstract
                if full_text:
                    return FullTextFetchResult(
                        status="fetched",
                        source="springer_openaccess",
                        access_type="open_access",
                        content_format="xml_parsed",
                        text=full_text,
                        abstract_backfill=best_abstract,
                        entitlement_note="Retrieved Open Access JATS XML via Springer Nature Open Access API (/openaccess/jats).",
                        source_url=source_url,
                    )

        if last_denied is not None:
            last_denied.abstract_backfill = last_denied.abstract_backfill or best_abstract
            return last_denied

        if self.is_springer_doi(norm) and not is_oa and not self.tdm_credential:
            return FullTextFetchResult(
                status="entitlement_denied",
                source="springer_nature",
                access_type="none",
                abstract_backfill=best_abstract,
                entitlement_note=(
                    "Non-OA Springer Nature article is not available via free `/openaccess/jats`. "
                    "Configure `springer.api_metric` (for institutional TDM `/xmldata/jats`) or "
                    "download via campus subscription into `pdfs/<citekey>.pdf`."
                ),
            )

        return FullTextFetchResult(
            status="not_found",
            source="springer_nature",
            access_type="none",
            abstract_backfill=best_abstract,
            entitlement_note="No JATS full text returned by Springer Nature API for this DOI.",
        )
