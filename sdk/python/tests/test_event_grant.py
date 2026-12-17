"""Per-callback grant provenance with the actual SDK reader and a local wire."""
import asyncio
import hashlib
import json

import pytest

from vade_sdk import ModuleApp, transport
from vade_sdk.transport import Client, in_live_event_grant, live_event_core_fingerprint


TOPICS = ("session.turn", "session.closed")


class App(ModuleApp):
    def manifest(self):
        return {**super().manifest(), "subscriptions": list(TOPICS)}


class FakeNoise:
    remote_public = bytes(range(32))

    def open(self, data):
        return data[transport.HEADER_LEN:]


class FakeWire:
    def __init__(self):
        self.messages = asyncio.Queue()

    async def recv(self):
        return await self.messages.get()

    def send(self, message):
        payload = json.dumps(message).encode("utf-8")
        self.messages.put_nowait(transport.HEADER.pack(
            1, transport.FT_RPC, 0, 0, len(payload), 1, 1,
        ) + payload)


def subscriber():
    module = App("com.example.local", "1.0.0", role="evolve")
    wire = FakeWire()
    client = Client(module, "wss://local.invalid", wire, FakeNoise())
    module.on_event(lambda *_: None)
    module.subscribe_events(list(TOPICS))
    module._transport = client
    module._granted_topics = frozenset(TOPICS)
    return module, client, wire


def frame():
    return {"jsonrpc": "2.0", "method": "events/deliver",
            "params": {"topic": TOPICS[0], "payload": {"turn_id": "local"}}}


async def test_only_the_exact_receiving_call_can_observe_a_live_grant():
    module, client, wire = subscriber()
    other, _, _ = subscriber()
    results, payloads = [], []
    received = asyncio.Event()

    async def callback(topic, payload):
        async def child():
            return in_live_event_grant(module, topic, payload)
        results.append([
            in_live_event_grant(module, topic, payload),
            live_event_core_fingerprint(module, topic, payload),
            in_live_event_grant(module, topic, dict(payload)),
            in_live_event_grant(other, topic, payload),
            in_live_event_grant(module, "session.closed", payload),
            await asyncio.create_task(child()),
        ])
        payloads.append(payload)
        received.set()

    module.on_event(callback)
    await module.dispatch_event(TOPICS[0], {"turn_id": "local"})
    assert results.pop() == [False, None, False, False, False, False]
    received.clear()
    client._reader = asyncio.create_task(client._read_loop())
    try:
        wire.send(frame())
        await asyncio.wait_for(received.wait(), 1)
        assert results.pop() == [
            True, hashlib.sha256(FakeNoise.remote_public).hexdigest(), False, False, False, False,
        ]
        assert not in_live_event_grant(module, TOPICS[0], payloads[-1])
    finally:
        client._reader.cancel()
        await asyncio.gather(client._reader, return_exceptions=True)


@pytest.mark.parametrize("change", ["generation", "reconnect", "closed", "topic", "off", "drain", "key"])
async def test_change_is_visible_inside_an_inflight_callback(change):
    module, client, wire = subscriber()
    observed = []
    done = asyncio.Event()

    def callback(topic, payload):
        observed.append(in_live_event_grant(module, topic, payload))
        if change == "generation":
            module._subscription_generation += 1
        elif change == "reconnect":
            module._transport = None
        elif change == "closed":
            client._closed.set()
        elif change == "topic":
            module._granted_topics = frozenset((TOPICS[0],))
        elif change == "off":
            module._event_enabled = False
        elif change == "drain":
            module.begin_drain(0)
        else:
            client._noise.remote_public = b"missing"
        observed.append(in_live_event_grant(module, topic, payload))
        done.set()

    module.on_event(callback)
    client._reader = asyncio.create_task(client._read_loop())
    try:
        wire.send(frame())
        await asyncio.wait_for(done.wait(), 1)
        assert observed == [True, False]
    finally:
        client._reader.cancel()
        await asyncio.gather(client._reader, return_exceptions=True)


async def test_grant_cannot_appear_after_enqueue_or_outlive_event_serialization():
    module, client, _ = subscriber()
    seen = []
    module.on_event(lambda *args: seen.append(args))
    module._granted_topics = frozenset()
    client._dispatch(frame())
    module._granted_topics = frozenset(TOPICS)
    client._dispatch(frame())
    module._subscription_generation += 1
    await asyncio.gather(*client._tasks)
    async with module._event_lock:
        client._dispatch(frame())
        await asyncio.sleep(0)
        assert module._event_calls
        module._subscription_generation += 1
    await asyncio.gather(*client._tasks)
    assert not seen
