"""Opt-in offline Echo acceptance against both real listeners and the installed wheel.

Set VADE_TEST_LOCAL_ECHO_CATALOG and VADE_TEST_LOCAL_ECHO_SHA256 only to
independently reviewed, disposable-host test inputs, never untrusted packages.
"""
import asyncio
from contextlib import asynccontextmanager
import os
import json
import threading
import ssl

import httpx
import pytest

from vade.identity.tls import ensure_certificates
from vade.identity.whitelist import Whitelist
from ..test_admin_listener import _start_core, _stop_core
from .conftest import PASSWORD, bearer, login_with_device, make_context, new_device

LIST = "/admin/api/local-modules"
INSTALL = LIST + "/install"
NODE = "/admin/api/nodes/com.example.echo%23main"


@pytest.mark.asyncio
async def test_installed_echo_registration_restart_and_revoke(tmp_path, monkeypatch, capsys):
    catalog = os.getenv("VADE_TEST_LOCAL_ECHO_CATALOG")
    digest = os.getenv("VADE_TEST_LOCAL_ECHO_SHA256")
    if not catalog or not digest:
        pytest.skip("needs independently approved offline Echo catalogue")
    monkeypatch.setenv("VADE_LOCAL_MODULE_CATALOG", catalog)
    monkeypatch.setenv("VADE_LOCAL_MODULE_CATALOG_SHA256", digest)
    ctx = make_context(tmp_path)
    dev, key = new_device(ctx)
    ctx.pairing.close()
    ctx.audit.close()
    from vade.admin.local_modules import LocalModules
    from vade.llm.base import Delta, ToolCallDelta
    from vade.llm.mock import MockLLMProvider
    from ..e2e.test_native_approval_ws import _FixtureSocket, _Peer, _attach, _enroll

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    native_key = _enroll(tmp_path, "fixture-ui", capsys)
    start = LocalModules.start
    running_cores = []

    def capture(admin_context, *args):
        start(admin_context, *args)
        core = admin_context._app
        core._test_data_loop = asyncio.get_running_loop()
        running_cores.append(core)

    monkeypatch.setattr(LocalModules, "start", staticmethod(capture))
    tls = ensure_certificates(None, None, tmp_path)
    context = ssl.create_default_context(cafile=tls[0])

    @asynccontextmanager
    async def boot():
        running = _start_core(tmp_path, tls=tls)
        try:
            url = running[0]["admin_url"]
            async with httpx.AsyncClient(base_url=url, verify=context, trust_env=False, timeout=10) as client:
                login = await login_with_device(client, ctx, dev, key, origin=url)
                assert login.status_code == 200
                client.headers.update(bearer(login.json()["access_token"]))
                yield client
        finally:
            _stop_core(*running)

    async def state(wanted):
        for _ in range(180):
            response = await admin.get(LIST)
            assert response.status_code == 200
            [row] = response.json()["items"]
            if row["state"] == wanted:
                return row
            if row["state"] in {"failed", "blocked"}:
                break
            await asyncio.sleep(0.2)
        pytest.fail("expected %s, saw %s" % (wanted, row["state"]))

    def credentials():
        return Whitelist(tmp_path / "identity" / "whitelist.json").entries()

    async with boot() as admin:
        row = await state("available")
        assert row["module_id"] == "com.example.echo"
        body = {name: row[name] for name in ("module_id", "instance_id", "sha256")}
        body["password"] = PASSWORD
        headers = {"If-Match": row["etag"]}
        response = await admin.post(INSTALL, headers=headers, json=body)
        assert response.status_code == 202, response.text
        assert response.json() == {"state": "installing"}
        assert (await admin.post(INSTALL, headers=headers, json=body)).status_code == 409
        assert "etag" not in await state("ready")
        [original] = credentials()
        assert original.module_only and not original.module_disabled
        preview = (await admin.get(NODE + "/governance")).json()
        assert preview["connected"] and "echo" in preview["impact"]["tool_names"]
        assert all(tool["effective"] == "high" for tool in preview["risks"])
        core = running_cores[-1]
        calls, replies = [], []
        sleep_admitted = threading.Event()
        original_call = core.module_caller.call

        async def observe(target, method, params, deadline_ms):
            if method == "tools/call":
                calls.append(method)
                if len(calls) == 2:
                    sleep_admitted.set()
            reply = await original_call(target, method, params, deadline_ms)
            if method == "tools/call":
                replies.append(reply)
            return reply

        # Observe, never stub, the real router-to-Noise boundary. The only
        # synthetic provider is the deterministic local model proposing calls.
        monkeypatch.setattr(core.module_caller, "call", observe)
        sentence = {"text": "本机 echo"}
        steps = [("echo", sentence, "deny"), ("echo", sentence, "approve"), ("sleep", {"ms": 1500}, "approve")]
        script = []
        for i, (tool, args, decision) in enumerate(steps):
            script.extend([[Delta(tool_calls=(ToolCallDelta(index=0, id=str(i), name="echo__" + tool,
                                                            arguments=json.dumps(args)),))],
                           [Delta(text="done")]])
        core.loop.llm = MockLLMProvider(script)

        def run_calls():
            with _FixtureSocket(core, core.admin.local_modules.url + "/ws", ssl=context) as socket:
                device = _Peer(socket, native_key, core.identity.public_key)
                sid = device.rpc("ui/attach", session_id=None)["result"]["session_id"]
                lease = _attach(device, sid)["approval_lease"]
                for i, (_, args, decision) in enumerate(steps):
                    turn = device.rpc("ui/submit", session_id=sid, client_msg_id="msg" + str(i),
                                      content=[{"type": "text", "text": "check"}])["result"]["turn_id"]
                    offer = device.event("turn.approval_required", turn)
                    assert offer["args"] == args
                    assert len(calls) == max(i - 1, 0)
                    assert device.rpc("approval/decide", session_id=sid, scope="once", decision=decision,
                                      request_id=offer["request_id"], approval_lease=lease)["result"] == {"ok": True}
                    assert device.event("turn.approval_resolved", turn)["decision"] == decision
                    device.event("turn.completed", turn)
                    assert len(calls) == i

        task = asyncio.create_task(asyncio.to_thread(run_calls))
        for _ in range(160):
            if task.done() or sleep_admitted.is_set():
                break
            await asyncio.sleep(0.05)
        if task.done():
            await task
        assert sleep_admitted.is_set() and len(replies) == 1
        assert replies[0]["ok"] and replies[0]["result"] == {**sentence, "len": len(sentence["text"])}
        def sleep_available():
            return any(binding.module_id == "com.example.echo" and binding.instance_id == "main"
                       for binding in core.registry.bindings_for("sleep"))

        assert sleep_available()
        assert (await admin.patch(NODE, json={"enabled": False},
                                  headers={"If-Match": preview["etag"]})).status_code == 200
        assert not core.registry.get("com.example.echo", "main").enabled
        assert not sleep_available()
        await asyncio.wait_for(task, 10)
        assert replies[1]["ok"] and replies[1]["result"] == {"slept_ms": 1500}
        await state("blocked")
    async with boot() as admin:
        await state("blocked")
        preview = (await admin.get(NODE + "/governance")).json()
        assert not preview["connected"] and not preview["enabled"]
        assert (await admin.patch(NODE, json={"enabled": True},
                                  headers={"If-Match": preview["etag"]})).status_code == 200
        row = await state("offline")
        assert (await admin.post(INSTALL, json=body, headers={"If-Match": row["etag"]})).status_code == 202
        await state("ready")
        assert credentials() == (original,)
    async with boot() as admin:
        await state("ready")
        assert credentials() == (original,)
        preview = (await admin.get(NODE + "/governance")).json()
        assert preview["connected"]
        assert (await admin.post(NODE + "/revoke", json={},
                                 headers={"If-Match": preview["etag"]})).status_code == 200
        await state("blocked")
        assert credentials() == ()
    async with boot() as admin:
        await state("blocked")
        assert credentials() == ()
