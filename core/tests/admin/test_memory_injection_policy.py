"""FR-9.66 #1: a local prompt ceiling, never a storage or module-policy write."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from vade.admin.app import create_admin_app
from vade.app import App, install_components
from vade.audit.reader import AuditReader
from vade.config import load_config
from vade.llm.base import Delta
from vade.llm.mock import MockLLMProvider
from vade.loop.context import ContextBuilder
from vade.loop.ports import MemoryItem
from vade.memory.adapter import MemoryAdapter, READ_TIMEOUT_MS

from .conftest import ORIGIN, PASSWORD, bearer, client_for, login_browser
from .test_compaction_policy import THRESHOLD, put, read
from .test_config_plane import overrides_at, token_for, wire

KEY = "memory.session_inject_char_limit"
ROWS = ("记" * 299, "🌿" * 300, "SYNTHETIC-MEMORY", "end")


class ReadOnlyRows:
    """Only the C-16 peer is synthetic. Hold the first response across an edit."""
    def __init__(self, sid):
        self.sid = sid
        self.waiting = asyncio.Event()
        self.resume = asyncio.Event()
        self.rows = ROWS
        self.calls = []
        self.prefix = len(self.rows)

    def adapter(self):
        node = SimpleNamespace(
            module_id="com.example.memory", instance_id="one", connection_id="mem",
            kind="module", auth_mode="module_key", role="evolve", enabled=True, health="online",
            manifest=SimpleNamespace(role="evolve", concurrency="exclusive", injects=("session_id",)),
        )
        return MemoryAdapter(SimpleNamespace(
            registry=SimpleNamespace(snapshot=lambda: [node]), module_caller=self,
        ))

    async def call(self, target, method, params, deadline_ms):
        self.calls.append((target.module_id, method, dict(params), deadline_ms))
        self.waiting.set()
        await self.resume.wait()
        assert method == "memory/read_session"
        rows = self.rows[:self.prefix] if params["session_id"] == self.sid else ()
        return {"items": [{"id": f"{i:026d}", "text": text} for i, text in enumerate(rows)]}


async def ask(app, sid, client_id):
    await app.session.submit(sid, [{"type": "text", "text": "hello"}], client_id)
    await app.session.wait_idle(sid)
    messages = app.llm.calls[-1]["messages"]
    return [m["content"] for m in messages if m["role"] == "system" and m["content"].startswith("记")]


@pytest.mark.asyncio
@pytest.mark.parametrize("injection", ["legacy", "layered"])
async def test_signed_next_turn_cap_real_prompt_restart_and_redacted_audit(tmp_path, injection):
    path = tmp_path / "core.toml"
    initial = "[memory]\nsession_inject_char_limit = 1200\n"
    path.write_text(initial)
    cli = {"core.data_dir": str(tmp_path), "llm.provider": "mock",
           "prompt.injection": injection, "compaction.enabled": False}

    async def boot():
        app = App(load_config(toml_path=path, overrides_path=overrides_at(tmp_path), environ={}, cli=cli))
        await app.startup()
        install_components(app, strict=False)
        app.llm = app.loop.llm = MockLLMProvider([[Delta(text="ok")]] * 6)
        return app

    app = await boot()
    ctx = app.admin
    ctx.setup.initialize(password=PASSWORD, loopback=True, ip="127.0.0.1")
    sid = app.session.create_session().id
    peer = ReadOnlyRows(sid)
    app.memory_port = peer.adapter()
    audit_path = ctx.audit.path
    full, short = "\n".join(ROWS), "\n".join(ROWS[:2])
    assert len(short) == 600 and len(short.encode()) > 600
    try:
        async with client_for(create_admin_app(ctx)) as client:
            token = await token_for(client, ctx)
            headers = bearer(token)

            async def edit(value):
                tag = (await read(client, headers))[KEY]["etag"]
                response = await put(client, headers, KEY, value, tag)
                assert response.status_code == 200
                assert response.json()["applied"] is True and not response.json()["needs_restart"]
                row = (await read(client, headers))[KEY]
                assert row["source"] == "overrides" and row["value"] == value
                assert row["etag"] != tag
                return row["etag"]

            row = (await read(client, headers))[KEY]
            assert (row["default"], row["value"], row["source"]) == (4200, 1200, "core.toml")
            assert row["mode"] == "hot" and row["writable"]
            old = app.loop.context.memory_budget
            inflight = asyncio.create_task(ask(app, sid, "c0"))
            try:
                await asyncio.wait_for(peer.waiting.wait(), 3)
                await edit(600)
            finally:
                peer.resume.set()
                first = await inflight
            assert first == [full] and old.char_limit == 1200
            assert await ask(app, sid, "c1") == [short]
            await edit(20_000)
            peer.prefix = 1  # Core cannot widen Memory's own stricter response.
            assert await ask(app, sid, "c2") == [ROWS[0]]
            peer.prefix = len(ROWS)
            assert await ask(app, sid, "c3") == [full]
            other = app.session.create_session().id
            assert await ask(app, other, "c4") == []
            saved_tag = await edit(600)
            assert peer.calls == [
                ("com.example.memory", "memory/read_session",
                 {"session_id": key, "limit": 50}, READ_TIMEOUT_MS)
                for key in [sid, sid, sid, sid, other]
            ]
    finally:
        await app.shutdown()
    assert peer.rows == ROWS and path.read_text() == initial
    assert json.loads(overrides_at(tmp_path).read_text()) == {"memory": {"session_inject_char_limit": 600}}
    events = AuditReader(audit_path).query(kind="config.changed")["items"]
    assert len(events) == 3
    assert all(e["actor"] and e["extra"]["key"] == KEY and e["extra"]["source"] == "overrides"
               and e["extra"]["applied"] for e in events)
    assert any(e["extra"]["old"] == 1200 and e["extra"]["new"] == 600 for e in events)
    audit_text = json.dumps(events, ensure_ascii=False)
    assert all(part not in audit_text for part in [token, *ROWS[:3]])

    rebooted = await boot()
    try:
        new_sid = rebooted.session.create_session().id
        fresh = ReadOnlyRows(new_sid)
        fresh.resume.set()
        rebooted.memory_port = fresh.adapter()
        assert await ask(rebooted, new_sid, "again") == [short]
        async with client_for(create_admin_app(rebooted.admin)) as client:
            headers = bearer(await token_for(client, rebooted.admin))
            assert (await put(client, headers, KEY, 900, saved_tag)).status_code == 409
    finally:
        await rebooted.shutdown()


@pytest.mark.asyncio
async def test_reject_unauthorized_out_of_range_and_stale_writes(tmp_path):
    ctx, admin = wire(tmp_path)
    builder = ContextBuilder()
    adapter = ReadOnlyRows("unused").adapter()
    ctx._app = SimpleNamespace(config=ctx.app_config, memory_port=adapter,
                               loop=SimpleNamespace(context=builder, memory=adapter))
    try:
        async with client_for(admin, ip="192.0.2.5") as browser:
            assert (await login_browser(browser, ctx)).status_code == 200
            headers = {"Origin": ORIGIN}
            row = (await read(browser, headers))[KEY]
            assert not row["writable"]
            assert (await put(browser, headers, KEY, 600, row["etag"])).status_code == 403
        async with client_for(admin) as client:
            headers = bearer(await token_for(client, ctx))
            original = ctx.app_config
            for cli, env in [({KEY: 4200}, {}), ({}, {"VADE_MEMORY__SESSION_INJECT_CHAR_LIMIT": "4200"})]:
                ctx._app.config = ctx.app_config = load_config(cli=cli, environ=env)
                row = (await read(client, headers))[KEY]
                assert not row["writable"]
                assert (await put(client, headers, KEY, 600, row["etag"])).status_code == 403
            ctx._app.config = ctx.app_config = original
            rows = await read(client, headers)
            tag = rows[KEY]["etag"]
            for invalid in [True, None, "600", 600.0, 0, 599, 20_001]:
                assert (await put(client, headers, KEY, invalid, tag)).status_code == 400
            for stale in [None, "*", f"W/{tag}", rows[THRESHOLD]["etag"]]:
                assert (await put(client, headers, KEY, 600, stale)).status_code == 409
            assert not overrides_at(tmp_path).exists() and builder.memory_budget.char_limit == 4200
            assert not AuditReader(ctx.audit.path).query(kind="config.changed")["items"]
            results = await asyncio.gather(*(put(client, headers, KEY, v, tag) for v in (600, 700)))
            assert sorted(r.status_code for r in results) == [200, 409]
            current = (await read(client, headers))[KEY]
            assert builder.memory_budget.char_limit == current["value"]
            for value in (900, current["value"]):
                fresh = (await read(client, headers))[KEY]
                assert (await put(client, headers, KEY, value, fresh["etag"])).status_code == 200
            assert (await put(client, headers, KEY, 800, current["etag"])).status_code == 409
    finally:
        ctx.audit.close()


@pytest.mark.asyncio
async def test_failed_save_and_absent_local_consumer(tmp_path, monkeypatch):
    ctx, admin = wire(tmp_path)
    try:
        async with client_for(admin) as client:
            headers = bearer(await token_for(client, ctx))
            tag = (await read(client, headers))[KEY]["etag"]
            with monkeypatch.context() as m:
                def fail():
                    raise OSError("unavailable")
                m.setattr(ctx, "_save_overrides", fail)
                assert (await put(client, headers, KEY, 900, tag)).status_code == 500
            assert not overrides_at(tmp_path).exists() and ctx.live_value(KEY) == 4200
            # A wrapper with no real adapter cannot claim it changed a consumer.
            builder = ContextBuilder()
            wrapper = ReadOnlyRows("unused").adapter()
            ctx._app = SimpleNamespace(config=ctx.app_config,
                                       loop=SimpleNamespace(context=builder, memory=wrapper))
            result = await put(client, headers, KEY, 900, tag)
            assert result.status_code == 200
            assert not result.json()["applied"] and result.json()["needs_restart"]
            assert builder.memory_budget.char_limit == 4200
    finally:
        ctx.audit.close()


def test_prefix_preserves_rows_newlines_and_existing_row_ceiling():
    builder = ContextBuilder()
    builder.apply_memory_limit(600)
    items = [MemoryItem(id=str(i), text=value) for i, value in enumerate(("a" * 599, "b", "c"))]
    assert builder.memory_budget.render(items) == "a" * 599
    assert builder.memory_budget.render([MemoryItem(id="large", text="中" * 601), items[-1]]) == ""
    assert builder.memory_budget.render([items[-1]] * 200).splitlines() == ["c"] * 50
    with pytest.raises(ValueError):
        builder.apply_memory_limit(False)
    assert builder.memory_budget.char_limit == 600


@pytest.mark.asyncio
async def test_legacy_zero_config_avoids_even_the_read(tmp_path):
    app = App(load_config(cli={"core.data_dir": str(tmp_path), KEY: 0}, environ={}))
    await app.startup()
    try:
        install_components(app, strict=False)
        app.llm = app.loop.llm = MockLLMProvider([[Delta(text="ok")]])
        sid = app.session.create_session().id
        peer = ReadOnlyRows(sid)
        peer.resume.set()
        app.memory_port = peer.adapter()
        assert await ask(app, sid, "c0") == []
        assert not peer.calls
    finally:
        await app.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("limit,n", [(300, 1), (600, 2), (601, 2)])
async def test_c18_startup_respects_a_stricter_local_budget_without_a_page_edit(tmp_path, limit, n):
    # 601 leaves one character, insufficient for the next complete item.
    app = App(load_config(cli={"core.data_dir": str(tmp_path), KEY: limit}, environ={}))
    await app.startup()
    try:
        install_components(app, strict=False)
        app.llm = app.loop.llm = MockLLMProvider([[Delta(text="ok")]])
        sid = app.session.create_session().id
        peer = ReadOnlyRows(sid)
        peer.resume.set()
        app.memory_port = peer.adapter()
        assert await ask(app, sid, "starting") == ["\n".join(ROWS[:n])]
        assert not overrides_at(tmp_path).exists()
    finally:
        await app.shutdown()
