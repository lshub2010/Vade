"""A real device-authenticated policy write reaches an IK peer on another loop."""
import asyncio

import pytest

from .test_ui_modules_ws import ROOT, live_core  # noqa: F401
from ..admin.conftest import PASSWORD, bearer, client_for
from ..admin.test_config_plane import items_of, token_for
from tests.integration.test_c3d_registration_chain import manifest_dict
from tests.session.helpers import wait_until
from vade.admin.app import create_admin_app
from vade.identity.store import load_or_create
from vade.registry.limit_delivery import MODULE_LIMITS, RECALL


@pytest.mark.parametrize("live_core", ["limits"], indirect=True)
@pytest.mark.asyncio
async def test_hot_limit_dispatch_requires_peer_and_subscription_without_fake_ack(live_core, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "sdk" / "python"))
    from vade_sdk import ModuleApp
    from vade_sdk.transport import Client, in_authenticated_config, in_live_config_grant

    app, _, url, base = live_core
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    for name in ("CORE_PUBLIC_KEY", "CORE_NOISE_FINGERPRINT", "CORE_TLS_FINGERPRINT", "CORE_FINGERPRINT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CORE_TLS_CA_FILE", str(base / "tls" / "server.crt"))
    name = "com.example.memory"
    identity = load_or_create(base / "subscriber")
    app.whitelist.enroll_module(name, "main", identity.public_key)
    ctx = app.admin
    ctx.setup.initialize(password=PASSWORD, loopback=True, ip="127.0.0.1")
    received = []

    class Subscriber(ModuleApp):
        def manifest(self):
            props = {wire: {"type": "integer", "minimum": low, "maximum": high}
                     for wire, low, high in MODULE_LIMITS.values()}
            return manifest_dict(module_id=name, instance_id="main",
                                 capabilities={"tools": [], "config": {"properties": props}})

    target = Subscriber(name, "1.0.0", instance_id="main", role="evolve")

    def on_config(revision, values):
        received.append((values, in_authenticated_config(target, revision, values), in_live_config_grant(target)))
        return False  # Even rejection has NO wire ACK: the endpoint must not say "accepted".

    target.on_config(on_config)
    target.on_event(lambda *args: None)
    target.subscribe_events(["session.turn", "session.closed"])
    client = await Client.connect(target, url, identity.secret_hex(), app.identity.public_key)
    try:
        assert (await client.request("module/register", target.manifest(), timeout=3))["accepted"]
        target._transport = client
        current = app.registry.get(name, "main")
        assert app._connections()[current.connection_id]._loop is not asyncio.get_running_loop()
        assert await wait_until(lambda: bool(received), timeout=3)
        assert set(received[-1][0]) == {"recall_k_max", "recall_unit_limit"}
        async with client_for(create_admin_app(ctx)) as admin:
            headers = bearer(await token_for(admin, ctx))

            async def edit(key, value):
                items = items_of((await admin.get("/admin/api/config", headers=headers)).json())
                response = await admin.put("/admin/api/config",
                                           headers={**headers, "If-Match": items[key]["etag"]},
                                           json={"key": key, "value": value})
                assert response.status_code == 200, response.text
                return response.json()

            # No event grant. The session policy is stored, not delivered.
            assert (await edit("evolve.flush_min_turns", 11))["delivery"] == "not_sent"
            assert (await edit("memory.recall_k_max", 9))["delivery"] == "sent_unconfirmed"
            assert await wait_until(lambda: len(received) == 2, timeout=3)
            assert received[-1] == ({"recall_k_max": 9, "recall_unit_limit": 800}, True, False)
            await target._start_event_delivery()
            assert target._granted_topics == frozenset({"session.turn", "session.closed"})
            for key, value in (("evolve.daily_token_budget", 123_456), ("evolve.daily_budget_skills", 2),
                               ("evolve.session_budget_skills", 0), ("evolve.session_char_limit", 1_000),
                               ("evolve.flush_min_turns", 13), ("memory.recall_token_limit", 444)):
                before = len(received)
                response = await edit(key, value)
                assert response["delivery"] == "sent_unconfirmed"
                assert response["applied"] and response["needs_restart"] is False
                assert await wait_until(lambda: len(received) > before, timeout=3)
                values, live, grant = received[-1]
                assert live and grant
                assert values[MODULE_LIMITS[key][0]] == value
                assert len(values) == (2 if key in RECALL else 5)
            monkeypatch.delenv("VADE_MEMORY_POLICY_PEER")
            before = len(received)
            result = await edit("evolve.session_char_limit", 1_100)
            assert not result["applied"] and result["needs_restart"]
            assert result["delivery"] == "not_sent" and len(received) == before
    finally:
        target._transport = None
        await target._stop_event_delivery()
        await client.close()
