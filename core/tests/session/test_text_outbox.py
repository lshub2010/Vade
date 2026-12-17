"""RFC-0032. In-process ASGI + real SessionRPC/SQLite, no provider or external network."""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager

import pytest

from vade.session.rpc import SessionRPC
from vade.transport.server import CoreApp

from .test_parts import SESSION, _log
from .test_quote_after_edit import peer, text


def request(n):
    return {"session_id": SESSION, "client_msg_id": f"text-{n}", "text_outbox_v1": True,
            "content": [text(f"消息 {n}")]}


@pytest.mark.asyncio
async def test_opt_in_is_explicit_named_and_requires_current_ui(tmp_path):
    log = _log(tmp_path)
    rpc = SessionRPC(log)
    conn = peer("a")
    conn.auth_mode = "device_key"
    conn.native_ui_live = lambda: True

    async def attach(**fields):
        return await rpc.dispatch(conn, "ui/attach", {"session_id": SESSION, **fields})

    try:
        assert "text_outbox_v1" not in await attach(session_id=None, text_outbox_v1=True)
        for value in [None, False, "true", 1]:
            assert "text_outbox_v1" not in await attach(text_outbox_v1=value)
        for mode in ["module_key", "browser_session", None]:
            conn.auth_mode = mode
            assert (await attach(text_outbox_v1=True))["text_outbox_v1"] is False
        conn.auth_mode = "device_key"
        conn.read_only = True
        assert (await attach(text_outbox_v1=True))["text_outbox_v1"] is False
        assert (await rpc.dispatch(conn, "ui/submit", request(1))).code == "READ_ONLY_SESSION"
        conn.read_only = False
        assert (await attach(text_outbox_v1=True))["text_outbox_v1"] is True
        conn.native_ui_live = lambda: False
        assert (await rpc.dispatch(conn, "ui/submit", request(1))).code == "PERMISSION_DENIED"
        conn.native_ui_live = lambda: True
        await attach()  # replaces the sink without granting a new one
        assert (await rpc.dispatch(conn, "ui/submit", request(1))).code == "PERMISSION_DENIED"
        await attach(text_outbox_v1=True)
        assert not log.get_session(SESSION).messages
        assert "turn_id" in await rpc.dispatch(conn, "ui/submit", request(1))
        await log.wait_idle(SESSION)
        await log.close_session(SESSION)
        assert (await attach(text_outbox_v1=True))["text_outbox_v1"] is False
    finally:
        await log.close()


@asynccontextmanager
async def paired(app):
    incoming, outgoing = asyncio.Queue(), asyncio.Queue()
    task = asyncio.create_task(app({
        "type": "websocket", "path": "/ws", "scheme": "wss",
        "headers": [(b"origin", b"https://test.invalid"), (b"host", b"test.invalid"),
                    (b"cookie", b"__Host-ac_ui=fixture")],
    }, incoming.get, outgoing.put))

    async def call(method, **params):
        await incoming.put({"type": "websocket.receive", "bytes": json.dumps({
            "jsonrpc": "2.0", "method": method, "id": 1, "params": params,
        }).encode()})
        while True:
            response = json.loads((await asyncio.wait_for(outgoing.get(), 2))["bytes"])
            if "id" in response:
                return response.get("result") or response["error"]

    try:
        assert (await asyncio.wait_for(outgoing.get(), 2))["type"] == "websocket.accept"
        yield call
    finally:
        await incoming.put({"type": "websocket.disconnect"})
        await asyncio.wait_for(task, 2)


@pytest.mark.asyncio
async def test_three_texts_lost_ack_reconnect_idempotency_and_permissions(tmp_path):
    log = _log(tmp_path)
    rpc = SessionRPC(log)

    async def on_rpc(conn, message):
        return await rpc.dispatch(conn, message["method"], message["params"])

    app = CoreApp(config={}, on_rpc=on_rpc)
    row = {"device_id": "ui-a", "read_only": False, "revoked": False,
           "csrf_hash": hashlib.sha256(b"test-proof").hexdigest()}
    app._sessions["fixture"] = row
    opt = {"session_id": SESSION, "text_outbox_v1": True, "queued_user_v1": True}
    good = {"csrf": "test-proof"}
    try:
        async with paired(app) as call:
            start = await call("ui/attach", **opt)
            assert start["text_outbox_v1"] is True
            assert (await call("ui/submit", **request(1)))["code"] == "ORIGIN_MISMATCH"
            first = await call("ui/submit", **request(1), **good)
            # Lose the first ACK. A cached CSRF success must not accept a stale proof.
            assert (await call("ui/submit", **request(2), csrf="stale"))["code"] == "ORIGIN_MISMATCH"
            assert (await call("ui/submit", **request(2)))["code"] == "ORIGIN_MISMATCH"
        async with paired(app) as call:
            assert (await call("ui/submit", **request(1), **good))["code"] == "PERMISSION_DENIED"
            recovered = await call("ui/attach", **opt, last_seq=start["from_seq"])
            assert recovered["text_outbox_v1"] is True
            assert recovered["snapshot"]["turns"][0]["client_msg_id"] == "text-1"
            assert (await call("ui/submit", **request(1), **good))["turn_id"] == first["turn_id"]
            for n in (2, 3):
                assert "turn_id" in await call("ui/submit", **request(n), **good)
            await log.wait_idle(SESSION)
            invalid = dict(request(4), content=[text("a"), text("b")])
            assert (await call("ui/submit", **invalid, **good))["code"] == "INVALID_ARGUMENT"
            row["read_only"] = True
            assert (await call("ui/submit", **request(4), **good))["code"] == "PERMISSION_DENIED"
        async with paired(app) as call:
            assert (await call("ui/attach", **opt))["text_outbox_v1"] is False
            assert (await call("ui/submit", **request(4), **good))["code"] == "READ_ONLY_SESSION"
        events = [e for e in log.store.read_since(SESSION, 0) if e.type == "turn.queued"]
        assert [e.payload["client_msg_id"] for e in events] == ["text-1", "text-2", "text-3"]
        assert [m.content for m in log.get_session(SESSION).messages if m.role == "user"] == [
            "消息 1", "消息 2", "消息 3"]
    finally:
        await log.close()


class DelayedUsage:
    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def gate(self, _session):
        self.calls += 1
        self.entered.set()
        await self.release.wait()
        return {"allowed": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revocation", "new_attachment"])
async def test_before_commit_wait_cannot_inherit_new_ui_authority(tmp_path, change):
    log = _log(tmp_path)
    rpc = SessionRPC(log)
    conn = peer("fixture-native")
    conn.auth_mode = "device_key"
    conn.native_ui_live = lambda: True
    attach = {"session_id": SESSION, "text_outbox_v1": True}
    gate = DelayedUsage()
    log.usage = gate
    try:
        assert (await rpc.dispatch(conn, "ui/attach", attach))["text_outbox_v1"] is True
        pending = asyncio.create_task(rpc.dispatch(conn, "ui/submit", request(1)))
        await asyncio.wait_for(gate.entered.wait(), 2)
        if change == "revocation":
            conn.native_ui_live = lambda: False
        else:
            assert (await rpc.dispatch(conn, "ui/attach", attach))["text_outbox_v1"] is True
        gate.release.set()
        assert (await asyncio.wait_for(pending, 2)).code == "PERMISSION_DENIED"
        session = log.get_session(SESSION)
        assert not session.turns and not session.messages
        assert not any(row.type == "turn.queued" for row in log.store.read_since(SESSION, 0))
    finally:
        gate.release.set()
        await log.close()


@pytest.mark.asyncio
async def test_lost_authority_stops_a_submission_waiting_for_the_commit_lock(tmp_path):
    log = _log(tmp_path)
    rpc = SessionRPC(log)
    conn = peer("fixture-native")
    conn.auth_mode = "device_key"
    conn.native_ui_live = lambda: True
    gate = DelayedUsage()
    log.usage = gate
    try:
        assert (await rpc.dispatch(conn, "ui/attach", {"session_id": SESSION, "text_outbox_v1": True}))[
            "text_outbox_v1"
        ]
        async with log._emit_lock(SESSION):
            task = asyncio.create_task(rpc.dispatch(conn, "ui/submit", request(1)))
            await asyncio.wait_for(gate.entered.wait(), 2)
            gate.release.set()
            # The queue claim proves validation returned and the write is
            # suspended by the actual session commit lock, not the usage stub.
            await asyncio.sleep(0)
            assert log._queues[SESSION]._claims
            assert not task.done()
            conn.native_ui_live = lambda: False
        assert (await asyncio.wait_for(task, 2)).code == "PERMISSION_DENIED"
        assert not log._queues[SESSION]._claims
        assert log.store.find_turn_by_client_msg(SESSION, "text-1") is None
    finally:
        gate.release.set()
        await log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed_legacy", [False, True])
async def test_same_key_from_two_connections_returns_one_durable_receipt(tmp_path, mixed_legacy):
    log = _log(tmp_path)
    rpc = SessionRPC(log)
    gate = DelayedUsage()
    log.usage = gate
    listeners = [peer("fixture-a"), peer("fixture-b")]
    attach = {"session_id": SESSION, "text_outbox_v1": True}
    tasks = []
    try:
        for conn in listeners:
            conn.auth_mode = "device_key"
            conn.native_ui_live = lambda: True
            assert (await rpc.dispatch(conn, "ui/attach", attach))["text_outbox_v1"] is True
        second = request(1)
        if mixed_legacy:
            del second["text_outbox_v1"]
        tasks.append(asyncio.create_task(rpc.dispatch(listeners[0], "ui/submit", request(1))))
        await asyncio.wait_for(gate.entered.wait(), 2)
        tasks.append(asyncio.create_task(rpc.dispatch(listeners[1], "ui/submit", second)))
        await asyncio.sleep(0)
        assert gate.calls == 1
        gate.release.set()
        first, other = await asyncio.wait_for(asyncio.gather(*tasks), 2)
        await log.wait_idle(SESSION)
        assert first["turn_id"] == other["turn_id"]
        assert len(log.get_session(SESSION).turns) == 1
        assert [row.content for row in log.get_session(SESSION).messages if row.role == "user"] == ["消息 1"]
        assert sum(row.type == "turn.queued" for row in log.store.read_since(SESSION, 0)) == 1
        assert not log._submitting
    finally:
        gate.release.set()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await log.close()
