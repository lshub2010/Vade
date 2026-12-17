"""Internal isolated child bootstrap; never imported by the Core process.

Started using a private venv with -I -B -S. No site hooks, inherited Python
path, credentials in argv/env, Core source path, or shell invocation. The only
stdin input is a single bounded invitation line. Approved public launches
also get a single bounded datagram after enrollment. A separate lifetime
lease receives EOF when the owning Core exits. This is NOT a sandbox for hostile code.
"""
from __future__ import annotations

import os
import select
import signal
import sys
import time
from types import SimpleNamespace


def _supervise(lease: int, launch: int | None = None) -> None:
    """Only the worker returns. The dedicated leader never imports package code.

    This process is exec'd alone into a new session. It stays group leader
    until the *last* signal, so the group cannot disappear and be recycled
    under a stale numeric identifier. An orderly stop, a dead Core, a crashed
    worker and a CLI returning normally all retire the same private group.
    """
    leader = os.getpid()
    if os.getsid(0) != leader or os.getpgrp() != leader:
        raise SystemExit(1)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = os.fork()
    if child == 0:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.close(lease)
        if launch is not None:
            os.set_inheritable(launch, False)
        return
    try:
        # Neither key material nor the one-use credential goes to this
        # supervisor. Only the worker uses the original stdin/stdout pair.
        os.close(0)
        os.close(1)
        if launch is not None:
            os.close(launch)
        while True:
            if os.waitpid(child, os.WNOHANG)[0] or select.select([lease], [], [], 0.1)[0]:
                break
    finally:
        # Address our own group, not a PID remembered by another process.
        if os.getsid(0) == leader == os.getpgrp():
            os.killpg(leader, signal.SIGTERM)
            time.sleep(0.25)
            os.killpg(leader, signal.SIGKILL)
        os._exit(1)


def main() -> None:
    packages, module_id, entrypoint, mode, fd = sys.argv[1:]
    descriptors = tuple(int(part) for part in fd.split(","))
    if len(descriptors) not in (1, 2) or min(descriptors) < 3 or len(set(descriptors)) != len(descriptors):
        raise SystemExit(1)
    launch = descriptors[1] if len(descriptors) == 2 else None
    _supervise(descriptors[0], launch)
    import asyncio
    import runpy

    sys.path.append(packages)
    from vade_sdk.transport import _pair_module, load_or_create_key

    seed, public = load_or_create_key()
    print(public.hex(), flush=True)
    line = sys.stdin.buffer.readline(256)
    if not line.endswith(b"\n"):
        raise SystemExit(1)
    if mode == "pair":
        app = SimpleNamespace(module_id=module_id, instance_id=os.environ["VADE_INSTANCE_ID"], role="tool")
        paired_core = asyncio.run(_pair_module(app, os.environ["VADE_CORE_URL"], seed, line[:-1].decode("utf-8")))
        if launch is not None and paired_core.hex() != os.environ["CORE_PUBLIC_KEY"]:
            raise SystemExit(1)
    elif mode != "resume" or line != b"\n":
        raise SystemExit(1)
    del seed, line
    if launch is not None:
        import hashlib
        import secrets
        import socket

        with socket.socket(fileno=launch) as inbox:
            if inbox.family != socket.AF_UNIX or inbox.type != socket.SOCK_DGRAM:
                raise SystemExit(1)
            nonce = secrets.token_bytes(32)
            print(nonce.hex(), flush=True)
            inbox.settimeout(10)
            # Eight 32-byte fields, then at most 1 KiB. Read one extra byte
            # to detect oversize rather than accepting a truncated datagram.
            packet = inbox.recv(256 + 1024 + 1)
            if (not 256 < len(packet) <= 1280 or packet[:32] != nonce
                    or packet[64:96].hex() != os.environ["CORE_PUBLIC_KEY"]
                    or packet[96:128] != public
                    or packet[224:256] != hashlib.sha256(packet[256:]).digest()):
                raise SystemExit(1)
            payload = packet[256:]
            del packet, nonce
    # Do not expose the control channel to CLI reads or helper children.
    with open(os.devnull, "r+b") as null:
        os.dup2(null.fileno(), 0)
        os.dup2(null.fileno(), 1)
    sys.argv = [entrypoint]
    if launch is not None:
        # Only the RECORD-verified fixed package entry point. No entry
        # name, arguments or settings override can come from an admin RPC.
        from importlib import import_module

        run = import_module(entrypoint + ".__main__").run_public_profile
        raise SystemExit(run(payload))
    runpy.run_module(entrypoint, run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
