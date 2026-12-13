"""Only the original live notification handler can attest its own grant."""
import asyncio

import pytest

from vade_sdk import ModuleApp
from vade_sdk.transport import Client, in_live_config_grant


@pytest.mark.parametrize("change", [
    "none", "old-link", "revoked", "same-link-new-grant", "closed", "draining",
    "late-grant", "request", "wrong-revision", "boolean", "negative", "wrong-module",
])
async def test_scoped_config_origin(change):
    app = ModuleApp("com.example.notes", "1.0.0", role="evolve")
    other = ModuleApp("com.example.other", "1.0.0", role="evolve")
    link = Client(app, "", None, None)
    app._transport = link
    app._granted_topics = frozenset({"session.closed"})
    params = {"revision": {"wrong-revision": "1", "boolean": True, "negative": -1}.get(change, 1),
              "values": {"size": 3}}
    frame = {"method": "module/config", "params": params}
    if change == "request":
        frame["id"] = 1
    if change == "late-grant":
        app._granted_topics = frozenset()
    seen = []

    async def child():
        assert not in_live_config_grant(app)

    async def configure(revision, values):
        seen.append(in_live_config_grant(other if change == "wrong-module" else app))
        await asyncio.create_task(child())
        app._subscription_generation += 1
        assert not in_live_config_grant(app)

    app.on_config(configure)
    link._dispatch(frame)
    if change == "old-link":
        app._transport = Client(app, "", None, None)
    elif change == "revoked":
        await app._stop_event_delivery()
    elif change == "same-link-new-grant":
        app._subscription_generation += 1
    elif change == "closed":
        link._closed.set()
    elif change == "draining":
        app.begin_drain(50)
    elif change == "late-grant":
        app._granted_topics = frozenset({"session.closed"})
    await asyncio.gather(*link._tasks)
    assert seen == [change == "none"]
    assert not in_live_config_grant(app)
    await app.dispatch_config(9, {})
    assert seen[-1] is False


async def test_inflight_callback_cannot_cross_revocation_even_on_same_link():
    app = ModuleApp("com.example.notes", "1.0.0", role="evolve")
    app._transport = link = Client(app, "", None, None)
    app._granted_topics = frozenset({"session.closed", "session.turn"})
    started, resume = asyncio.Event(), asyncio.Event()
    seen = []

    async def configure(*_):
        seen.append(in_live_config_grant(app))
        started.set()
        await resume.wait()
        seen.append(in_live_config_grant(app))

    app.on_config(configure)
    link._dispatch({"method": "module/config", "params": {"revision": 1, "values": {}}})
    await asyncio.wait_for(started.wait(), timeout=1)
    await app._stop_event_delivery()
    app._granted_topics = frozenset({"session.closed", "session.turn"})
    resume.set()
    await asyncio.gather(*link._tasks)
    assert seen == [True, False]
