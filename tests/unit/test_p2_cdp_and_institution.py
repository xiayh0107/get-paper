"""Tests for P2 upgrades: institution-neutral URL inference, proxy rewriting, custom SSO domains, and real RFC 6455 CDP fetch."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import socket
import struct
import sys
import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

from get_paper.cli.app import app
from get_paper.cli.cmd_gaps import compute_browser_dispatch
from get_paper.connectors.cdp_fetch import (
    _WS_GUID,
    save_pdf_via_cdp_browser,
)
from get_paper.connectors.verification import detect_challenge
from get_paper.db.repository import Repository
from get_paper.institution import (
    apply_institution_proxy,
    infer_institution_from_url,
    normalize_sso_domains,
)
from get_paper.models import FullTextRecord, Identifier, PaperDecision, PaperRecord
from get_paper.user_config import USER_CONFIG_ENV_VAR

runner = CliRunner()

FAKE_PDF = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n" + (b"Z" * 2400)


def test_institution_inference_patterns_and_proxy_rewriting() -> None:
    # 1. Library aggregation portal (metaersp)
    inf_portal = infer_institution_from_url("https://westlake.metaersp.example.edu/index")
    assert inf_portal.entry_type == "resource_portal"
    assert inf_portal.auth_type == "cas"
    assert inf_portal.sso_domains == ["westlake.metaersp.example.edu"]

    # 2. CAS login with service= callback
    inf_cas = infer_institution_from_url(
        "https://cas.example.edu/authserver/login?service=https%3A%2F%2Flib.example.edu%2Fportal"
    )
    assert inf_cas.entry_type == "cas_login"
    assert inf_cas.auth_type == "cas"
    assert "cas.example.edu" in inf_cas.sso_domains
    assert inf_cas.service_host == "lib.example.edu"

    # 3. EZproxy auto-generates URL rewrite template
    inf_ez = infer_institution_from_url("https://ezproxy.example.edu/menu")
    assert inf_ez.entry_type == "ezproxy"
    assert inf_ez.auth_type == "ezproxy"
    assert inf_ez.proxy_url_template == "https://ezproxy.example.edu/login?url={url}"

    # 4. WebVPN & CARSI/Shibboleth
    assert infer_institution_from_url("https://webvpn.example.edu/").entry_type == "webvpn"
    assert (
        infer_institution_from_url("https://idp.example.edu/idp/shibboleth").entry_type == "carsi"
    )

    # 5. Proxy rewriting skips open repositories and avoids double-proxying
    tmpl = "https://ezproxy.example.edu/login?url={url}"
    assert (
        apply_institution_proxy("https://doi.org/10.1038/s41586-021-03819-2", tmpl)
        == "https://ezproxy.example.edu/login?url=https://doi.org/10.1038/s41586-021-03819-2"
    )
    assert (
        apply_institution_proxy("https://arxiv.org/pdf/1706.03762.pdf", tmpl)
        == "https://arxiv.org/pdf/1706.03762.pdf"
    )
    already = "https://ezproxy.example.edu/login?url=https://doi.org/10.1038/x"
    assert apply_institution_proxy(already, tmpl) == already

    assert (
        apply_institution_proxy(
            "https://doi.org/10.1038/x",
            "https://proxy.example.edu/go?target={url_encoded}",
        )
        == "https://proxy.example.edu/go?target=https%3A%2F%2Fdoi.org%2F10.1038%2Fx"
    )

    assert normalize_sso_domains("https://CAS.Uni.Edu/login, idp.uni.edu , cas.uni.edu") == [
        "cas.uni.edu",
        "idp.uni.edu",
    ]


def test_custom_sso_domain_detection_and_config_infer_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Custom institutional SSO host is recognized even without generic `/login` path
    v = detect_challenge(
        url="https://portal-auth.myuni.edu/enter",
        title="University Portal",
        extra_sso_domains=["portal-auth.myuni.edu"],
    )
    assert v.kind == "sso"
    assert v.marker == "portal-auth.myuni.edu"

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))

    res_inf = runner.invoke(
        app,
        ["config", "infer-institution", "https://ezproxy.myuni.edu/login", "--save", "--json"],
    )
    assert res_inf.exit_code == 0, res_inf.output
    inf_data = json.loads(res_inf.output)
    assert inf_data["saved"] is True
    assert inf_data["inferred"]["entry_type"] == "ezproxy"

    # Also test browser.cdp_url, browser.opencli_profile, and browser.mode=cdp
    assert runner.invoke(app, ["config", "set", "browser.mode", "cdp", "--json"]).exit_code == 0
    assert (
        runner.invoke(
            app, ["config", "set", "browser.cdp_url", "http://127.0.0.1:9222", "--json"]
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            app, ["config", "set", "browser.opencli_profile", "6bwpqy8y", "--json"]
        ).exit_code
        == 0
    )

    res_show = runner.invoke(app, ["config", "show", "--json"])
    assert res_show.exit_code == 0, res_show.output
    eff = json.loads(res_show.output)["effective"]
    assert eff["browser"]["mode"] == "cdp"
    assert eff["browser"]["cdp_url"] == "http://127.0.0.1:9222"
    assert eff["browser"]["opencli_profile"] == "6bwpqy8y"
    assert eff["institution"]["auth_type"] == "ezproxy"
    assert eff["institution"]["sso_domains"] == ["ezproxy.myuni.edu"]
    assert eff["institution"]["proxy_url_template"] == "https://ezproxy.myuni.edu/login?url={url}"


# ---------------------------------------------------------------------------
# In-process RFC 6455 WebSocket + HTTP Mock CDP Server
# ---------------------------------------------------------------------------


def _ws_read_client_frame(conn: socket.socket) -> tuple[int, bytes]:
    def _exact(n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise EOFError
            buf.extend(chunk)
        return bytes(buf)

    b1, b2 = _exact(2)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _exact(2))
    elif length == 127:
        (length,) = struct.unpack("!Q", _exact(8))
    mask_key = _exact(4) if masked else b""
    payload = _exact(length) if length else b""
    if masked:
        payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def _ws_send_server_text(conn: socket.socket, text: str) -> None:
    payload = text.encode("utf-8")
    hdr = bytearray([0x81])
    if len(payload) < 126:
        hdr.append(len(payload))
    elif len(payload) < 65536:
        hdr.append(126)
        hdr.extend(struct.pack("!H", len(payload)))
    else:
        hdr.append(127)
        hdr.extend(struct.pack("!Q", len(payload)))
    conn.sendall(bytes(hdr) + payload)


class _MockCDPServer:
    """Minimal real TCP HTTP + RFC 6455 WebSocket CDP server for end-to-end testing."""

    def __init__(self, *, mode: str = "pdf", pdf_bytes: bytes = FAKE_PDF) -> None:
        self.mode = mode
        self.pdf_bytes = pdf_bytes
        self.closed_tabs: list[str] = []
        self.deleted_window_vars: bool = False
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(8)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._stop.set()
        with contextlib.suppress(OSError):
            self._sock.close()
        self._thread.join(timeout=2.0)

    def _serve(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            raw = bytearray()
            while b"\r\n\r\n" not in raw:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                raw.extend(chunk)
            header_text = raw[: raw.index(b"\r\n\r\n")].decode("latin-1")
            lines = header_text.splitlines()
            method, path, *_ = lines[0].split(" ")
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if headers.get("upgrade", "").lower() == "websocket":
                key = headers["sec-websocket-key"]
                accept = base64.b64encode(
                    hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
                ).decode("ascii")
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                self._ws_loop(conn)
                return

            if path == "/json/version":
                body = json.dumps({"Browser": "MockChrome/131"}).encode("utf-8")
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    + body
                )
            elif path.startswith("/json/new"):
                body = json.dumps(
                    {
                        "id": "TAB_MOCK_1",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/devtools/page/TAB_MOCK_1",
                    }
                ).encode("utf-8")
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                    + body
                )
            elif path.startswith("/json/close/"):
                self.closed_tabs.append(path.removeprefix("/json/close/"))
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK")
            else:
                conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
        except Exception:
            pass
        finally:
            with contextlib.suppress(OSError):
                conn.close()

    def _ws_loop(self, conn: socket.socket) -> None:
        while not self._stop.is_set():
            try:
                opcode, payload = _ws_read_client_frame(conn)
            except Exception:
                break
            if opcode == 0x8:
                break
            if opcode != 0x1:
                continue
            req = json.loads(payload.decode("utf-8"))
            req_id = req["id"]
            expr = (req.get("params") or {}).get("expression", "")

            if "readyState" in expr:
                if self.mode == "sso":
                    val = {
                        "url": "https://cas.myuni.edu/authserver/login",
                        "title": "Campus Sign In",
                        "readyState": "complete",
                        "contentType": "text/html",
                        "body": "Sign in with university ID",
                    }
                else:
                    val = {
                        "url": "https://pdf.sciencedirectassets.com/signed/main.pdf",
                        "title": "main.pdf",
                        "readyState": "complete",
                        "contentType": "application/pdf",
                        "body": "",
                    }
            elif "fetch(" in expr:
                val = {
                    "ok": True,
                    "status": 200,
                    "size": len(self.pdf_bytes),
                    "contentType": "application/pdf",
                    "finalUrl": "https://pdf.sciencedirectassets.com/signed/main.pdf",
                }
            elif "b.subarray(" in expr:
                import re

                m = re.search(r"b\.subarray\((\d+),\s*(\d+)\)", expr)
                s, e = int(m.group(1)), int(m.group(2))  # type: ignore[union-attr]
                val = base64.b64encode(self.pdf_bytes[s:e]).decode("ascii")
            elif "delete window[" in expr:
                self.deleted_window_vars = True
                val = True
            else:
                val = None

            _ws_send_server_text(
                conn,
                json.dumps({"id": req_id, "result": {"result": {"value": val}}}),
            )


def test_cdp_real_websocket_same_origin_pdf_fetch_and_sso_handoff(tmp_path: Path) -> None:
    paper = PaperRecord(
        id="doi:10.1038/s41586-021-03819-2",
        citekey="jumper2021highly",
        title="AlphaFold",
        identifiers=[
            Identifier(id_type="doi", id_value="10.1038/s41586-021-03819-2", source="openalex")
        ],
    )

    # 1. Successful PDF stream via real localhost WebSocket + window cleanup + tab close
    srv = _MockCDPServer(mode="pdf", pdf_bytes=FAKE_PDF)
    try:
        dest = tmp_path / "jumper.pdf"
        attempts = save_pdf_via_cdp_browser(
            paper=paper,
            dest_pdf_path=dest,
            cdp_url=srv.base_url,
        )
        assert len(attempts) == 1
        assert attempts[0].status == "saved"
        assert dest.read_bytes() == FAKE_PDF
        assert srv.deleted_window_vars is True
        assert srv.closed_tabs == ["TAB_MOCK_1"]
    finally:
        srv.close()

    # 2. Institutional SSO redirect leaves tab open for human sign-in
    srv_sso = _MockCDPServer(mode="sso")
    try:
        attempts_sso = save_pdf_via_cdp_browser(
            paper=paper,
            dest_pdf_path=tmp_path / "sso.pdf",
            cdp_url=srv_sso.base_url,
            extra_sso_domains=["cas.myuni.edu"],
            keep_tab_on_failure=True,
        )
        assert attempts_sso[0].status == "login_required"
        assert attempts_sso[0].tab_left_open is True
        assert srv_sso.closed_tabs == []
    finally:
        srv_sso.close()


def test_gaps_dispatch_cdp_and_institution_proxy_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Dispatch checks
    d_cdp = compute_browser_dispatch(
        mode="cdp",
        resolved_app="Google Chrome",
        opencli_available=False,
        native_save_supported=False,
        cdp_url="http://127.0.0.1:9222",
    )
    assert d_cdp["strategy"] == "cdp_browser_fetch"

    d_linux_agent = compute_browser_dispatch(
        mode="agent",
        resolved_app="Google Chrome",
        opencli_available=False,
        native_save_supported=False,
        cdp_url="http://127.0.0.1:9222",
    )
    assert d_linux_agent["strategy"] == "cdp_browser_fetch"

    d_opencli = compute_browser_dispatch(
        mode="opencli",
        resolved_app="Google Chrome",
        opencli_available=True,
        opencli_profile="6bwpqy8y",
    )
    assert "--profile 6bwpqy8y" in d_opencli["reason"]

    # CLI integration with institution proxy + cross-platform CDP dry-run on simulated Linux
    cfg_file = tmp_path / "config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))
    assert (
        runner.invoke(
            app,
            ["config", "infer-institution", "https://ezproxy.uni.edu/login", "--save", "--json"],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            app, ["config", "set", "browser.cdp_url", "http://127.0.0.1:9222", "--json"]
        ).exit_code
        == 0
    )

    proj = tmp_path / "cdp-proj"
    assert runner.invoke(app, ["init", str(proj), "--project", "cdp-proj", "--json"]).exit_code == 0
    with Repository.for_project(proj) as repo:
        pid, _, _ = repo.upsert_paper(
            PaperRecord(
                id="doi:10.1038/s41592-025-02748-6",
                citekey="jin2025geneagent",
                title="GeneAgent",
                identifiers=[
                    Identifier(
                        id_type="doi", id_value="10.1038/s41592-025-02748-6", source="openalex"
                    )
                ],
            )
        )
        repo.upsert_decision(PaperDecision(paper_id=pid, tier="must_read", relevance_score=0.95))
        repo.upsert_fulltext(
            FullTextRecord(
                paper_id=pid,
                status="entitlement_denied",
                source="openalex_oa",
                access_type="none",
                entitlement_note="403",
            )
        )

    # gaps list surfaces institution metadata and proxied_url
    res_list = runner.invoke(app, ["gaps", "list", "--project-dir", str(proj), "--json"])
    assert res_list.exit_code == 0, res_list.output
    ldata = json.loads(res_list.output)
    assert ldata["institution"]["auth_type"] == "ezproxy"
    assert ldata["items"][0]["proxied_url"].startswith("https://ezproxy.uni.edu/login?url=")

    # gaps open --dry-run rewrites via proxy, and --no-proxy bypasses it
    res_open = runner.invoke(
        app, ["gaps", "open", "--project-dir", str(proj), "--dry-run", "--json"]
    )
    assert res_open.exit_code == 0, res_open.output
    assert json.loads(res_open.output)["items"][0]["url"].startswith(
        "https://ezproxy.uni.edu/login?url="
    )

    res_noproxy = runner.invoke(
        app, ["gaps", "open", "--project-dir", str(proj), "--no-proxy", "--dry-run", "--json"]
    )
    assert (
        json.loads(res_noproxy.output)["items"][0]["url"]
        == "https://doi.org/10.1038/s41592-025-02748-6"
    )

    # Simulate Linux: `gaps fetch --dry-run` selects CDP automatically with proxied candidate URL!
    monkeypatch.setattr(sys, "platform", "linux")
    res_fetch = runner.invoke(
        app, ["gaps", "fetch", "--project-dir", str(proj), "--dry-run", "--json"]
    )
    assert res_fetch.exit_code == 0, res_fetch.output
    fdata = json.loads(res_fetch.output)
    assert fdata["driver"] == "cdp"
    assert fdata["items"][0]["candidate_urls"][0].startswith(
        "https://ezproxy.uni.edu/login?url=https://www.nature.com/articles/"
    )
