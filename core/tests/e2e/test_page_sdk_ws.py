"""C-19 page reads on real WSS: device admin invite, XXpsk3/IK and a separate UI."""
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
from vade.registry.uipage import page_digest


@pytest.mark.parametrize("live_core", ["wss"], indirect=True)
@pytest.mark.parametrize("dynamic", [False, True])
@pytest.mark.asyncio
async def test_sdk_declared_pages_via_real_paired_browser(live_core, monkeypatch, dynamic):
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
    module_id = "com.example.dashboard"
    ctx = core.admin
    ctx.setup.initialize(password=PASSWORD, loopback=True, ip="127.0.0.1")
    dev, key = new_device(ctx)
    async with client_for(create_admin_app(ctx)) as admin:
        credentials = bearer((await login_with_device(admin, ctx, dev, key)).json()["access_token"])
        invite = await admin.post("/admin/api/invites", headers=credentials,
                                  json={"purpose": "module", "module_id": module_id, "instance_id": "main"})
        assert invite.status_code == 200
    body = {"type": "column", "children": [
        {"type": "text", "data_ref": "page.state.status"} if dynamic else
        {"type": "text", "props": {"text": "本地测试"}}
    ]}
    target = {"module_id": module_id, "instance_id": "main", "page_id": "summary"}
    page = {"id": "summary", "title": "概览", "version": 1,
            "schema": {"ref": {"page_id": "summary", "sha256": page_digest(body)}} if dynamic else body}
    app = ModuleApp(module_id, "1.0.0", instance_id="main", ui_pages=[page])
    seen = []

    def status():
        raise AssertionError("reads never invoke tools")

    app.add_tool(ToolSpec("status", status, "No calls expected"))
    if dynamic:
        def schema(params):
            seen.append(("schema", params))
            return {"schema": body}

        async def state(params):
            seen.append(("state", params))
            return {"rev": 7, "state": {"status": "正常"}}

        app.on_rpc("page/get", schema).on_rpc("state/get", state)
    task = asyncio.create_task(serve(app, url, pair_code=invite.json()["pair_code"]))
    try:
        assert await wait_until(lambda: app._transport is not None or task.done(), timeout=8)
        assert not task.done()
        async with httpx.AsyncClient(trust_env=False, verify=context) as http:
            pair = await http.post(origin + "/ui/session", headers={"Origin": origin},
                                   json={"pair_code": core.pairing.create("browser")})
        assert pair.status_code == 200
        headers = {"Cookie": "__Host-ac_ui=" + pair.cookies["__Host-ac_ui"]}
        async with connect(url, origin=origin, additional_headers=headers, ssl=context) as ui:
            async def rpc(tag, method, **params):
                params["csrf"] = pair.cookies["__Host-ac_csrf"]
                await ui.send(json.dumps({"jsonrpc": "2.0", "id": tag, "method": method, "params": params}))
                while True:
                    packet = json.loads(await asyncio.wait_for(ui.recv(), timeout=7))
                    if packet.get("id") == tag:
                        return packet

            reply = await rpc(1, "ui/page.get", **target)
            assert reply.get("result") == {"schema": body, "sha256": page_digest(body)}, reply
            state = (await rpc(2, "ui/state.get", **target))["result"]
            assert state["rev"] == (7 if dynamic else 0)
            assert state["state"] == ({"status": "正常"} if dynamic else {})
            missing = await rpc(3, "ui/state.get", **{**target, "page_id": "other"})
            assert missing["error"]["code"] == "NOT_FOUND"
            assert seen == ([("schema", {"page_id": "summary"}), ("state", {"page_id": "summary"})]
                            if dynamic else [])
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
