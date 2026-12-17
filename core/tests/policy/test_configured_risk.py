"""One Core judgement for C-18, the catalog, C-19 and a normal turn."""

import pytest

from tests.registry.test_table import manifest
from tests.uipage.helpers import FakeConnection, make_service, page
from tests.uipage.test_tool_call import call_params
from vade.app import App, install_components
from vade.config import load_config
from vade.errors import VadeError
from vade.policy import PolicyEngine, install
from vade.registry.table import Registry


@pytest.mark.asyncio
async def test_configured_table_reaches_registered_tool_and_normal_policy_port(tmp_path):
    config = tmp_path / "vade.toml"
    config.write_text('[policy.tool_risk."com.example.fs"]\nread_file = "medium"\n'
                      '[policy.tool_risk."com.example.other"]\nread_file = "high"\n')
    app = App(load_config(toml_path=config, environ={}, cli={"core.data_dir": str(tmp_path / "app")}))
    await app.startup()
    try:
        install_components(app, strict=False)
        app.registry.register(manifest(), fingerprint="a" * 16, connection_id="current")
        assert app.policy.risk_of("com.example.fs/read_file", "low") == "medium"
        assert app.policy.risk_of("com.example.other/read_file", "low") == "high"
        assert app.policy.risk_of("com.example.fs/read_file", "high") == "high"
        assert app.approval_port.engine is app.policy
        assert app.registry.resolve_tool("read_file").effective_risk == "medium"
        app.registry.set_risk_override("com.example.fs", "read_file", "high")
        assert app.policy.risk_of("com.example.fs/read_file", "low") == "high"
        app.registry.update_capabilities(manifest(), fingerprint="a" * 16)
        assert app.registry.resolve_tool("read_file").effective_risk == "high"
    finally:
        if getattr(app, "session", None):
            await app.session.close()
        await app.shutdown()


@pytest.mark.parametrize("bad", [{"com.example.fs": {"read_file": "surprise"}},
                                {"": {"bad": "low"}}, {"com.example.fs": {"a/b": "low"}}])
def test_malformed_risk_table_is_rejected(bad):
    with pytest.raises(VadeError, match="policy.tool_risk"):
        PolicyEngine(bad)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["operator", "configuration"])
async def test_module_page_uses_same_policy_and_rechecks_generation_before_stage_two(source):
    # Use the normal adapter, rather than handing the manager directly to C-19.
    service, record, _caller, router = make_service(page("queue"))
    app = service._app
    app.config = {"policy.tool_risk": {record.module_id: {"refresh": "high" if source == "configuration" else "low"}}}
    registry = app.registry = Registry()
    registry.register(record.manifest, fingerprint="a" * 16, connection_id="synthetic")
    install(app)
    app.approvals.set_approver_probe(lambda: True)
    if source == "operator":
        registry.set_risk_override(record.module_id, "refresh", "high")
    connection = FakeConnection()
    reply = await service.tool_call(connection, call_params(tool="refresh"))
    assert reply["status"] == "approval_required"
    assert reply["approval"]["risk"] == "high" and not router.calls
    request = reply["approval"]["request_id"]
    await app.approvals.decide(request, "approve", "once", by="dev-1", actor_kind="device_key")
    registry.update_capabilities(record.manifest, fingerprint="a" * 16)
    with pytest.raises(VadeError) as exc:
        await service.tool_call(connection, call_params(
            tool="refresh", call_id=reply["call_id"], approval_id=request,
        ))
    assert exc.value.code == "PERMISSION_DENIED" and not router.calls
    current = await service.tool_call(connection, call_params(tool="refresh"))
    assert current["status"] == "approval_required"
    request = current["approval"]["request_id"]
    await app.approvals.decide(request, "approve", "once", by="dev-1", actor_kind="device_key")
    done = await service.tool_call(connection, call_params(
        tool="refresh", call_id=current["call_id"], approval_id=request,
    ))
    assert done["status"] == "ok" and len(router.calls) == 1


@pytest.mark.asyncio
async def test_unavailable_approval_port_still_observes_registered_floor():
    service, record, _caller, router = make_service(page("queue"))
    registry = service._app.registry = Registry()
    registry.register(record.manifest, fingerprint="b" * 16, connection_id="current")
    registry.set_risk_override(record.module_id, "refresh", "high")
    with pytest.raises(VadeError) as exc:
        await service.tool_call(FakeConnection(), call_params(tool="refresh"))
    assert exc.value.code == "UNAVAILABLE" and not router.calls


@pytest.mark.parametrize("name", ["forget", "forget_item", "memory_forget_old", "entry_forget", "run_shell"])
def test_high_floors_are_applied_to_the_catalog_and_policy(name):
    engine = PolicyEngine({"com.example.fs": {name: "low"}})
    assert engine.risk_of(f"com.example.fs/{name}", "low") == "high"
    registry = Registry()
    registry.register(manifest(tool=name), fingerprint="c" * 16, connection_id="current")
    assert registry.resolve_tool(name).effective_risk == "high"


@pytest.mark.asyncio
async def test_production_requires_exact_operator_registration_even_for_low_declarations(tmp_path):
    app = App(load_config(environ={}, cli={"core.data_dir": str(tmp_path / "empty")}))
    await app.startup()
    try:
        install_components(app, strict=False)
        app.registry.register(manifest(), fingerprint="c" * 16, connection_id="current")
        assert app.policy.risk_of("com.example.fs/read_file", "low") == "high"
        assert app.registry.resolve_tool("read_file").effective_risk == "high"
        assert app.policy.risk_of("core/tools_search", "low") == "low"
        with pytest.raises(VadeError) as exc:
            app.registry.set_risk_override("com.example.fs", "read_file", "low")
        assert exc.value.code == "RISK_DOWNGRADE_FORBIDDEN"
    finally:
        if getattr(app, "session", None):
            await app.session.close()
        await app.shutdown()


def test_grants_are_scoped_by_module_and_name_and_keep_all_floors():
    p = PolicyEngine({"com.example.x": {"read": "low", "lookup": "medium", "forget_old": "low"},
                      "other": "low"}, require_registration=True)
    assert p.risk_of("com.example.x/read", "low") == "low"
    assert p.risk_of("com.example.x/read", "high") == "high"
    assert p.risk_of("com.example.x/lookup", "low") == "medium"
    assert p.risk_of("com.example.x/forget_old", "low") == "high"
    assert p.risk_of("com.example.y/read", "low") == "high"
    assert p.risk_of("com.example.x/other", "low") == "high"
    assert p.risk_of("com.example.x/other", "medium") == "high"
