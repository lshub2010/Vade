"""Real socket: register a module over Noise, then ask `ui/modules` as a browser.

The unit tests call the service directly, so they cannot catch the failure mode
this file exists for: a method that is declared in `rpc.json` and implemented in
`service.py` but never reaches a socket (the handler table is a separate object,
and a missing entry answers C-04 `NOT_FOUND` with an `unknown method` message — not
JSON-RPC `-32601`, which is only the standard form clients should also recognize).
Everything here goes over TCP + WS:
`module/register` on a Noise peer, `/ui/session` for the browser cookie, then
`ui/modules` on that cookie's socket.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import threading
import time
from pathlib import Path

import httpx
import pytest

from vade.app import App, install_components, make_rpc_handler
from vade.config import load_config
from vade.identity.pairing import Purpose
from vade.identity.store import load_or_create
from vade.transport.server import CoreApp
from vade.__main__ import build_module_crypto

ROOT = Path(__file__).resolve().parents[3]
MODULE_ID = "com.example.download"
INSTANCE_ID = "dl-1"
PAGE_ROW_KEYS = {"id", "title", "icon", "entry", "version", "requires", "refresh_s"}
MODULE_ROW_KEYS = {"module_id", "instance_id", "display_name", "version", "online", "pages"}

MANIFEST = {
    "module_id": MODULE_ID,
    "instance_id": INSTANCE_ID,
    "display_name": "下载管理",
    "version": "0.3.1",
    "protocol": "vade/v1",
    "capabilities": {
        "tools": [
            {
                "name": "refresh",
                "description": "Refresh the download queue",
                "input_schema": {"type": "object", "properties": {}},
                "risk": "low",
                "idempotent": True,
                "timeout_ms": 10000,
            }
        ]
    },
    "limits": {"max_concurrency": 1, "max_payload": 65519},
    "ui": {
        "pages": [
            {"id": "queue", "title": "下载队列", "version": 1,
             "schema": {"type": "column", "children": []}},
            {"id": "settings", "title": "下载设置", "version": 2, "requires": ["session"],
             "icon": "settings", "entry": "panel", "refresh_s": 5,
             "schema": {"type": "column", "children": []}},
        ]
    },
}


def _load_fake_module():
    path = ROOT / "tests" / "fixtures" / "fake_module.py"
    spec = importlib.util.spec_from_file_location("c2_fake_module_modules", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _hex_pub(identity) -> bytes:
    return bytes.fromhex(identity.public_key_hex)


def _fp(pub: bytes) -> str:
    from vade.crypto_gateway.session import fingerprint_of

    return fingerprint_of(pub)


def _teardown(app: App) -> None:
    async def run() -> None:
        session = getattr(app, "session", None)
        if session is not None:
            await session.close()
        await app.shutdown()

    asyncio.run(run())


@pytest.fixture()
def live_core(tmp_path):
    import uvicorn

    config = load_config(cli={"core.data_dir": str(tmp_path), "core.listen": "127.0.0.1:0"})
    app = App(config)
    asyncio.run(app.startup())
    installed = install_components(app, strict=False)
    assert {"session", "router"} <= installed, installed

    core_app = CoreApp(
        config=config,
        identity=app.identity,
        registry=app.registry,
        pairing=app.pairing,
        whitelist=app.whitelist,
        make_crypto=build_module_crypto(app),
        on_rpc=make_rpc_handler(app),
        audit=app.audit,
    )
    server = uvicorn.Server(
        uvicorn.Config(
            core_app,
            host="127.0.0.1",
            port=0,
            log_level="error",
            lifespan="off",
            proxy_headers=False,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    app._test_core_app = core_app  # type: ignore[attr-defined]
    try:
        yield app, f"http://127.0.0.1:{port}", f"ws://127.0.0.1:{port}/ws", tmp_path
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        _teardown(app)


def _recv_reply(ws, msg_id: int, timeout: float = 8.0) -> dict:
    while True:
        message = json.loads(ws.recv(timeout=timeout))
        if message.get("id") == msg_id:
            return message


def test_ui_modules_over_a_real_browser_socket(live_core):
    from websockets.sync.client import connect

    app, http_url, ws_url, tmp_path = live_core
    fake = _load_fake_module()

    # 1. A module registers over the real Noise channel (the same path M-group
    #    modules use), and stays connected so `online` is true.
    identity_path = tmp_path / "module.key"
    identity = load_or_create(identity_path)
    pub = _hex_pub(identity)
    app.whitelist.add(MODULE_ID, INSTANCE_ID, _fp(pub), public_key=pub)

    # 2. A browser session: this socket carries `ui-<hex>` and nothing else.
    code = app.pairing.create(Purpose.BROWSER)
    response = httpx.post(f"{http_url}/ui/session", json={"pair_code": code}, timeout=5)
    assert response.status_code == 200, response.text
    device_id = response.json()["device_id"]
    assert device_id.startswith("ui-")
    token = response.headers["set-cookie"].split("__Host-ac_ui=", 1)[1].split(";", 1)[0]

    with fake.FakeModule(ws_url, _hex_pub(app.identity), identity_path=identity_path) as client:
        reply = client.register(json.loads(json.dumps(MANIFEST)))
        assert "error" not in reply, reply
        assert reply["result"]["accepted"] is True

        ws = connect(ws_url, additional_headers={"Cookie": f"__Host-ac_ui={token}"}, open_timeout=5)
        try:
            ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ui/modules", "params": {}}))
            answer = _recv_reply(ws, 1)
            assert "error" not in answer, answer
            result = answer["result"]

            assert result["revision"] >= 1, "registration bumps the registry revision"
            [row] = result["modules"]
            assert set(row) == MODULE_ROW_KEYS
            assert row["module_id"] == MODULE_ID
            assert row["instance_id"] == INSTANCE_ID
            assert row["display_name"] == "下载管理"
            assert row["version"] == "0.3.1"
            assert row["online"] is True
            assert [item["id"] for item in row["pages"]] == ["queue", "settings"]
            assert set(row["pages"][0]) == PAGE_ROW_KEYS
            assert row["pages"][1]["requires"] == ["session"]
            assert row["pages"][1]["refresh_s"] == 5
            assert row["pages"][1]["entry"] == "panel"

            # 3. A second pull is a no-op: same revision, same list (§5).
            ws.send(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ui/modules",
                                "params": {"unknown_future_key": True}}))
            again = _recv_reply(ws, 2)
            assert again["result"] == result

            # 4. No page body ever crossed: the client would render `schema` as
            #    a node tree, and `ui/page.get` stays the only body channel.
            wire = json.dumps(result, ensure_ascii=False)
            for forbidden in ('"schema"', '"children"', '"$defs"'):
                assert forbidden not in wire
        finally:
            ws.close()

    # 5. The method is on the live dispatch table, not just in the schema.
    assert "ui/modules" in app.session_handlers


def test_noise_heartbeat_and_peer_close_are_visible_in_registry_and_audit(live_core, monkeypatch):
    app, _, ws_url, tmp_path = live_core
    fake = _load_fake_module()
    identity_path = tmp_path / "module.key"
    pub = _hex_pub(load_or_create(identity_path))
    app.whitelist.add(MODULE_ID, INSTANCE_ID, _fp(pub), public_key=pub)
    with fake.FakeModule(ws_url, _hex_pub(app.identity), identity_path=identity_path) as client:
        assert client.register(MANIFEST)["result"]["accepted"]
        before = app.registry.get(MODULE_ID, INSTANCE_ID)
        # Windows monotonic can return the same tick for two adjacent
        # frames. Advance only the registry clock, not the socket/test clock.
        next_tick = before.last_frame_at + 0.25
        monkeypatch.setattr(app.registry, "_clock", lambda: next_tick)
        reply = client.call("module/heartbeat", {"load": 0.0, "inflight": 0})
        assert reply["result"]["ok"] and reply["result"]["server_time"].endswith("Z")
        assert app.registry.get(MODULE_ID, INSTANCE_ID).last_frame_at == next_tick
    deadline = time.monotonic() + 1
    while time.monotonic() < deadline and app.registry.get(MODULE_ID, INSTANCE_ID).connection_id:
        time.sleep(0.01)
    assert app.registry.get(MODULE_ID, INSTANCE_ID).health.value == "offline"
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        rows = app.audit_reader.query(kind="rpc", module_id=MODULE_ID)["items"]
        if len(rows) >= 2:
            break
        time.sleep(0.02)
    assert {row["method"] for row in rows} == {"module/register", "module/heartbeat"}
    assert all(row["status"] == "ok" and row["extra"]["e2e"] for row in rows)


def test_paired_quote_opt_in_and_legacy_readback_across_real_sockets(live_core):
    from websockets.sync.client import connect
    from vade.loop.engine import TurnOutcome

    app, http_url, ws_url, _ = live_core

    async def echo(_turn, _content):
        return TurnOutcome(assistant_text="answer", stopped_reason="stop")

    app.session.set_executor(echo)  # no model, provider or tool network activity
    pair = httpx.post(http_url + "/ui/session", headers={"Origin": http_url},
                      json={"pair_code": app.pairing.create(Purpose.BROWSER)}, timeout=5)
    assert pair.status_code == 200
    headers = {"Cookie": "__Host-ac_ui=" + pair.cookies["__Host-ac_ui"]}
    csrf = pair.cookies["__Host-ac_csrf"]

    def call(ws, tag, method, **params):
        ws.send(json.dumps({"jsonrpc": "2.0", "id": tag, "method": method, "params": params}))
        return _recv_reply(ws, tag)

    with connect(ws_url, origin=http_url, additional_headers=headers) as current, \
            connect(ws_url, origin=http_url, additional_headers=headers) as old:
        connected = call(current, 1, "ui/attach", session_id=None, csrf=csrf)["result"]
        sid = connected["session_id"]
        assert "quote_v1" not in connected
        source = [{"type": "text", "text": "原文🙂"}]
        assert "result" in call(current, 2, "ui/submit", session_id=sid, csrf=csrf,
                                content=source, client_msg_id="original")
        active = call(current, 3, "ui/attach", session_id=sid, quote_v1=True)["result"]
        assert active["quote_v1"] is True
        first_id = active["snapshot"]["messages"][0]["id"]
        quote = {"type": "quote", "message_id": first_id, "text": "原文🙂"}
        parts = [quote, {"type": "text", "text": "回复"}]
        assert "quote_v1" not in call(old, 4, "ui/attach", session_id=sid)["result"]
        denied = call(old, 5, "ui/submit", session_id=sid, csrf=csrf, content=parts, client_msg_id="legacy")
        assert denied["error"]["code"] == "INVALID_ARGUMENT"
        assert "result" in call(current, 6, "ui/submit", session_id=sid, csrf=csrf,
                                content=parts, client_msg_id="reply")
        active_rows = call(current, 7, "ui/attach", session_id=sid, quote_v1=True)["result"]["snapshot"]["messages"]
        legacy_rows = call(old, 8, "ui/attach", session_id=sid)["result"]["snapshot"]["messages"]
        current_reply = [r for r in active_rows if r["role"] == "user"][-1]
        old_reply = [r for r in legacy_rows if r["role"] == "user"][-1]
        assert current_reply["parts"] == parts and current_reply["id"] == old_reply["id"]
        assert old_reply["content"] == "> 原文🙂\n回复" and "parts" not in old_reply
