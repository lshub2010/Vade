"""Actual isolated UI, subscriber and low-risk tool over WSS/IK, scripted model."""
import asyncio
import hashlib
import json
import re
import ssl

import httpx
import pytest
from websockets.asyncio.client import connect

from .test_ui_modules_ws import ROOT, live_core  # noqa: F401 - share the local WSS fixture
from tests.integration.test_c3d_registration_chain import MODULE, manifest_dict
from tests.session.helpers import wait_until
from vade.identity.store import load_or_create
from vade.llm.base import Delta, ToolCallDelta
from vade.llm.mock import MockLLMProvider

TOOL = "com.example.local"
TOPICS = ["session.turn", "session.closed"]


@pytest.mark.parametrize("live_core,active", [("evidence", True), ("without-selector", False)], indirect=["live_core"])
@pytest.mark.asyncio
async def test_only_explicit_complete_grant_sees_opaque_real_result(live_core, active, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "sdk" / "python"))
    from vade_sdk import ModuleApp, ToolSpec
    from vade_sdk.transport import Client, in_live_event_grant

    core, origin, url, base = live_core
    cert = base / "tls" / "server.crt"
    context = ssl.create_default_context(cafile=str(cert))
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(name, "127.0.0.1,localhost")
    for name in ("CORE_NOISE_FINGERPRINT", "CORE_TLS_FINGERPRINT", "CORE_FINGERPRINT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CORE_TLS_CA_FILE", str(cert))
    assert bool(core.event_bus.evidence._peer) is active
    local = load_or_create(base / "synthetic")
    sub = load_or_create(base / "subscriber")
    core.whitelist.enroll_module(TOOL, "main", local.public_key)
    core.whitelist.enroll_module(MODULE, "evo-1", sub.public_key)

    called = []
    def reading() -> str:
        called.append(True)
        return "local-test-reading"

    class Subscriber(ModuleApp):
        def manifest(self):
            return manifest_dict(capabilities={"tools": [], "config": {
                "properties": {"transcript_result_digest_v1": {"type": "boolean"}},
            }})

    provider = ModuleApp(TOOL, "1.0.0", instance_id="main")
    provider.add_tool(ToolSpec("reading", reading, "Synthetic reading"))
    observer = Subscriber(MODULE, "1.0.0", instance_id="evo-1", role="evolve")
    delivered = []
    observer.on_event(lambda t, p: delivered.append((t, p, in_live_event_grant(observer, t, p))))
    observer.subscribe_events(TOPICS)
    class FailingLastStep(MockLLMProvider):
        async def chat(self, *args, **kwargs):
            if self._index == 7:
                raise RuntimeError("synthetic later-stage failure")
            async for delta in super().chat(*args, **kwargs):
                yield delta

    core.loop.llm = FailingLastStep([
        [Delta(tool_calls=(ToolCallDelta(index=0, id="first", name="local__reading", arguments="{}"),))],
        [Delta(text="done")],
        [Delta(tool_calls=(ToolCallDelta(index=0, id="second", name="local__reading", arguments="{}"),))],
        [Delta(text="done")],
        [Delta(tool_calls=(ToolCallDelta(index=0, id="third", name="unknown__other", arguments="{}"),))],
        [Delta(text="skipped")],
        [Delta(tool_calls=(ToolCallDelta(index=0, id="last", name="local__reading", arguments="{}"),))],
    ])
    clients = []
    try:
        for app, identity in ((provider, local), (observer, sub)):
            client = await Client.connect(app, url, identity.secret_hex(), core.identity.public_key)
            clients.append(client)
            assert (await client.request("module/register", app.manifest(), timeout=3))["accepted"]
            app._transport = client
            await app._start_event_delivery()
        assert observer._granted_topics == frozenset(TOPICS)
        async with httpx.AsyncClient(trust_env=False, verify=context) as http:
            pair = await http.post(origin + "/ui/session", headers={"Origin": origin},
                                   json={"pair_code": core.pairing.create("browser")})
        assert pair.status_code == 200
        headers = {"Cookie": "__Host-ac_ui=" + pair.cookies["__Host-ac_ui"]}
        csrf = pair.cookies["__Host-ac_csrf"]
        async with connect(url, origin=origin, additional_headers=headers, ssl=context) as ui:
            async def rpc(tag, method, **params):
                await ui.send(json.dumps({"jsonrpc": "2.0", "id": tag, "method": method, "params": params}))
                while True:
                    raw = await asyncio.wait_for(ui.recv(), timeout=5)
                    assert "result_digest" not in str(raw)
                    packet = json.loads(raw)
                    if packet.get("id") == tag:
                        return packet["result"]

            sid = (await rpc(1, "ui/attach", session_id=None, csrf=csrf))["session_id"]
            for n in range(4):
                submitted = await rpc(n+2, "ui/submit", session_id=sid, client_msg_id=f"local-{n}",
                                      content=[{"type": "text", "text": "read local fixture"}], csrf=csrf)
                assert "turn_id" in submitted
                assert await wait_until(lambda: len(delivered) == n+1, timeout=5)
            assert (await rpc(6, "session/close", session_id=sid, csrf=csrf))["state"] == "closed"
            assert await wait_until(lambda: len(delivered) == 5, timeout=4)
            assert "snapshot" in await rpc(7, "ui/attach", session_id=sid)

        assert called == [True, True, True]
        assert [t for t, _, _ in delivered] == ["session.turn"] * 4 + ["session.closed"]
        assert all(granted for _, _, granted in delivered)
        turns = [p["tool_calls"][0] for _, p, _ in delivered[:3]]
        assert [row["ok"] for row in turns] == [True, True, False]
        closed = delivered[-1][1]["turns"]
        assert turns == [row["tool_calls"][0] for row in closed[:3]]
        assert closed[3]["state"] == "failed" and closed[3]["negative"] is True
        assert delivered[3][1]["state"] == "failed"
        assert delivered[3][1]["tool_calls"] == closed[3]["tool_calls"]
        if active:
            assert closed[3]["tool_calls"][0]["ok"] is True
            assert re.fullmatch("sha256:[0-9a-f]{64}", closed[3]["tool_calls"][0]["result_digest"])
        else:
            assert closed[3]["tool_calls"] == []
        assert "result_digest" not in turns[-1]
        assert "local-test-reading" not in str(delivered)
        assert "result_digest" not in str(core.event_bus._journal)
        assert "result_digest" not in str(core.event_bus.audit_records())
        assert "result_digest" not in str(core.session_store.load(sid))
        if active:
            macs = [c["result_digest"] for c in turns[:2]]
            assert macs[0] != macs[1]
            for mac in macs:
                assert re.fullmatch("sha256:[0-9a-f]{64}", mac)
                assert mac != "sha256:" + hashlib.sha256(json.dumps("local-test-reading").encode()).hexdigest()
        else:
            assert "result_digest" not in str(delivered) and not core.event_bus.evidence._rows

        # Re-subscribe for the same authorized peer; these replay entries
        # were journaled without commitments, never with a reusable token.
        replay = await client.request("events/subscribe", {"topics": TOPICS, "since_seq": {sid: 0}})
        assert replay["replayed"] == 4
        assert await wait_until(lambda: len(delivered) == 9, timeout=4)
        assert [p["tool_calls"] for _, p, _ in delivered[5:]] == [r["tool_calls"] for r in closed]
        hidden = await client.request("events/subscribe", {
            "topics": TOPICS, "since_seq": {sid: 0}, "redact": ["tool_args", "file_content", "result_digest"],
        })
        assert hidden["replayed"] == 4
        assert await wait_until(lambda: len(delivered) == 13, timeout=4)
        assert "result_digest" not in str(delivered[9:])
        assert delivered[-1][1]["tool_calls"] == []
    finally:
        await observer._stop_event_delivery()
        for client in clients:
            await client.close()
