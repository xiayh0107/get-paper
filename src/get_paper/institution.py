"""Institution-neutral library access URL inference and proxy rewriting.

Distributes zero hardcoded university presets. Instead, infers the institutional
authentication route (CAS/SSO, library aggregation portal, CARSI/Shibboleth,
EZproxy, or WebVPN) from a single library resource URL supplied by the user at
runtime, and optionally rewrites paywalled publisher URLs through the user's
configured EZproxy / WebVPN template.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

VALID_INSTITUTION_AUTH_TYPES: tuple[str, ...] = (
    "cas",
    "shibboleth",
    "ezproxy",
    "webvpn",
    "custom",
)

#: Open repositories that should never be routed through an institutional paywall proxy.
_OPEN_REPO_HOSTS: tuple[str, ...] = (
    "arxiv.org",
    "pmc.ncbi.nlm.nih.gov",
    "europepmc.org",
    "ncbi.nlm.nih.gov",
    "zenodo.org",
    "biorxiv.org",
    "medrxiv.org",
)

_PUBLISHER_HOSTS: tuple[str, ...] = (
    "webofscience.com",
    "sciencedirect.com",
    "nature.com",
    "springer.com",
    "wiley.com",
    "ieee.org",
    "cnki.net",
    "cnki.com.cn",
    "acs.org",
    "oup.com",
    "science.org",
    "cell.com",
)


@dataclass(frozen=True)
class InstitutionInference:
    """Inferred institutional library access profile from a user-supplied URL."""

    resource_entry_url: str
    entry_host: str
    entry_type: str  # resource_portal | cas_login | carsi | ezproxy | webvpn | publisher_entry | resource_entry
    auth_type: str  # cas | shibboleth | ezproxy | webvpn | custom
    sso_domains: list[str] = field(default_factory=list)
    service_host: str | None = None
    proxy_url_template: str | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "resource_entry_url": self.resource_entry_url,
            "entry_host": self.entry_host,
            "entry_type": self.entry_type,
            "auth_type": self.auth_type,
            "sso_domains": list(self.sso_domains),
            "service_host": self.service_host,
            "proxy_url_template": self.proxy_url_template,
            "notes": self.notes,
        }


def normalize_sso_domains(raw: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Normalize a comma/whitespace-separated string or list of SSO hostnames."""
    if raw is None:
        return []
    tokens: list[str]
    if isinstance(raw, str):
        tokens = [t.strip() for t in re.split(r"[,\s;]+", raw) if t.strip()]
    else:
        tokens = [str(t).strip() for t in raw if str(t).strip()]

    out: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        candidate = urlsplit(tok).netloc if "://" in tok else tok.split("/", 1)[0]
        candidate = candidate.strip().lower().rstrip(".")
        if candidate and candidate not in seen:
            seen.add(candidate)
            out.append(candidate)
    return out


def infer_institution_from_url(raw_url: str) -> InstitutionInference:
    """Infer library access type, SSO domain(s), and optional proxy template from a resource URL."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise ValueError("Institution URL must not be empty.")
    normalized_url = cleaned if "://" in cleaned else f"https://{cleaned}"
    parsed = urlsplit(normalized_url)
    host = parsed.netloc.lower().strip()
    if not host or "." not in host:
        raise ValueError(f"Could not extract a valid hostname from URL: {raw_url!r}")
    path = parsed.path.lower()
    query = parse_qs(parsed.query)

    service_raw = (query.get("service") or [""])[0].strip()
    service_host = (
        urlsplit(service_raw).netloc.lower() if service_raw and "://" in service_raw else None
    )

    if any(tok in host for tok in ("metaersp", "metaauth")) or host.startswith("uas."):
        return InstitutionInference(
            resource_entry_url=normalized_url,
            entry_host=host,
            entry_type="resource_portal",
            auth_type="cas",
            sso_domains=[host],
            service_host=service_host,
            notes=(
                "Library resource aggregation portal detected. Sign in via this portal once in "
                "your browser, then navigate to databases or publishers."
            ),
        )

    if "/authserver/login" in path or "/cas/login" in path or host.startswith("cas."):
        domains = [host]
        if (
            service_host
            and service_host not in domains
            and any(tok in service_host for tok in ("metaersp", "metaauth", "auth", "sso", "login"))
        ):
            domains.append(service_host)
        return InstitutionInference(
            resource_entry_url=normalized_url,
            entry_host=host,
            entry_type="cas_login",
            auth_type="cas",
            sso_domains=domains,
            service_host=service_host,
            notes=(
                "Institutional CAS/SSO login endpoint detected. "
                + (
                    f"Callback resource host `{service_host}` will be reached after login."
                    if service_host
                    else "Complete sign-in in your browser session once."
                )
            ),
        )

    if "ezproxy" in host or "libproxy" in host:
        scheme = parsed.scheme or "https"
        template = f"{scheme}://{host}/login?url={{url}}"
        return InstitutionInference(
            resource_entry_url=normalized_url,
            entry_host=host,
            entry_type="ezproxy",
            auth_type="ezproxy",
            sso_domains=[host],
            service_host=service_host,
            proxy_url_template=template,
            notes=(
                f"EZproxy / library remote proxy detected. Rewrites paywalled URLs via `{template}`."
            ),
        )

    if "webvpn" in host or host.startswith("vpn.") or ".vpn." in host:
        return InstitutionInference(
            resource_entry_url=normalized_url,
            entry_host=host,
            entry_type="webvpn",
            auth_type="webvpn",
            sso_domains=[host],
            service_host=service_host,
            notes=(
                "Institutional WebVPN portal detected. Sign in to WebVPN in your browser first; "
                "set `institution.proxy_url_template` manually only if your WebVPN supports plain URL templates."
            ),
        )

    if (
        "carsi" in host
        or "shibboleth" in path
        or "/idp/" in path
        or host.startswith("idp.")
        or "openathens" in host
    ):
        return InstitutionInference(
            resource_entry_url=normalized_url,
            entry_host=host,
            entry_type="carsi",
            auth_type="shibboleth",
            sso_domains=[host],
            service_host=service_host,
            notes=(
                "CARSI / Shibboleth / OpenAthens federated authentication detected. "
                "Sign in once via your institution's IdP in your browser."
            ),
        )

    if any(host == p or host.endswith(f".{p}") for p in _PUBLISHER_HOSTS):
        return InstitutionInference(
            resource_entry_url=normalized_url,
            entry_host=host,
            entry_type="publisher_entry",
            auth_type="custom",
            sso_domains=[],
            service_host=service_host,
            notes=(
                "Direct publisher or scholarly database URL detected. If you access it via a "
                "campus library portal or proxy off-campus, supply the portal/proxy URL instead."
            ),
        )

    sso_guess = (
        [host]
        if any(tok in host or tok in path for tok in ("login", "signin", "auth", "sso", "idp"))
        else []
    )
    return InstitutionInference(
        resource_entry_url=normalized_url,
        entry_host=host,
        entry_type="resource_entry",
        auth_type="custom",
        sso_domains=sso_guess,
        service_host=service_host,
        notes="Custom library resource entry URL recorded.",
    )


def apply_institution_proxy(url: str, proxy_url_template: str | None) -> str:
    """Rewrite a paywalled publisher/DOI URL through a user-configured proxy template.

    Supports `{url}` (raw) and `{url_encoded}` (percent-encoded) placeholders.
    Leaves open repositories and already-proxied URLs untouched.
    """
    raw = (url or "").strip()
    tmpl = (proxy_url_template or "").strip()
    if not raw or not tmpl or not raw.startswith(("http://", "https://")):
        return raw
    if "{url}" not in tmpl and "{url_encoded}" not in tmpl:
        return raw

    try:
        target_host = urlsplit(raw).netloc.lower()
        proxy_host = urlsplit(tmpl.replace("{url}", "").replace("{url_encoded}", "")).netloc.lower()
    except Exception:
        return raw

    if proxy_host and target_host == proxy_host:
        return raw
    if any(target_host == h or target_host.endswith(f".{h}") for h in _OPEN_REPO_HOSTS):
        return raw

    rewritten = tmpl.replace("{url_encoded}", quote(raw, safe=""))
    rewritten = rewritten.replace("{url}", raw)
    return rewritten
