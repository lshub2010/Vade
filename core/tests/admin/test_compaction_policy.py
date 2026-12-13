"""FR-9.66 §7.9 #9: device-authenticated config -> the next real context fit."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from vade.admin.app import create_admin_app
from vade.app import App, install_components
from vade.audit.reader import AuditReader
from vade.config import ConfigError, load_config
from vade.loop.context import CompactionConfig, ContextBuilder
from vade.session.models import Message

from .conftest import ORIGIN, PASSWORD, bearer, client_for, login_browser
from .test_config_plane import overrides_at, token_for, wire

PATH = "/admin/api/config"
THRESHOLD = "compaction.threshold"
TARGET = "compaction.target_ratio"
TAIL = "compaction.protect_last_n"


async def read(client, headers):
    response = await client.get(PATH, headers=headers)
    assert response.status_code == 200
    return {item["key"]: item for item in response.json()["items"]}


async def put(client, headers, key, value, tag):
    if tag is not None:
        headers = {**headers, "If-Match": tag}
    return await client.put(PATH, json={"key": key, "value": value}, headers=headers)


def history(n=20):
    # 20 copies * 24 tokens each: below the default threshold on a 1k window.
    return [Message(id=str(i), session_id="s", role="user", content="x" * 80) for i in range(n)]


@pytest.mark.asyncio
async def test_authenticated_edits_reach_actual_fitter_then_survive_restart(tmp_path):
    path = tmp_path / "core.toml"
    text = '[compaction]\nprotect_first_n = 3\nthreshold = 0.5\ntarget_ratio = 0.2\n'
    path.write_text(text)
    cli = {"core.data_dir": str(tmp_path), "llm.provider": "mock"}
    app = App(load_config(toml_path=path, environ={}, cli=cli))
    await app.startup()
    install_components(app, strict=False)
    ctx = app.admin
    ctx.setup.initialize(password=PASSWORD, loopback=True, ip="127.0.0.1")
    audit_path = ctx.audit.path
    try:
        async with client_for(create_admin_app(ctx)) as client:
            token = await token_for(client, ctx)
            headers = bearer(token)
            fitter = app.loop.context
            initial, blobs = fitter.config, fitter.blobs

            async def edit(key, value):
                row = (await read(client, headers))[key]
                assert row["mode"] == "hot" and row["writable"] is True
                response = await put(client, headers, key, value, row["etag"])
                assert response.status_code == 200, response.text
                assert response.json()["applied"] and not response.json()["needs_restart"]
                current = (await read(client, headers))[key]
                assert current["source"] == "overrides" and current["value"] == value

            messages = history()
            await edit(TAIL, 5)
            assert fitter.fit(messages, ctx_tokens=1000) == messages
            await edit(THRESHOLD, 0.4)
            assert fitter.fit(messages, ctx_tokens=1000) == messages[:3] + messages[-5:]
            await edit(TARGET, 0.3)
            assert fitter.fit(messages, ctx_tokens=1000) == messages[:3] + messages[-9:]
            await edit(THRESHOLD, 0.9)
            assert fitter.fit(messages, ctx_tokens=1000) == messages
            assert fitter is app.loop.context and fitter.blobs is blobs
            assert fitter.config.protect_first_n == initial.protect_first_n
            assert fitter.config.max_tool_result_tokens == initial.max_tool_result_tokens
            assert initial.threshold == 0.5 and initial.protect_last_n == 20
    finally:
        await app.shutdown()
    assert path.read_text() == text
    cfg = load_config(toml_path=path, overrides_path=overrides_at(tmp_path), environ={}, cli=cli)
    assert (cfg.get(THRESHOLD), cfg.get(TARGET), cfg.get(TAIL)) == (0.9, 0.3, 5)
    rows = AuditReader(audit_path).query(kind="config.changed")["items"]
    assert len(rows) == 4 and all(r["actor"] and r["extra"]["source"] == "overrides" for r in rows)
    assert any(r["extra"]["old"] == 0.5 and r["extra"]["new"] == 0.4 for r in rows)
    assert token not in json.dumps(rows)


@pytest.fixture
def policy(tmp_path):
    ctx, admin = wire(tmp_path)
    fitter = ContextBuilder()
    ctx._app = SimpleNamespace(config=ctx.app_config, loop=SimpleNamespace(context=fitter))
    try:
        yield ctx, admin, fitter
    finally:
        ctx.audit.close()


@pytest.mark.asyncio
async def test_invalid_values_do_not_change_state_file_or_audit(tmp_path, policy):
    ctx, admin, fitter = policy
    original = fitter.config
    async with client_for(admin) as client:
        headers = bearer(await token_for(client, ctx))
        rows = await read(client, headers)
        for key, value in [(THRESHOLD, 0.29), (THRESHOLD, 0.91), (TARGET, 0.09), (TARGET, 0.41),
                           (TAIL, 4), (TAIL, 51), (TAIL, 5.5), (TAIL, False), (TARGET, "0.3")]:
            rejected = await put(client, headers, key, value, rows[key]["etag"])
            assert rejected.status_code == 400
        for numeric in ("NaN", "Infinity", "-Infinity", "1e999"):
            invalid = await client.put(PATH, headers={**headers, "If-Match": rows[TARGET]["etag"],
                                                        "Content-Type": "application/json"},
                                       content='{"key":"compaction.target_ratio","value":' + numeric + '}')
            assert invalid.status_code == 400
        assert not overrides_at(tmp_path).exists() and fitter.config is original
        assert not AuditReader(ctx.audit.path).query(kind="config.changed")["items"]


@pytest.mark.asyncio
async def test_group_version_is_required_key_specific_and_blocks_aba(tmp_path, policy):
    ctx, admin, fitter = policy
    async with client_for(admin) as client:
        headers = bearer(await token_for(client, ctx))
        rows = await read(client, headers)
        tag = rows[THRESHOLD]["etag"]
        for bad in (None, "*", f"W/{tag}", rows[TAIL]["etag"], f"{tag},{tag}"):
            assert (await put(client, headers, THRESHOLD, 0.45, bad)).status_code == 409
        duplicate = await client.put(PATH, json={"key": THRESHOLD, "value": 0.45},
                                     headers=[*headers.items(), ("If-Match", tag), ("If-Match", tag)])
        assert duplicate.status_code == 409 and not overrides_at(tmp_path).exists()
        results = await asyncio.gather(*(
            put(client, headers, THRESHOLD, value, tag) for value in (0.35, 0.4)))
        assert sorted(r.status_code for r in results) == [200, 409]
        assert (await put(client, headers, TARGET, 0.1, rows[TARGET]["etag"])).status_code == 409
        fresh = await read(client, headers)
        for invalid in (fitter.config.threshold, 0.4):
            assert (await put(client, headers, TARGET, invalid, fresh[TARGET]["etag"])).status_code == 400
        assert (await put(client, headers, THRESHOLD, 0.5, fresh[THRESHOLD]["etag"])).status_code == 200
        prior = (await read(client, headers))[THRESHOLD]["etag"]
        for value in (0.6, 0.5):
            newest = (await read(client, headers))[THRESHOLD]["etag"]
            assert (await put(client, headers, THRESHOLD, value, newest)).status_code == 200
        assert (await put(client, headers, THRESHOLD, 0.7, prior)).status_code == 409
        assert fitter.config.threshold == 0.5


@pytest.mark.asyncio
async def test_readonly_browser_external_policy_and_disabled_compaction_cannot_write(tmp_path, policy):
    ctx, admin, fitter = policy
    async with client_for(admin, ip="192.0.2.5") as browser:
        assert (await login_browser(browser, ctx)).status_code == 200
        headers = {"Origin": ORIGIN}
        row = (await read(browser, headers))[THRESHOLD]
        assert not row["writable"]
        assert (await put(browser, headers, THRESHOLD, 0.7, row["etag"])).status_code == 403
    async with client_for(admin) as client:
        headers = bearer(await token_for(client, ctx))
        for cli, env in [({THRESHOLD: 0.5}, {}), ({}, {"VADE_COMPACTION__THRESHOLD": "0.5"}),
                         ({"compaction.enabled": False}, {})]:
            ctx._app.config = ctx.app_config = load_config(cli=cli, environ=env)
            row = (await read(client, headers))[THRESHOLD]
            assert not row["writable"]
            assert (await put(client, headers, THRESHOLD, 0.7, row["etag"])).status_code == 403
        assert fitter.config.threshold == 0.5 and not overrides_at(tmp_path).exists()


@pytest.mark.asyncio
async def test_missing_consumer_and_persistence_failure_do_not_claim_hot(tmp_path, policy, monkeypatch):
    ctx, admin, fitter = policy
    async with client_for(admin) as client:
        headers = bearer(await token_for(client, ctx))
        tag = (await read(client, headers))[TAIL]["etag"]
        with monkeypatch.context() as m:
            def fail():
                raise OSError("storage unavailable")
            m.setattr(ctx, "_save_overrides", fail)
            assert (await put(client, headers, TAIL, 6, tag)).status_code == 500
        assert not overrides_at(tmp_path).exists() and fitter.config.protect_last_n == 20
        ctx._app.loop = None
        response = await put(client, headers, TAIL, 6, tag)
        assert response.status_code == 200
        assert not response.json()["applied"] and response.json()["needs_restart"]
        assert fitter.config.protect_last_n == 20
        assert json.loads(overrides_at(tmp_path).read_text())["compaction"]["protect_last_n"] == 6


@pytest.mark.parametrize("threshold,target", [(0.3, 0.3), (0.3, 0.4), (float("nan"), 0.2),
                                               (0.8, float("inf")), (0.7, 0.0)])
def test_reload_refuses_nonfinite_or_inverted_ratios(threshold, target):
    with pytest.raises(ConfigError):
        load_config(cli={THRESHOLD: threshold, TARGET: target}, environ={})


def test_fit_uses_one_snapshot_even_if_the_counter_applies_a_new_policy():
    switched = False

    def counter(text):
        nonlocal switched
        if not switched:
            switched = True
            builder.apply_policy(threshold=0.4, target_ratio=0.15, protect_last_n=10)
        return len(text) // 4

    builder = ContextBuilder(CompactionConfig(threshold=0.4, target_ratio=0.15,
                                               protect_first_n=0, protect_last_n=5),
                             token_counter=counter)
    messages = history()
    assert builder.fit(messages, ctx_tokens=1000) == messages[-6:]
    assert builder.fit(messages, ctx_tokens=1000) == messages[-10:]


def test_boundary_preserves_or_drops_the_entire_tool_batch_and_keeps_semantic_guards():
    def msg(id_, role, **kw):
        return Message(id=id_, session_id="s", role=role, content="x" * 100, **kw)

    head = msg("calls", "assistant", tool_calls=({"id": "a"}, {"id": "b"}))
    batch = [head, msg("a", "tool", tool_call_id="a"), msg("b", "tool", tool_call_id="b")]
    first = [msg("sys", "system"), msg("active", "user", turn_id="live"), msg("catalog", "user")]
    fitter = ContextBuilder(CompactionConfig(protect_first_n=0, protect_last_n=5))
    for count, retain in [(4, True), (5, False)]:
        messages = first + batch + history(count)
        out = fitter.fit(messages, ctx_tokens=100, current_turn_id="live",
                         protect=lambda m: m.id == "catalog")
        assert out[:3] == first
        assert [m for m in out if m in batch] == (batch if retain else [])
