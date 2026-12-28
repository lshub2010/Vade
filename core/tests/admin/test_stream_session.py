"""The SSE listener must stop using an expired or invalidated session."""
import asyncio

import pytest

from .conftest import ADMIN_HOST, ORIGIN, client_for, login_with_device, new_device
from vade.admin.app import COOKIE_NAME


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["logout", "expired", "device_removed", "password", "browser", "quiet"])
async def test_stream_rechecks_its_original_session_before_each_frame(ctx, app, reason):
    headers = [(b"host", ADMIN_HOST.encode()), (b"origin", ORIGIN.encode()), (b"last-event-id", b"0")]
    if reason == "browser":
        token = ctx.sessions.issue(mode="browser")["access_token"]
        headers.append((b"cookie", f"{COOKIE_NAME}={token}".encode()))
    else:
        dev, key = new_device(ctx)
        async with client_for(app) as client:
            token = (await login_with_device(client, ctx, dev, key)).json()["access_token"]
        headers.append((b"authorization", f"Bearer {token}".encode()))
    session = ctx.sessions.resolve(token)
    assert session
    ctx.stream.ping_s = 0.01
    ctx.stream.publish("node.upsert", {"id": "before"})
    if reason != "quiet":
        ctx.stream.publish("node.upsert", {"id": "after"})
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "GET", "scheme": "https", "path": "/admin/api/stream", "query_string": b"",
        "headers": headers, "client": ("127.0.0.1", 48000), "server": ("127.0.0.1", 8444),
    }
    frames = []
    ended = False

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        nonlocal ended
        if message["type"] == "http.response.start":
            response_headers = dict(message["headers"])
            assert message["status"] == 200
            assert response_headers[b"content-type"].startswith(b"text/event-stream")
            assert response_headers[b"x-content-type-options"] == b"nosniff"
        elif not message.get("more_body", False):
            ended = True
        elif message.get("body"):
            frames.append(message["body"])
            if reason == "expired":
                session.expires_at = 0
            elif reason == "device_removed":
                ctx.sessions.revoke_device(session.device_id)
            elif reason == "password":
                ctx.sessions.revoke_all()
            else:
                ctx.sessions.logout(session)

    await asyncio.wait_for(app(scope, receive, send), timeout=2)
    assert ended and len(frames) == 1 and b"before" in frames[0]
    assert not ctx.stream._subscribers
