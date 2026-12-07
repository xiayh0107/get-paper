"""Unit & CLI tests for XDG user config (`~/.config/get-paper/config.toml`) and auth precedence."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from get_paper.cli.app import app
from get_paper.connectors.openalex import OPENALEX_BASE_URL
from get_paper.user_config import (
    USER_CONFIG_ENV_VAR,
    check_config_permissions,
    load_user_config,
    mask_secret,
    resolve_effective_openalex_auth,
    set_user_config_value,
    user_config_path,
)
from tests.conftest import make_openalex_work

runner = CliRunner()


def test_user_config_path_honors_env_and_xdg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = tmp_path / "custom.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(explicit))
    assert user_config_path() == explicit.resolve()

    monkeypatch.delenv(USER_CONFIG_ENV_VAR, raising=False)
    xdg_dir = tmp_path / "xdg-root"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    assert user_config_path() == (xdg_dir / "get-paper" / "config.toml").resolve()


def test_mask_secret_rules() -> None:
    assert mask_secret(None) is None
    assert mask_secret("") is None
    assert mask_secret("short") == "****"
    assert mask_secret("12345678") == "****"
    assert mask_secret("oa_live_1234567890abcd") == "oa_l...abcd"


def test_config_cli_init_set_show_unset_and_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(USER_CONFIG_ENV_VAR, raising=False)
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    monkeypatch.delenv("OPENALEX_MAILTO", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    # 1. path before init
    res_path = runner.invoke(app, ["config", "path", "--json"])
    assert res_path.exit_code == 0, res_path.output
    path_data = json.loads(res_path.output)
    cfg_file = Path(path_data["path"])
    assert cfg_file == (tmp_path / "get-paper" / "config.toml").resolve()
    assert path_data["exists"] is False

    # 2. init creates private template (0600 file, 0700 dir)
    res_init = runner.invoke(app, ["config", "init", "--json"])
    assert res_init.exit_code == 0, res_init.output
    assert cfg_file.exists()
    if os.name == "posix":
        assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(cfg_file.parent.stat().st_mode) == 0o700

    # Empty strings in starter template cleanly resolve to None
    loaded = load_user_config(cfg_file)
    assert loaded.openalex.mailto is None
    assert loaded.openalex.api_key is None

    # 3. second init without --force refuses to overwrite
    res_dup = runner.invoke(app, ["config", "init", "--json"])
    assert res_dup.exit_code == 2

    # 4. set mailto, api_key (masked in output), and rps
    res_m = runner.invoke(
        app, ["config", "set", "openalex.mailto", "alice@institute.edu", "--json"]
    )
    assert res_m.exit_code == 0, res_m.output
    assert json.loads(res_m.output)["value"] == "alice@institute.edu"

    secret_key = "oa_secret_9876543210wxyz"
    res_k = runner.invoke(app, ["config", "set", "openalex.api_key", secret_key, "--json"])
    assert res_k.exit_code == 0, res_k.output
    set_key_data = json.loads(res_k.output)
    assert set_key_data["masked"] is True
    assert set_key_data["value"] == "oa_s...wxyz"
    assert secret_key not in res_k.output

    res_rps = runner.invoke(app, ["config", "set", "openalex.requests_per_second", "7.5", "--json"])
    assert res_rps.exit_code == 0, res_rps.output

    # 5. show masks secret by default, reveals only with --reveal
    res_show = runner.invoke(app, ["config", "show", "--json"])
    assert res_show.exit_code == 0, res_show.output
    show_data = json.loads(res_show.output)
    assert secret_key not in res_show.output
    assert show_data["effective"]["openalex"]["mailto"] == "alice@institute.edu"
    assert show_data["effective"]["openalex"]["mailto_source"] == "user_config"
    assert show_data["effective"]["openalex"]["api_key"] == "oa_s...wxyz"
    assert show_data["effective"]["openalex"]["api_key_set"] is True
    assert show_data["effective"]["openalex"]["api_key_source"] == "user_config"
    assert show_data["effective"]["openalex"]["requests_per_second"] == 7.5
    assert show_data["effective"]["openalex"]["requests_per_second_source"] == "user_config"

    res_reveal = runner.invoke(app, ["config", "show", "--reveal", "--json"])
    assert res_reveal.exit_code == 0
    assert json.loads(res_reveal.output)["effective"]["openalex"]["api_key"] == secret_key

    # 6. permission warning surfaces if loosened to 0644
    if os.name == "posix":
        os.chmod(cfg_file, 0o644)
        warn = check_config_permissions(cfg_file)
        assert warn is not None and "chmod 600" in warn
        res_warn = runner.invoke(app, ["config", "show", "--json"])
        assert json.loads(res_warn.output)["permission_warning"] is not None

    # 7. unset clears key and restores 0600 permissions
    res_unset = runner.invoke(app, ["config", "unset", "openalex.api_key", "--json"])
    assert res_unset.exit_code == 0, res_unset.output
    assert load_user_config(cfg_file).openalex.api_key is None
    if os.name == "posix":
        assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600

    # 8. invalid key or invalid float fails with exit code 2
    assert runner.invoke(app, ["config", "set", "unknown.key", "x", "--json"]).exit_code == 2
    assert (
        runner.invoke(
            app, ["config", "set", "openalex.requests_per_second", "99", "--json"]
        ).exit_code
        == 2
    )


def test_preserves_unknown_future_sections_on_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[openalex]\nmailto = "old@uni.edu"\n\n[semantic_scholar]\napi_key = "s2-future-key"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))

    set_user_config_value("openalex.mailto", "new@uni.edu", path=cfg_file)
    reloaded = load_user_config(cfg_file)
    assert reloaded.openalex.mailto == "new@uni.edu"
    assert (reloaded.model_extra or {}).get("semantic_scholar") == {"api_key": "s2-future-key"}


def test_springer_user_config_cli_and_tdm_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from get_paper.user_config import resolve_effective_springer_auth

    cfg_file = tmp_path / "config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))
    monkeypatch.delenv("SPRINGER_API_KEY", raising=False)
    monkeypatch.delenv("SPRINGER_TDM_API_KEY", raising=False)
    monkeypatch.delenv("SPRINGER_API_METRIC", raising=False)

    sp_key = "sp_key_1234567890abcd"
    res_k = runner.invoke(app, ["config", "set", "springer.api_key", sp_key, "--json"])
    assert res_k.exit_code == 0, res_k.output
    assert sp_key not in res_k.output
    assert json.loads(res_k.output)["value"] == "sp_k...abcd"

    res_m = runner.invoke(app, ["config", "set", "springer.api_metric", "INST-METRIC-01", "--json"])
    assert res_m.exit_code == 0, res_m.output

    eff = resolve_effective_springer_auth(config_path=cfg_file)
    assert eff.api_key == sp_key
    assert eff.api_metric == "INST-METRIC-01"
    assert eff.tdm_credential == f"{sp_key}/INST-METRIC-01"

    res_show = runner.invoke(app, ["config", "show", "--json"])
    sp_eff = json.loads(res_show.output)["effective"]["springer"]
    assert sp_eff["api_key"] == "sp_k...abcd"
    assert sp_eff["api_metric"] == "INST-METRIC-01"
    assert sp_eff["tdm_ready"] is True


def test_wiley_user_config_cli_and_env_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))
    monkeypatch.delenv("WILEY_TDM_CLIENT_TOKEN", raising=False)

    tok = "11111111-2222-3333-4444-555555555555"
    res = runner.invoke(app, ["config", "set", "wiley.tdm_token", tok, "--json"])
    assert res.exit_code == 0, res.output
    assert tok not in res.output
    assert json.loads(res.output)["value"] == "1111...5555"

    res_show = runner.invoke(app, ["config", "show", "--json"])
    w_eff = json.loads(res_show.output)["effective"]["wiley"]
    assert w_eff["tdm_token"] == "1111...5555"
    assert w_eff["tdm_token_source"] == "user_config"
    assert w_eff["requests_per_second"] == 0.1

    monkeypatch.setenv("WILEY_TDM_CLIENT_TOKEN", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    res_env = runner.invoke(app, ["config", "show", "--json"])
    w_env = json.loads(res_env.output)["effective"]["wiley"]
    assert w_env["tdm_token"] == "aaaa...eeee"
    assert w_env["tdm_token_source"] == "env:WILEY_TDM_CLIENT_TOKEN"


def test_elsevier_user_config_cli_and_env_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))
    monkeypatch.delenv("ELSEVIER_API_KEY", raising=False)
    monkeypatch.delenv("ELSEVIER_INSTTOKEN", raising=False)

    els_key = "els_live_1234567890abcd"
    res_set = runner.invoke(app, ["config", "set", "elsevier.api_key", els_key, "--json"])
    assert res_set.exit_code == 0, res_set.output
    assert els_key not in res_set.output
    assert json.loads(res_set.output)["value"] == "els_...abcd"

    res_show = runner.invoke(app, ["config", "show", "--json"])
    assert res_show.exit_code == 0, res_show.output
    show_data = json.loads(res_show.output)
    assert show_data["effective"]["elsevier"]["api_key"] == "els_...abcd"
    assert show_data["effective"]["elsevier"]["api_key_source"] == "user_config"
    assert show_data["effective"]["elsevier"]["insttoken_set"] is False

    monkeypatch.setenv("ELSEVIER_API_KEY", "els_env_override_9999")
    monkeypatch.setenv("ELSEVIER_INSTTOKEN", "inst_tok_abcdef1234")
    res_env = runner.invoke(app, ["config", "show", "--json"])
    env_data = json.loads(res_env.output)["effective"]["elsevier"]
    assert env_data["api_key"] == "els_...9999"
    assert env_data["api_key_source"] == "env:ELSEVIER_API_KEY"
    assert env_data["insttoken"] == "inst...1234"
    assert env_data["insttoken_source"] == "env:ELSEVIER_INSTTOKEN"


def test_auth_precedence_and_openalex_connector_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    monkeypatch.delenv("OPENALEX_MAILTO", raising=False)

    set_user_config_value("openalex.mailto", "user@config.edu", path=cfg_file)
    set_user_config_value("openalex.api_key", "user_config_key_1234", path=cfg_file)

    # User config acts as fallback
    eff = resolve_effective_openalex_auth(config_path=cfg_file)
    assert eff.mailto == "user@config.edu" and eff.mailto_source == "user_config"
    assert eff.api_key == "user_config_key_1234" and eff.api_key_source == "user_config"

    # Project literature.yml overrides user config mailto, but never carries api_key
    eff_proj = resolve_effective_openalex_auth(
        project_mailto="proj@lab.edu",
        project_rps=4.0,
        config_path=cfg_file,
    )
    assert eff_proj.mailto == "proj@lab.edu" and eff_proj.mailto_source == "literature.yml"
    assert eff_proj.api_key == "user_config_key_1234" and eff_proj.api_key_source == "user_config"
    assert eff_proj.requests_per_second == 4.0

    # Env vars override project & user config
    monkeypatch.setenv("OPENALEX_MAILTO", "env@ci.edu")
    monkeypatch.setenv("OPENALEX_API_KEY", "env_key_999999")
    eff_env = resolve_effective_openalex_auth(
        project_mailto="proj@lab.edu",
        config_path=cfg_file,
    )
    assert eff_env.mailto == "env@ci.edu" and eff_env.mailto_source == "env:OPENALEX_MAILTO"
    assert eff_env.api_key == "env_key_999999" and eff_env.api_key_source == "env:OPENALEX_API_KEY"

    # CLI flag beats env var for mailto
    eff_cli = resolve_effective_openalex_auth(
        cli_mailto="cli@flag.edu",
        project_mailto="proj@lab.edu",
        config_path=cfg_file,
    )
    assert eff_cli.mailto == "cli@flag.edu" and eff_cli.mailto_source == "cli"


@respx.mock
def test_search_sends_user_config_credentials_and_handles_corrupt_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_file = tmp_path / "config.toml"
    monkeypatch.setenv(USER_CONFIG_ENV_VAR, str(cfg_file))
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    monkeypatch.delenv("OPENALEX_MAILTO", raising=False)

    set_user_config_value("openalex.mailto", "from-xdg@uni.edu", path=cfg_file)
    set_user_config_value("openalex.api_key", "xdg_api_key_abcdef", path=cfg_file)

    captured_params: dict[str, str] = {}

    def _capture(request: httpx.Request) -> httpx.Response:
        captured_params.update(dict(request.url.params))
        return httpx.Response(
            200,
            json={"meta": {"count": 1, "next_cursor": None}, "results": [make_openalex_work()]},
        )

    respx.get(f"{OPENALEX_BASE_URL}/works").mock(side_effect=_capture)

    res = runner.invoke(app, ["search", "clusterProfiler", "--dry-run", "--json"])
    assert res.exit_code == 0, res.output
    assert captured_params.get("mailto") == "from-xdg@uni.edu"
    assert captured_params.get("api_key") == "xdg_api_key_abcdef"

    # Corrupt TOML fails cleanly with EXIT_VALIDATION (2) in JSON mode
    cfg_file.write_text("[openalex\nbroken = ", encoding="utf-8")
    res_bad = runner.invoke(app, ["search", "clusterProfiler", "--dry-run", "--json"])
    assert res_bad.exit_code == 2
    bad_payload = json.loads(res_bad.output)
    assert bad_payload["ok"] is False
    assert bad_payload["exit_code"] == 2


def test_sandbox_permission_error_falls_back_gracefully(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Implicit default ~/.config lookup must not crash when a sandbox denies stat()."""
    monkeypatch.delenv(USER_CONFIG_ENV_VAR, raising=False)
    monkeypatch.delenv("OPENALEX_API_KEY", raising=False)
    monkeypatch.delenv("OPENALEX_MAILTO", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    def _deny_exists(self: Path, *, follow_symlinks: bool = True) -> bool:
        raise PermissionError(1, "Operation not permitted", str(self))

    monkeypatch.setattr(Path, "exists", _deny_exists)

    eff = resolve_effective_openalex_auth()
    assert eff.mailto is None
    assert eff.api_key is None
    assert eff.config_exists is False

    # Explicit `config show` surfaces a clean EXIT_VALIDATION error instead of an unhandled traceback
    res = runner.invoke(app, ["config", "show", "--json"])
    assert res.exit_code == 2
    payload = json.loads(res.output)
    assert payload["ok"] is False
    assert "Permission denied" in payload["error"]
