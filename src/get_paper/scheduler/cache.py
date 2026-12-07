"""Policy-aware disk response cache with SHA-256 integrity envelopes."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from get_paper.models import utc_now_iso


class PolicyAwareCache:
    """File-backed API response cache isolated by source, API name, query hash, and policy_profile."""

    def __init__(self, cache_dir: Path, policy_profile: str = "academic_research") -> None:
        self.cache_dir = cache_dir
        self.policy_profile = policy_profile

    @staticmethod
    def compute_hash(data: Any) -> str:
        raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _entry_path(self, source: str, api_name: str, query_hash: str) -> Path:
        digest = query_hash.removeprefix("sha256:")
        safe_api = "".join(
            ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in api_name.lower()
        )
        return self.cache_dir / source / safe_api / f"{digest}.json"

    def get(
        self,
        source: str,
        api_name: str,
        params: dict[str, Any],
        ttl_seconds: int,
    ) -> dict[str, Any] | None:
        if ttl_seconds <= 0:
            return None
        query_hash = self.compute_hash(params)
        path = self._entry_path(source, api_name, query_hash)
        if not path.exists():
            return None

        try:
            envelope = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

        # Never serve cached data from a mismatched compliance policy profile
        if envelope.get("policy_profile") != self.policy_profile:
            return None

        stored_epoch = envelope.get("retrieved_epoch")
        if stored_epoch is None or (time.time() - float(stored_epoch)) > ttl_seconds:
            return None

        payload = envelope.get("payload")
        if not isinstance(payload, dict):
            return None
        return payload

    def set(
        self,
        source: str,
        api_name: str,
        params: dict[str, Any],
        payload: dict[str, Any],
        ttl_seconds: int,
        quota_remaining: int | None = None,
    ) -> Path | None:
        if ttl_seconds <= 0:
            return None
        query_hash = self.compute_hash(params)
        response_hash = self.compute_hash(payload)
        path = self._entry_path(source, api_name, query_hash)
        path.parent.mkdir(parents=True, exist_ok=True)

        envelope = {
            "source": source,
            "api": api_name,
            "query_hash": query_hash,
            "response_hash": response_hash,
            "retrieved_at": utc_now_iso(),
            "retrieved_epoch": time.time(),
            "ttl_seconds": ttl_seconds,
            "policy_profile": self.policy_profile,
            "quota_remaining": quota_remaining,
            "payload": payload,
        }
        path.write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")
        return path
