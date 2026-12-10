"""Native macOS Chromium browser PDF saver (Microsoft Edge / Chrome / Brave / Arc).

Uses the user's running browser session (preserving institutional IP/CARSI cookies and
trusted browser profile) via native AppleScript `save tab as "only html"`, verifies
`%PDF-` magic bytes, strictly halts on login/paywall/CAPTCHA gates without bypassing,
and closes only the temporary tab it opened.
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
from get_paper.connectors.openalex import normalize_doi, normalize_pmcid
from get_paper.models import PaperRecord

APPLESCRIPT_CHROMIUM_BROWSERS: set[str] = {
    "microsoft edge",
    "google chrome",
    "brave browser",
    "chromium",
    "arc",
}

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

_SAVE_PDF_APPLESCRIPT_TEMPLATE = r"""
on run argv
  set targetUrl to item 1 of argv
  set outPdfPath to item 2 of argv
  set outHtmlPath to item 3 of argv
  set loadTimeoutSteps to (item 4 of argv) as integer
  set saveTimeoutSteps to (item 5 of argv) as integer

  tell application "__APP_NAME__"
    if (count of windows) = 0 then
      make new window
    end if
    tell window 1
      set prevIdx to active tab index
      set t to make new tab at end of tabs with properties {URL:targetUrl}
      repeat loadTimeoutSteps times
        delay 0.5
        if (loading of t) is false then exit repeat
      end repeat
      delay 2.5
      set finalUrl to URL of t
      set finalTitle to title of t

      save t in (POSIX file outPdfPath) as "only html"

      set prevSize to -1
      repeat saveTimeoutSteps times
        delay 0.5
        set curSize to -1
        try
          set curSize to (do shell script "stat -f%z " & quoted form of outHtmlPath & " 2>/dev/null || stat -f%z " & quoted form of outPdfPath & " 2>/dev/null || echo -1") as integer
        end try
        if curSize > 1000 and curSize = prevSize then exit repeat
        set prevSize to curSize
      end repeat

      close t
      try
        if prevIdx <= (count of tabs) then
          set active tab index to prevIdx
        end if
      end try
      return finalUrl & "|||" & finalTitle & "|||" & (prevSize as text)
    end tell
  end tell
end run
"""


@dataclass
class BrowserPDFAttempt:
    status: str  # saved | login_required | bot_check_blocked | not_pdf | unsupported | failed
    pdf_path: Path | None = None
    final_url: str | None = None
    final_title: str | None = None
    attempted_url: str | None = None
    note: str = ""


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
        elif doi.startswith("10.1016/"):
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


def _classify_non_pdf(final_url: str, final_title: str) -> tuple[str, str]:
    title_low = (final_title or "").lower()
    url_low = (final_url or "").lower()
    if any(m in title_low for m in BOT_CHECK_TITLE_MARKERS):
        return (
            "bot_check_blocked",
            f"Publisher page displayed a bot/CAPTCHA check (`{final_title}`); stopped without bypassing.",
        )
    if any(m in url_low for m in AUTH_REDIRECT_URL_MARKERS):
        return (
            "login_required",
            f"Publisher redirected to institutional login/SSO (`{final_url}`); sign in via browser first.",
        )
    return (
        "not_pdf",
        f"Browser loaded HTML rather than a PDF (final URL: {final_url}). Subscription login or manual click may be required.",
    )


def save_pdf_via_macos_browser(
    *,
    paper: PaperRecord,
    dest_pdf_path: Path,
    browser_app: str = "Microsoft Edge",
    load_timeout_seconds: float = 20.0,
    save_timeout_seconds: float = 15.0,
) -> BrowserPDFAttempt:
    """Attempt to save an entitled PDF via a running macOS Chromium browser without bypassing auth."""
    if not supports_native_browser_save(browser_app):
        return BrowserPDFAttempt(
            status="unsupported",
            note=(
                f"Native automated browser PDF save is supported on macOS for Chromium browsers "
                f"(Microsoft Edge, Google Chrome, Brave Browser, Arc, Chromium); got `{browser_app}` on `{sys.platform}`."
            ),
        )

    candidates = candidate_pdf_urls_for_paper(paper, allow_crossref_lookup=True)
    if not candidates:
        return BrowserPDFAttempt(
            status="failed",
            note="Paper has no DOI or OA URL to resolve a publisher PDF link.",
        )

    dest_pdf_path = dest_pdf_path.expanduser().resolve()
    dest_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    # Chromium `save ... as "only html"` writes `<stem>.html` even when target ends with `.pdf`
    alt_html_path = dest_pdf_path.with_suffix(".html")

    load_steps = max(4, int(load_timeout_seconds / 0.5))
    save_steps = max(4, int(save_timeout_seconds / 0.5))
    last_attempt: BrowserPDFAttempt | None = None

    for idx, url in enumerate(candidates):
        if idx > 0:
            time.sleep(1.0)
        for p in (dest_pdf_path, alt_html_path):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass

        script = _SAVE_PDF_APPLESCRIPT_TEMPLATE.replace("__APP_NAME__", browser_app.strip())
        try:
            proc = subprocess.run(
                [
                    "osascript",
                    "-e",
                    script,
                    url,
                    str(dest_pdf_path),
                    str(alt_html_path),
                    str(load_steps),
                    str(save_steps),
                ],
                capture_output=True,
                text=True,
                timeout=load_timeout_seconds + save_timeout_seconds + 20.0,
                check=False,
            )
        except subprocess.TimeoutExpired:
            last_attempt = BrowserPDFAttempt(
                status="failed",
                attempted_url=url,
                note=f"{browser_app} AppleScript timed out loading {url}.",
            )
            continue

        if proc.returncode != 0:
            stderr = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
            last_attempt = BrowserPDFAttempt(
                status="failed",
                attempted_url=url,
                note=f"{browser_app} automation error: {stderr}",
            )
            continue

        parts = (proc.stdout or "").strip().split("|||")
        final_url = parts[0] if len(parts) >= 1 else url
        final_title = parts[1] if len(parts) >= 2 else ""

        # Check saved file magic bytes (`%PDF-`) — Chromium writes raw PDF bytes into `.html` or `.pdf`
        saved_candidate: Path | None = None
        if _is_valid_pdf_file(dest_pdf_path):
            saved_candidate = dest_pdf_path
        elif _is_valid_pdf_file(alt_html_path):
            alt_html_path.replace(dest_pdf_path)
            saved_candidate = dest_pdf_path
        else:
            # Clean up any saved non-PDF HTML (e.g. paywall/login/error page)
            for p in (dest_pdf_path, alt_html_path):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass

        if saved_candidate is not None:
            size_kb = saved_candidate.stat().st_size // 1024
            return BrowserPDFAttempt(
                status="saved",
                pdf_path=saved_candidate,
                final_url=final_url,
                final_title=final_title,
                attempted_url=url,
                note=f"Saved entitled PDF via {browser_app} ({saved_candidate.name}, {size_kb} KB).",
            )

        status, note = _classify_non_pdf(final_url, final_title)
        last_attempt = BrowserPDFAttempt(
            status=status,
            final_url=final_url,
            final_title=final_title,
            attempted_url=url,
            note=note,
        )
        # Never retry another candidate if publisher showed a bot check or explicit SSO redirect
        if status in ("bot_check_blocked", "login_required"):
            return last_attempt

    return last_attempt or BrowserPDFAttempt(
        status="not_pdf",
        note=f"Could not save a valid PDF via {browser_app}.",
    )
