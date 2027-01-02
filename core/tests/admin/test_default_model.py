"""FR-8.46: an authenticated admin updates the default used by real session RPCs."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from vade.llm.catalog import ModelResolver
from vade.session.manager import SessionLog
from vade.session.replay import ReplayBuffer
from vade.session.rpc import SessionRPC
from vade.session.sqlite_store import SQLiteStore

from ..model.helpers import FakeConnection, chat_manifest, registry_of
from .conftest import ORIGIN, bearer, client_for, login_browser
from .test_config_plane import loaded, overrides_at, token_for, wire

PATH = "/admin/api/config"
KEY = "llm.default_model"
A = "builtin/local-a"
B = "com.example.model/local-b"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.delenv("VADE_LLM__DEFAULT_MODEL", raising=False)
    ctx, admin = wire(tmp_path, toml=(
        '[llm]\nprovider = "module"\nbase_url = "http://127.0.0.1:9/v1"\n'
        'model = "local-a"\nfallback_to_builtin = true\n'
    ))
    registry = registry_of(chat_manifest(models=[{"name": "local-b"}], priority=7))
    resolver = ModelResolver(ctx.app_config, registry)
    ctx._app = SimpleNamespace(models=resolver)
    try:
        yield ctx, admin, resolver
    finally:
        ctx.audit.close()


async def item(client, headers):
    response = await client.get(PATH, headers=headers)
    assert response.status_code == 200, response.text
    return next(row for row in response.json()["items"] if row["key"] == KEY)


async def save(client, headers, tag, value):
    if tag is not None:
        headers = {**headers, "If-Match": tag}
    return await client.put(PATH, json={"key": KEY, "value": value}, headers=headers)


def test_global_default_roundtrip_hot_and_session_override_survives(setup, tmp_path):
    ctx, admin, resolver = setup
    log = SessionLog(SQLiteStore(tmp_path / "sessions.db"), replay=ReplayBuffer(maxlen=100))
    log.set_model_resolver(resolver)
    rpc, conn = SessionRPC(log), FakeConnection()

    async def scenario():
        async with client_for(admin) as client:
            headers = bearer(await token_for(client, ctx))
            before = await item(client, headers)
            assert before["value"] == before["default"] == ""
            assert set(before["values"]) == {"", A, B}
            assert before["mode"] == "hot" and before["writable"] is True
            session_id = log.create_session().id
            await rpc.dispatch(conn, "session/model.set", {"session_id": session_id, "model_id": B})
            initial = await rpc.dispatch(conn, "model/list", {})
            assert initial["default"]["source"] == "priority"
            assert initial["default"]["model_id"] == B
            response = await save(client, headers, before["etag"], A)
            assert response.status_code == 200, response.text
            assert response.json()["applied"] is True and response.json()["needs_restart"] is False
            assert loaded(tmp_path).get(KEY) == A
            current = await item(client, headers)
            assert current["value"] == A and current["source"] == "overrides"
            assert current["etag"] != before["etag"]
            refreshed = await rpc.dispatch(conn, "model/list", {"if_revision": initial["revision"]})
            assert refreshed["not_modified"] is False
            assert refreshed["default"] == {"model_id": A, "source": "global", "resolved": True}
            choice = await rpc.dispatch(conn, "session/model.get", {"session_id": session_id})
            assert (choice["model_id"], choice["source"], choice["global_default"]) == (B, "session", A)
            new_id = log.create_session().id
            fresh = await rpc.dispatch(conn, "session/model.get", {"session_id": new_id})
            assert (fresh["model_id"], fresh["source"]) == (A, "global")
            stale = await save(client, headers, before["etag"], B)
            assert stale.status_code == 409 and stale.json()["code"] == "TOOL_CONFLICT"
            assert loaded(tmp_path).get(KEY) == A
            reset = await save(client, headers, current["etag"], "")
            assert reset.status_code == 200 and reset.json()["applied"] is True
            assert loaded(tmp_path).get(KEY) == ""
            fallback = await rpc.dispatch(conn, "session/model.get", {"session_id": new_id})
            assert (fallback["model_id"], fallback["source"]) == (B, "priority")

    asyncio.run(scenario())


def test_reject_no_validator_unavailable_or_invalid_ids_and_do_not_persist(setup, tmp_path):
    ctx, admin, resolver = setup

    async def scenario():
        async with client_for(admin) as client:
            headers = bearer(await token_for(client, ctx))
            before = await item(client, headers)
            for bad in (None, True, 3, [], {}, " ", "no-such/model"):
                result = await save(client, headers, before["etag"], bad)
                assert result.status_code == 400 and result.json()["code"] == "INVALID_ARGUMENT"
            for bad_tag in (None, "*", '"stale"'):
                assert (await save(client, headers, bad_tag, A)).status_code == 409
            resolver.registry.mark_disconnected("com.example.model", "m-01")
            result = await save(client, headers, before["etag"], B)
            assert result.status_code == 400
            assert B not in (await item(client, headers))["values"]
            assert resolver.config.get(KEY) == "" and not overrides_at(tmp_path).exists()

    asyncio.run(scenario())


def test_readonly_env_or_missing_resolver_cannot_write(setup, tmp_path, monkeypatch):
    ctx, admin, resolver = setup

    async def scenario():
        async with client_for(admin, ip="192.0.2.5") as browser:
            assert (await login_browser(browser, ctx)).status_code == 200
            headers = {"Origin": ORIGIN}
            row = await item(browser, headers)
            assert row["writable"] is False
            result = await save(browser, headers, row["etag"], A)
            assert result.status_code == 403 and result.json()["code"] == "READ_ONLY_SESSION"
        async with client_for(admin) as client:
            headers = bearer(await token_for(client, ctx))
            monkeypatch.setenv("VADE_LLM__DEFAULT_MODEL", A)
            row = await item(client, headers)
            assert row["source"] == "env" and not row["writable"]
            assert (await save(client, headers, row["etag"], B)).status_code == 403
            monkeypatch.delenv("VADE_LLM__DEFAULT_MODEL")
            ctx._app.models = None
            row = await item(client, headers)
            assert not row["writable"] and row["values"] == [""]
            assert (await save(client, headers, row["etag"], "")).status_code == 403
            assert resolver.config.get(KEY) == "" and not overrides_at(tmp_path).exists()

    asyncio.run(scenario())


@pytest.mark.parametrize(("cli", "source", "effective"), [
    ({}, "env", A),
    ({KEY: B}, "cli", B),
    ({KEY: ""}, "cli", ""),
])
def test_load_time_operator_overrides_are_not_writable(setup, tmp_path, cli, source, effective):
    from vade.config import load_config

    ctx, admin, resolver = setup
    ctx.app_config = resolver.config = load_config(
        toml_path=tmp_path / "core.toml", overrides_path=overrides_at(tmp_path),
        environ={"VADE_LLM__DEFAULT_MODEL": A}, cli=cli,
    )

    async def scenario():
        async with client_for(admin) as client:
            headers = bearer(await token_for(client, ctx))
            row = await item(client, headers)
            assert (row["source"], row["value"], row["writable"]) == (source, effective, False)
            result = await save(client, headers, row["etag"], B if effective != B else A)
            assert result.status_code == 403 and result.json()["code"] == "PERMISSION_DENIED"
            assert ctx.app_config.get(KEY) == effective and not overrides_at(tmp_path).exists()

    asyncio.run(scenario())


def test_only_one_concurrent_edit_of_same_version_succeeds(setup, tmp_path):
    ctx, admin, resolver = setup

    async def scenario():
        async with client_for(admin) as client:
            headers = bearer(await token_for(client, ctx))
            tag = (await item(client, headers))["etag"]
            unrelated = await client.put(
                PATH, json={"key": "evolve.nudge_interval", "value": 12}, headers=headers,
            )
            assert unrelated.status_code == 200
            assert (await item(client, headers))["etag"] == tag
            results = await asyncio.gather(
                save(client, headers, tag, A), save(client, headers, tag, B),
            )
            assert sorted(response.status_code for response in results) == [200, 409]
            winner = A if results[0].status_code == 200 else B
            assert (await item(client, headers))["value"] == winner
            assert resolver.resolve(None).model_id == winner
            assert loaded(tmp_path).get(KEY) == winner
            assert loaded(tmp_path).get("evolve.nudge_interval") == 12

    asyncio.run(scenario())
