"""The real registration chain C-14 stands on.

The C3d review found the channel was wired but could never be switched on:
`manifest.schema.json` had no `subscriptions`, and the `Manifest` dataclass
dropped the field even when the schema's `additionalProperties: true` let it
through. `EventBus.identify()` reads `record.manifest.subscriptions`, so every
module that registered through `module/register` was rejected `not in manifest`
and acceptance criteria #1-#5 could only be demonstrated against the unit-test
fake manifest.

These tests go through `App.startup()` + `install_components()` +
`make_rpc_handler()` -- the same calls `__main__._serve` makes -- with the real
schema, the real `Registry`, the real SQLite store and a real connection table.
Nothing here is stubbed at the manifest, registry or dispatch layer.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
import pytest_asyncio

from vade.app import App, install_components, make_rpc_handler
from vade.config import load_config
from vade.errors import VadeError
from vade.identity.whitelist import fp8_hex
from vade.registry.manifest import ManifestError, validate_manifest
from vade.session.models import Session, now_ms
from tests.events.helpers import FakeConnection, add_turn

MODULE = "com.example.evolve"
OTHER = "com.example.other"
#: Real static keys, paired into the real whitelist below. `App.register_module`
#: now decides membership from the pairing table (P1-3: one key may be paired
#: to several instances), so a fake that merely asserts a `device_id` is not
#: enough — the key itself has to be paired, exactly as a handshake requires.
KEY = bytes(range(32))
OTHER_KEY = bytes(range(32, 64))
FP = fp8_hex(KEY)
OTHER_FP = fp8_hex(OTHER_KEY)


def manifest_dict(**overrides: Any) -> dict[str, Any]:
    """A valid `module/register` payload for an evolve module."""
    raw: dict[str, Any] = {
        "module_id": MODULE,
        "instance_id": "evo-1",
        "version": "1.0.0",
        "protocol": "vade/v1",
        "role": "evolve",
        "concurrency": "exclusive",
        "capabilities": {"tools": []},
        "limits": {"max_concurrency": 1, "max_payload": 65519},
        "subscriptions": ["session.turn", "session.closed"],
    }
    raw.update(overrides)
    return raw


@pytest_asyncio.fixture
async def app(tmp_path):
    config = load_config(cli={
        "core.data_dir": str(tmp_path),
        "evolve.enabled": True,
        "evolve.allow_transcript": True,
        "evolve.allowlist": [f"{MODULE}:{FP}"],
        "evolve.redact": ["user_text"],
    })
    instance = App(config)
    await instance.startup()
    assert instance.whitelist is not None
    instance.whitelist.add(MODULE, "evo-1", FP, public_key=KEY)
    instance.whitelist.add(OTHER, "other-1", OTHER_FP, public_key=OTHER_KEY)
    install_components(instance, strict=False)
    yield instance
    await instance.shutdown()


def _connection(app: App, connection_id: str = "c-evo", *,
                module_id: str = MODULE, instance_id: str = "evo-1",
                fingerprint: str | None = None) -> FakeConnection:
    connection = FakeConnection(
        connection_id,
        module_id=module_id,
        instance_id=instance_id,
        fingerprint=fingerprint or (FP if module_id == MODULE else OTHER_FP),
    )
    # `App._connections()` prefers a transport dict; a dict here is the same
    # shape `_serve` publishes, minus the socket.
    app.transport = {"connections": {connection_id: connection}}
    return connection


async def _register(app: App, connection: FakeConnection, payload: dict[str, Any]) -> Any:
    handler = make_rpc_handler(app)
    result = await handler(connection, {"method": "module/register", "params": payload})
    assert not isinstance(result, Exception), result
    return result


@pytest.mark.asyncio
async def test_registered_subscriptions_survive_validation(app: App) -> None:
    """RFC-0001: the field is on the dataclass, not just in the raw dict."""
    manifest = validate_manifest(manifest_dict())
    assert manifest.subscriptions == ("session.turn", "session.closed")
    # Unchanged behaviour for a manifest that predates the field.
    legacy = manifest_dict()
    del legacy["subscriptions"]
    assert validate_manifest(legacy).subscriptions == ()


@pytest.mark.asyncio
async def test_real_registration_chain_delivers_a_turn(app: App) -> None:
    """register -> subscribe -> pump -> `events/deliver` on the socket."""
    connection = _connection(app)
    registration = await _register(app, connection, manifest_dict())
    assert registration["accepted"] is True
    assert registration["session_id"] == f"{MODULE}#evo-1"

    handler = make_rpc_handler(app)
    subscription = await handler(connection, {
        "method": "events/subscribe", "params": {"topics": ["session.turn", "session.closed"]},
    })
    assert subscription == {"accepted": ["session.turn", "session.closed"], "rejected": [], "replayed": 0}

    store = app.session_store
    store.create_session(Session(id="s1", created_at=now_ms()))
    add_turn(store, session_id="s1", user="how do I roll back?",
             assistant="use the rollback command")

    assert app.event_bus.pump() == 1
    await app.event_bus.drain()

    frames = connection.delivered()
    assert [f["topic"] for f in frames] == ["session.turn"]
    payload = frames[0]["payload"]
    assert payload["session_id"] == "s1"
    assert payload["assistant_text"] == "use the rollback command"
    assert payload["state"] == "completed"
    # Redaction is core-side and applies on the real chain: the fixture sets
    # `[evolve] redact = ["user_text"]`, so the user's words are replaced by
    # sha256(value)[:16] while the assistant text stays readable.
    assert payload["user_text"] == "df9c877bcb9df251"
    assert payload["redacted"] is True


@pytest.mark.asyncio
async def test_manifest_without_subscriptions_is_still_rejected(app: App) -> None:
    """Fail-closed: the gate is driven by the manifest, not by the request."""
    connection = _connection(app, "c-other", module_id=OTHER, instance_id="other-1")
    await _register(app, connection, manifest_dict(
        module_id=OTHER, instance_id="other-1", subscriptions=[],
    ))
    handler = make_rpc_handler(app)
    result = await handler(connection, {
        "method": "events/subscribe", "params": {"topics": ["session.turn"]},
    })
    assert result == {
        "accepted": [],
        "rejected": [{"topic": "session.turn", "reason": "not in manifest"}],
        "replayed": 0,
    }


@pytest.mark.asyncio
async def test_capabilities_update_can_add_a_subscription(app: App) -> None:
    """A second real registration entry point must carry the field too."""
    connection = _connection(app)
    await _register(app, connection, manifest_dict(subscriptions=[]))
    handler = make_rpc_handler(app)

    rejected = await handler(connection, {"method": "events/subscribe",
                                          "params": {"topics": ["session.closed"]}})
    assert rejected["rejected"] == [{"topic": "session.closed", "reason": "not in manifest"}]

    updated = await handler(connection, {
        "method": "module/capabilities.update",
        "params": manifest_dict(subscriptions=["session.closed"]),
    })
    assert updated["accepted"] is True

    accepted = await handler(connection, {"method": "events/subscribe",
                                          "params": {"topics": ["session.closed"]}})
    assert accepted["accepted"] == ["session.closed"]


@pytest.mark.asyncio
async def test_registration_refuses_a_connection_paired_as_another_node(app: App) -> None:
    """Review D1: key, pairing record and manifest must name the same node.

    `device_id` comes from the verified key, never from the manifest; without
    the comparison a paired module A could register as B and inherit B's tools.
    """
    connection = _connection(app)  # paired as `com.example.evolve#evo-1`
    handler = make_rpc_handler(app)
    with pytest.raises(VadeError) as excinfo:
        await handler(connection, {
            "method": "module/register",
            "params": manifest_dict(module_id=OTHER, instance_id="other-1"),
        })
    assert excinfo.value.code == "PERMISSION_DENIED"
    assert excinfo.value.fatal is True
    assert app.registry is not None
    assert app.registry.get(OTHER, "other-1") is None


@pytest.mark.asyncio
async def test_registration_fails_closed_without_a_paired_identity(app: App) -> None:
    """No pairing ⇒ no registration, even with a perfectly valid manifest."""
    # A key nobody paired: the connection may still look like it has a
    # `device_id`, which is exactly why the pairing table — not that hint —
    # decides. `fp8_hex(bytes(range(64, 96)))` appears in no whitelist entry.
    connection = _connection(app, "c-anon", fingerprint=fp8_hex(bytes(range(64, 96))))
    handler = make_rpc_handler(app)
    with pytest.raises(VadeError) as excinfo:
        await handler(connection, {"method": "module/register", "params": manifest_dict()})
    assert excinfo.value.code == "PERMISSION_DENIED"
    assert excinfo.value.fatal is True


def test_subscriptions_shape_is_enforced_by_the_schema() -> None:
    with pytest.raises(ManifestError) as excinfo:
        validate_manifest(manifest_dict(subscriptions="session.turn"))
    assert excinfo.value.code == "MANIFEST_INVALID"
    assert "subscriptions" in str(excinfo.value)


@pytest.mark.asyncio
async def test_evolve_consent_stops_queued_delivery_replay_and_proposals(app: App, caplog):
    """AC-26: shut down the whole network intake without deleting prior state."""
    import logging
    from tests.test_skill.helpers import skill_text

    conn = _connection(app)
    await _register(app, conn, manifest_dict())
    handler, bus, store = make_rpc_handler(app), app.event_bus, app.session_store
    subscribe = {"method": "events/subscribe", "params": {
        "topics": ["session.turn", "session.closed"], "since_seq": {"s": 0},
    }}

    def propose(name):
        return handler(conn, {"method": "skill/proposal", "params": {
            "name": name, "action": "create", "content": skill_text(name),
        }})

    assert (await propose("no-grant")).code == "PERMISSION_DENIED"
    assert (await handler(conn, subscribe))["accepted"] == ["session.turn", "session.closed"]
    assert (await propose("before-off"))["status"] == "pending"
    root = app.skill_proposals.pending_root
    assert (root / "before-off" / "SKILL.md").is_file()
    store.create_session(Session(id="s", created_at=now_ms()))
    add_turn(store, session_id="s", assistant="queued-private")
    assert bus.pump("s") == 1
    with caplog.at_level(logging.INFO):
        bus.set_evolve_enabled(False)
    assert "evolve disabled" in caplog.text
    await bus.drain()
    assert not conn.delivered()
    assert (await propose("after-off")).code == "PERMISSION_DENIED"
    assert (root / "before-off" / "SKILL.md").is_file()
    assert not (root / "after-off").exists()
    rejected = await handler(conn, subscribe)
    assert rejected == {"accepted": [], "replayed": 0, "rejected": [
        {"topic": topic, "reason": "disabled by config"}
        for topic in ("session.turn", "session.closed")
    ]}
    add_turn(store, session_id="s", assistant="disabled-private")
    store.create_session(Session(id="off", created_at=now_ms()))
    add_turn(store, session_id="off", assistant="closed-private")
    assert bus.pump() == bus.emit_closed("off") == 0
    assert not bus.stats()["journal"]
    assert not conn.delivered()
    bus.set_evolve_enabled(True)
    assert (await propose("stale-grant")).code == "PERMISSION_DENIED"
    assert (await handler(conn, subscribe))["replayed"] == 0
    add_turn(store, session_id="s", assistant="visible")
    assert bus.emit_closed("s") == 1
    await bus.drain()
    frames = conn.delivered()
    assert [f["topic"] for f in frames] == ["session.turn", "session.closed"]
    assert "private" not in str(frames) and "visible" in str(frames)
    assert frames[-1]["payload"]["turns_total"] == 1
    assert "visible" not in str(bus.audit_records())
    records = [row for row in bus.audit_records() if row["event"] == "events.deliver"]
    assert len(records) == 2 and all(row["module_id"] == MODULE and row["bytes"] > 0
                                     for row in records)
    # A previously authorised socket must lose both grants when disabled at
    # the registry, even before the socket's asynchronous close takes effect.
    conn.request_close = lambda *_args: None
    app.registry.set_enabled(MODULE, "evo-1", False)
    assert (await propose("stale-node")).code == "PERMISSION_DENIED"
    assert not (root / "stale-node").exists()


@pytest.mark.asyncio
async def test_default_off_prevents_subscribe_even_with_allowlist(tmp_path):
    from vade import events
    from tests.events.helpers import FakeManifest, FakeRecord, FakeRegistry
    from types import SimpleNamespace

    cfg = load_config(cli={"core.data_dir": str(tmp_path),
                           "evolve.allow_transcript": True, "evolve.allowlist": [f"{MODULE}:{FP}"]})
    conn = FakeConnection("c", module_id=MODULE, fingerprint=FP)
    registry = FakeRegistry([FakeRecord(MODULE, "evo-1", "c",
                                        manifest=FakeManifest(("session.turn",)))])
    obj = SimpleNamespace(config=cfg, registry=registry, _connections=lambda: {"c": conn})
    events.install(obj)
    assert not obj.event_bus.evolve_enabled
    result = await obj.event_bus.on_subscribe(conn, {"topics": ["session.turn"]})
    assert result["accepted"] == []
    assert result["rejected"] == [{"topic": "session.turn", "reason": "disabled by config"}]
    assert not obj.event_bus.may_propose(conn)
    obj.event_bus.close()


async def _watch_live_turns(app):
    conn = _connection(app)
    await _register(app, conn, manifest_dict())
    result = await make_rpc_handler(app)(conn, {
        "method": "events/subscribe", "params": {"topics": ["session.turn", "session.closed"]},
    })
    assert result["accepted"] == ["session.turn", "session.closed"]
    return conn


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["close_session", "delete_session", "shutdown"])
async def test_first_turn_and_closing_beat_automatic_redacted_and_in_order(app, ending):
    """No explicit pump/drain and no second prompt. Use the running C3 writer."""
    from vade.loop.engine import TurnOutcome
    from tests.session.helpers import wait_until

    conn = await _watch_live_turns(app)
    sid = app.session.create_session().id

    async def complete(turn, parts):
        return TurnOutcome(assistant_text="persisted reply", stopped_reason="stop")

    app.session.set_executor(complete)
    first, _ = await app.session.submit(sid, [{"type": "text", "text": "private request"}], "one")
    await app.session.wait_idle(sid)
    assert await wait_until(lambda: len(conn.delivered()) == 1)
    assert conn.delivered()[0]["payload"]["turn_id"] == first.id
    assert conn.delivered()[0]["payload"]["state"] == "completed"
    assert "persisted reply" in str(conn.delivered())
    assert "private request" not in str(conn.delivered())
    await app.session.set_archived(sid, True)
    await app.session.set_archived(sid, False)
    assert len(conn.delivered()) == 1
    if ending == "shutdown":
        await app.shutdown()
    else:
        await getattr(app.session, ending)(sid)
    assert await wait_until(lambda: len(conn.delivered()) == 2)
    frames = conn.delivered()
    assert [f["topic"] for f in frames] == ["session.turn", "session.closed"]
    assert frames[-1]["payload"]["turns_total"] == 1
    assert frames[-1]["seq_to"] >= frames[0]["seq_to"]
    assert "private request" not in str(frames)
    if ending == "delete_session":
        assert sid not in app.event_bus.stats()["journal"]
        assert sid not in app.event_bus.stats()["watermarks"]
        replay = await app.event_bus.on_subscribe(conn, {"topics": ["session.turn"], "since_seq": {sid: 0}})
        assert replay["replayed"] == 0
    if ending == "close_session":
        await app.session.close_session(sid)
        await app.session.delete_session(sid)
        await app.event_bus.drain()
        assert conn.delivered() == frames


@pytest.mark.asyncio
async def test_failed_cancelled_and_interrupted_all_emit_without_new_prompt(app):
    from tests.session.helpers import GateExecutor, wait_until

    conn = await _watch_live_turns(app)
    sid = app.session.create_session().id
    gate = GateExecutor()
    app.session.set_executor(gate)
    first, _ = await app.session.submit(sid, [{"type": "text", "text": "private"}], "1")
    assert await wait_until(lambda: bool(gate.order))
    second, _ = await app.session.submit(sid, [{"type": "text", "text": "second"}], "2")
    assert await app.session.cancel(sid, second.id)
    assert await app.session.interrupt(sid, first.id)
    await app.session.wait_idle(sid)

    async def fail(_turn, _content):
        raise VadeError("UNAVAILABLE", "synthetic offline result")

    # A new session has a separate executor and an independent seq space.
    app.session.set_executor(fail)
    next_sid = app.session.create_session().id
    failed, _ = await app.session.submit(next_sid, [{"type": "text", "text": "other"}], "3")
    await app.session.wait_idle(next_sid)
    assert await wait_until(lambda: len(conn.delivered()) == 3)
    assert [(f["payload"]["turn_id"], f["payload"]["state"]) for f in conn.delivered()] == [
        (second.id, "cancelled"), (first.id, "interrupted"), (failed.id, "failed"),
    ]


@pytest.mark.asyncio
async def test_hot_disable_without_another_turn_flushes_grants_and_journal_on_data_loop(app):
    from tests.session.helpers import wait_until

    # CLI installs components synchronously before the serving loop exists.
    bus = app.event_bus
    bus._loop = None
    conn = await _watch_live_turns(app)
    sid = app.session.create_session().id
    add_turn(app.session_store, session_id=sid, assistant="visible")
    bus.pump(sid)
    assert await wait_until(lambda: bool(conn.delivered()))
    assert bus.stats()["journal"]
    await asyncio.to_thread(bus.set_evolve_enabled, False)
    assert await wait_until(lambda: not bus.stats()["journal"] and not bus.stats()["subscribers"])
    assert not bus.may_propose(conn)
    assert not bus._queues
