"""Process lifecycle and component assembly.

Component contract (all batches): a package exposes `def install(app) -> None`
in its **`__init__.py`**. Discovery is by module scan, never a hardcoded name
list: a fixed tuple silently skips late batches (C3b's `skill`, C3d's
`events`) and `except ImportError: continue` hides it.

Missing `session`/`policy`/`audit` in strict mode aborts startup (fail-closed).
`strict` is the inverse of `[dev].allow_missing_components`.

The four slots C3 owns are created by `slots.install_slots(app)`.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import pkgutil
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import logging as vade_logging
from .config import Config, load_config
from .errors import VadeError
from .identity.pairing import PairingStore
from .identity.store import Identity, load_or_create
from .identity.whitelist import Whitelist
from .registry.api import RegistryAPI
from .registry.config_push import filter_values, revision_for
from .registry.manifest import ManifestError, validate_manifest
from .registry.table import Registry
from .slots import install_slots
from .transport.connection import RpcError

__all__ = ["App", "create_app", "install_components", "make_rpc_handler", "INFRA", "REQUIRED"]

INFRA = {"transport", "crypto_gateway", "registry", "identity"}
REQUIRED = {"session", "policy", "audit"}

log = vade_logging.get_logger("vade.app")


class App:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.identity: Identity | None = None
        self.whitelist: Whitelist | None = None
        self.pairing: PairingStore | None = None
        self.registry: Registry | None = None
        self.registry_api: RegistryAPI | None = None
        #: `router.ModuleCaller` protocol implementation, assigned by `startup()`
        #: (C2) so C3's `install()` can build the Router instead of None.
        self.module_caller: Any = None
        self.transport: Any = None
        self.crypto_gateway: Any = None
        self.heartbeat_interval_s = float(config.get("core.heartbeat_interval_s", 10))
        self.prompt_hooks: list[Any] = []
        self.tool_failure_hooks: list[Any] = []
        self.on_session_end: list[Any] = []
        self.on_turn_terminal: list[Any] = []
        self.on_session_delete: list[Any] = []
        self.stopping = False
        self.approval_port: Any = None
        #: C3's `MemoryPort` adapter (`vade.memory`). Optional: a core without a
        #: registered memory module keeps it as an adapter that answers
        #: `NOT_FOUND`, and `_LazyMemory` turns that into an empty prompt
        #: section rather than a failed turn.
        self.memory_port: Any = None
        #: RFC-0018: `module_id` -> config values to push. Default source is the
        #: C-18 1.2.0 `[modules.<module_id>]` table; a callable here overrides it
        #: (tests, embedders), and `module_config` prefers it.
        self.module_config_source: Any = None
        #: RFC-0018: `(module_id, instance_id)` -> `(last revision sent, values
        #: sent with it)`. The values decide a bump: a reconnect with unchanged
        #: values reuses its revision (the module ignores it), while a changed
        #: value must get the next number — a reused one would be dropped by the
        #: module's `revision <= applied` check.
        self._config_pushes: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}
        #: RFC-0018: in-flight `module/config` tasks. asyncio keeps only a WEAK
        #: reference to a task; without this set a pending push can be collected
        #: before it ever runs.
        self._config_tasks: set[Any] = set()
        self.started = False

    # ------------------------------------------------------------------ lifecycle
    async def startup(self) -> None:
        self.stopping = False
        cfg = self.config
        # Compile C-18 before opening any files or accepting a registration.
        # C-02 and the approval adapter must use one immutable configuration.
        from .policy import build_engine

        self.policy = build_engine(self)
        vade_logging.setup_logging(str(cfg.get("core.log_level", "info")))
        data_dir = Path(str(cfg.get("core.data_dir", "./data")))

        self.identity = load_or_create(data_dir)
        log.info(
            "core identity loaded",
            extra={"code": None, "msg": f"fingerprint={self.identity.fp8}"},
        )
        self.whitelist = Whitelist(data_dir / "identity" / "whitelist.json", on_revoke=self._revoke_connection)
        self.registry = Registry(
            configured_risk=self.policy.configured_risk,
            heartbeat_interval_s=self.heartbeat_interval_s,
            close_connection=self._close_connection,
            drain_connection=self._drain_connection,
            paired_fingerprint=self._paired_fingerprint,
            persist_enabled=self.whitelist.set_module_enabled,
        )
        # Every revoke path — the whitelist callback and the admin route that
        # calls the registry directly — must close handshaken-but-unregistered
        # sockets too. The registry cannot see them; this wrapper can.
        self._install_revoke_sweep()
        self.registry_api = RegistryAPI(self.registry)
        for entry in self.whitelist.entries():
            if entry.module_only or entry.module_disabled:
                self.registry.restore_enrolled_module(entry.module_id, entry.instance_id, entry.fingerprint,
                                                      enabled=not entry.module_disabled)
        self.pairing = PairingStore(
            data_dir / "pairing.sqlite3",
            existing_fingerprint=self._existing_module_fingerprint,
            core_public_key=self.identity.public_key,
            on_invalidate=self._audit_module_invite,
        )
        self.pairing.add_slot_listener(self.registry.invitation_slot)

        install_slots(self)
        # Import first, then let the package replace the attribute with its
        # facade. `install()` used to early-return because `app.transport` was
        # already the module object, so the facade dict (and its connection
        # table) never existed.
        self.transport = importlib.import_module("vade.transport")
        if hasattr(self.transport, "install"):
            self.transport.install(self)
        self.crypto_gateway = importlib.import_module("vade.crypto_gateway")
        if hasattr(self.crypto_gateway, "install"):
            self.crypto_gateway.install(self)
        # The core->module RPC client is a transport capability (it needs the
        # live connection table), so it is assembled here, before
        # `install_components` builds C3's Router. Without it the router is None
        # and every turn answers "no capability" — the gap the review found.
        from .router.caller import ConnectionCaller

        self.module_caller = ConnectionCaller(self._connections)
        self.started = True

    async def quiesce(self) -> None:
        """Publish terminal/close notifications before transport teardown.

        Stop accepting new RPCs, keep the store and sockets alive, and give
        bounded best-effort subscriber queues a single shared flush deadline.
        """
        if self.stopping:
            return
        self.stopping = True
        finish = getattr(getattr(self, "session", None), "quiesce", None)
        if callable(finish):
            await finish()
        bus = getattr(self, "event_bus", None)
        if bus is not None:
            try:
                await asyncio.wait_for(bus.drain(), timeout=5.0)
            except Exception as exc:
                log.warning("event flush incomplete", extra={
                    "code": "UNAVAILABLE", "msg": type(exc).__name__,
                })
            finally:
                bus.close()

    async def shutdown(self) -> None:
        try:
            await self._shutdown_components()
        finally:
            # Listener/factory closures can keep the App graph alive after
            # asyncio.run returns. Release the native owner while its library
            # and runtime are still available, even if component cleanup failed.
            if isinstance(self.identity, Identity):
                self.identity.close()
            self.started = False

    async def _shutdown_components(self) -> None:
        await self.quiesce()
        managed = getattr(getattr(self, "admin", None), "local_modules", None)
        if managed is not None:
            await managed.close()
        # C5a retention first: it is the one thread that touches the audit
        # store without a caller asking. Left running, a sweep could DROP a day
        # table while the next process holds the same file — and a joined stop
        # keeps `shutdown()` deterministic for tests and restarts.
        retention = getattr(self, "audit_retention", None)
        if retention is not None:
            retention.stop()
        if self.pairing is not None:
            self.pairing.close()
        # C3 first: ending the sessions is the step everything else depends on.
        # `SessionLog.close()` fires `app.on_session_end` (C3d's `session.closed`
        # beat reads the transcript through `sessions.db`, C5a's grant cleanup),
        # closes the RFC-0008 dialogs on the still-attached sockets, awaits the
        # turn workers and only then closes the store. Closing `app.blob` before
        # this would pull the attachment service out from under a turn that is
        # still finalizing (`_LazyBlobs` resolves it at call time), and the beat
        # must reach devices before their sinks are detached inside `close()`.
        session = getattr(self, "session", None)
        if session is not None:
            close_session = getattr(session, "close", None)
            if callable(close_session):
                result = close_session()
                if inspect.isawaitable(result):
                    await result
        # RFC-0004: the blob store holds a sqlite handle *and* a GC task; close
        # both with the app so a restart does not depend on process exit. The
        # async closer is preferred because it awaits the cancelled sweeper
        # instead of leaving a pending task behind (`BlobApp` exposes both:
        # `aclose` awaits, `close` is the sync fallback).
        blob = getattr(self, "blob", None)
        if blob is not None:
            closer = getattr(blob, "aclose", None) or getattr(blob, "close", None)
            if callable(closer):
                result = closer()
                if inspect.isawaitable(result):
                    await result
        # The last session may have queued rows in its close hooks. Drain
        # both audit queues after those producers stop and before process exit.
        writer = getattr(self, "audit_writer", None)
        if writer is not None and callable(getattr(writer, "close", None)):
            await asyncio.to_thread(writer.close)

    # ------------------------------------------------------------------ hooks
    def _connections(self) -> dict[str, Any]:
        """Live connection table, whichever shape `transport` currently has."""
        transport = self.transport
        if isinstance(transport, dict):
            return transport.get("connections") or {}
        return getattr(transport, "CONNECTIONS", None) or {}

    def _close_connection(self, connection_id: str) -> None:
        """Called by `Registry` from a sync (admin) thread.

        `Connection.close` is async, so the old direct call only built a
        coroutine and closed nothing. `request_close` schedules the real close
        on the connection's own loop.
        """
        connection = self._connections().get(connection_id)
        if connection is not None:
            connection.request_close(1001, "closed by core")

    def _drain_connection(self, connection_id: str) -> None:
        """Graceful operator disable only; revocation never calls this."""
        connection = self._connections().get(connection_id)
        request = getattr(connection, "request_drain", None)
        if callable(request):
            managed = getattr(getattr(self, "admin", None), "local_modules", None)
            if managed is not None:
                managed.on_drain(connection, getattr(getattr(connection, "crypto", None), "remote_fingerprint", ""))
            request()
        else:
            self._close_connection(connection_id)

    def _audit_module_invite(self, module_id: str, reason: str) -> None:
        audit = getattr(self, "audit", None)
        if audit is not None:
            try:
                audit.record({"kind": "module.invite.invalidated", "status": "denied",
                              "code": "CODE_EXPIRED" if reason == "expired" else "CODE_INVALID",
                              "module_id": module_id, "extra": {"reason": reason}})
            except Exception:
                log.error("module invitation audit unavailable")

    def _existing_module_fingerprint(self, module_id: str) -> str | None:
        """Constraint 5 input: the key already paired to this module, if any."""
        return self.whitelist.fingerprint_for(module_id) if self.whitelist is not None else None

    def _paired_fingerprint(self, module_id: str, instance_id: str) -> str | None:
        """Registry trust input: the key paired to this exact node, if any."""
        return self.whitelist.fingerprint_for(module_id, instance_id) if self.whitelist is not None else None

    def _close_matching_connections(self, fingerprint: str, *, skip: set[str] | None = None) -> list[str]:
        """Close every live socket whose handshake proved `fingerprint`.

        `Connection.crypto` is attached before `run()` and
        `remote_fingerprint` is set by the handshake, so this table is the
        complete answer — registered or not. Browsers have no crypto and are
        skipped: a cookie session is not a key.
        """
        closed: list[str] = []
        skipped = skip or set()
        for connection_id, connection in list(self._connections().items()):
            if connection_id in skipped:
                continue
            crypto = getattr(connection, "crypto", None)
            remote = getattr(crypto, "remote_fingerprint", None) if crypto is not None else None
            if not remote or str(remote) != fingerprint:
                continue
            closer = getattr(connection, "request_close", None)
            if callable(closer):
                closer(1001, "fingerprint revoked")
                closed.append(connection_id)
        return closed

    def _install_revoke_sweep(self) -> None:
        """Make `registry.revoke_fingerprint(fp)` sweep unregistered sockets.

        `/admin/api/nodes/{id}/revoke` calls the registry directly, and the
        registry only knows nodes that finished `module/register`. A peer that
        handshook and is about to register is invisible there but fully
        authenticated here, so the sweep is attached to the call every revoke
        entry point already goes through. Idempotent: installing twice keeps
        the first wrapper, never a chain of them.
        """
        registry = self.registry
        if registry is None or getattr(registry, "_vade_revoke_sweep_installed", False):
            return
        original = registry.revoke_fingerprint

        def revoke_and_sweep(fingerprint: str, *, guard=None) -> tuple[str, ...]:
            closed = tuple(original(fingerprint) if guard is None else original(fingerprint, guard=guard))
            self._close_matching_connections(fingerprint, skip=set(closed))
            return closed

        registry.revoke_fingerprint = revoke_and_sweep  # type: ignore[method-assign]
        registry._vade_revoke_sweep_installed = True  # type: ignore[attr-defined]

    def _revoke_live(self, fingerprint: str) -> list[str]:
        """Registry revoke + the sockets the registry cannot see, exactly once.

        When the sweep wrapper is installed, `revoke_fingerprint` already does
        the second half; sweeping again would just call `request_close` twice.
        """
        closed: list[str] = []
        if self.registry is not None:
            closed = [str(cid) for cid in self.registry.revoke_fingerprint(fingerprint)]
        if not getattr(self.registry, "_vade_revoke_sweep_installed", False):
            closed += self._close_matching_connections(fingerprint, skip=set(closed))
        return closed

    def _revoke_connection(self, fingerprint: str, removed_ids: tuple[str, ...] = ()) -> None:
        """Unbind a key: close every live socket that proved it, right now.

        The registry only knows *registered* nodes. A socket that has finished
        the Noise handshake but has not sent `module/register` yet owns no
        `NodeRecord`, so iterating the registry alone left exactly the most
        dangerous peer connected: authenticated, holding a session key, not yet
        visible in the table an operator revokes from.
        """
        closed = self._revoke_live(fingerprint)
        if closed:
            log.info(
                "revoked fingerprint closed live connections",
                extra={"code": None, "msg": f"fingerprint={fingerprint[:16]} connections={len(closed)}"},
            )
        # RFC-0016 §5.6-17 / Q4 (RFC default, NOT 拍板): unbinding a device
        # kills its minted blob tokens in the same stroke — without this the
        # tokens of an unbound device stay valid until their TTL ceiling
        # (900 s), and a revoked pairing could keep uploading. `removed_ids`
        # are the deleted `module#instance` names, i.e. exactly the
        # `device_id` values tokens were minted against (§5.1-1).
        blob = getattr(self, "blob", None)
        service = getattr(blob, "service", None) if blob is not None else None
        if service is not None:
            for device_id in removed_ids:
                service.revoke_device(device_id)

    def print_fingerprint(self) -> str:
        """ONLY the core identity fp8 (`SHA-256(core_pub)[:16]`).

        The TLS SPKI fingerprint is a different value and a different command;
        mixing them makes the QR code comparison fail for the user.
        """
        if self.identity is None:
            data_dir = Path(str(self.config.get("core.data_dir", "./data")))
            if not (data_dir / "core.key").exists():
                # A read-only query must not create key material as a side
                # effect; `load_or_create` on an existing file only loads.
                raise VadeError("NOT_FOUND", "core identity does not exist yet; start the core once to create data/core.key")
            self.identity = load_or_create(data_dir)
        return self.identity.fp8

    # ------------------------------------------------------------------ module RPC
    def _peer_fingerprint(self, connection: Any) -> str:
        crypto = getattr(connection, "crypto", None)
        fingerprint = getattr(crypto, "remote_fingerprint", None) if crypto is not None else None
        if not fingerprint:
            raise VadeError("PERMISSION_DENIED", "module RPC requires an authenticated Noise session", fatal=True)
        return str(fingerprint)

    def register_module(self, connection: Any, params: Any) -> Any:
        """`module/register`: validate first, then place the node in the table.

        Rejections come back as a JSON-RPC error on the same connection (the
        module may fix the manifest and retry); only an unauthenticated caller
        is fatal.
        """
        if self.registry is None:
            raise VadeError("INTERNAL", "registry is not available")
        try:
            manifest = validate_manifest(params if params is not None else {})
        except ManifestError as exc:
            return RpcError("MANIFEST_INVALID", exc.message)
        except VadeError as exc:
            return RpcError(exc.code, exc.message)

        # Three identities must agree: the key that finished the handshake, the
        # pairing record that key belongs to, and the manifest claiming a slot.
        # The question is set membership — is this key paired to
        # `module#instance`? — never "does it equal the first name in sorted
        # order": a pooled module shares one key across instances, and taking
        # the lexicographic minimum rejected every worker but one (P1-3).
        # `device_id` from the transport is only a hint; it is `None` when the
        # key is ambiguous. None allowed therefore means "no pairing" and this
        # must fail closed — a paired module A declaring itself as B would
        # otherwise inherit B's tools and approval surface (review D1).
        fingerprint = self._peer_fingerprint(connection)
        if getattr(connection, "module_only", False) and manifest.role == "ui":
            return RpcError("PERMISSION_DENIED", "module pairing does not grant a UI device identity")
        claimed = f"{manifest.module_id}#{manifest.instance_id}"
        allowed = self._paired_devices(fingerprint)
        if not allowed:
            raise VadeError(
                "PERMISSION_DENIED",
                "module/register requires a paired module identity on this connection",
                fatal=True,
            )
        if claimed not in allowed:
            raise VadeError(
                "PERMISSION_DENIED",
                f"key {fingerprint[:16]} is not paired to {claimed!r} "
                f"(paired to {sorted(allowed)!r})",
                fatal=True,
            )
        managed = getattr(getattr(self, "admin", None), "local_modules", None)
        if managed is not None and not managed.accepts(manifest, fingerprint, connection.connection_id):
            return RpcError("PERMISSION_DENIED", "local module does not match the approved release")
        # The claim is now proven by the pairing record, so bind it: blob
        # tokens and `ui/*` page authorisation read `connection.device_id`, and
        # a pooled worker must carry its own name, not a sibling's.
        if getattr(connection, "device_id", None) != claimed:
            connection.device_id = claimed

        kind = "device" if manifest.role == "ui" else "module"
        auth_mode = "module_key"
        # The credential class follows the ROLE the key proved at registration
        # (21-C2 §"kind 与 auth_mode 由握手时的 role 决定"): `role=ui` keeps the
        # `device_key` the handshake gave it — a device may approve — while a
        # tool/evolve module is demoted to `module_key`, which is NOT an
        # approvals principal. Without this a whitelisted module could approve
        # the high-risk call it is waiting on, i.e. approve itself.
        if kind == "module" or getattr(connection, "auth_mode", None) is None:
            connection.auth_mode = auth_mode
        try:
            registration = self.registry.register(
                manifest,
                fingerprint=fingerprint,
                connection_id=connection.connection_id,
                kind=kind,
                auth_mode=auth_mode,
            )
        except VadeError as exc:
            return RpcError(exc.code, exc.message)
        # Only a successful, verified registration may name a node for
        # liveness, disconnect and audit. Neither heartbeat params nor an
        # untrusted manifest on a rejected registration can select a node.
        connection.registered_node = (manifest.module_id, manifest.instance_id)
        if managed is not None:
            managed.registered(manifest, fingerprint, connection.connection_id)
        # A successful register is a new link: clear the old failure window so a
        # reconnect after a restart is not refused by a circuit opened during
        # the outage (see CircuitBreaker.reset).
        router = getattr(self, "router", None)
        breaker = getattr(router, "breaker", None)
        if breaker is not None:
            breaker.reset(manifest.module_id, manifest.instance_id)
        # RFC-0018: after the module is in the table, hand it the configuration
        # it declared. A reconnect with unchanged values resends the SAME
        # revision (see `revision_for(..., changed=False)`), so already-correct
        # runtime state is not reset; a changed value does bump.
        self._schedule_config_push(connection, manifest)
        return {
            "accepted": registration.accepted,
            "session_id": registration.session_id,
            "tool_names": list(registration.tool_names),
        }

    def _schedule_config_push(self, connection: Any, manifest: Any) -> None:
        """Fire `module/config` as a task: `register_module` is sync by design.

        The registration result must not wait on a push (the module may be slow
        to apply it), and a failure must not turn a good registration into an
        error — the task swallows its own exceptions inside
        `push_module_config`.
        """
        try:
            task = asyncio.get_running_loop().create_task(
                self.push_module_config(connection, manifest)
            )
            # asyncio holds only a weak reference: keep the task alive until it
            # finishes, then drop it so a long-lived core does not accumulate
            # completed tasks.
            self._config_tasks.add(task)
            task.add_done_callback(self._config_tasks.discard)
            # A background task's exception is otherwise only printed by the
            # loop's "never retrieved" handler, long after registration.
            task.add_done_callback(_log_config_push_failure)
        except RuntimeError:
            # No running loop (a unit test calling register_module directly):
            # the push is best-effort, so skipping it is correct.
            return

    def _evolve_consumer(self, connection: Any, manifest: Any) -> bool:
        """No policy disclosure to a role claim, stale socket or undeclared peer."""
        bus = getattr(self, "event_bus", None)
        if bus is None or getattr(manifest, "role", None) != "evolve":
            return False
        who = bus.identify(connection)
        return (who.module_id == manifest.module_id and who.instance_id == manifest.instance_id
                and who.role == "evolve" and bool({"session.turn", "session.closed"} & set(who.declared))
                and bus.table.is_allowlisted(who.module_id, who.fingerprint))

    def refresh_evolve(self, key: str) -> list[asyncio.Task[Any]]:
        """Schedule only for the currently authenticated, opted-in consumers."""
        wire_key = {"evolve.enabled": "evolve_enabled", "evolve.nudge_interval": "nudge_interval"}[key]
        tasks: list[asyncio.Task[Any]] = []
        if self.registry is None:
            return tasks
        for record in self.registry.snapshot():
            if not record.enabled or not record.connection_id or record.role != "evolve":
                continue
            conn = self._connections().get(record.connection_id)
            if conn is None or not self._evolve_consumer(conn, record.manifest):
                continue
            declared = record.manifest.config_schema or {}
            if wire_key not in declared:
                if wire_key == "evolve_enabled" and not self.event_bus.evolve_enabled:
                    # Older consumers have no stop notification. Disconnect an
                    # active subscription once so its background jobs stop;
                    # registration may resume, but transcript access may not.
                    sub = self.event_bus.table.get(record.connection_id)
                    if sub and sub.topics and callable(getattr(conn, "request_close", None)):
                        conn.request_close(1001, "evolve disabled")
                continue
            from .registry.limit_delivery import on_connection_loop

            task = asyncio.create_task(on_connection_loop(
                conn, lambda link=conn, manifest=record.manifest: self.push_module_config(link, manifest),
            ))
            self._config_tasks.add(task)
            task.add_done_callback(self._config_tasks.discard)
            task.add_done_callback(_log_config_push_failure)
            tasks.append(task)
        return tasks

    async def push_module_config(self, connection: Any, manifest: Any) -> frozenset[str]:
        """Send `module/config` when the module declared keys core has values for.

        Never raises: a config push is best-effort. A module that cannot apply a
        value logs it itself; registration must not fail because of it.
        """
        declared = getattr(manifest, "config_schema", None) or {}
        if not declared:
            return frozenset()  # no declared config
        from .registry.recall_policy import reserved_fields, send_recall_policy

        configured = self.module_config(manifest.module_id)
        for name in reserved_fields(manifest):
            configured.pop(name, None)
        # Consent can NEVER come from modules.*. Both values are derived
        # from the effective Core policy only for authenticated consumers.
        configured.pop("evolve_enabled", None)
        # Never allow modules.* or a config source to invent an active revision.
        # This one-shot value is minted only on authorized close deliveries.
        configured.pop("active_skill_revisions", None)
        # A declaration of support, not a remotely controllable grant.
        configured.pop("transcript_result_digest_v1", None)
        if manifest.role == "evolve":
            from .registry.session_policy import managed_fields

            # Only the live, pinned, subscribed path can supply these limits.
            for name in managed_fields(manifest):
                configured.pop(name, None)
            configured.pop("nudge_interval", None)
            if self._evolve_consumer(connection, manifest):
                bus = self.event_bus
                if "evolve_enabled" in declared:
                    configured["evolve_enabled"] = bus.evolve_enabled and bus.table.allow_transcript
                if "nudge_interval" in declared:
                    interval = self.config.get("evolve.nudge_interval", 10)
                    if type(interval) is int and 5 <= interval <= 50:
                        configured["nudge_interval"] = interval
                    else:
                        self._audit_config(manifest, "nudge_interval", "outside_policy_range")
        if not configured:
            return await send_recall_policy(self, connection, manifest)
        values, rejected = filter_values(declared, configured)
        for key, reason in rejected:
            self._audit_config(manifest, key, reason)
        if not values:
            return await send_recall_policy(self, connection, manifest)
        key = (manifest.module_id, manifest.instance_id)
        previous_revision, previous_values = self._config_pushes.get(key, (None, None))
        # Same values (a reconnect) reuse the revision the module already holds;
        # any real change gets the next number, or the module drops it as stale.
        revision = revision_for(previous_revision, changed=values != previous_values)
        self._config_pushes[key] = (revision, dict(values))
        try:
            async with asyncio.timeout(2.0):
                await connection.notify("module/config", {"revision": revision, "values": values})
            return frozenset(values) | await send_recall_policy(self, connection, manifest)
        except Exception as exc:  # best-effort: the link may already be closing
            log.warning(
                "module/config push failed",
                extra={"code": None, "msg": type(exc).__name__},
            )
            if values.get("evolve_enabled") is False and callable(getattr(connection, "request_close", None)):
                connection.request_close(1001, "evolve disabled")
            return frozenset()

    def module_config(self, module_id: str) -> dict[str, Any]:
        """Configured values for one module, from `[modules.<module_id>]` (C-18 1.2.0).

        The table lookup is by WHOLE key on purpose: a module id is
        `com.example.memory`, and `config.get("modules." + module_id)` would
        split it into four path segments and always miss. `Config.section` hands
        back the raw mapping, so the id keeps its dots.

        `module_config_source`, when set to a callable, wins: tests drive the
        channel with a plain lambda instead of writing a `core.toml`, and an
        embedder can override the source without editing the file.
        """
        source = getattr(self, "module_config_source", None)
        if callable(source):
            return dict(source(module_id) or {})
        table = self.config.section("modules").get(module_id)
        if not isinstance(table, Mapping):
            return {}
        return {str(key): value for key, value in table.items()}

    def _audit_config(self, manifest: Any, key: str, reason: str) -> None:
        writer = getattr(self, "audit_writer", None)
        if writer is None:
            return
        try:
            writer.record({
                "kind": "module.config_rejected",
                "status": "ok",
                "extra": {
                    "module_id": manifest.module_id,
                    "instance_id": manifest.instance_id,
                    "key": key,
                    "reason": reason,
                },
            })
        except Exception:  # an audit sink must never break registration
            log.warning("module/config audit failed", extra={"code": None, "msg": key})

    def _paired_devices(self, fingerprint: str) -> frozenset[str]:
        """`module#instance` names the whitelist pairs this key to.

        Prefers the plural query. A whitelist from an older revision (or a
        test double) only answers with one name; that is still a valid
        membership check for the single-instance case.
        """
        whitelist = self.whitelist
        if whitelist is None:
            return frozenset()
        plural = getattr(whitelist, "devices_for_fingerprint", None)
        if callable(plural):
            return frozenset(str(name) for name in plural(fingerprint))
        single = getattr(whitelist, "device_for_fingerprint", None)
        name = single(fingerprint) if callable(single) else None
        return frozenset({str(name)}) if name else frozenset()

    def update_module_capabilities(self, connection: Any, params: Any) -> Any:
        if self.registry is None:
            raise VadeError("INTERNAL", "registry is not available")
        fingerprint = self._peer_fingerprint(connection)
        try:
            manifest = validate_manifest(params if params is not None else {})
            managed = getattr(getattr(self, "admin", None), "local_modules", None)
            if managed is not None and not managed.accepts(manifest, fingerprint, connection.connection_id, update=True):
                return RpcError("PERMISSION_DENIED", "local capabilities must match the current approved module")
            epoch = self.registry.update_capabilities(manifest, fingerprint=fingerprint)
        except ManifestError as exc:
            return RpcError("MANIFEST_INVALID", exc.message)
        except VadeError as exc:
            return RpcError(exc.code, exc.message)
        return {"accepted": True, "cap_epoch": epoch, "tool_names": list(manifest.tool_names)}


def _log_config_push_failure(task: Any) -> None:
    """Surface a crashed config push without failing the registration."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.warning(
            "module/config push crashed",
            extra={"code": None, "msg": f"{type(exc).__name__}: {exc}"},
        )


def make_rpc_handler(app: App) -> Any:
    """JSON-RPC dispatcher for the data plane (C2 owns the wire, not the tools)."""

    async def handler(connection: Any, message: dict[str, Any]) -> Any:
        method = message.get("method")
        params = message.get("params")
        if method is None:
            # A response is not a request: `Connection` routes it to its own
            # pending-request table before this handler is ever called.
            return None
        if getattr(app, "stopping", False):
            return RpcError("UNAVAILABLE", "core is shutting down")
        if getattr(connection, "module_only", False):
            # A PSK-paired module gets the C-05 module surface only. Its
            # identity never implies UI/session/blob or administrative power.
            fp = getattr(connection, "device_key", None)
            if (app.whitelist is None or not fp or not app.whitelist.module_only(fp)
                    or app.registry is None or app.registry.is_revoked(fp)):
                return RpcError("PERMISSION_DENIED", "module key is not active")
            if method != "module/register" and (
                    not getattr(connection, "registered_node", None)
                    or method not in ("module/heartbeat", "module/capabilities.update",
                                      "events/subscribe", "skill/proposal")):
                return RpcError("PERMISSION_DENIED", "a registered module method is required")
        if method == "module/register":
            return app.register_module(connection, params)
        if method == "module/capabilities.update":
            return app.update_module_capabilities(connection, params)
        if method == "module/heartbeat":
            if not isinstance(params, Mapping):
                return RpcError("INVALID_ARGUMENT", "heartbeat params must be an object")
            load, inflight = params.get("load"), params.get("inflight")
            if type(load) not in (int, float) or not 0 <= load <= 1:
                return RpcError("INVALID_ARGUMENT", "load must be between 0 and 1", {"field": "load"})
            if type(inflight) is not int or inflight < 0:
                return RpcError("INVALID_ARGUMENT", "inflight must be a non-negative integer",
                                {"field": "inflight"})
            node = getattr(connection, "registered_node", None)
            extra = {}
            if "service_health" in params:
                status = params["service_health"]
                if not isinstance(status, str) or status not in {"ok", "degraded", "offline", "unknown"}:
                    return RpcError("INVALID_ARGUMENT", "invalid service health", {"field": "service_health"})
                if (node is None or not getattr(connection, "connection_id", None)
                        or getattr(connection, "auth_mode", None) != "module_key"
                        or getattr(connection, "browser_session", False)):
                    return RpcError("PERMISSION_DENIED", "service health requires a registered module")
                extra["service_health"] = status
            if node is not None and app.registry is not None:
                app.registry.touch(*node, connection_id=connection.connection_id, **extra)
            return {"ok": True, "server_time": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
        # C3 publishes `app.session_handlers` (ui/attach, ui/submit, ...). One
        # lookup here is the whole wire; otherwise ui/* is NOT_FOUND on a real
        # socket and T6 only exists in unit tests.
        session_handlers = getattr(app, "session_handlers", None) or {}
        if method in session_handlers:
            try:
                return await session_handlers[method](connection, params)
            except VadeError as exc:
                # RFC-0016 (found by the e2e ws test): a provider-published
                # handler that raises VadeError must degrade to the C-04 error
                # envelope, exactly the way `SessionRPC.dispatch` converts its
                # own (`session/rpc.py:61-74`, `data` rides along). Letting it
                # propagate closes the socket (`connection.py:170` catches it
                # one frame up) instead of answering the client — a refused
                # mint (cookie session / no identity) would look like a
                # dropped connection and the client would retry forever.
                return RpcError(exc.code, exc.message, dict(exc.data) if exc.data else None)
        return RpcError("NOT_FOUND", f"unknown method {method!r}")

    return handler


def install_components(app: App, strict: bool) -> set[str]:
    """Import every `vade.*` subpackage that exposes `install(app)`."""
    present: set[str] = set()
    package_dir = Path(__file__).parent
    for module_info in sorted(pkgutil.iter_modules([str(package_dir)]), key=lambda m: m.name):
        name = module_info.name
        if name.startswith("_") or name in INFRA:
            continue
        module = importlib.import_module(f"vade.{name}")
        install = getattr(module, "install", None)
        if callable(install):
            install(app)
            present.add(name)

    # Components install in **alphabetical order**, so `admin` (which installs
    # first) cannot see `audit_writer`/`approvals` when its context is built:
    # `audit` and `policy` install after it. Without this second pass
    # `AdminContext.audit`/`.approvals` stayed `None` forever — the audit page
    # was always empty and `/admin/api/approvals/decide` always answered 501
    # (review D2). Only here does anything know every `install()` has run.
    # `bind_ports` is idempotent and never overwrites a port a test injected.
    admin = getattr(app, "admin", None)
    bind_ports = getattr(admin, "bind_ports", None)
    if callable(bind_ports):
        bind_ports(app)

    # Events installs before session. Record the consent boundary only now
    # that the store is present, before any turns can start.
    prepare = getattr(getattr(app, "event_bus", None), "prepare_evolve", None)
    if callable(prepare):
        prepare()

    missing = REQUIRED - present
    if missing and strict:
        raise SystemExit(f"missing core components: {sorted(missing)}")
    if missing:
        log.warning("running WITHOUT %s — dev mode only", extra={"code": None, "msg": str(sorted(missing))})
    return present


def create_app(config: Config | None = None, *, config_path: str | None = None, cli: dict[str, Any] | None = None) -> App:
    cfg = config or load_config(toml_path=config_path, cli=cli)
    return App(cfg)
