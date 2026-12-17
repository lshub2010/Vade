"""Opt-in subscriptions run only on a granted connection, not on import."""
import asyncio

import pytest

from vade_sdk import ModuleApp, ToolError
from vade_sdk import transport


TOPICS = ["session.turn", "session.closed"]


class EventApp(ModuleApp):
    def manifest(self):
        return {**super().manifest(), "subscriptions": TOPICS}


class Link:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    async def request(self, method, params, *, timeout):
        assert 0 < timeout <= 15
        self.calls.append((method, params))
        if method == "events/subscribe":
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply
        if method == "module/register":
            return {"accepted": True}
        if method == "skill/proposal":
            return {"status": "pending"}
        raise AssertionError(method)


def app():
    return EventApp("com.example.review", "1.0.0", role="evolve")


async def test_no_implicit_subscription_or_proposal():
    module = app()
    with pytest.raises(ValueError):
        module.subscribe_events(TOPICS)
    module.on_event(lambda *_: None)
    with pytest.raises(ValueError):
        module.subscribe_events(["undeclared"])
    module._transport = Link(None)
    await module._start_event_delivery()
    with pytest.raises(ToolError, match="PERMISSION_DENIED"):
        await module.propose_skill({"action": "create"})
    assert module._transport.calls == []


@pytest.mark.parametrize("reply", [None, {}, {"accepted": ["session.turn"]},
                                  {"accepted": TOPICS, "rejected": ["session.closed"]},
                                  TimeoutError("optional service unavailable")])
async def test_denial_partial_grant_or_failure_never_starts_work(reply):
    module = app()
    called = []
    module.on_event(lambda *args: called.append(args))
    module.subscribe_events(TOPICS, while_subscribed=lambda: called.append("start"))
    module._transport = Link(reply)
    await module._start_event_delivery()
    await module.dispatch_event("session.turn", {"value": "not granted"})
    await asyncio.sleep(0)
    assert not called
    assert module._event_task is None
    await module._stop_event_delivery()


async def test_serve_reconnects_resubscribes_and_cancels_per_connection(monkeypatch):
    module = app()
    links = []
    phases = []

    async def background():
        phases.append("start")
        try:
            await asyncio.Event().wait()
        finally:
            phases.append("stop")

    async def handle(topic, payload):
        assert topic == "session.closed"
        return await module.propose_skill(payload)

    module.on_event(handle)
    module.subscribe_events(TOPICS, redact=["tool_args"], while_subscribed=background)

    class Session(Link):
        async def wait_closed(self):
            await asyncio.sleep(0)
            response = await module.dispatch_event("session.closed", {"action": "create", "name": "notes"})
            assert response == {"status": "pending"}
            if len(links) == 2:
                module.request_stop()

        async def close(self):
            pass

    async def connect(*args):
        link = Session({"accepted": list(TOPICS), "rejected": []})
        links.append(link)
        return link

    monkeypatch.setattr(transport, "load_or_create_key", lambda path: ("unused", bytes(32)))
    monkeypatch.setattr(transport, "load_core_public_key", lambda _: bytes(32))
    monkeypatch.setattr(transport, "BACKOFF_MIN", 0.001)
    monkeypatch.setattr(transport.Client, "connect", connect)
    assert await asyncio.wait_for(transport.serve(module, "wss://unit.test"), 2) == 0
    assert len(links) == 2
    assert phases == ["start", "stop", "start", "stop"]
    assert module._event_task is None and not module._event_calls and module._transport is None
    for link in links:
        assert [call[0] for call in link.calls] == ["module/register", "events/subscribe", "skill/proposal"]
        assert link.calls[1][1] == {"topics": TOPICS, "redact": ["tool_args"]}
    assert not (await module.dispatch_event("session.closed", {}))["handled"]


async def test_old_delivery_cancelled_on_disconnect_before_new_grant():
    module = app()
    active = asyncio.Event()

    async def slow(topic, payload):
        active.set()
        await asyncio.Event().wait()

    module.on_event(slow).subscribe_events(TOPICS)
    module._transport = Link({"accepted": TOPICS})
    await module._start_event_delivery()
    task = asyncio.create_task(module.dispatch_event("session.turn", {}))
    await asyncio.wait_for(active.wait(), 1)
    await module._stop_event_delivery()
    assert task.cancelled()
    assert not module._event_calls and not module._granted_topics


async def test_proposal_requires_close_not_just_a_grant():
    module = app()

    async def handle(topic, payload):
        return await module.propose_skill({"action": "create", "name": "organize-notes"})

    module.on_event(handle).subscribe_events(TOPICS)
    module._transport = Link({"accepted": TOPICS})
    await module._start_event_delivery()
    with pytest.raises(ToolError, match="PERMISSION_DENIED"):
        await module.dispatch_event("session.turn", {})
    assert [call[0] for call in module._transport.calls] == ["events/subscribe"]
    await module._stop_event_delivery()


async def test_revocation_invalidates_inflight_grant_and_requires_fresh_consent():
    module = app()
    requested, release = asyncio.Event(), asyncio.Event()

    class DelayedLink(Link):
        async def request(self, *args, **kwargs):
            requested.set()
            await release.wait()
            return await super().request(*args, **kwargs)

    module.on_event(lambda *_: None).subscribe_events(TOPICS)
    module._transport = DelayedLink({"accepted": TOPICS})
    start = asyncio.create_task(module._start_event_delivery())
    await asyncio.wait_for(requested.wait(), 1)
    assert await module.set_event_delivery_enabled(False)
    release.set()
    await start
    assert not module._granted_topics
    assert await module.set_event_delivery_enabled(True)
    assert module._granted_topics == frozenset(TOPICS)
    assert not await module.set_event_delivery_enabled(True)
    assert len(module._transport.calls) == 2
    await module._stop_event_delivery()


async def test_slow_event_cleanup_does_not_serialize_new_grant():
    module = app()
    started, cleaning, release = (asyncio.Event() for _ in range(3))
    seen = []

    async def callback(topic, args):
        if args["current"]:
            seen.append(await module.propose_skill({"action": "create", "name": "current"}))
            return
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            with pytest.raises(ToolError, match="PERMISSION_DENIED"):
                await module.propose_skill({"action": "create", "name": "retired"})

    module.on_event(callback).subscribe_events(TOPICS)
    old, current = (Link({"accepted": TOPICS}) for _ in range(2))
    module._transport = old
    await module._start_event_delivery()
    retired = asyncio.create_task(module.dispatch_event("session.closed", {"current": False}))
    try:
        await asyncio.wait_for(started.wait(), 1)
        await asyncio.wait_for(module._stop_event_delivery(), 1)
        await asyncio.wait_for(cleaning.wait(), 1)
        module._transport = current
        await module._start_event_delivery()
        assert not retired.done()
        await asyncio.wait_for(module.dispatch_event("session.closed", {"current": True}), 1)
        assert seen == [{"status": "pending"}]
    finally:
        release.set()
        await asyncio.gather(retired, return_exceptions=True)
        await module._stop_event_delivery()
    assert retired.cancelled() and not module._event_calls
    assert [method for method, _ in current.calls] == ["events/subscribe", "skill/proposal"]
    assert [method for method, _ in old.calls] == ["events/subscribe"]


async def test_event_background_can_pause_its_own_delivery():
    module = app()
    finished = asyncio.Event()

    async def background():
        assert await module.set_event_delivery_enabled(False)
        finished.set()

    module.on_event(lambda *_: None).subscribe_events(TOPICS, while_subscribed=background)
    module._transport = Link({"accepted": TOPICS})
    await module._start_event_delivery()
    task = module._event_task
    await asyncio.wait_for(finished.wait(), 1)
    await task
    assert not module._granted_topics and module._event_task is None
