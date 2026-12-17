"""Same-link model cancellation, with a real SDK app and an in-memory wire."""

import asyncio
from pathlib import Path

import pytest

from vade.errors import VadeError
from vade.llm.module import ModuleLLMProvider
from vade.loop.engine import LoopEngine
from vade.loop.tools import build_snapshot
from vade.registry.manifest import validate_manifest
from vade.registry.table import Registry
from vade.router.caller import ConnectionCaller
from vade.router.dispatch import Router
from vade.session.models import Message, Turn


@pytest.mark.parametrize("stop", ["cancel", "deadline", "late"])
def test_model_call_owns_only_its_own_cancel(monkeypatch, stop):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "sdk" / "python"))
    from vade_sdk import ModuleApp, ToolSpec

    async def scenario():
        started = {k: asyncio.Event() for k in "ABC"}
        release = {k: asyncio.Event() for k in "ABC"}
        cancelled = asyncio.Event()
        calls, notifications, replies, emitted = [], [], {}, {}
        turns = []

        async def chat(messages: list, temperature: float):
            key = messages[-1]["content"]
            started[key].set()
            await release[key].wait()
            return {"message": {"content": f"reply-{key}"}}

        app = ModuleApp("com.example.model", "1.0.0", instance_id="main")
        app.add_tool(ToolSpec("chat", chat, "held model", idempotent=False))
        registry = Registry()
        registry.register(validate_manifest(app.manifest()), fingerprint="test", connection_id="local")

        class LocalWire:
            async def request(self, method, params, timeout_s):
                assert method == "tools/call" and "ctx" not in params
                calls.append(params)
                key = params["args"]["messages"][-1]["content"]
                # Cancelling the Core waiter cannot cancel work on the other
                # end of a connection. Only tools/cancel can do that.
                replies[key] = asyncio.create_task(app.call_tool(
                    params["tool"], params["args"], call_id=params["call_id"]))
                return await asyncio.shield(replies[key])

            async def notify(self, method, params):
                notifications.append((method, params))
                if stop == "late":
                    await started["C"].wait()
                app.cancel(params["call_id"])
                cancelled.set()

        wire = LocalWire()
        router = Router(ConnectionCaller(lambda: {"local": wire}), registry)
        provider = ModuleLLMProvider(router, registry, timeout_ms=500 if stop == "deadline" else 5000)

        async def emit(session_id, event_type, payload, **kwargs):
            if event_type == "turn.delta":
                emitted.setdefault(session_id, []).append(payload["text"])

        def history(session_id):
            return [Message("msg-" + session_id, session_id, "user", session_id[-1])]

        engine = LoopEngine(router, provider, lambda: build_snapshot(registry), emit, history=history)

        async def start(key):
            turn = Turn(id=f"turn-{key}", session_id=f"session-{key}", user_text=key)
            task = asyncio.create_task(engine.run_turn(turn, ()))
            turns.append(task)
            await started[key].wait()
            return task

        try:
            a = await start("A")
            provider.timeout_ms = 5000  # Only A has a short deadline.
            b = await start("B")
            assert app.inflight == 2
            if stop == "deadline":
                with pytest.raises(VadeError) as exc:
                    await a
                assert exc.value.code == "TIMEOUT"
            else:
                a.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await a

            if stop == "late":
                # The module finished A before Core's one cancel frame arrived.
                release["A"].set()
                assert (await replies["A"])["ok"]
            else:
                await cancelled.wait()
                done, _ = await asyncio.wait(replies.values(), return_when=asyncio.FIRST_COMPLETED)
                assert done == {replies["A"]}
                assert replies["A"].result()["error"]["code"] == "CANCELLED"
            assert not b.done() and app.inflight == 1
            c = await start("C")
            await cancelled.wait()
            release["C"].set()
            assert (await c).assistant_text == "reply-C"
            release["B"].set()
            assert (await b).assistant_text == "reply-B"

            assert emitted == {"session-C": ["reply-C"], "session-B": ["reply-B"]}
            assert len(calls) == len({p["call_id"] for p in calls}) == 3
            assert notifications == [("tools/cancel", {"call_id": calls[0]["call_id"]})]
            assert not router._cancel_fired and not router._calls
            assert router.inflight(app.module_id, app.instance_id) == app.inflight == 0
        finally:
            for gate in release.values():
                gate.set()
            for task in turns:
                task.cancel()
            await asyncio.gather(*turns, *replies.values(), return_exceptions=True)

    asyncio.run(asyncio.wait_for(scenario(), timeout=4))
