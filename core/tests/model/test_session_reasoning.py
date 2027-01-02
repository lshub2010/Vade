"""Functional coverage for the preview reasoning strip; no live provider or credentials."""
import asyncio
import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest

from vade.llm.catalog import ModelResolver
from vade.llm.openai_compat import OpenAICompatProvider
from vade.llm.reasoning import options
from vade.loop.engine import LoopEngine
from vade.loop.tools import ToolEntry, ToolSnapshot
from vade.session.manager import SessionLog
from vade.session.replay import ReplayBuffer
from vade.session.rpc import SessionRPC
from vade.session.sqlite_store import SQLiteStore

from .helpers import FakeConnection, make_config

A, B = "builtin/example", "builtin/discovered"
DECL = {A: ["low", "high"], B: ["minimal", "low"]}


def cfg(mode="openai_compatible", decl=DECL):
    return make_config(**{"llm.provider": mode, "llm.base_url": "https://example.invalid/v1",
                           "llm.model": "example", "llm.default_model": "",
                           "llm.reasoning_efforts_by_model": decl})


@pytest.mark.parametrize("mode,decl,key,expected", [
    ("openai_compatible", DECL, A, ("low", "high")),
    ("mock", DECL, A, ()), ("module", DECL, A, ()),
    ("openai", {}, A, ()), ("builtin", {A: ["ultra"]}, A, ()),
    ("builtin", {A: [True]}, A, ()), ("builtin", DECL, "other/example", ()),
    ("builtin", DECL, "builtin/example-next", ()), ("builtin", {A: "low"}, A, ()),
])
def test_operator_declaration_is_exact_and_bounded(mode, decl, key, expected):
    assert options(cfg(mode, decl), key) == expected


def build(path):
    log = SessionLog(SQLiteStore(path), replay=ReplayBuffer(maxlen=200))
    resolver = ModelResolver(cfg())
    # Seed an already-discovered ID; capabilities are still from config, not its name.
    resolver._discovered = resolver._entries_for(["discovered"])
    resolver._discovery_generation = resolver._discovered_revision = 1
    log.set_model_resolver(resolver)
    return log, SessionRPC(log)


def browser():
    conn = FakeConnection()
    conn.auth_mode = "browser_session"
    conn.browser_session = conn.csrf_required = True
    conn.browser_ui_live = lambda: not getattr(conn, "read_only", False)
    conn.csrf_hash = hashlib.sha256(b"fixture-csrf").hexdigest()
    conn.accepts_csrf = lambda value: value == "fixture-csrf"
    return conn


@pytest.mark.asyncio
async def test_selection_scoped_confirmed_persistent_and_cleared(tmp_path):
    path = tmp_path / "sessions.db"
    log, rpc = build(path)
    a, b = log.create_session().id, log.create_session().id
    c = browser()
    async def call(name, **args):
        return await rpc.dispatch(c, "session/reasoning." + name, {"session_id": a, **args})
    async def put(**args):
        return await call("set", **{"effort": "high", "model_id": A, "csrf": "fixture-csrf", **args})

    for sid in (a, b):
        assert (await rpc.dispatch(c, "ui/attach", {"session_id": sid}))["session_id"] == sid
    initial = {"session_id": a, "model_id": A, "options": ["low", "high"],
               "effort": None, "effective_at": "next_turn"}
    assert await call("get") == initial
    assert await put() == {**initial, "effort": "high"}
    assert (await call("get", session_id=b))["effort"] is None
    assert build(path)[0].reasoning_state(a) == {**initial, "effort": "high"}
    assert (await put(csrf=None)).code == "ORIGIN_MISMATCH"
    assert (await put(effort="ultra")).code == "INVALID_ARGUMENT"
    c.read_only = True
    assert (await put()).code == "READ_ONLY_SESSION"
    c.read_only = False
    assert await put(effort=None) == initial
    await put()
    log.set_session_model(a, B)
    assert (await put()).code == "UNAVAILABLE"
    assert await call("get") == {**initial, "model_id": B, "options": ["minimal", "low"]}
    log.set_session_model(a, A)
    assert await call("get") == initial
    await rpc.dispatch(c, "ui/detach", {"session_id": a})
    assert (await put()).code == "PERMISSION_DENIED"


@pytest.mark.asyncio
async def test_real_queue_and_http_body_capture_turn_snapshot(tmp_path):
    log, rpc = build(tmp_path/"sessions.db")
    c = FakeConnection()
    c.native_ui_live = lambda: True
    sid = (await rpc.dispatch(c, "ui/attach", {"session_id": None}))["session_id"]
    seen, entered, resume = [], asyncio.Event(), asyncio.Event()
    async def fake(request):
        # Real OpenAICompatProvider serialized this JSON to its normal POST endpoint.
        assert request.url.path == "/v1/chat/completions"
        seen.append(json.loads(request.content))
        if len(seen) == 1:
            entered.set()
            await asyncio.wait_for(resume.wait(), 5)
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
    provider = OpenAICompatProvider(base_url="https://example.invalid/v1",model="example",
                                    transport=httpx.MockTransport(fake))
    stub_tool = ToolEntry("sample", "local/sample", "local", "unused", {"type":"object"},
                          "low", 1000, True)
    engine = LoopEngine(SimpleNamespace(), provider, lambda: ToolSnapshot((stub_tool,)), log.emit)
    log.set_executor(engine.run_turn)
    async def effort(value):
        reply = await rpc.dispatch(c, "session/reasoning.set",
                                   {"session_id":sid,"model_id":A,"effort":value})
        assert reply["effort"] == value
    async def submit(msg):
        await log.submit(sid, [{"type":"text","text":msg}], msg)
    try:
        await effort("high")
        await submit("a")
        await asyncio.wait_for(entered.wait(), 5)
        await submit("b")                 # queued behind blocked A
        await effort("low")               # applies to B when dequeued
        resume.set()
        await asyncio.wait_for(log.wait_idle(sid), 5)
        await effort(None)
        await submit("c")
        await asyncio.wait_for(log.wait_idle(sid), 5)
        assert [b.get("reasoning_effort","absent") for b in seen] == ["high","low","absent"]
        assert [b["model"] for b in seen] == ["example"] * 3
        assert [t.state.value for t in log.store.load(sid).turns] == ["completed"] * 3
    finally:
        resume.set()

def test_actual_toml_declaration(tmp_path):
    from vade.config import load_config
    p = tmp_path / "core.toml"
    p.write_text('[llm]\nprovider="openai_compatible"\nbase_url="https://example.invalid/v1"\nmodel="example"\n'
                 '[llm.reasoning_efforts_by_model]\n"builtin/example"=["low","high"]\n')
    config = load_config(toml_path=p, overrides_path=tmp_path / "overrides.toml", environ={})
    assert options(config, A) == ("low", "high")
