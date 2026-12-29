"""C-08: invitations are bounded topology projections and never principals."""
import hashlib
import json

import pytest

from vade.admin.app import create_admin_app
from vade.app import App
from vade.config import load_config
from vade.identity.pairing import PairingStore
from vade.registry.table import Registry

from .conftest import bearer, client_for, login_browser, login_with_device, new_device
from .test_admin_api import _manifest

MODULE = "com.example.memory"
SLOT = MODULE + "#main"
PATH = "/admin/api/nodes/" + MODULE + "%23main"
INVITES = "/admin/api/invites"
REQUEST = {"module_id": MODULE, "instance_id": "main", "ttl": 60}


@pytest.fixture
def slots(ctx, tmp_path):
    now = [1_800_000_000.0]
    ctx.pairing.close()
    ctx.pairing = PairingStore(tmp_path / "test-pairing.db", core_public_key=bytes(range(32)),
                               clock=lambda: now[0])
    ctx.registry = Registry(clock=lambda: now[0])
    try:
        yield ctx, now
    finally:
        ctx.pairing.close()


@pytest.mark.asyncio
async def test_invitation_projection_and_lifecycle(slots):
    ctx, now = slots
    registry_events = []
    ctx.registry.add_listener(registry_events.append)
    device, signing_key = new_device(ctx)
    async with client_for(create_admin_app(ctx)) as admin:
        headers = bearer((await login_with_device(admin, ctx, device, signing_key)).json()["access_token"])

        async def new():
            response = await admin.post(INVITES, json=REQUEST, headers=headers)
            assert response.status_code == 200, response.text
            invitation = response.json()
            assert invitation["node_id"] == SLOT and invitation["expires_at"] == now[0] + 60
            return invitation

        invitation = await new()
        node = (await admin.get(PATH, headers=headers)).json()
        assert node["state"] == "pending" and node["kind"] == "module"
        assert not node["capabilities"] and not node["tool_names"] and not node["revoked"]
        snapshot = await admin.get("/admin/api/nodes?governance_v1=1", headers=headers)
        assert snapshot.json() == {"items": [node], "disabled_ids": []}
        assert (await admin.get("/admin/api/nodes", headers=headers)).json() == {"items": [node]}
        assert not ctx.registry.snapshot() and not ctx.registry.get(MODULE, "main")
        assert not ctx.registry.tools() and not ctx.registry.revision()
        assert (await admin.patch(PATH, headers=headers, json={"enabled": False})).status_code == 404
        for action in ("revoke", "disconnect"):
            assert (await admin.post(PATH + "/" + action, headers=headers)).status_code == 404
        assert (await admin.delete(INVITES + "/" + invitation["invite_id"], headers=headers)).status_code == 200
        assert (await admin.get(PATH, headers=headers)).status_code == 404
        second = await new()
        now[0] += 60
        assert (await admin.get(PATH, headers=headers)).status_code == 404
        assert ctx.pairing.sweep_expired() == 1
        third = await new()
        assert [item["invite_id"] for item in ctx.pairing.admin_invitations()] == [third["invite_id"]]
        assert (await admin.delete(INVITES + "/" + second["invite_id"], headers=headers)).status_code == 404
        assert (await admin.get(PATH, headers=headers)).status_code == 200
        events = ctx.stream.replay("0")
        assert [e["type"] for e in events] == ["node.upsert", "node.remove"] * 2 + ["node.upsert"]
        assert not registry_events
        dump = json.dumps(events, ensure_ascii=False)
        for row in (invitation, second, third):
            assert row["pair_code"] not in dump and row["invite_id"] not in dump


@pytest.mark.asyncio
async def test_only_valid_module_invites_create_slots_and_live_records_win(slots):
    ctx, _ = slots
    ctx.registry.register(_manifest(), fingerprint="a" * 16, connection_id="existing")
    device, key = new_device(ctx)
    async with client_for(create_admin_app(ctx)) as admin:
        headers = bearer((await login_with_device(admin, ctx, device, key)).json()["access_token"])
        for bad in ("", "a_b", " main", "a" * 33, "1#other", None, 1, True):
            response = await admin.post(INVITES, json={**REQUEST, "instance_id": bad}, headers=headers)
            assert response.status_code == 400
        assert (await admin.post(INVITES, json={**REQUEST, "purpose": "browser"}, headers=headers)).status_code == 400
        assert (await admin.post(INVITES, json={"purpose": "browser"}, headers=headers)).json()["node_id"] is None
        row = await admin.post(INVITES, json={"module_id": "com.example.fs", "instance_id": "fs-01"},
                               headers=headers)
        assert row.status_code == 200
        [node] = (await admin.get("/admin/api/nodes", headers=headers)).json()["items"]
        assert node["state"] == "online" and node["tool_count"] == 1
        assert (await admin.delete(INVITES + "/" + row.json()["invite_id"], headers=headers)).status_code == 200
        assert not ctx.stream.replay("0")
        assert ctx.registry.get("com.example.fs", "fs-01").connection_id == "existing"


@pytest.mark.asyncio
async def test_unbound_legacy_alias_retires_before_new_node_and_restores_offline(tmp_path):
    cfg = load_config(cli={"core.data_dir": str(tmp_path), "core.listen": "127.0.0.1:0"})
    app = App(cfg)
    await app.startup()
    key = bytes(range(32))
    fp = hashlib.sha256(key).hexdigest()[:16]
    changes = []
    try:
        app.registry.add_slot_listener(lambda record, visible: changes.append((record.node_id, visible)))
        app.pairing.create("module", MODULE)
        attempt = app.pairing.begin_module(MODULE, "127.0.0.1")
        app.pairing.finish_module(attempt, fp, lambda: app.registry.enroll_if_allowed(
            MODULE, "main", fp, lambda: app.whitelist.enroll_module(MODULE, "main", key)), instance_id="main")
        assert changes == [(MODULE + "#pending", True), (MODULE + "#pending", False), (SLOT, True)]
        assert not app.registry.tools() and app.registry.get(MODULE, "main").manifest is None
        app.pairing.create("module", "com.example.temporary", instance_id="temp")
    finally:
        await app.shutdown()
    restarted = App(cfg)
    await restarted.startup()
    try:
        [record] = restarted.registry.administrative_snapshot()
        assert record.node_id == SLOT and record.health.value == "offline"
        assert record.manifest is None and not record.connection_id and not restarted.registry.tools()
        assert record.fingerprint == fp
    finally:
        await restarted.shutdown()


@pytest.mark.asyncio
async def test_device_inventory_is_bounded_to_admin_handles_and_survives_browser_restart(slots, tmp_path):
    ctx, now = slots
    app = create_admin_app(ctx)
    device, key = new_device(ctx)
    async with client_for(app) as admin, client_for(app) as browser:
        browser.headers["Sec-Fetch-Site"] = "same-origin"
        assert (await browser.get(INVITES)).status_code == 401
        assert (await login_browser(browser, ctx)).status_code == 200
        assert (await browser.get(INVITES)).status_code == 403
        headers = bearer((await login_with_device(admin, ctx, device, key)).json()["access_token"])
        ctx.pairing.create("browser")  # CLI-owned, not manageable from this API
        module = (await admin.post(INVITES, json=REQUEST, headers=headers)).json()
        code = (await admin.post(INVITES, json={"purpose": "browser", "ttl": 120}, headers=headers)).json()

        def public(invite):
            return {k: invite[k] for k in ("invite_id", "purpose", "node_id", "expires_at")}

        result = await admin.get(INVITES, headers=headers)
        assert result.json() == {"items": [public(module), public(code)]}
        assert "no-store" in result.headers["cache-control"]
        assert (await browser.delete(INVITES + "/" + code["invite_id"])).status_code == 403
        ctx.pairing.close()
        ctx.pairing = PairingStore(tmp_path / "test-pairing.db", core_public_key=bytes(range(32)),
                                   clock=lambda: now[0])
        assert (await admin.get(INVITES, headers=headers)).json() == {"items": [public(code)]}
        path = INVITES + "/" + code["invite_id"]
        assert (await admin.delete(path, headers=headers)).status_code == 200
        assert (await admin.delete(path, headers=headers)).status_code == 404
        assert (await admin.get(INVITES, headers=headers)).json() == {"items": []}


@pytest.mark.asyncio
async def test_consumed_and_expired_invites_retire_without_revoking_replacements(slots):
    ctx, now = slots
    device, key = new_device(ctx)
    async with client_for(create_admin_app(ctx)) as admin:
        headers = bearer((await login_with_device(admin, ctx, device, key)).json()["access_token"])

        async def issue():
            return (await admin.post(INVITES, json={"purpose": "browser", "ttl": 30}, headers=headers)).json()

        used, expired = await issue(), await issue()
        ctx.pairing.consume(used["pair_code"], "browser", ip="127.0.0.1")
        assert len((await admin.get(INVITES, headers=headers)).json()["items"]) == 1
        now[0] += 30
        assert (await admin.get(INVITES, headers=headers)).json() == {"items": []}
        replacement = await issue()
        for previous in (used, expired):
            assert (await admin.delete(INVITES + "/" + previous["invite_id"], headers=headers)).status_code == 404
        [active] = (await admin.get(INVITES, headers=headers)).json()["items"]
        assert active["invite_id"] == replacement["invite_id"]


def test_upgrade_keeps_old_codes_private_and_redeemable(tmp_path):
    import sqlite3

    db = tmp_path / "older.db"
    before = PairingStore(db)
    old = before.create("browser")
    before.close()
    with sqlite3.connect(db) as conn:
        conn.execute("DROP INDEX idx_admin_invites")
        conn.execute("ALTER TABLE pair_codes DROP COLUMN admin_invite_id")
    conn.close()
    after = PairingStore(db)
    try:
        assert after.admin_invitations() == []
        after.consume(old, "browser", ip="127.0.0.1")
        assert not after.active_refs()
    finally:
        after.close()
