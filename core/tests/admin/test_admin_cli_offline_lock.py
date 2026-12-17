"""Synchronous, disposable lifecycle checks. No races, production data or network."""
from __future__ import annotations

import errno
import io
import os
import secrets
import sys

import pytest

from vade.admin import cli, locks
from vade.admin.setup import SetupService


def _held(directory):
    """Attempt one normal, nonblocking acquisition using a separate descriptor."""
    try:
        fd = locks.acquire_instance_lock(directory)
    except OSError as exc:
        assert exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK)
        return True
    locks.release_instance_lock(fd)
    return False


@pytest.mark.parametrize("command", ["init", "rotate-setup-token", "reset", "reset-password"])
def test_offline_admin_commands_refuse_a_running_owner(tmp_path, command, monkeypatch):
    monkeypatch.setattr(sys, "stdin", type("TTY", (io.StringIO,), {"isatty": lambda self: True})())
    fd = locks.acquire_instance_lock(tmp_path)
    try:
        # Windows enforces the first-byte lock even against a second read
        # handle in this process. Read through the actual owner instead.
        def read_owner():
            os.lseek(fd, 0, os.SEEK_SET)
            return os.read(fd, os.fstat(fd).st_size)
        original = read_owner()
        with pytest.raises(SystemExit, match="core.lock is held"):
            cli.main([command, "--data-dir", str(tmp_path)])
        assert list(tmp_path.iterdir()) == [locks.lock_path(tmp_path)]
        assert read_owner() == original
    finally:
        locks.release_instance_lock(fd)


def test_commands_keep_the_lock_from_input_until_audit_is_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("VADE_SETUP_TOKEN", raising=False)
    observed = []

    def checkpoint(phase):
        assert _held(tmp_path), phase
        observed.append(phase)

    def watch(obj, name):
        original = getattr(obj, name)

        def checked(*args, **kwargs):
            checkpoint(name)
            result = original(*args, **kwargs)
            checkpoint(name + ".done")
            return result

        monkeypatch.setattr(obj, name, checked)

    class SecretInput(io.StringIO):
        def isatty(self):
            return True

        def readline(self, *args, **kwargs):
            checkpoint("stdin")
            return super().readline(*args, **kwargs)

    def confirm(_prompt):
        checkpoint("confirm")
        return "RESET"

    monkeypatch.setattr(sys, "stdin", SecretInput(secrets.token_urlsafe(32) + "\n"))
    monkeypatch.setattr("builtins.input", confirm)
    watch(cli, "_audit")
    watch(SetupService, "initialize")
    watch(SetupService, "commit_password_change")
    watch(cli, "hash_password")

    def reset_passphrase(_prompt):
        checkpoint("getpass")
        return "fresh-fixture-credential-9"

    monkeypatch.setattr(cli.getpass, "getpass", reset_passphrase)
    watch(cli.setup_token, "consume")
    watch(cli.setup_token, "rotate")
    watch(cli.setup_token, "ensure_setup_token")
    watch(cli.shutil, "move")

    for command, args, expected in (
        ("rotate-setup-token", [], ["rotate", "rotate.done"]),
        ("init", ["--password-stdin"], ["stdin", "initialize", "consume", "consume.done", "initialize.done"]),
        ("reset-password", [], ["getpass", "getpass", "hash_password", "hash_password.done",
                                 "commit_password_change", "commit_password_change.done"]),
        ("reset", [], ["confirm", "move", "move.done", "consume", "consume.done",
                       "ensure_setup_token", "ensure_setup_token.done"]),
    ):
        observed.clear()
        assert cli.main([command, "--data-dir", str(tmp_path), *args]) == 0
        assert observed == expected + ["_audit", "_audit.done"]
        assert not _held(tmp_path)


def test_cancel_validation_failure_and_io_error_release_lock(tmp_path, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda _prompt: "CANCEL")
    with pytest.raises(SystemExit, match="aborted"):
        cli.main(["reset", "--data-dir", str(tmp_path)])
    assert not _held(tmp_path)
    with pytest.raises(SystemExit, match="password-stdin"):
        cli.main(["init", "--data-dir", str(tmp_path)])
    assert not _held(tmp_path)

    def unavailable(_directory):
        assert _held(tmp_path)
        raise OSError("synthetic write unavailable")

    monkeypatch.setattr(cli.setup_token, "rotate", unavailable)
    with pytest.raises(OSError, match="synthetic write unavailable"):
        cli.main(["rotate-setup-token", "--data-dir", str(tmp_path)])
    assert not _held(tmp_path)
    assert not (tmp_path / "setup.token").exists()
