"""RFC-0021: close is an explicit authenticated write, not archive/detach."""
import asyncio

import pytest

from vade.session.manager import SessionLog
from vade.session.rpc import SessionRPC
from vade.session.sqlite_store import SQLiteStore

from .helpers import CollectSink, GateExecutor, wait_until
from .test_parts import SESSION, _log
from .test_quote_after_edit import attach, peer, submit, text


@pytest.mark.asyncio
async def test_close_requires_live_same_session_authority_and_valid_browser_csrf(tmp_path):
    log = _log(tmp_path)
    rpc = SessionRPC(log)
    live = peer("attached")
    another = log.create_session().id
    params = {"session_id": SESSION}
    try:
        await attach(rpc, live)
        live.read_only = True
        assert (await rpc.dispatch(live, "session/close", params)).code == "READ_ONLY_SESSION"
        live.read_only = False
        live.csrf_required = True
        live.accepts_csrf = lambda value: value == "accepted"
        for body in (params, {**params, "csrf": "wrong"}):
            assert (await rpc.dispatch(live, "session/close", body)).code == "ORIGIN_MISMATCH"
        allowed = {**params, "csrf": "accepted"}
        assert (await rpc.dispatch(live, "session/close", {**allowed, "session_id": another})).code == "PERMISSION_DENIED"
        assert (await rpc.dispatch(peer("attached"), "session/close", params)).code == "PERMISSION_DENIED"
        live.auth_mode = "module_key"
        assert (await rpc.dispatch(live, "session/close", allowed)).code == "PERMISSION_DENIED"
        live.auth_mode = "browser_session"
        await rpc.dispatch(live, "ui/detach", params)
        assert (await rpc.dispatch(live, "session/close", allowed)).code == "PERMISSION_DENIED"
        assert log.get_session(SESSION).state == log.get_session(another).state == "open"
        await attach(rpc, live)
        assert await rpc.dispatch(live, "session/close", allowed) == {"ok": True, "state": "closed"}
    finally:
        await log.close()


@pytest.mark.asyncio
async def test_close_is_idempotent_durable_read_only_and_archive_is_independent(tmp_path):
    log = _log(tmp_path)
    rpc, client = SessionRPC(log), peer("native")
    client.auth_mode = "device_key"
    ended = []
    log.set_session_end_hooks([ended.append])
    params = {"session_id": SESSION}
    try:
        await attach(rpc, client)
        await log.set_archived(SESSION, True)
        turn = await submit(rpc, client, [text("kept after close")])
        await log.wait_idle(SESSION)
        assert not ended
        await log.set_archived(SESSION, False)
        before = log.store.last_seq(SESSION)
        for _ in range(2):
            assert await rpc.dispatch(client, "session/close", params) == {"ok": True, "state": "closed"}
        updates = log.store.read_since(SESSION, before)
        assert [(e.type, e.payload["state"]) for e in updates] == [("session.updated", "closed")]
        assert ended == [SESSION]
        assert (await attach(rpc, client))["snapshot"]["session"]["state"] == "closed"
        assert log.list_sessions_page()["sessions"][0]["state"] == "closed"
        # Replaying attach must not reset the state to 'open'.
        sink = CollectSink()
        await log.attach(SESSION, before, sink)
        assert await wait_until(lambda: bool(sink.events) and sink.types()[-1] == "session.attached")
        assert sink.events[-1]["payload"]["state"] == "closed"
        message_id = log.get_session(SESSION).turns[0].user_message_id
        for method, extra in (
            ("ui/submit", {"content": [text("new")]}),
            ("turn/regenerate", {"turn_id": turn["turn_id"]}),
            ("message/edit_resubmit", {"message_id": message_id, "content": [text("edited")]}),
        ):
            refusal = await rpc.dispatch(client, method, {**params, **extra, "client_msg_id": method})
            assert refusal.code == "READ_ONLY_SESSION"
        assert len(log.get_session(SESSION).turns) == 1
    finally:
        await log.close()
    assert ended == [SESSION]

    restarted = SessionLog(SQLiteStore(tmp_path / "sessions.db"))
    restarted.set_session_end_hooks([ended.append])
    try:
        rpc = SessionRPC(restarted)
        snapshot = (await attach(rpc, client))["snapshot"]
        assert snapshot["session"]["state"] == "closed"
        assert snapshot["messages"][0]["content"] == "kept after close"
        assert (await submit(rpc, client, [text("new")], "fresh")).code == "READ_ONLY_SESSION"
        await restarted.set_archived(SESSION, True)
        assert restarted.get_session(SESSION).state == "closed"
        await restarted.delete_session(SESSION)
        assert restarted.get_session(SESSION) is None
        assert ended == [SESSION]
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_close_refuses_live_turns_and_blocks_new_claim_during_hook(tmp_path):
    log = _log(tmp_path)
    rpc, live = SessionRPC(log), peer("live")
    params = {"session_id": SESSION}
    executor = GateExecutor()
    log.set_executor(executor)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_end(_sid):
        entered.set()
        await release.wait()

    log.set_session_end_hooks([slow_end])
    try:
        await attach(rpc, live)
        await submit(rpc, live, [text("first")])
        assert await wait_until(lambda: bool(executor.order))
        refusal = await rpc.dispatch(live, "session/close", params)
        assert refusal.code == "INVALID_ARGUMENT" and refusal.data["reason"] == "turn_active"
        executor.gate.set()
        await log.wait_idle(SESSION)
        closing = asyncio.create_task(rpc.dispatch(live, "session/close", params))
        await asyncio.wait_for(entered.wait(), timeout=1)
        assert (await submit(rpc, live, [text("late")], "late")).code == "READ_ONLY_SESSION"
        release.set()
        assert (await closing)["state"] == "closed"
    finally:
        executor.gate.set()
        release.set()
        await log.close()
