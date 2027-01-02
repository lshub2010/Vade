#!/usr/bin/env python3
"""Fake module fixture: connect to core over WSS, handshake, register, answer calls.

Not a production module (M-group owns those). Its job is to prove the C2
acceptance path end-to-end against a real listener:

    python tests/fixtures/fake_module.py \
        --core ws://127.0.0.1:8443/ws \
        --core-pub <core public key hex> \
        --manifest tests/fixtures/manifests/good.json

`--core-pub` is what the QR code/pairing hands a real module (the core's
X25519 static public key). The module keeps its own identity in
`--identity` (default: a temp file next to this script) so repeated runs reuse
one fingerprint; delete the file to simulate a new module.

Output is one JSON object per line: the `module/register` reply on success, or
`{"error": {code, message}}` with exit code 1 on rejection. The CLI prints the
MANIFEST_INVALID message verbatim, so the field pointer is visible.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import sys
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
for entry in (str(ROOT / "core"), str(ROOT / "protocol" / "core" / "python")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from vade.crypto_gateway.session import CryptoSession  # noqa: E402
from vade.errors import VadeError  # noqa: E402
from vade.identity.store import load_or_create  # noqa: E402
from vade.transport.framing import FrameType, decode_handshake, encode_handshake  # noqa: E402

DEFAULT_IDENTITY = ROOT / "core" / "tests" / ".fake-module.key"
DEFAULT_TIMEOUT = 5.0

#: Wakes a `call()` waiter when the reader dies before the reply arrives.
_CLOSED = object()


class FakeModule:
    """Blocking WS client. `websockets.sync` keeps the fixture readable."""

    def __init__(
        self,
        url: str,
        core_pub: bytes,
        *,
        identity_path: Path | str = DEFAULT_IDENTITY,
        timeout: float = DEFAULT_TIMEOUT,
        ssl_context: Any | None = None,
        compression: str | None = "deflate",
        connector: Callable[..., Any] | None = None,
    ) -> None:
        from websockets.sync.client import connect

        self.url = url
        self.timeout = timeout
        self.identity = load_or_create(identity_path)
        # `compression=None` is for wire-level tests (G5): permessage-deflate
        # hides plaintext on its own, so it must be off before a "no plaintext
        # on the wire" result can be attributed to Noise.
        self._ws = (connector or connect)(
            url,
            open_timeout=timeout,
            close_timeout=timeout,
            ssl=ssl_context,
            max_size=2**20,
            compression=compression,
        )
        self.session = CryptoSession(
            self.identity.ffi,
            mode="ik",
            role="initiator",
            connection="module_initiated",
            remote_pub=core_pub,
        )
        self._next_id = 0
        self._handlers: dict[str, Callable[[Any], Any]] = {}
        self._pending: dict[int, queue.Queue[Any]] = {}
        self._pending_lock = threading.Lock()
        #: Seal+send must stay atomic: the replay window is strict
        #: lexicographic, so two threads sealing concurrently could put frame
        #: N+1 on the wire before frame N and the core would reject the pair.
        self._tx_lock = threading.Lock()
        self._stop = threading.Event()
        self._reader_error: BaseException | None = None
        self._handshake()
        #: `websockets.sync` allows exactly one reader, so this thread is it.
        self._reader = threading.Thread(
            target=self._read_loop, name="fake-module-reader", daemon=True
        )
        self._reader.start()

    # ------------------------------------------------------------------ handshake
    def _handshake(self) -> None:
        first = self.session.start()
        if first:
            self._ws.send(encode_handshake(first))
        while not self.session.is_finished():
            wire = self._ws.recv(timeout=self.timeout)
            if not isinstance(wire, (bytes, bytearray)):
                raise VadeError("PROTOCOL_MISMATCH", "core sent a text frame during the handshake")
            reply = self.session.read_handshake(decode_handshake(bytes(wire)))
            if reply:
                self._ws.send(encode_handshake(reply))
        self.session.establish()

    # ------------------------------------------------------------------ reader
    def serve_requests(self, handlers: Mapping[str, Callable[[Any], Any]]) -> None:
        """Answer core->module requests (e.g. `tools/call`) on the reader thread.

        A handler receives the request's `params` and returns the JSON-RPC
        `result` object — exactly the shape a module SDK's `on_rpc` returns.
        Notifications (no `id`) are dispatched but never answered.
        """
        self._handlers.update(handlers)

    def _read_loop(self) -> None:
        """The only `recv()` caller: route responses by id, dispatch requests."""
        try:
            while not self._stop.is_set():
                try:
                    wire = self._ws.recv(timeout=0.1)
                except TimeoutError:
                    continue
                except Exception as exc:  # ConnectionClosed and friends
                    self._reader_error = exc
                    return
                if not isinstance(wire, (bytes, bytearray)):
                    continue  # a text frame is never part of the v1 data plane
                try:
                    header, plaintext = self.session.open(bytes(wire))
                    if header.type is FrameType.CLOSE:
                        return
                    if header.type is FrameType.HEARTBEAT:
                        continue
                    message = json.loads(plaintext.decode("utf-8"))
                except Exception as exc:  # bad frame: the session is unusable
                    self._reader_error = exc
                    return
                if message.get("method") is None:
                    self._deliver_response(message)
                else:
                    self._handle_request(message)
        finally:
            self._fail_pending()

    def _deliver_response(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        if not isinstance(request_id, int):
            return
        with self._pending_lock:
            waiter = self._pending.get(request_id)
        if waiter is not None:
            waiter.put(message)

    def _handle_request(self, message: dict[str, Any]) -> None:
        method = str(message.get("method"))
        request_id = message.get("id")
        handler = self._handlers.get(method)
        if handler is None:
            result: Any = None
            error: dict[str, Any] | None = {
                "code": "NOT_FOUND",
                "message": f"fake module has no handler for {method!r}",
            }
        else:
            try:
                result, error = handler(message.get("params")), None
            except Exception as exc:  # a handler bug must not wedge the fixture
                result, error = None, {"code": "INTERNAL", "message": str(exc)}
        if request_id is None:
            return  # notification: no envelope, nothing to answer
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            reply["error"] = error
        else:
            reply["result"] = result
        self._send(reply)

    def _fail_pending(self) -> None:
        with self._pending_lock:
            waiters = list(self._pending.values())
            self._pending.clear()
        for waiter in waiters:
            waiter.put(_CLOSED)

    def _send(self, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode("utf-8")
        with self._tx_lock:
            self._ws.send(self.session.seal(FrameType.RPC, data))

    # ------------------------------------------------------------------ rpc
    def call(self, method: str, params: Any = None) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        waiter: queue.Queue[Any] = queue.Queue(maxsize=1)
        with self._pending_lock:
            self._pending[request_id] = waiter
        try:
            self._send(payload)
            try:
                message = waiter.get(timeout=self.timeout)
            except queue.Empty:
                raise TimeoutError(
                    f"timed out after {self.timeout}s waiting for the reply to "
                    f"{method!r} (id={request_id}); reader_error={self._reader_error!r}"
                ) from None
        finally:
            with self._pending_lock:
                self._pending.pop(request_id, None)
        if message is _CLOSED:
            raise VadeError("UNAVAILABLE", f"connection closed while waiting for {method!r}")
        return message

    def register(self, manifest: dict[str, Any]) -> dict[str, Any]:
        return self.call("module/register", manifest)

    # ------------------------------------------------------------------ io
    def close(self) -> None:
        self._stop.set()
        try:
            self._ws.close()
        except Exception:  # pragma: no cover - best effort on teardown
            pass
        reader = getattr(self, "_reader", None)
        if reader is not None:
            reader.join(timeout=2)

    def __enter__(self) -> "FakeModule":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fake_module", description="C2 fake module fixture")
    parser.add_argument("--core", default="ws://127.0.0.1:8443/ws", help="core data-plane WS URL")
    parser.add_argument("--core-pub", required=True, help="core static public key (hex, 32 bytes)")
    parser.add_argument("--manifest", required=True, help="manifest JSON file")
    parser.add_argument("--identity", default=str(DEFAULT_IDENTITY), help="module identity seed file")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--once", action="store_true", help="register and exit (default)")
    args = parser.parse_args(argv)

    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    try:
        module = FakeModule(args.core, bytes.fromhex(args.core_pub), identity_path=args.identity, timeout=args.timeout)
    except VadeError as exc:
        print(json.dumps({"error": {"code": exc.code, "message": exc.message}}, ensure_ascii=False))
        return 1
    try:
        reply = module.register(manifest)
    finally:
        module.close()
    print(json.dumps(reply, ensure_ascii=False))
    error = reply.get("error")
    if error:
        print(f"{error.get('code')}: {error.get('message')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
