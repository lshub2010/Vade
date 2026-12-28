"""Candidate AC-25: an approved name/revision pair is the only disclosure."""
import asyncio
import hashlib
import json
from types import SimpleNamespace as NS

import pytest

from vade.app import App
from vade.events.deliver import DeliveryQueue
from vade.events.revision_sync import KEY, MODULE_ID, send_active_revisions


class Loader:
    def __init__(self):
        self.read = []
        self.states = {
            "organize-notes": NS(name="organize-notes", revision=4, available=True, status="active"),
            "other": NS(name="other", revision=5, available=True, status="active"),
        }

    def get(self, name, *, include_pending):
        assert include_pending is False
        self.read.append(name)
        return self.states.get(name)


@pytest.fixture
def context(monkeypatch):
    pub = bytes(range(32))
    sha = hashlib.sha256(pub).hexdigest()
    fp = sha[:16]
    peer = f"{MODULE_ID}#main@{sha}"
    monkeypatch.setenv("VADE_ACTIVE_REVISION_PEER", peer)
    monkeypatch.setenv("VADE_ACTIVE_REVISION_NAMES", "organize-notes")
    calls = []

    async def notify(method, params):
        calls.append((method, params))

    who = NS(module_id=MODULE_ID, instance_id="main", role="evolve", fingerprint=fp, connection_id="local")
    manifest = NS(module_id=MODULE_ID, instance_id="main", role="evolve",
                  config_schema={KEY: {"type": "string", "maxLength": 4096}})
    record = NS(connection_id="local", enabled=True, fingerprint=fp, manifest=manifest, role="evolve")
    conn = NS(registered_node=(MODULE_ID, "main"), auth_mode="module_key",
              crypto=NS(remote_static=pub), notify=notify)
    app = NS(event_bus=NS(identify=lambda _: who), _paired_fingerprint=lambda *_: fp,
             _connections=lambda: {"local": conn}, registry=NS(snapshot=lambda: [record]),
             _evolve_consumer=lambda *_: True, _config_pushes={}, skill_loader=Loader())
    return NS(app=app, conn=conn, record=record, who=who, calls=calls, loader=app.skill_loader)


def send(c, permit=lambda conn, topic: topic == "session.closed"):
    asyncio.run(send_active_revisions(c.app, c.conn, permit))


@pytest.mark.parametrize("reason", [
    "no-grant", "core-off", "wrong-pin", "wrong-node", "no-crypto", "wrong-role",
    "ui", "unpaired", "old-link", "not-declared", "disabled", "not-listed",
    "empty-names", "invalid-names", "duplicate-names", "too-many",
])
def test_deny_before_even_reading_a_skill(context, monkeypatch, reason):
    c = context
    if reason == "core-off":
        monkeypatch.delenv("VADE_ACTIVE_REVISION_PEER")
    elif reason == "wrong-pin":
        c.conn.crypto.remote_static = bytes(32)
    elif reason == "wrong-node":
        c.conn.registered_node = (MODULE_ID, "other")
    elif reason == "no-crypto":
        c.conn.crypto = None
    elif reason == "wrong-role":
        c.who.role = "tool"
    elif reason == "ui":
        c.conn.auth_mode = "device_key"
    elif reason == "unpaired":
        c.app._paired_fingerprint = lambda *_: None
    elif reason == "old-link":
        c.app._connections = lambda: {"local": object()}
    elif reason == "not-declared":
        c.record.manifest.config_schema = {}
    elif reason == "disabled":
        c.record.enabled = False
    elif reason == "not-listed":
        c.app._evolve_consumer = lambda *_: False
    elif reason == "empty-names":
        monkeypatch.delenv("VADE_ACTIVE_REVISION_NAMES")
    elif reason == "invalid-names":
        monkeypatch.setenv("VADE_ACTIVE_REVISION_NAMES", "organize-notes,*")
    elif reason == "duplicate-names":
        monkeypatch.setenv("VADE_ACTIVE_REVISION_NAMES", "other,other")
    elif reason == "too-many":
        monkeypatch.setenv("VADE_ACTIVE_REVISION_NAMES", ",".join(f"skill-{i}" for i in range(65)))
    send(c, permit=lambda *_: reason != "no-grant")
    assert c.calls == [] and c.loader.read == []


@pytest.mark.parametrize("status,available", [
    ("pending", True), ("disabled", True), ("stale", True), ("invalid", True), ("active", False),
])
def test_ineligible_entries_never_form_a_base(context, status, available):
    c = context
    item = c.loader.states["organize-notes"]
    item.status, item.available = status, available
    send(c)
    assert c.calls[0][1]["values"] == {KEY: "{}"}


def test_send_only_the_authorized_name_and_revision_and_refresh(context):
    c = context
    send(c)
    c.loader.states["organize-notes"].revision = 8
    send(c)
    assert c.calls == [
        ("module/config", {"revision": n, "values": {KEY: json.dumps({"organize-notes": rev},
                                                                   separators=(",", ":"))}})
        for n, rev in [(1, 4), (2, 8)]
    ]
    assert c.loader.read == ["organize-notes"] * 2
    assert all(values == {} for _, values in c.app._config_pushes.values())


def test_pending_and_config_source_cannot_invent_a_revision(context):
    c = context
    c.app.module_config = lambda _: {KEY: '{"organize-notes":94}'}
    c.app.event_bus.evolve_enabled = True
    c.app.event_bus.table = NS(allow_transcript=True)
    assert asyncio.run(App.push_module_config(c.app, c.conn, c.record.manifest)) == frozenset()
    assert not c.calls


def test_revoke_while_sending_control_frame_stops_the_close(context):
    c = context
    frames = []
    live = True

    async def notify(method, params):
        nonlocal live
        live = False

    async def send_json(frame):
        frames.append(frame)

    c.conn.notify = notify
    c.conn.send_json = send_json
    queue = DeliveryQueue(instance_id="main", connection_id="local", sink=c.conn, _app=c.app,
                          _permit=lambda *_: live)
    result = asyncio.run(queue._send_one({"topic": "session.closed", "payload": {}}))
    assert not result and not frames


def test_optional_metadata_failure_does_not_disrupt_session_ttl(context):
    c = context
    frames = []

    async def notify(method, params):
        raise TimeoutError

    async def send_json(frame):
        frames.append(frame)

    c.conn.notify = notify
    c.conn.send_json = send_json
    queue = DeliveryQueue(instance_id="main", connection_id="local", sink=c.conn, _app=c.app,
                          _permit=lambda *_: True)
    for topic in ("session.turn", "session.closed"):
        assert asyncio.run(queue._send_one({"topic": topic, "payload": {}}))
    assert len(frames) == 2 and len(c.loader.read) == 1
