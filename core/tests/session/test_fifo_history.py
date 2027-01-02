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


def _app(tmp_path):
    app = SimpleNamespace(config={"core.data_dir": str(tmp_path), "llm.provider": "mock"},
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
