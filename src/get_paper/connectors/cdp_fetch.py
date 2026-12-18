"""Cross-platform pure-Python Chrome DevTools Protocol (CDP) same-origin PDF fetcher.

Works on macOS, Linux, and Windows against any Chromium-based browser (Chrome, Edge,
Brave, Chromium) started with `--remote-debugging-port=<port>` (default `9222`).

Design & compliance properties:
- Pure Python stdlib WebSocket (RFC 6455) + `httpx` discovery — zero Node.js or extra packages.
- Executes `fetch(targetUrl, {credentials: 'include'})` strictly inside the authenticated page
  context, streams bytes out in base64 chunks via a randomized `window` buffer, verifies `%PDF-`
  magic bytes, commits atomically via `.part` + `os.replace`, and deletes the `window` buffer
  in `finally`.
- Never reads, exports, or transmits cookies, passwords, localStorage, or browser profile files.
- Never runs CAPTCHA/slider solvers: waits calmly for passive JS checks to clear in the same tab,
  and leaves the tab open for the human (`status="needs_human"`) if interaction is required.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import secrets
import socket
import ssl
import struct
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from get_paper.connectors.browser_fetch import BrowserPDFAttempt, candidate_pdf_urls_for_paper
from get_paper.connectors.verification import detect_challenge, normalize_whitespace
from get_paper.institution import apply_institution_proxy
from get_paper.models import PaperRecord

DEFAULT_CDP_URL = "http://127.0.0.1:9222"
DEFAULT_CDP_CHUNK_BYTES = 524_288  # 512 KB per base64 round-trip
DEFAULT_CDP_MAX_BYTES = 100 * 1024 * 1024  # 100 MB OOM guard
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class CDPError(RuntimeError):
    """Raised when CDP discovery, WebSocket handshake, or evaluation fails."""


def probe_cdp_endpoint(cdp_url: str, *, timeout: float = 2.5) -> dict[str, Any] | None:
    """Return `/json/version` metadata when a Chromium CDP endpoint is reachable, else None."""
    base = (cdp_url or "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        return None
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(f"{base}/json/version")
            if resp.status_code == 200:
                data = resp.json()
                return data if isinstance(data, dict) else None
    except Exception:
        return None
    return None


def cdp_open_tab(cdp_url: str, url: str, *, timeout: float = 15.0) -> tuple[str, str]:
    """Create a new Chromium tab via CDP HTTP endpoint and return `(target_id, ws_debugger_url)`."""
    base = cdp_url.strip().rstrip("/")
    endpoint = f"{base}/json/new?{quote(url, safe=':/?&=%#+-_.~')}"
    with httpx.Client(timeout=timeout) as client:
        resp = client.put(endpoint)
        if resp.status_code == 405:
            resp = client.get(endpoint)
        if resp.status_code != 200:
            raise CDPError(f"CDP /json/new failed with HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
    target_id = str(data.get("id") or "").strip()
    ws_url = str(data.get("webSocketDebuggerUrl") or "").strip()
    if not target_id or not ws_url:
        raise CDPError(f"CDP /json/new response missing id or webSocketDebuggerUrl: {data!r}")
    return target_id, ws_url


def cdp_close_tab(cdp_url: str, target_id: str, *, timeout: float = 10.0) -> None:
    """Close only the specific temporary tab opened by `cdp_open_tab`."""
    base = cdp_url.strip().rstrip("/")
    with contextlib.suppress(Exception), httpx.Client(timeout=timeout) as client:
        client.get(f"{base}/json/close/{quote(target_id, safe='')}")


# ---------------------------------------------------------------------------
# Minimal RFC 6455 Client WebSocket (stdlib only)
# ---------------------------------------------------------------------------


def _build_ws_frame(payload: bytes, *, opcode: int = 0x1) -> bytes:
    """Encode one masked RFC 6455 client frame (FIN=1, MASK=1)."""
    header = bytearray()
    header.append(0x80 | (opcode & 0x0F))
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    mask = os.urandom(4)
    header.extend(mask)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bytes(header) + masked


class SimpleWebSocket:
    """Lightweight RFC 6455 WebSocket client for local Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, *, timeout: float = 30.0) -> None:
        self.ws_url = ws_url
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = bytearray()

    def connect(self) -> None:
        parsed = urlsplit(self.ws_url)
        if parsed.scheme not in ("ws", "wss"):
            raise CDPError(f"Unsupported WebSocket scheme: {parsed.scheme!r}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        raw_sock = socket.create_connection((host, port), timeout=self.timeout)
        if parsed.scheme == "wss":
            ctx = ssl.create_default_context()
            sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            sock = raw_sock
        sock.settimeout(self.timeout)

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")

        host_hdr = f"{host}:{port}" if parsed.port else host
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))

        response = bytearray()
        while b"\r\n\r\n" not in response:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                raise CDPError("CDP WebSocket closed during HTTP upgrade handshake.")
            response.extend(chunk)
            if len(response) > 65536:
                sock.close()
                raise CDPError("CDP WebSocket HTTP handshake header too large.")

        sep = response.index(b"\r\n\r\n")
        header_text = response[:sep].decode("latin-1", errors="replace")
        self._buf = bytearray(response[sep + 4 :])

        status_line = header_text.splitlines()[0] if header_text else ""
        if " 101 " not in status_line:
            sock.close()
            raise CDPError(f"CDP WebSocket handshake rejected: {status_line}")

        accept_val = ""
        for line in header_text.splitlines()[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                if k.strip().lower() == "sec-websocket-accept":
                    accept_val = v.strip()
        if accept_val != expected_accept:
            sock.close()
            raise CDPError("CDP WebSocket Sec-WebSocket-Accept mismatch.")

        self._sock = sock

    def close(self) -> None:
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.sendall(_build_ws_frame(b"", opcode=0x8))
            with contextlib.suppress(OSError):
                self._sock.close()
            self._sock = None

    def __enter__(self) -> SimpleWebSocket:
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        while len(self._buf) < n:
            chunk = self._sock.recv(max(65536, n - len(self._buf)))
            if not chunk:
                raise CDPError("CDP WebSocket connection closed unexpectedly.")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def send_text(self, text: str) -> None:
        if self._sock is None:
            raise CDPError("CDP WebSocket is not connected.")
        self._sock.sendall(_build_ws_frame(text.encode("utf-8"), opcode=0x1))

    def recv_text(self, *, timeout: float | None = None) -> str:
        if self._sock is None:
            raise CDPError("CDP WebSocket is not connected.")
        if timeout is not None:
            self._sock.settimeout(timeout)

        fragments: list[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                (length,) = struct.unpack("!H", self._recv_exact(2))
            elif length == 127:
                (length,) = struct.unpack("!Q", self._recv_exact(8))
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))

            if opcode == 0x9:  # PING -> reply PONG
                self._sock.sendall(_build_ws_frame(payload, opcode=0xA))
                continue
            if opcode == 0xA:  # PONG
                continue
            if opcode == 0x8:  # CLOSE
                raise CDPError("CDP WebSocket closed by browser.")
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")


class CDPTabSession:
    """JSON-RPC session over a single Chromium CDP tab WebSocket."""

    def __init__(self, ws: SimpleWebSocket) -> None:
        self._ws = ws
        self._msg_id = 0

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        self._msg_id += 1
        req_id = self._msg_id
        self._ws.send_text(json.dumps({"id": req_id, "method": method, "params": params or {}}))

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CDPError(f"CDP call `{method}` timed out after {timeout:.1f}s.")
            raw = self._ws.recv_text(timeout=remaining)
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if msg.get("id") != req_id:
                continue
            if "error" in msg:
                raise CDPError(f"CDP error on `{method}`: {msg['error']}")
            return msg.get("result") or {}

    def eval_js(
        self,
        expression: str,
        *,
        await_promise: bool = True,
        timeout: float = 60.0,
    ) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=timeout,
        )
        if res.get("exceptionDetails"):
            exc = res["exceptionDetails"]
            desc = (exc.get("exception") or {}).get("description") or exc.get("text") or str(exc)
            raise CDPError(f"Browser JS exception: {desc[:240]}")
        remote = res.get("result") or {}
        return remote.get("value")


# ---------------------------------------------------------------------------
# Authenticated Same-Origin Fetch + Chunked Base64 Streaming
# ---------------------------------------------------------------------------


def _probe_cdp_page(session: CDPTabSession) -> dict[str, Any]:
    raw = session.eval_js(
        """(() => ({
            url: location.href || '',
            title: document.title || '',
            readyState: document.readyState || '',
            contentType: document.contentType || '',
            body: ((document.body && document.body.innerText) || '').slice(0, 4000)
        }))()""",
        await_promise=False,
        timeout=15.0,
    )
    if not isinstance(raw, dict):
        return {"url": "", "title": "", "readyState": "", "contentType": "", "body": ""}
    return raw


def _wait_for_cdp_load(session: CDPTabSession, *, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    snap: dict[str, Any] = {"url": "", "title": "", "readyState": "", "contentType": "", "body": ""}
    while time.monotonic() < deadline:
        try:
            snap = _probe_cdp_page(session)
        except CDPError:
            time.sleep(0.5)
            continue
        if snap.get("readyState") == "complete" and snap.get("url") not in ("", "about:blank"):
            time.sleep(0.8)
            return _probe_cdp_page(session)
        time.sleep(0.5)
    return snap


def fetch_pdf_in_cdp_tab(
    session: CDPTabSession,
    *,
    requested_url: str,
    dest_pdf_path: Path,
    max_bytes: int = DEFAULT_CDP_MAX_BYTES,
    chunk_size: int = DEFAULT_CDP_CHUNK_BYTES,
) -> tuple[bool, str, int]:
    """Fetch a PDF via in-page `fetch(..., {credentials:'include'})` and stream chunks to disk.

    Never reads or exports cookies. Cleans up its randomized `window` buffer in `finally`.
    Returns `(ok, note, size_bytes)`.
    """
    var_name = f"__getPaperBytes_{secrets.token_hex(6)}"
    dest_pdf_path = dest_pdf_path.expanduser().resolve()
    dest_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = (
        dest_pdf_path.parent / f".{dest_pdf_path.name}.part-{os.getpid()}-{secrets.token_hex(3)}"
    )

    # If Chrome is already rendering the PDF (e.g. ScienceDirect signed S3 URL after redirect),
    # fetch `location.href` (same-origin with cf_clearance!). Otherwise fetch the requested URL
    # so a JS redirect onto an HTML wrapper does not replace the PDF target.
    init_js = f"""(async () => {{
      try {{
        const target = (document.contentType === 'application/pdf') ? location.href : {json.dumps(requested_url)};
        const r = await fetch(target, {{ credentials: 'include' }});
        const ct = r.headers.get('content-type') || '';
        if (!r.ok) {{
          return {{ ok: false, status: r.status, contentType: ct, err: 'HTTP ' + r.status }};
        }}
        const ab = await r.arrayBuffer();
        const bytes = new Uint8Array(ab);
        if (bytes.length > {max_bytes}) {{
          return {{ ok: false, status: r.status, size: bytes.length, err: 'pdf_too_large' }};
        }}
        const head = Array.from(bytes.slice(0, 8));
        const isPdf = bytes.length >= 5 && head[0] === 37 && head[1] === 80 && head[2] === 68 && head[3] === 70 && head[4] === 45;
        if (!isPdf) {{
          return {{ ok: false, status: r.status, size: bytes.length, contentType: ct, head: head, err: 'not_pdf' }};
        }}
        window[{json.dumps(var_name)}] = bytes;
        return {{ ok: true, status: r.status, size: bytes.length, contentType: ct, finalUrl: r.url || location.href }};
      }} catch (e) {{
        return {{ ok: false, err: String(e).slice(0, 200) }};
      }}
    }})()"""

    meta = session.eval_js(init_js, await_promise=True, timeout=120.0)
    if not isinstance(meta, dict) or not meta.get("ok"):
        err = (meta or {}).get("err") if isinstance(meta, dict) else "unknown"
        ct = (meta or {}).get("contentType", "") if isinstance(meta, dict) else ""
        return (
            False,
            f"In-page fetch did not return PDF ({err}; content-type={ct or 'unknown'}).",
            0,
        )

    total_size = int(meta.get("size") or 0)
    if total_size < 1000:
        with contextlib.suppress(Exception):
            session.eval_js(
                f"delete window[{json.dumps(var_name)}]", await_promise=False, timeout=10.0
            )
        return False, f"PDF payload too small ({total_size} bytes).", 0

    try:
        with part_path.open("wb") as fh:
            for offset in range(0, total_size, chunk_size):
                end = min(offset + chunk_size, total_size)
                chunk_js = f"""(() => {{
                  const b = window[{json.dumps(var_name)}];
                  if (!b) return null;
                  const s = b.subarray({offset}, {end});
                  let bin = '';
                  for (let i = 0; i < s.length; i += 0x8000) {{
                    bin += String.fromCharCode.apply(null, s.subarray(i, i + 0x8000));
                  }}
                  return btoa(bin);
                }})()"""
                b64 = session.eval_js(chunk_js, await_promise=False, timeout=60.0)
                if not isinstance(b64, str):
                    raise CDPError("Browser PDF buffer was cleared mid-transfer.")
                fh.write(base64.b64decode(b64))

        with part_path.open("rb") as fh:
            if fh.read(5) != b"%PDF-":
                raise CDPError("Saved CDP stream failed %PDF- magic-byte check.")

        os.replace(part_path, dest_pdf_path)
        return (
            True,
            f"Saved verified PDF via CDP same-origin fetch ({total_size // 1024} KB).",
            total_size,
        )
    except BaseException:
        with contextlib.suppress(OSError):
            if part_path.exists():
                part_path.unlink()
        raise
    finally:
        with contextlib.suppress(Exception):
            session.eval_js(
                f"delete window[{json.dumps(var_name)}]", await_promise=False, timeout=10.0
            )


def save_pdf_via_cdp_browser(
    *,
    paper: PaperRecord,
    dest_pdf_path: Path,
    cdp_url: str = DEFAULT_CDP_URL,
    load_timeout_seconds: float = 20.0,
    assist_wait_seconds: float = 45.0,
    keep_tab_on_failure: bool = True,
    extra_sso_domains: list[str] | tuple[str, ...] | None = None,
    proxy_url_template: str | None = None,
) -> list[BrowserPDFAttempt]:
    """Fetch a paper PDF via a running Chromium browser's CDP endpoint (cross-platform).

    Works on macOS, Linux, and Windows. Never exports cookies or solves CAPTCHAs.
    """
    info = probe_cdp_endpoint(cdp_url)
    if info is None:
        return [
            BrowserPDFAttempt(
                status="unsupported",
                note=(
                    f"CDP endpoint `{cdp_url}` is not reachable. Launch Chrome/Edge with "
                    "`--remote-debugging-port=9222` (or configure `browser.cdp_url`) and sign in "
                    "to your institutional session first."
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

    attempts: list[BrowserPDFAttempt] = []
    for url in candidates:
        target_id = ""
        close_after = True
        try:
            target_id, ws_url = cdp_open_tab(cdp_url, url)
            with SimpleWebSocket(ws_url, timeout=30.0) as ws:
                session = CDPTabSession(ws)
                snap = _wait_for_cdp_load(session, timeout=load_timeout_seconds)

                final_url = str(snap.get("url") or url)
                final_title = str(snap.get("title") or "")
                body_sample = normalize_whitespace(str(snap.get("body") or ""))[:4000]
                verdict = detect_challenge(
                    url=final_url,
                    title=final_title,
                    body_sample=body_sample,
                    extra_sso_domains=extra_sso_domains,
                )

                # Wait calmly in-place if a passive JS interstitial is clearing (never re-navigate!)
                elapsed = 0.0
                if verdict.is_bot_check and assist_wait_seconds > 0:
                    started = time.monotonic()
                    deadline = started + assist_wait_seconds
                    while time.monotonic() < deadline:
                        time.sleep(1.5)
                        snap = _probe_cdp_page(session)
                        final_url = str(snap.get("url") or final_url)
                        final_title = str(snap.get("title") or final_title)
                        body_sample = normalize_whitespace(str(snap.get("body") or ""))[:4000]
                        verdict = detect_challenge(
                            url=final_url,
                            title=final_title,
                            body_sample=body_sample,
                            extra_sso_domains=extra_sso_domains,
                        )
                        if not verdict.is_bot_check:
                            break
                    elapsed = time.monotonic() - started

                if verdict.is_bot_check:
                    close_after = not keep_tab_on_failure
                    attempts.append(
                        BrowserPDFAttempt(
                            status="needs_human",
                            final_url=final_url,
                            final_title=final_title,
                            attempted_url=url,
                            note=(
                                f"Verification wall (`{verdict.marker}`) did not auto-clear within "
                                f"{elapsed:.0f}s; tab left open in your browser for manual check."
                            ),
                            tab_left_open=keep_tab_on_failure,
                            assist_seconds=elapsed,
                        )
                    )
                    return attempts

                if verdict.kind == "sso":
                    close_after = not keep_tab_on_failure
                    attempts.append(
                        BrowserPDFAttempt(
                            status="login_required",
                            final_url=final_url,
                            final_title=final_title,
                            attempted_url=url,
                            note=(
                                f"Publisher redirected to institutional login (`{verdict.marker}`); "
                                "sign in once in your browser tab, then run `get-paper gaps resume`."
                            ),
                            tab_left_open=keep_tab_on_failure,
                            assist_seconds=elapsed,
                        )
                    )
                    return attempts

                if verdict.kind == "http_error":
                    attempts.append(
                        BrowserPDFAttempt(
                            status="ip_blocked",
                            final_url=final_url,
                            final_title=final_title,
                            attempted_url=url,
                            note=(
                                f"Server refused the request (`{verdict.marker}`) — likely off-campus/IP "
                                "block. Connect to campus network or institutional proxy and retry."
                            ),
                        )
                    )
                    return attempts

                if verdict.kind == "paywall":
                    attempts.append(
                        BrowserPDFAttempt(
                            status="not_pdf",
                            final_url=final_url,
                            final_title=final_title,
                            attempted_url=url,
                            note=f"Publisher shows a paywall (`{verdict.marker}`); no institutional entitlement.",
                        )
                    )
                    continue

                ok, note, _size = fetch_pdf_in_cdp_tab(
                    session,
                    requested_url=url,
                    dest_pdf_path=dest_pdf_path,
                )
                if ok:
                    attempts.append(
                        BrowserPDFAttempt(
                            status="saved",
                            pdf_path=dest_pdf_path.expanduser().resolve(),
                            final_url=final_url,
                            final_title=final_title,
                            attempted_url=url,
                            note=note,
                            assist_seconds=elapsed,
                            resolved_by="auto_pass" if elapsed > 0 else "",
                        )
                    )
                    return attempts

                attempts.append(
                    BrowserPDFAttempt(
                        status="not_pdf",
                        final_url=final_url,
                        final_title=final_title,
                        attempted_url=url,
                        note=note,
                        assist_seconds=elapsed,
                    )
                )
        except Exception as exc:
            attempts.append(
                BrowserPDFAttempt(
                    status="failed",
                    attempted_url=url,
                    note=f"CDP fetch error: {exc}",
                )
            )
        finally:
            if target_id and close_after:
                cdp_close_tab(cdp_url, target_id)

    return attempts
