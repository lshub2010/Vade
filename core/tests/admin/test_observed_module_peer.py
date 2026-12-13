"""AC-18: a registered module's immediate WS peer is an admin-only observation."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from vade.admin.app import create_admin_app
from vade.admin.views import ModulePeers, NODE_FIELDS, sanitize_endpoint
from vade.registry.api import RegistryAPI
from vade.registry.table import Registry
from vade.transport.server import _socket_peer

from .conftest import ORIGIN, client_for, login_browser
from .test_node_contracts import NODE_ID, NODE_PATH, _manifest, _upserts

FP = "a" * 16
KEY = ("com.example.fs", "fs-01")
PEER = "wss://127.0.0.1:47982"


def _link(connection_id="first", peer=PEER):
    return SimpleNamespace(
        connection_id=connection_id, auth_mode="module_key", device_id=NODE_ID,
        browser_session=False, crypto=SimpleNamespace(remote_fingerprint=FP), _admin_peer=peer,
    )


def _owner(links):
    return SimpleNamespace(
        registry=Registry(clock=lambda: 123.0), _connections=lambda: links,
        _paired_fingerprint=lambda *key: FP if key == KEY else None,
    )


def _register(app, connection_id="first", **changes):
    app.registry.register(_manifest(tools=()), fingerprint=FP, connection_id=connection_id, **changes)
    return app.registry.get(*KEY)


def test_only_numeric_socket_address_is_used_and_ipv6_stays_bracketed():
    scope = {
        "client": ("2001:0db8:0::1", 42300), "scheme": "wss",
        "headers": [(b"x-forwarded-for", b"203.0.113.77"), (b"host", b"ignored")],
        "path": "/ws", "query_string": b"endpoint=ignored",
    }
    assert _socket_peer(scope) == "wss://[2001:db8::1]:42300"
    assert _socket_peer({"scheme": "ws", "client": ["127.0.0.1", 1100]}) == "ws://127.0.0.1:1100"
    assert sanitize_endpoint("wss://unused@[2001:db8::1]:42300/ws?key=ignored") == _socket_peer(scope)
    assert sanitize_endpoint("wss://[::1]:invalid") is None
    assert _socket_peer(dict(scope, scheme="https")) is None


@pytest.mark.parametrize("client", [
    None, ("127.0.0.1",), ("not-an-ip", 443), ("::1%en0", 443), ("0.0.0.0", 1),
    ("ff02::1", 444), ("127.0.0.1", True), ("127.0.0.1", "443"), ("127.0.0.1", 0),
    ("127.0.0.1", 65536), ("127.0.0.1/ignored", 443),
])
def test_unusable_peer_stays_absent(client):
    assert _socket_peer({"scheme": "wss", "client": client}) is None


def test_only_admin_projection_observes_the_last_peer(ctx):
    async def scenario():
        links = {"first": _link()}
        owner = _owner(links)
        ctx._app = owner
        ctx.registry = owner.registry
        ctx.registry_api = RegistryAPI(ctx.registry)
        statuses = []
        ctx.registry.add_listener(statuses.append)
        http = create_admin_app(ctx)
        record = _register(owner)
        assert record.endpoint is None
        assert ctx.registry_api.snapshot_for_admin()[0]["endpoint"] is None
        async with client_for(http) as client:
            headers = {"Origin": ORIGIN}
            for path in (NODE_PATH, "/admin/api/nodes", "/admin/api/stream"):
                denied = await client.get(path, headers=headers)
                assert denied.status_code == 401 and PEER not in denied.text
            assert (await login_browser(client, ctx)).status_code == 200
            for state in ("online", "offline"):
                if state == "offline":
                    links.clear()
                    # A concurrent GET between _forget and mark_disconnected
                    # may not erase the last observed peer.
                    assert ctx._module_peers.endpoint(owner, record) is None
                    ctx.registry.mark_disconnected(*KEY, connection_id="first")
                node = (await client.get(NODE_PATH, headers=headers)).json()
                assert set(node) == set(NODE_FIELDS)
                assert node["state"] == state and node["endpoint"] == PEER
                assert (await client.get("/admin/api/nodes", headers=headers)).json()["items"] == [node]
                assert _upserts(ctx)[-1]["data"]["node"] == node
                assert owner.registry.get(*KEY).endpoint is None
            assert [row["online"] for row in statuses] == [True, False]
            assert all(set(row) == {"module_id", "instance_id", "online", "version"} for row in statuses)
            assert PEER not in repr(statuses)
            audit = await client.get("/admin/api/audit", headers=headers)
            assert audit.status_code == 200 and audit.json()["items"] and PEER not in audit.text
            owner.registry.revoke_fingerprint(FP)
            assert _upserts(ctx)[-1]["data"]["node"]["endpoint"] is None
            assert (await client.get(NODE_PATH, headers=headers)).json()["endpoint"] is None

    asyncio.run(scenario())


def test_shared_key_and_tied_timestamps_do_not_let_stale_close_overwrite_replacement():
    newer = "wss://127.0.0.1:55545"
    app = _owner({"first": _link(), "second": _link("second", newer)})
    peers = ModulePeers()
    old = _register(app)
    assert peers.endpoint(app, old) == PEER
    current = _register(app, "second")
    assert old.connected_at == current.connected_at
    assert peers.endpoint(app, current) == newer
    app.registry.mark_disconnected(*KEY, connection_id="first")
    assert peers.endpoint(app, old) is None
    assert peers.endpoint(app, app.registry.get(*KEY)) == newer
    app.registry.mark_disconnected(*KEY, connection_id="second")
    offline = app.registry.get(*KEY)
    assert peers.endpoint(app, current) is None
    assert peers.endpoint(app, offline) == newer
    app._paired_fingerprint = lambda *key: None
    assert peers.endpoint(app, offline) is None


@pytest.mark.parametrize("invalid", [
    {"auth_mode": "device_key"}, {"device_id": "com.example.fs#other"}, {"crypto": None},
    {"crypto": SimpleNamespace(remote_fingerprint="b" * 16)}, {"browser_session": True},
    {"connection_id": "first"}, {"_admin_peer": "wss://127.0.0.1:443/path?param=ignored"},
    {"_admin_peer": None},
])
def test_unverified_replacement_cannot_inherit_an_old_address(invalid):
    other = _link("second")
    vars(other).update(invalid)
    app = _owner({"first": _link(), "second": other})
    peers = ModulePeers()
    assert peers.endpoint(app, _register(app)) == PEER
    assert peers.endpoint(app, _register(app, "second")) is None
    app.registry.mark_disconnected(*KEY, connection_id="second")
    assert peers.endpoint(app, app.registry.get(*KEY)) is None


def test_ui_device_and_missing_trust_source_never_qualify():
    app = _owner({"first": _link()})
    peers = ModulePeers()
    assert peers.endpoint(app, _register(app, kind="device")) is None
    assert peers.endpoint(app, _register(app, auth_mode="browser_session")) is None
    app.registry.register(replace(_manifest(tools=()), role="ui"), fingerprint=FP, connection_id="first")
    assert peers.endpoint(app, app.registry.get(*KEY)) is None
    app._paired_fingerprint = None
    assert peers.endpoint(app, _register(app)) is None
