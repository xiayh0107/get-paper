"""Centralized secret redaction and atomic file persistence utilities.

Ensures API keys, institutional tokens, cookies, and Bearer credentials are never
persisted into run audit logs (`runs/*.json`), grab manifests (`meta.json`), or
error strings, and that file writes use temp-file + `os.replace` atomic renames.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

#: Dict keys whose values are secrets and must be redacted/omitted when serializing manifests.
_SECRET_KEY_RE = re.compile(
    r"(?:^|_)(?:api[_-]?key|apikey|secret|password|cookie|cookies|session|"
    r"authtoken|insttoken|tdm[_-]?token|access[_-]?token|authorization)(?:$|_)",
    re.IGNORECASE,
)

#: Safe metadata key suffixes (booleans, provenance labels, env-var names) that are NOT secrets.
_SAFE_KEY_SUFFIXES: tuple[str, ...] = (
    "_set",
    "_source",
    "_configured",
    "_ready",
    "_env",
    "_count",
)

#: Query-string parameter names carrying credentials in URLs.
_SECRET_QUERY_PARAM_RE = re.compile(
    r"^(?:api[_-]?key|apikey|secret|password|authtoken|insttoken|"
    r"tdm[_-]?token|access[_-]?token|authorization|token)$",
    re.IGNORECASE,
)

#: Regex fallback for stripping secret query parameters embedded in arbitrary prose/notes.
_INLINE_QUERY_SECRET_RE = re.compile(
    r"([?&](?:api[_-]?key|apikey|secret|password|authtoken|insttoken|"
    r"tdm[_-]?token|access[_-]?token|authorization)=)[^&#\s\"'<>]*",
    re.IGNORECASE,
)

_BEARER_RE = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)


def is_secret_key(key: str) -> bool:
    """Return True when a dictionary key name denotes a sensitive credential value."""
    low = key.strip().lower()
    if any(low.endswith(suf) for suf in _SAFE_KEY_SUFFIXES):
        return False
    return bool(_SECRET_KEY_RE.search(low))


def redact_url(url: str) -> str:
    """Redact sensitive query parameters from a URL while preserving structure."""
    raw = (url or "").strip()
    if not raw or "?" not in raw:
        return redact_string(raw)
    try:
        parts = urlsplit(raw)
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        changed = False
        cleaned: list[tuple[str, str]] = []
        for k, v in pairs:
            if _SECRET_QUERY_PARAM_RE.match(k):
                cleaned.append((k, "[REDACTED]"))
                changed = True
            else:
                cleaned.append((k, v))
        if not changed:
            return redact_string(raw)
        new_query = urlencode(cleaned, safe="[]")
        return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))
    except Exception:
        return redact_string(raw)


def redact_string(value: str) -> str:
    """Redact secret query parameters and Bearer tokens from free-form strings."""
    if not value:
        return value
    out = _INLINE_QUERY_SECRET_RE.sub(r"\1[REDACTED]", value)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    return out


def redact_payload(value: Any) -> Any:
    """Recursively redact sensitive keys, secret query params, and Bearer tokens."""
    if isinstance(value, str):
        return redact_string(value)
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    if isinstance(value, tuple):
        return [redact_payload(item) for item in value]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if is_secret_key(key_str):
                continue
            result[k] = redact_payload(v)
        return result
    return value


def atomic_write_bytes(dest: Path, data: bytes) -> Path:
    """Atomically write `data` to `dest` via a sibling temp file + `os.replace`."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except BaseException:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    return dest


def atomic_write_text(dest: Path, text: str, *, encoding: str = "utf-8") -> Path:
    """Atomically write UTF-8 text to `dest` via a sibling temp file + `os.replace`."""
    return atomic_write_bytes(dest, text.encode(encoding))


def atomic_write_json(dest: Path, payload: Any, *, redact: bool = True) -> Path:
    """Serialize `payload` to formatted JSON (redacted by default) and write atomically."""
    safe_payload = redact_payload(payload) if redact else payload
    rendered = json.dumps(safe_payload, indent=2, ensure_ascii=False) + "\n"
    return atomic_write_text(dest, rendered)
