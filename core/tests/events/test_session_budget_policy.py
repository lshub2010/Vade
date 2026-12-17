"""Only explicitly opted-in, currently granted consumers get all five limits."""
import asyncio

import pytest

from vade.app import App
from vade.registry.session_policy import BUDGET_LIMITS, CONFIG_KEYS, send_session_policy

from .test_session_policy import context as context


@pytest.fixture
def extended(context, monkeypatch):
    monkeypatch.setenv("VADE_MEMORY_BUDGET_POLICY", "1")
    context.node.manifest.config_schema.update({
        name: {"type": "integer", "minimum": lo, "maximum": hi}
        for name, (lo, hi) in BUDGET_LIMITS.items()
    })
    context.config.update({
        "evolve.daily_token_budget": 800, "evolve.daily_budget_skills": 3,
        "evolve.session_budget_skills": 1,
    })
    return context


def send(c):
    asyncio.run(send_session_policy(c.app, c.conn, c.allowed))


def test_legacy_declaration_does_not_opt_in(context, monkeypatch):
    monkeypatch.setenv("VADE_MEMORY_BUDGET_POLICY", "1")
    context.config["evolve.daily_token_budget"] = 200
    send(context)
    assert context.calls[0][1]["values"] == {"flush_min_turns": 7, "session_char_limit": 1100}


def test_only_c18_values_reach_pinned_consumer_and_refresh(extended):
    c = extended
    c.app.module_config = lambda _: {"daily_llm_budget": 0, "daily_budget_skills": 20,
                                     "session_budget_skills": 3, "session_char_limit": 20000}
    assert not asyncio.run(App.push_module_config(c.app, c.conn, c.node.manifest))
    assert not c.calls
    send(c)
    send(c)
    expected = {"flush_min_turns": 7, "session_char_limit": 1100, "daily_llm_budget": 800,
                "daily_budget_skills": 3, "session_budget_skills": 1}
    assert c.calls[0] == c.calls[1] == ("module/config", {"revision": 1, "values": expected})
    for key in BUDGET_LIMITS:
        expected[key] = c.config[CONFIG_KEYS.get(key, f"evolve.{key}")] = 0
    send(c)
    assert c.calls[-1] == ("module/config", {"revision": 2, "values": expected})


@pytest.mark.parametrize("problem", [
    "no-opt-in", "wrong-peer", "missing", "wrong-spec", "bool-spec", "partial",
    "partial-grant", "stale", "expired", "denied", "replaced", "not-registered",
])
def test_incomplete_or_unauthorized_snapshot_is_never_sent(extended, monkeypatch, problem):
    c = extended
    spec = c.node.manifest.config_schema
    if problem == "no-opt-in":
        monkeypatch.delenv("VADE_MEMORY_BUDGET_POLICY")
    elif problem == "wrong-peer":
        monkeypatch.setenv("VADE_MEMORY_POLICY_PEER", "com.example.memory#main@" + "3" * 64)
    elif problem == "missing":
        del c.config["evolve.daily_token_budget"]
    elif problem == "wrong-spec":
        spec["session_budget_skills"]["maximum"] = 4
    elif problem == "bool-spec":
        spec["session_budget_skills"]["minimum"] = False
    elif problem == "partial":
        del spec["daily_budget_skills"]
    elif problem == "partial-grant":
        c.allowed = lambda _, topic: topic == "session.turn"
    elif problem == "stale":
        c.app.event_bus.table.get = lambda _: object()
    elif problem == "expired":
        grants = iter([True, True, False])
        c.allowed = lambda *_: next(grants)
    elif problem == "denied":
        c.app._evolve_consumer = lambda *_: False
    elif problem == "replaced":
        c.app._connections = lambda: {"1": object()}
    elif problem == "not-registered":
        c.conn.registered_node = None
    c.app.module_config = lambda _: dict(daily_llm_budget=0, flush_min_turns=2)
    assert not asyncio.run(App.push_module_config(c.app, c.conn, c.node.manifest))
    send(c)
    assert not c.calls and not c.app._config_pushes


@pytest.mark.parametrize("name,high", [(name, hi) for name, (_, hi) in BUDGET_LIMITS.items()])
@pytest.mark.parametrize("bad", [None, False, True, -1, 2.0, "2", "above"])
def test_c18_unsupported_values_do_not_generate_partial_snapshot(extended, name, high, bad):
    extended.config[CONFIG_KEYS.get(name, "evolve." + name)] = high + 1 if bad == "above" else bad
    send(extended)
    assert not extended.calls and not extended.app._config_pushes
    assert extended.audit == [(name, "outside_policy_range")]
