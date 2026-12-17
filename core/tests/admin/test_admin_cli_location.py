"""The offline admin entrypoint must never initialize a different instance by accident."""

from __future__ import annotations

import io
import os
import sys

import pytest

from vade.__main__ import main

from .conftest import PASSWORD


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in tuple(os.environ):
        if key.startswith("VADE_"):
            monkeypatch.delenv(key)
    monkeypatch.setattr(sys, "stdin", io.StringIO(PASSWORD + "\n"))


@pytest.mark.parametrize("source", ["first-start", "config", "environment", "explicit"])
def test_offline_init_uses_the_selected_instance(tmp_path, monkeypatch, source):
    args = []
    expected = "data"
    if source != "first-start":
        (tmp_path / "selected.toml").write_text('[core]\ndata_dir = "configured"\n', encoding="utf-8")
        args += ["--config", "selected.toml"]
        expected = "configured"
    if source in {"environment", "explicit"}:
        monkeypatch.setenv("VADE_CORE__DATA_DIR", "environment")
        expected = "environment"
    args += ["admin", "init", "--password-stdin"]
    if source == "explicit":
        args += ["--data-dir", "explicit"]
        expected = "explicit"
    assert main(args) == 0
    assert (tmp_path / expected / "admin" / "admin.json").is_file()
    assert {item.name for item in tmp_path.iterdir() if item.is_dir()} == {expected}


@pytest.mark.parametrize("problem", ["missing-file", "bad-file", "bad-env", "bad-overrides", "empty-dir"])
def test_config_error_stops_before_prompt_or_mutation(tmp_path, monkeypatch, problem):
    args = ["admin", "init", "--password-stdin"]
    if problem in {"missing-file", "bad-file"}:
        if problem == "bad-file":
            (tmp_path / "selected.toml").write_text("unreadable-sentinel", encoding="utf-8")
        args = ["--config", "selected.toml", *args]
    elif problem == "bad-env":
        monkeypatch.setenv("VADE_CORE__LOG_LEVEL", "invalid-sentinel")
    elif problem == "bad-overrides":
        monkeypatch.setenv("VADE_CORE__DATA_DIR", "chosen")
        (tmp_path / "chosen").mkdir()
        (tmp_path / "chosen" / "config.overrides.json").write_bytes(b"\xff")
    else:
        args += ["--data-dir", ""]

    before = set(tmp_path.rglob("*"))
    with pytest.raises(SystemExit) as error:
        main(args)
    assert error.value.code and "sentinel" not in str(error.value)
    assert sys.stdin.tell() == 0
    assert set(tmp_path.rglob("*")) == before
