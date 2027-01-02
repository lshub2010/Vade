"""AC-20 with the normal SDK, a device-signed admin session and a live UI.

Only the deployment operator can start a fresh module after drain. In this
test the explicit fixture start plays that role. The Core never starts it.
"""
import asyncio
import json
import ssl

import httpx
import pytest
from websockets.asyncio.client import connect

from .test_ui_modules_ws import ROOT, live_core  # noqa: F401
from ..admin.conftest import PASSWORD, bearer, client_for, login_with_device, new_device
from tests.session.helpers import wait_until
from vade.admin.app import create_admin_app
from vade.identity.whitelist import Whitelist
from vade.llm.base import Delta, ToolCallDelta
from vade.llm.mock import MockLLMProvider


@pytest.mark.parametrize("live_core,explicit", [("wss", False), ("governed", True)], indirect=["live_core"])
@pytest.mark.asyncio
async def test_disable_hides_the_next_tool_then_fresh_ik_restores_it(live_core, explicit, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "sdk" / "python"))
    from vade_sdk import ModuleApp, ToolSpec
    from vade_sdk.transport import serve

    core, origin, url, base = live_core
    cert = base / "tls" / "server.crt"
    context = ssl.create_default_context(cafile=str(cert))
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    for name in ("CORE_PUBLIC_KEY", "CORE_NOISE_FINGERPRINT", "CORE_TLS_FINGERPRINT", "CORE_FINGERPRINT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CORE_TLS_CA_FILE", str(cert))
    monkeypatch.setenv("VADE_DATA_DIR", str(base / "sdk"))
    monkeypatch.setenv("MODULE_KEY_PATH", str(base / "sdk" / "module.key"))
    module_id = "com.example.local"
    node_id = module_id + "#main"
    called, modules = [], []

    def reading() -> str:
        called.append(True)
        return "fixture"

    async def operator_start(code=None):
        module = ModuleApp(module_id, "1.0.0", instance_id="main")
        module.add_tool(ToolSpec("reading", reading, "Read a local synthetic value"))
        task = asyncio.create_task(serve(module, url, pair_code=code))
        modules.append((module, task))
        assert await wait_until(lambda: module._transport is not None or task.done(), timeout=8)
        assert not task.done()
        return core.registry.get(module_id, "main").connection_id

    def invoke(name):
        return [Delta(tool_calls=(ToolCallDelta(index=0, id=name, name="local__reading", arguments="{}"),))]

    provider = core.loop.llm = MockLLMProvider([
        invoke("before"), [Delta(text="one")], [Delta(text="two")],
        [Delta(text="three")], invoke("restored"), [Delta(text="four")],
    ])
    ctx = core.admin
    ctx.setup.initialize(password=PASSWORD, loopback=True, ip="127.0.0.1")
    dev, key = new_device(ctx)
    try:
        async with client_for(create_admin_app(ctx)) as admin:
            credentials = bearer((await login_with_device(admin, ctx, dev, key)).json()["access_token"])
            invite = await admin.post("/admin/api/invites", headers=credentials,
                                      json={"purpose": "module", "module_id": module_id, "instance_id": "main"})
            assert invite.status_code == 200
            assert invite.json()["node_id"] == node_id
            assert core.registry.get(module_id, "main") is None
            pending = await admin.get("/admin/api/nodes?governance_v1=1", headers=credentials)
            [slot] = [row for row in pending.json()["items"] if row["module_id"] == module_id]
            assert slot["id"] == node_id and slot["state"] == "pending"
            assert not slot["capabilities"] and not slot["tool_count"] and not slot["revoked"]
            original = await operator_start(invite.json()["pair_code"])
            live = await admin.get("/admin/api/nodes?governance_v1=1", headers=credentials)
            [row] = [row for row in live.json()["items"] if row["module_id"] == module_id]
            assert row["id"] == node_id and row["state"] == "online" and row["tool_count"] == 1
            chain = [event for event in ctx.stream.replay("0") if event["data"]["id"] == node_id]
            assert {e["type"] for e in chain} == {"node.upsert"}
            assert [e["data"]["node"]["state"] for e in chain][:3] == ["pending", "offline", "online"]
            assert invite.json()["pair_code"] not in json.dumps(chain, ensure_ascii=False)

            async def toggle(enabled):
                node_path = "/admin/api/nodes/com.example.local%23main"
                preview = await admin.get(node_path + "/governance", headers=credentials)
                assert preview.status_code == 200
                reviewed = preview.json()
                assert reviewed["module_node_ids"] == reviewed["revocation"]["node_ids"] == [node_id]
                assert reviewed["impact"]["tool_names"] == ["reading"]
                assert reviewed["risks"] == [{"name": "reading", "declared": "low",
                                               "effective": "low" if explicit else "high"}]
                assert reviewed["enabled"] is not enabled
                response = await admin.patch("/admin/api/nodes/com.example.local%23main",
                                             headers={**credentials, "If-Match": reviewed["etag"]},
                                             json={"enabled": enabled})
                assert response.status_code == 200, response.text
                assert response.json()["id"] == node_id
                [entry] = Whitelist(base / "identity" / "whitelist.json").entries()
                assert entry.module_disabled is not enabled
                if not enabled:
                    assert response.json()["impact"]["tool_names"] == ["reading"]
                listing = await admin.get("/admin/api/nodes?governance_v1=1", headers=credentials)
                assert listing.json()["disabled_ids"] == ([] if enabled else [node_id])
                [node] = [n for n in listing.json()["items"] if n["id"] == node_id]
                assert node["state"] == "offline"

            async with httpx.AsyncClient(trust_env=False, verify=context) as http:
                pair = await http.post(origin + "/ui/session", headers={"Origin": origin},
                                       json={"pair_code": core.pairing.create("browser")})
            assert pair.status_code == 200
            headers = {"Cookie": "__Host-ac_ui=" + pair.cookies["__Host-ac_ui"]}
            async with connect(url, origin=origin, additional_headers=headers, ssl=context) as ui:
                approvals = {}

                async def receive():
                    packet = json.loads(await asyncio.wait_for(ui.recv(), timeout=5))
                    event = packet.get("params", {})
                    if event.get("type") == "turn.approval_required":
                        payload = event["payload"]
                        approvals[payload["turn_id"]] = payload
                    return packet

                async def rpc(tag, method, **params):
                    params["csrf"] = pair.cookies["__Host-ac_csrf"]
                    await ui.send(json.dumps({"jsonrpc": "2.0", "id": tag, "method": method, "params": params}))
                    while True:
                        packet = await receive()
                        if packet.get("id") == tag:
                            return packet["result"]

                sid = (await rpc(1, "ui/attach", session_id=None))["session_id"]

                async def turn(tag, call_count, visible):
                    previous = len(called)
                    result = await rpc(tag, "ui/submit", session_id=sid, client_msg_id=f"check-{tag}",
                                       content=[{"type": "text", "text": "read local fixture"}])
                    assert "turn_id" in result
                    if visible and not explicit:
                        # No execution until the normal signed admin route
                        # resolves this exact request. Run it on the Core
                        # event loop, as in the production dual listener.
                        async with asyncio.timeout(8):
                            while result["turn_id"] not in approvals:
                                await receive()
                        pending = approvals.pop(result["turn_id"])
                        assert len(called) == previous and pending["args"] == {}
                        assert pending["risk"] == "high" and pending["tool"] == module_id + "/reading"
                        assert pending["session_id"] == sid

                        async def approve():
                            answer = await admin.post("/admin/api/approvals/decide", headers=credentials, json={
                                "request_id": pending["request_id"], "decision": "approve", "scope": "once",
                            })
                            assert answer.status_code == 200 and answer.json()["ok"] is True

                        decision = asyncio.run_coroutine_threadsafe(approve(), core._test_data_loop)
                        await asyncio.wrap_future(decision)
                    assert await wait_until(lambda: len(provider.calls) == call_count, timeout=5)
                    names = [tool["function"]["name"] for tool in provider.calls[-1]["tools"]]
                    assert ("local__reading" in names) is visible

                await turn(2, 2, True)
                assert called == [True]
                await toggle(False)
                await turn(3, 3, False)
                module, stopped = modules[0]
                assert await asyncio.wait_for(stopped, timeout=6) == 0
                assert module.draining and module._transport is None
                await toggle(True)
                # No process supervisor is configured. A PATCH must not fake
                # availability, reconnect or grant access to a stale socket.
                await turn(4, 4, False)
                assert not core.registry.get(module_id, "main").connection_id
                assert await operator_start() != original
                await turn(5, 6, True)
                assert called == [True, True]
    finally:
        for module, task in modules:
            if module._stopped:
                module._stopped.set()
            if not task.done():
                await asyncio.wait_for(task, timeout=7)
