"""FR-5.3: a running module survives a dropped, authenticated Core link."""

import asyncio
import hashlib
import ssl

import pytest

from .test_ui_modules_ws import ROOT, live_core  # noqa: F401 - trusted loopback only
from tests.session.helpers import wait_until


@pytest.mark.parametrize("live_core", ["wss"], indirect=True)
@pytest.mark.asyncio
async def test_serve_reconnects_over_trusted_wss_and_ik(live_core, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "sdk" / "python"))
    from vade_sdk import ModuleApp, ToolError, ToolSpec
    from vade_sdk.transport import load_or_create_key, serve

    core, _, url, base = live_core
    key_path = base / "sdk" / "module.key"
    _, public = load_or_create_key(key_path)
    name = "com.example.reconnect"
    core.whitelist.enroll_module(name, "main", public)
    cert = base / "tls" / "server.crt"
    der = ssl.PEM_cert_to_DER_cert(cert.read_text(encoding="ascii"))
    for var in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(var, "127.0.0.1,localhost")
    monkeypatch.delenv("CORE_FINGERPRINT", raising=False)
    monkeypatch.setenv("MODULE_KEY_PATH", str(key_path))
    monkeypatch.setenv("CORE_PUBLIC_KEY", core.identity.public_key.hex())
    monkeypatch.setenv("CORE_TLS_CA_FILE", str(cert))
    monkeypatch.setenv("CORE_TLS_FINGERPRINT", hashlib.sha256(der).hexdigest())
    monkeypatch.setenv("CORE_NOISE_FINGERPRINT", hashlib.sha256(core.identity.public_key).hexdigest())

    module = ModuleApp(name, "1.0.0", max_concurrency=2)
    started, cleaning, release = (asyncio.Event() for _ in range(3))

    async def slow():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()
            with pytest.raises(ToolError, match="callback connection closed"):
                module.request_stop(7)
            with pytest.raises(ToolError, match="callback connection closed"):
                module.begin_drain(30)

    module.add_tool(ToolSpec("slow", slow, "Wait for deliberate test cleanup"))
    calls = []

    async def ping():
        calls.append("ping")
        return {"count": len(calls)}

    module.add_tool(ToolSpec("ping", ping, "Return the call count"))

    async def check_call(count):
        request = core.router.call(name + "/ping", {}, session_id="local-reconnect")
        future = asyncio.run_coroutine_threadsafe(request, core._test_data_loop)
        result = await asyncio.wait_for(asyncio.wrap_future(future), 3)
        assert result.ok and result.result == {"count": count}

    task = asyncio.create_task(serve(module, url))
    try:
        assert await wait_until(lambda: module._transport is not None, timeout=5)
        await check_call(1)
        old = module._transport
        old_id = core.registry.get(name, "main").connection_id
        slow_call = asyncio.wrap_future(asyncio.run_coroutine_threadsafe(
            core.router.call(name + "/slow", {}, session_id="local-reconnect"),
            core._test_data_loop,
        ))
        await asyncio.wait_for(started.wait(), 3)
        core._connections()[old_id].request_close(1001, "temporary disconnect")
        await asyncio.wait_for(cleaning.wait(), 3)
        assert await wait_until(lambda: module._transport not in (None, old), timeout=5)
        assert old._reader.done() and old._heartbeat.done()
        assert core.registry.get(name, "main").connection_id != old_id
        assert module.inflight == 1
        await check_call(2)
        assert calls == ["ping", "ping"] and module.inflight == 1
        assert not (await asyncio.wait_for(slow_call, 3)).ok
        release.set()
        assert await wait_until(lambda: module.inflight == 0, timeout=3)
        assert not module.draining and not task.done()
        await check_call(3)

        # The current, authenticated Core can still gracefully drain and stop.
        new_id = core.registry.get(name, "main").connection_id
        request = core._connections()[new_id].request("module/drain", {"grace_ms": 500}, timeout_s=3)
        ack = asyncio.wrap_future(asyncio.run_coroutine_threadsafe(request, core._test_data_loop))
        assert await asyncio.wait_for(ack, 3) == {"accepted": True}
        assert await asyncio.wait_for(task, 3) == 0
        assert module.draining and module._transport is None
    finally:
        release.set()
        if not task.done():
            module.request_stop()
            await asyncio.wait_for(task, 5)


@pytest.mark.parametrize("live_core", ["wss"], indirect=True)
@pytest.mark.asyncio
async def test_other_module_responds_while_slow_call_times_out(live_core, monkeypatch):
    """NFR-5: the second result must arrive while the first call is in flight."""
    monkeypatch.syspath_prepend(str(ROOT / "sdk" / "python"))
    from vade_sdk import ModuleApp, ToolSpec
    from vade_sdk.transport import load_or_create_key, serve

    core, _, url, base = live_core
    for var in ("NO_PROXY", "no_proxy"):
        monkeypatch.setenv(var, "127.0.0.1,localhost")
    for var in ("CORE_FINGERPRINT", "CORE_TLS_FINGERPRINT", "CORE_NOISE_FINGERPRINT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CORE_PUBLIC_KEY", core.identity.public_key.hex())
    monkeypatch.setenv("CORE_TLS_CA_FILE", str(base / "tls" / "server.crt"))
    entered = asyncio.Event()
    modules = []

    async def slow():
        entered.set()
        await asyncio.sleep(5)
        return {"late": True}

    async def fast():
        return {"alive": True}

    async def start(name, tool, handler):
        path = base / "sdk" / name / "module.key"
        _, public = load_or_create_key(path)
        core.whitelist.enroll_module(name, "main", public)
        module = ModuleApp(name, "1.0.0")
        module.add_tool(ToolSpec(tool, handler, "Local isolation test"))
        monkeypatch.setenv("MODULE_KEY_PATH", str(path))
        task = asyncio.create_task(serve(module, url))
        modules.append((module, task))
        # Each SDK instance reads its identity from the environment at startup.
        assert await wait_until(lambda: module._transport is not None or task.done(), timeout=5)
        assert not task.done()

    def call(tool):
        request = core.router.call(tool, {}, session_id="isolation", deadline_ms=3000)
        return asyncio.wrap_future(asyncio.run_coroutine_threadsafe(request, core._test_data_loop))

    try:
        await start("org.example.slow", "delay", slow)
        await start("org.example.fast", "ping", fast)
        pending = call("org.example.slow/delay")
        await asyncio.wait_for(entered.wait(), 3)
        result = await asyncio.wait_for(call("org.example.fast/ping"), 4)
        assert result.ok and result.result == {"alive": True}
        assert not pending.done()
        timeout = await asyncio.wait_for(pending, 5)
        assert not timeout.ok and timeout.code == "TIMEOUT"
        assert (await asyncio.wait_for(call("org.example.fast/ping"), 4)).ok
    finally:
        for module, task in modules:
            if not task.done():
                module.request_stop()
        await asyncio.wait_for(asyncio.gather(*(task for _, task in modules)), 5)
