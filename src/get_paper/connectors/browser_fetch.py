"""Native macOS Chromium browser PDF saver (Microsoft Edge / Chrome / Brave / Arc).

Uses the user's running browser session (preserving institutional IP/CARSI cookies and
trusted browser profile) via native AppleScript, verifies `%PDF-` magic bytes, closes
only the temporary tab it opened, and never mutates the user's own tabs.

Challenge handling ("assist" mode)
----------------------------------
A Cloudflare / Imperva / hCaptcha interstitial used to abort the whole run. That wasted
every remaining candidate URL and produced a half-empty review. Instead, when a
verification wall is detected the tab is **kept alive** and polled while the CLI:

1. waits out the automatic JavaScript challenge (most clear in 3–10 s with no input);
2. optionally clicks the embedded verification widget at a few candidate coordinates;
3. re-checks for the PDF after each attempt, and saves it as soon as the wall clears;
4. only then falls back to leaving the tab open for the human.

Steps 1 and 3 are unconditional: the tab must stay alive, because re-navigating to a
challenge-protected URL issues a *fresh* challenge and can never converge.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx

from get_paper import __version__
from get_paper.connectors.elsevier import ELSEVIER_DOI_PREFIXES
from get_paper.connectors.openalex import normalize_doi, normalize_pmcid
from get_paper.connectors.verification import (
    DEFAULT_ASSIST_PLAN,
    AssistPlan,
    ChallengeVerdict,
    detect_challenge,
    normalize_whitespace,
)
from get_paper.institution import apply_institution_proxy
from get_paper.models import PaperRecord

APPLESCRIPT_CHROMIUM_BROWSERS: set[str] = {
    "microsoft edge",
    "google chrome",
    "brave browser",
    "chromium",
    "arc",
}

# Kept as module-level aliases for backwards compatibility with older callers/tests.
BOT_CHECK_TITLE_MARKERS: tuple[str, ...] = (
    "just a moment",
    "请稍候",
    "attention required",
    "verify you are human",
    "checking your browser",
    "access denied",
    "captcha",
    "are you a robot",
    "security check",
)

AUTH_REDIRECT_URL_MARKERS: tuple[str, ...] = (
    "/idp/",
    "idp.",
    "shibboleth",
    "wayf",
    "carsi",
    "openathens",
    "/authorize",
    "/login",
    "/signin",
    "account.elsevier.com",
    "id.elsevier.com",
)

# ---------------------------------------------------------------------------
# AppleScript
# ---------------------------------------------------------------------------

#: Opens one background tab and reports what it is showing, without closing it.
_OPEN_TAB_APPLESCRIPT = r"""
on run argv
  set targetUrl to item 1 of argv
  set loadTimeoutSteps to (item 2 of argv) as integer

  tell application "__APP_NAME__"
    if (count of windows) = 0 then
      make new window
    end if
    tell window 1
      set t to make new tab at end of tabs with properties {URL:targetUrl}
      repeat loadTimeoutSteps times
        delay 0.5
        if (loading of t) is false then exit repeat
      end repeat
      delay 1.5
      return (URL of t) & "|||" & (title of t) & "|||" & ((id of t) as text)
    end tell
  end tell
end run
"""

#: Reports the live state of a tab without touching the page.
_PROBE_TAB_APPLESCRIPT = r"""
on run argv
  set tabId to item 1 of argv
  set jsBody to "(function(){try{var b=document.body;return b?b.innerText:''}catch(e){return ''}})()"
  tell application "__APP_NAME__"
    tell window 1
      set found to missing value
      repeat with t in tabs
        if (id of t) as text is tabId then set found to t
      end repeat
      if found is missing value then return "__GONE__|||0|||0|||"
      set bodyText to ""
      try
        set bodyText to (execute found javascript jsBody) as text
      end try
      return (URL of found) & "|||" & (title of found) & "|||" & ((loading of found) as text) & "|||" & bodyText
    end tell
  end tell
end run
"""

#: JS-free probe: URL/title/loading only. Works without "Allow JavaScript from Apple Events",
#: which is OFF by default in Chrome/Edge — so challenge detection must not depend on it.
_PROBE_TAB_TITLE_ONLY_APPLESCRIPT = r"""
on run argv
  set tabId to item 1 of argv
  tell application "__APP_NAME__"
    tell window 1
      set found to missing value
      repeat with t in tabs
        if (id of t) as text is tabId then set found to t
      end repeat
      if found is missing value then return "__GONE__|||0|||0|||"
      return (URL of found) & "|||" & (title of found) & "|||" & ((loading of found) as text) & "|||"
    end tell
  end tell
end run
"""


def preflight_javascript_probe(browser_app: str) -> bool:
    """Return True when in-tab JavaScript execution is permitted.

    Chrome/Edge require a manual opt-in: View → Developer → "Allow JavaScript from Apple
    Events". Without it the driver degrades to URL/title-only detection.
    """
    script = (
        f'tell application "{browser_app.strip()}" to return '
        '(execute (tab 1 of window 1) javascript "1") as text'
    )
    ok, _ = _run_applescript(script, [], timeout=8.0)
    return ok


#: Clicks a viewport-relative fraction of the tab, then reports state again.
_CLICK_TAB_APPLESCRIPT = r"""
on run argv
  set tabId to item 1 of argv
  set fx to (item 2 of argv) as text
  set fy to (item 3 of argv) as text
  set jsHead to "(function(){var x=Math.round(window.innerWidth*"
  set jsMid to ");var y=Math.round(window.innerHeight*"
  set jsTail to ");var el=document.elementFromPoint(x,y);if(!el){return 'no-element';}var evs=['mouseover','mousedown','mouseup','click'];for(var i=0;i<evs.length;i++){el.dispatchEvent(new MouseEvent(evs[i],{bubbles:true,cancelable:true,clientX:x,clientY:y,view:window}));}return (el.tagName||'ok');})()"
  set jsBody to jsHead & fx & jsMid & fy & jsTail
  set jsProbe to "(function(){try{var b=document.body;return b?b.innerText:''}catch(e){return ''}})()"
  tell application "__APP_NAME__"
    tell window 1
      set found to missing value
      repeat with t in tabs
        if (id of t) as text is tabId then set found to t
      end repeat
      if found is missing value then return "__GONE__|||0|||0|||"
      set active tab index to (index of found)
      try
        execute found javascript jsBody
      end try
      delay 1.0
      set bodyText to ""
      try
        set bodyText to (execute found javascript jsProbe) as text
      end try
      return (URL of found) & "|||" & (title of found) & "|||" & ((loading of found) as text) & "|||" & bodyText
    end tell
  end tell
end run
"""

#: Closes a tab and restores the previously active tab index.
_CLOSE_TAB_APPLESCRIPT = r"""
on run argv
  set tabId to item 1 of argv
  tell application "__APP_NAME__"
    tell window 1
      set found to missing value
      repeat with t in tabs
        if (id of t) as text is tabId then set found to t
      end repeat
      if found is not missing value then close found
    end tell
  end tell
end run
"""

_SAVE_TAB_APPLESCRIPT = r"""
on run argv
  set tabId to item 1 of argv
  set outPath to item 2 of argv
  set outPath2 to item 3 of argv
  set saveTimeoutSteps to (item 4 of argv) as integer

  tell application "__APP_NAME__"
    tell window 1
      set found to missing value
      repeat with t in tabs
        if (id of t) as text is tabId then set found to t
      end repeat
      if found is missing value then return "__GONE__"
      try
        save found in (POSIX file outPath) as "only html"
      end try
      set prevSize to -1
      repeat saveTimeoutSteps times
        delay 0.4
        set curSize to -1
        try
          set curSize to (do shell script "stat -f%z " & quoted form of outPath2 & " 2>/dev/null || stat -f%z " & quoted form of outPath & " 2>/dev/null || echo -1") as integer
        end try
        if curSize > 1000 and curSize = prevSize then exit repeat
        set prevSize to curSize
      end repeat
      return (prevSize as text)
    end tell
  end tell
end run
"""


@dataclass
class BrowserPDFAttempt:
    status: str  # saved | login_required | bot_check_blocked | not_pdf | unsupported | failed | needs_human
    pdf_path: Path | None = None
    final_url: str | None = None
    final_title: str | None = None
    attempted_url: str | None = None
    note: str = ""
    #: True when the tab was intentionally left open for the human to finish.
    tab_left_open: bool = False
    #: Seconds spent inside the assisted challenge loop.
    assist_seconds: float = 0.0
    #: How the block was resolved, when it was: `auto_pass` | `clicked` | `human`.
    resolved_by: str = ""


def supports_native_browser_save(browser_app: str | None) -> bool:
    """Return True when macOS native Chromium AppleScript PDF saving is supported."""
    if sys.platform != "darwin" or not browser_app:
        return False
    return browser_app.strip().lower() in APPLESCRIPT_CHROMIUM_BROWSERS


CELL_PRESS_DOI_TOKENS: tuple[str, ...] = (
    "10.1016/j.cell.",
    "10.1016/j.neuron.",
    "10.1016/j.immuni.",
    "10.1016/j.molcel.",
    "10.1016/j.celrep.",
    "10.1016/j.cels.",
    "10.1016/j.crmeth.",
    "10.1016/j.stem.",
    "10.1016/j.ccell.",
    "10.1016/j.cmet.",
    "10.1016/j.chom.",
    "10.1016/j.devcel.",
    "10.1016/j.xgen.",
    "10.1016/j.cub.",
    "10.1016/j.ajhg.",
    "10.1016/j.chem.",
    "10.1016/j.medj.",
    "10.1016/j.isci.",
    "10.1016/j.patter.",
)


def format_elsevier_pii(raw_pii: str) -> tuple[str, str]:
    """Return `(compact_pii, hyphenated_pii)` e.g. `('S0092867426010779', 'S0092-8674(26)01077-9')`."""
    compact = re.sub(r"[^A-Za-z0-9]", "", raw_pii).upper()
    m = re.fullmatch(r"([SB])(\d{4})(\d{3}[0-9X])(\d{2})(\d{5})([0-9X])", compact)
    if m:
        hyphenated = f"{m.group(1)}{m.group(2)}-{m.group(3)}({m.group(4)}){m.group(5)}-{m.group(6)}"
        return compact, hyphenated
    return compact, raw_pii.strip()


def lookup_crossref_pdf_hints(doi: str) -> tuple[str | None, list[str]]:
    """Query official Crossref Works API for Elsevier/Cell PII (`alternative-id`) and PDF links."""
    norm = normalize_doi(doi)
    if not norm:
        return None, []
    try:
        with httpx.Client(
            headers={"User-Agent": f"get-paper/{__version__}"},
            timeout=10.0,
            follow_redirects=True,
        ) as client:
            resp = client.get(f"https://api.crossref.org/works/{quote(norm, safe='/')}")
            if resp.status_code != 200:
                return None, []
            msg = resp.json().get("message") or {}
    except Exception:
        return None, []

    pii: str | None = None
    for alt in msg.get("alternative-id") or []:
        s = str(alt).strip()
        if re.fullmatch(r"[SB][0-9A-Za-z\-()]{14,22}", s):
            pii = s
            break

    pdf_links: list[str] = []
    for link in msg.get("link") or []:
        url = str(link.get("URL") or "").strip()
        ctype = str(link.get("content-type") or "").lower()
        if url.startswith(("http://", "https://")) and (
            "pdf" in ctype or url.lower().endswith(".pdf") or "/doi/pdf/" in url.lower()
        ):
            pdf_links.append(url)
    return pii, pdf_links


def candidate_pdf_urls_for_paper(
    paper: PaperRecord,
    *,
    allow_crossref_lookup: bool = False,
) -> list[str]:
    """Build deterministic official publisher PDF URLs (no scraping or paywall bypass)."""
    urls: list[str] = []

    def _add(u: str | None) -> None:
        if u and u.startswith(("http://", "https://")) and u not in urls:
            urls.append(u)

    # 1. Explicit OA PDF URL from OpenAlex/PubMed when it looks like a direct PDF endpoint
    oa_url = (paper.oa_url or "").strip()
    if oa_url and any(
        tok in oa_url.lower()
        for tok in (".pdf", "/pdf/", "/article-pdf/", "/pdfdirect/", "type=printable", "showpdf")
    ):
        _add(oa_url)

    doi = normalize_doi(paper.get_identifier("doi"))
    if doi:
        suffix = doi.split("/", 1)[1] if "/" in doi else ""
        if doi.startswith("10.1038/") and suffix:
            _add(f"https://www.nature.com/articles/{suffix}.pdf")
        elif doi.startswith(("10.1007/", "10.1186/")):
            _add(f"https://link.springer.com/content/pdf/{doi}.pdf")
        elif doi.startswith("10.1126/"):
            _add(f"https://www.science.org/doi/pdf/{doi}")
        elif doi.startswith("10.64898/"):
            _add(f"https://www.biorxiv.org/content/{doi}v1.full.pdf")
        elif doi.startswith("10.1101/"):
            _add(f"https://www.biorxiv.org/content/{doi}v1.full.pdf")
            _add(f"https://www.medrxiv.org/content/{doi}v1.full.pdf")
        elif doi.startswith("10.48550/arxiv."):
            arxiv_id = doi.removeprefix("10.48550/arxiv.")
            _add(f"https://arxiv.org/pdf/{arxiv_id}.pdf")
        elif doi.startswith(("10.1002/", "10.1111/")):
            _add(f"https://onlinelibrary.wiley.com/doi/pdfdirect/{doi}")
        elif doi.startswith("10.1021/"):
            _add(f"https://pubs.acs.org/doi/pdf/{doi}")
        elif doi.startswith("10.1073/"):
            _add(f"https://www.pnas.org/doi/pdf/{doi}")
        elif doi.startswith("10.1371/"):
            _add(f"https://journals.plos.org/plosone/article/file?id={doi}&type=printable")
        elif doi.startswith(ELSEVIER_DOI_PREFIXES):
            pii_raw: str | None = None
            if oa_url:
                m_pii = re.search(
                    r"(?:/pii/|/pdf/|/article/|pii=)([SB][0-9A-Za-z\-()]{14,22})",
                    oa_url,
                    flags=re.IGNORECASE,
                )
                if m_pii:
                    pii_raw = m_pii.group(1)
            if not pii_raw and allow_crossref_lookup:
                pii_raw, cr_pdfs = lookup_crossref_pdf_hints(doi)
                for cr_u in cr_pdfs:
                    _add(cr_u)
            if pii_raw:
                compact_pii, hyph_pii = format_elsevier_pii(pii_raw)
                if doi.startswith("10.1016/j.cell."):
                    _add(f"https://www.cell.com/cell/pdf/{hyph_pii}.pdf")
                if any(doi.startswith(pref) for pref in CELL_PRESS_DOI_TOKENS):
                    _add(f"https://www.cell.com/action/showPdf?pii={hyph_pii}")
                _add(
                    f"https://www.sciencedirect.com/science/article/pii/{compact_pii}/pdfft?isDTMRedir=true&download=true"
                )
        elif not urls and allow_crossref_lookup:
            _, cr_pdfs = lookup_crossref_pdf_hints(doi)
            for cr_u in cr_pdfs:
                _add(cr_u)

    # PMC official PDF fallback when paper has a PMCID (after direct publisher PDFs)
    pmcid = normalize_pmcid(paper.get_identifier("pmcid"))
    if pmcid:
        _add(f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/pdf/")

    # Fallback: non-PDF oa_url if nothing more specific matched
    if not urls and oa_url:
        _add(oa_url)
    elif not urls and doi:
        _add(f"https://doi.org/{doi}")

    return urls


def _is_valid_pdf_file(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 1000:
            return False
        with path.open("rb") as fh:
            return fh.read(5) == b"%PDF-"
    except OSError:
        return False


def _classify_non_pdf(
    final_url: str,
    final_title: str,
    *,
    extra_sso_domains: list[str] | tuple[str, ...] | None = None,
) -> tuple[str, str]:
    """Classify a saved non-PDF page into a stable status + human-readable note."""
    verdict: ChallengeVerdict = detect_challenge(
        url=final_url, title=final_title, extra_sso_domains=extra_sso_domains
    )
    if verdict.is_bot_check:
        return (
            "bot_check_blocked",
            f"Publisher showed a bot check (`{final_title}`); marker `{verdict.marker}`.",
        )
    if verdict.kind == "sso":
        return (
            "login_required",
            f"Publisher redirected to institutional login/SSO (`{final_url}`); sign in once in the browser.",
        )
    if verdict.kind == "http_error":
        return (
            "ip_blocked",
            f"Server refused the request (`{verdict.marker}`) — likely an IP/geo/off-campus block; "
            "clicking cannot clear this. Use campus network/VPN or institutional proxy, then retry.",
        )
    if verdict.kind == "paywall":
        return (
            "not_pdf",
            f"Publisher shows a paywall (`{verdict.marker}`) rather than a PDF; no institutional entitlement.",
        )
    return (
        "not_pdf",
        f"Browser loaded HTML rather than a PDF (final URL: {final_url}).",
    )


# ---------------------------------------------------------------------------
# AppleScript driver
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TabState:
    url: str = ""
    title: str = ""
    loading: bool = False
    body_sample: str = ""

    @property
    def gone(self) -> bool:
        return self.url == "__GONE__"

    @property
    def verdict(self) -> ChallengeVerdict:
        return detect_challenge(url=self.url, title=self.title, body_sample=self.body_sample)


def _run_applescript(script: str, args: list[str], *, timeout: float = 60.0) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["osascript", "-e", script, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, "AppleScript timed out"
    except OSError as exc:
        return False, f"AppleScript could not run: {exc}"
    if proc.returncode != 0:
        return False, (proc.stderr or "").strip() or f"exit code {proc.returncode}"
    return True, (proc.stdout or "").strip()


def _parse_state(raw: str) -> TabState:
    parts = raw.split("|||", 3)
    url = parts[0] if len(parts) >= 1 else ""
    title = parts[1] if len(parts) >= 2 else ""
    loading_raw = parts[2] if len(parts) >= 3 else "false"
    body = parts[3] if len(parts) >= 4 else ""
    return TabState(
        url=url,
        title=title,
        loading=loading_raw.strip().lower() == "true",
        body_sample=normalize_whitespace(body)[:4000],
    )


#: macOS error codes meaning "the OS, not the page, refused automation".
_AUTOMATION_PERMISSION_CODES: tuple[str, ...] = ("-10004", "-1743", "-600")


def _explain_automation_error(raw: str) -> str:
    """Turn an opaque AppleScript failure into an actionable instruction."""
    text = (raw or "").strip()
    if any(code in text for code in _AUTOMATION_PERMISSION_CODES):
        return (
            f"{text} — macOS blocked automation. Grant automation permission in "
            "System Settings → Privacy & Security → Automation (and Accessibility) for the "
            "app running get-paper, then retry. Workaround: run `get-paper gaps open`, download "
            "the PDF in the browser, then `get-paper fetch --source local_pdf --pdfs-dir ~/Downloads`."
        )
    return text


def _open_tab(browser_app: str, url: str, *, load_timeout_seconds: float) -> tuple[bool, str, str]:
    """Open a background tab; return `(ok, raw_state, tab_id)`.

    Tabs are addressed by AppleScript `id` (a stable per-tab identifier), never by index:
    an index shifts whenever any tab is opened or closed, which silently probed or saved
    the wrong tab in earlier revisions.
    """
    steps = max(4, int(load_timeout_seconds / 0.5))
    script = _OPEN_TAB_APPLESCRIPT.replace("__APP_NAME__", browser_app.strip())
    ok, out = _run_applescript(script, [url, str(steps)], timeout=load_timeout_seconds + 30.0)
    if not ok:
        return False, _explain_automation_error(out), ""
    parts = out.split("|||")
    tab_id = parts[2].strip() if len(parts) >= 3 else ""
    if not tab_id:
        return False, "Browser did not report a tab id for the new tab.", ""
    return True, out, tab_id


def _probe_tab(browser_app: str, tab_id: str, *, timeout: float = 15.0) -> TabState | None:
    """Read live tab state, preferring the JS probe and degrading to URL/title.

    Chrome and Edge ship with "Allow JavaScript from Apple Events" disabled, so requiring it
    would silently disable challenge detection for most users. The JS-free probe still yields
    the title, which is where Cloudflare/Imperva put their marker.
    """
    script = _PROBE_TAB_APPLESCRIPT.replace("__APP_NAME__", browser_app.strip())
    ok, out = _run_applescript(script, [tab_id], timeout=timeout)
    if ok:
        return _parse_state(out)

    fallback = _PROBE_TAB_TITLE_ONLY_APPLESCRIPT.replace("__APP_NAME__", browser_app.strip())
    ok2, out2 = _run_applescript(fallback, [tab_id], timeout=timeout)
    if not ok2:
        return None
    state = _parse_state(out2)
    return state


def _click_tab(
    browser_app: str, tab_id: str, fx: float, fy: float, *, timeout: float = 20.0
) -> TabState | None:
    script = _CLICK_TAB_APPLESCRIPT.replace("__APP_NAME__", browser_app.strip())
    ok, out = _run_applescript(script, [tab_id, f"{fx:.4f}", f"{fy:.4f}"], timeout=timeout)
    if not ok:
        return None
    return _parse_state(out)


def _close_tab(browser_app: str, tab_id: str) -> None:
    """Close exactly this tab. No index bookkeeping: the id identifies one tab, always."""
    script = _CLOSE_TAB_APPLESCRIPT.replace("__APP_NAME__", browser_app.strip())
    _run_applescript(script, [tab_id], timeout=15.0)


@dataclass(frozen=True)
class SaveResult:
    """Outcome of saving a tab: whether a real PDF landed, plus page text when it did not."""

    saved: bool = False
    page_sample: str = ""
    gone: bool = False


#: Cap on how much saved HTML we read for classification (challenge markers sit in <head>).
_MAX_HTML_SAMPLE = 20000


def _read_html_sample(path: Path) -> str:
    try:
        if not path.is_file():
            return ""
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return normalize_whitespace(fh.read(_MAX_HTML_SAMPLE))
    except OSError:
        return ""


def _save_tab(
    browser_app: str,
    tab_id: str,
    dest_pdf: Path,
    alt_html: Path,
    *,
    save_timeout_seconds: float,
) -> SaveResult:
    """Save the live tab; keep page text when the payload is not a PDF.

    The saved HTML is the strongest evidence available: a Cloudflare interstitial keeps
    `<title>Just a moment...</title>` in the head even when the tab title already advanced
    to the redirect target. Discarding it (as an earlier revision did) made every silent
    challenge look like a plain `not_pdf`.
    """
    steps = max(4, int(save_timeout_seconds / 0.4))
    script = _SAVE_TAB_APPLESCRIPT.replace("__APP_NAME__", browser_app.strip())
    ok, out = _run_applescript(
        script,
        [tab_id, str(dest_pdf), str(alt_html), str(steps)],
        timeout=save_timeout_seconds + 20.0,
    )
    if not ok:
        return SaveResult(gone="__GONE__" in (out or ""))

    if _is_valid_pdf_file(dest_pdf):
        return SaveResult(saved=True)
    if _is_valid_pdf_file(alt_html):
        alt_html.replace(dest_pdf)
        return SaveResult(saved=True)

    # Read the evidence before deleting the (non-PDF) payload.
    sample = _read_html_sample(alt_html) or _read_html_sample(dest_pdf)
    for p in (dest_pdf, alt_html):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
    return SaveResult(saved=False, page_sample=sample)


# ---------------------------------------------------------------------------
# Assisted challenge resolution
# ---------------------------------------------------------------------------


def resolve_challenge_in_tab(
    *,
    browser_app: str,
    tab_id: str,
    dest_pdf_path: Path,
    plan: AssistPlan | None = None,
    allow_click: bool = True,
    on_progress: object | None = None,
    extra_sso_domains: list[str] | tuple[str, ...] | None = None,
) -> tuple[bool, TabState | None, str, float]:
    """Keep the tab alive and try to clear a verification wall, saving the PDF when it clears.

    Returns `(saved, last_state, resolved_by, elapsed_seconds)` where `resolved_by` is one of
    `auto_pass` (wall cleared by itself), `clicked` (a widget click cleared it), or `""`.
    """
    plan = plan or DEFAULT_ASSIST_PLAN
    dest_pdf_path = dest_pdf_path.expanduser().resolve()
    alt_html = dest_pdf_path.with_suffix(".html")
    started = time.monotonic()
    deadline = started + plan.wait_seconds
    click_schedule = plan.click_schedule() if allow_click else []
    click_idx = 0
    last_click_at = 0.0
    wall_cleared_at: float | None = None
    state: TabState | None = None

    while time.monotonic() < deadline:
        state = _probe_tab(browser_app, tab_id)
        if state is None:
            # GUI scripting unavailable: fall back to a passive wait, then try to save.
            time.sleep(plan.poll_seconds)
            res = _save_tab(
                browser_app,
                tab_id,
                dest_pdf_path,
                alt_html,
                save_timeout_seconds=12.0,
            )
            if res.saved:
                return True, state, "auto_pass", time.monotonic() - started
            if res.page_sample:
                # The saved page is authoritative: it may reveal a wall that the tab
                # title already hid behind a redirect.
                sample_verdict = detect_challenge(body_sample=res.page_sample)
                if sample_verdict.is_bot_check:
                    state = TabState(body_sample=res.page_sample)
            continue

        if state.gone:
            break

        verdict = detect_challenge(
            url=state.url,
            title=state.title,
            body_sample=state.body_sample,
            extra_sso_domains=extra_sso_domains,
        )
        # The wall is gone: save immediately, before the page can re-challenge.
        if not verdict.is_bot_check:
            resolved = "clicked" if click_idx > 0 else "auto_pass"
            save = _save_tab(
                browser_app,
                tab_id,
                dest_pdf_path,
                alt_html,
                save_timeout_seconds=12.0,
            )
            if save.saved:
                return True, state, resolved, time.monotonic() - started

            # The wall is gone but the page is not a PDF. Reaching here is a *success* for
            # the challenge layer and must be reported as such: the remaining obstacle is
            # entitlement, not verification. Classify the now-visible page and stop instead
            # of idling until the deadline.
            if verdict.kind in ("sso", "paywall", "http_error"):
                return False, state, resolved, time.monotonic() - started
            settled = detect_challenge(
                url=state.url,
                title=state.title,
                body_sample=save.page_sample,
                extra_sso_domains=extra_sso_domains,
            )
            if settled.kind in ("sso", "paywall", "http_error"):
                return False, state, resolved, time.monotonic() - started

            # Page may still be settling (rendered PDF player, client-side redirect).
            if wall_cleared_at is None:
                wall_cleared_at = time.monotonic()
            elif time.monotonic() - wall_cleared_at >= plan.click_settle_seconds:
                return False, state, resolved, time.monotonic() - started
            time.sleep(plan.poll_seconds)
            continue
        wall_cleared_at = None

        # Still challenged. Space out widget clicks across the wait window.
        now = time.monotonic()
        if click_idx < len(click_schedule) and now - last_click_at >= plan.click_settle_seconds:
            fx, fy = click_schedule[click_idx]
            click_idx += 1
            last_click_at = now
            clicked_state = _click_tab(browser_app, tab_id, fx, fy)
            if clicked_state is not None:
                state = clicked_state
                if (
                    not state.verdict.is_bot_check
                    and _save_tab(
                        browser_app,
                        tab_id,
                        dest_pdf_path,
                        alt_html,
                        save_timeout_seconds=12.0,
                    ).saved
                ):
                    return True, state, "clicked", time.monotonic() - started
            continue

        time.sleep(plan.poll_seconds)

    return False, state, "", time.monotonic() - started


def save_pdf_via_assisted_browser(
    *,
    paper: PaperRecord,
    dest_pdf_path: Path,
    browser_app: str = "Microsoft Edge",
    load_timeout_seconds: float = 20.0,
    save_timeout_seconds: float = 15.0,
    plan: AssistPlan | None = None,
    allow_click: bool = True,
    keep_tab_on_failure: bool = True,
    extra_sso_domains: list[str] | tuple[str, ...] | None = None,
    proxy_url_template: str | None = None,
) -> list[BrowserPDFAttempt]:
    """Try each official PDF URL, resolving verification walls in place.

    Returns every attempt in order so the caller can persist a challenge queue entry for
    whichever URLs still need a human.
    """
    if not supports_native_browser_save(browser_app):
        return [
            BrowserPDFAttempt(
                status="unsupported",
                note=(
                    "Native automated browser PDF save is supported on macOS for Chromium browsers "
                    f"(Microsoft Edge, Google Chrome, Brave Browser, Arc, Chromium); got `{browser_app}` on `{sys.platform}`."
                ),
            )
        ]

    raw_candidates = candidate_pdf_urls_for_paper(paper, allow_crossref_lookup=True)
    candidates = [apply_institution_proxy(u, proxy_url_template) for u in raw_candidates]
    if not candidates:
        return [
            BrowserPDFAttempt(
                status="failed",
                note="Paper has no DOI or OA URL to resolve a publisher PDF link.",
            )
        ]

    dest_pdf_path = dest_pdf_path.expanduser().resolve()
    dest_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    alt_html_path = dest_pdf_path.with_suffix(".html")
    attempts: list[BrowserPDFAttempt] = []

    for url in candidates:
        ok, raw, tab_id = _open_tab(browser_app, url, load_timeout_seconds=load_timeout_seconds)
        if not ok:
            attempts.append(
                BrowserPDFAttempt(
                    status="failed",
                    attempted_url=url,
                    note=f"{browser_app} automation error: {raw}",
                )
            )
            continue

        state = _parse_state(raw)
        for p in (dest_pdf_path, alt_html_path):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass

        # Straight shot: the tab already holds a PDF (or a fetchable page).
        first_save = _save_tab(
            browser_app,
            tab_id,
            dest_pdf_path,
            alt_html_path,
            save_timeout_seconds=save_timeout_seconds,
        )
        if first_save.saved:
            _close_tab(browser_app, tab_id)
            size_kb = dest_pdf_path.stat().st_size // 1024
            attempts.append(
                BrowserPDFAttempt(
                    status="saved",
                    pdf_path=dest_pdf_path,
                    final_url=state.url,
                    final_title=state.title,
                    attempted_url=url,
                    note=f"Saved PDF via {browser_app} ({dest_pdf_path.name}, {size_kb} KB).",
                )
            )
            return attempts

        verdict = detect_challenge(
            url=state.url,
            title=state.title,
            body_sample=first_save.page_sample,
            extra_sso_domains=extra_sso_domains,
        )
        if verdict.kind in ("sso", "paywall", "http_error"):
            _close_tab(browser_app, tab_id)
            if verdict.kind == "sso":
                status = "login_required"
                note = (
                    f"Publisher requires institutional login (`{verdict.marker}`); "
                    f"sign in once in {browser_app}."
                )
            elif verdict.kind == "http_error":
                status = "ip_blocked"
                note = (
                    f"Server refused the request (`{verdict.marker}`) — an IP/geo/off-campus block, "
                    "not a solvable challenge. Use the campus network or institutional proxy, then retry."
                )
            else:
                status = "not_pdf"
                note = (
                    f"Publisher shows a paywall (`{verdict.marker}`); no institutional entitlement."
                )
            attempts.append(
                BrowserPDFAttempt(
                    status=status,
                    final_url=state.url,
                    final_title=state.title,
                    attempted_url=url,
                    note=note,
                )
            )
            return attempts

        # A verification wall (or an ambiguous non-PDF page): keep the tab alive and assist.
        saved, final_state, resolved_by, elapsed = resolve_challenge_in_tab(
            browser_app=browser_app,
            tab_id=tab_id,
            dest_pdf_path=dest_pdf_path,
            plan=plan,
            allow_click=allow_click,
            extra_sso_domains=extra_sso_domains,
        )

        if saved:
            _close_tab(browser_app, tab_id)
            size_kb = dest_pdf_path.stat().st_size // 1024
            attempts.append(
                BrowserPDFAttempt(
                    status="saved",
                    pdf_path=dest_pdf_path,
                    final_url=(final_state.url if final_state else state.url),
                    final_title=(final_state.title if final_state else state.title),
                    attempted_url=url,
                    note=(
                        f"Verification resolved ({resolved_by}) and PDF saved via {browser_app} "
                        f"({dest_pdf_path.name}, {size_kb} KB) in {elapsed:.0f}s."
                    ),
                    assist_seconds=elapsed,
                    resolved_by=resolved_by,
                )
            )
            return attempts

        status, note = _classify_non_pdf(
            final_state.url if final_state else state.url,
            final_state.title if final_state else state.title,
            extra_sso_domains=extra_sso_domains,
        )
        if resolved_by:
            # The verification wall was cleared, so the challenge layer did its job. If the
            # page is still not a PDF, the remaining obstacle is entitlement (subscription or
            # institutional login) — reporting `not_pdf` would wrongly imply the wall failed.
            note = f"Verification cleared ({resolved_by} in {elapsed:.0f}s), but {note}"
            if status == "not_pdf":
                status = "login_required"
        if status == "bot_check_blocked":
            note = (
                f"Verification wall did not clear within {elapsed:.0f}s "
                f"(clicks attempted={0 if not allow_click else len(DEFAULT_ASSIST_PLAN.click_schedule())}); "
                "tab left open for the human."
            )
            if not keep_tab_on_failure:
                _close_tab(browser_app, tab_id)
            attempts.append(
                BrowserPDFAttempt(
                    status="needs_human",
                    final_url=(final_state.url if final_state else state.url),
                    final_title=(final_state.title if final_state else state.title),
                    attempted_url=url,
                    note=note,
                    tab_left_open=keep_tab_on_failure,
                    assist_seconds=elapsed,
                    resolved_by=resolved_by,
                )
            )
            return attempts

        _close_tab(browser_app, tab_id)
        attempts.append(
            BrowserPDFAttempt(
                status=status,
                final_url=(final_state.url if final_state else state.url),
                final_title=(final_state.title if final_state else state.title),
                attempted_url=url,
                note=note,
                assist_seconds=elapsed,
                resolved_by=resolved_by,
            )
        )

    return attempts


def save_pdf_via_macos_browser(
    *,
    paper: PaperRecord,
    dest_pdf_path: Path,
    browser_app: str = "Microsoft Edge",
    load_timeout_seconds: float = 20.0,
    save_timeout_seconds: float = 15.0,
    plan: AssistPlan | None = None,
    allow_click: bool = True,
    keep_tab_on_failure: bool = True,
) -> BrowserPDFAttempt:
    """Backwards-compatible single-attempt wrapper around `save_pdf_via_assisted_browser`."""
    attempts = save_pdf_via_assisted_browser(
        paper=paper,
        dest_pdf_path=dest_pdf_path,
        browser_app=browser_app,
        load_timeout_seconds=load_timeout_seconds,
        save_timeout_seconds=save_timeout_seconds,
        plan=plan,
        allow_click=allow_click,
        keep_tab_on_failure=keep_tab_on_failure,
    )
    if not attempts:
        return BrowserPDFAttempt(status="not_pdf", note="No candidate URL was attempted.")
    for a in attempts:
        if a.status == "saved":
            return a
    return attempts[-1]
