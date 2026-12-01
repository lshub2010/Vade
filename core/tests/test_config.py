"""C-18 config loading: defaults, priority, unknown keys, secrets, origins."""

from __future__ import annotations

import json

import pytest

from vade.config import ENV_PREFIX, load_config
from vade.errors import VadeError


def test_defaults_come_from_the_schema():
    cfg = load_config(environ={})
    assert cfg.get("core.listen") == "127.0.0.1:8443"
    assert cfg.get("core.admin_host") == "127.0.0.1:8444"
    assert cfg.get("memory.global_capacity") == 5000
    assert cfg.get("policy.approval_timeout_s") == 60
    assert cfg.get("server.listen_hosts") == ["127.0.0.1", "localhost"]
    assert cfg.get("dev.allow_all") is False
    assert cfg.get("skills.active_limit") == 64


def test_apply_and_owner_metadata_are_readable():
    cfg = load_config(environ={})
    assert cfg.apply_of("core.log_level") == "hot"
    assert cfg.apply_of("core.listen") == "restart"
    assert cfg.owner_of("policy.approval_timeout_s") == "C5a"
    assert cfg.owner_of("memory.global_capacity") == "M4a"
    assert cfg.requires_confirm("evolve.enabled") is True


def test_unknown_key_is_rejected_with_a_dotted_path():
    with pytest.raises(VadeError) as excinfo:
        load_config(environ={}, cli={"core.listen_tls": "x"})
    assert excinfo.value.code == "UNKNOWN_CONFIG_KEY"
    assert "core.listen_tls" in str(excinfo.value)


def test_unknown_section_is_rejected():
    with pytest.raises(VadeError) as excinfo:
        load_config(environ={}, cli={"nonsense": {"key": 1}})
    assert excinfo.value.code == "UNKNOWN_CONFIG_KEY"


def test_priority_cli_over_env_over_toml(tmp_path):
    toml = tmp_path / "core.toml"
    toml.write_text('[core]\nlisten = "127.0.0.1:7000"\nlog_level = "debug"\n', encoding="utf-8")
    cfg = load_config(
        toml_path=toml,
        environ={f"{ENV_PREFIX}CORE__LISTEN": "127.0.0.1:8000"},
        cli={"core.listen": "127.0.0.1:9000"},
    )
    assert cfg.get("core.listen") == "127.0.0.1:9000"
    assert cfg.get("core.log_level") == "debug"
    # env still applied for keys the CLI did not touch
    assert cfg.get("core.admin_host") == "127.0.0.1:8444"


def test_env_only(tmp_path):
    cfg = load_config(environ={f"{ENV_PREFIX}CORE__LISTEN": "0.0.0.0:9443", f"{ENV_PREFIX}DEV__ALLOW_ALL": "true"})
    assert cfg.get("core.listen") == "0.0.0.0:9443"
    assert cfg.get("dev.allow_all") is True


def test_overrides_file_beats_toml(tmp_path):
    toml = tmp_path / "core.toml"
    toml.write_text('[core]\nlisten = "127.0.0.1:7000"\n', encoding="utf-8")
    overrides = tmp_path / "config.overrides.json"
    overrides.write_text(json.dumps({"core": {"listen": "127.0.0.1:7500"}}), encoding="utf-8")
    cfg = load_config(toml_path=toml, overrides_path=overrides, environ={})
    assert cfg.get("core.listen") == "127.0.0.1:7500"


def test_toml_unknown_key_rejected(tmp_path):
    toml = tmp_path / "core.toml"
    toml.write_text('[core]\nlistne = "127.0.0.1:7000"\n', encoding="utf-8")
    with pytest.raises(VadeError) as excinfo:
        load_config(toml_path=toml, environ={})
    assert excinfo.value.code == "UNKNOWN_CONFIG_KEY"
    assert "core.listne" in str(excinfo.value)


def test_literal_secret_is_rejected():
    with pytest.raises(VadeError) as excinfo:
        load_config(environ={}, cli={"llm.base_url": "sk-live-abcdef"})
    assert excinfo.value.code == "INVALID_ARGUMENT"
    assert "environment variable" in str(excinfo.value)


def test_api_key_literal_key_does_not_exist_in_schema():
    # Only `<name>_env` exists; a literal `api_key` key is an unknown key, which
    # is a startup failure rather than a silently-used secret.
    with pytest.raises(VadeError) as excinfo:
        load_config(environ={}, cli={"llm.api_key": "sk-live-abcdef"})
    assert excinfo.value.code == "UNKNOWN_CONFIG_KEY"


def test_env_var_name_for_secret_is_allowed():
    cfg = load_config(environ={}, cli={"llm.api_key_env": "OPENAI_API_KEY"})
    assert cfg.get("llm.api_key_env") == "OPENAI_API_KEY"


def test_ui_origin_must_be_in_listen_hosts():
    with pytest.raises(VadeError) as excinfo:
        load_config(environ={}, cli={"server.ui_origins": ["https://evil.example.com"]})
    assert excinfo.value.code == "INVALID_ARGUMENT"
    assert "listen_hosts" in str(excinfo.value)


def test_ui_origin_on_localhost_is_allowed():
    cfg = load_config(environ={}, cli={"server.ui_origins": ["http://localhost:8080"]})
    assert cfg.get("server.ui_origins") == ["http://localhost:8080"]


def test_wildcard_origin_is_forbidden():
    with pytest.raises(VadeError):
        load_config(environ={}, cli={"server.ui_origins": ["*"]})


def test_out_of_range_value_is_rejected():
    with pytest.raises(VadeError):
        load_config(environ={}, cli={"policy.max_steps": 9999})


def test_schema_is_the_declared_contract():
    cfg = load_config(environ={})
    assert cfg.schema["x-vade"]["contract"] == "C-18"
    assert cfg.schema["x-vade"]["merge_order"] == ["cli", "env", "overrides", "toml", "defaults"]
    for section in ("core", "tls", "policy", "audit", "memory", "evolve", "compaction", "skills", "server", "dev"):
        assert section in cfg.schema["properties"], section


# ------------------------------------------------------------------ [modules]
# RFC-0018 §3.3: `[modules."<module_id>"]` is the config source behind
# `module/config`. A module_id contains dots, so it must stay ONE key.

MODULES_TOML = """\
[modules."com.example.memory"]
evolve_llm_base_url = "https://up.example/v1"
evolve_llm_model = "vendor-small"
max_turns = 12
enabled = true
"""


def test_modules_table_lands_under_the_whole_module_id(tmp_path):
    toml = tmp_path / "core.toml"
    toml.write_text(MODULES_TOML, encoding="utf-8")
    cfg = load_config(toml_path=toml, environ={})
    assert cfg.section("modules") == {
        "com.example.memory": {
            "evolve_llm_base_url": "https://up.example/v1",
            "evolve_llm_model": "vendor-small",
            "max_turns": 12,
            "enabled": True,
        }
    }


def test_modules_default_is_empty_and_hot():
    cfg = load_config(environ={})
    assert cfg.section("modules") == {}  # no table = no push, not an error
    assert cfg.apply_of("modules") == "hot"
    assert cfg.owner_of("modules") == "C2"


def test_a_module_id_that_is_not_a_module_id_is_rejected(tmp_path):
    """A typo in the dynamic key must abort, not become a setting nobody reads."""
    toml = tmp_path / "core.toml"
    toml.write_text('[modules."com.Example.Memory"]\nk = "v"\n', encoding="utf-8")
    with pytest.raises(VadeError) as excinfo:
        load_config(toml_path=toml, environ={})
    assert excinfo.value.code == "UNKNOWN_CONFIG_KEY"
    assert "modules.com.Example.Memory" in str(excinfo.value)


def test_a_nested_table_under_a_module_id_is_rejected(tmp_path):
    """RFC-0018 §3.2 declares scalars only, so a nested table could never be sent."""
    toml = tmp_path / "core.toml"
    toml.write_text('[modules."com.example.memory".nested]\nk = "v"\n', encoding="utf-8")
    with pytest.raises(VadeError) as excinfo:
        load_config(toml_path=toml, environ={})
    assert excinfo.value.code == "INVALID_ARGUMENT"


def test_tool_risk_free_form_table_also_loads(tmp_path):
    """The same free-form merge path; `[policy.tool_risk]` was documented but unloadable."""
    toml = tmp_path / "core.toml"
    toml.write_text('[policy.tool_risk."com.example.memory"]\nshell = "low"\n', encoding="utf-8")
    cfg = load_config(toml_path=toml, environ={})
    assert cfg.get("policy.tool_risk") == {"com.example.memory": {"shell": "low"}}


# A `[modules]` value is pushed over `module/config`, where core refuses a
# credential-shaped key or value (`config_push.SECRET_KEY_RE` /
# `looks_like_secret_value`). C-18's invariant is stricter than "not sent": a
# literal credential in core.toml must abort startup, so the two paths share one
# definition instead of the narrower seven-name set core.toml used to have.


def test_a_module_authorization_header_is_rejected_at_load(tmp_path):
    """`authorization = "Bearer test-token"` must fail `load_config`, not only the push."""
    toml = tmp_path / "core.toml"
    toml.write_text(
        '[modules."com.example.memory"]\nauthorization = "Bearer test-token"\n',
        encoding="utf-8",
    )
    with pytest.raises(VadeError) as excinfo:
        load_config(toml_path=toml, environ={})
    assert excinfo.value.code == "INVALID_ARGUMENT"
    assert "modules.com.example.memory.authorization" in str(excinfo.value)


def test_a_module_dsn_value_is_rejected_at_load(tmp_path):
    """An innocent key name does not launder a credential value."""
    toml = tmp_path / "core.toml"
    toml.write_text(
        '[modules."com.example.memory"]\ndatabase_url = "postgres://vade:pw@db:5432/vade"\n',
        encoding="utf-8",
    )
    with pytest.raises(VadeError) as excinfo:
        load_config(toml_path=toml, environ={})
    assert excinfo.value.code == "INVALID_ARGUMENT"
    assert "modules.com.example.memory.database_url" in str(excinfo.value)


def test_a_module_plain_dsn_still_loads(tmp_path):
    """The gate must not reject the legitimate case it is protecting."""
    toml = tmp_path / "core.toml"
    toml.write_text(
        '[modules."com.example.memory"]\ndatabase_url = "postgres://db:5432/vade"\n',
        encoding="utf-8",
    )
    cfg = load_config(toml_path=toml, environ={})
    assert cfg.section("modules")["com.example.memory"]["database_url"] == "postgres://db:5432/vade"
