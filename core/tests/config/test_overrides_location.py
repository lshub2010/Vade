"""C-18 override discovery follows the directory the admin plane actually writes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vade.config import ConfigError, load_config


def _write(path: Path, nudge: int) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    target = path / "config.overrides.json"
    target.write_text(json.dumps({"evolve": {"nudge_interval": nudge}}), encoding="utf-8")
    return target


@pytest.mark.parametrize("source, expected", [
    ("defaults", 5), ("toml", 8), ("env", 15), ("cli", 18), ("explicit", 21),
])
def test_only_the_winning_directory_supplies_admin_overrides(tmp_path, monkeypatch, source, expected):
    monkeypatch.chdir(tmp_path)
    locations = ["defaults", "toml", "env", "cli", "explicit"]
    index = locations.index(source)
    _write(tmp_path / "data", 5)
    _write(tmp_path / "from-toml", 8)
    _write(tmp_path / "from-env", 15)
    _write(tmp_path / "from-cli", 18)
    explicit = _write(tmp_path / "explicit", 21)
    toml = tmp_path / "core.toml"
    toml.write_text('[core]\ndata_dir = "from-toml"\n[evolve]\nnudge_interval = 6\n', encoding="utf-8")

    kwargs = dict(toml_path=toml if index else None,
                  environ={"VADE_CORE__DATA_DIR": "from-env"} if index >= 2 else {},
                  cli={"core.data_dir": "from-cli" if index >= 3 else None},
                  overrides_path=explicit if index >= 4 else None)
    config = load_config(**kwargs)
    folder = ["data", "from-toml", "from-env", "from-cli", "from-cli"][index]
    assert Path(config.get("core.data_dir")) == Path(folder)
    assert config.get("evolve.nudge_interval") == expected
    # Simulate a subsequent management write, then restart without a
    # caller-provided override path. The chosen data directory must win.
    _write(Path(folder), 12)
    assert load_config(**{**kwargs, "overrides_path": None}).get("evolve.nudge_interval") == 12


def test_directory_selection_does_not_change_value_precedence(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / "chosen", 8)
    env = {"VADE_CORE__DATA_DIR": "chosen", "VADE_EVOLVE__NUDGE_INTERVAL": "13"}
    assert load_config(environ=env).get("evolve.nudge_interval") == 13
    cli = {"evolve.nudge_interval": 22}
    assert load_config(environ=env, cli=cli).get("evolve.nudge_interval") == 22


def test_absent_file_is_first_boot_not_a_request_for_another_data_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / "data", 5).write_text("not json", encoding="utf-8")
    selected = tmp_path / "new"
    config = load_config(environ={"VADE_CORE__DATA_DIR": str(selected)})
    assert config.get("evolve.nudge_interval") == 10
    assert not selected.exists()


@pytest.mark.parametrize("broken", ["directory", "json", "utf8"])
def test_invalid_selected_override_never_uses_the_default_copy(tmp_path, monkeypatch, broken):
    monkeypatch.chdir(tmp_path)
    _write(tmp_path / "data", 11)
    target = tmp_path / "chosen" / "config.overrides.json"
    target.parent.mkdir()
    if broken == "directory":
        target.mkdir()
    elif broken == "utf8":
        target.write_bytes(b"\xff")
    else:
        target.write_text("private-output-sentinel", encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        load_config(environ={"VADE_CORE__DATA_DIR": "chosen"})
    assert error.value.code == "INVALID_ARGUMENT"
    assert "private-output-sentinel" not in str(error.value)


def test_explicit_overrides_do_not_consult_unreadable_implicit_target(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "blocked" / "config.overrides.json").mkdir(parents=True)
    explicit = _write(tmp_path / "export", 14)
    cfg = load_config(environ={"VADE_CORE__DATA_DIR": "blocked"}, overrides_path=explicit)
    assert cfg.get("evolve.nudge_interval") == 14
