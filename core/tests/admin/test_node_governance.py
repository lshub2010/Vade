"""Explicit, device-only preview; a delivered preview never creates permission."""
import hashlib
import re

import pytest

from vade.admin.app import create_admin_app
from vade.errors import VadeError
from vade.identity.whitelist import Whitelist
from vade.registry.api import RegistryAPI
from vade.registry.table import Registry
from tests.registry.test_table import manifest

from .conftest import ORIGIN, bearer, client_for, login_browser, login_with_device, new_device

PUBLIC = bytes(range(32))
FP = hashlib.sha256(PUBLIC).hexdigest()[:16]
NAME = "com.example.fs"
ID = NAME + "#one"
NODES = "/admin/api/nodes"
NODE = NODES + "/" + NAME + "%23one"
PREVIEW = NODE + "/governance"


def pooled(instance="one", risk="low", *, maximum=3):
    return manifest(instance=instance, module=NAME, concurrency="pooled", max_concurrency=maximum, risk=risk)


@pytest.fixture
def service(ctx, tmp_path):
    closed = []
    ctx.whitelist = Whitelist(tmp_path / "identity" / "whitelist.json")
    ctx.whitelist.enroll_module(NAME, "one", PUBLIC)
    ctx.registry = Registry(close_connection=closed.append,
                            paired_fingerprint=ctx.whitelist.fingerprint_for,
                            persist_enabled=ctx.whitelist.set_module_enabled)
    ctx.registry.register(pooled(), fingerprint=FP, connection_id="original")
    ctx.registry_api = RegistryAPI(ctx.registry)
    return ctx, create_admin_app(ctx), closed


async def signed(client, ctx):
    device, key = new_device(ctx)
    return bearer((await login_with_device(client, ctx, device, key)).json()["access_token"])


@pytest.mark.asyncio
async def test_snapshot_compatibility_browser_boundary_and_heartbeat_stability(service):
    ctx, app, _ = service
    async with client_for(app) as client:
        headers = await signed(client, ctx)
        assert set((await client.get(NODES, headers=headers)).json()) == {"items"}
        assert set((await client.get(NODES + "?governance_v1=1", headers=headers)).json()) == {"items", "disabled_ids"}
        opted = await client.get(NODES + "?governance_v1=1&governance_v2=1", headers=headers)
        assert opted.json()["governance_v2"] is True
        response = await client.get(PREVIEW, headers=headers)
        assert response.status_code == 200, response.text
        draft = response.json()
        assert draft["id"] == ID and draft["enabled"] is True and draft["connected"] is True
        assert draft["module_node_ids"] == [ID]
        assert re.fullmatch('"node-v1-[a-f0-9]{32}"', draft["etag"])
        assert draft["impact"] == {"tool_count": 1, "tool_names": ["read_file"], "sessions_affected": None}
        assert draft["revocation"] == {"node_ids": [ID], "tool_count": 1, "tool_names": [NAME + "/read_file"]}
        assert draft["concurrency"] == {"declared": "pooled", "effective": "pooled", "options": ["pooled", "exclusive"]}
        assert draft["risks"] == [{"name": "read_file", "declared": "low", "effective": "low"}]
        assert not any(x in response.text for x in (PUBLIC.hex(), FP, "original", "manifest", "input_schema"))
        ctx.registry.touch(NAME, "one", rtt_ms=33, service_health="degraded")
        ctx.registry.register(manifest(module="com.example.other", tool="read_other"),
                              fingerprint="b" * 16, connection_id="unrelated")
        assert (await client.get(PREVIEW, headers=headers)).json() == draft
    async with client_for(app) as browser:
        browser.headers["origin"] = ORIGIN
        assert (await login_browser(browser, ctx)).status_code == 200
        assert (await browser.get(PREVIEW)).status_code == 403
        assert "governance_v2" not in (await browser.get(NODES + "?governance_v1=1&governance_v2=1")).json()


@pytest.mark.asyncio
async def test_reviewed_key_membership_disconnect_reconnect_and_shared_revocation(service):
    ctx, app, closed = service
    async with client_for(app) as client:
        headers = await signed(client, ctx)

        async def preview():
            response = await client.get(PREVIEW, headers=headers)
            assert response.status_code == 200, response.text
            return response.json()

        before = await preview()
        ctx.whitelist.enroll_module(NAME, "two", PUBLIC)
        second = await preview()
        assert second["etag"] != before["etag"] and second["revocation"]["node_ids"] == [ID, NAME + "#two"]
        for tag in ("", "*", "W/" + second["etag"], before["etag"]):
            edit = {**headers, "If-Match": tag}
            for action in ("disconnect", "revoke"):
                result = await client.post(NODE + "/" + action, json={}, headers=edit)
                assert result.status_code == 409 and "TOOL_CONFLICT" in result.text
            assert (await client.patch(NODE, headers=edit, json={"enabled": False})).status_code == 409
        assert not closed and len(ctx.whitelist.entries()) == 2
        edit = {**headers, "If-Match": second["etag"]}
        gone = await client.post(NODE + "/disconnect", headers=edit, json={})
        assert gone.status_code == 200 and gone.json()["audit_id"]
        assert closed == ["original"] and len(ctx.whitelist.entries()) == 2
        assert not (await preview())["connected"]
        ctx.registry.register(pooled(), fingerprint=FP, connection_id="fresh")
        ctx.registry.register(pooled("two", "medium"), fingerprint=FP, connection_id="other")
        assert (await client.post(NODE + "/revoke", headers=edit, json={})).status_code == 409
        third = await preview()
        assert third["module_node_ids"] == [ID, NAME + "#two"]
        assert third["concurrency"]["options"] == ["pooled"]
        assert third["risks"][0]["effective"] == "medium"
        final = await client.post(NODE + "/revoke", headers={**headers, "If-Match": third["etag"]}, json={})
        assert final.status_code == 200 and final.json()["audit_id"]
        assert sorted(final.json()["unbound"]) == [ID, NAME + "#two"]
        assert not ctx.whitelist.entries() and not ctx.registry.tools()
        assert set(closed) == {"original", "fresh", "other"}
        assert (await client.get(PREVIEW, headers=headers)).status_code == 403
        removed = [e["data"]["id"] for e in ctx.stream.replay("0") if e["type"] == "node.remove"]
        assert removed == [ID, NAME + "#two"]


@pytest.mark.asyncio
async def test_admission_override_has_effect_and_multi_field_patch_has_no_partial_failure(service):
    ctx, app, closed = service
    async with client_for(app) as client:
        signed_headers = await signed(client, ctx)

        async def read():
            return (await client.get(PREVIEW, headers=signed_headers)).json()

        initial = await read()
        edit = {**signed_headers, "If-Match": initial["etag"]}
        for payload in (
            {"enabled": False, "concurrency": "mirrored"},
            {"enabled": False, "risk": {"read_file": "high", "unregistered": "high"}},
            {"risk": {"read_file": "medium"}, "concurrency": "wrong"},
        ):
            assert (await client.patch(NODE, headers=edit, json=payload)).status_code in (400, 404, 409)
            assert await read() == initial
            assert not closed and not ctx.whitelist.entries()[0].module_disabled
        changed = await client.patch(NODE, headers=edit, json={"risk": {"read_file": "medium"},
                                                                 "concurrency": "exclusive"})
        assert changed.status_code == 200 and changed.json()["audit_id"]
        active = await read()
        assert active["concurrency"]["effective"] == "exclusive"
        assert ctx.registry.resolve_tool("read_file").effective_risk == "medium"
        assert not closed
        with pytest.raises(VadeError, match="admission"):
            ctx.registry.register(pooled("two"), fingerprint=FP, connection_id="two")
        assert (await client.patch(NODE, headers=edit, json={"enabled": False})).status_code == 409
        latest = {**signed_headers, "If-Match": active["etag"]}
        lower = await client.patch(NODE, headers=latest, json={"enabled": False, "risk": {"read_file": "low"}})
        assert lower.status_code == 403 and "RISK_DOWNGRADE_FORBIDDEN" in lower.text
        assert not closed and await read() == active
        assert (await client.patch(NODE, headers=latest, json={"concurrency": "pooled"})).status_code == 200
        assert ctx.registry.register(pooled("two"), fingerprint=FP, connection_id="two").accepted
        assert ctx.registry.get(NAME, "one").connection_id == "original"


def test_registration_respects_sibling_cap_and_does_not_turn_a_mirror_into_a_worker():
    registry = Registry()
    registry.register(pooled(maximum=1), fingerprint=FP, connection_id="one")
    with pytest.raises(VadeError, match="max_concurrency=1"):
        registry.register(pooled("two", maximum=3), fingerprint=FP, connection_id="two")
    with pytest.raises(VadeError, match="admission"):
        registry.register(manifest(instance="two", concurrency="mirrored", max_concurrency=3),
                          fingerprint=FP, connection_id="two")
    mirrored = Registry()
    row = manifest(instance="one", concurrency="mirrored", max_concurrency=2)
    mirrored.register(row, fingerprint=FP, connection_id="one")
    mirrored.patch_governance(NAME, "one", {"concurrency": "exclusive"})
    assert mirrored.get(NAME, "one").manifest.concurrency == "mirrored"
    with pytest.raises(VadeError):
        mirrored.patch_governance(NAME, "one", {"concurrency": "pooled"})
