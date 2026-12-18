"""Human-verification (bot check / CAPTCHA) detection and agent-assisted resolution.

This module is intentionally free of browser/OS dependencies so that every rule is
unit-testable: it only reasons about *observed evidence* (final URL, page title, a
snippet of body text, HTTP status) and returns a structured verdict.

Two layers use it:

- :mod:`get_paper.connectors.browser_fetch` — decides whether a saved file is a real
  PDF, a challenge interstitial, or an SSO wall, and drives the assisted retry loop.
- :mod:`get_paper.connectors.fulltext` / `pipelines.fetch` — classifies `403`/`429`
  responses into *retryable throttling* versus *needs-browser-verification*.

The assisted path deliberately keeps the **same browser tab alive** across the
challenge: re-navigating to a Cloudflare-protected URL simply issues a fresh
challenge, so a "solve then reload" strategy can never converge.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

# ---------------------------------------------------------------------------
# Evidence vocabularies
# ---------------------------------------------------------------------------

#: Page-title markers emitted by Cloudflare / Imperva / Akamai / PerimeterX interstitials.
CHALLENGE_TITLE_MARKERS: tuple[str, ...] = (
    "just a moment",
    "请稍候",
    "稍等",
    "attention required",
    "verify you are human",
    "verifying you are human",
    "checking your browser",
    "checking if the site connection is secure",
    "ddos-guard",
    "are you a robot",
    "are you a human",
    "security check",
    "human verification",
    "one more step",
    "bot verification",
    "access denied",
    "captcha",
    "unusual traffic",
)

#: URL markers for verification endpoints (Cloudflare `/cdn-cgi/`, hCaptcha, reCAPTCHA).
CHALLENGE_URL_MARKERS: tuple[str, ...] = (
    "/cdn-cgi/challenge-platform",
    "/cdn-cgi/l/chk_",
    "challenges.cloudflare.com",
    "__cf_chl",
    "/sorry/",
    "captcha",
    "turnstile",
    "/_Incapsula_Resource",
    "px-captcha",
)

#: Body-text markers. Body text survives title rewrites and is the strongest signal.
CHALLENGE_BODY_MARKERS: tuple[str, ...] = (
    "verify you are human",
    "verifying you are human",
    "checking your browser",
    "enable javascript and cookies to continue",
    "needs to review the security of your connection",
    "cf-browser-verification",
    "cf_chl_opt",
    "turnstile",
    "h-captcha",
    "g-recaptcha",
    "please complete the security check",
    "press and hold",
)

#: Institutional SSO / proxy walls. Not a bot check — the fix is "log in once".
SSO_URL_MARKERS: tuple[str, ...] = (
    "/idp/",
    "idp.",
    "shibboleth",
    "wayf",
    "carsi",
    "openathens",
    "/authorize",
    "/login",
    "/signin",
    "/sso/",
    "account.elsevier.com",
    "id.elsevier.com",
    "login.wiley.com",
    "sso.elsevier.com",
)

#: Paywall / "buy this article" markers (no verification exists; entitlement is absent).
#: Bare HTTP error titles: the server refused outright (IP block, geofence, WAF).
#: This is NOT a solvable challenge and NOT a paywall, so it gets its own kind.
HTTP_ERROR_TITLE_MARKERS: tuple[str, ...] = (
    "403 forbidden",
    "401 unauthorized",
    "406 not acceptable",
    "451 unavailable for legal reasons",
)

PAYWALL_BODY_MARKERS: tuple[str, ...] = (
    "get access to the full version",
    "purchase pdf",
    "buy article",
    "rent this article",
    "sign in to read the full article",
    "subscribe to view",
    "access through your institution",
)

ChallengeKind = Literal["none", "bot_check", "sso", "paywall", "http_error", "unknown"]

#: HTTP statuses that indicate transient throttling — worth an automatic backoff retry.
TRANSIENT_HTTP_STATUSES: frozenset[int] = frozenset({429, 500, 502, 503, 504})

#: HTTP statuses that mean "the server refuses automated clients"; a real browser may pass.
BROWSER_ONLY_HTTP_STATUSES: frozenset[int] = frozenset({401, 403, 406, 451})


@dataclass(frozen=True)
class ChallengeVerdict:
    """Structured classification of an observed page/response."""

    kind: ChallengeKind = "none"
    marker: str = ""
    detail: str = ""

    @property
    def is_blocked(self) -> bool:
        return self.kind != "none"

    @property
    def is_bot_check(self) -> bool:
        return self.kind == "bot_check"

    @property
    def needs_human(self) -> bool:
        """True when the block is not something an assisted click can clear.

        A bare `403 Forbidden` is an outright server refusal (IP block/geofence): no
        amount of waiting or clicking changes it, so it must not enter the retry queue
        as if it were a solvable challenge.
        """
        return self.kind in ("bot_check", "sso", "http_error")


def _first_match(haystack: str, markers: tuple[str, ...]) -> str | None:
    for m in markers:
        if m in haystack:
            return m
    return None


def detect_challenge(
    *,
    url: str | None = None,
    title: str | None = None,
    body_sample: str | None = None,
    http_status: int | None = None,
    extra_sso_domains: Iterable[str] | None = None,
) -> ChallengeVerdict:
    """Classify an observed page/response.

    Precedence is deliberate: a bot check outranks SSO (a Cloudflare interstitial in
    front of SAML must be solved *before* the login page is even reachable), and SSO
    outranks paywall (a logged-out user sees a paywall that is really an auth wall).
    """
    url_low = (url or "").lower()
    title_low = (title or "").lower()
    body_low = (body_sample or "").lower()

    # The HTML body carries the <title> text too, so title markers are valid body signals
    # (a raw HTTP response has no separate title field to inspect).
    marker = _first_match(body_low, CHALLENGE_BODY_MARKERS + CHALLENGE_TITLE_MARKERS)
    if marker:
        return ChallengeVerdict("bot_check", marker, f"Page body contains `{marker}`.")

    marker = _first_match(url_low, CHALLENGE_URL_MARKERS)
    if marker:
        return ChallengeVerdict("bot_check", marker, f"Page URL contains `{marker}`.")

    marker = _first_match(title_low, CHALLENGE_TITLE_MARKERS)
    if marker:
        return ChallengeVerdict("bot_check", marker, f"Page title contains `{marker}`.")

    marker = _first_match(title_low, HTTP_ERROR_TITLE_MARKERS)
    if marker:
        return ChallengeVerdict("http_error", marker, f"Server refused the request (`{marker}`).")

    if extra_sso_domains and url_low:
        try:
            url_host = urlsplit(url_low).netloc.split(":", 1)[0]
        except Exception:
            url_host = ""
        for raw_dom in extra_sso_domains:
            dom = str(raw_dom or "").strip().lower().rstrip(".")
            if dom and url_host and (url_host == dom or url_host.endswith(f".{dom}")):
                return ChallengeVerdict(
                    "sso",
                    dom,
                    f"Page host `{url_host}` matches configured institutional SSO domain `{dom}`.",
                )

    marker = _first_match(url_low, SSO_URL_MARKERS)
    if marker:
        return ChallengeVerdict("sso", marker, f"Page URL contains `{marker}`.")

    marker = _first_match(body_low, PAYWALL_BODY_MARKERS)
    if marker:
        return ChallengeVerdict("paywall", marker, f"Page body contains `{marker}`.")

    if http_status is not None and http_status in BROWSER_ONLY_HTTP_STATUSES:
        return ChallengeVerdict(
            "unknown",
            f"http_{http_status}",
            f"Server returned HTTP {http_status} to an automated client.",
        )

    return ChallengeVerdict("none")


# ---------------------------------------------------------------------------
# Assisted-solve planning
# ---------------------------------------------------------------------------

#: Relative (x, y) viewport fractions where embedded Turnstile/hCaptcha widgets render.
#: Cloudflare's managed challenge centres the widget; reCAPTCHA often sits slightly
#: lower-left of centre. Tried in order, stopping at the first that clears the wall.
_TURNSTILE_CLICK_POINTS: tuple[tuple[float, float], ...] = (
    (0.500, 0.480),
    (0.500, 0.620),
    (0.430, 0.500),
    (0.500, 0.360),
    (0.360, 0.430),
)


@dataclass(frozen=True)
class AssistPlan:
    """How hard to try before handing the tab back to the human."""

    #: Total seconds to keep the tab alive waiting for the challenge to clear.
    wait_seconds: float = 45.0
    #: Seconds between polls of title/URL/saved-file state.
    poll_seconds: float = 1.5
    #: Attempt coordinate clicks on the verification widget.
    click_widget: bool = True
    #: Seconds to wait after a click before polling again.
    click_settle_seconds: float = 3.5
    #: Relative click points, in order.
    click_points: tuple[tuple[float, float], ...] = _TURNSTILE_CLICK_POINTS
    #: Give the human this long once clicks are exhausted, before giving up.
    human_grace_seconds: float = 20.0

    def click_schedule(self) -> list[tuple[float, float]]:
        return list(self.click_points) if self.click_widget else []


DEFAULT_ASSIST_PLAN = AssistPlan()


def normalize_whitespace(text: str) -> str:
    """Collapse runs of whitespace so markers match across wrapped HTML."""
    return re.sub(r"\s+", " ", text or "").strip()
