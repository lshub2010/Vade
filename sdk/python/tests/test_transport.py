"""Transport-level invariants that do not need a live core."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from vade_sdk.transport import Client, HEADER_LEN, TransportError, _frame, _peek, fingerprint_of, load_or_create_key


def test_key_file_is_created_0600_and_never_overwritten(tmp_path):
    path = tmp_path / "data" / "module.key"
    seed, public = load_or_create_key(path)
    assert len(seed) == 64 and len(public) == 32
    # POSIX mode bits are a no-op on Windows (chmod does nothing), so the 0600 claim
    # is only checkable on POSIX. Same guard, same wording as
    # core/tests/admin/test_passwords.py and core/tests/test_skill/test_install.py —
    # Linux still validates; nothing else in this test is relaxed.
    if os.name != "nt":
        mode = stat.S_IMODE(os.stat(path).st_mode)
        assert mode == 0o600, oct(mode)

    again, again_public = load_or_create_key(path)
    assert again == seed
    assert again_public == public
    assert fingerprint_of(public) == fingerprint_of(again_public)


def test_a_corrupt_key_file_is_an_error_not_a_regeneration(tmp_path):
    path = tmp_path / "module.key"
    path.write_text("not-a-key\n", encoding="utf-8")
    with pytest.raises(TransportError, match="64 hex"):
        load_or_create_key(path)
    assert path.read_text(encoding="utf-8") == "not-a-key\n"


def test_header_peek_accepts_a_handshake_frame():
    wire = _frame(0x01, b"hello")
    header = _peek(wire)
    assert header["type"] == 0x01
    assert header["payload_len"] == 5
    assert len(wire) == HEADER_LEN + 5


@pytest.mark.parametrize("version", [0, 2, 255])
def test_wrong_version_is_rejected_before_any_decryption(version):
    wire = bytearray(_frame(0x02, b"x"))
    wire[0] = version
    with pytest.raises(TransportError) as excinfo:
        _peek(bytes(wire))
    assert excinfo.value.code == "PROTOCOL_MISMATCH"
    assert excinfo.value.fatal is True


def test_reserved_bits_and_unknown_types_are_fatal():
    wire = bytearray(_frame(0x02, b"x"))
    wire[2] = 1
    with pytest.raises(TransportError, match="reserved"):
        _peek(bytes(wire))
    with pytest.raises(TransportError, match="unknown frame type"):
        _peek(bytes(_frame(0x09, b"x")))


def test_encrypted_frame_with_counter_zero_is_rejected():
    header = bytearray(_frame(0x02, b"x"))
    header[12:20] = (0).to_bytes(8, "big")
    with pytest.raises(TransportError, match="counter 0"):
        _peek(bytes(header))


async def test_transport_passes_ctx_and_dispatches_private_rpc():
    replies = []
    errors = []
    seen = {}

    class FakeApp:
        module_id = "com.example.private"

        async def call_tool(self, tool, args, *, call_id="", context=None):
            seen["tool"] = (tool, args, call_id, context)
            return {"ok": True, "result": {"tool": tool}}

        async def dispatch_rpc(self, method, params):
            if method == "memory/admin_stats":
                return {"global_count": 0}
            from vade_sdk import ToolError

            raise ToolError("NOT_FOUND", "no such private RPC")

    client = object.__new__(Client)
    client.app = FakeApp()

    async def reply(request_id, result):
        replies.append((request_id, result))

    async def reply_error(request_id, code, message):
        errors.append((request_id, code, message))

    client._reply = reply
    client._reply_error = reply_error
    await client._handle_request(
        {
            "id": 1,
            "method": "tools/call",
            "params": {"tool": "remember", "args": {"text": "x"}, "call_id": "c", "ctx": {"session_id": "s-1"}},
        }
    )
    assert seen["tool"] == ("remember", {"text": "x"}, "c", {"session_id": "s-1"})
    assert replies[-1] == (1, {"ok": True, "result": {"tool": "remember"}})

    await client._handle_request({"id": 2, "method": "memory/admin_stats", "params": {}})
    assert replies[-1] == (2, {"global_count": 0})

    await client._handle_request({"id": 3, "method": "memory/unknown", "params": {}})
    assert errors[-1][0:2] == (3, "NOT_FOUND")


async def test_private_rpc_handler_bug_is_internal_and_never_a_fake_success():
    """A handler exception is INTERNAL; a None return is an error, not an empty page."""
    replies = []
    errors = []

    class FakeApp:
        module_id = "com.example.bug"

        async def dispatch_rpc(self, method, params):
            if method == "memory/raises":
                raise KeyError("db")
            return None

    client = object.__new__(Client)
    client.app = FakeApp()

    async def reply(request_id, result):
        replies.append((request_id, result))

    async def reply_error(request_id, code, message):
        errors.append((request_id, code, message))

    client._reply = reply
    client._reply_error = reply_error

    await client._handle_request({"id": 1, "method": "memory/raises", "params": {}})
    assert errors[-1][0:2] == (1, "INTERNAL")
    assert replies == []

    await client._handle_request({"id": 2, "method": "memory/empty", "params": {}})
    assert errors[-1][0:2] == (2, "INTERNAL")
    assert "object" in errors[-1][2]
    assert replies == []


async def test_private_rpc_non_mapping_result_is_an_error():
    """A list/str return must not be wrapped into a fake empty page."""
    errors = []

    class FakeApp:
        module_id = "com.example.badshape"

        async def dispatch_rpc(self, method, params):
            return []

    client = object.__new__(Client)
    client.app = FakeApp()

    async def reply(request_id, result):  # pragma: no cover - must not run
        raise AssertionError("must not reply with a non-mapping result")

    async def reply_error(request_id, code, message):
        errors.append((request_id, code, message))

    client._reply = reply
    client._reply_error = reply_error
    await client._handle_request({"id": 3, "method": "memory/list", "params": {}})
    assert errors[-1][0:2] == (3, "INTERNAL")
    assert "object" in errors[-1][2]


async def test_private_rpc_that_never_returns_is_a_timeout():
    """A wedged handler must not leave the caller hanging forever."""
    import asyncio

    errors = []

    class SlowApp:
        module_id = "com.example.slow"

        async def dispatch_rpc(self, method, params):
            await asyncio.sleep(5)
            return {"items": []}

    client = object.__new__(Client)
    client.app = SlowApp()
    client.rpc_timeout = 0.05

    async def reply(request_id, result):  # pragma: no cover - must not run
        raise AssertionError("timed-out RPC must not reply with a result")

    async def reply_error(request_id, code, message):
        errors.append((request_id, code, message))

    client._reply = reply
    client._reply_error = reply_error
    await client._handle_request({"id": 4, "method": "memory/admin_list", "params": {}})
    assert errors and errors[-1][1] == "TIMEOUT"


async def test_received_heartbeat_is_authenticated_before_next_rpc():
    """The authenticated empty frame advances the same receive stream as RPC."""
    from unittest.mock import Mock

    from vade_sdk.transport import FT_HEARTBEAT, FT_RPC

    def received(kind, seq):
        header = bytearray(_frame(kind, b"ciphertext"))
        header[12:20] = seq.to_bytes(8, "big")
        return bytes(header)

    heartbeat = received(FT_HEARTBEAT, 1)
    rpc = received(FT_RPC, 2)
    stream = iter((heartbeat, rpc))
    calls = []

    class Socket:
        async def recv(self):
            try:
                return next(stream)
            except StopIteration:
                raise EOFError from None

    class Noise:
        def open(self, wire):
            calls.append(wire)
            return b"" if wire == heartbeat else b'{"jsonrpc":"2.0","method":"after"}'

    c = Client(Mock(), "ws://127.0.0.1", Socket(), Noise())
    dispatched = []
    c._dispatch = dispatched.append
    await c._read_loop()

    assert calls == [heartbeat, rpc]
    assert dispatched == [{"jsonrpc": "2.0", "method": "after"}]


@pytest.mark.asyncio
async def test_service_health_heartbeat_is_optional_bounded_and_local(monkeypatch):
    from vade_sdk import ModuleApp
    from vade_sdk import transport

    monkeypatch.setattr(transport, "HEARTBEAT_S", 0)
    app = ModuleApp("org.example.notes", "1.0.0")
    client = transport.Client(app, "ws://test.invalid", None, None)
    for value in (None, "invalid", 1, {}, []):
        with pytest.raises(ValueError):
            app.set_service_health(value)
    frames = []
    statuses = ["offline", "degraded", "unknown", "ok"]

    async def request(method, params, *, timeout):
        assert method == "module/heartbeat" and timeout == 5.0
        frames.append(params)
        if len(frames) <= len(statuses):
            assert app.set_service_health(statuses[len(frames) - 1]) is app
        else:
            client._closed.set()
        return {"ok": True}

    client.request = request
    await client._heartbeat_loop()
    plain = {"load": 0, "inflight": 0}
    assert frames == [plain, *[{**plain, "service_health": s} for s in statuses]]


def test_wss_uses_normal_tls_trust_even_with_a_pin_and_fails_closed(monkeypatch):
    import ssl
    from types import SimpleNamespace
    from vade_sdk.transport import TransportError, _tls_context, _check_tls_pin, _fingerprint

    for name in ("CORE_FINGERPRINT", "CORE_TLS_FINGERPRINT", "CORE_TLS_CA_FILE",
                 "CORE_NOISE_FINGERPRINT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CORE_FINGERPRINT", "A" * 16)
    ctx, expected = _tls_context("wss://localhost", None)
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert expected == "a" * 16
    assert _fingerprint("CORE_NOISE_FINGERPRINT", legacy=False) is None
    assert _tls_context("ws://localhost", None) == (None, None)
    assert _fingerprint("CORE_NOISE_FINGERPRINT", legacy=True) == "a" * 16
    for ws in (None, SimpleNamespace(transport=SimpleNamespace(get_extra_info=lambda _: None))):
        with pytest.raises(TransportError, match="fingerprint mismatch"):
            _check_tls_pin(None, ws, expected)
    monkeypatch.setenv("CORE_TLS_FINGERPRINT", "b" * 64)
    with pytest.raises(TransportError, match="conflicting"):
        _tls_context("wss://localhost", None)
    with pytest.raises(TransportError, match="requires wss"):
        _tls_context("ws://localhost", None)
    for bad in ("", "g" * 64, "a" * 15, "a" * 63):
        monkeypatch.setenv("CORE_TLS_FINGERPRINT", bad or " ")
        with pytest.raises(TransportError, match="16 or 64 hex"):
            _tls_context("wss://localhost", None)
