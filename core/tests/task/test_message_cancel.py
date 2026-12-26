"""Cancel an accepted subagent follow-up before its executor can run."""

import asyncio

import pytest

from vade.tasks.rpc import TaskRPC

from .helpers import FakeConnection, GateExecutor, make_log, make_registry


def _connection():
    conn = FakeConnection()
    conn.auth_mode = "device_key"
    conn.native_ui_live = lambda: True
    return conn


def _turn_events(log, session_id, turn_id):
    return [e.type for e in log.store.read_since(session_id, 0)
            if e.type.startswith("turn.") and e.payload.get("turn_id") == turn_id]


@pytest.mark.parametrize("phase", ["cancelling", "cancelled", "late_status", "forced"])
def test_cancel_only_drops_own_queued_messages(phase, monkeypatch):
    async def scenario():
        gate = GateExecutor()
        entered = asyncio.Event()

        async def run(turn, content):
            entered.set()
            return await gate(turn, content)

        log = make_log(executor=run)
        registry = make_registry(log, subagent_message=True, cancel_grace_ms=0)
        rpc = TaskRPC(registry, session_log=log)
        conn = _connection()
        parent, child = log.create_session(), log.create_session()

        async def spawn(name):
            return await registry.spawn(kind="subagent", name=name, session_id=parent.id,
                                        child_session_id=child.id)

        async def send(task):
            result = await rpc.subagent_message(conn, {"task_id": task.task_id, "text": "more"})
            assert result["delivery"] == "queued"
            return result["turn_id"]

        try:
            target, other = await spawn("target"), await spawn("other")
            first, _ = await log.submit(child.id, [{"type": "text", "text": "hold"}], "first")
            await asyncio.wait_for(entered.wait(), 2)
            a = await send(target)
            keep = await send(other)
            b = await send(target)
            plain, _ = await log.submit(child.id, [{"type": "text", "text": "plain"}], "plain")
            assert [p["turn_id"] for p in log.queue_state(child.id)["pending"]] == [
                a, keep, b, plain.id,
            ]

            # Control the grace deadline explicitly, independent of machine speed.
            finished = asyncio.Event()
            if phase == "forced":
                registry.add_terminal_listener(lambda task: finished.set())
            else:
                deadline = asyncio.Event()
                monkeypatch.setattr(registry, "_force_cancel", lambda *_: deadline.wait())
            await rpc.task_cancel(conn, {"task_id": target.task_id})
            if phase == "forced":
                await asyncio.wait_for(finished.wait(), 2)
                assert registry.require(target.task_id).forced
            elif phase == "cancelled":
                await registry.finish(target.task_id, "cancelled")
            elif phase == "late_status":
                await registry.set_state(target.task_id, "running")
                assert registry.cancel_token(target.task_id).cancelled
            else:
                assert registry.require(target.task_id).state.value == "cancelling"
            conn.native_ui_live = lambda: False  # accepted work outlives the socket
            gate.gate.set()
            await log.wait_idle(child.id)

            assert gate.order == [first.id, keep, plain.id]
            for tid in (a, b):
                assert log.store.find_turn(child.id, tid).state.value == "cancelled"
                assert _turn_events(log, child.id, tid) == ["turn.queued", "turn.cancelled"]
            for tid in gate.order:
                assert log.store.find_turn(child.id, tid).state.value == "completed"
            assert log.queue_state(child.id)["pending"] == []
        finally:
            await registry.aclose()
            await log.close()

    asyncio.run(scenario())


def test_cancel_during_started_event_skips_executor():
    async def scenario():
        gate = GateExecutor()
        gate.gate.set()
        log = make_log(executor=gate)
        registry = make_registry(log, subagent_message=True)
        rpc = TaskRPC(registry, session_log=log)
        parent, child = log.create_session(), log.create_session()
        task = await registry.spawn(kind="subagent", name="target", session_id=parent.id,
                                    child_session_id=child.id)
        emit = log.emit

        async def cancel_on_start(sid, event_type, *args, **kwargs):
            event = await emit(sid, event_type, *args, **kwargs)
            if sid == child.id and event_type == "turn.started":
                await registry.cancel(task.task_id)
            return event

        log.emit = cancel_on_start
        try:
            result = await rpc.subagent_message(_connection(), {"task_id": task.task_id, "text": "more"})
            await log.wait_idle(child.id)
            assert gate.order == []
            assert _turn_events(log, child.id, result["turn_id"]) == [
                "turn.queued", "turn.started", "turn.interrupted",
            ]
        finally:
            await registry.aclose()
            await log.close()

    asyncio.run(scenario())
