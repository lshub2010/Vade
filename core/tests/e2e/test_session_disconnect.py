"""AC-11: a normal WS close ends only this socket's session subscriptions."""

from __future__ import annotations

import asyncio
import json
import time

import httpx

from vade.identity.pairing import Purpose
from .test_ui_modules_ws import live_core, _recv_reply


def test_closing_one_of_two_attached_sockets_retires_only_its_workers(live_core):
    from websockets.sync.client import connect

    app, origin, url, _ = live_core
    log = app.session
    rpc = app.session_rpc
    pair = httpx.post(origin + "/ui/session", headers={"Origin": origin},
                      json={"pair_code": app.pairing.create(Purpose.BROWSER)}, timeout=5)
    assert pair.status_code == 200
    headers = {"Cookie": "__Host-ac_ui=" + pair.cookies["__Host-ac_ui"]}
    csrf = pair.cookies["__Host-ac_csrf"]

    def request(ws, tag, method, **params):
        ws.send(json.dumps({"jsonrpc": "2.0", "id": tag, "method": method, "params": params}))
        return _recv_reply(ws, tag)["result"]

    async def bindings():
        # Inspect on the server's own loop. Keep task handles, not the session data.
        return {(cid, sid): log._sinks[sid][sink_id]._task
                for (cid, sid), sink_id in rpc._sinks.items()}

    def observe():
        return asyncio.run_coroutine_threadsafe(bindings(), log.loop).result(timeout=2)

    def wait_for(predicate):
        deadline = time.monotonic() + 3
        while not predicate():
            assert time.monotonic() < deadline
            time.sleep(0.01)

    # Same authenticated device, separate tabs. Device-wide cleanup is incorrect.
    with connect(url, origin=origin, additional_headers=headers) as kept:
        with connect(url, origin=origin, additional_headers=headers) as leaving:
            session = request(kept, 1, "ui/attach", session_id=None, csrf=csrf)["session_id"]
            survivor = observe()
            assert len(survivor) == 1
            request(leaving, 2, "ui/attach", session_id=session)
            request(leaving, 3, "ui/attach", session_id=session)
            other = request(leaving, 4, "ui/attach", session_id=None, csrf=csrf)["session_id"]
            all_workers = observe()
            retired = [task for key, task in all_workers.items() if key not in survivor]
            assert len(retired) == 2 and all(not task.done() for task in retired)
        wait_for(lambda: observe() == survivor and all(task.done() for task in retired))
        assert log.attached_count(session) == 1 and log.attached_count(other) == 0
        assert not next(iter(survivor.values())).done()
        # The survivor still receives events and can detach as usual.
        kept.send(json.dumps({"jsonrpc": "2.0", "id": 5, "method": "session/rename",
                              "params": {"session_id": session, "title": "Still attached", "csrf": csrf}}))
        reply = updated = False
        deadline = time.monotonic() + 3
        while not (reply and updated):
            frame = json.loads(kept.recv(timeout=max(0, deadline - time.monotonic())))
            if frame.get("id") == 5:
                assert frame["result"]["ok"] is True
                reply = True
            elif frame.get("params", {}).get("type") == "session.updated":
                assert frame["params"]["session_id"] == session
                assert frame["params"]["payload"]["title"] == "Still attached"
                updated = True
        assert request(kept, 6, "ui/detach", session_id=session) == {"ok": True}
        assert observe() == {}
