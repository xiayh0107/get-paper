"""Tests for P0 upgrades: redaction, atomic writes, Elsevier prefixes, Nature OA triage, bioRxiv upgrade, and Range streaming."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import respx

from get_paper.connectors.browser_fetch import candidate_pdf_urls_for_paper
from get_paper.connectors.elsevier import ElsevierConnector
from get_paper.connectors.oa_cascade import (
    UNPAYWALL_BASE_URL,
    UnpaywallResolver,
    download_oa_pdf_cascade,
    download_stream_to_file,
    resolve_biorxiv_details,
)
from get_paper.db.repository import Repository
from get_paper.models import Identifier, PaperRecord
from get_paper.pipelines.grab import looks_chinese_or_cnki, run_grab_pipeline
from get_paper.redact import atomic_write_json, redact_payload, redact_url
from get_paper.scheduler.rate_limiter import TokenBucketRateLimiter

FAKE_PDF = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n" + (b"A" * 1800)


def test_redaction_and_atomic_run_audit_persistence(tmp_path: Path) -> None:
    raw_url = "https://api.springernature.com/openaccess/jats?q=doi:10.1038/x&api_key=super_secret_123&p=1"
    redacted = redact_url(raw_url)
    assert "super_secret_123" not in redacted
    assert "api_key=[REDACTED]" in redacted
    assert "q=doi%3A10.1038%2Fx" in redacted or "q=doi:10.1038/x" in redacted

    payload = {
        "api_key": "must_be_dropped",
        "api_key_set": True,
        "api_key_source": "user_config",
        "elsevier_configured": True,
        "headers": {"Authorization": "Bearer secret_jwt_token_999", "Cookie": "sid=abc"},
        "note": "Called https://api.example/x?insttoken=tok999&page=1 with Bearer abcDEF123",
    }
    cleaned = redact_payload(payload)
    assert "api_key" not in cleaned
    assert cleaned["api_key_set"] is True
    assert cleaned["api_key_source"] == "user_config"
    assert cleaned["elsevier_configured"] is True
    assert cleaned["headers"] == {}
    assert "tok999" not in cleaned["note"]
    assert "abcDEF123" not in cleaned["note"]
    assert "Bearer [REDACTED]" in cleaned["note"]

    out_json = tmp_path / "manifest.json"
    atomic_write_json(out_json, payload, redact=True)
    saved = json.loads(out_json.read_text(encoding="utf-8"))
    assert "api_key" not in saved
    assert not list(tmp_path.glob(".*.tmp-*"))

    # Repository.finish_run redacts secrets embedded in run warnings/errors automatically
    proj = tmp_path / "proj"
    with Repository.for_project(proj) as repo:
        run = repo.start_run(project_id="proj", run_type="fetch", source="auto", query="")
        run.status = "succeeded"
        run.warnings.append("Retry failed on https://api.example/?api_key=leak_me_not_999")
        run_path = repo.finish_run(run, proj)
    assert run_path is not None and run_path.is_file()
    run_text = run_path.read_text(encoding="utf-8")
    assert "leak_me_not_999" not in run_text
    assert "api_key=[REDACTED]" in run_text


@respx.mock
def test_elsevier_extended_doi_prefixes() -> None:
    assert ElsevierConnector.is_elsevier_doi("10.1016/j.cell.2026.01.001") is True
    assert ElsevierConnector.is_elsevier_doi("10.1053/j.gastro.2025.02.010") is True
    assert ElsevierConnector.is_elsevier_doi("10.3168/jds.2025-12345") is True
    assert ElsevierConnector.is_elsevier_doi("10.1038/s41586-021-03819-2") is False

    respx.get("https://api.crossref.org/works/10.1053/j.gastro.2025.02.010").mock(
        return_value=httpx.Response(
            200,
            json={"message": {"alternative-id": ["S0016508525001234"], "link": []}},
        )
    )
    paper = PaperRecord(
        id="doi:10.1053/j.gastro.2025.02.010",
        title="Clinical Gastroenterology Paper",
        identifiers=[
            Identifier(id_type="doi", id_value="10.1053/j.gastro.2025.02.010", source="openalex")
        ],
    )
    urls = candidate_pdf_urls_for_paper(paper, allow_crossref_lookup=True)
    assert any("sciencedirect.com/science/article/pii/S0016508525001234/pdfft" in u for u in urls)


@respx.mock
def test_nature_oa_direct_pdf_and_404_subscription_vs_403_bot_triage(tmp_path: Path) -> None:
    # 1. Gold OA Nature article succeeds with UA + Referer
    oa_doi = "10.1038/s41698-026-01529-4"
    captured_headers: dict[str, str] = {}

    def _serve_nature_oa(request: httpx.Request) -> httpx.Response:
        captured_headers.update({k.lower(): v for k, v in request.headers.items()})
        return httpx.Response(200, content=FAKE_PDF, headers={"Content-Type": "application/pdf"})

    respx.get("https://www.nature.com/articles/s41698-026-01529-4.pdf").mock(
        side_effect=_serve_nature_oa
    )
    paper_oa = PaperRecord(
        id=f"doi:{oa_doi}",
        citekey="xie2026sqle",
        title="SQLE in LIHC",
        identifiers=[Identifier(id_type="doi", id_value=oa_doi, source="openalex")],
    )
    dl = download_oa_pdf_cascade(paper_oa, dest_pdf_path=tmp_path / "xie.pdf")
    assert dl.status == "downloaded"
    assert dl.source == "nature_oa"
    assert "mozilla/5.0" in captured_headers.get("user-agent", "").lower()
    assert captured_headers.get("referer") == "https://www.nature.com/articles/s41698-026-01529-4"

    # 2. Subscription-only Nature article returns 404 HTML -> NOT misclassified as bot-blocked!
    sub_doi = "10.1038/s41592-020-01018-x"
    respx.get("https://www.nature.com/articles/s41592-020-01018-x.pdf").mock(
        return_value=httpx.Response(
            404,
            text="<html><title>Cellpose</title><body>Access through your institution</body></html>",
            headers={"Content-Type": "text/html"},
        )
    )
    paper_sub = PaperRecord(
        id=f"doi:{sub_doi}",
        citekey="stringer2021cellpose",
        title="Cellpose",
        identifiers=[Identifier(id_type="doi", id_value=sub_doi, source="openalex")],
    )
    dl_sub = download_oa_pdf_cascade(paper_sub, dest_pdf_path=tmp_path / "cellpose.pdf")
    assert dl_sub.status == "not_found"
    assert "subscription-only" in dl_sub.note.lower()

    # 3. Anti-bot 403 -> classified as blocked
    bot_doi = "10.1038/s41586-026-99999-z"
    respx.get("https://www.nature.com/articles/s41586-026-99999-z.pdf").mock(
        return_value=httpx.Response(
            403,
            text="<html><title>Just a moment...</title></html>",
            headers={"Content-Type": "text/html"},
        )
    )
    paper_bot = PaperRecord(
        id=f"doi:{bot_doi}",
        citekey="bot2026test",
        title="Bot Check Article",
        identifiers=[Identifier(id_type="doi", id_value=bot_doi, source="openalex")],
    )
    dl_bot = download_oa_pdf_cascade(paper_bot, dest_pdf_path=tmp_path / "bot.pdf")
    assert dl_bot.status == "blocked"


@respx.mock
def test_biorxiv_published_doi_auto_upgrade_bypasses_cloudflare_preprint(tmp_path: Path) -> None:
    preprint_doi = "10.1101/2025.01.01.630001"
    pub_doi = "10.1038/s41592-025-02748-6"

    respx.get(f"{UNPAYWALL_BASE_URL}/{preprint_doi}").mock(
        return_value=httpx.Response(200, json={"is_oa": False, "oa_locations": []})
    )
    respx.get(f"https://api.biorxiv.org/details/biorxiv/{preprint_doi}/na/json").mock(
        return_value=httpx.Response(
            200,
            json={
                "collection": [
                    {
                        "version": "2",
                        "abstract": "Published preprint abstract.",
                        "published": pub_doi,
                    }
                ]
            },
        )
    )
    respx.get(f"{UNPAYWALL_BASE_URL}/{pub_doi}").mock(
        return_value=httpx.Response(
            200,
            json={
                "is_oa": True,
                "best_oa_location": {
                    "host_type": "repository",
                    "url_for_pdf": "https://repo.example/published.pdf",
                },
                "oa_locations": [],
            },
        )
    )
    respx.get("https://repo.example/published.pdf").mock(
        return_value=httpx.Response(
            200, content=FAKE_PDF, headers={"Content-Type": "application/pdf"}
        )
    )

    with httpx.Client() as c:
        details = resolve_biorxiv_details(preprint_doi, client=c)
        assert details.version == "2"
        assert details.published_doi == pub_doi

    paper = PaperRecord(
        id=f"doi:{preprint_doi}",
        citekey="preprint2025",
        title="Preprint Now Published",
        identifiers=[Identifier(id_type="doi", id_value=preprint_doi, source="openalex")],
    )
    limiter = TokenBucketRateLimiter(100.0, clock_fn=lambda: 0.0, sleep_fn=lambda _: None)
    with UnpaywallResolver(email="lab@westlake.edu.cn", rate_limiter=limiter) as uw:
        dl = download_oa_pdf_cascade(paper, dest_pdf_path=tmp_path / "pub.pdf", unpaywall=uw)

    assert dl.status == "downloaded"
    assert dl.source == "unpaywall_published"
    assert dl.discovered_identifiers.get("published_doi") == pub_doi
    assert (tmp_path / "pub.pdf").read_bytes() == FAKE_PDF


@respx.mock
def test_stream_download_range_resume_and_html_rejection(tmp_path: Path) -> None:
    payload = b"%PDF-1.7\n" + (b"0123456789" * 300)
    split_at = 1200
    call_count = 0
    saw_range = ""

    def _range_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count, saw_range
        call_count += 1
        if call_count == 1:
            return httpx.Response(
                200,
                content=payload[:split_at],
                headers={
                    "Content-Type": "application/pdf",
                    "Content-Length": str(len(payload)),
                },
            )
        saw_range = request.headers.get("range", "")
        return httpx.Response(
            206,
            content=payload[split_at:],
            headers={
                "Content-Type": "application/pdf",
                "Content-Length": str(len(payload) - split_at),
            },
        )

    url = "https://cdn.example/large.pdf"
    respx.get(url).mock(side_effect=_range_handler)

    dest = tmp_path / "resumed.pdf"
    with httpx.Client() as client:
        res = download_stream_to_file(
            url,
            dest,
            client=client,
            require_pdf=True,
            sleep_fn=lambda _: None,
        )
    assert res.ok is True
    assert saw_range == f"bytes={split_at}-"
    assert dest.read_bytes() == payload
    assert res.sha256 == hashlib.sha256(payload).hexdigest()
    assert not list(tmp_path.glob(".*.part-*"))

    # Small HTML interstitial is rejected and never leaves target file behind
    html_url = "https://cdn.example/wall.pdf"
    respx.get(html_url).mock(
        return_value=httpx.Response(
            200,
            text="<!DOCTYPE html><html><title>Preparing download...</title></html>",
            headers={"Content-Type": "text/html"},
        )
    )
    bad_dest = tmp_path / "should_not_exist.pdf"
    with httpx.Client() as client:
        bad = download_stream_to_file(
            html_url,
            bad_dest,
            client=client,
            require_pdf=False,
            reject_html=True,
            sleep_fn=lambda _: None,
        )
    assert bad.ok is False
    assert bad.status == "html_rejected"
    assert not bad_dest.exists()


def test_grab_chinese_and_cnki_early_diagnostic(tmp_path: Path) -> None:
    assert looks_chinese_or_cnki("乡村振兴背景下数字治理研究") is True
    assert (
        looks_chinese_or_cnki("https://kns.cnki.net/kcms/detail/detail.aspx?filename=abc") is True
    )
    assert looks_chinese_or_cnki("Attention Is All You Need") is False

    out = run_grab_pipeline(
        out_dir=tmp_path / "cnki_out",
        refs=["https://kns.cnki.net/kcms/detail/detail.aspx?filename=XYZ"],
    )
    assert out.not_found_count == 1
    assert "CNKI" in out.items[0].note
    assert any("CNKI" in w for w in out.warnings)
