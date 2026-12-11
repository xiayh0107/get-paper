"""Tests for human-verification detection, assisted resolution, and the verification queue."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from get_paper.cli.app import app
from get_paper.connectors import browser_fetch as bf
from get_paper.connectors import fulltext as ft_mod
from get_paper.connectors.verification import (
    AssistPlan,
    detect_challenge,
    normalize_whitespace,
)
from get_paper.db.repository import Repository
from get_paper.models import Identifier, PaperRecord
from get_paper.user_config import USER_CONFIG_ENV_VAR

runner = CliRunner()


# ---------------------------------------------------------------------------
# Challenge detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "kind"),
    [
        ({"title": "Just a moment..."}, "bot_check"),
        ({"title": "请稍候..."}, "bot_check"),
        ({"title": "Checking your browser before accessing"}, "bot_check"),
        ({"url": "https://x.org/cdn-cgi/challenge-platform/h/b"}, "bot_check"),
        (
            {"body_sample": "Please verify you are human by completing the action below."},
            "bot_check",
        ),
        ({"body_sample": "Enable JavaScript and cookies to continue"}, "bot_check"),
        ({"url": "https://idp.example.edu/idp/shibboleth"}, "sso"),
        ({"body_sample": "Sign in to read the full article"}, "paywall"),
        ({"title": "403 Forbidden"}, "http_error"),
        ({"title": "401 Unauthorized"}, "http_error"),
        ({"url": "https://www.nature.com/articles/s41592-025-02748-6.pdf"}, "none"),
        ({"title": "Nature Methods - Article"}, "none"),
    ],
)
def test_detect_challenge_classification(kwargs: dict[str, str], kind: str) -> None:
    assert detect_challenge(**kwargs).kind == kind


def test_detect_challenge_precedence_bot_check_beats_sso() -> None:
    """A Cloudflare interstitial in front of SAML must be reported as a bot check."""
    v = detect_challenge(
        url="https://idp.example.edu/idp/shibboleth",
        title="Just a moment...",
    )
    assert v.kind == "bot_check"
    assert v.is_blocked and v.needs_human


def test_detect_challenge_http_status_only_flags_browser_only_codes() -> None:
    assert detect_challenge(http_status=403).kind == "unknown"
    assert detect_challenge(http_status=200).kind == "none"


def test_normalize_whitespace_collapses_marker_across_linebreaks() -> None:
    raw = "Please   verify you\n are human"
    assert "verify you are human" in normalize_whitespace(raw)


# ---------------------------------------------------------------------------
# Assisted resolution loop
# ---------------------------------------------------------------------------


def _write_pdf(path: Path) -> None:
    # A valid `%PDF-` payload above the 1000-byte floor the validator enforces.
    path.write_bytes(b"%PDF-1.7\n" + b"0" * 1200)


def test_resolve_challenge_saves_pdf_after_wall_clears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tab must stay alive: once the wall clears, the PDF is saved without re-navigation."""
    dest = tmp_path / "out.pdf"
    probes = iter(
        [
            bf.TabState(url="https://x.org/a", title="Just a moment...", body_sample=""),
            bf.TabState(url="https://x.org/a", title="Just a moment...", body_sample=""),
            bf.TabState(url="https://x.org/a", title="Article", body_sample=""),
        ]
    )

    def fake_probe(*_a, **_k):
        return next(probes, bf.TabState(url="https://x.org/a", title="Article"))

    saved: list[Path] = []

    def fake_save(_app, _idx, pdf_path, _alt, **_k):
        _write_pdf(pdf_path)
        saved.append(pdf_path)
        return bf.SaveResult(saved=True)

    monkeypatch.setattr(bf, "_probe_tab", fake_probe)
    monkeypatch.setattr(bf, "_click_tab", lambda *a, **k: None)
    monkeypatch.setattr(bf, "_save_tab", fake_save)

    ok, state, resolved_by, _elapsed = bf.resolve_challenge_in_tab(
        browser_app="Microsoft Edge",
        tab_id="TABID1",
        dest_pdf_path=dest,
        plan=AssistPlan(wait_seconds=5.0, poll_seconds=0.0, click_widget=False),
    )
    assert ok is True
    assert resolved_by == "auto_pass"
    assert state is not None and state.title == "Article"
    assert saved == [dest.resolve()]


def test_resolve_challenge_click_records_resolved_by(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A widget click that clears the wall is attributed to `clicked`."""
    dest = tmp_path / "out.pdf"
    state_box = {"n": 0}

    def fake_probe(*_a, **_k):
        state_box["n"] += 1
        return bf.TabState(url="https://x.org/a", title="Just a moment...")

    def fake_click(*_a, **_k):
        return bf.TabState(url="https://x.org/a", title="Article")

    def fake_save(_app, _idx, pdf_path, _alt, **_k):
        _write_pdf(pdf_path)
        return bf.SaveResult(saved=True)

    monkeypatch.setattr(bf, "_probe_tab", fake_probe)
    monkeypatch.setattr(bf, "_click_tab", fake_click)
    monkeypatch.setattr(bf, "_save_tab", fake_save)

    ok, _state, resolved_by, _ = bf.resolve_challenge_in_tab(
        browser_app="Microsoft Edge",
        tab_id="TABID1",
        dest_pdf_path=dest,
        plan=AssistPlan(
            wait_seconds=5.0,
            poll_seconds=0.0,
            click_settle_seconds=0.0,
            click_points=((0.5, 0.5),),
        ),
    )
    assert ok is True
    assert resolved_by == "clicked"


def test_resolve_challenge_returns_unsaved_when_wall_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = tmp_path / "out.pdf"
    monkeypatch.setattr(
        bf,
        "_probe_tab",
        lambda *a, **k: bf.TabState(url="https://x.org/a", title="Just a moment..."),
    )
    monkeypatch.setattr(bf, "_save_tab", lambda *a, **k: bf.SaveResult(saved=False))
    monkeypatch.setattr(bf, "_click_tab", lambda *a, **k: None)

    ok, state, resolved_by, elapsed = bf.resolve_challenge_in_tab(
        browser_app="Microsoft Edge",
        tab_id="TABID1",
        dest_pdf_path=dest,
        plan=AssistPlan(wait_seconds=0.2, poll_seconds=0.05, click_widget=False),
    )
    assert ok is False
    assert resolved_by == ""
    assert state is not None and state.verdict.is_bot_check
    assert elapsed >= 0


def test_save_pdf_via_assisted_browser_leaves_tab_open_and_needs_human(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A persistent wall yields `needs_human`, and the tab is not closed by default."""
    paper = PaperRecord(
        id="doi:10.1/x",
        title="T",
        identifiers=[Identifier(id_type="doi", id_value="10.1038/abc", source="openalex")],
    )
    closed: list[int] = []

    monkeypatch.setattr(bf, "supports_native_browser_save", lambda _app: True)
    monkeypatch.setattr(
        bf,
        "_open_tab",
        lambda *a, **k: (
            True,
            "https://www.nature.com/articles/abc.pdf|||Just a moment...|||TABID1",
            "TABID1",
        ),
    )
    monkeypatch.setattr(bf, "_save_tab", lambda *a, **k: bf.SaveResult(saved=False))
    monkeypatch.setattr(
        bf,
        "_probe_tab",
        lambda *a, **k: bf.TabState(
            url="https://www.nature.com/articles/abc.pdf", title="Just a moment..."
        ),
    )
    monkeypatch.setattr(bf, "_click_tab", lambda *a, **k: None)
    monkeypatch.setattr(bf, "_close_tab", lambda _app, tid: closed.append(tid))
    monkeypatch.setattr(
        bf,
        "candidate_pdf_urls_for_paper",
        lambda *a, **k: ["https://www.nature.com/articles/abc.pdf"],
    )

    attempts = bf.save_pdf_via_assisted_browser(
        paper=paper,
        dest_pdf_path=tmp_path / "x.pdf",
        browser_app="Microsoft Edge",
        plan=AssistPlan(wait_seconds=0.2, poll_seconds=0.05, click_widget=False),
    )
    assert attempts[-1].status == "needs_human"
    assert attempts[-1].tab_left_open is True
    assert closed == []


def test_save_pdf_via_assisted_browser_saves_directly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paper = PaperRecord(
        id="doi:10.1/y",
        title="T",
        identifiers=[Identifier(id_type="doi", id_value="10.1038/abc", source="openalex")],
    )
    dest = tmp_path / "x.pdf"

    monkeypatch.setattr(bf, "supports_native_browser_save", lambda _app: True)
    monkeypatch.setattr(
        bf,
        "_open_tab",
        lambda *a, **k: (
            True,
            "https://www.nature.com/articles/abc.pdf|||Just a moment...|||TABID1",
            "TABID1",
        ),
    )

    def fake_save(_app, _idx, pdf_path, _alt, **_k):
        _write_pdf(pdf_path)
        return bf.SaveResult(saved=True)

    monkeypatch.setattr(bf, "_save_tab", fake_save)
    monkeypatch.setattr(bf, "_close_tab", lambda *a, **k: None)
    monkeypatch.setattr(
        bf,
        "candidate_pdf_urls_for_paper",
        lambda *a, **k: ["https://www.nature.com/articles/abc.pdf"],
    )

    attempts = bf.save_pdf_via_assisted_browser(
        paper=paper, dest_pdf_path=dest, browser_app="Microsoft Edge"
    )
    assert attempts[-1].status == "saved"
    assert attempts[-1].pdf_path == dest


# ---------------------------------------------------------------------------
# Retry behaviour on 403 / 429
# ---------------------------------------------------------------------------


def test_http_get_with_retry_backs_off_then_succeeds() -> None:
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(429, headers={"retry-after": "0"})
        return httpx.Response(200, content=b"ok")

    waits: list[float] = []
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        resp, err = ft_mod.http_get_with_retry(client, "https://x.org/a", sleep=waits.append)

    assert resp is not None and resp.status_code == 200
    assert err == ""
    assert calls["n"] == 3
    assert len(waits) == 2


def test_http_get_with_retry_returns_last_response_when_still_throttled() -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(429))) as client:
        resp, _ = ft_mod.http_get_with_retry(
            client, "https://x.org/a", attempts=2, sleep=lambda _s: None
        )
    assert resp is not None and resp.status_code == 429


def test_fetch_openalex_oa_url_flags_verification_wall() -> None:
    paper = PaperRecord(id="doi:10.1/z", title="T", is_oa=True, oa_url="https://x.org/paper.pdf")

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Just a moment...")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = ft_mod.fetch_openalex_oa_url(paper, client=client)

    assert result.status == "entitlement_denied"
    assert result.challenge_kind == "bot_check"


# ---------------------------------------------------------------------------
# Verification queue + CLI
# ---------------------------------------------------------------------------


def test_verification_queue_enqueue_and_clear(tmp_path: Path) -> None:
    with Repository.for_project(tmp_path) as repo:
        paper = PaperRecord(
            id="doi:10.1/q",
            title="Queued paper",
            identifiers=[Identifier(id_type="doi", id_value="10.1/q", source="openalex")],
        )
        pid, _, _ = repo.upsert_paper(paper)
        repo.enqueue_verification(
            paper_id=pid,
            citekey="queued2024paper",
            doi="10.1/q",
            attempted_url="https://x.org/a",
            candidate_urls=["https://x.org/a"],
            reason="Just a moment...",
        )
        repo.enqueue_verification(
            paper_id=pid,
            citekey="queued2024paper",
            doi="10.1/q",
            attempted_url="https://x.org/a",
            candidate_urls=["https://x.org/a"],
            reason="Just a moment again",
        )
        entries = repo.list_verification_queue()
        assert len(entries) == 1
        assert entries[0]["attempts"] == 2
        assert entries[0]["reason"] == "Just a moment again"

        assert repo.clear_verification_queue_for_paper(pid) == 1
        assert repo.list_verification_queue() == []


def test_gaps_verify_and_resume_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))
    for var in ("GET_PAPER_BROWSER_MODE", "GET_PAPER_BROWSER_APP", "GET_PAPER_DOWNLOADS_DIR"):
        monkeypatch.delenv(var, raising=False)

    proj = tmp_path / "vproj"
    assert runner.invoke(app, ["init", str(proj), "--project", "vproj", "--json"]).exit_code == 0

    with Repository.for_project(proj) as repo:
        paper = PaperRecord(
            id="doi:10.1093/bioinformatics/btag102",
            title="Blocked paper",
            identifiers=[
                Identifier(
                    id_type="doi", id_value="10.1093/bioinformatics/btag102", source="openalex"
                )
            ],
        )
        pid, _, _ = repo.upsert_paper(paper)
        repo.enqueue_verification(
            paper_id=pid,
            citekey="blocked2026paper",
            doi="10.1093/bioinformatics/btag102",
            attempted_url="https://academic.oup.com/x",
            candidate_urls=["https://academic.oup.com/x"],
            reason="Just a moment...",
        )

    res = runner.invoke(app, ["gaps", "verify", "--project-dir", str(proj), "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["count"] == 1
    assert payload["items"][0]["citekey"] == "blocked2026paper"

    # `resume` hard-fails early on an unsupported browser/platform rather than silently doing nothing.
    res_resume = runner.invoke(
        app, ["gaps", "resume", "--project-dir", str(proj), "--browser", "Safari", "--json"]
    )
    assert res_resume.exit_code == 2


# ---------------------------------------------------------------------------
# AppleScript templates must actually compile on macOS
# ---------------------------------------------------------------------------


APPLE_SCRIPT_TEMPLATES = (
    "_OPEN_TAB_APPLESCRIPT",
    "_PROBE_TAB_APPLESCRIPT",
    "_PROBE_TAB_TITLE_ONLY_APPLESCRIPT",
    "_CLICK_TAB_APPLESCRIPT",
    "_CLOSE_TAB_APPLESCRIPT",
    "_SAVE_TAB_APPLESCRIPT",
)


@pytest.mark.skipif(sys.platform != "darwin", reason="AppleScript only compiles on macOS")
@pytest.mark.parametrize("attr", APPLE_SCRIPT_TEMPLATES)
def test_applescript_templates_compile(attr: str, tmp_path: Path) -> None:
    """Guard the browser driver: a template that fails to parse breaks every PDF fetch.

    Chrome/Edge expose `execute <tab> javascript "..."`; `do JavaScript ... in <tab>` is a
    Safari-only form and fails at compile time, so this test pins the correct dialect.
    """
    import subprocess

    source = getattr(bf, attr).replace("__APP_NAME__", "Google Chrome")
    script_path = tmp_path / "check.osascript"
    script_path.write_text(source, encoding="utf-8")
    proc = subprocess.run(
        ["osacompile", "-o", str(tmp_path / "check.scpt"), str(script_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"{attr} failed to compile:\n{proc.stderr}"


@pytest.mark.skipif(sys.platform != "darwin", reason="AppleScript only compiles on macOS")
@pytest.mark.parametrize("attr", APPLE_SCRIPT_TEMPLATES)
def test_applescript_templates_avoid_safari_only_javascript_syntax(attr: str) -> None:
    source = getattr(bf, attr)
    assert "do javascript" not in source.lower(), (
        f"{attr} uses Safari-only `do JavaScript ... in tab`; use `execute <tab> javascript`."
    )


def test_http_error_is_not_treated_as_clickable_challenge() -> None:
    """A bare 403 cannot be cleared by clicking, so it must not enter the assist loop."""
    v = detect_challenge(title="403 Forbidden")
    assert v.kind == "http_error"
    assert v.is_blocked and not v.is_bot_check
    assert v.needs_human


def test_classify_non_pdf_reports_ip_block_for_bare_403() -> None:
    status, note = bf._classify_non_pdf("https://x.org/a", "403 Forbidden")
    assert status == "ip_blocked"
    assert "campus" in note.lower() or "ip" in note.lower()


# ---------------------------------------------------------------------------
# Regressions found during real-browser testing
# ---------------------------------------------------------------------------


def test_save_tab_samples_html_before_deleting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The saved HTML is the only reliable challenge evidence for a silent interstitial.

    An earlier revision deleted the non-PDF payload before reading it, which turned every
    silent Cloudflare wall into an indistinguishable `not_pdf`.
    """
    dest = tmp_path / "x.pdf"
    alt = dest.with_suffix(".html")

    def fake_run(_script, _args, **_k):
        alt.write_text(
            "<html><head><title>Just a moment...</title></head><body></body></html>",
            encoding="utf-8",
        )
        return True, "1200"

    monkeypatch.setattr(bf, "_run_applescript", fake_run)
    res = bf._save_tab("Microsoft Edge", "TABID", dest, alt, save_timeout_seconds=1.0)

    assert res.saved is False
    assert "just a moment" in res.page_sample.lower()
    assert not alt.exists() and not dest.exists()
    assert detect_challenge(body_sample=res.page_sample).is_bot_check


def test_cleared_wall_reports_auto_pass_not_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the wall clears the challenge layer has succeeded — report the entitlement stop."""
    dest = tmp_path / "sci.pdf"
    probes = iter(
        [
            bf.TabState(url="https://www.science.org/doi/pdf/x", title="请稍候…"),
            bf.TabState(url="https://www.science.org/doi/pdf/x", title="Science | AAAS"),
        ]
    )

    def fake_probe(*_a, **_k):
        return next(
            probes, bf.TabState(url="https://www.science.org/doi/pdf/x", title="Science | AAAS")
        )

    monkeypatch.setattr(bf, "_probe_tab", fake_probe)
    monkeypatch.setattr(bf, "_click_tab", lambda *a, **k: None)
    # The page is not a PDF even after the wall clears (subscription wall behind it).
    monkeypatch.setattr(bf, "_save_tab", lambda *a, **k: bf.SaveResult(saved=False, page_sample=""))

    ok, _state, resolved_by, elapsed = bf.resolve_challenge_in_tab(
        browser_app="Microsoft Edge",
        tab_id="TABID",
        dest_pdf_path=dest,
        plan=AssistPlan(
            wait_seconds=5.0,
            poll_seconds=0.0,
            click_settle_seconds=0.01,
            click_widget=False,
        ),
    )
    assert ok is False
    assert resolved_by == "auto_pass", "a cleared wall must be reported as auto_pass"
    assert elapsed < 4.0, "must not idle for the full assist window once the wall is gone"


def test_open_tab_returns_stable_tab_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tabs must be addressed by id; indices drift whenever a tab opens or closes."""
    monkeypatch.setattr(
        bf, "_run_applescript", lambda *a, **k: (True, "https://x.org/a|||Article|||489622844")
    )
    ok, _raw, tab_id = bf._open_tab("Microsoft Edge", "https://x.org/a", load_timeout_seconds=0.1)
    assert ok is True
    assert tab_id == "489622844"
