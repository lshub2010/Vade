"""AC-40: offline CLI preflight. AC-43: one private directory, loopback only."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import subprocess
import sys
import threading

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from vade.admin import setup_token
from vade.identity.tls import ensure_certificates


ROOT = Path(__file__).resolve().parents[2]
LOOPBACK = "127.0.0.1:0"
ARGS = ["--config", "test.toml", "--strict", "--no-pair-banner", "--bind", LOOPBACK]
# A positive control exits deliberately *before* even building the first listener.
# Socket I/O also fails independently of this hook. No remote address is bound.
BEFORE_LISTEN = 83
OFFLINE = """
import asyncio
from contextlib import ExitStack
import sys
from unittest.mock import patch

def no_network(event, args):
    if event in ("socket.bind", "socket.connect", "socket.getaddrinfo"):
        raise AssertionError("offline preflight must not attempt network I/O")

def stop(*args, **kwargs):
    raise SystemExit(83)

with ExitStack() as stack:
    if sys.platform == "win32":
        # Windows implements the stdlib's private event-loop self-pipe over
        # loopback. Initialize only that pipe before the strict I/O audit;
        # reuse this loop for startup and cleanup, with no audit exemptions.
        runner = stack.enter_context(asyncio.Runner())
        stack.enter_context(patch.object(asyncio, "run", runner.run))
    sys.addaudithook(no_network)
    import uvicorn
    from vade.__main__ import main
    if sys.platform == "win32":
        # Only this network-denied child with deliberately unreachable
        # listener construction tests the post-guard setup state machine.
        from vade import _startup_security as security
        stack.enter_context(patch.object(security, "protect_process", return_value=None))
    stack.enter_context(patch.object(uvicorn, "Config", stop))
    raise SystemExit(main(sys.argv[1:]))
"""


@pytest.fixture
def state(tmp_path):
    ensure_certificates(None, None, tmp_path)
    (tmp_path / "test.toml").write_text(
        '[core]\ndata_dir = "./data"\n[tls]\ncert = "tls/server.crt"\nkey = "tls/server.key"\n',
        encoding="utf-8",
    )
    (tmp_path / "data").mkdir(mode=0o700)
    return tmp_path


def _env(state):
    return {
        **{k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ},
        "HOME": str(state),
        "PYTHONPATH": os.pathsep.join([str(ROOT / "core"), str(ROOT / "protocol/core/python")]),
        "PYTHONIOENCODING": "utf-8",
    }


def _offline(state, host="0.0.0.0", *, pin=None):
    env = _env(state)
    if pin:
        env["VADE_SETUP_TOKEN"] = pin
    proc = subprocess.run(
        [sys.executable, "-B", "-c", OFFLINE, *ARGS, "--admin-bind", host],
        cwd=state, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert "Traceback" not in proc.stderr and "listeners up" not in proc.stdout
    if re.search(r"acs_[A-Za-z0-9_-]{43}", proc.stdout + proc.stderr):
        pytest.fail("unmasked test token in startup output")
    return proc


def _rescue(state, *args, password=None):
    result = subprocess.run(
        [sys.executable, "-B", "-m", "vade", "admin", *args, "--data-dir", "./data"],
        cwd=state, env=_env(state), input=password, capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0
    return result.stdout


def test_remote_requires_assembled_admin_but_loopback_data_only_still_works(tmp_path):
    from vade.__main__ import _prepare_admin_token
    from vade.errors import VadeError

    with pytest.raises(VadeError, match="admin plane unavailable"):
        _prepare_admin_token(None, tmp_path, "0.0.0.0")
    assert _prepare_admin_token(None, tmp_path, "127.0.0.1") is None


def test_remote_setup_requires_readback_as_seen_by_unlock(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from vade.__main__ import _prepare_admin_token
    from vade.admin.setup import SetupService
    from vade.errors import VadeError

    monkeypatch.delenv("VADE_SETUP_TOKEN", raising=False)
    ctx = SimpleNamespace(setup=SetupService(tmp_path, "0.0.0.0:8444", "test"))
    monkeypatch.setattr(setup_token, "read_token", lambda *_: None)
    with pytest.raises(VadeError, match="verify setup.token"):
        _prepare_admin_token(ctx, tmp_path, "0.0.0.0")


def test_uninitialised_remote_requires_writable_setup_token(state):
    # No env pin. An unusable token destination, independent of uid/umask.
    (state / "data/setup.token").mkdir()
    failed = _offline(state)
    assert failed.returncode == 2 and "setup.token" in failed.stderr


@pytest.mark.parametrize("pinned", [False, True])
def test_remote_first_setup_does_not_need_an_existing_device(state, pinned):
    pin = setup_token.generate() if pinned else None
    assert _offline(state, pin=pin).returncode == BEFORE_LISTEN
    saved = setup_token.read_token(state / "data")
    matches = bool(saved) and (not pinned or setup_token.compare(saved, pin))
    assert matches


def test_remote_start_requires_active_device_only_after_setup(state):
    _rescue(state, "init", "--password-stdin", password=secrets.token_urlsafe(32) + "\n")
    data = state / "data"
    assert not (data / "admin/devices.json").exists()
    # A setup token (including a leftover or env pin) is not a registered device.
    pin = setup_token.generate()
    (data / "setup.token").write_text(pin, encoding="ascii")
    failed = _offline(state, pin=pin)
    assert failed.returncode == 2 and "devices.json" in failed.stderr
    assert not (data / "setup.token").exists()
    assert _offline(state, LOOPBACK).returncode == BEFORE_LISTEN

    def register():
        public_key = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
        (state / "rescue.pub").write_bytes(base64.b64encode(public_key))
        added = _rescue(state, "trust-key", "--pubkey-file", "rescue.pub")
        return json.loads(added)["device_id"]

    first = register()
    assert _offline(state).returncode == BEFORE_LISTEN
    _rescue(state, "revoke-device", "--id", first)
    assert json.loads((data / "admin/devices.json").read_text())["devices"] == []
    failed = _offline(state)
    assert failed.returncode == 2 and "devices.json" in failed.stderr
    assert _offline(state, LOOPBACK).returncode == BEFORE_LISTEN
    assert register() != first
    assert _offline(state).returncode == BEFORE_LISTEN


def _local(state):
    return subprocess.Popen(
        [sys.executable, "-B", "-m", "vade", *ARGS, "--admin-bind", LOOPBACK],
        cwd=state, env=_env(state), text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )


@contextmanager
def _running(state):
    owner = _local(state)
    ready = threading.Event()
    ports = []

    def banner():
        for line in owner.stdout:
            match = re.fullmatch(
                r"vade: listeners up . data wss://127\.0\.0\.1:(\d+) admin https://127\.0\.0\.1:(\d+)",
                line.strip(),
            )
            if match:
                ports.extend(map(int, match.groups()))
                ready.set()

    reader = threading.Thread(target=banner, daemon=True)
    reader.start()
    try:
        assert ready.wait(30) and owner.poll() is None
        trust = ssl.create_default_context(cafile=str(state / "tls/server.crt"))

        def healthy():
            for port, path in zip(ports, ("/healthz", "/admin/api/health"), strict=True):
                conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=5, context=trust)
                try:
                    conn.request("GET", path)
                    assert conn.getresponse().status == 200
                finally:
                    conn.close()

        healthy()
        yield healthy
    finally:
        if owner.poll() is None:
            owner.terminate()
        owner.wait(timeout=30)
        reader.join(timeout=5)
        owner.stdout.close()
        owner.stderr.close()
        assert owner.returncode == 0


@pytest.mark.skipif(os.name == "nt", reason="graceful SIGTERM requires POSIX")
def test_second_core_refuses_busy_directory_then_restart_succeeds(state):
    token_file = state / "data/setup.token"
    with _running(state) as healthy:
        first = token_file.read_text(encoding="ascii")
        second = _local(state)
        try:
            out, err = second.communicate(timeout=15)
        finally:
            if second.poll() is None:
                second.terminate()
                second.wait(timeout=30)
        assert second.returncode == 2 and "already running" in err and "core.lock" in err
        assert "listeners up" not in out and "Traceback" not in err
        unchanged = setup_token.compare(token_file.read_text(encoding="ascii"), first)
        assert unchanged
        healthy()
    with _running(state):
        rotated = not setup_token.compare(token_file.read_text(encoding="ascii"), first)
        assert rotated
