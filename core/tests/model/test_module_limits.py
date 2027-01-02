"""The M6 caps apply to the request view, not to durable session history."""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from vade.errors import VadeError
from vade.llm.mock import MockLLMProvider
from vade.llm.module import ModuleLLMProvider
from vade.loop.catalog import catalog_message
from vade.loop.context import CompactionConfig
from vade.loop.engine import LoopConfig, LoopEngine
from vade.loop.tools import build_snapshot
from vade.router.dispatch import MAX_TOOL_CALL_PLAINTEXT, Router
from vade.session import install
from vade.session.models import Message, Turn, TurnState, new_id

from .helpers import chat_manifest, make_config, registry_of


class Transport:
    """Record actual tools/call messages, with the beta.1 size guard."""

    def __init__(self):
        self.requests = []

    async def call(self, target, method, params, deadline_ms):
        messages = params["args"]["messages"]
        self.requests.append(messages)
        if len(messages) > 200:
            return {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "limit 200"}}
        return {"ok": True, "result": {"message": {"content": "ok"}}}


def provider(transport, fallback=None):
    registry = registry_of(chat_manifest())
    return ModuleLLMProvider(Router(transport, registry), registry, fallback=fallback)


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [199, 200, 201, 407])
async def test_module_caps_actual_rows_without_mutating_input_or_limiting_builtin(count):
    transport = Transport()
    builtin = MockLLMProvider()
    model = provider(transport, fallback=builtin)
    request = [{"role": "system", "content": "instruction"}]
    request.extend({"role": "user", "content": str(i)} for i in range(count - 1))
    old = copy.deepcopy(request)
    _ = [d async for d in model.chat(request)]
    assert transport.requests == [[request[0], *request[1:][-199:]]]
    assert request == old
    _ = [d async for d in model.chat(request, model="builtin/test")]
    assert builtin.calls[0]["messages"] == old


@pytest.mark.asyncio
async def test_module_evicts_multi_tool_batch_as_a_unit():
    transport = Transport()
    rows = [{"role": "system", "content": "rules"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "a"}, {"id": "b"}]},
            {"role": "tool", "tool_call_id": "a", "content": "A"},
            {"role": "tool", "tool_call_id": "b", "content": "B"}]
    rows.extend({"role": "user", "content": str(i)} for i in range(197))
    _ = [d async for d in provider(transport).chat(rows)]
    assert transport.requests == [[rows[0], *rows[4:]]]


@pytest.mark.asyncio
async def test_mandatory_rows_alone_cannot_fit():
    transport = Transport()
    rows = [{"role": "system", "content": str(i)} for i in range(200)]
    rows.append({"role": "user", "content": "must survive"})
    with pytest.raises(VadeError) as caught:
        _ = [d async for d in provider(transport).chat(rows)]
    assert caught.value.code == "PAYLOAD_TOO_LARGE"
    assert not transport.requests


@pytest.mark.asyncio
async def test_frame_budget_includes_utf8_and_tools_below_count_limit():
    transport = Transport()
    rows = [{"role": "user", "content": "字" * 1000} for _ in range(20)]
    rows.append({"role": "user", "content": "last"})
    tools = [{"type": "function", "function": {"name": "find", "description": "x" * 7000}}]
    _ = [d async for d in provider(transport).chat(rows, tools=tools)]
    sent, = transport.requests
    assert len(sent) < len(rows) and sent == rows[-len(sent):]
    assert len(json.dumps({"messages": sent, "tools": tools}, ensure_ascii=False).encode()) < MAX_TOOL_CALL_PLAINTEXT


@pytest.mark.asyncio
@pytest.mark.parametrize("window", [0, 500])
async def test_count_limit_protects_reused_input_and_catalog_even_when_windows_overlap(window):
    transport = Transport()
    model = provider(transport)
    reminder = catalog_message([], "a" * 64)
    history = [Message("question", "s", "user", "retry", turn_id="original"),
               Message("reminder", "s", "user", reminder)]
    history.extend(Message(str(i), "s", "user", str(i)) for i in range(212))

    async def emit(*args, **kwargs):
        pass

    engine = LoopEngine(model.router, model, lambda: build_snapshot(model.registry), emit,
                        config=LoopConfig(injection="layered"), history=lambda _: history,
                        compaction=CompactionConfig(protect_first_n=window, protect_last_n=window))
    await engine.run_turn(Turn("retry", "s", user_message_id="question"), ())
    sent, = transport.requests
    texts = [m["content"] for m in sent if m["role"] == "user"]
    assert len(sent) == 200 and sent[0]["role"] == "system"
    assert texts[:2] == ["retry", reminder] and texts[-1] == "211"
    assert len(history) == 214


@pytest.mark.asyncio
async def test_reopen_overlimit_sqlite_session_preserves_history(tmp_path):
    config = make_config(**{"core.data_dir": str(tmp_path), "llm.provider": "module",
                            "llm.fallback_to_builtin": False, "compaction.enabled": False})
    transport = Transport()

    def reopen():
        app = SimpleNamespace(config=config, registry=registry_of(chat_manifest()), module_caller=transport)
        install(app)
        return app.session

    log = reopen()
    sid = log.create_session().id
    original = [Message(new_id(), sid, "assistant" if i % 2 else "user", str(i)) for i in range(206)]
    log.store.append(sid, original, [])
    await log.close()
    for i in range(2):
        log = reopen()
        try:
            text = f"continue {i}"
            turn, _ = await log.submit(sid, [{"type": "text", "text": text}], text)
            await log.wait_idle(sid)
            assert log.store.find_turn(sid, turn.id).state is TurnState.COMPLETED
            assert len(transport.requests[i]) == 200
            assert transport.requests[i][-1]["content"] == text
            saved = log.store.load(sid).messages
            assert list(saved[:len(original)]) == original
            assert len(saved) == len(original) + 2 * (i + 1)
        finally:
            await log.close()


@pytest.mark.asyncio
async def test_layered_catalog_rotation_recovers_after_reopen_and_retirement(tmp_path):
    from vade.loop.catalog import is_catalog_message
    from vade.skill.port import LayeredCatalogPort

    # Each topic makes a different subset of the 18 skills fit in L0.
    entries = [SimpleNamespace(name=f"skill-{i:02d}", description="d" * 184) for i in range(18)]
    loader = SimpleNamespace(catalog=lambda: entries, catalog_matches=lambda query: [
        s.name for s in (entries[:9] if query == "alpha" else entries[9:])
    ])
    port = LayeredCatalogPort(loader)
    a, b = port.view("alpha"), port.view("beta")
    assert a.digest != b.digest
    transport = Transport()

    def reopen():
        config = make_config(**{"core.data_dir": str(tmp_path), "prompt.injection": "layered",
                                "llm.provider": "module", "llm.fallback_to_builtin": False})
        app = SimpleNamespace(config=config, skill_loader=loader,
                              registry=registry_of(chat_manifest()), module_caller=transport)
        install(app)
        return app.session

    log = reopen()
    sid = log.create_session().id
    snapshots = [Message(new_id(), sid, "user", info.text) for info in [a, b] * 15]
    assert sum(len(m.content.encode()) for m in snapshots) > MAX_TOOL_CALL_PLAINTEXT
    log.store.append(sid, snapshots, [])
    await log.close()
    log = reopen()
    try:
        for i, topic in enumerate(("beta", "alpha", "beta", "retire", "still empty")):
            if topic == "retire":
                entries.clear()
            turn, _ = await log.submit(sid, [{"type": "text", "text": topic}], str(i))
            await log.wait_idle(sid)
            assert log.store.find_turn(sid, turn.id).state is TurnState.COMPLETED
            assert len(transport.requests) == i + 1
            sent = transport.requests[-1]
            catalogs = [m["content"] for m in sent if is_catalog_message(m.get("content"))]
            assert catalogs[-1] == port.view(topic).text
            assert len(catalogs) < len(snapshots)
            assert any(m["content"] == topic for m in sent)
        assert list(log.store.load(sid).messages[:len(snapshots)]) == snapshots
        changes = [e for e in log.store.read_since(sid, 0) if e.type == "turn.skill_catalog"]
        assert [e.payload["empty"] for e in changes] == [False, False, True]
    finally:
        await log.close()
