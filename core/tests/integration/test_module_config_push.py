"""RFC-0018 end of the wire: registration pushes `module/config` exactly once.

The unit tests in `registry/test_config_push.py` prove the filter. These prove
the wiring: `register_module` is what actually schedules the notification, and a
module that declared nothing must receive nothing.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from vade.app import App
from vade.config import load_config
from vade.registry.table import Registry


def _manifest(config: dict | None = None) -> dict:
    caps: dict = {
        "tools": [
            {
                "name": "ping",
                "description": "ping",
                "input_schema": {"type": "object", "properties": {}},
                "risk": "low",
                "timeout_ms": 1000,
                "idempotent": True,
            }
        ]
    }
    if config is not None:
        caps["config"] = {"properties": config}
    return {
        "module_id": "com.example.cfgmod",
        "instance_id": "main",
        "version": "1.0.0",
        "protocol": "vade/v1",
        "capabilities": caps,
        "limits": {"max_concurrency": 1, "max_payload": 65519},
    }


class FakeConnection:
    """Records notifications; the only thing `push_module_config` uses."""

    def __init__(self, device_id: str = "com.example.cfgmod#main") -> None:
        self.device_id = device_id
        self.connection_id = "conn-1"
        self.auth_mode = None
        self.notifications: list[tuple[str, dict]] = []

    async def notify(self, method, params=None):
        self.notifications.append((method, dict(params or {})))


class FakeWhitelist:
    def __init__(self, names: set[str]) -> None:
        self._names = names

    def devices_for_fingerprint(self, fingerprint: str):
        return set(self._names)


def _app(values: dict) -> App:
    app = App(load_config(environ={}))
    app.registry = Registry()
    app.whitelist = FakeWhitelist({"com.example.cfgmod#main"})
    app.module_config_source = lambda module_id: values if module_id == "com.example.cfgmod" else {}
    return app


def _app_from_toml(toml_path) -> App:
    """The production path: no injected source, values come from C-18 `[modules]`."""
    app = App(load_config(toml_path=toml_path, environ={}))
    app.registry = Registry()
    app.whitelist = FakeWhitelist({"com.example.cfgmod#main"})
    return app


async def _register(app: App, connection, manifest):
    # `_peer_fingerprint` reads the transport identity; the fake connection
    # carries the paired name, which is what the whitelist check needs.
    app._peer_fingerprint = lambda conn: "fp-test"
    result = app.register_module(connection, manifest)
    await asyncio.sleep(0)  # let the scheduled push run
    await asyncio.sleep(0)
    return result


def test_a_module_that_declares_no_config_receives_nothing():
    async def scenario():
        app = _app({"evolve_llm_model": "m"})
        connection = FakeConnection()
        await _register(app, connection, _manifest())
        assert connection.notifications == []

    asyncio.run(scenario())


def test_declared_keys_are_pushed_once_with_a_revision():
    async def scenario():
        app = _app({"evolve_llm_model": "vendor-small", "not_declared": "x"})
        connection = FakeConnection()
        await _register(
            app, connection, _manifest({"evolve_llm_model": {"type": "string"}})
        )
        assert len(connection.notifications) == 1
        method, params = connection.notifications[0]
        assert method == "module/config"
        assert params == {"revision": 1, "values": {"evolve_llm_model": "vendor-small"}}

    asyncio.run(scenario())


def test_a_reconnect_resends_the_same_revision():
    """A reconnect must not reset runtime state the module already applied."""
    async def scenario():
        app = _app({"evolve_llm_model": "vendor-small"})
        manifest = _manifest({"evolve_llm_model": {"type": "string"}})
        first, second = FakeConnection(), FakeConnection()
        await _register(app, first, manifest)
        await _register(app, second, manifest)
        assert first.notifications[0][1]["revision"] == 1
        assert second.notifications[0][1]["revision"] == 1

    asyncio.run(scenario())


def test_a_changed_value_bumps_the_revision_and_reverting_bumps_again():
    """A reconnect reuses its revision; a new value must never be dropped.

    The module ignores `revision <= config_revision`, so resending revision 1
    with a new value is invisible. Values are the bump trigger, not the number
    of registrations.
    """
    async def scenario():
        configured = {"evolve_llm_model": "vendor-small"}
        app = _app(configured)
        manifest = _manifest({"evolve_llm_model": {"type": "string"}})

        first = FakeConnection()
        await _register(app, first, manifest)
        assert first.notifications[0][1] == {
            "revision": 1,
            "values": {"evolve_llm_model": "vendor-small"},
        }

        # A reconnect with unchanged values keeps the revision.
        second = FakeConnection()
        await _register(app, second, manifest)
        assert second.notifications[0][1]["revision"] == 1

        configured["evolve_llm_model"] = "vendor-large"
        third = FakeConnection()
        await _register(app, third, manifest)
        assert third.notifications[0][1] == {
            "revision": 2,
            "values": {"evolve_llm_model": "vendor-large"},
        }

        # Reverting is a change too: monotonic, never back to 1.
        configured["evolve_llm_model"] = "vendor-small"
        fourth = FakeConnection()
        await _register(app, fourth, manifest)
        assert fourth.notifications[0][1] == {
            "revision": 3,
            "values": {"evolve_llm_model": "vendor-small"},
        }

    asyncio.run(scenario())


def test_a_pending_push_task_is_held_then_released():
    """asyncio keeps only a weak ref; the app must hold the task until it ends."""
    async def scenario():
        app = _app({"evolve_llm_model": "vendor-small"})
        connection = FakeConnection()
        manifest = _manifest({"evolve_llm_model": {"type": "string"}})
        app._peer_fingerprint = lambda conn: "fp-test"
        app.register_module(connection, manifest)
        assert len(app._config_tasks) == 1  # strong ref while pending
        for _ in range(3):
            await asyncio.sleep(0)
        assert app._config_tasks == set()  # done callback dropped it
        assert len(connection.notifications) == 1

    asyncio.run(scenario())


def test_a_secret_looking_key_is_rejected_and_audited_not_sent():
    async def scenario():
        recorded: list[dict] = []

        class Writer:
            def record(self, event):
                recorded.append(dict(event))
                return "id"

        app = _app({"upstream_api_key": "sk-live-x"})
        app.audit_writer = Writer()
        connection = FakeConnection()
        await _register(
            app, connection, _manifest({"upstream_api_key": {"type": "string"}})
        )
        assert connection.notifications == []
        assert [row["extra"]["reason"] for row in recorded] == ["secret_key"]
        assert recorded[0]["kind"] == "module.config_rejected"

    asyncio.run(scenario())


# ------------------------------------------------------- C-18 [modules] source
# The production path: nothing injected, the values live in `core.toml`. Before
# C-18 1.2.0 `module_config()` could only answer `{}`, so every push returned
# early and the whole channel was dead in a real deployment (A9 unreachable).

CONFIGURED_TOML = """\
[modules."com.example.cfgmod"]
evolve_llm_model = "vendor-small"
not_declared = "dropped"
"""


def _write_toml(tmp_path):
    toml = tmp_path / "core.toml"
    toml.write_text(CONFIGURED_TOML, encoding="utf-8")
    return toml


def test_module_config_reads_the_c18_modules_table(tmp_path):
    app = _app_from_toml(_write_toml(tmp_path))
    assert app.module_config("com.example.cfgmod") == {
        "evolve_llm_model": "vendor-small",
        "not_declared": "dropped",
    }
    # A module with no table gets nothing: absent must never become an error.
    assert app.module_config("com.example.other") == {}


def test_a_real_core_toml_pushes_module_config_on_registration(tmp_path):
    app = _app_from_toml(_write_toml(tmp_path))
    connection = FakeConnection()
    await_result = asyncio.run(
        _register(app, connection, _manifest({"evolve_llm_model": {"type": "string"}}))
    )
    assert await_result["accepted"] is True
    assert len(connection.notifications) == 1
    method, params = connection.notifications[0]
    assert method == "module/config"
    # The undeclared key is filtered out, exactly as with an injected source.
    assert params == {"revision": 1, "values": {"evolve_llm_model": "vendor-small"}}
