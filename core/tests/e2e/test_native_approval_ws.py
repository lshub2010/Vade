"""RFC-0030: an actual TLS + IK device decides, not a forged auth_mode.

The transport, CLI, allowlist, session stream and approval manager are real.
A script-only model and an in-memory preview stub exercise the actual turn
loop and C-19. There is no external provider or action outside loopback.
"""

from __future__ import annotations

import asyncio
import json
import re
import ssl
import time
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
from websockets.exceptions import ConnectionClosed
from websockets.asyncio.client import connect

from vade.admin.cli import main
from vade.crypto_gateway.session import CryptoSession
from vade.identity.store import load_or_create
from vade.llm.base import Delta, ToolCallDelta
from vade.llm.mock import MockLLMProvider
from vade.transport.framing import FrameType, decode_handshake, encode_handshake

from .test_ui_modules_ws import MANIFEST, _load_fake_module, live_core as _live_core

ARGS = {"preview": "示例", "values": [1, None, False]}


class _FixtureSocket:
    """Keep TLS reads and writes on one event loop, including the upgrade.

    websockets 17.4's sync TLS client can hang joining its reader after a
    failed upgrade, even with open_timeout. The loopback fixture already
    owns a live asyncio loop. Use its ordinary async WebSocket client with
    the same certificate, host checks, authentication and finite deadlines.
    Do not reconnect, retry a failed assertion or synthesize a reply.
    """

    def __init__(self, core, url, *, open_timeout=5, close_timeout=5, **options):
        self.loop = core._test_data_loop
        self.close_timeout = close_timeout

        async def open_socket():
            return await connect(url, open_timeout=open_timeout, close_timeout=close_timeout, **options)

        self.socket = self._wait(open_socket(), open_timeout + close_timeout)

    def _wait(self, operation, timeout):
        pending = asyncio.run_coroutine_threadsafe(operation, self.loop)
        try:
            return pending.result(timeout=timeout)
        except TimeoutError:
            pending.cancel()
            raise

    def send(self, data):
        self._wait(self.socket.send(data), 5)

    def recv(self, timeout):
        # Let asyncio finish cancellation before the module reader polls
        # again. Cancelling a WebSocket recv() is safe and doesn't drop data.
        return self._wait(asyncio.wait_for(self.socket.recv(), timeout), timeout + 1)

    def close(self):
        self._wait(self.socket.close(), self.close_timeout + 1)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class _Peer:
    """Reuse the production codec; keep synchronous RPCs and events separate."""

    def __init__(self, ws, identity, server_key):
        self.ws = ws
        self.counter = 0
        self.events = []
        self.channel = CryptoSession(identity.ffi, mode="ik", role="initiator",
                                     connection="module_initiated", remote_pub=server_key)
        ws.send(encode_handshake(self.channel.start()))
        self.channel.read_handshake(decode_handshake(ws.recv(timeout=5)))
        self.channel.establish()

    def read(self):
        while True:
            header, data = self.channel.open(self.ws.recv(timeout=5))
            if header.type is FrameType.HEARTBEAT:
                continue
            packet = json.loads(data)
            if header.type is FrameType.EVENT:
                self.events.append(packet["params"])
            return packet

    def rpc(self, method, **params):
        self.counter += 1
        envelope = {"jsonrpc": "2.0", "id": self.counter, "method": method, "params": params}
        self.ws.send(self.channel.seal(FrameType.RPC, json.dumps(envelope).encode()))
        while True:
            packet = self.read()
            if packet.get("id") == self.counter:
                return packet

    def event(self, kind, turn):
        for _ in range(100):
            for row in self.events:
                if row["type"] == kind and row["payload"].get("turn_id") == turn:
                    return row["payload"]
            self.read()
        pytest.fail("missing " + kind)


@contextmanager
def _serve(root, monkeypatch, *, tls=True):
    # Reuse the real socket fixture and fully stop it before offline changes.
    with contextmanager(_live_core.__wrapped__)(root, SimpleNamespace(param="wss" if tls else None), monkeypatch) as server:
        core, origin, url, _ = server

        context = ssl.create_default_context(cafile=str(root / "tls/server.crt")) if tls else None

        @contextmanager
        def peer(key):
            with _FixtureSocket(core, url, ssl=context) as socket:
                yield _Peer(socket, key, core.identity.public_key)

        yield core, peer, origin, url, context


def _enroll(root, name, capsys):
    identity = load_or_create(root / name)
    public = root / (name + ".pub")
    public.write_text(identity.public_key_hex + "\n", encoding="ascii")
    assert main(["trust-ui", "--data-dir", str(root), "--pubkey-file", str(public)]) == 0
    assert json.loads(capsys.readouterr().out)["device_id"] == "ui-" + identity.fp8
    return identity


def _attach(peer, session):
    answer = peer.rpc("ui/attach", session_id=session, native_approval_v1=True, last_seq=0)["result"]
    assert answer["native_approval_v1"] is True
    assert re.fullmatch("[0-9a-f]{32}", answer["approval_lease"])
    assert answer["snapshot"] is not None
    return answer


def _denied(reply):
    assert reply["error"]["code"] == "APPROVER_INVALID", reply


@contextmanager
def _demo(core, url, context, root):
    key = load_or_create(root / "demo")
    manifest = json.loads(json.dumps(MANIFEST))
    spec = manifest["capabilities"]["tools"][0]
    spec["name"], spec["risk"] = "preview", "high"
    spec["input_schema"]["properties"] = {"preview": {"type": "string"}, "values": {"type": "array"}}
    core.whitelist.add(manifest["module_id"], manifest["instance_id"], key.fp8, public_key=key.public_key)
    calls = []

    def stub(params):
        calls.append(params)
        return {"ok": True, "result": {"content": "preview"}}

    def propose(label):
        return [Delta(tool_calls=(ToolCallDelta(index=0, id=label, name="download__preview",
                                                arguments=json.dumps(ARGS)),))]

    core.loop.llm = MockLLMProvider([
        propose("first"), [Delta(text="completed")],
        propose("second"), [Delta(text="denied; continuing")],
        propose("third"), [Delta(text="expired; continuing")],
    ])
    with _load_fake_module().FakeModule(
        url, core.identity.public_key, identity_path=root / "demo",
        ssl_context=context, connector=lambda *args, **opts: _FixtureSocket(core, *args, **opts),
    ) as module:
        module.serve_requests({"tools/call": stub})
        assert module.register(manifest)["result"]["accepted"] is True
        yield calls


def test_ik_offer_once_then_revoke_and_restart(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    key = _enroll(tmp_path, "native", capsys)
    second = _enroll(tmp_path, "other", capsys)
    module = load_or_create(tmp_path / "module")
    with (_serve(tmp_path, monkeypatch) as (core, peer, origin, url, context),
          peer(key) as ui, _demo(core, url, context, tmp_path) as calls):
        core.whitelist.add("com.example.demo", "main", module.fp8, public_key=module.public_key)
        opened = ui.rpc("ui/attach", session_id=None, native_approval_v1=True)["result"]
        sid = opened["session_id"]
        assert not {"native_approval_v1", "approval_lease"} & opened.keys()
        assert "approval_lease" not in ui.rpc("ui/attach", session_id=sid, native_approval_v1=1)["result"]
        grant = _attach(ui, sid)
        turn = ui.rpc("ui/submit", session_id=sid, client_msg_id="first",
                      content=[{"type": "text", "text": "preview"}])["result"]["turn_id"]
        offer = ui.event("turn.approval_required", turn)
        assert offer["args"] == ARGS and offer["expires_at"] > time.time() * 1000
        proposal = dict(request_id=offer["request_id"], session_id=sid, scope="once",
                        decision="approve", approval_lease=grant["approval_lease"])
        for changes in ({"scope": "session"}, {"approval_lease": "0" * 32}, {"session_id": None}):
            _denied(ui.rpc("approval/decide", **{**proposal, **changes}))

        other_id = ui.rpc("ui/attach", session_id=None)["result"]["session_id"]
        other_lease = _attach(ui, other_id)["approval_lease"]
        _denied(ui.rpc("approval/decide", **{**proposal, "session_id": other_id, "approval_lease": other_lease}))
        with peer(second) as another:
            _attach(another, sid)
            _denied(another.rpc("approval/decide", **proposal))
        with peer(module) as worker:
            legacy = worker.rpc("ui/attach", session_id=sid, native_approval_v1=True)["result"]
            assert "approval_lease" not in legacy and "native_approval_v1" not in legacy
            assert legacy["snapshot"]["pending_approvals"][0]["args"] == {}
            _denied(worker.rpc("approval/decide", **proposal))

        with httpx.Client(trust_env=False, verify=context) as http:
            pair = http.post(origin + "/ui/session", headers={"Origin": origin},
                             json={"pair_code": core.pairing.create("browser")})
        assert pair.status_code == 200
        cookie = "__Host-ac_ui=" + pair.cookies["__Host-ac_ui"]
        with _FixtureSocket(core, url, origin=origin, additional_headers={"Cookie": cookie}, ssl=context) as browser:
            for tag, name, params in (
                (1, "ui/attach", {"session_id": sid, "native_approval_v1": True}),
                (2, "approval/decide", {**proposal, "csrf": pair.cookies["__Host-ac_csrf"]}),
            ):
                browser.send(json.dumps({"jsonrpc": "2.0", "id": tag, "method": name, "params": params}))
                while (reply := json.loads(browser.recv(timeout=5))).get("id") != tag:
                    pass
                if tag == 1:
                    assert "approval_lease" not in reply["result"]
                    assert reply["result"]["snapshot"]["pending_approvals"][0]["args_truncated"] is True
                else:
                    _denied(reply)

        fresh = _attach(ui, sid)
        [pending] = fresh["snapshot"]["pending_approvals"]
        assert pending["request_id"] == proposal["request_id"] and pending["args"] == ARGS
        assert pending["expires_at"] == offer["expires_at"]
        assert fresh["approval_lease"] != grant["approval_lease"]
        _denied(ui.rpc("approval/decide", **proposal))
        proposal["approval_lease"] = fresh["approval_lease"]
        assert ui.rpc("ui/detach", session_id=sid)["result"]["ok"]
        _denied(ui.rpc("approval/decide", **proposal))
        proposal["approval_lease"] = _attach(ui, sid)["approval_lease"]
        assert ui.rpc("approval/decide", **proposal)["result"] == {"ok": True}
        resolved = ui.event("turn.approval_resolved", turn)
        assert resolved["decision"] == "approve" and resolved["by"] == "ui-" + key.fp8
        assert ui.rpc("approval/decide", **proposal)["error"]["code"] == "INVALID_ARGUMENT"
        ui.event("turn.completed", turn)
        assert _attach(ui, sid)["snapshot"]["pending_approvals"] == []
        assert sum(r["type"] == "turn.approval_resolved" for r in ui.events) == 1
        assert len(calls) == 1

        with peer(second) as other:
            lease = _attach(other, sid)["approval_lease"]
            turn = other.rpc("ui/submit", session_id=sid, client_msg_id="second",
                             content=[{"type": "text", "text": "preview"}])["result"]["turn_id"]
            offer = other.event("turn.approval_required", turn)
            assert other.rpc("approval/decide", session_id=sid, scope="once", decision="deny",
                             request_id=offer["request_id"], approval_lease=lease)["result"] == {"ok": True}
            assert other.event("turn.approval_resolved", turn)["decision"] == "deny"
            other.event("turn.completed", turn)
            assert len(calls) == 1

            core.approvals.timeout_s = 0.25
            turn = other.rpc("ui/submit", session_id=sid, client_msg_id="third",
                             content=[{"type": "text", "text": "preview"}])["result"]["turn_id"]
            offer = other.event("turn.approval_required", turn)
            resolved = other.event("turn.approval_resolved", turn)
            assert resolved["decision"] == "deny" and resolved["by"] == "system"
            other.event("turn.completed", turn)
            assert len(calls) == 1
            assert other.rpc("approval/decide", session_id=sid, scope="once", decision="approve",
                             request_id=offer["request_id"], approval_lease=lease)["error"]["code"] == "INVALID_ARGUMENT"

    assert main(["revoke-ui", "--data-dir", str(tmp_path), "--id", "ui-" + key.fp8]) == 0
    with _serve(tmp_path, monkeypatch) as (core, peer, *_):
        assert not core.whitelist.allows(key.fp8)
        with pytest.raises(ConnectionClosed), peer(key):
            pytest.fail("revoked device connected")
        with peer(second) as other:
            assert _attach(other, sid)["approval_lease"] != lease
            _denied(other.rpc("approval/decide", **proposal))


def test_page_approval_uses_only_the_originating_live_attachment(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    key = _enroll(tmp_path, "ui", capsys)
    other = _enroll(tmp_path, "second", capsys)
    with (_serve(tmp_path, monkeypatch) as (core, peer, _, url, context),
          peer(key) as ui, peer(other) as second, _demo(core, url, context, tmp_path) as calls):
        sid = ui.rpc("ui/attach", session_id=None)["result"]["session_id"]
        page = dict(module_id=MANIFEST["module_id"], instance_id=MANIFEST["instance_id"],
                    page_id="queue", tool="preview", args=ARGS, session_id=sid, client_call_id="receipt")
        _denied(ui.rpc("ui/tool.call", **page))

        def submit():
            offer = ui.rpc("ui/tool.call", **page)["result"]
            approval = offer["approval"]
            assert approval["tool"] == MANIFEST["module_id"] + "/preview"
            assert approval["args"] == ARGS and approval["expires_at"] > time.time() * 1000
            return (
                dict(session_id=sid, scope="once", decision="approve", request_id=approval["request_id"]),
                dict(page, call_id=offer["call_id"], approval_id=approval["request_id"]),
            )

        lease = _attach(ui, sid)["approval_lease"]
        proposal, receipt = submit()
        fresh = _attach(second, sid)
        assert fresh["snapshot"]["pending_approvals"] == []
        _denied(second.rpc("approval/decide", approval_lease=fresh["approval_lease"], **proposal))
        with peer(key) as same_key:
            sibling = _attach(same_key, sid)
            _denied(same_key.rpc("approval/decide", approval_lease=sibling["approval_lease"], **proposal))
        assert ui.rpc("approval/decide", approval_lease=lease, **proposal)["result"] == {"ok": True}
        assert not calls
        assert second.rpc("ui/tool.call", **receipt)["error"]["code"] == "PERMISSION_DENIED"
        altered = {**receipt, "args": {**ARGS, "preview": "altered"}}
        assert ui.rpc("ui/tool.call", **altered)["error"]["code"] == "PERMISSION_DENIED"
        assert not calls
        assert ui.rpc("ui/tool.call", **receipt)["result"]["status"] == "ok"
        assert ui.rpc("ui/tool.call", **receipt)["error"]["code"] == "NOT_FOUND"
        for resolved in (True, False):
            proposal, receipt = submit()
            if resolved:
                assert ui.rpc("approval/decide", approval_lease=lease, **proposal)["result"]["ok"]
            lease = _attach(ui, sid)["approval_lease"]
            if not resolved:
                _denied(ui.rpc("approval/decide", approval_lease=lease, **proposal))
            assert ui.rpc("ui/tool.call", **receipt)["error"]["code"] == "PERMISSION_DENIED"
        assert len(calls) == 1
        assert not any(row["type"].startswith("turn.approval_") for row in ui.events)

        # Revoke while an offer is live; the remaining device never inherits it.
        proposal, _ = submit()
        assert core.whitelist.revoke(key.fp8) == ("ui-" + key.fp8,)
        with pytest.raises(ConnectionClosed):
            while True:
                ui.ws.recv(timeout=5)
        _denied(second.rpc("approval/decide", approval_lease=fresh["approval_lease"], **proposal))
        assert len(calls) == 1


def test_ik_without_wss_cannot_negotiate_native_ui(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    key = _enroll(tmp_path, "ui", capsys)
    with _serve(tmp_path, monkeypatch, tls=False) as (_, peer, *_), peer(key) as ui:
        reply = ui.rpc("ui/attach", session_id=None, native_approval_v1=True)
        assert reply["error"]["code"] == "PERMISSION_DENIED"


def test_fixture_does_not_fall_back_when_wss_certificate_is_untrusted(tmp_path, monkeypatch):
    from vade.identity.tls import ensure_certificates

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    unrelated, _ = ensure_certificates(None, None, tmp_path / "other")
    with _serve(tmp_path, monkeypatch) as (core, _, _, url, _):
        with pytest.raises(ssl.SSLCertVerificationError):
            with _FixtureSocket(core, url, ssl=ssl.create_default_context(cafile=unrelated)):
                pytest.fail("an unrelated issuer must not open a UI WebSocket")
