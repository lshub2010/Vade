"""Ordinary RFC-0018 control provenance, independent of every event grant."""
import asyncio
from contextlib import asynccontextmanager

import pytest

from test_event_grant import FakeNoise, FakeWire
from vade_sdk import ModuleApp
from vade_sdk.transport import Client, in_authenticated_config, in_live_config_grant


def frame():
    return {"jsonrpc": "2.0", "method": "module/config",
            "params": {"revision": 1, "values": {"sample": 12}}}


@asynccontextmanager
async def registered(*, accepted=True):
    app = ModuleApp("com.example.counter", "1.0.0")
    wire = FakeWire()
    link = Client(app, "wss://local.invalid", wire, FakeNoise())

    async def register(_, request):
        assert request["method"] == "module/register"
        wire.send({"jsonrpc": "2.0", "id": request["id"], "result": {"accepted": accepted}})

    link._send_json = register
    link._reader = asyncio.create_task(link._read_loop())
    try:
        await link.request("module/register", app.manifest(), timeout=1)
        app._transport = link
        yield app, wire, link
    finally:
        link._reader.cancel()
        await asyncio.gather(link._reader, *link._tasks, return_exceptions=True)


async def test_only_exact_live_notification_no_transcript_permission_created():
    async with registered() as (app, wire, link):
        observed, results = [], []
        done = asyncio.Event()
        other = ModuleApp("com.example.other", "1.0.0")

        async def handler(revision, values):
            check = in_authenticated_config
            if observed:
                results.append(check(app, revision, values))
                results.append(check(app, revision, observed[0]))
                return False
            observed.append(values)
            results.extend([check(app, revision, values), in_live_config_grant(app),
                            check(app, revision, dict(values)), check(other, revision, values),
                            check(app, revision + 1, values), check(app, True, values)])

            async def child():
                return check(app, revision, values)

            results.append(await asyncio.create_task(child()))
            await app.dispatch_config(revision, values)
            results.append(check(app, revision, values))
            values["sample"] += 1
            results.append(check(app, revision, values))
            done.set()

        app.on_config(handler)
        wire.send(frame())
        await asyncio.wait_for(done.wait(), timeout=2)
        assert results == [True, False, False, False, False, False, False, False, False, True, False]
        assert not in_authenticated_config(app, 1, observed[0])
        assert not app._granted_topics and not app._requested_topics


@pytest.mark.parametrize("reason", [
    "direct", "synthetic", "request", "no-jsonrpc", "string", "bool", "zero", "negative",
    "unregistered", "not-exact-true", "missing-key", "wrong-size", "replaced", "closed", "draining",
    "not-a-map", "infinite", "null-id", "re-register",
])
async def test_only_noise_reader_for_current_accepted_link(reason):
    accepted = {"unregistered": False, "not-exact-true": 1}.get(reason, True)
    async with registered(accepted=accepted) as (app, wire, link):
        observed = []
        done = asyncio.Event()

        async def handler(revision, values):
            if reason == "replaced":
                app._transport = Client(app, "", None, None)
            elif reason == "closed":
                link._closed.set()
            elif reason == "draining":
                app.begin_drain(50)
            elif reason == "re-register":
                await link.request("module/register", app.manifest(), timeout=1)
            observed.append(in_authenticated_config(app, revision, values))
            done.set()

        app.on_config(handler)
        msg = frame()
        if reason == "direct":
            await app.dispatch_config(1, {"sample": 12})
        elif reason == "synthetic":
            link._dispatch(msg)
        else:
            if reason in ("request", "null-id"):
                msg["id"] = "origin" if reason == "request" else None
            elif reason == "no-jsonrpc":
                del msg["jsonrpc"]
            elif reason == "not-a-map":
                msg["params"]["values"] = []
            elif reason == "infinite":
                msg["params"]["values"] = {"sample": float("inf")}
            elif reason in ("missing-key", "wrong-size"):
                link._noise.remote_public = None if reason == "missing-key" else bytes(31)
            msg["params"]["revision"] = {"string": "1", "bool": True, "zero": 0, "negative": -1}.get(reason, 1)
            wire.send(msg)
        await asyncio.wait_for(done.wait(), timeout=2)
        assert observed == [False]
