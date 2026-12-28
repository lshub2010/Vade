"""Isolated first-pairing exchange. This socket is never a data-plane peer.

The TLS-authenticated selector contains only a public module name. C-01
XXpsk3 then proves the one-time C-15 secret and both static keys. A fresh
IK connection is required even after a successful, encrypted completion.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

from ..crypto_gateway.session import CryptoSession
from ..errors import VadeError
from ..identity.pairing import valid_instance_id
from .framing import FrameType, decode_handshake, encode_handshake

PATH = "/ws/module-pair/v1"
LIMIT = 2048
TIMEOUT = 10.0


async def _read(ws: Any) -> bytes:
    wire = await ws.receive(binary_only=True)
    if not wire or len(wire) > LIMIT:
        raise ValueError("expected a bounded binary frame")
    return wire


def _payload(data: bytes) -> dict:
    def unique(items):
        obj = dict(items)
        if len(obj) != len(items):
            raise ValueError("duplicate field")
        return obj

    value = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return value


def _complete(core: Any, attempt: Any, crypto: CryptoSession, wire: bytes) -> bytes:
    header, data = crypto.open(wire)
    if header.type is not FrameType.RPC:
        raise ValueError("expected an encrypted RPC")
    rpc = _payload(data)
    params = rpc.get("params")
    if (set(rpc) != {"jsonrpc", "method", "id", "params"} or rpc["jsonrpc"] != "2.0"
            or rpc["method"] != "module/pair.complete" or type(rpc["id"]) is not int or rpc["id"] != 1
            or not isinstance(params, dict) or set(params) != {"module_id", "instance_id"}
            or params["module_id"] != attempt.module_id
            or not valid_instance_id(params["instance_id"])):
        raise ValueError("expected module pairing confirmation")
    module_id, instance_id = params["module_id"], params["instance_id"]
    fp, public = crypto.remote_fingerprint, crypto.remote_static
    if not fp or public is None or public == core.identity.public_key:
        raise VadeError("PERMISSION_DENIED", "missing distinct module key")

    def install() -> None:
        core.registry.enroll_if_allowed(
            module_id, instance_id, fp,
            lambda: core._whitelist.enroll_module(module_id, instance_id, public),
        )

    core._pairing.finish_module(attempt, fp, install, instance_id=instance_id, authenticated_key=public)
    response = {"jsonrpc": "2.0", "id": 1, "result": {
        "paired": True, "module_id": module_id, "instance_id": instance_id, "fingerprint": fp,
    }}
    return crypto.seal(FrameType.RPC, json.dumps(response, separators=(",", ":")).encode())


async def serve(core: Any, ws: Any, ip: str) -> None:
    """One bounded bootstrap only. No credential or peer-supplied error in logs."""
    attempt = crypto = None
    accepted = False
    code = "CODE_INVALID"

    async def exchange() -> None:
        nonlocal attempt, crypto, accepted
        hello = _payload(await _read(ws))
        if set(hello) != {"module_id"}:
            raise ValueError("expected module selector")
        attempt = core._pairing.begin_module(hello["module_id"], ip)
        await ws.send(json.dumps({"core_public_key": core.identity.public_key_hex}).encode())
        crypto = CryptoSession(core.identity.ffi, mode="xxpsk3", role="responder",
                               connection="module_initiated", psk=attempt.psk, max_payload=LIMIT)
        second = crypto.read_handshake(decode_handshake(await _read(ws)))
        if not second or crypto.is_finished():
            raise ValueError("expected the second XXpsk3 message")
        await ws.send(encode_handshake(second))
        if crypto.read_handshake(decode_handshake(await _read(ws))) or not crypto.is_finished():
            raise ValueError("expected the final XXpsk3 message")
        crypto.establish()
        reply = _complete(core, attempt, crypto, await _read(ws))
        accepted = True
        await ws.send(reply)

    try:
        await asyncio.wait_for(exchange(), timeout=TIMEOUT)
    except VadeError as exc:
        if exc.code in ("CODE_EXPIRED", "ADMIN_LOCKED", "PERMISSION_DENIED"):
            code = exc.code
    except asyncio.TimeoutError:
        code = "TIMEOUT"
    except Exception:
        # One refusal on the wire, independent of the stage, secret or key.
        # Neither a parser exception nor the untrusted payload is logged.
        pass
    finally:
        if crypto is not None:
            crypto.close()
        if attempt is not None and not accepted:
            core._pairing.abort_module(attempt)
        with contextlib.suppress(Exception):
            core._audit.record({
                "kind": "module.pair", "status": "ok" if accepted else "denied",
                "code": None if accepted else code, "method": "module/pair.complete",
                "module_id": attempt.module_id if accepted else None, "extra": {"ip": ip},
            })
        with contextlib.suppress(Exception):
            await ws.close(1000 if accepted else 1008)
