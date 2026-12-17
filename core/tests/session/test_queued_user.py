"""RFC-0022: live user input is a transient per-UI projection only."""

import asyncio
import json

import pytest

from vade.session.rpc import SessionRPC
from vade.transport.connection import MAX_REPLY_BYTES

from .test_parts import SESSION, _add_blob, _image, _log, _service
from .test_quote_after_edit import peer, ref, submit, text


async def watch(rpc, name, *, opt=True, quote=False, mode="browser_session",
                sid=SESSION, cursor=None, device="dev-2"):
    client = peer(name)
    client.auth_mode = mode
    client.device_id = device
    client.read_only = True  # existing read access suffices, never grants write
    client.frames = []

    async def capture(frame):
        client.frames.append(frame)

    client.send_event = capture
    params = {"session_id": sid, "last_seq": cursor, "quote_v1": quote}
    if opt is not None:
        params["queued_user_v1"] = opt
    result = await rpc.dispatch(client, "ui/attach", params)
    return client, result


def queued(client):
    return [f["params"] for f in client.frames if f["params"]["type"] == "turn.queued"]


@pytest.mark.asyncio
async def test_body_is_live_ui_and_session_scoped_and_never_in_replay(tmp_path):
    log = _log(tmp_path)
    rpc = SessionRPC(log)
    try:
        other = log.create_session().id
        viewer, initial = await watch(rpc, "watch", mode="device_key")
        assert initial["queued_user_v1"] is True and "quote_v1" not in initial
        sibling, _ = await watch(rpc, "sibling", sid=other)
        legacy = []
        for i, options in enumerate(({"opt": False}, {"opt": None}, {"opt": 1},
                                     {"opt": "true"}, {"device": None}, {"mode": "module_key"})):
            client, result = await watch(rpc, f"legacy-{i}", **options)
            assert "queued_user_v1" not in result
            legacy.append(client)
        assert (await submit(rpc, viewer, [text("not a grant")])).code == "READ_ONLY_SESSION"
        first, _ = await log.submit(SESSION, [text("hello 🌊")], "same")
        await log.wait_idle(SESSION)
        await log.submit(SESSION, [text("ignored duplicate")], "same")
        await asyncio.sleep(0)
        [event] = queued(viewer)
        message = log.get_session(SESSION).messages[0]
        assert event["payload"]["user_message"] == message.to_snapshot()
        assert message.id == first.user_message_id
        assert event["session_id"] == message.session_id == SESSION
        assert "parts" not in event["payload"]["user_message"]
        assert not queued(sibling)
        assert all("user_message" not in queued(c)[0]["payload"] for c in legacy)
        assert all("user_message" not in e.payload for e in log.store.read_since(SESSION, 0))
        # Legacy cursor replay stays pointer-only. Upgraded clients that missed
        # a queued row get the canonical snapshot, not a replay-only hole.
        old, replay = await watch(rpc, "old", opt=None, cursor=initial["from_seq"])
        assert replay["snapshot"] is None
        assert "user_message" not in queued(old)[0]["payload"]
        missed, resync = await watch(rpc, "missed", cursor=initial["from_seq"])
        assert resync["snapshot"]["messages"][0] == message.to_snapshot()
        assert not queued(missed)
        _, incremental = await watch(rpc, "incremental", cursor=resync["from_seq"])
        assert incremental["snapshot"] is None  # no new input, replay still available
        # A new attach without the opt-in replaces and retires the old sink.
        await rpc.dispatch(viewer, "ui/attach", {"session_id": SESSION})
        await log.submit(SESSION, [text("next")], "next")
        await log.wait_idle(SESSION)
        await asyncio.sleep(0)
        assert "user_message" not in queued(viewer)[-1]["payload"]
        assert queued(missed)[-1]["payload"]["user_message"]["content"] == "next"
    finally:
        await log.close()


@pytest.mark.asyncio
async def test_structured_quotes_are_negotiated_independently_and_regeneration_reuses_id(tmp_path):
    service = _service(tmp_path)
    log = _log(tmp_path, blobs=service)
    rpc = SessionRPC(log)
    try:
        first, _ = await log.submit(SESSION, [text("<source>")], "first")
        await log.wait_idle(SESSION)
        structured, _ = await watch(rpc, "structured", quote=True)
        plain, _ = await watch(rpc, "plain")
        quote = ref(first.user_message_id, "<source>")
        parts = [quote, text("reply")]
        current, _ = await log.submit(SESSION, parts, "reply", quote_v1=True)
        await log.wait_idle(SESSION)
        await log.regenerate(SESSION, current.id, "again")
        await log.wait_idle(SESSION)
        await log.edit_resubmit(SESSION, current.user_message_id, [text("edited")], "change")
        await log.wait_idle(SESSION)
        image = _image(_add_blob(service))
        await log.submit(SESSION, [quote, image], "picture", quote_v1=True, device_id="dev-1")
        await log.wait_idle(SESSION)
        await asyncio.sleep(0)
        rows = {m.id: m for m in log.get_session(SESSION).messages}
        for client in (structured, plain):
            initial, retry, edit, picture = [e["payload"] for e in queued(client)]
            assert "user_message" not in retry
            assert retry["user_message_id"] == initial["user_message_id"]
            assert initial["user_message"]["superseded_by"] is None
            for msg in (edit, picture):
                # In particular edit's message seq is the FIRST event of
                # the batch (message.edited), not turn.queued's later seq.
                expected = rows[msg["user_message_id"]].to_snapshot(quote_v1=client is structured)
                assert msg["user_message"] == expected
        assert queued(structured)[0]["payload"]["user_message"]["parts"] == parts
        assert "parts" not in queued(plain)[0]["payload"]["user_message"]
        legacy_parts = queued(plain)[-1]["payload"]["user_message"]["parts"]
        assert [p["type"] for p in legacy_parts] == ["text", "image"]
        assert "<source>" not in legacy_parts[0]["text"]
    finally:
        await log.close()
        service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["海🌊" * 15000, "\x02\"\n" * 10000])
async def test_projection_bounds_the_actual_escaped_frame_not_codepoint_count(tmp_path, body):
    log = _log(tmp_path)
    try:
        viewer, _ = await watch(SessionRPC(log), "bounded")
        await log.submit(SESSION, [text(body)], "large")
        await log.wait_idle(SESSION)
        await asyncio.sleep(0)
        [frame] = [f for f in viewer.frames if f["params"]["type"] == "turn.queued"]
        payload = frame["params"]["payload"]
        assert payload["user_message_truncated"] is True
        assert "parts" not in payload["user_message"]
        shown = payload["user_message"]["content"]
        assert shown != body and body.startswith(shown)
        assert 0 < len(json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode()) <= MAX_REPLY_BYTES
        assert log.get_session(SESSION).messages[0].content == body
        assert all("user_message_truncated" not in e.payload for e in log.store.read_since(SESSION, 0))
    finally:
        await log.close()
