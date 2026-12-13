"""No ambient module can solicit or invent a Memory policy push."""
from types import SimpleNamespace as NS
import hashlib
import asyncio

import pytest

from vade.app import App
from vade.events.deliver import DeliveryQueue
from vade.registry.session_policy import MODULE_ID, LIMITS, send_session_policy


@pytest.fixture
def context(monkeypatch):
    pub = bytes(range(32))
    digest = hashlib.sha256(pub).hexdigest()
    fp = digest[:16]
    monkeypatch.setenv("VADE_MEMORY_POLICY_PEER", f"{MODULE_ID}#main@{digest}")
    who = NS(module_id=MODULE_ID, instance_id="main", connection_id="1", role="evolve", fingerprint=fp)
    declared = {name: {"type": "integer", "minimum": low, "maximum": high}
                for name, (low, high) in LIMITS.items()}
    manifest = NS(module_id=MODULE_ID, instance_id="main", role="evolve", config_schema=declared)
    node = NS(**vars(who), enabled=True, manifest=manifest)
    calls, audit = [], []
    config = {"evolve.flush_min_turns": 7, "evolve.session_char_limit": 1100}

    async def notify(method, params):
        calls.append((method, params))

    grant = object()
    conn = NS(registered_node=(MODULE_ID, "main"), auth_mode="module_key",
              crypto=NS(remote_static=pub), notify=notify)
    app = NS(event_bus=NS(identify=lambda _: who, table=NS(get=lambda _: grant)),
             _paired_fingerprint=lambda *_: fp, _connections=lambda: {"1": conn},
             registry=NS(snapshot=lambda: [node]), _evolve_consumer=lambda *_: True,
             _config_pushes={}, config=config, _audit_config=lambda *args: audit.append(args[1:]))
    return NS(app=app, node=node, conn=conn, who=who, calls=calls, config=config, audit=audit,
              allowed=lambda *args: True)


@pytest.mark.parametrize("reason", [
    "off", "different-instance", "wrong-pin", "truncated-pin", "unpaired", "replaced", "role",
    "no-auth", "disabled", "misregistered", "undeclared", "incompatible", "unlisted",
    "no-grant", "partial", "changed-sub", "invalid-floor", "invalid-ceiling",
])
def test_no_push_without_exact_consumer_and_current_grant(context, monkeypatch, reason):
    c = context
    if reason == "off":
        monkeypatch.delenv("VADE_MEMORY_POLICY_PEER")
    elif reason == "different-instance":
        c.who.instance_id = c.node.instance_id = c.node.manifest.instance_id = "twin"
        c.conn.registered_node = (MODULE_ID, "twin")
    elif reason == "wrong-pin":
        c.conn.crypto.remote_static = bytes(32)
    elif reason == "truncated-pin":
        monkeypatch.setenv("VADE_MEMORY_POLICY_PEER", f"{MODULE_ID}#main@{c.who.fingerprint}")
    elif reason == "unpaired":
        c.app._paired_fingerprint = lambda *_: None
    elif reason == "replaced":
        c.app._connections = lambda: {"1": object()}
    elif reason == "role":
        c.node.role = "tool"
    elif reason == "no-auth":
        c.conn.auth_mode = "device_key"
    elif reason == "disabled":
        c.node.enabled = False
    elif reason == "misregistered":
        c.conn.registered_node = (MODULE_ID, "other")
    elif reason == "undeclared":
        del c.node.manifest.config_schema["flush_min_turns"]
    elif reason == "incompatible":
        c.node.manifest.config_schema["flush_min_turns"]["minimum"] = 1
    elif reason == "unlisted":
        c.app._evolve_consumer = lambda *_: False
    elif reason == "no-grant":
        c.app.event_bus.table.get = lambda _: None
    elif reason == "partial":
        c.allowed = lambda _, topic: topic == "session.turn"
    elif reason == "changed-sub":
        c.app.event_bus.table.get = lambda _: object()
    elif reason == "invalid-floor":
        c.config["evolve.flush_min_turns"] = True
    elif reason == "invalid-ceiling":
        c.config["evolve.session_char_limit"] = 599
    asyncio.run(send_session_policy(c.app, c.conn, c.allowed))
    assert c.calls == [] and not c.app._config_pushes
    if reason.startswith("invalid-"):
        assert c.audit[0][1] == "outside_policy_range"


def test_push_is_minimal_idempotent_and_from_core_only(context):
    c = context
    c.app.module_config = lambda _: {"flush_min_turns": 2, "session_char_limit": 20_000}
    assert not asyncio.run(App.push_module_config(c.app, c.conn, c.node.manifest))
    assert not c.calls
    for _ in range(2):
        asyncio.run(send_session_policy(c.app, c.conn, c.allowed))
    c.config["evolve.flush_min_turns"] = 9
    asyncio.run(send_session_policy(c.app, c.conn, c.allowed))
    assert c.calls == [
        ("module/config", {"revision": rev, "values": {"flush_min_turns": value, "session_char_limit": 1100}})
        for rev, value in [(1, 7), (1, 7), (2, 9)]
    ]


def test_unrelated_module_config_unchanged(context):
    c = context
    c.app.module_config = lambda _: {"flush_min_turns": 2}
    c.node.manifest.module_id = "com.example.unrelated"
    assert asyncio.run(App.push_module_config(c.app, c.conn, c.node.manifest)) == {"flush_min_turns"}
    assert c.calls[0][1]["values"] == {"flush_min_turns": 2}


def test_revoke_during_notification_does_not_release_event(context):
    c = context
    delivered = []
    allowed = True

    async def notify(*args):
        nonlocal allowed
        allowed = False

    async def event(*args):
        delivered.append(args)

    c.conn.notify = notify
    c.conn.send_event = event
    queue = DeliveryQueue("main", "1", sink=c.conn, _app=c.app, _permit=lambda *_: allowed)
    assert not asyncio.run(queue._send_one({"topic": "session.turn", "payload": {}}))
    assert not delivered
