"""FR-6.3 — several model modules online at once (regression, not preference).

Every M6 module declares the single discovery tool `chat`. The registry used to
treat that name as globally unique and rejected the second model module with
`TOOL_CONFLICT`, so FR-6.3's "multiple model modules" could never hold. Routing
is always `<module_id>/chat`, so the fixtures here go through the real
`Registry`/catalog and assert the namespaced target the provider actually calls.
"""

from __future__ import annotations

import asyncio
from itertools import count
from types import SimpleNamespace

import pytest

from vade.errors import VadeError
from vade.llm.catalog import ModelResolver, build_catalog
from vade.llm.module import ModuleLLMProvider
from vade.loop.engine import LoopEngine
from vade.loop.tools import build_snapshot
from vade.registry.manifest import validate_manifest
from vade.router.dispatch import Router
from vade.session.models import Turn

from .helpers import chat_manifest, make_config, registry_of

ALPHA = "com.example.alpha"
BETA = "com.example.beta"


def _module_cfg(**overrides):
    return make_config(
        **{
            "llm.provider": "module",
            "llm.base_url": "",
            "llm.fallback_to_builtin": False,
            **overrides,
        }
    )


def _two_modules():
    """Alpha (priority 2) and beta (priority 9), each with one served model."""
    return registry_of(
        chat_manifest(ALPHA, "a-1", models=[{"name": "alpha-large"}], priority=2),
        chat_manifest(BETA, "b-1", models=[{"name": "beta-fast"}], priority=9),
    )


def _pool(first="large", second="large"):
    """A decides the default. B has the freshest heartbeat and wins load ties."""
    return registry_of(
        chat_manifest(ALPHA, "a", models=[{"name": first}] if first else [], priority=9),
        chat_manifest(ALPHA, "b", models=[{"name": second}], priority=1),
        clock=count(1).__next__,
    )


class ModelTransport:
    """Only stub the wire. The reply identifies the instance that answered."""

    def __init__(self):
        self.calls = []

    async def call(self, target, method, params, deadline_ms):
        self.calls.append((target, params))
        return {"ok": True, "result": {"message": {"content": target.instance_id}}}


@pytest.mark.parametrize("pin", [None, ALPHA])
@pytest.mark.parametrize(("first", "second", "expected"), [
    ("large", "small", "a"),  # B must never see a prompt for A's model.
    ("large", "large", "b"),  # Both eligible: pooled scheduling still applies.
    (None, "small", "a"),     # Only A advertises the synthetic default.
])
def test_pooled_model_call_and_audit_use_the_same_eligible_instance(pin, first, second, expected):
    registry = _pool(first, second)
    cfg = _module_cfg(**{"llm.model_module": pin or ""})
    model_id = f"{ALPHA}/{first or '*'}"
    selection = ModelResolver(cfg, registry).resolve(model_id if pin else None)
    assert selection.resolved and selection.model_id == model_id
    transport = ModelTransport()
    router = Router(transport, registry)
    provider = ModuleLLMProvider(router, registry, model_module=pin)
    events = []

    async def emit(*args, **kwargs):
        pass

    engine = LoopEngine(router, provider, lambda: build_snapshot(registry), emit,
                        audit=SimpleNamespace(record=events.append))
    turn = Turn(id="turn", session_id="session", user_text="hi", model_id=selection.model_id)
    outcome = asyncio.run(engine.run_turn(turn, ()))
    (target, params), = transport.calls
    args = params["args"]
    assert target.instance_id == outcome.assistant_text == expected
    if first:
        assert args["model"] == first
    else:
        assert "model" not in args
    row, = [event for event in events if event["kind"] == "llm.call"]
    assert (row["module_id"], row["instance_id"]) == (ALPHA, target.instance_id)
    assert row["extra"]["model"] == model_id


@pytest.mark.parametrize("state", ["offline", "disabled", "circuit-open", "changed"])
def test_pooled_model_has_no_substitute_when_last_eligible_instance_is_lost(state):
    registry = _pool(second="small")
    transport = ModelTransport()
    router = Router(transport, registry)
    provider = ModuleLLMProvider(router, registry)
    model_id = f"{ALPHA}/large"
    assert build_catalog(_module_cfg(), registry).get(model_id).available
    if state == "offline":
        registry.mark_disconnected(ALPHA, "a")
    elif state == "disabled":
        registry.set_enabled(ALPHA, "a", False)
    elif state == "circuit-open":
        for _ in range(5):
            router.breaker.record_failure(ALPHA, "a")
    else:
        # The capability change lands between provider selection and dispatch.
        select = provider.select

        def change_after_selection(model):
            record = select(model)
            manifest = chat_manifest(ALPHA, "a", models=[{"name": "small"}])
            registry.update_capabilities(validate_manifest(manifest), fingerprint=record.fingerprint)
            return record

        provider.select = change_after_selection

    attribution = {}

    async def run():
        return [delta async for delta in provider.chat([], model=model_id, attribution=attribution)]

    with pytest.raises(VadeError) as exc:
        asyncio.run(run())
    assert exc.value.code == "UNAVAILABLE"
    assert transport.calls == [] and attribution == {}


def test_pooled_model_balances_concurrent_calls_and_attributes_cancellation():
    async def scenario():
        started = asyncio.Event()

        class HoldFirst(ModelTransport):
            async def call(self, target, method, params, deadline_ms):
                reply = await super().call(target, method, params, deadline_ms)
                if len(self.calls) == 1:
                    started.set()
                    await asyncio.Future()
                return reply

            async def cancel(self, target, call_id):
                pass

        registry = _pool()
        transport = HoldFirst()
        router = Router(transport, registry)
        provider = ModuleLLMProvider(router, registry)

        async def chat(attribution):
            return [d.text async for d in provider.chat([], model=f"{ALPHA}/large", attribution=attribution)]

        first, second = {}, {}
        task = asyncio.create_task(chat(first))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            assert await chat(second) == ["a"]
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert [t.instance_id for t, _ in transport.calls] == ["b", "a"]
        assert first == {"module_id": ALPHA, "instance_id": "b"}
        assert second == {"module_id": ALPHA, "instance_id": "a"}

    asyncio.run(scenario())


def _collect(provider: ModuleLLMProvider) -> list[str]:
    async def scenario() -> list[str]:
        return [delta.text async for delta in provider.chat([{"role": "user", "content": "hi"}])]

    return asyncio.run(scenario())


def test_two_model_modules_coexist_and_both_appear_in_the_catalog():
    registry = _two_modules()

    bindings = registry.bindings_for("chat")
    assert {b.tool_id for b in bindings} == {f"{ALPHA}/chat", f"{BETA}/chat"}

    catalog = build_catalog(_module_cfg(), registry)
    assert {entry.id for entry in catalog.entries} == {
        f"{ALPHA}/alpha-large",
        f"{BETA}/beta-fast",
    }
    assert catalog.default_entry().id == f"{BETA}/beta-fast", (
        "FR-6.3: the highest manifest priority is the default, across modules"
    )


def test_provider_selects_the_higher_priority_module_and_calls_its_namespaced_chat():
    registry = _two_modules()
    transport = ModelTransport()
    provider = ModuleLLMProvider(Router(transport, registry), registry)

    assert provider.select().module_id == BETA
    assert _collect(provider) == ["b-1"]
    (target, params), = transport.calls
    assert (target.module_id, target.tool) == (BETA, "chat"), (
        "a model call must never reach the bare `chat` name or a neighbour module"
    )
    assert params["ctx"]["session_id"] == ""


def test_llm_model_module_still_pins_selection_and_routing():
    registry = _two_modules()
    cfg = _module_cfg(**{"llm.model_module": ALPHA})
    transport = ModelTransport()
    provider = ModuleLLMProvider(Router(transport, registry), registry, model_module=cfg.get("llm.model_module"))

    catalog = build_catalog(cfg, registry)
    assert [entry.id for entry in catalog.entries] == [f"{ALPHA}/alpha-large"], (
        "the explicit pin hides the non-pinned module from the picker"
    )

    assert provider.select().module_id == ALPHA
    assert _collect(provider) == ["a-1"]
    (target, _), = transport.calls
    assert (target.module_id, target.tool) == (ALPHA, "chat"), (
        "priority must not override an explicit llm.model_module pin"
    )


def test_the_provider_channel_is_not_a_tool_the_model_can_call():
    """`chat` reaches core through the router, never through the tool table.

    Regression: `build_snapshot` published every manifest tool, so a model
    module's `chat` appeared as `alpha__chat` in the prompt — the model could
    call its own provider (FR-2.7 forbids module/core reverse calls), and with
    several model modules online it got one such callable per module.
    """
    registry = _two_modules()
    snapshot = build_snapshot(registry)
    assert snapshot.names() == ()
    # ...while the router still reaches each module's namespaced chat.
    assert [record.manifest.module_id for record in registry.snapshot()] != []
    assert all(
        record.manifest.tool("chat") is not None for record in registry.snapshot()
    )


def test_with_core_never_adds_the_same_llm_name_twice():
    """A duplicated core entry used to reach the provider as two schemas."""
    from vade.loop.tools import ToolEntry, ToolSnapshot

    def entry(name: str) -> ToolEntry:
        return ToolEntry(
            llm_name=name, tool_id=f"core/{name}", module_id="core", description="",
            input_schema={}, risk="low", timeout_ms=1000, idempotent=True,
        )

    merged = ToolSnapshot().with_core([entry("kb_search"), entry("kb_search")])
    assert merged.names() == ("kb_search",)


def test_a_llm_name_collision_across_modules_is_rejected_not_shadowed():
    """The prefix map should make this impossible; if it ever does not, say so."""
    def record(module_id: str, tools: list[str]):
        manifest = SimpleNamespace(
            tools=[
                SimpleNamespace(name=name, description=name, input_schema={}, risk="low",
                                timeout_ms=1000, idempotent=True)
                for name in tools
            ],
            injects=[],
        )
        return SimpleNamespace(
            module_id=module_id, instance_id="i-1", connection_id="c-1",
            manifest=manifest, enabled=True, health=SimpleNamespace(value="online"),
            node_id=f"{module_id}#i-1",
        )

    class Registry:
        def snapshot(self):
            # `a.b` and `a-b` normalise to the same prefix (`a_b`), so the map
            # gives the second one `a_b2`; the guard must not fire here.
            return (record("com.example.a.b", ["go"]), record("com.example.a-b", ["go"]))

        def bindings_for(self, name):
            return ()

    names = build_snapshot(Registry()).names()
    # `com.example.a.b` -> prefix `b`, `com.example.a-b` -> prefix `a_b`; the
    # point is that the two differ, not which one won.
    assert names == ("a_b__go", "b__go")

    class Colliding(Registry):
        def snapshot(self):
            return (record("com.example.dup", ["x", "y"]),)

    # Same module, two tools: prefixes are per module, so no collision either.
    assert build_snapshot(Colliding()).names() == ("dup__x", "dup__y")

    class Broken(Registry):
        def snapshot(self):
            return (record("com.example.one", ["same"]), record("com.example.one", ["same"]))

    # Two instances of one module are one entry per tool, not a collision.
    assert build_snapshot(Broken()).names() == ("one__same",)

    from vade.loop.tools import ToolNameMap

    class Duplicate(Registry):
        def snapshot(self):
            return (record("com.example.p", ["t"]), record("com.example.q", ["t"]))

    class FixedMap(ToolNameMap):
        pass

    # Force the pathological case: a name map that returns one name for two ids.
    original = ToolNameMap.build.__func__

    def broken_build(cls, pairs):
        pairs = list(pairs)
        mapping = original(cls, pairs)
        forward = {tool_id: "same__name" for tool_id in mapping.forward}
        return ToolNameMap(
            forward=type(mapping.forward)(forward),
            backward=type(mapping.backward)({"same__name": next(iter(forward))}),
            prefixes=mapping.prefixes,
        )

    ToolNameMap.build = classmethod(broken_build)
    try:
        with pytest.raises(VadeError) as caught:
            build_snapshot(Duplicate())
        assert caught.value.code == "MANIFEST_INVALID"
        assert "same__name" in caught.value.message
    finally:
        ToolNameMap.build = classmethod(original)


@pytest.mark.parametrize(("pin", "expected"), [(None, BETA), ("", BETA), (ALPHA, ALPHA)])
def test_production_preflight_to_first_module_turn(tmp_path, monkeypatch, pin, expected):
    """Use the deployment example, schema defaults, real registry and session loop."""
    from vade import __main__ as cli
    from vade import _startup_security as security
    from vade.config import load_config
    from vade.session import install

    path = tmp_path / "production.toml"
    path.write_text(
        f'[core]\ndata_dir = "{(tmp_path / "state").as_posix()}"\n'
        '[llm]\nprovider = "module"\nfallback_to_builtin = false\n'
        + (f'model_module = "{pin}"\n' if pin is not None else ""), encoding="utf-8")
    monkeypatch.setattr(security, "protect_process", lambda: None)
    assert cli.main(["--production", "--check-config", "--config", str(path)]) == 0
    assert not (tmp_path / "state").exists()

    async def run():
        transport = ModelTransport()
        app = SimpleNamespace(config=load_config(toml_path=str(path)), registry=_two_modules(),
                              module_caller=transport)
        install(app)
        try:
            sid = app.session.create_session().id
            await app.session.submit(sid, [{"type": "text", "text": "hi"}], "first")
            await app.session.wait_idle(sid)
            (target, params), = transport.calls
            assert (target.module_id, target.tool) == (expected, "chat")
            assert params["args"]["model"] == ("alpha-large" if expected == ALPHA else "beta-fast")
            assert app.session.get_session(sid).messages[-1].content == target.instance_id
        finally:
            await app.session.close()

    asyncio.run(run())
