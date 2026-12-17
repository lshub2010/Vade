"""WS + Noise transport for a module process.

Layout: one `Client` per connection (one reader task, one writer lock, one
heartbeat task), wrapped by `serve()` which owns the reconnect loop.

Deliberate choices:
  * The Noise state machine is the C-01 binding (`vade_protocol`), not a second
    implementation. A hand-written Noise IK would be a second oracle for a
    frozen byte format, and every mismatch would look like "wrong pair code".
  * A single `asyncio.Lock` around `seal_frame` + `ws.send`: `TransportState`
    is not concurrency-safe, and interleaved seals show up as random frame loss.
  * `payload_len`/counter are validated by the binding's `open_frame`; this
    module only peeks the 20-byte header to separate heartbeat/close/rekey from
    RPC before handing the frame over.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import random
import re
import ssl
import struct
import sys
import time
import tempfile
import weakref
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Mapping, NamedTuple
from urllib.parse import urlsplit

from ._lifecycle import CALLBACK_LINK, CallbackLink, retire_callbacks, wait_callback_grace

__all__ = ["serve", "Client", "TransportError", "load_or_create_key", "module_public_key",
           "in_live_event_grant", "live_event_core_fingerprint", "in_authenticated_config"]

HEADER = struct.Struct(">BBBBIIQ")
HEADER_LEN = 20
MAX_PLAINTEXT = 65519

# Windows fds default to text mode and would translate every LF byte into CRLF,
# corrupting binary payloads. POSIX has no O_BINARY; OR-ing 0 is a no-op there.
_O_BINARY = getattr(os, "O_BINARY", 0)

FT_HANDSHAKE = 0x01
FT_RPC = 0x02
FT_EVENT = 0x03
FT_HEARTBEAT = 0x04
FT_CLOSE = 0x05
FT_REKEY = 0x06

PROTOCOL = "vade/v1"
HEARTBEAT_S = 10.0
BACKOFF_MIN = 0.5
BACKOFF_MAX = 30.0


# Only the inbound notification callback can test current-grant provenance.
# No credentials or strong references to links/tasks; child tasks are excluded.
_CONFIG_CALL = ContextVar("_CONFIG_CALL", default=None)
_EVENT_CALL = ContextVar("_EVENT_CALL", default=None)


class _ConfigOrigin(NamedTuple):
    client: weakref.ReferenceType[Any]
    task: weakref.ReferenceType[Any]
    epoch: int
    revision: int
    payload_id: int
    digest: bytes | None
    bound: bool = False


_CONFIG_SOURCE: ContextVar[_ConfigOrigin | None] = ContextVar("_CONFIG_SOURCE", default=None)


def _config_digest(values: Mapping[str, Any]) -> bytes | None:
    try:
        encoded = json.dumps(values, separators=(",", ":"), sort_keys=True, allow_nan=False)
        return hashlib.sha256(encoded.encode("utf-8")).digest()
    except (ValueError, TypeError, RecursionError):
        return None


@contextmanager
def _bind_config_callback(app: Any, revision: int, original: Any, payload: dict[str, Any]):
    """Transfer one wire marker to ModuleApp's defensive copy, never to a nested dispatch."""
    source = _CONFIG_SOURCE.get()
    bound = None
    if (source is not None and not source.bound and source.client() is getattr(app, "_transport", None)
            and source.task() is asyncio.current_task() and type(revision) is int
            and source.revision == revision and source.payload_id == id(original) and source.digest is not None
            and source.digest == _config_digest(payload)):
        bound = source._replace(payload_id=id(payload), bound=True)
    token = _CONFIG_SOURCE.set(bound)
    try:
        yield
    finally:
        _CONFIG_SOURCE.reset(token)


def in_authenticated_config(app: Any, revision: int, values: Any) -> bool:
    """Whether this exact callback belongs to the currently registered Noise link.

    This attests notification provenance only. It confers no subscription, data
    access, operator consent or permission to relax the module's local policy.
    """
    mark = _CONFIG_SOURCE.get()
    if not mark or not mark.bound or type(revision) is not int or not isinstance(values, Mapping):
        return False
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return False
    link = mark.client()
    if (link is None or task is None or mark.task() is not task or mark.revision != revision
            or mark.payload_id != id(values) or getattr(app, "_transport", None) is not link
            or link.app is not app or app.draining or link._closed.is_set()
            or link._registration_epoch != mark.epoch
            or not link._registration_accepted or link._reader is None or link._reader.done()):
        return False
    public = getattr(link._noise, "remote_public", None)
    return isinstance(public, bytes) and len(public) == 32 and _config_digest(values) == mark.digest


def _active_topic(app: Any, client: Any, topic: str, epoch: int) -> bool:
    return (getattr(app, "_transport", None) is client and client.app is app
            and not client._closed.is_set() and not app.draining
            and app._event_enabled and app._subscription_generation == epoch
            and topic in app._granted_topics
            and app._granted_topics == frozenset(app._requested_topics))


def live_event_core_fingerprint(app: Any, topic: str, payload: Any) -> str | None:
    """Full SHA-256 of the authenticated Core key only in this live callback.

    No raw payload or credential is captured in a context inherited by tasks.
    This distinguishes direct/local dispatch from actual delivery; it cannot
    attest to an untrusted module's own behaviour or make a result true.
    """
    mark = _EVENT_CALL.get()
    if mark is None or not isinstance(topic, str) or not isinstance(payload, Mapping):
        return None
    client = mark[0]()
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return None
    if (client is None or task is None or task is not mark[1]() or topic != mark[3]
            or id(payload) != mark[4] or not _active_topic(app, client, topic, mark[2])
            or app._event_calls.get(task) != topic):
        return None
    public = getattr(client._noise, "remote_public", None)
    if not isinstance(public, bytes) or len(public) != 32:
        return None
    return hashlib.sha256(public).hexdigest()


def in_live_event_grant(app: Any, topic: str, payload: Any) -> bool:
    """The exact payload, receive task, subscriber, connection and grant must match."""
    return live_event_core_fingerprint(app, topic, payload) is not None


def in_live_config_grant(app: Any) -> bool:
    """True only on the receiving task and its original, still-live grant."""
    mark = _CONFIG_CALL.get()
    if mark is None:
        return False
    client = getattr(app, "_transport", None)
    return (client is not None and client is mark[0]() and client.app is app
            and not client._closed.is_set()
            and mark[1]() is asyncio.current_task() and not app.draining
            and app._subscription_generation == mark[2] and bool(app._granted_topics))


class TransportError(Exception):
    def __init__(self, code: str, message: str, *, fatal: bool = False) -> None:
        self.code = code
        self.message = message
        self.fatal = fatal
        super().__init__(f"{code}: {message}")


# C-04's generic retry advice also covers interactive authentication. A
# background module must not treat that as permission to repeat credentials.
_RECONNECT = {"UNAVAILABLE", "TIMEOUT", "OVERLOADED", "MODULE_DRAINING"}


def _safe_code(code: str) -> str:
    from .errors import ERROR_CODES

    return code if code in ERROR_CODES else "INTERNAL"


def _socket_error(exc: Exception) -> TransportError:
    """Classify link failures without logging peer text, URLs or credentials."""
    if isinstance(exc, TransportError):
        return exc
    if isinstance(exc, (ssl.SSLCertVerificationError, PermissionError)):
        return TransportError("PERMISSION_DENIED", "socket or TLS verification denied", fatal=True)
    if isinstance(exc, ssl.SSLError) and not isinstance(exc, (ssl.SSLEOFError, ssl.SSLZeroReturnError)):
        return TransportError("PROTOCOL_MISMATCH", "TLS negotiation failed", fatal=True)
    if isinstance(exc, asyncio.TimeoutError):
        return TransportError("TIMEOUT", "socket timed out")
    if isinstance(exc, (OSError, EOFError)):
        return TransportError("UNAVAILABLE", "socket unavailable")

    # Optional dependency: standalone modules need no network stack.
    from websockets.exceptions import ConnectionClosed, InvalidMessage, InvalidStatus

    if isinstance(exc, ConnectionClosed):
        code = exc.rcvd.code if exc.rcvd else None
        # 1001 is also used on Core shutdown; 1012 requests fresh IK.
        if code in (None, 1000, 1001, 1005, 1006, 1011, 1012, 1013, 1014):
            return TransportError("UNAVAILABLE", "connection closed")
        return TransportError("PERMISSION_DENIED" if code == 1008 else "PROTOCOL_MISMATCH",
                              "connection refused", fatal=True)
    if isinstance(exc, InvalidStatus):
        status = exc.response.status_code
        if status in (408, 425, 429) or 500 <= status < 600:
            return TransportError("UNAVAILABLE", "Core temporarily unavailable")
        return TransportError("PERMISSION_DENIED", "websocket upgrade refused", fatal=True)
    if isinstance(exc, InvalidMessage) and isinstance(exc.__cause__, (EOFError, OSError)):
        return _socket_error(exc.__cause__)
    return TransportError("PROTOCOL_MISMATCH", "invalid transport response", fatal=True)


# ---------------------------------------------------------------- key material
def _x25519_public(seed: bytes) -> bytes:
    """Derive the raw X25519 public key; binding first, `cryptography` second."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

        key = X25519PrivateKey.from_private_bytes(seed)
        return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    except ImportError:
        pass
    try:
        import vade_protocol  # type: ignore

        return bytes.fromhex(vade_protocol.FfiIdentity.from_secret_hex(seed.hex()).public_key_hex())
    except ImportError:
        raise TransportError(
            "INTERNAL",
            "cannot derive the module public key: install `cryptography` or the vade_protocol binding",
        ) from None


def module_public_key(seed_hex: str) -> bytes:
    return _x25519_public(bytes.fromhex(seed_hex))


def load_or_create_key(path: Path | str | None = None) -> tuple[str, bytes]:
    """`MODULE_KEY_PATH` (default `data/module.key`), 0600, NEVER overwritten.

    Overwriting the key changes the fingerprint and core's whitelist will
    reject the module — the failure looks like "pairing broke overnight", so
    the reuse rule is enforced here, not left to the caller.
    """
    target = Path(path or os.environ.get("MODULE_KEY_PATH") or "data/module.key")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target.parent, 0o700)
    except OSError:  # pragma: no cover - non-POSIX
        pass
    if target.exists():
        raw = target.read_text(encoding="utf-8").strip()
        if len(raw) != 64:
            raise TransportError("INTERNAL", f"{target} must contain 64 hex chars (32-byte X25519 seed)")
        seed = bytes.fromhex(raw)
        try:
            os.chmod(target, 0o600)
        except OSError:  # pragma: no cover
            pass
        return raw.lower(), _x25519_public(seed)

    seed = os.urandom(32).hex()
    fd = os.open(target, os.O_CREAT | os.O_WRONLY | os.O_EXCL | _O_BINARY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(seed + "\n")
    return seed, _x25519_public(bytes.fromhex(seed))


def fingerprint_of(public_key: bytes) -> str:
    return hashlib.sha256(bytes(public_key)).hexdigest()[:16]


# ---------------------------------------------------------------- core pin
def _pin_path(app) -> Path:
    data_dir = Path(os.environ.get("VADE_DATA_DIR") or "data")
    return data_dir / "core_pin.json"


def load_core_public_key(app) -> bytes | None:
    value = os.environ.get("CORE_PUBLIC_KEY")
    if not value:
        try:
            data = json.loads(_pin_path(app).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        value = data.get("core_public_key") if isinstance(data, dict) else None
        if value is None:
            return None
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value.strip()):
        raise TransportError("INVALID_ARGUMENT", "core public key must be 32 bytes (64 hex chars)", fatal=True)
    return bytes.fromhex(value.strip())


def save_core_pin(app, public_key: bytes, *, tls_fingerprint: str | None = None,
                  only_new: bool = False) -> None:
    path = _pin_path(app)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "core_public_key": bytes(public_key).hex(),
        "fingerprint": fingerprint_of(public_key),
        "tls_fingerprint": tls_fingerprint,
        "pinned_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".pin-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        if only_new:
            # Do not replace a different trust anchor in a concurrent setup.
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


# ---------------------------------------------------------------- TLS
def _fingerprint(name: str, *, legacy: bool) -> str | None:
    """A legacy pin has exactly one meaning per scheme; never try both."""
    pins = [os.environ.get(name)]
    if legacy:
        pins.append(os.environ.get("CORE_FINGERPRINT"))
    values = [pin.strip().lower() for pin in pins if pin]
    if any(not re.fullmatch(r"(?:[0-9a-f]{16}|[0-9a-f]{64})", pin) for pin in values):
        raise TransportError("INVALID_ARGUMENT", f"{name} must be 16 or 64 hex characters", fatal=True)
    if not values:
        return None
    strongest = max(values, key=len)
    if not all(strongest.startswith(pin) for pin in values):
        raise TransportError("INVALID_ARGUMENT", f"conflicting {name} and CORE_FINGERPRINT", fatal=True)
    return strongest


def _tls_context(url: str, app) -> tuple[ssl.SSLContext | None, str | None]:
    is_tls = url.startswith("wss://")
    pin = _fingerprint("CORE_TLS_FINGERPRINT", legacy=is_tls)
    ca_file = os.environ.get("CORE_TLS_CA_FILE")
    if not is_tls:
        if pin or ca_file:
            raise TransportError("INVALID_ARGUMENT", "configured TLS trust requires wss://", fatal=True)
        return None, None
    # A digest is additional identity evidence, not a substitute for the
    # issuer, expiration or hostname check. Private roots are explicit.
    try:
        context = ssl.create_default_context(cafile=ca_file or None)
    except (OSError, ValueError):
        raise TransportError("INVALID_ARGUMENT", "cannot load CORE_TLS_CA_FILE", fatal=True) from None
    return context, pin


def _verify_fingerprint(data: bytes | None, expected: str | None, label: str) -> None:
    if expected is None:
        return
    if not data or not hmac.compare_digest(hashlib.sha256(data).hexdigest()[:len(expected)], expected):
        raise TransportError("PERMISSION_DENIED", f"core {label} fingerprint mismatch", fatal=True)


def _check_tls_pin(app, ws, expected: str | None) -> None:
    if expected is None:
        return
    try:
        tls = ws.transport.get_extra_info("ssl_object")
        der = tls.getpeercert(binary_form=True) if tls is not None else None
    except (AttributeError, OSError, ValueError):
        der = None
    _verify_fingerprint(der, expected, "TLS certificate")


# ---------------------------------------------------------------- Noise
class NoiseChannel:
    """Initiator IK or an explicitly requested first-pairing XXpsk3."""

    def __init__(self, seed_hex: str, core_public_key: bytes, *, pair_psk: bytes | None = None) -> None:
        try:
            import vade_protocol  # type: ignore
        except ImportError:
            raise TransportError(
                "INTERNAL",
                "the vade_protocol binding is not importable; connecting needs "
                "protocol/core (cargo build --features uniffi) or the published wheel",
            ) from None
        self._proto = vade_protocol
        self._expected_public = bytes(core_public_key)
        mode = "ik" if pair_psk is None else "xxpsk3"
        self._identity = vade_protocol.FfiIdentity.from_secret_hex(seed_hex)
        try:
            self._handshake = vade_protocol.FfiHandshake(
                mode=mode,
                role="initiator",
                connection="module_initiated",
                local=self._identity,
                remote_pub=bytes(core_public_key),
                psk=pair_psk,
            )
        except Exception as exc:
            raise TransportError("PERMISSION_DENIED", f"cannot start {mode} handshake: {exc}", fatal=True) from None
        self._transport = None
        self._remote_public: bytes | None = None

    def start(self) -> bytes:
        return _frame(FT_HANDSHAKE, bytes(self._handshake.write(b"")))

    def read_handshake(self, wire: bytes) -> bytes | None:
        header = _peek(wire)
        if header["type"] != FT_HANDSHAKE:
            raise TransportError("PROTOCOL_MISMATCH", f"expected handshake frame, got 0x{header['type']:02x}", fatal=True)
        if len(wire) != HEADER_LEN + header["payload_len"]:
            raise TransportError("INVALID_ARGUMENT", "handshake frame length mismatch", fatal=True)
        try:
            self._handshake.read(wire[HEADER_LEN:])
            remote = self._handshake.remote_static()
            if remote is not None:
                self._remote_public = bytes(remote)
                # XX reveals the responder static key in msg2. Check it
                # against the authenticated preface before sending msg3.
                if not hmac.compare_digest(self._expected_public, self._remote_public):
                    raise TransportError("PERMISSION_DENIED", "unexpected Core static key", fatal=True)
            if not self._handshake.is_finished():
                return _frame(FT_HANDSHAKE, bytes(self._handshake.write(b"")))
            return None
        except TransportError:
            raise
        except Exception as exc:
            raise TransportError("PERMISSION_DENIED", f"handshake failed: {exc}", fatal=True) from None

    def establish(self) -> None:
        try:
            self._transport = self._handshake.into_transport()
        except Exception as exc:
            raise TransportError("PERMISSION_DENIED", f"cannot enter transport mode: {exc}", fatal=True) from None

    @property
    def remote_public(self) -> bytes | None:
        return self._remote_public

    def seal(self, frame_type: int, plaintext: bytes) -> bytes:
        if self._transport is None:
            raise TransportError("INVALID_ARGUMENT", "transport not established")
        if len(plaintext) > MAX_PLAINTEXT:
            raise TransportError("PAYLOAD_TOO_LARGE", f"payload {len(plaintext)} > {MAX_PLAINTEXT}", fatal=True)
        return bytes(self._transport.seal_frame(int(frame_type), plaintext))

    def open(self, wire: bytes) -> bytes:
        if self._transport is None:
            raise TransportError("INVALID_ARGUMENT", "transport not established")
        return bytes(self._transport.open_frame(bytes(wire)))


def _frame(frame_type: int, payload: bytes) -> bytes:
    return HEADER.pack(1, frame_type, 0, 0, len(payload), 0, 0) + bytes(payload)


def _peek(wire: bytes) -> dict[str, Any]:
    if len(wire) < HEADER_LEN:
        raise TransportError("INVALID_ARGUMENT", f"need {HEADER_LEN} header bytes, got {len(wire)}", fatal=True)
    version, ftype, flags, rsv, payload_len, generation, counter = HEADER.unpack(wire[:HEADER_LEN])
    if version != 1:
        raise TransportError("PROTOCOL_MISMATCH", f"frame version {version} != 1", fatal=True)
    if flags or rsv:
        raise TransportError("PROTOCOL_MISMATCH", "reserved header bits must be zero", fatal=True)
    if payload_len > (65535 if ftype == FT_HANDSHAKE else MAX_PLAINTEXT):
        raise TransportError("PAYLOAD_TOO_LARGE", f"payload_len {payload_len} over the frame ceiling", fatal=True)
    if ftype not in (FT_HANDSHAKE, FT_RPC, FT_EVENT, FT_HEARTBEAT, FT_CLOSE, FT_REKEY):
        raise TransportError("PROTOCOL_MISMATCH", f"unknown frame type 0x{ftype:02x}", fatal=True)
    if ftype != FT_HANDSHAKE and counter == 0:
        raise TransportError("PROTOCOL_MISMATCH", "encrypted frame with counter 0", fatal=True)
    return {"type": ftype, "payload_len": payload_len, "generation": generation, "counter": counter}


# ---------------------------------------------------------------- client
class Client:
    #: A wedged private RPC (memory/admin_*, memory/read_session) must not hold
    #: a slot forever; the handler is module code and may block on its own lock.
    rpc_timeout = 30.0

    def __init__(self, app, url: str, ws, noise: NoiseChannel) -> None:
        self.app = app
        self.url = url
        self._ws = ws
        self._noise = noise
        self._pending: dict[str, asyncio.Future[Any]] = {}
        self._registration_request: str | None = None
        self._registration_accepted = False
        self._registration_epoch = 0
        self._seq = 0
        self._send_lock = asyncio.Lock()
        self._closed = asyncio.Event()
        self._close_task: asyncio.Task[None] | None = None
        self._callback_link = CallbackLink(object(), weakref.ref(self))
        self._terminal: TransportError | None = None
        self._reader: asyncio.Task[None] | None = None
        self._heartbeat: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[Any]] = set()

    # ------------------------------------------------------------------ setup
    @classmethod
    async def connect(cls, app, url: str, seed_hex: str, core_public_key: bytes) -> "Client":
        try:
            from websockets.asyncio.client import connect as ws_connect
        except ImportError:
            raise TransportError("INTERNAL", "`websockets` is not installed; `pip install vade-sdk[core]`") from None

        context, pin = _tls_context(url, app)
        try:
            ws = await ws_connect(url, ssl=context, max_size=None, ping_interval=20, ping_timeout=20, close_timeout=5)
        except Exception as exc:
            raise _socket_error(exc) from None
        try:
            _check_tls_pin(app, ws, pin)
            noise = NoiseChannel(seed_hex, core_public_key)
            client = cls(app, url, ws, noise)
            await client._do_handshake()
        except BaseException as exc:
            # Cleanup must not replace cancellation or a permanent pin failure.
            with suppress(Exception):
                await ws.close()
            if isinstance(exc, Exception):
                raise _socket_error(exc) from None
            raise
        client._reader = asyncio.create_task(client._read_loop(), name="vade-sdk-reader")
        client._heartbeat = asyncio.create_task(client._heartbeat_loop(), name="vade-sdk-heartbeat")
        app.log.info("connected", core_key=fingerprint_of(core_public_key))
        return client

    async def _do_handshake(self) -> None:
        await self._raw_send(self._noise.start())
        while True:
            wire = await asyncio.wait_for(self._ws.recv(), timeout=10.0)
            if isinstance(wire, str):  # a JSON peer is a protocol violation
                raise TransportError("PROTOCOL_MISMATCH", "core sent a text frame during the Noise handshake", fatal=True)
            reply = self._noise.read_handshake(bytes(wire))
            if reply is not None:
                await self._raw_send(reply)
            if self._noise._handshake.is_finished():  # type: ignore[attr-defined]
                break
        self._noise.establish()
        expected = _fingerprint("CORE_NOISE_FINGERPRINT", legacy=self.url.startswith("ws://"))
        _verify_fingerprint(self._noise.remote_public, expected, "Noise static key")

    # ------------------------------------------------------------------ io
    async def _raw_send(self, wire: bytes) -> None:
        await self._ws.send(wire)

    async def _send_json(self, frame_type: int, payload: Mapping[str, Any]) -> None:
        origin = CALLBACK_LINK.get()
        if origin is not None and origin.client() is not self:
            raise TransportError("UNAVAILABLE", "callback belongs to another connection")
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        async with self._send_lock:
            if self._closed.is_set():
                raise self._terminal or TransportError("UNAVAILABLE", "connection closed")
            wire = self._noise.seal(frame_type, data)
            try:
                await self._ws.send(wire)
            except Exception as exc:
                # A sealed frame may already have reached Core. Retire this
                # link; never re-seal/re-send a business operation.
                error = _socket_error(exc)
                self._signal_closed(error)
                raise self._terminal or error from None

    async def request(self, method: str, params: Any = None, *, timeout: float = 30.0) -> Any:
        self._seq += 1
        request_id = f"m{self._seq}"
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending[request_id] = future
        if method == "module/register":
            self._registration_request = request_id
            self._registration_accepted = False
            self._registration_epoch += 1
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        try:
            await self._send_json(FT_RPC, message)
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            raise TransportError("TIMEOUT", f"{method} timed out after {timeout}s") from None
        finally:
            self._pending.pop(request_id, None)
            # A simultaneous send failure and reader exit can complete this
            # future before the send coroutine reaches its reply await.
            if future.done() and not future.cancelled():
                future.exception()
            if self._registration_request == request_id:
                self._registration_request = None

    async def notify(self, method: str, params: Any = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        await self._send_json(FT_RPC, message)

    async def _reply(self, request_id: Any, result: Any) -> None:
        if self._closed.is_set():
            return
        await self._send_json(FT_RPC, {"jsonrpc": "2.0", "id": request_id, "result": result})

    async def _reply_error(self, request_id: Any, code: str, message: str) -> None:
        if self._closed.is_set():
            return
        from .errors import ERROR_CODES

        await self._send_json(
            FT_RPC,
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": code, "message": message[:300], "data": {"retriable": ERROR_CODES.get(code, False)}},
            },
        )

    async def _read_loop(self) -> None:
        self._callback_link = self._callback_link._replace(loop=weakref.ref(asyncio.get_running_loop()))
        reason: TransportError | None = None
        try:
            while not self._closed.is_set():
                wire = await self._ws.recv()
                if isinstance(wire, str):
                    raise TransportError("PROTOCOL_MISMATCH", "core sent a text frame on the module channel", fatal=True)
                header = _peek(bytes(wire))
                if header["type"] == FT_HEARTBEAT:
                    # An empty heartbeat is still an authenticated transport frame.
                    # Consume it in order so the next RPC uses the right Noise nonce.
                    self._noise.open(bytes(wire))
                    continue
                if header["type"] == FT_REKEY:
                    self._noise.open(bytes(wire))  # advances the receive generation
                    continue
                if header["type"] == FT_CLOSE:
                    body = json.loads(self._noise.open(bytes(wire)) or b"{}")
                    if not isinstance(body, Mapping):
                        raise TransportError("PROTOCOL_MISMATCH", "invalid close frame", fatal=True)
                    code = _safe_code(str(body.get("code", "UNAVAILABLE")))
                    raise TransportError(code, "Core closed", fatal=code not in _RECONNECT)
                if header["type"] == FT_HANDSHAKE:
                    raise TransportError("PROTOCOL_MISMATCH", "handshake frame after the handshake completed", fatal=True)
                plaintext = self._noise.open(bytes(wire))
                try:
                    message = json.loads(plaintext.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise TransportError("PROTOCOL_MISMATCH", "core sent malformed JSON", fatal=True) from None
                mark = CALLBACK_LINK.set(self._callback_link)
                try:
                    self._dispatch(message)
                finally:
                    CALLBACK_LINK.reset(mark)
        except asyncio.CancelledError:
            raise
        except TransportError as exc:
            reason = exc
        except Exception as exc:  # websockets.ConnectionClosed and friends
            reason = _socket_error(exc)
        finally:
            self._signal_closed(reason)
            self.app.log.warning("disconnected", code=_safe_code(reason.code) if reason else "UNAVAILABLE")

    def _dispatch(self, message: Mapping[str, Any]) -> None:
        method = message.get("method")
        if method is None:
            request_id = message.get("id")
            future = self._pending.pop(str(request_id), None) if request_id is not None else None
            if future is None or future.done():
                self.app.log.debug("response for an unknown id", code="NOT_FOUND")
                return
            error = message.get("error")
            if (request_id == self._registration_request and self._reader is asyncio.current_task()
                    and message.get("jsonrpc") == "2.0" and "error" not in message):
                reply = message.get("result")
                self._registration_accepted = isinstance(reply, Mapping) and reply.get("accepted") is True
            if isinstance(error, Mapping):
                future.set_exception(
                    TransportError(str(error.get("code", "INTERNAL")), str(error.get("message", ""))[:300])
                )
            else:
                future.set_result(message.get("result"))
            return
        if method in ("state/get", "page/get"):
            # Only registered, authenticated requests may reach a page
            # provider. A notification must never trigger side work.
            if (self._reader is not asyncio.current_task() or not self._registration_accepted
                    or message.get("jsonrpc") != "2.0" or type(message.get("id")) not in (int, str)):
                return
            task = asyncio.create_task(self._page_request(message, self._registration_epoch))
        elif method == "events/deliver" and getattr(self.app, "_requested_topics", ()):
            # Sample the grant before enqueue, not when a later generation
            # eventually schedules the callback. Only the Noise reader can
            # mark an inbound notification as a live delivery.
            params = message.get("params")
            topic = params.get("topic") if isinstance(params, Mapping) else None
            generation = self.app._subscription_generation
            if (not isinstance(topic, str) or not _active_topic(self.app, self, topic, generation)):
                return
            live = (self._reader is asyncio.current_task() and "id" not in message
                    and message.get("jsonrpc") == "2.0")
            task = asyncio.create_task(self._handle_request(
                message, grant_epoch=generation, authenticated_event=live,
            ))
        elif method == "module/config" and "id" not in message:
            granted = (getattr(self.app, "_transport", None) is self
                       and getattr(self.app, "_granted_topics", None))
            live = (self._reader is asyncio.current_task() and self._registration_accepted
                    and getattr(self.app, "_transport", None) in (self, None)
                    and message.get("jsonrpc") == "2.0")
            task = asyncio.create_task(self._handle_request(
                message, grant_epoch=self.app._subscription_generation if granted else None,
                config_epoch=self._registration_epoch if live else None,
            ))
        else:
            task = asyncio.create_task(self._handle_request(message))
        self._track(task)

    def _track(self, task: asyncio.Task[Any]) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._request_done)

    def _request_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        # A reply can lose the link after the handler has run. Observe the
        # failed task without dumping peer data or repeating the handler.
        if not task.cancelled() and (error := task.exception()) is not None:
            code = _safe_code(error.code) if isinstance(error, TransportError) else "INTERNAL"
            self.app.log.warning("request handler failed", code=code)

    async def _page_request(self, message: Mapping[str, Any], epoch: int) -> None:
        from .errors import ToolError

        def current() -> bool:
            return (self._registration_epoch == epoch and self._registration_accepted
                    and self._reader is not None and not self._reader.done()
                    and not self._closed.is_set() and self.app._transport is self)

        if not current():
            return
        request_id = message["id"]
        code = "UNSUPPORTED"
        if self.app._ui_pages:
            try:
                result = await asyncio.wait_for(
                    self.app.dispatch_rpc(message["method"], message.get("params")),
                    timeout=min(4.75, self.rpc_timeout),
                )
                if not current():
                    return
                # The C-01 frame includes the RPC envelope. A nominally legal
                # 64 KiB C-19 body may not fit; never split or truncate it.
                frame = {"jsonrpc": "2.0", "id": request_id, "result": result}
                data = json.dumps(frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                if len(data) <= min(self.app.max_payload, MAX_PLAINTEXT):
                    await self._send_json(FT_RPC, frame)
                    return
            except ToolError as exc:
                code = exc.code
            except asyncio.TimeoutError:
                pass
        if current():
            await self._reply_error(request_id, code, "module page read unavailable")

    async def _handle_request(self, message: Mapping[str, Any], *, grant_epoch: int | None = None,
                              authenticated_event: bool = False, config_epoch: int | None = None) -> None:
        method = str(message.get("method"))
        params = message.get("params") or {}
        request_id = message.get("id")
        if method == "tools/call":
            call_id = str(params.get("call_id") or "")
            tool = str(params.get("tool") or "")
            args = params.get("args") or {}
            context = params.get("ctx") if isinstance(params.get("ctx"), Mapping) else {}
            envelope = await self.app.call_tool(tool, args, call_id=call_id, context=context)
            envelope.pop("truncated", None)
            if request_id is not None:
                await self._reply(request_id, envelope)
            return
        if method == "tools/cancel":
            call_id = str(params.get("call_id") or "")
            cancelled = self.app.cancel(call_id)
            if request_id is not None:
                await self._reply(request_id, {"cancelled": bool(cancelled)})
            return
        if method == "module/drain":
            grace_ms = int(params.get("grace_ms") or 0)
            self.app.begin_drain(grace_ms)
            if request_id is not None:
                await self._reply(request_id, {"accepted": True})
            self._track(asyncio.create_task(self._drain_and_stop(grace_ms)))
            return
        if method == "prompts/get":
            if request_id is not None:
                await self._reply_error(request_id, "NOT_FOUND", f"module {self.app.module_id} declares no prompts")
            return
        if method == "module/config":
            # RFC-0018: a notification (no id, no reply). `dispatch_config`
            # never raises, so a bad handler cannot kill the socket.
            revision = params.get("revision")
            try:
                revision_int = int(revision)
            except (TypeError, ValueError):
                revision_int = 0
            values = params.get("values")
            mark = source = None
            if type(revision) is int and revision > 0:
                client, task = weakref.ref(self), weakref.ref(asyncio.current_task())
                if grant_epoch is not None:
                    mark = _CONFIG_CALL.set((client, task, grant_epoch))
                if config_epoch is not None and isinstance(values, dict):
                    source = _CONFIG_SOURCE.set(_ConfigOrigin(
                        client, task, config_epoch, revision, id(values), _config_digest(values),
                    ))
            try:
                await self.app.dispatch_config(revision_int, values)
            finally:
                if source is not None:
                    _CONFIG_SOURCE.reset(source)
                if mark is not None:
                    _CONFIG_CALL.reset(mark)
            return
        if method == "events/deliver":
            topic = str(params.get("topic") or "")
            payload = params.get("payload")
            if grant_epoch is not None and not _active_topic(self.app, self, topic, grant_epoch):
                return
            try:
                if authenticated_event and grant_epoch is not None:
                    mark = _EVENT_CALL.set((weakref.ref(self), weakref.ref(asyncio.current_task()),
                                            grant_epoch, topic, id(payload)))
                    try:
                        result = await self.app.dispatch_event(topic, payload)
                    finally:
                        _EVENT_CALL.reset(mark)
                else:
                    result = await self.app.dispatch_event(topic, payload)
            except Exception as exc:  # a subscriber bug must not kill the socket
                code = str(getattr(exc, "code", "INTERNAL"))
                detail = str(getattr(exc, "message", str(exc)))[:300]
                if request_id is not None:
                    await self._reply_error(request_id, code, detail)
                return
            if request_id is not None:
                await self._reply(request_id, result if isinstance(result, Mapping) else {"ok": True})
            return
        # Private RPCs (memory/read_session, memory/admin_*, ...) are not tools
        # and never appear in the manifest. They are dispatched only when the
        # module explicitly registered a handler; otherwise this stays a clear
        # NOT_FOUND rather than a silent success.
        try:
            result = await asyncio.wait_for(
                self.app.dispatch_rpc(method, params), timeout=self.rpc_timeout
            )
        except asyncio.TimeoutError:
            if request_id is not None:
                await self._reply_error(
                    request_id, "TIMEOUT",
                    f"{method} timed out after {self.rpc_timeout}s",
                )
            return
        except Exception as exc:
            # A handler bug is INTERNAL, not NOT_FOUND: conflating them made a
            # crashed memory query look like "this method does not exist".
            code = str(getattr(exc, "code", "INTERNAL"))
            detail = str(getattr(exc, "message", str(exc)))[:300]
            if request_id is not None:
                await self._reply_error(request_id, code, detail)
            return
        if request_id is not None:
            if not isinstance(result, Mapping):
                # A handler that returns None/list/str must not look like an
                # empty page: core reads top-level `items` and would render
                # "0 memories" while the bug stays invisible.
                await self._reply_error(
                    request_id, "INTERNAL",
                    f"private RPC must return an object, got {type(result).__name__}",
                )
            else:
                await self._reply(request_id, result)

    async def _drain_and_stop(self, grace_ms: int) -> None:
        deadline = time.monotonic() + max(0, grace_ms) / 1000.0
        while self.app.inflight > 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        self.app.log.info("drain complete", code=None, inflight=self.app.inflight)
        self.app.request_stop(0)

    async def _heartbeat_loop(self) -> None:
        failures = 0
        while not self._closed.is_set():
            await asyncio.sleep(HEARTBEAT_S)
            if self._closed.is_set():
                return
            try:
                params = {"load": round(self.app.load(), 3), "inflight": self.app.inflight}
                status = getattr(self.app, "_service_health", None)
                if status is not None:
                    params["service_health"] = status
                await self.request(
                    "module/heartbeat",
                    params,
                    timeout=5.0,
                )
                failures = 0
            except Exception as exc:
                if isinstance(exc, TransportError) and (exc.fatal or exc.code not in _RECONNECT):
                    self._signal_closed(exc)
                    await self.close()
                    return
                failures += 1
                self.app.log.warning(
                    "heartbeat failed", code=_safe_code(getattr(exc, "code", "UNAVAILABLE")), attempts=failures
                )
                if failures >= 3:
                    # Three unanswered beats mean the socket is a zombie; drop it
                    # so the reconnect loop can redo register on a fresh one.
                    await self.close()
                    return

    # ------------------------------------------------------------------ teardown
    def _fail_pending(self, exc: BaseException) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for future in pending:
            if not future.done():
                future.set_exception(exc)

    def _signal_closed(self, reason: TransportError | None = None) -> None:
        if reason and (reason.fatal or reason.code not in _RECONNECT):
            self._terminal = reason
        self._closed.set()
        self._fail_pending(self._terminal or reason or TransportError("UNAVAILABLE", "connection closed"))

    async def close(self) -> None:
        """Close the socket and join the pumps; allow callbacks a bounded grace.

        Retired callbacks keep their original connection and accounting until
        they finish. Closing does not replay unfinished work on the next link.
        """
        # A reader signalling loss does not mean the socket was cleaned up.
        if self._close_task is None:
            self._signal_closed()
            self._close_task = asyncio.create_task(self._shutdown(asyncio.current_task()))
        await asyncio.shield(self._close_task)

    async def _shutdown(self, caller: asyncio.Task[Any] | None) -> None:
        pumps = [t for t in (self._reader, self._heartbeat) if t is not None and t is not caller]
        for task in pumps:
            task.cancel()
        callbacks = retire_callbacks(self._tasks, skip=caller)
        with suppress(Exception):
            await self._ws.close()
        await asyncio.gather(*pumps, return_exceptions=True)
        await wait_callback_grace(callbacks)

    async def wait_closed(self) -> None:
        await self._closed.wait()
        if self._terminal is not None:
            raise self._terminal


def _matching_pin(app, public: bytes) -> bool:
    """A pair code is not permission to replace a preconfigured trust anchor."""
    configured = load_core_public_key(app)
    if configured is not None and not hmac.compare_digest(public, configured):
        raise TransportError("PERMISSION_DENIED", "configured Core key mismatch", fatal=True)
    path = _pin_path(app)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        raise TransportError("PERMISSION_DENIED", "cannot verify the saved Core pin", fatal=True) from None
    key = saved.get("core_public_key") if isinstance(saved, dict) else None
    if not isinstance(key, str) or not re.fullmatch("[a-fA-F0-9]{64}", key) or bytes.fromhex(key) != public:
        raise TransportError("PERMISSION_DENIED", "saved Core key mismatch", fatal=True)
    return True


def _pair_url(url: str) -> str:
    parsed = urlsplit(url)
    if (not url.startswith("wss://") or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.path not in ("", "/", "/ws")
            or parsed.query or parsed.fragment or "?" in url or "#" in url):
        raise TransportError("INVALID_ARGUMENT", "first pairing requires a direct wss:// Core URL", fatal=True)
    return f"wss://{parsed.netloc}/ws/module-pair/v1"


async def _pair_module(app, url: str, seed_hex: str, code: str) -> bytes:
    """One exchange only. No redirects, retry, IK fallback or usable RPC link."""
    from ._pairing import code_shape_ok, derive_psk, normalize

    endpoint = _pair_url(url)
    if (not isinstance(code, str) or len(code) > 128 or not code_shape_ok(normalize(code))
            or app.role == "ui"):
        raise TransportError("INVALID_ARGUMENT", "invalid module pairing request", fatal=True)
    from websockets.asyncio.client import connect

    class Direct(connect):
        def process_redirect(self, exc):
            return exc

    context, tls_pin = _tls_context(endpoint, app)
    async with Direct(endpoint, ssl=context, max_size=2048, max_queue=1, compression=None,
                      open_timeout=5, close_timeout=2) as ws:
        _check_tls_pin(app, ws, tls_pin)
        await ws.send(json.dumps({"module_id": app.module_id}).encode())
        hello = await ws.recv()
        if not isinstance(hello, bytes):
            raise TransportError("PROTOCOL_MISMATCH", "expected a binary preface", fatal=True)
        preface = json.loads(hello.decode("utf-8"))
        if (not isinstance(preface, dict) or set(preface) != {"core_public_key"}
                or not isinstance(preface["core_public_key"], str)
                or not re.fullmatch("[a-f0-9]{64}", preface["core_public_key"])):
            raise TransportError("PROTOCOL_MISMATCH", "invalid pairing preface", fatal=True)
        public = bytes.fromhex(preface["core_public_key"])
        _matching_pin(app, public)
        _verify_fingerprint(public, _fingerprint("CORE_NOISE_FINGERPRINT", legacy=False), "Noise static key")
        noise = NoiseChannel(seed_hex, public, pair_psk=derive_psk(code, public))
        client = Client(app, endpoint, ws, noise)
        await client._do_handshake()
        if noise.remote_public != public:
            raise TransportError("PERMISSION_DENIED", "unexpected Core key", fatal=True)
        params = {"module_id": app.module_id, "instance_id": app.instance_id}
        await client._send_json(FT_RPC, {"jsonrpc": "2.0", "id": 1,
                                         "method": "module/pair.complete", "params": params})
        frame = await ws.recv()
        if not isinstance(frame, bytes) or _peek(frame)["type"] != FT_RPC:
            raise TransportError("PROTOCOL_MISMATCH", "invalid pairing reply", fatal=True)
        reply = json.loads(noise.open(frame).decode("utf-8"))
        expected = {"jsonrpc": "2.0", "id": 1, "result": {
            **params, "paired": True, "fingerprint": fingerprint_of(module_public_key(seed_hex)),
        }}
        if (reply != expected or type(reply["id"]) is not int or reply["result"]["paired"] is not True):
            raise TransportError("PERMISSION_DENIED", "module key not confirmed", fatal=True)
        if not _matching_pin(app, public):
            save_core_pin(app, public, only_new=True)
        return public


# ---------------------------------------------------------------- serve loop
async def serve(app, url: str, *, pair_code: str | None = None) -> int:
    """Connect and register; retry transient link loss, never user operations."""
    if not (url.startswith("ws://") or url.startswith("wss://")):
        app.log.error("--core must be a ws:// or wss:// URL", code="INVALID_ARGUMENT")
        return 2

    key_path = os.environ.get("MODULE_KEY_PATH") or "data/module.key"
    seed_hex, public_key = load_or_create_key(key_path)
    app.log.info(
        "module identity loaded",
        code=None,
        fingerprint=fingerprint_of(public_key),
    )

    if pair_code is not None:
        try:
            core_public_key = await asyncio.wait_for(_pair_module(app, url, seed_hex, pair_code), timeout=15)
        except Exception as exc:
            # Never print secrets, untrusted response data, exception strings
            # or URLs. A failed one-time code is never retried by this loop.
            app.log.error("module pairing failed", code=_safe_code(exc.code) if isinstance(exc, TransportError)
                          else "PERMISSION_DENIED")
            return 2
        finally:
            pair_code = None
        app.log.info("module paired; connecting with IK", code=None)
    else:
        try:
            core_public_key = load_core_public_key(app)
        except TransportError as exc:
            app.log.error("invalid core public key", code=exc.code, msg=exc.message)
            return 2
    if core_public_key is None:
        app.log.error(
            "core public key unknown",
            code="PERMISSION_DENIED",
            msg="set CORE_PUBLIC_KEY (hex) or write data/core_pin.json; IK cannot start without it",
        )
        return 2

    app._stopped = asyncio.Event()
    backoff = BACKOFF_MIN
    attempts = 0
    while not app.draining and not app._stopped.is_set():
        attempts += 1
        client = None
        try:
            client = await Client.connect(app, url, seed_hex, core_public_key)
            result = await client.request("module/register", app.manifest(), timeout=15.0)
            if not isinstance(result, Mapping) or result.get("accepted") is not True:
                raise TransportError("PERMISSION_DENIED", "registration not accepted", fatal=True)
            app.log.info("registered", code=None, tools=len(app.tool_names),
                         fingerprint=fingerprint_of(public_key))
            app._transport = client
            await app._start_event_delivery()
            backoff = BACKOFF_MIN
            attempts = 0
            disconnected = asyncio.create_task(client.wait_closed())
            stopped = asyncio.create_task(app._stopped.wait())
            try:
                done, _ = await asyncio.wait((disconnected, stopped), return_when=asyncio.FIRST_COMPLETED)
                if disconnected in done:
                    await disconnected  # preserve an explicit policy/auth refusal
            finally:
                disconnected.cancel()
                stopped.cancel()
                await asyncio.gather(disconnected, stopped, return_exceptions=True)
        except TransportError as exc:
            permanent = exc.fatal or exc.code not in _RECONNECT
            if permanent or attempts == 1 or attempts % 10 == 0:
                app.log.error("connection failed", code=_safe_code(exc.code), attempts=attempts)
            if permanent:
                return 2
        finally:
            if client is not None:
                app._transport = None
                try:
                    await client.close()
                finally:
                    await app._stop_event_delivery()

        if app.draining or app._stopped.is_set():
            break
        delay = min(BACKOFF_MAX, backoff * random.uniform(0.8, 1.2))
        app.log.info("reconnecting", code=None, delay_s=round(delay, 3))
        try:
            await asyncio.wait_for(app._stopped.wait(), timeout=delay)
            break
        except asyncio.TimeoutError:
            pass
        backoff = min(BACKOFF_MAX, backoff * 2)

    app.log.info("stopped", code=None)
    return app._exit_code
