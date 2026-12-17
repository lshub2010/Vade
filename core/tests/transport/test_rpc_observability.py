"""REQ-001 FR-10, FR-3.7 and socket liveness through real dispatch boundaries."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace

import pytest

from vade.app import make_rpc_handler
from vade.audit.reader import AuditReader
from vade.audit.writer import AuditWriter
from vade.errors import VadeError
from vade.transport.connection import Connection, RpcError

from test_connection_io import FakeWs, FakeCrypto, inbound, start, stop, wait_until


@pytest.mark.asyncio
async def test_real_connection_records_status_not_payload_and_joins_turn(tmp_path):
    writer = AuditWriter(tmp_path / "audit.db", sync=True)
    secret = "do-not-store-any-of-this"
    turn_id, session_id = "a" * 32, "b" * 32

    async def handler(connection, message):
        if message["method"] == "ui/submit":
            return {"turn_id": turn_id, "body": secret}
        if message["method"] == "session/list":
            return {"oversized": secret * 5000}
        return RpcError("READ_ONLY_SESSION", secret, {secret: secret})

    ws = FakeWs()
    connection, task = await start(ws, on_rpc=handler, audit=writer, browser_session=True)
    try:
        for ix, method in enumerate(("ui/submit", "approval/decide", "session/list", secret)):
            ws.feed(json.dumps({
                "id": secret + str(ix), "method": method, "params": {
                    "session_id": session_id, "content": [{"type": "text", "text": secret}],
                    "csrf": secret, "value": secret, secret: secret,
                },
            }).encode())
        await wait_until(lambda: len(ws.sent) == 4)
        assert json.loads(ws.sent[2])["error"]["code"] == "PAYLOAD_TOO_LARGE"
        reader = AuditReader(writer.path)
        rows = reader.query(kind="rpc")["items"]
        assert len(rows) == 4
        assert secret not in json.dumps(rows)
        assert {row["method"] for row in rows} == {"ui/submit", "approval/decide", "session/list", "unknown"}
        assert all(row["duration_ms"] >= 0 and row["extra"]["e2e"] is False for row in rows)
        assert all(row["extra"]["direction"] == "in" and row["args_redacted"]["parts"] == 1 for row in rows)
        assert {row["method"]: row["code"] for row in rows} == {
            "ui/submit": None, "approval/decide": "READ_ONLY_SESSION",
            "session/list": "PAYLOAD_TOO_LARGE", "unknown": "READ_ONLY_SESSION",
        }
        [submitted] = reader.query(turn_id=turn_id)["items"]
        assert submitted["status"] == "ok" and submitted["session_id"] == session_id
    finally:
        await stop(connection, task)
        writer.close()


@pytest.mark.asyncio
async def test_outbound_request_reply_timeout_and_notification_are_distinct():
    rows = []
    ws = FakeWs()
    conn, task = await start(ws, FakeCrypto(), audit=SimpleNamespace(record=rows.append))
    conn.registered_node = ("org.example.notes", "main")
    try:
        call = asyncio.create_task(conn.request("tools/call", {"args": {"body": "private-value"}}))
        await wait_until(lambda: len(ws.sent) == 1)
        ws.feed(inbound({"id": 1, "result": {"ok": False, "error": {
            "code": "INVALID_ARGUMENT", "message": "private-value",
        }}}))
        assert (await call)["ok"] is False
        with pytest.raises(asyncio.TimeoutError):
            await conn.request("state/get", {"page_id": "private-value"}, timeout_s=0.01)
        await conn.notify("module/config", {"values": {"custom": "private-value"}})
        assert "private-value" not in json.dumps(rows)
        assert len(rows) == 3  # no second row for a matching response
        assert [r["code"] for r in rows] == ["INVALID_ARGUMENT", "TIMEOUT", None]
        assert [r["extra"]["notification"] for r in rows] == [False, False, True]
        assert rows[0]["args_redacted"]["arguments"] == 1
        assert all(r["module_id"] == "org.example.notes" and r["instance_id"] == "main" for r in rows)
        assert all(r["extra"]["e2e"] is True and r["extra"]["direction"] == "out" for r in rows)
    finally:
        await stop(conn, task)


@pytest.mark.asyncio
async def test_sink_failure_does_not_suppress_refusal_or_cancellation():
    def fail(_event):
        raise ValueError("unavailable")

    async def handler(_connection, _message):
        raise VadeError("PERMISSION_DENIED", "denied", fatal=True)

    conn = Connection(FakeWs(), None, connection_id="demo", browser_session=True,
                      on_rpc=handler, audit=SimpleNamespace(record=fail))
    with pytest.raises(VadeError) as refused:
        await conn._dispatch(b'{"method":"module/register","id":1}')
    assert refused.value.code == "PERMISSION_DENIED" and refused.value.fatal
    call = asyncio.create_task(conn.request("state/get"))
    await wait_until(lambda: bool(conn._pending))
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert not conn._pending


@pytest.mark.asyncio
async def test_heartbeat_shape_and_routing_are_bound_to_registered_connection():
    seen = []
    app = SimpleNamespace(registry=SimpleNamespace(touch=lambda *node, **kw: seen.append((node, kw))))
    handler = make_rpc_handler(app)
    peer = SimpleNamespace(connection_id="live", registered_node=("org.example.notes", "main"))
    beat = {"method": "module/heartbeat", "params": {"load": 0.5, "inflight": 0, "module_id": "other"}}
    response = await handler(peer, beat)
    assert response["ok"] is True
    assert datetime.fromisoformat(response["server_time"]).utcoffset().total_seconds() == 0
    for invalid in (None, {}, {"load": True, "inflight": 0}, {"load": 1.01, "inflight": 0},
                    {"load": 1, "inflight": False}, {"load": 0, "inflight": -1}):
        error = await handler(peer, {**beat, "params": invalid})
        assert isinstance(error, RpcError) and error.code == "INVALID_ARGUMENT"
    await handler(SimpleNamespace(connection_id="not-registered"), beat)
    assert seen == [(("org.example.notes", "main"), {"connection_id": "live"})]


@pytest.mark.asyncio
async def test_service_report_is_per_authenticated_instance_and_never_changes_routing():
    """AC-21: one service may be unavailable while all sockets stay usable."""
    from vade.admin.views import to_public_view
    from vade.registry.table import Registry
    from tests.registry.test_table import manifest

    registry = Registry()
    handler = make_rpc_handler(SimpleNamespace(registry=registry))
    changed = []
    peers = []
    for i, name in enumerate(("one", "two")):
        spec = manifest(name, module="org.example." + name, tool="lookup_" + name)
        registry.register(spec, fingerprint=str(i + 1) * 16, connection_id=name)
        peers.append(SimpleNamespace(connection_id=name, registered_node=(spec.module_id, name),
                                     auth_mode="module_key", browser_session=False))
    registry.add_listener(changed.append)
    a, b = peers
    rev = registry.revision()
    before = registry.tools()

    async def report(peer, value):
        return await handler(peer, {"method": "module/heartbeat", "params": {
            "load": 0.25, "inflight": 1, "service_health": value,
            "module_id": b.registered_node[0], "instance_id": b.connection_id,
        }})

    for bad in ("", "dead", 1, None, [], {"status": "offline"}):
        refusal = await report(a, bad)
        assert isinstance(refusal, RpcError) and refusal.code == "INVALID_ARGUMENT"
    for denied in (SimpleNamespace(connection_id="new", auth_mode="module_key"),
                   SimpleNamespace(**{**vars(a), "auth_mode": "browser_session"})):
        assert (await report(denied, "offline")).code == "PERMISSION_DENIED"
    assert not changed
    assert (await report(a, "offline"))["ok"]
    assert (await report(a, "offline"))["ok"]  # unchanged beats are silent
    assert len(changed) == 1 and changed[0]["online"] is True
    assert to_public_view(registry.get(*a.registered_node))["state"] == "offline"
    assert to_public_view(registry.get(*b.registered_node))["state"] == "online"
    assert registry.get(*a.registered_node).health.value == "online"
    assert registry.tools() == before and registry.revision() == rev
    for status, expected in (("unknown", "degraded"), ("degraded", "degraded"), ("ok", "online")):
        await report(a, status)
        assert to_public_view(registry.get(*a.registered_node))["state"] == expected

    registry.register(manifest("one", module="org.example.one", tool="lookup_one"),
                      fingerprint="1" * 16, connection_id="replacement")
    await report(a, "offline")
    assert registry.get(*a.registered_node).service_health is None
    assert to_public_view(registry.get(*a.registered_node))["state"] == "online"
    registry.revoke_fingerprint("1" * 16)
    await report(a, "ok")
    assert to_public_view(registry.get(*a.registered_node))["state"] == "rejected"
