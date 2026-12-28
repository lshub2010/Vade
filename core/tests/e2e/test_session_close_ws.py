"""Local two-listener CLI lifecycle: UI write -> C3 -> authenticated SDK."""
import asyncio
import json
from pathlib import Path
import threading

import httpx
import pytest
import uvicorn
from websockets.asyncio.client import connect

from tests.integration.test_c3d_registration_chain import MODULE, manifest_dict
from tests.session.helpers import wait_until
from vade.__main__ import _serve
from vade.app import App
from vade.config import load_config
from vade.identity.pairing import Purpose
from vade.identity.whitelist import fp8_hex
from vade.loop.engine import TurnOutcome


@pytest.mark.asyncio
@pytest.mark.usefixtures("disposable_process_guard")
async def test_browser_close_and_normal_core_stop_both_reach_connected_sdk(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(root / "sdk" / "python"))
    from vade_sdk import ModuleApp
    from vade_sdk.transport import Client, load_or_create_key

    for name in ("CORE_TLS_FINGERPRINT", "CORE_TLS_CA_FILE", "CORE_FINGERPRINT", "CORE_NOISE_FINGERPRINT"):
        monkeypatch.delenv(name, raising=False)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    seed, pub = load_or_create_key(tmp_path / "sdk" / "module.key")
    fp = fp8_hex(pub)
    core = App(load_config(cli={
        "core.data_dir": str(tmp_path / "core"), "core.listen": "127.0.0.1:0",
        "core.admin_host": "127.0.0.1:0", "evolve.enabled": True, "evolve.allow_transcript": True,
        "evolve.allowlist": [f"{MODULE}:{fp}"], "evolve.redact": ["user_text"],
    }))
    ready = {}
    started = threading.Event()
    errors = []

    def on_ready(info):
        async def echo(_turn, _parts):
            return TurnOutcome(assistant_text="synthetic reply", stopped_reason="stop")

        core.session.set_executor(echo)
        core.whitelist.add(MODULE, "evo-1", fp, public_key=pub)
        ready.update(info, code=core.pairing.create(Purpose.BROWSER))
        started.set()

    def run():
        try:
            _serve(core, uvicorn, strict=False, pair_banner=False, on_ready=on_ready)
        except BaseException as exc:
            errors.append(exc)
            started.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    client = None
    try:
        assert await asyncio.to_thread(started.wait, 15)
        assert not errors
        host = f"127.0.0.1:{ready['data_port']}"
        url, origin = "ws://" + host + "/ws", "http://" + host
        module = ModuleApp(MODULE, "1.0.0", instance_id="evo-1", role="evolve")
        notifications = []
        module.on_event(lambda topic, payload: notifications.append((topic, payload)))
        client = await Client.connect(module, url, seed, bytes.fromhex(core.identity.public_key_hex))
        manifest = manifest_dict()
        assert (await client.request("module/register", manifest, timeout=5))["accepted"]
        subscription = await client.request("events/subscribe", {"topics": manifest["subscriptions"]}, timeout=5)
        assert subscription["accepted"] == ["session.turn", "session.closed"]

        async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
            pair = await http.post(origin + "/ui/session", headers={"Origin": origin},
                                   json={"pair_code": ready["code"]})
        assert pair.status_code == 200
        headers = {"Cookie": "__Host-ac_ui=" + pair.cookies["__Host-ac_ui"]}
        csrf = pair.cookies["__Host-ac_csrf"]
        async with connect(url, origin=origin, additional_headers=headers) as ui:
            async def rpc(tag, method, **params):
                await ui.send(json.dumps({"jsonrpc": "2.0", "id": tag, "method": method, "params": params}))
                while True:
                    packet = json.loads(await asyncio.wait_for(ui.recv(), timeout=5))
                    if packet.get("id") == tag:
                        return packet

            for n in (0, 1):
                sid = (await rpc(10*n+1, "ui/attach", session_id=None, csrf=csrf))["result"]["session_id"]
                created = await rpc(10*n+2, "ui/submit", session_id=sid, csrf=csrf, client_msg_id="first",
                                    content=[{"type": "text", "text": "private request"}])
                assert "turn_id" in created["result"]
                assert await wait_until(lambda: len(notifications) == 2*n+1, timeout=3)
                assert notifications[-1][0] == "session.turn"
                assert notifications[-1][1]["session_id"] == sid
                assert notifications[-1][1]["assistant_text"] == "synthetic reply"
                if n == 0:
                    result = await rpc(3, "session/close", session_id=sid, csrf=csrf)
                    assert result["result"] == {"ok": True, "state": "closed"}
                    closed = await rpc(4, "ui/attach", session_id=sid)
                    assert closed["result"]["snapshot"]["session"]["state"] == "closed"
                    assert (await rpc(5, "ui/submit", session_id=sid, csrf=csrf, client_msg_id="second",
                                      content=[{"type": "text", "text": "ignored"}]))["error"]["code"] == "READ_ONLY_SESSION"
                else:
                    for server in ready["servers"]:
                        server.should_exit = True
                assert await wait_until(lambda: len(notifications) == 2*n+2, timeout=4)
                assert notifications[-1][0] == "session.closed"
                assert notifications[-1][1]["session_id"] == sid
                assert notifications[-1][1]["turns_total"] == 1
            assert "private request" not in str(notifications)
    finally:
        for server in ready.get("servers", ()):
            server.should_exit = True
        if client is not None:
            await client.close()
        await asyncio.to_thread(thread.join, 12)
        assert not thread.is_alive() and not errors
