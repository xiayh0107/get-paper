"""XDG user-level configuration & credentials (`~/.config/get-paper/config.toml`).

Keeps sensitive API keys and personal defaults strictly outside Git repositories
and shell rc files, with private POSIX file permissions (`0o600`).
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from get_paper.institution import VALID_INSTITUTION_AUTH_TYPES, normalize_sso_domains

USER_CONFIG_ENV_VAR = "GET_PAPER_CONFIG"
USER_CONFIG_DIR_NAME = "get-paper"
USER_CONFIG_FILENAME = "config.toml"
VALID_BROWSER_MODES = ("agent", "cdp", "opencli", "system", "zotero")

SUPPORTED_CONFIG_KEYS: dict[str, dict[str, Any]] = {
    "openalex.mailto": {
        "section": "openalex",
        "field": "mailto",
        "type": "str",
        "secret": False,
        "description": "Email address for OpenAlex Polite Pool routing.",
    },
    "openalex.api_key": {
        "section": "openalex",
        "field": "api_key",
        "type": "str",
        "secret": True,
        "description": "OpenAlex API key (stored privately with chmod 600).",
    },
    "openalex.requests_per_second": {
        "section": "openalex",
        "field": "requests_per_second",
        "type": "float",
        "secret": False,
        "description": "Default OpenAlex request rate limit (0 < rps <= 10).",
    },
    "elsevier.api_key": {
        "section": "elsevier",
        "field": "api_key",
        "type": "str",
        "secret": True,
        "description": "Elsevier Developer Portal API key for ScienceDirect / Scopus (chmod 600).",
    },
    "elsevier.insttoken": {
        "section": "elsevier",
        "field": "insttoken",
        "type": "str",
        "secret": True,
        "description": "Optional Elsevier Institutional Token for off-campus subscription access.",
    },
    "elsevier.requests_per_second": {
        "section": "elsevier",
        "field": "requests_per_second",
        "type": "float",
        "secret": False,
        "description": "Default Elsevier ScienceDirect request rate limit (0 < rps <= 10).",
    },
    "wiley.tdm_token": {
        "section": "wiley",
        "field": "tdm_token",
        "type": "str",
        "secret": True,
        "description": "Wiley TDM Client API token (Wiley-TDM-Client-Token header, chmod 600).",
    },
    "wiley.requests_per_second": {
        "section": "wiley",
        "field": "requests_per_second",
        "type": "float",
        "secret": False,
        "description": "Default Wiley TDM rate limit (default 0.1 = 1 req/10s per 60 req/10 min rule; max 3.0).",
    },
    "springer.api_key": {
        "section": "springer",
        "field": "api_key",
        "type": "str",
        "secret": True,
        "description": "Springer Nature Developer API key (for /openaccess/jats; also reused for TDM if tdm_api_key unset).",
    },
    "springer.tdm_api_key": {
        "section": "springer",
        "field": "tdm_api_key",
        "type": "str",
        "secret": True,
        "description": "Optional separate Springer Nature TDM API key (or combined KEY/METRIC) for /xmldata/jats.",
    },
    "springer.api_metric": {
        "section": "springer",
        "field": "api_metric",
        "type": "str",
        "secret": False,
        "description": "Springer Nature TDM API metric suffix (from Developer Portal eye icon, sent as api_key/api_metric).",
    },
    "springer.requests_per_second": {
        "section": "springer",
        "field": "requests_per_second",
        "type": "float",
        "secret": False,
        "description": "Default Springer Nature API rate limit (0 < rps <= 10, default 2.0).",
    },
    "ncbi.email": {
        "section": "ncbi",
        "field": "email",
        "type": "str",
        "secret": False,
        "description": "Email registered with NCBI for PubMed E-utilities (falls back to openalex.mailto).",
    },
    "ncbi.api_key": {
        "section": "ncbi",
        "field": "api_key",
        "type": "str",
        "secret": True,
        "description": "Optional free NCBI E-utilities API key (raises PubMed limit from 3 to 10 req/s).",
    },
    "ncbi.requests_per_second": {
        "section": "ncbi",
        "field": "requests_per_second",
        "type": "float",
        "secret": False,
        "description": "PubMed E-utilities rate limit (0 < rps <= 10; defaults to 9.0 with key, 2.8 without).",
    },
    "browser.mode": {
        "section": "browser",
        "field": "mode",
        "type": "str",
        "secret": False,
        "description": "Browser channel for institutional PDF gaps: agent | cdp | opencli | system | zotero.",
    },
    "browser.app": {
        "section": "browser",
        "field": "app",
        "type": "str",
        "secret": False,
        "description": "Preferred desktop browser app (e.g. 'Google Chrome', 'Arc', 'Safari', 'Firefox', 'Microsoft Edge').",
    },
    "browser.downloads_dir": {
        "section": "browser",
        "field": "downloads_dir",
        "type": "str",
        "secret": False,
        "description": "Default directory to scan for downloaded/Zotero PDFs (e.g. '~/Downloads' or '~/Zotero/storage').",
    },
    "browser.cdp_url": {
        "section": "browser",
        "field": "cdp_url",
        "type": "str",
        "secret": False,
        "description": "Optional Chromium DevTools Protocol URL (e.g. 'http://127.0.0.1:9222') for cross-platform same-origin PDF fetch.",
    },
    "browser.opencli_profile": {
        "section": "browser",
        "field": "opencli_profile",
        "type": "str",
        "secret": False,
        "description": "Optional `opencli profile list` profile ID when multiple Browser Bridge profiles are connected.",
    },
    "institution.portal_url": {
        "section": "institution",
        "field": "portal_url",
        "type": "str",
        "secret": False,
        "description": "Library electronic resources portal or institutional login entry URL (set via `config infer-institution`).",
    },
    "institution.auth_type": {
        "section": "institution",
        "field": "auth_type",
        "type": "str",
        "secret": False,
        "description": "Inferred institutional auth type: cas | shibboleth | ezproxy | webvpn | custom.",
    },
    "institution.sso_domains": {
        "section": "institution",
        "field": "sso_domains",
        "type": "str_list",
        "secret": False,
        "description": "Comma-separated institutional SSO/proxy hostnames recognized as login walls (e.g. 'cas.uni.edu,idp.uni.edu').",
    },
    "institution.proxy_url_template": {
        "section": "institution",
        "field": "proxy_url_template",
        "type": "str",
        "secret": False,
        "description": "Optional EZproxy/WebVPN URL template with `{url}` or `{url_encoded}` placeholder.",
    },
    "s2.api_key": {
        "section": "s2",
        "field": "api_key",
        "type": "str",
        "secret": True,
        "description": "Optional Semantic Scholar Academic Graph API key (raises polite limit to 5 req/s, chmod 600).",
    },
    "s2.requests_per_second": {
        "section": "s2",
        "field": "requests_per_second",
        "type": "float",
        "secret": False,
        "description": "Default Semantic Scholar request rate limit (0 < rps <= 10; defaults to 5.0 with key, 1.0 without).",
    },
    "unpaywall.email": {
        "section": "unpaywall",
        "field": "email",
        "type": "str",
        "secret": False,
        "description": "Email for Unpaywall v2 OA lookup API (falls back to openalex.mailto).",
    },
}


class UserConfigError(ValueError):
    """Raised when the user-level config.toml is malformed or invalid."""


def _clean_optional_str(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


class UserOpenAlexConfig(BaseModel):
    mailto: str | None = None
    api_key: str | None = None
    requests_per_second: float | None = Field(default=None, gt=0.0, le=10.0)

    @field_validator("mailto", "api_key", mode="before")
    @classmethod
    def _strip_empty_strings(cls, value: Any) -> Any:
        return _clean_optional_str(value)


class UserElsevierConfig(BaseModel):
    api_key: str | None = None
    insttoken: str | None = None
    requests_per_second: float | None = Field(default=None, gt=0.0, le=10.0)

    @field_validator("api_key", "insttoken", mode="before")
    @classmethod
    def _strip_empty_strings(cls, value: Any) -> Any:
        return _clean_optional_str(value)


class UserWileyConfig(BaseModel):
    tdm_token: str | None = None
    requests_per_second: float | None = Field(default=None, gt=0.0, le=3.0)

    @field_validator("tdm_token", mode="before")
    @classmethod
    def _strip_empty_strings(cls, value: Any) -> Any:
        return _clean_optional_str(value)


class UserSpringerConfig(BaseModel):
    api_key: str | None = None
    tdm_api_key: str | None = None
    api_metric: str | None = None
    requests_per_second: float | None = Field(default=None, gt=0.0, le=10.0)

    @field_validator("api_key", "tdm_api_key", "api_metric", mode="before")
    @classmethod
    def _strip_empty_strings(cls, value: Any) -> Any:
        return _clean_optional_str(value)


class UserNcbiConfig(BaseModel):
    email: str | None = None
    api_key: str | None = None
    requests_per_second: float | None = Field(default=None, gt=0.0, le=10.0)

    @field_validator("email", "api_key", mode="before")
    @classmethod
    def _strip_empty_strings(cls, value: Any) -> Any:
        return _clean_optional_str(value)


class UserBrowserConfig(BaseModel):
    mode: str | None = None
    app: str | None = None
    downloads_dir: str | None = None
    cdp_url: str | None = None
    opencli_profile: str | None = None

    @field_validator("mode", "app", "downloads_dir", "cdp_url", "opencli_profile", mode="before")
    @classmethod
    def _strip_empty_strings(cls, value: Any) -> Any:
        return _clean_optional_str(value)

    @field_validator("mode")
    @classmethod
    def _validate_mode(cls, value: str | None) -> str | None:
        if value is None:
            return None
        low = value.lower()
        if low not in VALID_BROWSER_MODES:
            raise ValueError(
                f"Unsupported browser.mode '{value}'. Choose from: {', '.join(VALID_BROWSER_MODES)}"
            )
        return low

    @field_validator("cdp_url")
    @classmethod
    def _validate_cdp_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.startswith(("http://", "https://")):
            raise ValueError(
                f"browser.cdp_url must start with http:// or https:// (e.g. 'http://127.0.0.1:9222'); got {value!r}"
            )
        return value.rstrip("/")


class UserInstitutionConfig(BaseModel):
    portal_url: str | None = None
    auth_type: str | None = None
    sso_domains: list[str] = Field(default_factory=list)
    proxy_url_template: str | None = None

    @field_validator("portal_url", "auth_type", "proxy_url_template", mode="before")
    @classmethod
    def _strip_empty_strings(cls, value: Any) -> Any:
        return _clean_optional_str(value)

    @field_validator("auth_type")
    @classmethod
    def _validate_auth_type(cls, value: str | None) -> str | None:
        if value is None:
            return None
        low = value.lower()
        if low not in VALID_INSTITUTION_AUTH_TYPES:
            raise ValueError(
                f"Unsupported institution.auth_type '{value}'. Choose from: {', '.join(VALID_INSTITUTION_AUTH_TYPES)}"
            )
        return low

    @field_validator("sso_domains", mode="before")
    @classmethod
    def _normalize_domains(cls, value: Any) -> list[str]:
        return normalize_sso_domains(value)

    @field_validator("proxy_url_template")
    @classmethod
    def _validate_proxy_template(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if "{url}" not in value and "{url_encoded}" not in value:
            raise ValueError(
                "institution.proxy_url_template must include `{url}` or `{url_encoded}` placeholder."
            )
        return value


class UserS2Config(BaseModel):
    api_key: str | None = None
    requests_per_second: float | None = Field(default=None, gt=0.0, le=10.0)

    @field_validator("api_key", mode="before")
    @classmethod
    def _strip_empty_strings(cls, value: Any) -> Any:
        return _clean_optional_str(value)


class UserUnpaywallConfig(BaseModel):
    email: str | None = None

    @field_validator("email", mode="before")
    @classmethod
    def _strip_empty_strings(cls, value: Any) -> Any:
        return _clean_optional_str(value)


class UserConfig(BaseModel):
    """User-wide preferences and credentials stored in ~/.config/get-paper/config.toml."""

    model_config = ConfigDict(extra="allow")

    openalex: UserOpenAlexConfig = Field(default_factory=UserOpenAlexConfig)
    elsevier: UserElsevierConfig = Field(default_factory=UserElsevierConfig)
    wiley: UserWileyConfig = Field(default_factory=UserWileyConfig)
    springer: UserSpringerConfig = Field(default_factory=UserSpringerConfig)
    ncbi: UserNcbiConfig = Field(default_factory=UserNcbiConfig)
    browser: UserBrowserConfig = Field(default_factory=UserBrowserConfig)
    institution: UserInstitutionConfig = Field(default_factory=UserInstitutionConfig)
    s2: UserS2Config = Field(default_factory=UserS2Config)
    unpaywall: UserUnpaywallConfig = Field(default_factory=UserUnpaywallConfig)

    def has_secrets(self) -> bool:
        if (
            self.openalex.api_key
            or self.elsevier.api_key
            or self.elsevier.insttoken
            or self.wiley.tdm_token
            or self.springer.api_key
            or self.springer.tdm_api_key
            or self.ncbi.api_key
            or self.s2.api_key
        ):
            return True
        extra = self.model_extra or {}
        for section in extra.values():
            if isinstance(section, dict):
                for key, val in section.items():
                    if any(tok in key.lower() for tok in ("key", "token", "secret")) and val:
                        return True
        return False


def user_config_path() -> Path:
    """Resolve the active user config path honoring GET_PAPER_CONFIG and XDG_CONFIG_HOME."""
    override = os.environ.get(USER_CONFIG_ENV_VAR, "").strip()
    if override:
        return Path(override).expanduser().resolve()

    xdg_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_home).expanduser().resolve() if xdg_home else Path.home() / ".config"
    return base / USER_CONFIG_DIR_NAME / USER_CONFIG_FILENAME


def mask_secret(value: str | None) -> str | None:
    """Return a masked display string for sensitive credentials."""
    if not value:
        return None
    if len(value) <= 8:
        return "****"
    return f"{value[:4]}...{value[-4:]}"


def _safe_exists(target: Path) -> bool:
    try:
        return target.exists()
    except PermissionError:
        return False


def check_config_permissions(path: Path | None = None) -> str | None:
    """Return a warning if an existing config file containing secrets is group/world-accessible."""
    if os.name != "posix":
        return None
    target = path or user_config_path()
    if not _safe_exists(target):
        return None
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except OSError:
        return None
    if (mode & 0o077) != 0:
        return (
            f"Permissions on {target} are {oct(mode)} (group/world accessible). "
            f"Run `chmod 600 {target}` to protect credentials."
        )
    return None


def load_user_config(
    path: Path | None = None,
    *,
    ignore_permission_error: bool = False,
) -> UserConfig:
    """Load user config from disk; return empty defaults if the file does not exist."""
    target = path or user_config_path()
    try:
        exists = target.exists()
    except PermissionError as exc:
        if ignore_permission_error:
            return UserConfig()
        raise UserConfigError(f"Permission denied accessing user config {target}: {exc}") from exc

    if not exists:
        return UserConfig()

    try:
        raw_text = target.read_text(encoding="utf-8")
        data = tomllib.loads(raw_text)
    except PermissionError as exc:
        if ignore_permission_error:
            return UserConfig()
        raise UserConfigError(f"Permission denied reading user config {target}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise UserConfigError(f"Failed to parse TOML in {target}: {exc}") from exc
    except OSError as exc:
        raise UserConfigError(f"Failed to read user config {target}: {exc}") from exc

    if not isinstance(data, dict):
        raise UserConfigError(f"Invalid user config in {target}: expected a TOML table.")

    try:
        return UserConfig.model_validate(data)
    except ValidationError as exc:
        raise UserConfigError(f"Invalid user config schema in {target}:\n{exc}") from exc


def _format_toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ", ".join(_format_toml_value(item) for item in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


def render_user_config_toml(cfg: UserConfig) -> str:
    """Render a clean, human-editable TOML config preserving unknown future sections."""
    lines = [
        "# get-paper user-level configuration & credentials (chmod 600 — keep out of Git)",
        "# Location: ~/.config/get-paper/config.toml (override via XDG_CONFIG_HOME or GET_PAPER_CONFIG)",
        "# Precedence: CLI flag > environment variable > project literature.yml > this file",
        "",
        "[openalex]",
        f"mailto = {_format_toml_value(cfg.openalex.mailto or '')}",
        f"api_key = {_format_toml_value(cfg.openalex.api_key or '')}",
    ]
    if cfg.openalex.requests_per_second is not None:
        lines.append(
            f"requests_per_second = {_format_toml_value(cfg.openalex.requests_per_second)}"
        )
    else:
        lines.append("# requests_per_second = 5.0")

    lines.extend(
        [
            "",
            "[elsevier]",
            f"api_key = {_format_toml_value(cfg.elsevier.api_key or '')}",
            f"insttoken = {_format_toml_value(cfg.elsevier.insttoken or '')}",
        ]
    )
    if cfg.elsevier.requests_per_second is not None:
        lines.append(
            f"requests_per_second = {_format_toml_value(cfg.elsevier.requests_per_second)}"
        )
    else:
        lines.append("# requests_per_second = 5.0")

    lines.extend(
        [
            "",
            "[wiley]",
            f"tdm_token = {_format_toml_value(cfg.wiley.tdm_token or '')}",
        ]
    )
    if cfg.wiley.requests_per_second is not None:
        lines.append(f"requests_per_second = {_format_toml_value(cfg.wiley.requests_per_second)}")
    else:
        lines.append("# requests_per_second = 0.1  # 1 req/10s honors Wiley's 60 req/10 min limit")

    lines.extend(
        [
            "",
            "[springer]",
            f"api_key = {_format_toml_value(cfg.springer.api_key or '')}",
            f"tdm_api_key = {_format_toml_value(cfg.springer.tdm_api_key or '')}",
            f"api_metric = {_format_toml_value(cfg.springer.api_metric or '')}",
        ]
    )
    if cfg.springer.requests_per_second is not None:
        lines.append(
            f"requests_per_second = {_format_toml_value(cfg.springer.requests_per_second)}"
        )
    else:
        lines.append("# requests_per_second = 2.0")

    lines.extend(
        [
            "",
            "[ncbi]",
            f"email = {_format_toml_value(cfg.ncbi.email or '')}",
            f"api_key = {_format_toml_value(cfg.ncbi.api_key or '')}",
        ]
    )
    if cfg.ncbi.requests_per_second is not None:
        lines.append(f"requests_per_second = {_format_toml_value(cfg.ncbi.requests_per_second)}")
    else:
        lines.append("# requests_per_second = 9.0  # auto: 9.0 with api_key, 2.8 without")

    lines.extend(
        [
            "",
            "[browser]",
            f"mode = {_format_toml_value(cfg.browser.mode or '')}",
            f"app = {_format_toml_value(cfg.browser.app or '')}",
            f"downloads_dir = {_format_toml_value(cfg.browser.downloads_dir or '')}",
            f"cdp_url = {_format_toml_value(cfg.browser.cdp_url or '')}",
            f"opencli_profile = {_format_toml_value(cfg.browser.opencli_profile or '')}",
            "",
            "[institution]",
            f"portal_url = {_format_toml_value(cfg.institution.portal_url or '')}",
            f"auth_type = {_format_toml_value(cfg.institution.auth_type or '')}",
            f"sso_domains = {_format_toml_value(cfg.institution.sso_domains)}",
            f"proxy_url_template = {_format_toml_value(cfg.institution.proxy_url_template or '')}",
            "",
            "[s2]",
            f"api_key = {_format_toml_value(cfg.s2.api_key or '')}",
        ]
    )
    if cfg.s2.requests_per_second is not None:
        lines.append(f"requests_per_second = {_format_toml_value(cfg.s2.requests_per_second)}")
    else:
        lines.append("# requests_per_second = 5.0  # auto: 5.0 with api_key, 1.0 without")

    lines.extend(
        [
            "",
            "[unpaywall]",
            f"email = {_format_toml_value(cfg.unpaywall.email or '')}",
        ]
    )

    extra = cfg.model_extra or {}
    for section_name in sorted(extra):
        section_val = extra[section_name]
        if isinstance(section_val, dict):
            lines.append("")
            lines.append(f"[{section_name}]")
            for k, v in section_val.items():
                if v is not None and not isinstance(v, dict):
                    lines.append(f"{k} = {_format_toml_value(v)}")

    lines.append("")
    return "\n".join(lines)


def _write_private_text(target: Path, content: str) -> None:
    """Write text to target with owner-only (0o600) permissions on POSIX."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix" and target.parent.name == USER_CONFIG_DIR_NAME:
        with contextlib.suppress(OSError):
            os.chmod(target.parent, 0o700)

    if os.name == "posix":
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
        finally:
            with contextlib.suppress(OSError):
                os.chmod(target, 0o600)
    else:
        target.write_text(content, encoding="utf-8")


def save_user_config(cfg: UserConfig, path: Path | None = None) -> Path:
    """Persist validated UserConfig to disk with private file permissions."""
    target = path or user_config_path()
    rendered = render_user_config_toml(cfg)
    _write_private_text(target, rendered)
    return target


def init_user_config(path: Path | None = None, *, force: bool = False) -> tuple[Path, bool]:
    """Create a starter ~/.config/get-paper/config.toml template if absent (or when force=True).

    Returns `(path, created_or_overwritten)`.
    """
    target = path or user_config_path()
    if target.exists() and not force:
        return target, False
    save_user_config(UserConfig(), target)
    return target, True


def set_user_config_value(
    key: str,
    raw_value: str,
    *,
    path: Path | None = None,
) -> tuple[Path, UserConfig]:
    """Validate and set a supported dotted key in user config.toml."""
    spec = SUPPORTED_CONFIG_KEYS.get(key)
    if spec is None:
        valid = ", ".join(sorted(SUPPORTED_CONFIG_KEYS))
        raise UserConfigError(f"Unsupported config key '{key}'. Supported keys: {valid}")

    target = path or user_config_path()
    cfg = load_user_config(target)
    data = cfg.model_dump()
    section = spec["section"]
    field = spec["field"]

    parsed_value: Any
    if spec["type"] == "float":
        try:
            parsed_value = float(raw_value.strip())
        except ValueError as exc:
            raise UserConfigError(f"Invalid float value for '{key}': {raw_value!r}") from exc
    elif spec["type"] == "str_list":
        parsed_value = normalize_sso_domains(raw_value)
    else:
        parsed_value = raw_value.strip()

    data.setdefault(section, {})[field] = parsed_value
    try:
        updated = UserConfig.model_validate(data)
    except ValidationError as exc:
        raise UserConfigError(f"Invalid value for '{key}':\n{exc}") from exc

    save_user_config(updated, target)
    return target, updated


def unset_user_config_value(
    key: str,
    *,
    path: Path | None = None,
) -> tuple[Path, UserConfig]:
    """Clear a supported dotted key in user config.toml."""
    spec = SUPPORTED_CONFIG_KEYS.get(key)
    if spec is None:
        valid = ", ".join(sorted(SUPPORTED_CONFIG_KEYS))
        raise UserConfigError(f"Unsupported config key '{key}'. Supported keys: {valid}")

    target = path or user_config_path()
    cfg = load_user_config(target)
    data = cfg.model_dump()
    empty_val: Any = [] if spec["type"] == "str_list" else None
    data.setdefault(spec["section"], {})[spec["field"]] = empty_val
    updated = UserConfig.model_validate(data)
    save_user_config(updated, target)
    return target, updated


@dataclass(frozen=True)
class EffectiveOpenAlexAuth:
    mailto: str | None
    mailto_source: str
    api_key: str | None
    api_key_source: str
    requests_per_second: float
    requests_per_second_source: str
    config_path: Path
    config_exists: bool
    permission_warning: str | None = None


def resolve_effective_openalex_auth(
    *,
    cli_mailto: str | None = None,
    project_mailto: str | None = None,
    project_api_key_env: str = "OPENALEX_API_KEY",
    project_rps: float | None = None,
    user_config: UserConfig | None = None,
    config_path: Path | None = None,
) -> EffectiveOpenAlexAuth:
    """Resolve OpenAlex credentials & rate limit with clear precedence and provenance."""
    target = config_path or user_config_path()
    implicit_default = config_path is None and not os.environ.get(USER_CONFIG_ENV_VAR, "").strip()
    loaded = (
        user_config
        if user_config is not None
        else load_user_config(target, ignore_permission_error=implicit_default)
    )

    # 1. mailto: CLI flag > env OPENALEX_MAILTO > project literature.yml > user config.toml
    env_mailto = _clean_optional_str(os.environ.get("OPENALEX_MAILTO"))
    clean_cli_mailto = _clean_optional_str(cli_mailto)
    clean_proj_mailto = _clean_optional_str(project_mailto)

    if clean_cli_mailto:
        mailto, mailto_src = clean_cli_mailto, "cli"
    elif env_mailto:
        mailto, mailto_src = env_mailto, "env:OPENALEX_MAILTO"
    elif clean_proj_mailto:
        mailto, mailto_src = clean_proj_mailto, "literature.yml"
    elif loaded.openalex.mailto:
        mailto, mailto_src = loaded.openalex.mailto, "user_config"
    else:
        mailto, mailto_src = None, "unset"

    # 2. api_key: env (project_api_key_env, default OPENALEX_API_KEY) > user config.toml
    env_key = _clean_optional_str(os.environ.get(project_api_key_env))
    if env_key:
        api_key, api_key_src = env_key, f"env:{project_api_key_env}"
    elif loaded.openalex.api_key:
        api_key, api_key_src = loaded.openalex.api_key, "user_config"
    else:
        api_key, api_key_src = None, "unset"

    # 3. requests_per_second: project literature.yml > user config.toml > default 5.0
    if project_rps is not None:
        rps, rps_src = project_rps, "literature.yml"
    elif loaded.openalex.requests_per_second is not None:
        rps, rps_src = loaded.openalex.requests_per_second, "user_config"
    else:
        rps, rps_src = 5.0, "default"

    warn = check_config_permissions(target) if loaded.has_secrets() else None

    return EffectiveOpenAlexAuth(
        mailto=mailto,
        mailto_source=mailto_src,
        api_key=api_key,
        api_key_source=api_key_src,
        requests_per_second=rps,
        requests_per_second_source=rps_src,
        config_path=target,
        config_exists=_safe_exists(target),
        permission_warning=warn,
    )


@dataclass(frozen=True)
class EffectiveElsevierAuth:
    api_key: str | None
    api_key_source: str
    insttoken: str | None
    insttoken_source: str
    requests_per_second: float
    requests_per_second_source: str
    config_path: Path
    config_exists: bool
    permission_warning: str | None = None


def resolve_effective_elsevier_auth(
    *,
    api_key_env: str = "ELSEVIER_API_KEY",
    insttoken_env: str = "ELSEVIER_INSTTOKEN",
    project_rps: float | None = None,
    user_config: UserConfig | None = None,
    config_path: Path | None = None,
) -> EffectiveElsevierAuth:
    """Resolve Elsevier ScienceDirect credentials & rate limit with provenance."""
    target = config_path or user_config_path()
    implicit_default = config_path is None and not os.environ.get(USER_CONFIG_ENV_VAR, "").strip()
    loaded = (
        user_config
        if user_config is not None
        else load_user_config(target, ignore_permission_error=implicit_default)
    )

    env_key = _clean_optional_str(os.environ.get(api_key_env))
    if env_key:
        api_key, api_key_src = env_key, f"env:{api_key_env}"
    elif loaded.elsevier.api_key:
        api_key, api_key_src = loaded.elsevier.api_key, "user_config"
    else:
        api_key, api_key_src = None, "unset"

    env_inst = _clean_optional_str(os.environ.get(insttoken_env))
    if env_inst:
        insttoken, insttoken_src = env_inst, f"env:{insttoken_env}"
    elif loaded.elsevier.insttoken:
        insttoken, insttoken_src = loaded.elsevier.insttoken, "user_config"
    else:
        insttoken, insttoken_src = None, "unset"

    if project_rps is not None:
        rps, rps_src = project_rps, "literature.yml"
    elif loaded.elsevier.requests_per_second is not None:
        rps, rps_src = loaded.elsevier.requests_per_second, "user_config"
    else:
        rps, rps_src = 5.0, "default"

    warn = check_config_permissions(target) if loaded.has_secrets() else None

    return EffectiveElsevierAuth(
        api_key=api_key,
        api_key_source=api_key_src,
        insttoken=insttoken,
        insttoken_source=insttoken_src,
        requests_per_second=rps,
        requests_per_second_source=rps_src,
        config_path=target,
        config_exists=_safe_exists(target),
        permission_warning=warn,
    )


@dataclass(frozen=True)
class EffectiveWileyAuth:
    tdm_token: str | None
    tdm_token_source: str
    requests_per_second: float
    requests_per_second_source: str
    config_path: Path
    config_exists: bool
    permission_warning: str | None = None


def resolve_effective_wiley_auth(
    *,
    token_env: str = "WILEY_TDM_CLIENT_TOKEN",
    project_rps: float | None = None,
    user_config: UserConfig | None = None,
    config_path: Path | None = None,
) -> EffectiveWileyAuth:
    """Resolve Wiley TDM Client Token & rate limit (default 0.1 req/s = 60 req/10 min)."""
    target = config_path or user_config_path()
    implicit_default = config_path is None and not os.environ.get(USER_CONFIG_ENV_VAR, "").strip()
    loaded = (
        user_config
        if user_config is not None
        else load_user_config(target, ignore_permission_error=implicit_default)
    )

    env_tok = _clean_optional_str(os.environ.get(token_env))
    if env_tok:
        token, token_src = env_tok, f"env:{token_env}"
    elif loaded.wiley.tdm_token:
        token, token_src = loaded.wiley.tdm_token, "user_config"
    else:
        token, token_src = None, "unset"

    if project_rps is not None:
        rps, rps_src = project_rps, "literature.yml"
    elif loaded.wiley.requests_per_second is not None:
        rps, rps_src = loaded.wiley.requests_per_second, "user_config"
    else:
        rps, rps_src = 0.1, "default"

    warn = check_config_permissions(target) if loaded.has_secrets() else None

    return EffectiveWileyAuth(
        tdm_token=token,
        tdm_token_source=token_src,
        requests_per_second=rps,
        requests_per_second_source=rps_src,
        config_path=target,
        config_exists=_safe_exists(target),
        permission_warning=warn,
    )


@dataclass(frozen=True)
class EffectiveSpringerAuth:
    api_key: str | None
    api_key_source: str
    tdm_api_key: str | None
    tdm_api_key_source: str
    api_metric: str | None
    api_metric_source: str
    requests_per_second: float
    requests_per_second_source: str
    config_path: Path
    config_exists: bool
    permission_warning: str | None = None

    @property
    def has_any_key(self) -> bool:
        return bool(self.api_key or self.tdm_api_key)

    @property
    def tdm_credential(self) -> str | None:
        """Return `KEY/METRIC` credential for `/xmldata/jats` when TDM is configured."""
        raw_key = self.tdm_api_key or self.api_key
        if not raw_key:
            return None
        if "/" in raw_key:
            return raw_key
        if self.api_metric:
            return f"{raw_key}/{self.api_metric}"
        return None


def resolve_effective_springer_auth(
    *,
    api_key_env: str = "SPRINGER_API_KEY",
    tdm_api_key_env: str = "SPRINGER_TDM_API_KEY",
    api_metric_env: str = "SPRINGER_API_METRIC",
    project_rps: float | None = None,
    user_config: UserConfig | None = None,
    config_path: Path | None = None,
) -> EffectiveSpringerAuth:
    """Resolve Springer Nature Open Access & TDM Full-Text API credentials."""
    target = config_path or user_config_path()
    implicit_default = config_path is None and not os.environ.get(USER_CONFIG_ENV_VAR, "").strip()
    loaded = (
        user_config
        if user_config is not None
        else load_user_config(target, ignore_permission_error=implicit_default)
    )

    env_key = _clean_optional_str(os.environ.get(api_key_env))
    if env_key:
        api_key, api_key_src = env_key, f"env:{api_key_env}"
    elif loaded.springer.api_key:
        api_key, api_key_src = loaded.springer.api_key, "user_config"
    else:
        api_key, api_key_src = None, "unset"

    env_tdm = _clean_optional_str(os.environ.get(tdm_api_key_env))
    if env_tdm:
        tdm_key, tdm_key_src = env_tdm, f"env:{tdm_api_key_env}"
    elif loaded.springer.tdm_api_key:
        tdm_key, tdm_key_src = loaded.springer.tdm_api_key, "user_config"
    else:
        tdm_key, tdm_key_src = None, "unset"

    env_metric = _clean_optional_str(os.environ.get(api_metric_env))
    if env_metric:
        metric, metric_src = env_metric, f"env:{api_metric_env}"
    elif loaded.springer.api_metric:
        metric, metric_src = loaded.springer.api_metric, "user_config"
    else:
        metric, metric_src = None, "unset"

    if project_rps is not None:
        rps, rps_src = project_rps, "literature.yml"
    elif loaded.springer.requests_per_second is not None:
        rps, rps_src = loaded.springer.requests_per_second, "user_config"
    else:
        rps, rps_src = 2.0, "default"

    warn = check_config_permissions(target) if loaded.has_secrets() else None

    return EffectiveSpringerAuth(
        api_key=api_key,
        api_key_source=api_key_src,
        tdm_api_key=tdm_key,
        tdm_api_key_source=tdm_key_src,
        api_metric=metric,
        api_metric_source=metric_src,
        requests_per_second=rps,
        requests_per_second_source=rps_src,
        config_path=target,
        config_exists=_safe_exists(target),
        permission_warning=warn,
    )


@dataclass(frozen=True)
class EffectiveNcbiAuth:
    email: str | None
    email_source: str
    api_key: str | None
    api_key_source: str
    requests_per_second: float
    requests_per_second_source: str
    config_path: Path
    config_exists: bool
    permission_warning: str | None = None


def resolve_effective_ncbi_auth(
    *,
    cli_email: str | None = None,
    project_email: str | None = None,
    api_key_env: str = "NCBI_API_KEY",
    project_rps: float | None = None,
    user_config: UserConfig | None = None,
    config_path: Path | None = None,
) -> EffectiveNcbiAuth:
    """Resolve NCBI E-utilities (PubMed) credentials with fallback to openalex.mailto."""
    target = config_path or user_config_path()
    implicit_default = config_path is None and not os.environ.get(USER_CONFIG_ENV_VAR, "").strip()
    loaded = (
        user_config
        if user_config is not None
        else load_user_config(target, ignore_permission_error=implicit_default)
    )

    clean_cli_email = _clean_optional_str(cli_email)
    env_email = _clean_optional_str(os.environ.get("NCBI_EMAIL"))
    clean_proj_email = _clean_optional_str(project_email)
    if clean_cli_email:
        email, email_src = clean_cli_email, "cli"
    elif env_email:
        email, email_src = env_email, "env:NCBI_EMAIL"
    elif clean_proj_email:
        email, email_src = clean_proj_email, "literature.yml"
    elif loaded.ncbi.email:
        email, email_src = loaded.ncbi.email, "user_config"
    elif loaded.openalex.mailto:
        email, email_src = loaded.openalex.mailto, "user_config:openalex.mailto"
    else:
        email, email_src = None, "unset"

    env_key = _clean_optional_str(os.environ.get(api_key_env))
    if env_key:
        api_key, api_key_src = env_key, f"env:{api_key_env}"
    elif loaded.ncbi.api_key:
        api_key, api_key_src = loaded.ncbi.api_key, "user_config"
    else:
        api_key, api_key_src = None, "unset"

    if project_rps is not None:
        rps, rps_src = project_rps, "literature.yml"
    elif loaded.ncbi.requests_per_second is not None:
        rps, rps_src = loaded.ncbi.requests_per_second, "user_config"
    else:
        rps = 9.0 if api_key else 2.8
        rps_src = "default"

    warn = check_config_permissions(target) if loaded.has_secrets() else None

    return EffectiveNcbiAuth(
        email=email,
        email_source=email_src,
        api_key=api_key,
        api_key_source=api_key_src,
        requests_per_second=rps,
        requests_per_second_source=rps_src,
        config_path=target,
        config_exists=_safe_exists(target),
        permission_warning=warn,
    )


@dataclass(frozen=True)
class EffectiveBrowserPrefs:
    mode: str
    mode_source: str
    app: str | None
    app_source: str
    downloads_dir: str | None
    downloads_dir_source: str
    config_path: Path
    config_exists: bool
    cdp_url: str | None = None
    cdp_url_source: str = "unset"
    opencli_profile: str | None = None
    opencli_profile_source: str = "unset"


def resolve_effective_browser_prefs(
    *,
    cli_mode: str | None = None,
    cli_app: str | None = None,
    cli_downloads_dir: str | None = None,
    cli_cdp_url: str | None = None,
    cli_opencli_profile: str | None = None,
    user_config: UserConfig | None = None,
    config_path: Path | None = None,
) -> EffectiveBrowserPrefs:
    """Resolve user browser preferences for decoupled institutional PDF gap workflows."""
    target = config_path or user_config_path()
    implicit_default = config_path is None and not os.environ.get(USER_CONFIG_ENV_VAR, "").strip()
    loaded = (
        user_config
        if user_config is not None
        else load_user_config(target, ignore_permission_error=implicit_default)
    )

    c_mode = _clean_optional_str(cli_mode)
    env_mode = _clean_optional_str(os.environ.get("GET_PAPER_BROWSER_MODE"))
    if c_mode:
        mode, mode_src = c_mode.lower(), "cli"
    elif env_mode:
        mode, mode_src = env_mode.lower(), "env:GET_PAPER_BROWSER_MODE"
    elif loaded.browser.mode:
        mode, mode_src = loaded.browser.mode, "user_config"
    else:
        mode, mode_src = "agent", "default"

    c_app = _clean_optional_str(cli_app)
    env_app = _clean_optional_str(os.environ.get("GET_PAPER_BROWSER_APP"))
    if c_app:
        app, app_src = c_app, "cli"
    elif env_app:
        app, app_src = env_app, "env:GET_PAPER_BROWSER_APP"
    elif loaded.browser.app:
        app, app_src = loaded.browser.app, "user_config"
    else:
        app, app_src = None, "default"

    c_dl = _clean_optional_str(cli_downloads_dir)
    env_dl = _clean_optional_str(os.environ.get("GET_PAPER_DOWNLOADS_DIR"))
    if c_dl:
        dl, dl_src = c_dl, "cli"
    elif env_dl:
        dl, dl_src = env_dl, "env:GET_PAPER_DOWNLOADS_DIR"
    elif loaded.browser.downloads_dir:
        dl, dl_src = loaded.browser.downloads_dir, "user_config"
    else:
        dl, dl_src = None, "unset"

    c_cdp = _clean_optional_str(cli_cdp_url)
    env_cdp = _clean_optional_str(os.environ.get("GET_PAPER_BROWSER_CDP_URL"))
    if c_cdp:
        cdp, cdp_src = c_cdp.rstrip("/"), "cli"
    elif env_cdp:
        cdp, cdp_src = env_cdp.rstrip("/"), "env:GET_PAPER_BROWSER_CDP_URL"
    elif loaded.browser.cdp_url:
        cdp, cdp_src = loaded.browser.cdp_url.rstrip("/"), "user_config"
    else:
        cdp, cdp_src = None, "unset"

    c_prof = _clean_optional_str(cli_opencli_profile)
    env_prof = _clean_optional_str(os.environ.get("GET_PAPER_OPENCLI_PROFILE"))
    if c_prof:
        prof, prof_src = c_prof, "cli"
    elif env_prof:
        prof, prof_src = env_prof, "env:GET_PAPER_OPENCLI_PROFILE"
    elif loaded.browser.opencli_profile:
        prof, prof_src = loaded.browser.opencli_profile, "user_config"
    else:
        prof, prof_src = None, "unset"

    return EffectiveBrowserPrefs(
        mode=mode,
        mode_source=mode_src,
        app=app,
        app_source=app_src,
        downloads_dir=dl,
        downloads_dir_source=dl_src,
        cdp_url=cdp,
        cdp_url_source=cdp_src,
        opencli_profile=prof,
        opencli_profile_source=prof_src,
        config_path=target,
        config_exists=_safe_exists(target),
    )


@dataclass(frozen=True)
class EffectiveInstitutionConfig:
    portal_url: str | None
    portal_url_source: str
    auth_type: str | None
    auth_type_source: str
    sso_domains: tuple[str, ...]
    sso_domains_source: str
    proxy_url_template: str | None
    proxy_url_template_source: str
    config_path: Path
    config_exists: bool


def resolve_effective_institution_config(
    *,
    user_config: UserConfig | None = None,
    config_path: Path | None = None,
) -> EffectiveInstitutionConfig:
    """Resolve optional user-configured institutional access metadata (portal, SSO domains, proxy)."""
    target = config_path or user_config_path()
    implicit_default = config_path is None and not os.environ.get(USER_CONFIG_ENV_VAR, "").strip()
    loaded = (
        user_config
        if user_config is not None
        else load_user_config(target, ignore_permission_error=implicit_default)
    )

    env_portal = _clean_optional_str(os.environ.get("GET_PAPER_INSTITUTION_PORTAL_URL"))
    if env_portal:
        portal, portal_src = env_portal, "env:GET_PAPER_INSTITUTION_PORTAL_URL"
    elif loaded.institution.portal_url:
        portal, portal_src = loaded.institution.portal_url, "user_config"
    else:
        portal, portal_src = None, "unset"

    if loaded.institution.auth_type:
        auth_type, auth_src = loaded.institution.auth_type, "user_config"
    else:
        auth_type, auth_src = None, "unset"

    env_sso = _clean_optional_str(os.environ.get("GET_PAPER_INSTITUTION_SSO_DOMAINS"))
    if env_sso:
        sso_domains = tuple(normalize_sso_domains(env_sso))
        sso_src = "env:GET_PAPER_INSTITUTION_SSO_DOMAINS"
    elif loaded.institution.sso_domains:
        sso_domains = tuple(loaded.institution.sso_domains)
        sso_src = "user_config"
    else:
        sso_domains = ()
        sso_src = "unset"

    env_proxy = _clean_optional_str(os.environ.get("GET_PAPER_INSTITUTION_PROXY_TEMPLATE"))
    if env_proxy:
        proxy_tmpl, proxy_src = env_proxy, "env:GET_PAPER_INSTITUTION_PROXY_TEMPLATE"
    elif loaded.institution.proxy_url_template:
        proxy_tmpl, proxy_src = loaded.institution.proxy_url_template, "user_config"
    else:
        proxy_tmpl, proxy_src = None, "unset"

    return EffectiveInstitutionConfig(
        portal_url=portal,
        portal_url_source=portal_src,
        auth_type=auth_type,
        auth_type_source=auth_src,
        sso_domains=sso_domains,
        sso_domains_source=sso_src,
        proxy_url_template=proxy_tmpl,
        proxy_url_template_source=proxy_src,
        config_path=target,
        config_exists=_safe_exists(target),
    )


@dataclass(frozen=True)
class EffectiveS2Auth:
    api_key: str | None
    api_key_source: str
    requests_per_second: float
    requests_per_second_source: str
    config_path: Path
    config_exists: bool
    permission_warning: str | None = None


def resolve_effective_s2_auth(
    *,
    api_key_env: str = "S2_API_KEY",
    project_rps: float | None = None,
    user_config: UserConfig | None = None,
    config_path: Path | None = None,
) -> EffectiveS2Auth:
    """Resolve optional Semantic Scholar Academic Graph credentials & polite rate limit."""
    target = config_path or user_config_path()
    implicit_default = config_path is None and not os.environ.get(USER_CONFIG_ENV_VAR, "").strip()
    loaded = (
        user_config
        if user_config is not None
        else load_user_config(target, ignore_permission_error=implicit_default)
    )

    env_key = _clean_optional_str(os.environ.get(api_key_env))
    if env_key:
        api_key, api_key_src = env_key, f"env:{api_key_env}"
    elif loaded.s2.api_key:
        api_key, api_key_src = loaded.s2.api_key, "user_config"
    else:
        api_key, api_key_src = None, "unset"

    if project_rps is not None:
        rps, rps_src = project_rps, "literature.yml"
    elif loaded.s2.requests_per_second is not None:
        rps, rps_src = loaded.s2.requests_per_second, "user_config"
    else:
        rps = 5.0 if api_key else 1.0
        rps_src = "default"

    warn = check_config_permissions(target) if loaded.has_secrets() else None

    return EffectiveS2Auth(
        api_key=api_key,
        api_key_source=api_key_src,
        requests_per_second=rps,
        requests_per_second_source=rps_src,
        config_path=target,
        config_exists=_safe_exists(target),
        permission_warning=warn,
    )


@dataclass(frozen=True)
class EffectiveUnpaywallConfig:
    email: str | None
    email_source: str
    config_path: Path
    config_exists: bool


def resolve_effective_unpaywall_email(
    *,
    cli_email: str | None = None,
    project_mailto: str | None = None,
    user_config: UserConfig | None = None,
    config_path: Path | None = None,
) -> EffectiveUnpaywallConfig:
    """Resolve Unpaywall contact email with fallback to openalex.mailto / ncbi.email."""
    target = config_path or user_config_path()
    implicit_default = config_path is None and not os.environ.get(USER_CONFIG_ENV_VAR, "").strip()
    loaded = (
        user_config
        if user_config is not None
        else load_user_config(target, ignore_permission_error=implicit_default)
    )

    clean_cli = _clean_optional_str(cli_email)
    env_email = _clean_optional_str(os.environ.get("UNPAYWALL_EMAIL"))
    env_oa = _clean_optional_str(os.environ.get("OPENALEX_MAILTO"))
    clean_proj = _clean_optional_str(project_mailto)

    if clean_cli:
        email, src = clean_cli, "cli"
    elif env_email:
        email, src = env_email, "env:UNPAYWALL_EMAIL"
    elif loaded.unpaywall.email:
        email, src = loaded.unpaywall.email, "user_config"
    elif clean_proj:
        email, src = clean_proj, "literature.yml"
    elif env_oa:
        email, src = env_oa, "env:OPENALEX_MAILTO"
    elif loaded.openalex.mailto:
        email, src = loaded.openalex.mailto, "user_config:openalex.mailto"
    elif loaded.ncbi.email:
        email, src = loaded.ncbi.email, "user_config:ncbi.email"
    else:
        email, src = None, "unset"

    return EffectiveUnpaywallConfig(
        email=email,
        email_source=src,
        config_path=target,
        config_exists=_safe_exists(target),
    )
