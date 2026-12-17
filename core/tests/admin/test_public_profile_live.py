"""Opt-in D112 local fixture. Requires exact reviewed, offline test wheels.

No real provider or internet. All endpoints, data, accounts and trust roots
are temporary. Never point the test wheelhouse at user-selected packages.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import http.server
import json
import os
from pathlib import Path
import ssl
import sys
import threading

import httpx
import pytest

from vade.admin.local_modules import LocalModules
from vade.errors import VadeError
from vade.identity.tls import ensure_certificates
from vade.llm.module import ModuleLLMProvider

from ..test_admin_listener import _start_core, _stop_core
from .conftest import PASSWORD, bearer, login_with_device, make_context, new_device

NAME = "com.example.model"
LIST = "/admin/api/local-modules"
NODE = "/admin/api/nodes/com.example.model%23main"
WHEELS = {
    "model_module-1.0.0+sdk080b00-py3-none-any.whl":
        "836d33dfc641b6398fadfbec2eb76575fc18319b7ae5e7774e4443e959e8a93f",
    "vade_sdk-0.8.0+b00-py3-none-any.whl":
        "209ee3a3a836954f1db6f49921b6ae6d492edd0054d6a6e466bc6d4e7c3b45fc",
    "websockets-17.4-cp312-cp312-manylinux1_x86_64.manylinux_2_28_x86_64.manylinux_2_5_x86_64.whl":
        "9ae1429ee9e52b139167ed0169757806a27ed7307e942e8c62037a9184e9843b",
    "vade_protocol.py": "ae7a5f92da81b17cafef65c948fc56e0086841feb6fd6c179f557631b677e406",
    "libvade_protocol.so": "1f7f0edc202999bfd972f385d7f337c38b3f1bd7cb1759acb4b3b90a23b42c72",
}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def put(root, name, data):
    p = root / name
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    p.write_bytes(data)
    p.chmod(0o400)


def catalog(root, source, port, monkeypatch):
    root.mkdir(mode=0o700)
    for name, expected in WHEELS.items():
        payload = (source / name).read_bytes()
        assert digest(payload) == expected
        put(root, name, payload)
    base = {"module_id": NAME, "instance_id": "main", "version": "1.0.0",
            "source": "public-profile-fixture", "entrypoint": "model_module", "files": WHEELS}
    profile = {"format": 1, "base_url": f"http://127.0.0.1:{port}/v1", "model_name": "fixture/model"}
    vocab = encode({k: [v] for k, v in profile.items()})
    raw = encode(profile)
    ref = {"schema_sha256": digest(vocab), "sha256": digest(raw), "size": len(raw)}
    item = {**base, "launch": ref}
    approved = {"module_id": NAME, "instance_id": "main", "package_sha256": digest(encode(base)),
                "schema_sha256": digest(vocab), "config_sha256": digest(raw)}
    document = encode({"format": 2, "items": [item]})
    approvals = encode({"format": 1, "items": [approved]})
    put(root, "catalog.json", document)
    put(root, "public-profiles.json", approvals)
    put(root, "schemas/" + digest(vocab) + ".json", vocab)
    put(root, NAME + "/main/launch.json", raw)
    for directory in (root / "schemas", root / NAME / "main", root / NAME, root):
        directory.chmod(0o500)
    monkeypatch.setenv("VADE_LOCAL_MODULE_CATALOG", str(root / "catalog.json"))
    monkeypatch.setenv("VADE_LOCAL_MODULE_CATALOG_SHA256", digest(document))
    monkeypatch.setenv("VADE_LOCAL_MODULE_PUBLIC_PROFILES_SHA256", digest(approvals))
    return digest(encode(item))


@pytest.mark.asyncio
@pytest.mark.parametrize("withdraw", [False, True], ids=["normal", "logout-before-transfer"])
async def test_reviewed_public_launch_restart_and_revoke(tmp_path, monkeypatch, capsys, withdraw):
    src = os.getenv("VADE_TEST_PROFILE_WHEELHOUSE")
    if not src or sys.platform != "linux" or sys.version_info[:2] != (3, 12):
        pytest.skip("needs pinned CPython 3.12 Linux D112 test inputs")
    assert not os.environ.get("MODEL_API_KEY")
    assert not any(k.lower().endswith("_proxy") for k in os.environ)
    received = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, "Authorization" in self.headers, request))
            body = encode({"choices": [{"message": {"role": "assistant", "content": "你好，模型已连接"},
                                        "finish_reason": "stop"}]})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    provider = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    root, data = tmp_path / "operator", tmp_path / "core"
    pinned = catalog(root, Path(src), provider.server_port, monkeypatch)
    ctx = make_context(data)
    dev, key = new_device(ctx)
    ctx.pairing.close()
    ctx.audit.close()
    from ..e2e.test_native_approval_ws import _FixtureSocket, _Peer, _enroll

    native_key = _enroll(data, "test-local-ui", capsys)
    monkeypatch.setenv("VADE_LLM__PROVIDER", "module")
    monkeypatch.setenv("VADE_LLM__MODEL_MODULE", NAME)
    monkeypatch.setenv("VADE_LLM__FALLBACK_TO_BUILTIN", "false")
    started, original = [], LocalModules.start

    def observe(context, *args):
        original(context, *args)
        started.append((context._app, asyncio.get_running_loop()))

    monkeypatch.setattr(LocalModules, "start", staticmethod(observe))
    interrupted = threading.Event()
    if withdraw:
        publish = LocalModules._publish

        def logout(manager, item, session, job, profile, witness, challenge):
            # Expire only this fixture's genuine device session, at the
            # actual post-pair/pre-IK boundary; leave the real guard in place.
            assert witness.public.hex() == job.public
            assert manager._resumable(item, job.public)
            manager.ctx.sessions.revoke(session.token)
            try:
                publish(manager, item, session, job, profile, witness, challenge)
            except ValueError as exc:
                if str(exc) == "authorization expired" and not job.published and job.launch_socket is None:
                    interrupted.set()
                raise

        monkeypatch.setattr(LocalModules, "_publish", logout)
    monkeypatch.setenv("MODEL_API_KEY", "isolated-fixture-marker")
    monkeypatch.setenv("MODEL_NAME", "not-the-review")
    monkeypatch.setenv("MODEL_BASE_URL", "http://127.0.0.1:1/v1")
    tls = ensure_certificates(None, None, data)
    trust = ssl.create_default_context(cafile=tls[0])

    @asynccontextmanager
    async def boot():
        running = _start_core(data, tls=tls)
        try:
            url = running[0]["admin_url"]
            async with httpx.AsyncClient(base_url=url, verify=trust, trust_env=False, timeout=10) as client:
                login = await login_with_device(client, ctx, dev, key, origin=url)
                assert login.status_code == 200
                client.headers.update(bearer(login.json()["access_token"]))
                yield client
        finally:
            _stop_core(*running)
            assert not list((data / "local-modules").glob(".runtime-*"))

    async def state(want):
        for _ in range(100):
            result = await admin.get(LIST)
            assert result.status_code == 200
            row, = result.json()["items"]
            assert row["sha256"] == pinned and "fixture/model" not in result.text
            if row["state"] == want:
                return row
            if row["state"] in ("failed", "blocked"):
                break
            await asyncio.sleep(.1)
        pytest.fail("expected %s, saw %s" % (want, row["state"]))

    async def chat():
        core, loop = started[-1]

        async def call():
            manager = core.admin.local_modules
            job = manager.jobs[NAME]
            assert job.published and job.launch_socket is None and job.started
            link = core._connections()[job.connection_id]
            assert link.crypto.remote_static.hex() == job.public
            assert link.module_only and link.registered_node == (NAME, "main")
            adapter = ModuleLLMProvider(core.router, core.registry, model_module=NAME)
            assert adapter.select().connection_id == job.connection_id
            with pytest.raises(VadeError, match="no model module"):
                _ = [d async for d in adapter.chat([{"role": "user", "content": "not sent"}],
                                                   model=NAME + "/not-advertised")]
            reply = [d async for d in adapter.chat([{"role": "user", "content": "你好"}], model=NAME + "/*")]
            assert [item.text for item in reply] == ["你好，模型已连接"]
            return job.public, job.generation

        return await asyncio.wait_for(asyncio.wrap_future(asyncio.run_coroutine_threadsafe(call(), loop)), 10)

    def native_turn():
        core, loop = started[-1]
        core._test_data_loop = loop
        assert core.config.get("llm.provider") == "module" and not core.config.get("llm.fallback_to_builtin")
        assert isinstance(core.loop.llm, ModuleLLMProvider) and core.loop.llm.fallback is None
        with _FixtureSocket(core, core.admin.local_modules.url + "/ws", ssl=trust) as ws:
            native = _Peer(ws, native_key, core.identity.public_key)
            sid = native.rpc("ui/attach", session_id=None)["result"]["session_id"]
            listing = native.rpc("model/list")["result"]
            entry, = listing["models"]
            assert entry["id"] == NAME + "/*" and entry["available"]
            turn = native.rpc("ui/submit", session_id=sid, client_msg_id="test-msg",
                              content=[{"type": "text", "text": "本机验证"}])["result"]["turn_id"]
            assert native.event("turn.delta", turn)["text"] == "你好，模型已连接"
            assert native.event("turn.completed", turn)["state"] == "completed"

    thread = threading.Thread(target=provider.serve_forever, daemon=True)
    thread.start()
    try:
        async with boot() as admin:
            row = await state("available")
            body = {k: row[k] for k in ("module_id", "instance_id", "sha256")}
            body["password"] = PASSWORD
            hdrs = {"If-Match": row["etag"]}
            response = await admin.post(LIST + "/install", json=body, headers=hdrs)
            assert response.status_code == 202
            if withdraw:
                assert await asyncio.to_thread(interrupted.wait, 20)
                assert (await admin.get(LIST)).status_code == 401
                del admin.headers["Authorization"]
                login = await login_with_device(admin, ctx, dev, key, origin=str(admin.base_url).rstrip("/"))
                assert login.status_code == 200
                admin.headers.update(bearer(login.json()["access_token"]))
                assert "etag" not in await state("blocked")
                receipt = (data / "local-modules" / NAME / "receipt.json").read_bytes()
                assert json.loads(receipt)["ready"] is False and not received
            else:
                assert (await admin.post(LIST + "/install", json=body, headers=hdrs)).status_code == 409
                await state("ready")
                assert not received
                key1, gen1 = await chat()
                assert len(received) == 1
                await asyncio.to_thread(native_turn)
                assert len(received) == 2
                receipt = (data / "local-modules" / NAME / "receipt.json").read_text()
                assert "fixture/model" not in receipt and "http://" not in receipt
        async with boot() as admin:
            if withdraw:
                assert "etag" not in await state("blocked")
                assert not started[-1][0].admin.local_modules.jobs and not received
                assert (data / "local-modules" / NAME / "receipt.json").read_bytes() == receipt
                return
            await state("ready")
            assert len(received) == 2
            key2, gen2 = await chat()
            assert key1 == key2 and gen1 != gen2
            assert len(received) == 3
            view = (await admin.get(NODE + "/governance")).json()
            assert view["connected"]
            result = await admin.post(NODE + "/revoke", headers={"If-Match": view["etag"]}, json={})
            assert result.status_code == 200
            await state("blocked")
        async with boot() as admin:
            assert "etag" not in await state("blocked")
            assert not started[-1][0].admin.local_modules.jobs
        assert len(received) == 3
        for index, (path, authenticated, req) in enumerate(received):
            assert path == "/v1/chat/completions" and not authenticated
            assert req["model"] == "fixture/model" and req["stream"] is False
            if index == 1:
                assert req["messages"][-1]["role"] == "user"
                assert "本机验证" in req["messages"][-1]["content"]
            else:
                assert req["messages"] == [{"role": "user", "content": "你好"}]
    finally:
        provider.shutdown()
        provider.server_close()
        thread.join(5)
        for directory in (root, root / NAME, root / NAME / "main", root / "schemas"):
            directory.chmod(0o700)
