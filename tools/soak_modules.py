"""NFR-1 local WSS + Noise exercise. Only temporary identities and loopback sockets."""
from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import resource
import tempfile
import time

import uvicorn

from vade.__main__ import build_module_crypto
from vade._startup_security import protect_process
from vade.app import App, install_components, make_rpc_handler
from vade.config import load_config
from vade.identity.tls import ensure_certificates
from vade.transport.server import CoreApp
from vade_sdk import ModuleApp, ToolSpec
from vade_sdk.transport import Client, fingerprint_of, load_or_create_key


async def exercise(root, count, seconds):
    cert, key = ensure_certificates(None, None, root)
    os.environ["CORE_TLS_CA_FILE"] = cert
    cfg = load_config(environ={}, cli={"core.data_dir": str(root / "state"), "llm.provider": "mock"})
    app = App(cfg)
    await app.startup()
    install_components(app, strict=True)
    endpoint = CoreApp(config=cfg, identity=app.identity, registry=app.registry, pairing=app.pairing,
                       whitelist=app.whitelist, make_crypto=build_module_crypto(app),
                       on_rpc=make_rpc_handler(app))
    server = uvicorn.Server(uvicorn.Config(
        endpoint, host="127.0.0.1", port=0, proxy_headers=False, log_level="error",
        ssl_certfile=cert, ssl_keyfile=key))
    serving = asyncio.create_task(server.serve())
    clients = []
    try:
        async with asyncio.timeout(15):
            while not server.started:
                if serving.done():
                    raise RuntimeError("Core listener failed")
                await asyncio.sleep(.02)
        port = server.servers[0].sockets[0].getsockname()[1]
        public = bytes.fromhex(app.identity.public_key_hex)
        modules = []
        for i in range(count):
            name = f"org.example.probe{i}"
            module = ModuleApp(name, "1.0.0")
            module.add_tool(ToolSpec(f"ping{i}", lambda: {"ok": True}, "ping"))
            seed, peer = load_or_create_key(root / f"{i}.key")
            app.whitelist.add(name, "main", fingerprint_of(peer), public_key=peer)
            modules.append((module, seed))

        async def register(module, seed):
            client = await Client.connect(module, f"wss://127.0.0.1:{port}/ws", seed, public)
            clients.append(client)
            reply = await client.request("module/register", module.manifest(), timeout=10)
            if reply["accepted"] is not True:
                raise RuntimeError("registration refused")

        async with asyncio.TaskGroup() as group:
            for module, seed in modules:
                group.create_task(register(module, seed))
        started = time.monotonic()
        rounds = 0
        while True:
            await asyncio.gather(*(c.request("module/heartbeat", {"load": 0, "inflight": 0}, timeout=5)
                                   for c in clients))
            rounds += 1
            elapsed = time.monotonic() - started
            print(f"elapsed={elapsed:.2f}s clients={count} acknowledged={rounds*count} "
                  f"maxrss_kib={resource.getrusage(resource.RUSAGE_SELF).ru_maxrss} "
                  f"cpu_seconds={time.process_time():.2f}", flush=True)
            if elapsed >= seconds:
                break
            await asyncio.sleep(min(5, seconds - elapsed))
    finally:
        await asyncio.gather(*(c.close() for c in clients), return_exceptions=True)
        server.should_exit = True
        await serving
        await app.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=50)
    parser.add_argument("--seconds", type=int, default=1800)
    args = parser.parse_args()
    if not 1 <= args.count <= 500 or args.seconds < 1:
        parser.error("use 1–500 clients and a positive duration")
    protect_process()
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(exercise(Path(tmp), args.count, args.seconds))
