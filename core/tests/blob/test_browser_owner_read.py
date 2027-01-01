"""Defensive browser-owner contract checks through the real BlobApp."""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json

import pytest

from vade.blob.auth import CSRF_HEADER
from vade.blob.http import BROWSER_OWNER_READ_BODY_MAX, BROWSER_OWNER_READ_PATH as PATH
from vade.blob.ids import blob_path, new_blob_id, thumb_path

from .conftest import CSRF_VALUE, ORIGIN, cookie_headers
from .images import png, webp_lossless

OWNER = "ui-0123456789abcdef"
OTHER = "ui-fedcba9876543210"
TOKEN = "local-cookie-owner-test"
FULL = b"owned retained synthetic attachment\n"


def upload(env, *, image=False, downgraded=False, file_mime="text/html"):
    # Exercise the existing real cookie upload path to assign ownership.
    body = png() if image or downgraded else FULL
    digest = hashlib.sha256(body).hexdigest()
    mime = "image/png" if image or downgraded else file_mime
    payload = {"kind": "image" if image else "file", "mime": mime, "name": "saved.png" if image or downgraded else "saved.txt",
               "sha256": digest, "size": len(body)}
    if image or downgraded:
        payload.update(width=8, height=8)
    headers = cookie_headers(env, token=TOKEN, device=OWNER)
    began = env.client.post("/ui/blob", headers=headers, body=json.dumps(payload).encode())
    assert began.status == 201, began.json
    path = "/ui/blob/upload/" + began.json["upload_id"]
    part = env.client.put(path + "?offset=0", headers={**headers, "content-type": "application/octet-stream"}, body=body)
    assert part.status == 200, part.json
    done = env.client.post(path + "/complete", headers=headers, body=json.dumps({"sha256": digest, "size": len(body)}).encode())
    assert done.status == 201, done.json
    return done.json["file_id"], body


def read(env, file_id, *, variant="stored", headers=None):
    if headers is None:
        headers = cookie_headers(env, token=TOKEN, device=OWNER)
    return env.client.post(PATH, headers=headers, body=json.dumps({"file_id": file_id, "variant": variant}).encode())


@pytest.mark.parametrize("old_failure", [False, True], ids=["new-turn", "reopen-failed-turn"])
def test_text_attachment_and_followup_reach_string_only_model(tmp_path, env, old_failure):
    from types import SimpleNamespace

    from vade.session import install
    from vade.session.models import TurnState
    from ..model.helpers import chat_manifest, make_config, registry_of

    fid, body = upload(env, file_mime="text/plain")
    parts = [{"type": "text", "text": "附件"},
             {"type": "file", "file_id": fid, "mime": "text/plain", "name": "saved.txt", "size": len(body)},
             {"type": "text", "text": "请确认"}]
    hint = "附件\n[file: saved.txt · text/plain]\n请确认"
    requests = []

    async def chat(target, method, params, deadline_ms):
        messages = params["args"]["messages"]
        requests.append([m["content"] for m in messages if m["role"] == "user"])
        # Simulate the original module refusal to seed a persisted failed turn.
        if (old_failure and len(requests) == 1) or any(
            m.get("content") is not None and not isinstance(m["content"], str) for m in messages
        ):
            return {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "expected text"}}
        return {"ok": True, "result": {"message": {"content": "ok"}}}

    def open_log():
        config = make_config(**{"core.data_dir": str(tmp_path / "core"), "llm.provider": "module",
                                "llm.fallback_to_builtin": False})
        app = SimpleNamespace(config=config, blob=env.service, registry=registry_of(chat_manifest()),
                              module_caller=SimpleNamespace(call=chat))
        install(app)
        return app.session

    async def scenario():
        log = open_log()
        try:
            sid = log.create_session().id
            first, _ = await log.submit(sid, parts, "first", device_id=OWNER)
            await log.wait_idle(sid)
            row = log.store.find_turn(sid, first.id)
            if old_failure:
                assert row.state is TurnState.FAILED and row.error_code == "INVALID_ARGUMENT"
                await log.close()
                log = open_log()
            else:
                assert row.state is TurnState.COMPLETED
                assert requests == [[hint]]
            second, _ = await log.submit(sid, [{"type": "text", "text": "继续"}], "next", device_id=OWNER)
            await log.wait_idle(sid)
            assert log.store.find_turn(sid, second.id).state is TurnState.COMPLETED
            assert requests[1:] == [[hint, "继续"]]
            assert log.store.load(sid).messages[0].wire_parts() == parts
            assert log.snapshot(sid)["messages"][0]["parts"] == parts
        finally:
            await log.close()

    asyncio.run(scenario())
    assert env.service.store.get_blob(fid).pinned
    assert read(env, fid).body == body
    assert read(env, fid, headers=cookie_headers(env, device=OTHER)).status == 404


def test_capability_is_explicit_scoped_and_not_authentication(env):
    headers = {"origin": ORIGIN, "sec-fetch-site": "same-origin"}
    probe = env.client.request("OPTIONS", PATH, headers=headers)
    assert probe.status == 204
    assert probe.header("x-vade-blob-read") == "owner-post-v1"
    assert probe.header("cache-control") == "no-store"
    for url, context in (
        (PATH + "?ignored=1", headers), ("/ui/blob", headers),
        (PATH, {"origin": ORIGIN, "sec-fetch-site": "same-site"}), (PATH, {}),
    ):
        assert env.client.request("OPTIONS", url, headers=context).header("x-vade-blob-read") is None
    assert read(env, new_blob_id(), headers={**headers, "content-type": "application/json"}).status == 401


@pytest.mark.parametrize("read_only", [False, True])
def test_same_owner_reads_inert_download_without_mutating_record(env, read_only):
    fid, data = upload(env)
    before = env.service.store.get_blob(fid)
    h = cookie_headers(env, token=TOKEN, device=OWNER, read_only=read_only)
    result = read(env, fid, headers=h)
    assert result.status == 200 and result.body == data
    expected = {
        "x-vade-blob-read": "owner-post-v1", "x-vade-file-id": fid, "x-vade-blob-variant": "stored",
        "content-type": "application/octet-stream", "content-length": str(len(data)),
        "x-content-type-options": "nosniff", "cross-origin-resource-policy": "same-origin",
        "cache-control": "private, no-store", "etag": f'"sha256:{hashlib.sha256(data).hexdigest()}"',
    }
    assert {key: result.header(key) for key in expected} == expected
    assert result.header("content-disposition").startswith("attachment;")
    assert env.service.store.get_blob(fid) == before


def test_image_stored_and_existing_retained_derivative(env):
    fid, data = upload(env, image=True)
    digest = hashlib.sha256(data).hexdigest()
    derivative = webp_lossless(width=4, height=4)
    # Existing derivative cache; the production codec is intentionally optional.
    thumb_path(env.service.root, digest).write_bytes(derivative)
    result = read(env, fid)
    assert result.status == 200 and result.body == data and result.header("content-type") == "image/png"
    result = read(env, fid, variant="thumbnail")
    assert result.status == 200 and result.body == derivative
    assert result.header("content-type") == "image/webp"
    assert result.header("content-length") == str(len(derivative))
    assert result.header("etag") == f'"sha256:{digest}-thumb"'
    assert result.header("x-vade-blob-variant") == "thumbnail"


def test_downgraded_retained_image_is_downloadable_but_has_no_thumbnail(env):
    fid, data = upload(env, downgraded=True)
    got = read(env, fid)
    assert got.status == 200 and got.body == data and got.header("content-type") == "image/png"
    assert got.header("content-disposition").startswith("attachment;")
    assert read(env, fid, variant="thumbnail").status == 415


def test_default_legacy_scope_unchanged_and_new_owner_check_independent(env, monkeypatch):
    fid, data = upload(env)
    assert env.app.settings.read_scope == "core"
    h = cookie_headers(env, token=TOKEN, device=OTHER)
    assert env.client.get("/ui/blob/" + fid, headers=h).body == data
    assert env.client.head("/ui/blob/" + fid, headers=h).header("x-vade-file-id") == fid
    def never_called(*args, **kwargs):
        raise AssertionError("a foreign owner must be denied before any content lookup")
    monkeypatch.setattr(env.app, "_browser_open", never_called)
    unknown = read(env, new_blob_id(), headers=h)
    denied = read(env, fid, headers=h)
    assert unknown.status == denied.status == 404
    assert unknown.body == denied.body
    assert denied.header("x-vade-file-id") is None


@pytest.mark.parametrize(("case", "status", "code"), [
    ("no-cookie", 401, "AUTH_FAILED"), ("bad-cookie", 401, "AUTH_FAILED"),
    ("revoked", 401, "AUTH_FAILED"), ("malformed-owner", 401, "AUTH_FAILED"),
    ("bearer", 401, "AUTH_FAILED"), ("mixed-authorization", 401, "AUTH_FAILED"),
    ("duplicate-identity-cookie", 401, "AUTH_FAILED"),
    ("no-csrf", 403, "ORIGIN_MISMATCH"), ("bad-csrf", 403, "ORIGIN_MISMATCH"),
    ("mismatched-csrf-binding", 403, "ORIGIN_MISMATCH"),
    ("wrong-origin", 403, "ORIGIN_MISMATCH"), ("no-origin", 403, "ORIGIN_MISMATCH"),
    ("no-fetch-site", 403, "ORIGIN_MISMATCH"), ("same-site", 403, "ORIGIN_MISMATCH"),
])
def test_browser_read_requires_each_gate(env, case, status, code):
    fid, _ = upload(env)
    h = cookie_headers(env, token=TOKEN, device=OWNER)
    if case == "no-cookie":
        h.pop("cookie")
    elif case == "bad-cookie":
        h["cookie"] = h["cookie"].replace(TOKEN, "unknown-local-cookie")
    elif case == "revoked":
        env.sessions[TOKEN]["revoked"] = True
    elif case == "malformed-owner":
        env.sessions[TOKEN]["device_id"] = "ui-unknown"
    elif case == "bearer":
        h = env.json_headers()
    elif case == "mixed-authorization":
        h["authorization"] = "invalid"
    elif case == "duplicate-identity-cookie":
        h["cookie"] += f"; __Host-ac_ui={TOKEN}"
    elif case == "no-csrf":
        h.pop(CSRF_HEADER)
    elif case == "bad-csrf":
        h[CSRF_HEADER] = "wrong"
    elif case == "mismatched-csrf-binding":
        h[CSRF_HEADER] = "wrong"
        h["cookie"] = h["cookie"].replace(CSRF_VALUE, "wrong")
    elif case == "wrong-origin":
        h["origin"] = "https://other.invalid"
    elif case == "no-origin":
        h.pop("origin")
    elif case == "no-fetch-site":
        h.pop("sec-fetch-site")
    elif case == "same-site":
        h["sec-fetch-site"] = "same-site"
    result = read(env, fid, headers=h)
    assert (result.status, result.json["code"]) == (status, code)
    assert result.header("x-vade-file-id") is None


def test_strict_body_headers_variants_and_no_original(env):
    fid, _ = upload(env)
    h = cookie_headers(env, token=TOKEN, device=OWNER)
    for body, status in (
        (json.dumps({"file_id": fid, "variant": "original"}).encode(), 400),
        (json.dumps({"file_id": fid, "variant": "stored", "owner": OWNER}).encode(), 400),
        (b'{"file_id":"unused","file_id":"two","variant":"stored"}', 400),
        (b" " * (BROWSER_OWNER_READ_BODY_MAX + 1), 413),
        (b'{"file_id":"invalid","variant":"stored"}', 404),
        (b"[]", 400), (b"not-json", 400),
    ):
        assert env.client.post(PATH, headers=h, body=body).status == status
    body = json.dumps({"file_id": fid, "variant": "stored"}).encode()
    assert env.client.post(PATH + "?v=thumb", headers=h, body=body).status == 400
    for key, value in (("range", "bytes=0-2"), ("if-none-match", '"saved"'), ("content-encoding", "gzip")):
        assert env.client.post(PATH, headers={**h, key: value}, body=body).status == 400
    assert env.client.post(PATH, headers={**h, "content-type": "text/plain"}, body=body).status == 415
    assert read(env, fid, variant="thumbnail", headers=h).status == 415


def test_nonclean_or_disabled_is_not_readable(env, monkeypatch):
    fid, _ = upload(env)
    blob = env.service.store.get_blob(fid)
    original_get = env.service.store.get_blob
    for scan in ("pending", "infected"):
        monkeypatch.setattr(env.service.store, "get_blob", lambda key, scan=scan: dataclasses.replace(blob, scan=scan))
        assert read(env, fid).status == 404
    monkeypatch.setattr(env.service.store, "get_blob", original_get)
    monkeypatch.setattr(env.app, "settings", dataclasses.replace(env.app.settings, enabled=False))
    assert read(env, fid).status == 404

def test_cookie_revoked_while_awaiting_body_cannot_read(env, monkeypatch):
    fid, _ = upload(env)
    h = cookie_headers(env, token=TOKEN, device=OWNER)
    body = json.dumps({"file_id": fid, "variant": "stored"}).encode()
    events = []

    async def receive():
        env.sessions[TOKEN]["revoked"] = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(event):
        events.append(event)

    def fail_if_authorized(*args, **kwargs):
        raise AssertionError("revoked cookie reached the store")

    monkeypatch.setattr(env.service, "browser_owner_stat", fail_if_authorized)
    asyncio.run(env.app({"type": "http", "method": "POST", "path": PATH,
                         "headers": [(k.encode(), v.encode()) for k, v in h.items()]}, receive, send))
    assert events[0]["status"] == 401
    assert json.loads(events[1]["body"])["code"] == "AUTH_FAILED"


@pytest.mark.parametrize("receive_state", ["timeout", "disconnect"])
def test_owner_body_incomplete_is_bounded_before_storage(env, monkeypatch, receive_state):
    h = cookie_headers(env, token=TOKEN, device=OWNER)
    events = []

    async def receive():
        if receive_state == "timeout":
            await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(event):
        events.append(event)

    def no_storage(*args, **kwargs):
        raise AssertionError("incomplete body reached the attachment store")

    monkeypatch.setattr("vade.blob.http._BROWSER_OWNER_BODY_SECONDS", 0.01)
    monkeypatch.setattr(env.service, "browser_owner_stat", no_storage)
    asyncio.run(env.app({"type": "http", "method": "POST", "path": PATH,
                         "headers": [(k.encode(), v.encode()) for k, v in h.items()]}, receive, send))
    assert events[0]["status"] == 400
    assert json.loads(events[1]["body"])["code"] == "INVALID_ARGUMENT"


def test_thumbnail_only_uses_open_retained_file_without_cache_writes(env, monkeypatch):
    fid, data = upload(env, image=True)
    digest = hashlib.sha256(data).hexdigest()
    derivative = webp_lossless(width=4, height=4)

    def fake_codec(handle, _px):
        assert handle.read() == data
        return derivative

    monkeypatch.setattr("vade.blob.http.derive_thumb", fake_codec)
    result = read(env, fid, variant="thumbnail")
    assert result.status == 200 and result.body == derivative
    assert not thumb_path(env.service.root, digest).exists()


@pytest.mark.parametrize("target", ["retained", "cached"])
def test_browser_read_refuses_redirected_local_store_leaf(env, monkeypatch, tmp_path, target):
    fid, data = upload(env, image=True)
    digest = hashlib.sha256(data).hexdigest()
    path = blob_path(env.service.root, digest) if target == "retained" else thumb_path(env.service.root, digest)
    outside = tmp_path / "synthetic-local-fixture"
    outside.write_bytes(data)
    path.unlink(missing_ok=True)
    try:
        path.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("test host cannot create symlinks")
    def never_decode(*args):
        raise AssertionError("untrusted local file must not reach the renderer")
    monkeypatch.setattr("vade.blob.http.derive_thumb", never_decode)
    assert read(env, fid, variant="thumbnail").status == 410
