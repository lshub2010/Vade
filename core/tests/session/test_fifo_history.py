"""AC-12: a queued input belongs to its own model request, not an earlier one."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from vade.llm.base import Delta
from vade.llm.mock import MockLLMProvider
from vade.loop.catalog import catalog_message
from vade.registry.table import Registry
from vade.session import _history_of, install
from vade.session.models import Message, Session, Turn, TurnState


def _app(tmp_path, **settings):
    app = SimpleNamespace(config={"core.data_dir": str(tmp_path), "llm.provider": "mock", **settings},
                          registry=Registry(), module_caller=object())
    install(app)
    app.loop.llm = MockLLMProvider([[Delta(text=f"answer-{i}")] for i in range(1, 6)])
    return app


def _prompts(app):
    return [[m["content"] for m in call["messages"] if m["role"] != "system"]
            for call in app.loop.llm.calls]


def _text(value):
    return [{"type": "text", "text": value}]


@pytest.mark.parametrize("cancel_middle", [False, True])
def test_provider_sees_the_fifo_prefix_while_the_log_keeps_arrival_order(tmp_path, cancel_middle):
    async def scenario():
        app = _app(tmp_path)
        log = app.session
        sid = log.create_session().id
        entered, ready = asyncio.Event(), asyncio.Event()

        async def first_prompt(parts):
            entered.set()
            await asyncio.wait_for(ready.wait(), timeout=3)
            return parts

        # First prompt is still being prepared when the next two inputs arrive.
        app.prompt_hooks = [first_prompt]
        try:
            one, _ = await log.submit(sid, _text("one"), "a-1")
            await asyncio.wait_for(entered.wait(), timeout=3)
            two, _ = await log.submit(sid, _text("two"), "b-2")
            three, _ = await log.submit(sid, _text("three"), "a-3")
            queue = log.queue_state(sid)
            assert queue["running"] == one.id
            assert [q["turn_id"] for q in queue["pending"]] == [two.id, three.id]
            if cancel_middle:
                assert await log.cancel(sid, two.id)
            ready.set()
            await log.wait_idle(sid)
            expected = [["one"]]
            if cancel_middle:
                expected.append(["one", "answer-1", "three"])
            else:
                expected.extend([["one", "answer-1", "two"],
                                 ["one", "answer-1", "two", "answer-2", "three"]])
            assert _prompts(app) == expected
            assert [m["content"] for m in log.snapshot(sid)["messages"]][:3] == ["one", "two", "three"]
            assert [t.id for t in log.get_session(sid).turns] == [one.id, two.id, three.id]
            completed = [e.payload["turn_id"] for e in log.store.read_since(sid, 0) if e.type == "turn.completed"]
            assert completed == ([one.id, three.id] if cancel_middle else [one.id, two.id, three.id])
            await log.submit(sid, _text("four"), "b-4")
            await log.wait_idle(sid)
            assert _prompts(app)[-1] == expected[-1] + [f"answer-{len(expected)}", "four"]
        finally:
            ready.set()
            await log.close()

    asyncio.run(scenario())


def test_regenerate_reuses_the_original_user_and_edit_replaces_it(tmp_path):
    async def scenario():
        app = _app(tmp_path)
        log = app.session
        sid = log.create_session().id
        try:
            first, _ = await log.submit(sid, _text("one"), "a-1")
            await log.wait_idle(sid)
            await log.regenerate(sid, first.id, "a-2")
            await log.wait_idle(sid)
            await log.edit_resubmit(sid, first.user_message_id, _text("edited"), "a-3")
            await log.wait_idle(sid)
            await log.submit(sid, _text("next"), "a-4")
            await log.wait_idle(sid)
            assert _prompts(app) == [["one"], ["one"], ["edited"], ["edited", "answer-3", "next"]]
        finally:
            await log.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("injection", ["legacy", "layered"])
@pytest.mark.parametrize("cancelled", [False, True], ids=["completed", "cancelled-before-execution"])
def test_compaction_preserves_only_the_current_retry_input(tmp_path, injection, cancelled):
    async def scenario():
        app = _app(tmp_path, **{"compaction.protect_last_n": 0, "prompt.injection": injection})
        log = app.session
        sid = log.create_session().id
        try:
            # Exceed the default compaction threshold. The protected prefix
            # alone exceeds the target, so every unprotected row will go.
            for key in ("a", "b"):
                await log.submit(sid, _text(key * 32_000), key)
                await log.wait_idle(sid)
            original, _ = await log.submit(
                sid, _text("retry me"), "c", can_start=(lambda: False) if cancelled else None,
            )
            await log.wait_idle(sid)
            previous = log.store.find_turn(sid, original.id)
            if cancelled:
                assert previous.state is TurnState.CANCELLED and previous.started_at is None
                assert len(app.loop.llm.calls) == 2
            else:
                assert previous.state is TurnState.COMPLETED
                assert _prompts(app)[-1].count("retry me") == 1
            before = log.get_session(sid).messages
            question = next(m for m in before if m.id == original.user_message_id)
            retry = await log.regenerate(sid, original.id, "retry")
            await log.wait_idle(sid)

            turn = log.store.find_turn(sid, retry["turn_id"])
            assert turn.user_message_id == question.id
            assert turn.state is TurnState.COMPLETED
            prompt = _prompts(app)[-1]
            assert prompt.count("retry me") == 1
            assert "answer-3" not in prompt
            assert [m for m in log.get_session(sid).messages if m.content == "retry me"] == [question]

            # Only this request can protect the reused row by its ID.
            await log.submit(sid, _text("next"), "d")
            await log.wait_idle(sid)
            assert "retry me" not in _prompts(app)[-1]
            assert _prompts(app)[-1][-1] == "next"
        finally:
            await log.close()

    asyncio.run(scenario())


def test_catalog_legacy_partial_and_tool_order_are_preserved():
    reminder = catalog_message([], "a" * 64)
    turns = (Turn("old", "s", TurnState.INTERRUPTED), Turn("now", "s", TurnState.RUNNING),
             Turn("later", "s", TurnState.QUEUED))
    rows = (
        Message("prefix", "s", "user", "old database row", turn_id="unknown"),
        Message("u1", "s", "user", "first", turn_id="old"),
        Message("u2", "s", "user", "second", turn_id="now"),
        Message("u3", "s", "user", "third", turn_id="later"),
        Message("cat", "s", "user", reminder, turn_id="old"),
        Message("call", "s", "assistant", "", turn_id="old", tool_calls=({"id": "fixed"},)),
        Message("result", "s", "tool", "result", turn_id="old", tool_call_id="fixed"),
        Message("partial", "s", "assistant", "partial", turn_id="old", partial=True),
    )
    session = Session("s", created_at=0, messages=rows, turns=turns)
    log = SimpleNamespace(get_session=lambda sid: session)
    assert [m.id for m in _history_of(log)("s")] == ["prefix", "u1", "call", "result", "partial", "u2"]
    assert [m.id for m in _history_of(log, layered=True)("s")] == [
        "prefix", "u1", "cat", "call", "result", "partial", "u2",
    ]
    assert session.messages == rows


def test_cancelled_tail_can_still_be_explicitly_regenerated(tmp_path):
    async def scenario():
        app = _app(tmp_path)
        log = app.session
        sid = log.create_session().id
        entered, ready = asyncio.Event(), asyncio.Event()

        async def first_prompt(parts):
            entered.set()
            await asyncio.wait_for(ready.wait(), timeout=3)
            return parts

        app.prompt_hooks = [first_prompt]
        try:
            await log.submit(sid, _text("first"), "a-1")
            await asyncio.wait_for(entered.wait(), timeout=3)
            tail, _ = await log.submit(sid, _text("later"), "b-2")
            assert await log.cancel(sid, tail.id)
            ready.set()
            await log.wait_idle(sid)
            assert _prompts(app) == [["first"]]
            await log.regenerate(sid, tail.id, "b-3")
            await log.wait_idle(sid)
            assert _prompts(app)[-1] == ["first", "answer-1", "later"]
            assert [m.content for m in log.get_session(sid).messages if m.role == "user"] == ["first", "later"]
        finally:
            ready.set()
            await log.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("reopen", [False, True], ids=["live", "reopen"])
@pytest.mark.parametrize("case", ["before_executor", "during_provider", "regenerate"])
def test_subagent_interruption_prompt_history(tmp_path, case, reopen):
    """Only an explicit retry may send a follow-up rejected at executor entry."""
    from vade.tasks.rpc import TaskRPC
    from ..task.helpers import FakeConnection, make_registry

    async def scenario():
        app = _app(tmp_path)
        log = app.session
        registry = make_registry(log, subagent_message=True)
        rpc = TaskRPC(registry, session_log=log)
        conn = FakeConnection()
        conn.auth_mode = "device_key"
        conn.native_ui_live = lambda: True
        parent, child = log.create_session(), log.create_session()
        sid = child.id
        task = await registry.spawn(kind="subagent", name="target", session_id=parent.id,
                                    child_session_id=sid)
        marker = "A-followup-7dc2"
        entered = asyncio.Event()
        emit = log.emit
        chat = app.loop.llm.chat

        async def cancel_on_start(session_id, event_type, *args, **kwargs):
            event = await emit(session_id, event_type, *args, **kwargs)
            if (session_id == sid and event_type == "turn.started"
                    and not registry.require(task.task_id).is_terminal):
                await rpc.task_cancel(conn, {"task_id": task.task_id})
                await registry.finish(task.task_id, "cancelled")
            return event

        async def pause_first_request(*args, **kwargs):
            async for delta in chat(*args, **kwargs):
                if not entered.is_set():
                    entered.set()
                    await asyncio.Event().wait()  # interrupted before the first delta
                yield delta

        if case == "during_provider":
            app.loop.llm.chat = pause_first_request
        else:
            log.emit = cancel_on_start
        try:
            result = await rpc.subagent_message(conn, {"task_id": task.task_id, "text": marker})
            tid = result["turn_id"]
            if case == "during_provider":
                await asyncio.wait_for(entered.wait(), timeout=3)
                assert await log.interrupt(sid, tid)
            await log.wait_idle(sid)
            assert _prompts(app) == ([[marker]] if case == "during_provider" else [])

            if reopen:
                await log.close()
                app = _app(tmp_path)
                log = app.session
            row = log.store.find_turn(sid, tid)
            assert row.state is TurnState.INTERRUPTED
            assert [m["content"] for m in log.snapshot(sid)["messages"]] == [marker]
            if case == "regenerate":
                await log.regenerate(sid, tid, "retry")
                expected = [marker]
            else:
                await log.submit(sid, _text("B-normal"), "next")
                expected = [marker, "B-normal"] if case == "during_provider" else ["B-normal"]
            await log.wait_idle(sid)
            assert _prompts(app)[-1] == expected
            assert row.stopped_reason == (None if case == "during_provider" else "cancelled_before_execution")
        finally:
            await registry.aclose()
            await log.close()

    asyncio.run(scenario())


def test_shutdown_before_cancelled_followup_dequeues(tmp_path):
    async def scenario():
        app = _app(tmp_path)
        log = app.session
        sid = log.create_session().id
        entered = asyncio.Event()

        async def hold_first(parts):
            entered.set()
            await asyncio.Event().wait()

        app.prompt_hooks = [hold_first]
        try:
            await log.submit(sid, _text("in progress"), "first")
            await asyncio.wait_for(entered.wait(), timeout=3)
            allowed = True
            pending, _ = await log.submit(sid, _text("cancelled"), "a", can_start=lambda: allowed)
            allowed = False
        finally:
            await log.close()

        app = _app(tmp_path)
        log = app.session
        try:
            assert log.store.find_turn(sid, pending.id).state is TurnState.INTERRUPTED
            await log.submit(sid, _text("next"), "b")
            await log.wait_idle(sid)
            assert _prompts(app) == [["in progress", "next"]]
        finally:
            await log.close()

    asyncio.run(scenario())


def _crash_in_followup(directory, phase):
    """Spawn target. Bypass asyncio.run cleanup, SessionLog.close and SQLite close."""
    import os
    from ..task.helpers import FakeConnection, make_registry
    from vade.tasks.rpc import TaskRPC

    async def run():
        app = _app(directory)
        log = app.session
        registry = make_registry(log, subagent_message=True)
        rpc = TaskRPC(registry, session_log=log)
        conn = FakeConnection()
        conn.auth_mode = "device_key"
        conn.native_ui_live = lambda: True
        parent, child = log.create_session(), log.create_session()
        sid = child.id
        task = await registry.spawn(kind="subagent", name="target", session_id=parent.id,
                                    child_session_id=sid)
        reached = asyncio.Event()
        emit, chat = log.emit, app.loop.llm.chat

        async def pause_start(session_id, event_type, *args, **kwargs):
            event = await emit(session_id, event_type, *args, **kwargs)
            if session_id == sid and event_type == "turn.started":
                reached.set()
                await asyncio.Event().wait()
            return event

        async def pause_provider(*args, **kwargs):
            async for delta in chat(*args, **kwargs):
                reached.set()
                await asyncio.Event().wait()
                yield delta

        if phase == "provider":
            app.loop.llm.chat = pause_provider
        else:
            log.emit = pause_start
        if phase == "queued":
            await log.submit(sid, _text("ordinary"), "hold")
            await asyncio.wait_for(reached.wait(), 5)
        tid = (await rpc.subagent_message(conn, {"task_id": task.task_id, "text": "A-followup"}))["turn_id"]
        await asyncio.wait_for(reached.wait(), 5)
        await rpc.task_cancel(conn, {"task_id": task.task_id})
        await registry.finish(task.task_id, "cancelled")
        assert any(e.type == "task.finished" and e.payload["state"] == "cancelled"
                   for e in log.store.read_since(parent.id, 0))
        assert log.store.find_turn(sid, tid).state == (
            TurnState.QUEUED if phase == "queued" else TurnState.RUNNING)
        assert _prompts(app) == ([["A-followup"]] if phase == "provider" else [])
        (directory / "crash-ids").write_text(f"{sid} {tid}")
        os._exit(73)

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["queued", "started", "provider"])
def test_hard_exit_recovers_executor_boundary(tmp_path, phase):
    import multiprocessing

    process = multiprocessing.get_context("spawn").Process(
        target=_crash_in_followup, args=(tmp_path, phase))
    process.start()
    try:
        process.join(20)
        assert process.exitcode == 73
    finally:
        if process.is_alive():
            process.kill()
            process.join()
        process.close()

    async def recover():
        log = (app := _app(tmp_path)).session
        try:
            sid, tid = (tmp_path / "crash-ids").read_text().split()
            assert log.store.find_turn(sid, tid).state is TurnState.INTERRUPTED
            assert log.store.reconcile_unfinished_turns() == 0
            assert log.snapshot(sid)["messages"][-1]["content"] == "A-followup"
            await log.submit(sid, _text("B-normal"), "next")
            await log.wait_idle(sid)
            prefix = {"queued": ["ordinary"], "started": [], "provider": ["A-followup"]}[phase]
            assert _prompts(app) == [prefix + ["B-normal"]]
        finally:
            await log.close()

    asyncio.run(recover())


@pytest.mark.parametrize("retry", [False, True], ids=["cancel-chain", "execute-last-retry"])
@pytest.mark.parametrize("reopen", [False, True], ids=["live", "reopen"])
def test_cancelled_regenerations_follow_actual_execution(tmp_path, retry, reopen):
    """Repeated cancellation keeps UI history but authorizes no future model input."""
    async def scenario():
        app = _app(tmp_path)
        log = app.session
        sid = log.create_session().id
        entered, ready = asyncio.Event(), asyncio.Event()

        async def hold_prompt(parts):
            entered.set()
            await asyncio.wait_for(ready.wait(), timeout=5)
            return parts

        app.prompt_hooks = [hold_prompt]
        try:
            await log.submit(sid, _text("first"), "hold")
            await asyncio.wait_for(entered.wait(), timeout=5)
            original, _ = await log.submit(sid, _text("A"), "a-1")
            assert await log.cancel(sid, original.id)
            again = await log.regenerate(sid, original.id, "a-2")
            assert await log.cancel(sid, again["turn_id"])
            assert all(log.store.find_turn(sid, tid).started_at is None
                       for tid in (original.id, again["turn_id"]))
            ready.set()
            await log.wait_idle(sid)
            assert _prompts(app) == [["first"]]
            if reopen:
                await log.close()
                app = _app(tmp_path)
                log = app.session
            prefix = ["first", "answer-1"]
            if retry:
                await log.regenerate(sid, again["turn_id"], "a-3")
                await log.wait_idle(sid)
                assert _prompts(app)[-1] == prefix + ["A"]
                prefix += ["A", "answer-1" if reopen else "answer-2"]
            await log.submit(sid, _text("B"), "b")
            await log.wait_idle(sid)
            assert _prompts(app)[-1] == prefix + ["B"]
            assert [m.content for m in log.get_session(sid).messages if m.role == "user"] == ["first", "A", "B"]
        finally:
            ready.set()
            await log.close()

    asyncio.run(scenario())
