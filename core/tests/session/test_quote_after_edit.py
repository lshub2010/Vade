"""Proposed RFC-0019 opt-in: no new default shape on C-05 1.9.0."""

import json
from types import SimpleNamespace

import pytest

from vade.errors import VadeError
from vade.session.models import Message
from vade.session.rpc import SessionRPC
from vade.transport.connection import RpcError

from .test_parts import SESSION, _add_blob, _image, _log, _service


def peer(name):
    async def send(_event):
        pass

    return SimpleNamespace(connection_id=name, device_id="dev-1", auth_mode="browser_session",
                           send_event=send, read_only=False)


def text(body):
    return {"type": "text", "text": body}


def ref(message_id, body):
    return {"type": "quote", "message_id": message_id, "text": body[:120]}


async def attach(rpc, client, session=SESSION, *, opt=True):
    params = {"session_id": session, "last_seq": None}
    if opt:
        params["quote_v1"] = True
    return await rpc.dispatch(client, "ui/attach", params)


async def submit(rpc, client, parts, key="reply", session=SESSION):
    return await rpc.dispatch(client, "ui/submit", {
        "session_id": session, "client_msg_id": key, "content": parts,
    })


@pytest.mark.asyncio
async def test_authoritative_snapshot_reconnect_old_client_edit_and_regenerate(tmp_path):
    log = _log(tmp_path)
    rpc = SessionRPC(log)
    live, legacy = peer("a"), peer("b")
    body = "😀" * 118 + "\n答" + "后" * 60
    source, _ = await log.submit(SESSION, [text("😀" * 118), text("答" + "后" * 60)], "source")
    await log.wait_idle(SESSION)
    quote = ref(source.user_message_id, body)
    assert len(quote["text"]) == 120
    params = [quote, text("回复")]
    assert isinstance(await submit(rpc, live, params), RpcError)
    assert (await attach(rpc, live))["quote_v1"] is True
    assert "quote_v1" not in await attach(rpc, legacy, opt=False)
    assert isinstance(await submit(rpc, legacy, params), RpcError)
    result = await submit(rpc, live, params)
    await log.wait_idle(SESSION)
    retry = await submit(rpc, live, [dict(quote, text="different"), text("ignored")])
    assert retry["turn_id"] == result["turn_id"]  # idempotence BEFORE quote checks
    row = log.store.load(SESSION).messages[-2]
    assert list(row.parts) == params
    assert row.to_llm() == {"role": "user", "content": "> " + "😀" * 118 + "\n> 答\n回复"}
    older = (await attach(rpc, legacy, opt=False))["snapshot"]["messages"][-2]
    assert "parts" not in older and older["content"] == row.content
    assert "quote" not in older
    regenerated = await log.regenerate(SESSION, result["turn_id"], "again")
    await log.wait_idle(SESSION)
    assert regenerated["version"] == 2
    with pytest.raises(VadeError):
        await log.edit_resubmit(SESSION, row.id, [quote, text("swapped")], "edit")
    await log.edit_resubmit(SESSION, row.id, [text("修改")], "edit")
    await log.wait_idle(SESSION)
    await log.close()

    from vade.session.manager import SessionLog
    from vade.session.sqlite_store import SQLiteStore
    restarted = SessionLog(SQLiteStore(tmp_path / "sessions.db"))
    try:
        rows = (await attach(SessionRPC(restarted), peer("new")))["snapshot"]["messages"]
        original, edited = [r for r in rows if r["role"] == "user"][-2:]
        assert original["superseded_by"] == edited["id"]
        assert original["parts"] == params and edited["parts"] == [quote, text("修改")]
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_quote_validation_and_active_sink_are_session_scoped(tmp_path):
    log = _log(tmp_path)
    rpc = SessionRPC(log)
    live = peer("live")
    source, _ = await log.submit(SESSION, [text("original")], "s")
    await log.wait_idle(SESSION)
    assistant = log.store.load(SESSION).messages[-1]
    assert assistant.role == "assistant"
    quote = ref(source.user_message_id, "original")
    other = log.create_session().id
    assert (await attach(rpc, live))["quote_v1"] is True
    assert (await attach(rpc, live, other))["quote_v1"] is True
    cross = await submit(rpc, live, [quote, text("x")], session=other)
    assert cross.code == "INVALID_ARGUMENT" and cross.data["field"] == "content[0].message_id"
    assert not log.store.load(other).turns
    for malformed in (
        [quote], [quote, text("   ")], [text("x"), quote], [quote, quote, text("x")],
        [dict(quote, message_id="msg:" + quote["message_id"]), text("x")],
        [dict(quote, text="wrong"), text("x")], [dict(quote, text=" "), text("x")],
        [dict(quote, text="x" * 121), text("x")],
        [dict(quote, message_id="c" * 32), text("x")],
    ):
        refusal = await submit(rpc, live, malformed)
        assert refusal.code == "INVALID_ARGUMENT" and refusal.data["field"].startswith("content")
    assert len(log.store.load(SESSION).turns) == 1
    live.read_only = True
    assert (await submit(rpc, live, [quote, text("x")])).code == "READ_ONLY_SESSION"
    live.read_only = False
    live.csrf_required = True
    live.accepts_csrf = lambda _token: False
    denied = await rpc.dispatch(live, "ui/submit", {
        "client_msg_id": "new", "session_id": SESSION, "content": [quote, text("x")], "csrf": "invalid",
    })
    assert denied.code == "ORIGIN_MISMATCH"
    live.csrf_required = False
    assert "turn_id" in await submit(rpc, live, [ref(assistant.id, assistant.content), text("ok")])
    await log.wait_idle(SESSION)
    await rpc.dispatch(live, "ui/detach", {"session_id": SESSION})
    assert isinstance(await submit(rpc, live, [quote, text("x")], "detached"), RpcError)
    await attach(rpc, live)
    assert "quote_v1" not in await attach(rpc, live, opt=False)
    assert isinstance(await submit(rpc, live, [quote, text("x")], "downgrade"), RpcError)
    await log.close()


@pytest.mark.asyncio
async def test_legacy_attachment_keeps_readable_quote_and_ownership_checks(tmp_path):
    service = _service(tmp_path)
    log = _log(tmp_path, blobs=service)
    rpc, live = SessionRPC(log), peer("a")
    body = "<b>unsafe</b>\n![x](link)"
    source, _ = await log.submit(SESSION, [text(body)], "source")
    await log.wait_idle(SESSION)
    await attach(rpc, live)
    quote = ref(source.user_message_id, body)
    rejected = await submit(rpc, live, [quote, _image(_add_blob(service, device_id="dev-2"))])
    assert rejected.code == "PERMISSION_DENIED"
    image = _image(_add_blob(service))
    good = await submit(rpc, live, [quote, image])
    assert "turn_id" in good
    await log.wait_idle(SESSION)
    row = log.store.load(SESSION).messages[-2]
    legacy = row.to_snapshot()
    assert [part["type"] for part in legacy["parts"]] == ["text", "image"]
    assert "<b>" not in json.dumps(legacy) and "![" not in legacy["parts"][0]["text"]
    assert row.to_snapshot(quote_v1=True)["parts"] == [quote, image]
    assert row.to_llm()["content"][0] == legacy["parts"][0]
    await log.close()
    service.close()


@pytest.mark.parametrize("role,partial", [("tool", False), ("system", False),
                                         ("user", False), ("assistant", True)])
def test_non_conversation_sources_are_not_quotable(role, partial):
    from vade.session.quote import verify_quote

    message = Message(id="a" * 32, session_id="s", turn_id="t", role=role, content="preview", partial=partial)
    session = SimpleNamespace(id="s", messages=[message],
                              turns=[SimpleNamespace(id="t", user_message_id="b" * 32)])
    with pytest.raises(VadeError) as error:
        verify_quote(ref(message.id, "preview"), session)
    assert error.value.code == "INVALID_ARGUMENT"
