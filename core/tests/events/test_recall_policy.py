"""An ordinary C-18 config snapshot must not ask for transcript permissions."""
import asyncio
import hashlib
from types import SimpleNamespace as NS

import pytest

from vade.app import App
from vade.registry.recall_policy import FIELDS, send_recall_policy
from vade.registry.session_policy import MODULE_ID


@pytest.fixture
def state(monkeypatch):
    public = bytes(range(32))
    sha = hashlib.sha256(public).hexdigest()
    fp = sha[:16]
    pin = f"{MODULE_ID}#main@{sha}"
    monkeypatch.setenv("VADE_MEMORY_RECALL_PEER", pin)
    calls, audit = [], []

    async def notify(method, params):
        calls.append((method, params))

    conn = NS(registered_node=(MODULE_ID, "main"), auth_mode="module_key", connection_id="1",
              crypto=NS(remote_static=public, remote_fingerprint=fp), notify=notify)
    declared = {name: {"type": "integer", "minimum": lo, "maximum": hi}
                for name, (_, lo, hi) in FIELDS.items()}
    manifest = NS(module_id=MODULE_ID, instance_id="main", role="evolve", config_schema=declared)
    node = NS(module_id=MODULE_ID, instance_id="main", role="evolve", connection_id="1",
              enabled=True, fingerprint=fp, manifest=manifest)
    config = {"memory.recall_k_max": 3, "memory.recall_token_limit": 400}
    app = NS(config=config, registry=NS(get=lambda *_: node, is_revoked=lambda _: False),
             _paired_fingerprint=lambda *_: fp, whitelist=NS(public_key_for=lambda _: public),
             _connections=lambda: {"1": conn}, _config_pushes={},
             _audit_config=lambda m, k, reason: audit.append((k, reason)),
             module_config=lambda _: {"recall_k_max": 20, "recall_unit_limit": 2000},
             _evolve_consumer=lambda *_: False)
    return NS(app=app, conn=conn, manifest=manifest, node=node, pin=pin,
              calls=calls, audit=audit, push=lambda: asyncio.run(App.push_module_config(app, conn, manifest)))


def test_recall_snapshot_from_loaded_source_without_event_bus(state):
    c = state
    assert c.push() == FIELDS.keys()
    assert c.push() == FIELDS.keys()
    assert c.calls[0] == c.calls[1] == (
        "module/config", {"revision": 1, "values": {"recall_k_max": 3, "recall_unit_limit": 400}},
    )
    c.app.config["memory.recall_token_limit"] = 200
    assert asyncio.run(send_recall_policy(c.app, c.conn, c.manifest)) == FIELDS.keys()
    assert c.calls[-1] == ("module/config", {"revision": 2, "values": {
        "recall_k_max": 3, "recall_unit_limit": 200,
    }})
    assert not c.audit


@pytest.mark.parametrize("case", [
    "no-pin", "short-pin", "different-peer", "disabled", "wrong-manifest", "replaced",
    "rekeyed", "swapped", "unpaired", "revoked", "wrong-role", "wrong-mode", "browser",
    "closed", "draining", "missing-field", "wrong-range", "not-registered", "wrong-id",
])
def test_no_ambient_grant_or_partial_snapshot(state, monkeypatch, case):
    c = state
    if case == "no-pin":
        monkeypatch.delenv("VADE_MEMORY_RECALL_PEER")
    elif case == "short-pin":
        monkeypatch.setenv("VADE_MEMORY_RECALL_PEER", c.pin[:-48])
    elif case == "different-peer":
        monkeypatch.setenv("VADE_MEMORY_RECALL_PEER", c.pin.replace("main", "twin"))
    elif case == "disabled":
        c.node.enabled = False
    elif case == "wrong-manifest":
        c.node.manifest = NS(**vars(c.manifest))
    elif case == "replaced":
        c.app._connections = lambda: {"1": object()}
    elif case == "rekeyed":
        c.app.whitelist.public_key_for = lambda _: bytes(32)
    elif case == "swapped":
        c.conn.crypto.remote_static = bytes(32)
    elif case == "unpaired":
        c.app._paired_fingerprint = lambda *_: None
    elif case == "revoked":
        c.app.registry.is_revoked = lambda _: True
    elif case == "wrong-role":
        c.node.role = "tool"
    elif case == "wrong-mode":
        c.conn.auth_mode = "device_key"
    elif case == "browser":
        c.conn.browser_session = True
    elif case == "closed":
        c.conn._closed = True
    elif case == "draining":
        c.conn._drain_requested = True
    elif case == "missing-field":
        del c.manifest.config_schema["recall_unit_limit"]
    elif case == "wrong-range":
        c.manifest.config_schema["recall_k_max"]["minimum"] = True
    elif case == "not-registered":
        c.conn.registered_node = None
    elif case == "wrong-id":
        c.node.connection_id = "2"
    assert not c.push() and not c.calls and not c.app._config_pushes


@pytest.mark.parametrize("wire", FIELDS)
@pytest.mark.parametrize("bad", [0, True, 2.0, 2001, None, "5"])
def test_invalid_effective_value_never_partially_applies(state, wire, bad):
    state.app.config[FIELDS[wire][0]] = bad
    assert not state.push() and not state.calls and not state.app._config_pushes
    assert state.audit == [(wire, "outside_policy_range")]


def test_failed_send_never_claims_success(state):
    async def reject(*_):
        raise RuntimeError("disconnected")

    state.conn.notify = reject
    assert not state.push() and not state.calls
    assert state.audit == [("recall_k_max", "policy_send_failed")]


def test_other_module_owns_its_unrelated_config(state):
    state.manifest.module_id = "com.example.other"
    assert state.push() == FIELDS.keys()
    assert state.calls[0][1]["values"] == state.app.module_config("com.example.other")
