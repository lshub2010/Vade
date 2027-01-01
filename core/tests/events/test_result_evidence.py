"""No output oracle or authority extension on the optional C-14 projection."""
from __future__ import annotations

import copy
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace as NS

import pytest

from vade.events.result_evidence import KEY, MAX_CALLS, MAX_FRAME, PEER_ENV, ResultEvidence
from vade.identity.whitelist import fp8_hex
from vade.router.dispatch import ToolCallResult

SUB, TOOL = "com.example.evolve", "com.example.source"
MODULE_KEY, SOURCE_KEY = bytes(range(32)), bytes(range(32, 64))
PEER = f"{SUB}#main@{hashlib.sha256(MODULE_KEY).hexdigest()}"
NAME, ARGS = "source__read", "sha256:" + "1"*64


def fixture(monkeypatch):
    monkeypatch.setenv(PEER_ENV, PEER)
    connections, nodes, keys = {}, {}, {}
    for role, name, pub in (("evolve", SUB, MODULE_KEY), ("tool", TOOL, SOURCE_KEY)):
        fp = fp8_hex(pub)
        keys[fp] = pub
        connections[name] = NS(connection_id=name, auth_mode="module_key", registered_node=(name, "main"),
                               crypto=NS(remote_static=pub, remote_fingerprint=fp))
        nodes[name] = NS(enabled=True, connection_id=name, role=role, module_id=name,
                         instance_id="main", fingerprint=fp,
                         manifest=NS(config_schema={KEY: {"type": "boolean"}},
                                     tool=lambda _: NS(risk="low")))
    sub = NS(connection_id=SUB, redact=())
    app = NS(_connections=lambda: connections, registry=NS(get=lambda name, _: nodes[name], is_revoked=lambda _: False),
             _paired_fingerprint=lambda name, _: nodes[name].fingerprint, whitelist=NS(public_key_for=keys.get))
    bus = NS(_app=app, _prepared=0, _connection_table=app._connections, _permitted=lambda *a: True,
             table=NS(get=lambda _: sub, redact=(), subscribers=lambda _: [sub]))
    evidence = ResultEvidence(bus)
    result = ToolCallResult(True, TOOL + "/read", result={"reading": 1},
                            instance_id="main", observed_connection=TOOL)
    entry = NS(tool_id=result.tool_id, llm_name=NAME, risk="low")
    turn = NS(id="t1", session_id="s1")
    body = {"session_id": turn.session_id, "turn_id": turn.id, "state": "completed",
            "tool_calls": [{"tool": NAME, "args_digest": ARGS, "ok": True}]}
    frame = {"jsonrpc": "2.0", "method": "events/deliver",
             "params": {"session_id": turn.session_id, "topic": "session.turn", "payload": body}}
    return NS(evidence=evidence, bus=bus, app=app, sub=sub, nodes=nodes, conns=connections, turn=turn,
              result=result, entry=entry, frame=frame, body=body, recipient=connections[SUB])


def capture(f, result=None, index=0):
    f.evidence.capture(f.turn, index, "call-1", f.entry, ARGS, result or f.result)


def projected(f):
    return f.evidence.project(f.recipient, f.frame)


@pytest.mark.parametrize("change", [
    "undeclared", "wrong_type", "closed", "role", "fingerprint", "public_key", "version",
    "unpaired", "disabled", "revoked", "wrong_selector", "missing_topic", "stale", "draining",
])
def test_authority_must_hold_at_observation_and_again_at_delivery(monkeypatch, change):
    f = fixture(monkeypatch)
    capture(f)
    assert "result_digest" in str(projected(f))
    assert "result_digest" not in str(f.frame)
    if change == "undeclared":
        f.nodes[SUB].manifest.config_schema.clear()
    elif change == "wrong_type":
        f.nodes[SUB].manifest.config_schema[KEY] = {"type": "integer"}
    elif change == "closed":
        f.recipient._closed = True
    elif change == "role":
        f.nodes[SUB].role = "ui"
    elif change == "fingerprint":
        f.recipient.crypto.remote_fingerprint = "0"*16
    elif change == "public_key":
        f.recipient.crypto.remote_static = SOURCE_KEY
    elif change == "version":
        f.bus._permitted = lambda c, t, epoch: epoch == 1
    elif change == "unpaired":
        f.app._paired_fingerprint = lambda *a: None
    elif change == "disabled":
        f.nodes[SUB].enabled = False
    elif change == "revoked":
        f.app.registry.is_revoked = lambda _: True
    elif change == "wrong_selector":
        f.evidence._peer = PEER + ",*"
    elif change == "missing_topic":
        f.bus._permitted = lambda c, t, epoch: t == "session.turn"
    elif change == "stale":
        f.conns[SUB] = copy.copy(f.recipient)
        f.conns[SUB].auth_mode = "browser_session"
    elif change == "draining":
        f.recipient._drain_requested = True
    assert projected(f) == f.frame
    f.evidence.reset()
    capture(f)
    assert not f.evidence._rows


@pytest.mark.parametrize("field", ["result_digest", "tool", "turn_id", "tool_calls", "args_digest", "ok"])
def test_cannot_derive_redacted_metadata_from_an_observation(monkeypatch, field):
    f = fixture(monkeypatch)
    capture(f)
    f.sub.redact = (field,)
    assert projected(f) == f.frame
    f.sub.redact = ()
    f.bus.table.redact = (field,)
    assert projected(f) == f.frame


def test_skips_non_results_incomplete_calls_and_sensitive_tools(monkeypatch):
    f = fixture(monkeypatch)
    for changes in ({"ok": False}, {"observed_connection": None}, {"result": None},
                    {"instance_id": "sibling"}, {"result": "x"*MAX_FRAME}):
        capture(f, replace(f.result, **changes))
    capture(f, index=MAX_CALLS)
    f.entry.risk = "high"
    capture(f)
    assert not f.evidence._rows
    assert "observed_connection" not in f.result.to_tool_result()


def test_exact_binding_no_ambiguity_no_overflow_and_deletion(monkeypatch):
    f = fixture(monkeypatch)
    capture(f)
    first = projected(f)
    assert first != f.frame and first == projected(f)
    assert "reading" not in repr(f.evidence._rows)
    calls = f.body["tool_calls"]
    calls.append(dict(calls[0]))
    assert projected(f) == f.frame
    calls.pop()
    calls[0]["args_digest"] = "sha256:" + "0"*64
    assert projected(f) == f.frame
    calls[0]["args_digest"] = ARGS
    f.body["user_text"] = "x" * (MAX_FRAME - len(json.dumps(f.frame)) - 20)
    assert len(json.dumps(f.frame).encode()) <= MAX_FRAME
    assert projected(f) == f.frame
    f.body.pop("user_text")
    assert projected(f) == first
    f.evidence.forget(f.turn.session_id)
    assert projected(f) == f.frame
    capture(f)
    f.evidence.reset()
    assert not f.evidence._rows
    capture(f)
    assert projected(f) != first
