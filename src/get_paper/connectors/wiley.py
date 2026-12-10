"""Wiley Text & Data Mining (TDM) API connector (`api.wiley.com/onlinelibrary/tdm/v1`)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx

from get_paper import __version__
from get_paper.connectors.elsevier import FullTextFetchResult
from get_paper.connectors.fulltext import MAX_OA_DOWNLOAD_BYTES, extract_text_from_pdf_bytes
from get_paper.connectors.openalex import normalize_doi
from get_paper.models import ApiUsageRecord
from get_paper.scheduler.rate_limiter import (
    QuotaExceededError,
    TokenBucketRateLimiter,
    parse_rate_limit_headers,
)

WILEY_TDM_BASE_URL = "https://api.wiley.com/onlinelibrary/tdm/v1"

# Common Wiley / Wiley-hosted society & journal DOI prefixes for quota-safe auto routing
WILEY_DOI_PREFIXES = (
    "10.1002/",  # Wiley primary (Advanced Materials, Bioinformatics-adjacent, Wiley journals)
    "10.1111/",  # Blackwell / Wiley society journals
    "10.1046/",  # Legacy Blackwell
    "10.1096/",  # FASEB Journal (Wiley)
    "10.1113/",  # Journal of Physiology (Wiley)
    "10.1155/",  # Hindawi / Wiley
    "10.1196/",  # NYAS Annals (Wiley)
    "10.15252/",  # EMBO Press (Wiley-hosted)
    "10.2134/",  # ASA/CSSA/SSSA (Wiley)
    "10.3322/",  # CA: A Cancer Journal for Clinicians (Wiley)
)


class WileyTDMConnector:
    """Rate-limited Wiley TDM PDF retrieval client honoring 60 req/10 min and redirect rules."""

    source_name = "wiley_tdm"

    def __init__(
        self,
        *,
        tdm_token: str,
        requests_per_second: float = 0.1,
        rate_limiter: TokenBucketRateLimiter | None = None,
        client: httpx.Client | None = None,
        usage_callback: Callable[[ApiUsageRecord], None] | None = None,
        run_id: str | None = None,
        max_retries: int = 3,
    ) -> None:
        self.tdm_token = tdm_token
        self.rate_limiter = rate_limiter or TokenBucketRateLimiter(requests_per_second)
        self.usage_callback = usage_callback
        self.run_id = run_id
        self.max_retries = max_retries
        self._owns_client = client is None

        # Follow redirects is mandatory per Wiley TDM docs (binary resource server redirect)
        self._client = client or httpx.Client(
            base_url=WILEY_TDM_BASE_URL,
            headers={
                "Wiley-TDM-Client-Token": tdm_token,
                "Accept": "application/pdf",
                "User-Agent": f"get-paper/{__version__}",
            },
            timeout=60.0,
            follow_redirects=True,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> WileyTDMConnector:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @staticmethod
    def is_wiley_doi(doi: str | None) -> bool:
        norm = normalize_doi(doi) or ""
        return any(norm.startswith(prefix) for prefix in WILEY_DOI_PREFIXES)

    def _get_article(self, encoded_doi: str) -> httpx.Response:
        url = f"{WILEY_TDM_BASE_URL}/articles/{encoded_doi}"
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            self.rate_limiter.acquire()
            try:
                response = self._client.get(url)
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt)
                    continue
                raise RuntimeError(f"Wiley TDM network error on {encoded_doi}: {exc}") from exc

            rl = parse_rate_limit_headers(response.headers)
            if self.usage_callback is not None and self.run_id is not None:
                self.usage_callback(
                    ApiUsageRecord(
                        run_id=self.run_id,
                        api_name="wiley_tdm_article",
                        request_count=1,
                        quota_limit=rl.limit,
                        quota_remaining=rl.remaining,
                        quota_reset_epoch=rl.reset_epoch,
                    )
                )

            if response.status_code == 429:
                if rl.quota_exceeded:
                    raise QuotaExceededError(
                        "Wiley TDM rate limit / quota exceeded (429).",
                        reset_epoch=rl.reset_epoch,
                    )
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt, retry_after=rl.retry_after or 10.0)
                    continue
                raise QuotaExceededError(
                    f"Wiley TDM throttled (429) after {self.max_retries + 1} attempts "
                    "(limit: max 60 requests / 10 minutes).",
                    reset_epoch=rl.reset_epoch,
                )

            if response.status_code >= 500:
                last_exc = RuntimeError(f"HTTP {response.status_code} from Wiley TDM")
                if attempt < self.max_retries:
                    self.rate_limiter.backoff_sleep(attempt)
                    continue
                raise last_exc

            return response

        raise RuntimeError(f"Wiley TDM request failed after retries: {last_exc}")

    def fetch_article_by_doi(self, doi: str, *, is_oa: bool = False) -> FullTextFetchResult:
        """Download full-text PDF via Wiley TDM API and extract text locally."""
        norm = normalize_doi(doi)
        if not norm:
            return FullTextFetchResult(
                status="not_found",
                source=self.source_name,
                access_type="none",
                entitlement_note="Paper has no DOI.",
            )

        # Wiley TDM requires '/' inside DOI to be percent-encoded as %2F
        encoded = quote(norm, safe="")
        source_url = f"{WILEY_TDM_BASE_URL}/articles/{encoded}"
        resp = self._get_article(encoded)

        if resp.status_code == 400:
            return FullTextFetchResult(
                status="failed",
                source=self.source_name,
                access_type="none",
                entitlement_note="Wiley TDM HTTP 400: missing Wiley-TDM-Client-Token header.",
                source_url=source_url,
            )

        if resp.status_code == 403:
            return FullTextFetchResult(
                status="entitlement_denied",
                source=self.source_name,
                access_type="none",
                entitlement_note=(
                    "Wiley TDM HTTP 403: Client Token is invalid or unregistered. "
                    "Verify `wiley.tdm_token` via `get-paper config show`."
                ),
                source_url=source_url,
            )

        if resp.status_code == 404:
            if self.is_wiley_doi(norm):
                return FullTextFetchResult(
                    status="entitlement_denied",
                    source=self.source_name,
                    access_type="none",
                    entitlement_note=(
                        "Wiley TDM HTTP 404: institution lacks subscription or request was sent "
                        "outside campus/institutional network (VPN required off-campus)."
                    ),
                    source_url=source_url,
                )
            return FullTextFetchResult(
                status="not_found",
                source=self.source_name,
                access_type="none",
                entitlement_note="Article not found or not entitled on Wiley TDM (404).",
                source_url=source_url,
            )

        if resp.status_code != 200:
            return FullTextFetchResult(
                status="failed",
                source=self.source_name,
                access_type="none",
                entitlement_note=f"Wiley TDM returned HTTP {resp.status_code}.",
                source_url=source_url,
            )

        if len(resp.content) > MAX_OA_DOWNLOAD_BYTES:
            return FullTextFetchResult(
                status="failed",
                source=self.source_name,
                access_type="open_access" if is_oa else "institutional_subscription",
                entitlement_note=f"Wiley TDM PDF exceeded {MAX_OA_DOWNLOAD_BYTES // (1024 * 1024)} MB safety limit.",
                source_url=source_url,
            )

        ctype = resp.headers.get("content-type", "").lower()
        if "application/pdf" not in ctype and resp.content[:5] != b"%PDF-":
            return FullTextFetchResult(
                status="failed",
                source=self.source_name,
                access_type="none",
                entitlement_note=f"Wiley TDM returned unexpected content-type '{ctype or 'unknown'}' instead of PDF.",
                source_url=source_url,
            )

        try:
            text = extract_text_from_pdf_bytes(resp.content)
        except Exception as exc:
            return FullTextFetchResult(
                status="failed",
                source=self.source_name,
                access_type="open_access" if is_oa else "institutional_subscription",
                entitlement_note=f"Failed to extract text from Wiley TDM PDF: {exc}",
                source_url=source_url,
            )

        if len(text) < 400:
            return FullTextFetchResult(
                status="failed",
                source=self.source_name,
                access_type="open_access" if is_oa else "institutional_subscription",
                entitlement_note="Wiley TDM PDF yielded <400 chars (possibly scanned PDF without embedded text).",
                source_url=source_url,
            )

        return FullTextFetchResult(
            status="fetched",
            source=self.source_name,
            access_type="open_access" if is_oa else "institutional_subscription",
            content_format="pdf_text",
            text=text,
            entitlement_note=(
                "Downloaded Open Access PDF via Wiley TDM API."
                if is_oa
                else "Downloaded entitled institutional subscription PDF via Wiley TDM API."
            ),
            source_url=source_url,
            pdf_bytes=resp.content,
        )
