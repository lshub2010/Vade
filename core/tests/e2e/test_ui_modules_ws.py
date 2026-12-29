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
def live_core(tmp_path, request, monkeypatch):
    import uvicorn

    # Each loopback Core owns its live sockets; do not inherit synthetic
    # connections installed by a preceding in-process integration fixture.
    monkeypatch.setattr("vade.transport.CONNECTIONS", {})
    mode = getattr(request, "param", None)
    options = {"core.data_dir": str(tmp_path), "core.listen": "127.0.0.1:0"}
    if mode in ("evidence", "without-selector", "governed"):
        # Synthetic reading is deliberately registered for the opt-in tests.
        # The ordinary "wss" case keeps an empty table and requires approval.
        options["policy.tool_risk"] = {"com.example.local": {"reading": "low"}}
    if mode in ("evidence", "without-selector"):
        identity = load_or_create(tmp_path / "subscriber")
        options.update({"evolve.enabled": True, "evolve.allow_transcript": True,
                        "evolve.allowlist": ["com.example.evolve:" + identity.fp8]})
        monkeypatch.delenv("VADE_TRANSCRIPT_RESULT_PEER", raising=False)
        if mode == "evidence":
            monkeypatch.setenv("VADE_TRANSCRIPT_RESULT_PEER",
                               "com.example.evolve#evo-1@" + identity.fingerprint)
    if mode == "limits":
        identity = load_or_create(tmp_path / "subscriber")
        options.update({"evolve.enabled": True, "evolve.allow_transcript": True,
                        "evolve.allowlist": ["com.example.memory:" + identity.fp8]})
        selector = "com.example.memory#main@" + identity.fingerprint
        monkeypatch.setenv("VADE_MEMORY_RECALL_PEER", selector)
        monkeypatch.setenv("VADE_MEMORY_POLICY_PEER", selector)
        monkeypatch.setenv("VADE_MEMORY_BUDGET_POLICY", "1")
    config = load_config(cli=options)
    app = App(config)
    asyncio.run(app.startup())
    installed = install_components(app, strict=False)
    assert {"session", "router"} <= installed, installed

    core_app = CoreApp(
        config=config,
        connections=app.transport["connections"],
        identity=app.identity,
        registry=app.registry,
        pairing=app.pairing,
        whitelist=app.whitelist,
        make_crypto=build_module_crypto(app),
        on_rpc=make_rpc_handler(app),
        audit=app.audit,
    )
    tls = {}
    if mode in ("wss", "evidence", "without-selector", "limits", "governed"):
        from vade.identity.tls import ensure_certificates

        cert, key = ensure_certificates(None, None, tmp_path)
        tls = {"ssl_certfile": cert, "ssl_keyfile": key}
    server = uvicorn.Server(
        uvicorn.Config(
            core_app,
            host="127.0.0.1",
            port=0,
            log_level="error",
            lifespan="off",
            proxy_headers=False,
            **tls,
        )
    )
    async def data_loop():
        app._test_data_loop = asyncio.get_running_loop()
        await server.serve()

    thread = threading.Thread(target=lambda: asyncio.run(data_loop()), daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    app._test_core_app = core_app  # type: ignore[attr-defined]
    try:
        suffix = "s" if tls else ""
        yield app, f"http{suffix}://127.0.0.1:{port}", f"ws{suffix}://127.0.0.1:{port}/ws", tmp_path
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


@pytest.mark.parametrize("live_core", ["wss"], indirect=True)
@pytest.mark.asyncio
async def test_sdk_wss_uses_independent_certificate_and_noise_pins(live_core, monkeypatch):
    """Trusted private root, real TLS, IK, registration and node-only status."""
    import hashlib
    import ssl
    from vade.admin.views import to_public_view

    monkeypatch.syspath_prepend(str(ROOT / "sdk" / "python"))
    from vade_sdk import ModuleApp
    from vade_sdk.transport import Client, TransportError, load_or_create_key

    app, _, url, base = live_core
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    cert = base / "tls" / "server.crt"
    der = ssl.PEM_cert_to_DER_cert(cert.read_text(encoding="ascii"))
    certificate = hashlib.sha256(der).hexdigest()
    core_key = _hex_pub(app.identity)
    noise = hashlib.sha256(core_key).hexdigest()
    assert certificate[:16] != noise[:16]
    monkeypatch.setenv("CORE_TLS_CA_FILE", str(cert))
    monkeypatch.setenv("CORE_FINGERPRINT", certificate[:16])
    monkeypatch.setenv("CORE_TLS_FINGERPRINT", certificate)
    monkeypatch.setenv("CORE_NOISE_FINGERPRINT", noise)
    seed, pub = load_or_create_key(base / "sdk" / "module.key")
    app.whitelist.add(MODULE_ID, INSTANCE_ID, _fp(pub), public_key=pub)
    module = ModuleApp(MODULE_ID, "1.0.0", instance_id=INSTANCE_ID)
    client = await Client.connect(module, url, seed, core_key)
    try:
        registered = await client.request("module/register", MANIFEST, timeout=5)
        assert registered["accepted"]
        for status, expected in (("offline", "offline"), ("ok", "online")):
            beat = await client.request("module/heartbeat", {
                "load": 0, "inflight": 0, "service_health": status,
            }, timeout=5)
            assert beat["ok"]
            node = app.registry.get(MODULE_ID, INSTANCE_ID)
            assert to_public_view(node)["state"] == expected
            assert node.connection_id and node.health.value == "online"
    finally:
        await client.close()

    monkeypatch.delenv("CORE_FINGERPRINT")
    monkeypatch.setenv("CORE_TLS_FINGERPRINT", noise)
    with pytest.raises(TransportError, match="TLS certificate"):
        await Client.connect(module, url, seed, core_key)
    monkeypatch.setenv("CORE_TLS_FINGERPRINT", certificate)
    monkeypatch.setenv("CORE_NOISE_FINGERPRINT", certificate)
    with pytest.raises(TransportError, match="Noise static key"):
        await Client.connect(module, url, seed, core_key)


def test_ac10_two_independently_paired_devices_get_the_user_row_before_completion(live_core):
    """Normal pairing, UI RPC and live event. No model, polling or second attach."""
    from websockets.sync.client import connect
    from vade.loop.engine import TurnOutcome

    app, http, ws, _ = live_core
    finish = threading.Event()

    async def paused(turn, content):
        await asyncio.to_thread(finish.wait, 5)
        return TurnOutcome(assistant_text="done", stopped_reason="stop")

    app.session.set_executor(paused)

    def device():
        pair = httpx.post(http + "/ui/session", headers={"Origin": http},
                          json={"pair_code": app.pairing.create(Purpose.BROWSER)}, timeout=5)
        assert pair.status_code == 200
        headers = {"Cookie": "__Host-ac_ui=" + pair.cookies["__Host-ac_ui"]}
        return connect(ws, origin=http, additional_headers=headers), pair.cookies["__Host-ac_csrf"]

    def send(sock, n, method, **params):
        sock.send(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params},
                             ensure_ascii=False, separators=(",", ":")))

    author, csrf = device()
    with author:
        other, _ = device()
        with other:
            send(author, 1, "ui/attach", session_id=None, csrf=csrf)
            created = _recv_reply(author, 1)["result"]
            assert "queued_user_v1" not in created
            sid = created["session_id"]
            send(other, 2, "ui/attach", session_id=sid, queued_user_v1=True)
            assert _recv_reply(other, 2)["result"]["queued_user_v1"] is True
            try:
                started = time.monotonic()
                send(author, 3, "ui/submit", session_id=sid, csrf=csrf, client_msg_id="local",
                     content=[{"type": "text", "text": "看见这条消息了吗？ 🌊"}])
                while True:
                    frame = json.loads(other.recv(timeout=max(0.01, 0.5 - (time.monotonic() - started))))
                    elapsed = time.monotonic() - started
                    assert elapsed < 0.5, f"AC-10: {elapsed:.3f}s"
                    event = frame["params"]
                    assert event["type"] != "turn.completed"
                    if event["type"] == "turn.queued":
                        break
                row = event["payload"]["user_message"]
                assert row["session_id"] == sid == event["session_id"]
                assert row["id"] == event["payload"]["user_message_id"]
                assert row["role"] == "user" and row["content"] == "看见这条消息了吗？ 🌊"
                assert row["turn_id"] == _recv_reply(author, 3)["result"]["turn_id"]
                fixture = json.loads((ROOT / "docs/rfc/fixtures/RFC-0022-turn.queued.json")
                                     .read_text(encoding="utf-8"))
                # Match every field, normalizing only runtime identities,
                # message timestamp and the session's monotonic cursor.
                for old, new in ((sid, "1" * 32), (row["turn_id"], "2" * 32), (row["id"], "3" * 32)):
                    frame = json.loads(json.dumps(frame).replace(old, new))
                frame["params"]["seq"] = 3
                frame["params"]["payload"]["user_message"].update(seq=3, created_at=1797200000000)
                assert frame == fixture
                print(f"AC-10 paired loopback: {elapsed * 1000:.1f} ms")
            finally:
                finish.set()


@pytest.mark.parametrize("live_core", ["wss"], indirect=True)
@pytest.mark.asyncio
async def test_first_module_pairing_then_new_ik_registration_and_restart(live_core, monkeypatch):
    """Real admin challenge, trusted first WSS + C-01 XXpsk3, then fresh IK."""
    import os

    from ..admin.conftest import PASSWORD, bearer, client_for, login_with_device, new_device
    from vade.admin.app import create_admin_app
    from vade.identity.whitelist import Whitelist

    monkeypatch.syspath_prepend(str(ROOT / "sdk" / "python"))
    from vade_sdk import ModuleApp, ToolSpec
    from vade_sdk.transport import TransportError, load_or_create_key, serve

    app, _, url, base = live_core
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    data = base / "client-data"
    key = data / "module.key"
    monkeypatch.setenv("VADE_DATA_DIR", str(data))
    monkeypatch.setenv("MODULE_KEY_PATH", str(key))
    monkeypatch.setenv("CORE_TLS_CA_FILE", str(base / "tls" / "server.crt"))
    for name in ("CORE_PUBLIC_KEY", "CORE_NOISE_FINGERPRINT", "CORE_TLS_FINGERPRINT", "CORE_FINGERPRINT"):
        monkeypatch.delenv(name, raising=False)

    assert not app.whitelist.entries()
    ctx = app.admin
    ctx.setup.initialize(password=PASSWORD, loopback=True, ip="127.0.0.1")
    dev, signing_key = new_device(ctx)
    async with client_for(create_admin_app(ctx)) as admin:
        token = (await login_with_device(admin, ctx, dev, signing_key)).json()["access_token"]
        invited = await admin.post("/admin/api/invites",
                                   json={"purpose": "module", "module_id": MODULE_ID, "ttl": 600},
                                   headers=bearer(token))
        assert invited.status_code == 200
        invitation = invited.json()
    code = invitation["pair_code"]
    assert 0 < invitation["expires_at"] - time.time() <= 180
    assert code not in repr(ctx.pairing.admin_invitations())

    def ping():
        return {"ready": True}

    def fresh():
        return ModuleApp(MODULE_ID, "1.0.0", instance_id=INSTANCE_ID).add_tool(
            ToolSpec("ping", ping, "Return a synthetic local status")
        )

    async def connect_once(pair_code):
        module = fresh()
        task = asyncio.create_task(serve(module, url, pair_code=pair_code))
        try:
            for _ in range(500):
                if task.done() or module._transport is not None:
                    break
                await asyncio.sleep(.01)
            assert not task.done() and module._transport is not None
            node = app.registry.get(MODULE_ID, INSTANCE_ID)
            assert node.auth_mode == "module_key" and node.connection_id and node.tool_count == 1
            assert len(app._test_core_app._connections) == 1
            sock = app._test_core_app._connections[node.connection_id]
            assert sock.crypto.mode == "ik" and sock.module_only
            beat = await module._transport.request("module/heartbeat", {"load": 0, "inflight": 0}, timeout=3)
            assert beat["ok"]
            with pytest.raises(TransportError) as denied:
                await module._transport.request("ui/attach", {}, timeout=3)
            assert denied.value.code == "PERMISSION_DENIED"
            return node.connection_id
        finally:
            if module._stopped:
                module._stopped.set()
            if not task.done():
                await asyncio.wait_for(task, timeout=5)

    first = await connect_once(code)
    pin = data / "core_pin.json"
    assert json.loads(pin.read_bytes())["core_public_key"] == app.identity.public_key_hex
    if os.name != "nt":
        assert pin.stat().st_mode & 0o777 == 0o600
    _, public = load_or_create_key(key)
    stored = Whitelist(base / "identity" / "whitelist.json")
    assert stored.module_only(_fp(public)) and stored.public_key_for(_fp(public)) == public
    assert stored.devices_for_fingerprint(_fp(public)) == {f"{MODULE_ID}#{INSTANCE_ID}"}
    assert await connect_once(None) != first
    assert await asyncio.wait_for(serve(fresh(), url, pair_code=code), 5) == 2
    assert len(app.whitelist.entries()) == 1
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        notes = app.audit_reader.query(kind="module.pair")["items"]
        if len(notes) == 2:
            break
        await asyncio.sleep(.02)
    assert {row["status"] for row in notes} == {"ok", "denied"}
    assert code not in json.dumps(notes, ensure_ascii=False)
