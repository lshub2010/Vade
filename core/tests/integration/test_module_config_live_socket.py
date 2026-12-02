"""RFC-0018 A9 over a REAL socket: register, then `module/config` actually arrives.

`test_module_config_push.py` proves the wiring with a `FakeConnection`; that
fake has a `notify()` method, so it cannot show that a real module ever sees the
notification. This test uses the production path end to end:

    uvicorn on an ephemeral port → real TCP + WS → Noise IK handshake →
    real `vade_sdk.ModuleApp` (in-process) → module/register → module/config

The module is ~20 lines in this file on purpose: the existing real-socket e2e
scripts (`sdk/python/tests/e2e_real_core.py`, `t3_model_tools_e2e.py`) need a
separate module repo and are not collected by pytest. This one needs nothing
outside the repo, so CI (Linux) runs it with `pytest core/tests`.

What is asserted, and why each part matters:
  * the module DECLARED `capabilities.config` (`evolve_llm_model`) and core had a
    value for it in `[modules."<id>"]` — without either half nothing is sent;
  * the module's `on_config` handler ran exactly once, with `revision == 1`;
  * the payload carried the declared value and NOT the undeclared sibling key
    (core filters to the declaration, so the wire never leaks the rest).
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SDK = ROOT / "sdk" / "python"
if str(SDK) not in sys.path:  # the SDK is importable from the repo, not installed
    sys.path.insert(0, str(SDK))

pytest.importorskip("uvicorn")
pytest.importorskip("websockets")
pytest.importorskip("vade_protocol", reason="the Noise binding (.so/.dll) is built separately")

MODULE_ID = "com.example.cfg-live"
INSTANCE_ID = "main"

CORE_TOML = f"""\
[core]
data_dir = "{{data_dir}}"
listen = "127.0.0.1:0"
log_level = "warning"

[modules."{MODULE_ID}"]
evolve_llm_model = "vendor-small"
not_declared = "dropped"
"""


def _teardown(app) -> None:
    async def run() -> None:
        session = getattr(app, "session", None)
        if session is not None:
            await session.close()
        await app.shutdown()

    asyncio.run(run())


@pytest.fixture()
def live_core(tmp_path):
    """A real core on an ephemeral port, configured through the C-18 path."""
    import uvicorn
    from vade.__main__ import build_module_crypto
    from vade.app import App, install_components, make_rpc_handler
    from vade.config import load_config
    from vade.transport.server import CoreApp

    data_dir = tmp_path / "core-data"
    data_dir.mkdir()
    toml = tmp_path / "core.toml"
    toml.write_text(CORE_TOML.format(data_dir=data_dir.as_posix()), encoding="utf-8")

    config = load_config(toml_path=toml, environ={})
    app = App(config)
    asyncio.run(app.startup())
    install_components(app, strict=False)

    core_app = CoreApp(
        config=config,
        identity=app.identity,
        registry=app.registry,
        pairing=app.pairing,
        whitelist=app.whitelist,
        make_crypto=build_module_crypto(app),
        on_rpc=make_rpc_handler(app),
    )
    server = uvicorn.Server(
        uvicorn.Config(core_app, host="127.0.0.1", port=0, log_level="error",
                       lifespan="off", proxy_headers=False)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield app, f"ws://127.0.0.1:{port}/ws", tmp_path
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        _teardown(app)


async def _run_module(ws_url: str, core_public_key: bytes, seed_hex: str,
                      received: list[tuple[int, dict]]) -> dict:
    """Connect the real SDK client, register, wait for the config push, hang up.

    The module is the SDK's own `ModuleApp`, so this exercises the same code a
    third-party module runs: `transport._handle_request` → `dispatch_config` →
    the author's `on_config` callable.
    """
    from vade_sdk import ModuleApp, ToolSpec
    from vade_sdk.transport import Client

    module = ModuleApp(MODULE_ID, "1.0.0")
    module.add_tool(ToolSpec("ping", lambda: {"ok": True}, "ping"))

    applied = asyncio.Event()

    def record(revision: int, values) -> bool:
        received.append((int(revision), dict(values)))
        applied.set()
        return True

    module.on_config(record)

    manifest = module.manifest()
    # What a module author writes by hand: the keys core may push to THIS
    # module. `ModuleApp.manifest()` does not emit `capabilities.config` yet (the
    # SDK only ships `on_config`), so the declaration is added here.
    manifest["capabilities"]["config"] = {
        "properties": {"evolve_llm_model": {"type": "string", "maxLength": 128}}
    }

    client = await Client.connect(module, ws_url, seed_hex, core_public_key)
    try:
        reply = await asyncio.wait_for(client.request("module/register", manifest), timeout=10)
        # The push is scheduled after the registration reply, on core's loop.
        await asyncio.wait_for(applied.wait(), timeout=10)
        return reply
    finally:
        await client.close()


def test_a_real_module_receives_module_config_after_registering(live_core):
    from vade_sdk.transport import fingerprint_of, load_or_create_key

    app, ws_url, tmp_path = live_core
    # Pairing stand-in (PYTHON_SDK.md §5): the key must be trusted out of band
    # before the module may claim `module#instance`.
    seed_hex, module_public = load_or_create_key(tmp_path / "module.key")
    app.whitelist.add(MODULE_ID, INSTANCE_ID, fingerprint_of(module_public), public_key=module_public)

    received: list[tuple[int, dict]] = []
    core_public = bytes.fromhex(app.identity.public_key_hex)

    reply = asyncio.run(_run_module(ws_url, core_public, seed_hex, received))

    # `Client.request` returns the JSON-RPC `result` itself; an error envelope
    # arrives as a raised TransportError, so reaching here means "accepted".
    assert reply["accepted"] is True
    assert reply["session_id"] == f"{MODULE_ID}#{INSTANCE_ID}"

    # A9: the notification arrived over the socket, once, with revision 1 and
    # only the declared key — the `not_declared` sibling in core.toml was
    # filtered out before it ever hit the wire.
    assert received == [(1, {"evolve_llm_model": "vendor-small"})], received
    assert app._config_pushes[(MODULE_ID, INSTANCE_ID)] == (
        1,
        {"evolve_llm_model": "vendor-small"},
    )
