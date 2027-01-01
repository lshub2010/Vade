"""FR-5.3: only a fresh IK connection + registration may be retried."""

import asyncio
import json
import ssl
from io import StringIO
from unittest.mock import AsyncMock, Mock

import pytest

from vade_sdk import ModuleApp, ToolError, ToolSpec, transport as tr
from vade_sdk.logging import JsonLogger

ws_client = pytest.importorskip("websockets.asyncio.client")
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close


class Noise:
    remote_public = bytes(32)

    def __init__(self, *_):
        self._handshake = self

    def start(self):
        return b"hello"

    def read_handshake(self, data):
        assert data == b"welcome"

    def is_finished(self):
        return True

    def establish(self):
        pass

    def seal(self, kind, data):
        assert kind == tr.FT_RPC
        return data

    def open(self, wire):
        return wire[tr.HEADER_LEN:]


class Wire:
    def __init__(self, *, hello=b"welcome", registration=None):
        self.input = asyncio.Queue()
        self.input.put_nowait(hello)
        self.registration = registration
        self.sent = []
        self.replies = []
        self.close = AsyncMock()
        self.sent_register = asyncio.Event()

    async def recv(self):
        value = await self.input.get()
        if isinstance(value, Exception):
            raise value
        return value

    async def send(self, data):
        if data == b"hello":
            return
        msg = json.loads(data)
        if "method" not in msg:
            self.replies.append(msg)
            return
        self.sent.append(msg["method"])
        if msg["method"] != "module/register":
            self.input.put_nowait(ConnectionResetError())
            return
        self.sent_register.set()
        if isinstance(self.registration, Exception):
            raise self.registration
        if self.registration is not None:
            reply = json.dumps({"jsonrpc": "2.0", "id": msg["id"], **self.registration}).encode()
            self.input.put_nowait(tr.HEADER.pack(1, tr.FT_RPC, 0, 0, len(reply), 1, 1) + reply)


@pytest.fixture
def logs():
    return StringIO()


@pytest.fixture
def module(monkeypatch, logs):
    for key in ("CORE_FINGERPRINT", "CORE_NOISE_FINGERPRINT", "CORE_TLS_FINGERPRINT", "CORE_TLS_CA_FILE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(tr, "NoiseChannel", Noise)
    monkeypatch.setattr(tr, "load_or_create_key", lambda _: ("unused", bytes(32)))
    monkeypatch.setattr(tr, "load_core_public_key", lambda _: bytes(32))
    monkeypatch.setattr(tr, "BACKOFF_MIN", 0.001)
    return ModuleApp("com.example.retry", "1.0.0", logger=JsonLogger("com.example.retry", stream=logs))


OK = {"result": {"accepted": True}}


async def test_reconnect_starts_fresh_without_replaying_pair_or_business(module, monkeypatch, logs):
    wires = [
        Wire(hello=asyncio.TimeoutError()),
        Wire(hello=ConnectionResetError("secret")),
        Wire(registration=ConnectionResetError("secret")),
        Wire(registration={"error": {"code": "OVERLOADED"}}),
        Wire(registration=OK),
        Wire(registration=OK),
    ]
    connect = AsyncMock(side_effect=wires)
    pair = AsyncMock(return_value=bytes(32))
    monkeypatch.setattr(ws_client, "connect", connect)
    monkeypatch.setattr(tr, "_pair_module", pair)
    jitter = Mock(return_value=1)
    monkeypatch.setattr(tr.random, "uniform", jitter)
    monkeypatch.setattr(tr, "BACKOFF_MAX", 0.004)
    online = asyncio.Queue()
    monkeypatch.setattr(module, "_start_event_delivery", lambda: online.put(module._transport))

    task = asyncio.create_task(tr.serve(module, "ws://unused", pair_code="secret"))
    try:
        first = await asyncio.wait_for(online.get(), 1)
        with pytest.raises(tr.TransportError, match="UNAVAILABLE"):
            await first.request("skill/proposal", {"test": True}, timeout=1)
        second = await asyncio.wait_for(online.get(), 1)
        assert second is not first
        module.request_stop()
        assert await asyncio.wait_for(task, 1) == 0
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    pair.assert_awaited_once()
    assert connect.await_count == 6
    assert [w.sent for w in wires] == [
        [], [], ["module/register"], ["module/register"],
        ["module/register", "skill/proposal"], ["module/register"],
    ]
    assert all(w.close.await_count == 1 for w in wires)
    assert jitter.call_count == 5 and all(c.args == (0.8, 1.2) for c in jitter.call_args_list)
    log = logs.getvalue()
    assert "secret" not in log
    rows = [json.loads(line) for line in log.splitlines()]
    assert [row["delay_s"] for row in rows if "delay_s" in row] == [0.001, 0.002, 0.004, 0.004, 0.001]


@pytest.mark.parametrize("failure", [
    "ca", "tls", "noise", "policy", "refused", "auth", "bad_identity", "malformed", "pair", "post_register_policy",
])
async def test_explicit_rejection_never_reconnects(module, monkeypatch, failure, logs):
    wire = Wire(registration=OK)
    connect = AsyncMock(return_value=wire)
    monkeypatch.setattr(ws_client, "connect", connect)
    pair = AsyncMock(side_effect=ConnectionResetError("secret"))
    monkeypatch.setattr(tr, "_pair_module", pair)
    denied = ConnectionClosedError(Close(1008, "secret"), None)
    if failure == "ca":
        connect.side_effect = ssl.SSLCertVerificationError("secret")
    elif failure == "tls":
        monkeypatch.setenv("CORE_TLS_FINGERPRINT", "a" * 64)
    elif failure == "noise":
        monkeypatch.setenv("CORE_NOISE_FINGERPRINT", "a" * 16)
    elif failure == "policy":
        wire = connect.return_value = Wire(hello=denied)
    elif failure == "refused":
        wire.registration = {"result": {"accepted": False}}
    elif failure == "auth":
        wire.registration = {"error": {"code": "PERMISSION_DENIED", "message": "secret"}}
    elif failure == "bad_identity":
        wire.registration = {"error": {"code": "AUTH_FAILED", "message": "secret"}}
    elif failure == "malformed":
        wire = connect.return_value = Wire(hello="text")
    elif failure == "post_register_policy":
        async def disconnect():
            wire.input.put_nowait(denied)
        monkeypatch.setattr(module, "_start_event_delivery", disconnect)
    pair_code = "secret" if failure == "pair" else None
    url = "wss://unused" if failure in ("tls", "ca") else "ws://unused"
    assert await asyncio.wait_for(tr.serve(module, url, pair_code=pair_code), 1) == 2
    assert pair.await_count == int(failure == "pair")
    assert connect.await_count == int(failure != "pair")
    assert wire.close.await_count == int(failure not in ("pair", "ca"))
    assert module._transport is None and "secret" not in logs.getvalue()


@pytest.mark.parametrize("registered", [False, True])
async def test_cancel_while_registering_or_serving_is_not_a_retry(module, monkeypatch, registered):
    wire = Wire(registration=OK if registered else None)
    connect = AsyncMock(return_value=wire)
    monkeypatch.setattr(ws_client, "connect", connect)
    online = asyncio.Event()

    async def ready():
        online.set()

    monkeypatch.setattr(module, "_start_event_delivery", ready)
    prior = asyncio.all_tasks()
    task = asyncio.create_task(tr.serve(module, "ws://unused"))
    await asyncio.wait_for(wire.sent_register.wait(), 1)
    if registered:
        await asyncio.wait_for(online.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert module._transport is None and connect.await_count == 1
    wire.close.assert_awaited_once()
    assert not (asyncio.all_tasks() - prior)


async def test_reader_first_then_concurrent_close_still_reaps_workers(module, monkeypatch):
    wire = Wire()
    monkeypatch.setattr(ws_client, "connect", AsyncMock(return_value=wire))
    client = await tr.Client.connect(module, "ws://unused", "unused", bytes(32))
    worker = asyncio.create_task(asyncio.Event().wait())
    client._tasks.add(worker)
    wire.input.put_nowait(ConnectionResetError())
    await asyncio.wait_for(client.wait_closed(), 1)
    await asyncio.gather(client.close(), client.close())
    await client.close()
    wire.close.assert_awaited_once()
    assert client._reader.done() and client._heartbeat.done() and worker.done()


async def test_cancel_during_ik_survives_a_failed_socket_close(module, monkeypatch):
    blocked = asyncio.Event()

    async def wait_forever():
        blocked.set()
        await asyncio.Event().wait()

    wire = Wire()
    wire.recv = wait_forever
    wire.close.side_effect = ConnectionResetError("secret")
    connect = AsyncMock(return_value=wire)
    monkeypatch.setattr(ws_client, "connect", connect)
    task = asyncio.create_task(tr.serve(module, "ws://unused"))
    await asyncio.wait_for(blocked.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert connect.await_count == 1
    wire.close.assert_awaited_once()


async def test_heartbeat_can_close_its_own_link_without_self_cancellation(module, monkeypatch):
    wire = Wire()
    wire.input.get_nowait()  # Direct Client here; no handshake consumes the welcome.
    client = tr.Client(module, "ws://unused", wire, Noise())
    monkeypatch.setattr(tr, "HEARTBEAT_S", 0)
    client.request = AsyncMock(side_effect=tr.TransportError("TIMEOUT", "lost"))
    client._reader = asyncio.create_task(client._read_loop())
    client._heartbeat = asyncio.create_task(client._heartbeat_loop())
    await asyncio.wait_for(client._heartbeat, 1)
    await client.close()
    assert client.request.await_count == 3 and client._reader.done()
    wire.close.assert_awaited_once()


async def test_stop_interrupts_backoff(module, monkeypatch):
    waiting = asyncio.Event()

    def jitter(*_):
        waiting.set()
        return 1

    monkeypatch.setattr(tr.random, "uniform", jitter)
    monkeypatch.setattr(tr, "BACKOFF_MIN", 10)
    connect = AsyncMock(side_effect=ConnectionRefusedError())
    monkeypatch.setattr(ws_client, "connect", connect)
    task = asyncio.create_task(tr.serve(module, "ws://unused"))
    await asyncio.wait_for(waiting.wait(), 1)
    module.request_stop(7)
    assert await asyncio.wait_for(task, 1) == 7
    assert connect.await_count == 1


def incoming(wire, method, params, request_id="rpc"):
    body = json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}).encode()
    wire.input.put_nowait(tr.HEADER.pack(1, tr.FT_RPC, 0, 0, len(body), 1, 1) + body)


@pytest.mark.parametrize("stop", ["stop", "cancel", "release_online"])
async def test_slow_callback_never_blocks_reconnect_or_moves_work_to_new_link(module, monkeypatch, stop):
    first, second = Wire(registration=OK), Wire(registration=OK)
    connect = AsyncMock(side_effect=[first, second])
    monkeypatch.setattr(ws_client, "connect", connect)
    started, cleaning, release = (asyncio.Event() for _ in range(3))
    online = asyncio.Queue()
    calls, stale = [], []

    async def work():
        calls.append("called")
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            with pytest.raises(ToolError) as rejected:
                await module.replace_tools([])
            stale.append(rejected.value.code)
            for mutate in (
                lambda: module.request_stop(7),
                lambda: module.begin_drain(500),
                lambda: module.set_service_health("offline"),
                lambda: module.on_rpc("late", lambda _: {}),
                lambda: module.on_config(lambda *_: {}),
                lambda: module.on_event(lambda *_: {}),
                lambda: module.cancel("call-1"),
            ):
                with pytest.raises(ToolError, match="callback connection closed"):
                    mutate()
            assert (await module.dispatch_config(2, {}))["reason"] == "connection_closed"
            with pytest.raises(ToolError, match="callback connection closed"):
                await module.dispatch_rpc("late")
            refused = await module.call_tool("work", {})
            assert refused["error"]["code"] == "UNAVAILABLE"
            if module._transport is not None:
                with pytest.raises(tr.TransportError, match="another connection"):
                    await module._transport.request("module/capabilities.update", {})

    monkeypatch.setattr(module, "_start_event_delivery", lambda: online.put(module._transport))
    module.add_tool(ToolSpec("work", work, "Wait for the test cleanup"))
    task = asyncio.create_task(tr.serve(module, "ws://unused"))
    retired = None
    cleaned = []
    try:
        old = await asyncio.wait_for(online.get(), 1)
        incoming(first, "tools/call", {"call_id": "call-1", "tool": "work"})
        await asyncio.wait_for(started.wait(), 1)
        retired, = old._tasks
        first.input.put_nowait(ConnectionResetError())
        await asyncio.wait_for(cleaning.wait(), 1)
        current = await asyncio.wait_for(online.get(), 1)
        assert current is not old and old._reader.done() and old._heartbeat.done()
        assert not retired.done() and module.inflight == 1
        first.close.assert_awaited_once()

        # Even if Core restarts its call IDs, cancellation on the new link
        # cannot hit the retiring operation on the old one.
        incoming(second, "tools/cancel", {"call_id": "call-1"})
        deadline = asyncio.get_running_loop().time() + 1
        while not second.replies and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.001)
        assert second.replies == [{"jsonrpc": "2.0", "id": "rpc", "result": {"cancelled": False}}]
        assert not retired.done() and module.inflight == 1
        if stop == "release_online":
            release.set()
            await asyncio.wait_for(retired, 1)
            assert module._transport is current and module.inflight == 0
            assert not module.draining and not module._stopped.is_set() and not task.done()
            assert module._exit_code == 0 and module._service_health is None
            assert "late" not in module._rpc_handlers and module._config_handler is None
            assert module._event_handler is None
        if stop == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        else:
            module.request_stop()
            assert await asyncio.wait_for(task, 1) == 0
        if stop != "release_online":
            assert not retired.done() and module.inflight == 1
        assert current._reader.done() and current._heartbeat.done()
        second.close.assert_awaited_once()
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if retired is not None:
            cleaned = await asyncio.wait_for(asyncio.gather(retired, return_exceptions=True), 1)
    assert cleaned == [None]
    assert stale == ["UNAVAILABLE"] and calls == ["called"] and module.inflight == 0
    assert second.sent == first.sent == ["module/register"]
    assert not first.replies and module.tool_names == ("work",)


async def test_disconnected_thread_worker_keeps_slot_until_it_really_finishes(module, monkeypatch):
    from threading import Event

    first, second = Wire(registration=OK), Wire(registration=OK)
    monkeypatch.setattr(ws_client, "connect", AsyncMock(side_effect=[first, second]))
    started, online = asyncio.Event(), asyncio.Queue()
    release = Event()
    loop = asyncio.get_running_loop()

    def work():
        assert module.set_service_health("degraded") is module
        loop.call_soon_threadsafe(started.set)
        release.wait(timeout=5)
        with pytest.raises(ToolError, match="callback connection closed"):
            module.set_service_health("offline")
        with pytest.raises(ToolError, match="callback connection closed"):
            module.request_stop(7)
        return {}

    module.add_tool(ToolSpec("work", work, "Wait inside the test worker thread"))
    monkeypatch.setattr(module, "_start_event_delivery", lambda: online.put(module._transport))
    task = asyncio.create_task(tr.serve(module, "ws://unused"))
    try:
        old = await asyncio.wait_for(online.get(), 1)
        incoming(first, "tools/call", {"call_id": "sync", "tool": "work"})
        await asyncio.wait_for(started.wait(), 1)
        assert module._service_health == "degraded"
        retired, = old._tasks
        first.input.put_nowait(ConnectionResetError())
        await asyncio.wait_for(online.get(), 1)
        assert module.inflight == 1 and not retired.done()
        release.set()
        await asyncio.wait_for(retired, 1)
        assert module.inflight == 0 and not first.replies and not second.replies
        assert module._service_health == "degraded" and not module._stopped.is_set()
    finally:
        release.set()
        module.request_stop()
        assert await asyncio.wait_for(task, 1) == 0


async def test_wire_queued_cancel_duplicate_id_and_current_core_drain(module, monkeypatch):
    wire = Wire(registration=OK)
    connect = AsyncMock(return_value=wire)
    monkeypatch.setattr(ws_client, "connect", connect)
    module.max_concurrency = 1
    online, entered, release = (asyncio.Event() for _ in range(3))
    observed = []

    async def ready():
        online.set()

    async def work(label: str):
        observed.append(label)
        if label == "first":
            entered.set()
            await release.wait()
        return {"label": label}

    async def reply(request_id):
        async def find():
            while True:
                for message in wire.replies:
                    if message.get("id") == request_id:
                        return message["result"]
                await asyncio.sleep(0)
        return await asyncio.wait_for(find(), 1)

    module.add_tool(ToolSpec("work", work, "Inert wire call", timeout_ms=4000))
    monkeypatch.setattr(module, "_start_event_delivery", ready)
    task = asyncio.create_task(tr.serve(module, "ws://unused"))

    def call(request_id, call_id, label):
        incoming(wire, "tools/call", {"call_id": call_id, "tool": "work", "args": {"label": label}},
                 request_id=request_id)

    try:
        await asyncio.wait_for(online.wait(), 1)
        call("first", "a", "first")
        await asyncio.wait_for(entered.wait(), 1)
        call("second", "b", "second")
        call("duplicate", "a", "duplicate")
        # All three frames are queued in the same turn, before the reader
        # yields; B still gets admitted before the following cancel handler.
        incoming(wire, "tools/cancel", {"call_id": "b"}, request_id="cancel")
        assert (await reply("duplicate"))["error"]["code"] == "INVALID_ARGUMENT"
        assert await reply("cancel") == {"cancelled": True}
        assert (await reply("second"))["error"]["code"] == "CANCELLED"
        assert module.inflight == 1 and observed == ["first"]
        incoming(wire, "module/drain", {"grace_ms": 1000}, request_id="drain")
        assert await reply("drain") == {"accepted": True}
        assert module.draining and not task.done()
        release.set()
        assert (await reply("first"))["result"] == {"label": "first"}
        assert await asyncio.wait_for(task, 1) == 0
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert module.inflight == 0 and not module._tasks and observed == ["first"]
    connect.assert_awaited_once()
    wire.close.assert_awaited_once()
