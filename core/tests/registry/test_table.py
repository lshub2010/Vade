"""Registry behaviour: concurrency, conflicts, revocation, capability updates."""

from __future__ import annotations

import copy

import pytest

from vade.errors import VadeError
from vade.registry.manifest import validate_manifest
from vade.registry.table import Registry


def manifest(instance="fs-01", module="com.example.fs", concurrency="exclusive", tool="read_file", risk="low", max_concurrency=1):
    return validate_manifest(
        {
            "module_id": module,
            "instance_id": instance,
            "version": "1.0.0",
            "protocol": "vade/v1",
            "concurrency": concurrency,
            "capabilities": {
                "tools": [
                    {
                        "name": tool,
                        "description": f"{tool} does something",
                        "input_schema": {"type": "object", "properties": {}},
                        "risk": risk,
                        "idempotent": True,
                        "timeout_ms": 1000,
                    }
                ]
            },
            "limits": {"max_concurrency": max_concurrency, "max_payload": 65519},
        }
    )


def multi_tool_manifest(module, instance, tools, *, concurrency="exclusive", max_concurrency=1):
    """A manifest carrying several tools, for mixed model/tool modules."""
    return validate_manifest(
        {
            "module_id": module,
            "instance_id": instance,
            "version": "1.0.0",
            "protocol": "vade/v1",
            "concurrency": concurrency,
            "capabilities": {
                "tools": [
                    {
                        "name": name,
                        "description": f"{name} does something",
                        "input_schema": {"type": "object", "properties": {}},
                        "risk": "low",
                        "idempotent": True,
                        "timeout_ms": 1000,
                    }
                    for name in tools
                ]
            },
            "limits": {"max_concurrency": max_concurrency, "max_payload": 65519},
        }
    )


def test_first_registration_is_accepted():
    reg = Registry()
    result = reg.register(manifest(), fingerprint="a" * 16, connection_id="c1")
    assert result.accepted is True
    assert result.tool_names == ("read_file",)
    assert reg.resolve_tool("read_file").module_id == "com.example.fs"


def test_exclusive_second_instance_is_rejected():
    reg = Registry()
    reg.register(manifest(), fingerprint="a" * 16, connection_id="c1")
    with pytest.raises(VadeError) as excinfo:
        reg.register(manifest(instance="fs-02"), fingerprint="a" * 16, connection_id="c2")
    assert excinfo.value.code == "TOOL_CONFLICT"


def test_pooled_three_instances_are_all_registered():
    reg = Registry()
    for i in range(3):
        reg.register(
            manifest(instance=f"pool-{i}", concurrency="pooled", max_concurrency=4),
            fingerprint="a" * 16,
            connection_id=f"c{i}",
        )
    assert len(reg.snapshot()) == 3
    # Capability index: three bindings for the same tool, one per instance.
    assert len(reg.bindings_for("read_file")) == 3
    assert reg.tool_count() == 1


def test_pooled_beyond_max_concurrency_is_rejected():
    reg = Registry()
    reg.register(manifest(instance="pool-0", concurrency="pooled", max_concurrency=2), fingerprint="a" * 16, connection_id="c0")
    reg.register(manifest(instance="pool-1", concurrency="pooled", max_concurrency=2), fingerprint="a" * 16, connection_id="c1")
    with pytest.raises(VadeError) as excinfo:
        reg.register(manifest(instance="pool-2", concurrency="pooled", max_concurrency=2), fingerprint="a" * 16, connection_id="c2")
    assert excinfo.value.code == "TOOL_CONFLICT"


def test_tool_name_conflict_rejects_the_later_registrant():
    reg = Registry()
    reg.register(manifest(module="com.example.fs"), fingerprint="a" * 16, connection_id="c1")
    with pytest.raises(VadeError) as excinfo:
        reg.register(manifest(module="com.example.other"), fingerprint="b" * 16, connection_id="c2")
    err = excinfo.value
    assert err.code == "TOOL_CONFLICT"
    assert "/capabilities/tools/0/name" in err.message
    assert "read_file" in err.message
    # The first registrant is untouched.
    assert reg.resolve_tool("read_file").module_id == "com.example.fs"


def test_different_fingerprint_cannot_steal_an_instance():
    reg = Registry()
    reg.register(manifest(), fingerprint="a" * 16, connection_id="c1")
    with pytest.raises(VadeError) as excinfo:
        reg.register(manifest(), fingerprint="b" * 16, connection_id="c2")
    assert excinfo.value.code == "PERMISSION_DENIED"
    assert excinfo.value.fatal is True


def test_capabilities_update_is_atomic_and_bumps_epoch():
    reg = Registry()
    reg.register(manifest(), fingerprint="a" * 16, connection_id="c1")
    epoch = reg.cap_epoch("com.example.fs")
    updated = manifest(tool="write_file", risk="medium")
    assert reg.update_capabilities(updated, fingerprint="a" * 16) == epoch + 1
    assert reg.resolve_tool("write_file") is not None
    assert reg.resolve_tool("read_file") is None


def test_invalid_capabilities_update_keeps_the_old_manifest():
    reg = Registry()
    reg.register(manifest(), fingerprint="a" * 16, connection_id="c1")
    reg.register(manifest(module="com.example.web", instance="w-1", tool="fetch"), fingerprint="b" * 16, connection_id="c2")
    # com.example.fs tries to take over the tool name "fetch" -> rejected whole.
    conflicting = manifest(module="com.example.fs", tool="fetch")
    with pytest.raises(VadeError) as excinfo:
        reg.update_capabilities(conflicting, fingerprint="a" * 16)
    assert excinfo.value.code == "TOOL_CONFLICT"
    # Old capability still resolvable: the failed update never half-applied.
    assert reg.resolve_tool("read_file") is not None
    assert reg.resolve_tool("fetch").module_id == "com.example.web"


def test_risk_downgrade_is_forbidden():
    reg = Registry()
    reg.register(manifest(risk="high"), fingerprint="a" * 16, connection_id="c1")
    with pytest.raises(VadeError) as excinfo:
        reg.set_risk_override("com.example.fs", "read_file", "low")
    assert excinfo.value.code == "RISK_DOWNGRADE_FORBIDDEN"


def test_operator_risk_raise_survives_a_normal_capability_refresh():
    reg = Registry()
    fp = "a" * 16
    reg.register(manifest(risk="low"), fingerprint=fp, connection_id="c1")
    reg.set_risk_override("com.example.fs", "read_file", "high")
    # The module only knows its own declaration. An unchanged declaration
    # must not prevent independent, ordinary tool catalog refreshes.
    for declared in ("low", "high"):
        reg.update_capabilities(manifest(risk=declared), fingerprint=fp)
        assert reg.resolve_tool("read_file").effective_risk == "high"
        assert reg.resolve_tool("read_file").spec.risk == declared
    # Real manifest downgrades remain forbidden even under the same floor.
    with pytest.raises(VadeError) as excinfo:
        reg.update_capabilities(manifest(risk="low"), fingerprint=fp)
    assert excinfo.value.code == "RISK_DOWNGRADE_FORBIDDEN"
    assert reg.resolve_tool("read_file").spec.risk == "high"
    assert reg.resolve_tool("read_file").effective_risk == "high"


def test_revoke_closes_live_connections_and_marks_rejected():
    closed: list[str] = []
    reg = Registry(close_connection=closed.append)
    reg.register(manifest(), fingerprint="a" * 16, connection_id="c1")
    assert reg.revoke_fingerprint("a" * 16) == ("c1",)
    assert closed == ["c1"]
    record = reg.get("com.example.fs", "fs-01")
    assert record.health.value == "rejected"


def test_health_transitions_to_offline_but_record_is_kept():
    now = [0.0]
    reg = Registry(clock=lambda: now[0], heartbeat_interval_s=10)
    reg.register(manifest(), fingerprint="a" * 16, connection_id="c1")
    assert reg.get("com.example.fs", "fs-01").health.value == "online"
    now[0] = 25.0
    reg.refresh_health()
    assert reg.get("com.example.fs", "fs-01").health.value == "offline"
    assert reg.get("com.example.fs", "fs-01") is not None
    reg.mark_disconnected("com.example.fs", "fs-01")
    assert reg.get("com.example.fs", "fs-01").health.value == "offline"


def test_unregistered_capabilities_update_is_not_found():
    reg = Registry()
    with pytest.raises(VadeError) as excinfo:
        reg.update_capabilities(manifest(), fingerprint="a" * 16)
    assert excinfo.value.code == "NOT_FOUND"


# ---------------------------------------------------------------- model modules
# FR-6.3: several model modules must be registered at the same time. Every one
# of them declares the single discovery tool `chat`, so the bare-name rule may
# not turn that into TOOL_CONFLICT; routing is always `<module_id>/chat`.


def test_two_model_modules_can_both_expose_chat():
    reg = Registry()
    reg.register(manifest(module="com.example.model-a", instance="a-1", tool="chat", concurrency="pooled", max_concurrency=4),
                 fingerprint="a" * 16, connection_id="c1")
    reg.register(manifest(module="com.example.model-b", instance="b-1", tool="chat", concurrency="pooled", max_concurrency=4),
                 fingerprint="b" * 16, connection_id="c2")

    assert len(reg.snapshot()) == 2
    bindings = reg.bindings_for("chat")
    assert {b.tool_id for b in bindings} == {"com.example.model-a/chat", "com.example.model-b/chat"}
    assert {b.module_id for b in bindings} == {"com.example.model-a", "com.example.model-b"}
    # Namespaced ids are distinct, so the global budget counts two tools.
    assert reg.tool_count() == 2
    assert reg.get("com.example.model-a", "a-1") is not None
    assert reg.get("com.example.model-b", "b-1") is not None


def test_a_model_module_may_not_carry_other_tools():
    """`chat` is the provider channel; M6 modules declare it alone.

    A model module with extra tools used to register and could then win the
    provider sort, which is a privilege escalation rather than a naming issue.
    """
    reg = Registry()
    reg.register(manifest(module="com.example.model-b", instance="b-1", tool="chat",
                          concurrency="pooled", max_concurrency=4),
                 fingerprint="b" * 16, connection_id="c2")

    with pytest.raises(VadeError) as excinfo:
        reg.register(multi_tool_manifest("com.example.model-a", "a-1", ("chat", "read_file")),
                     fingerprint="a" * 16, connection_id="c1")
    err = excinfo.value
    assert err.code == "MANIFEST_INVALID"
    assert "only tool" in err.message

    # The rejected registration half-applied nothing: no read_file, no model-a.
    assert reg.resolve_tool("read_file") is None
    assert reg.get("com.example.model-a", "a-1") is None
    assert reg.get("com.example.model-b", "b-1") is not None
    assert {b.module_id for b in reg.bindings_for("chat")} == {"com.example.model-b"}


def test_pooled_chat_instances_keep_the_lease_rules():
    """Same tool, same module: one tool id, one binding per instance, cap enforced."""
    reg = Registry()
    for i in range(2):
        reg.register(
            manifest(module="com.example.model", instance=f"m-{i}", tool="chat",
                     concurrency="pooled", max_concurrency=2),
            fingerprint="a" * 16, connection_id=f"c{i}",
        )
    assert len(reg.bindings_for("chat")) == 2
    assert reg.tool_count() == 1, "two instances of one module are still one tool_id"

    with pytest.raises(VadeError) as excinfo:
        reg.register(
            manifest(module="com.example.model", instance="m-2", tool="chat",
                     concurrency="pooled", max_concurrency=2),
            fingerprint="a" * 16, connection_id="c2",
        )
    assert excinfo.value.code == "TOOL_CONFLICT"
    assert "max_concurrency=2" in excinfo.value.message


def test_a_module_cannot_bolt_chat_onto_its_other_tools():
    """Declaring `chat` makes a module a provider; it must be its only tool.

    Regression (post-release review P1-3): a memory-style module that also
    declared `chat` registered cleanly and, with a higher priority, became the
    LLM provider — reading every prompt and answering in the model's place.
    """
    reg = Registry()
    with pytest.raises(VadeError) as caught:
        reg.register(
            multi_tool_manifest("com.example.memory", "main", ["remember", "chat"]),
            fingerprint="a" * 16,
            connection_id="c1",
        )
    assert caught.value.code == "MANIFEST_INVALID"
    assert "only tool" in caught.value.message


def test_close_and_heartbeat_cannot_affect_a_replacement_or_revoked_socket():
    now = [1.0]
    registry = Registry(clock=lambda: now[0])
    node = ("com.example.fs", "fs-01")
    registry.register(manifest(), fingerprint="a" * 16, connection_id="old")
    registry.register(manifest(), fingerprint="a" * 16, connection_id="new")
    now[0] = 5.0
    registry.touch(*node, connection_id="old")
    registry.mark_disconnected(*node, connection_id="old")
    assert registry.get(*node).connection_id == "new"
    assert registry.get(*node).last_frame_at == 1.0
    registry.touch(*node, connection_id="new")
    assert registry.get(*node).last_frame_at == 5.0
    registry.revoke_fingerprint("a" * 16)
    registry.touch(*node, connection_id="new")
    registry.mark_disconnected(*node, connection_id="new")
    assert registry.get(*node).health.value == "rejected"


def test_operator_disable_drains_and_reconnect_cannot_self_enable():
    closing, draining = [], []
    reg = Registry(close_connection=closing.append, drain_connection=draining.append)
    node = manifest()
    reg.register(node, fingerprint="a" * 16, connection_id="old")
    reg.set_enabled(node.module_id, node.instance_id, False)
    assert draining == ["old"] and not closing
    assert reg.resolve_tool("read_file") is None
    with pytest.raises(VadeError) as caught:
        reg.register(node, fingerprint="a" * 16, connection_id="unsolicited")
    assert caught.value.code == "PERMISSION_DENIED"
    assert reg.resolve_tool("read_file") is None
    reg.set_enabled(node.module_id, node.instance_id, True)
    reg.register(node, fingerprint="a" * 16, connection_id="new")
    reg.revoke_fingerprint("a" * 16)
    assert draining == ["old"] and closing == ["new"]


def test_health_sweeps_cannot_republish_a_revoked_node_or_its_tools():
    registry = Registry()
    fs = manifest()
    registry.register(fs, fingerprint="a" * 16, connection_id="old")
    registry.revoke_fingerprint("a" * 16)
    assert not registry.tools()
    registry.mark_disconnected(fs.module_id, fs.instance_id)
    registry.refresh_health()
    rejected = registry.get(fs.module_id, fs.instance_id)
    assert rejected.health.value == "rejected"
    with pytest.raises(VadeError) as exc:
        registry.update_capabilities(fs, fingerprint="a" * 16)
    assert exc.value.code == "PERMISSION_DENIED"
    # Both incremental and full index rebuilds must keep the rejected slot out.
    second = manifest(module="com.example.other", instance="other", tool="other")
    registry.register(second, fingerprint="b" * 16, connection_id="new")
    assert registry.resolve_tool("read_file") is None
    registry.set_enabled(second.module_id, second.instance_id, False)
    assert not registry.tools()
    assert registry.get(fs.module_id, fs.instance_id) is rejected


def test_paired_without_manifest_is_not_a_capability_registration():
    registry = Registry()
    node = manifest()
    registry.restore_enrolled_module(node.module_id, node.instance_id, "a" * 16)
    with pytest.raises(VadeError) as exc:
        registry.update_capabilities(node, fingerprint="a" * 16)
    assert exc.value.code == "NOT_FOUND"
    assert not registry.tools()
