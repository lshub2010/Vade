"""Instance table + capability index + conflict/revocation rules (C2 T4).

Invariants:
  * Internal state is immutable (`NodeRecord` is frozen); updates swap records,
    they never mutate a shared dict in place.
  * The capability index is rebuilt and swapped as a whole, so a failed
    `capabilities.update` can never leave a half-applied tool table.
  * `module_id/tool` is globally unique AND the bare tool name is globally
    unique (design §2.3): the later registrant loses, never the earlier one.
    The one exception is the model-discovery tool `chat`: FR-6.3 requires
    several model modules to be registered at once, and each is addressed by
    `module_id/chat`, so that name alone carries no cross-module identity.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping

from .health import HealthState, compute_health
from .manifest import MAX_TOOLS_GLOBAL, Manifest, ManifestError, ToolSpec
from ..errors import VadeError

__all__ = ["Registry", "NodeRecord", "ToolBinding", "Registration", "MAX_TOOLS_GLOBAL"]

_RISK_RANK = {"low": 0, "medium": 1, "high": 2}

#: Tool names exempt from the bare-name uniqueness rule. `chat` is M6's single
#: discovery tool, so every model module declares it by definition (FR-6.3
#: allows several model modules online at once); the router addresses it as
#: `<module_id>/chat`, so it is already namespaced and cannot be ambiguous.
#: Every other bare tool name stays globally unique.
_NAMESPACE_SCOPED_TOOLS = frozenset({"chat"})

#: Tools whose effective risk can never be lowered below `high`, whatever the
#: manifest or [policy.tool_risk] says (design §7.9.1).
_HIGH_FLOOR = {
    "shell",
    "shell_exec",
    "exec",
    "write",
    "write_file",
    "delete",
    "delete_file",
    "forget",
}


def _risk_floor(tool_name: str) -> str:
    tail = tool_name.rsplit(".", 1)[-1].rsplit("_", 1)[-1]
    if (tool_name in _HIGH_FLOOR or tail in {"write", "delete", "forget", "exec", "shell"}
            or "forget" in tool_name.split("_")):
        return "high"
    return "low"


@dataclass(frozen=True, slots=True)
class ToolBinding:
    tool_id: str  # "module_id/tool"
    module_id: str
    instance_id: str
    spec: ToolSpec
    effective_risk: str


@dataclass(frozen=True, slots=True)
class NodeRecord:
    module_id: str
    instance_id: str
    fingerprint: str
    kind: str  # "module" | "device"
    auth_mode: str  # "module_key" | "device_key" | "browser_session"
    role: str
    #: `None` for a node that was never registered (the topology still draws
    #: pending invitations, so every accessor must tolerate the empty case).
    manifest: Manifest | None
    enabled: bool = True
    health: HealthState = HealthState.PENDING
    connection_id: str | None = None
    endpoint: str | None = None
    rtt_ms: float | None = None
    connected_at: float | None = None
    last_frame_at: float | None = None
    circuit_open: bool = False
    timeout_rate: float = 0.0
    rejected_reason: str | None = None
    # Bounded self-report from this exact socket; never a routing/grant input.
    # A fresh registration starts without a report, not with its predecessor's.
    service_health: str | None = None
    # Wall time for human-facing C-08 only. Health and routing must continue
    # to use the monotonic last_frame_at, even after a wall clock correction.
    last_seen_epoch: float | None = None

    @property
    def node_id(self) -> str:
        return f"{self.module_id}#{self.instance_id}"

    @property
    def tool_count(self) -> int:
        return len(self.manifest.tools) if self.manifest is not None else 0


@dataclass(frozen=True, slots=True)
class Registration:
    accepted: bool
    session_id: str
    tool_names: tuple[str, ...]


class Registry:
    """Thread-safe (single lock) registry. Reads return copies of frozen data."""

    def __init__(
        self,
        *,
        max_global_tools: int = MAX_TOOLS_GLOBAL,
        heartbeat_interval_s: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        configured_risk: Callable[[str, str], str] | None = None,
        close_connection: Callable[[str], None] | None = None,
        drain_connection: Callable[[str], None] | None = None,
        paired_fingerprint: Callable[[str, str], str | None] | None = None,
        persist_enabled: Callable[[str, str, str, bool], None] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._records: dict[tuple[str, str], NodeRecord] = {}
        # Administrative placeholders are never peers. In particular they
        # must not reserve concurrency, own a key, emit C-06 or affect tools.
        self._slots: dict[tuple[str, str], tuple[NodeRecord, float]] = {}
        self._slot_listeners: list[Callable[[NodeRecord, bool], None]] = []
        self._index: dict[str, ToolBinding] = {}
        self._cap_epoch: dict[str, int] = {}
        # Local approval generation, never part of module/register or the
        # protocol's capability epoch. Heartbeats must not expire grants.
        self._policy_epoch: dict[str, int] = {}
        self._max_global_tools = max_global_tools
        self._heartbeat_interval = heartbeat_interval_s
        self._clock = clock
        self._wall_clock = wall_clock
        self._configured_risk = configured_risk
        self._close_connection = close_connection
        self._drain_connection = drain_connection
        self._paired_fingerprint = paired_fingerprint
        self._persist_enabled = persist_enabled
        self._revoked: set[str] = set()
        self._concurrency_overrides: dict[str, str] = {}
        self._risk_overrides: dict[tuple[str, str], str] = {}
        #: RFC-0005 §4.4: core-process monotonic counter behind `model/list`'s
        #: `revision`. Bumped by every mutation that can change the model list
        #: (registration, capability update, disconnect/reject, health flip,
        #: enable/disable, revoke). Restarting resets it to 0; clients must
        #: treat "not equal" as "full refresh" and never assume it is monotonic
        #: across processes.
        self._revision = 0
        #: Sync listeners for `module.status` (C3 subscribes). Called with a
        #: C-06 payload; never awaited here because mutation may happen on the
        #: admin thread.
        self._listeners: list[Callable[[Mapping[str, Any]], None]] = []

    # ------------------------------------------------------------------ status events
    def add_listener(self, listener: Callable[[Mapping[str, Any]], None]) -> None:
        """Subscribe to node status changes (`module.status`, C-06)."""
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def revision(self) -> int:
        """Monotonic model-list revision (RFC-0005 §4.4)."""
        with self._lock:
            return self._revision

    def _bump(self) -> None:
        self._revision += 1

    def _policy_changed(self, module_id: str) -> None:
        self._policy_epoch[module_id] = self._policy_epoch.get(module_id, 0) + 1

    def approval_epoch(self, module_id: str) -> int:
        """Invalidate cached grants on capability, risk or lifecycle changes."""
        with self._lock:
            return self._cap_epoch.get(module_id, 0) + self._policy_epoch.get(module_id, 0)

    def _record_status(self, record: NodeRecord) -> dict[str, Any]:
        return {
            "module_id": record.module_id,
            "instance_id": record.instance_id,
            "online": record.health is HealthState.ONLINE and record.connection_id is not None,
            "version": record.manifest.version if record.manifest is not None else None,
        }

    def _publish_status(self, *records: NodeRecord) -> None:
        """Notify listeners AFTER the table is consistent (never inside a swap)."""
        listeners = list(self._listeners)
        if not listeners:
            return
        for record in records:
            payload = self._record_status(record)
            for listener in listeners:
                try:
                    listener(payload)
                except Exception:  # pragma: no cover - a listener must not break registration
                    pass

    # ------------------------------------------------------------------ register
    def register(
        self,
        manifest: Manifest,
        *,
        fingerprint: str,
        connection_id: str,
        kind: str = "module",
        auth_mode: str = "module_key",
        endpoint: str | None = None,
    ) -> Registration:
        with self._lock:
            if fingerprint in self._revoked:
                raise VadeError("PERMISSION_DENIED", "fingerprint revoked", fatal=True)
            if self._paired_fingerprint is not None:
                # The pairing table is the trust anchor: a key paired as
                # `module_id#instance_id` may only register that exact node.
                # Without this check a paired module A could register a
                # manifest claiming to be module B and inherit B's tool and
                # approval surface (review D1).
                paired = self._paired_fingerprint(manifest.module_id, manifest.instance_id)
                if paired is not None and paired != fingerprint:
                    raise VadeError(
                        "PERMISSION_DENIED",
                        f"{manifest.module_id}#{manifest.instance_id} is paired to a different key",
                        fatal=True,
                    )

            key = (manifest.module_id, manifest.instance_id)
            existing = self._records.get(key)
            if existing is not None and existing.fingerprint != fingerprint:
                # A different key claiming an existing instance slot. Admin must
                # revoke first; otherwise one code could displace a trusted node.
                raise VadeError(
                    "PERMISSION_DENIED",
                    f"instance {manifest.module_id}#{manifest.instance_id} belongs to another fingerprint",
                    fatal=True,
                )

            if existing is not None and not existing.enabled:
                # A reconnect (including the SDK's automatic reconnect) is
                # not an operator's decision to reverse a disabled node.
                raise VadeError("PERMISSION_DENIED", "module disabled by operator")
            first_manifest = existing is None or existing.manifest is None
            self._check_concurrency(manifest)
            new_index = self._build_index(manifest, exclude_instance=manifest.instance_id if existing else None)

            now = self._clock()
            record = NodeRecord(
                module_id=manifest.module_id,
                instance_id=manifest.instance_id,
                fingerprint=fingerprint,
                kind=kind,
                auth_mode=auth_mode,
                role=manifest.role,
                manifest=manifest,
                enabled=True,
                health=HealthState.ONLINE,
                connection_id=connection_id,
                endpoint=endpoint,
                connected_at=now,
                last_frame_at=now,
                last_seen_epoch=self._wall_clock(),
            )
            self._records[key] = record
            self._index = new_index
            self._cap_epoch[manifest.module_id] = self._cap_epoch.get(manifest.module_id, 0) + (
                1 if first_manifest else 0
            )
            if not first_manifest and existing.manifest != manifest:
                self._policy_changed(manifest.module_id)
            self._bump()
            registration = Registration(accepted=True, session_id=f"{manifest.module_id}#{manifest.instance_id}", tool_names=manifest.tool_names)
        self._publish_status(record)
        return registration

    def _check_concurrency(self, manifest: Manifest) -> None:
        siblings = [r for r in self._registered(manifest.module_id)
                    if r.instance_id != manifest.instance_id]
        if not siblings:
            return
        if (self._concurrency_overrides.get(manifest.module_id) == "exclusive"
                or manifest.concurrency == "exclusive"
                or any(row.manifest.concurrency != manifest.concurrency for row in siblings)):
            raise VadeError("TOOL_CONFLICT", "instance conflicts with the module's admission mode")
        maximum = min(manifest.limits.max_concurrency,
                      *(r.manifest.limits.max_concurrency for r in siblings))
        if len(siblings) >= maximum:
            raise VadeError("TOOL_CONFLICT", f"module instance limit reached: max_concurrency={maximum}")

    def _build_index(self, manifest: Manifest, *, exclude_instance: str | None) -> dict[str, ToolBinding]:
        """Build the next capability index keyed by `module_id/tool@instance_id`.

        Pooled instances each get their own entry (three instances -> three
        bindings for the same tool), so the router can pick the least-inflight
        one. A tool name held by a DIFFERENT module is a conflict, except for
        `_NAMESPACE_SCOPED_TOOLS` (`chat`), where several model modules must
        coexist (FR-6.3) and routing is always `<module_id>/chat`. Disabled
        instances contribute nothing: `set_enabled(False)` must stop routing
        without touching the other instances of the same module.
        """
        index: dict[str, ToolBinding] = {}
        for (module_id, instance_id), record in self._records.items():
            if module_id == manifest.module_id and instance_id == exclude_instance:
                continue
            if not record.enabled or record.manifest is None or record.health is HealthState.REJECTED:
                continue
            for spec in record.manifest.tools:
                index[f"{module_id}/{spec.name}@{instance_id}"] = ToolBinding(
                    tool_id=f"{module_id}/{spec.name}",
                    module_id=record.module_id,
                    instance_id=record.instance_id,
                    spec=spec,
                    effective_risk=self._effective_risk(record.module_id, spec),
                )

        # A model module is defined by declaring `chat`, and M6 says that is its
        # ONLY tool. Without this check any installed module (memory, fs, a
        # bridge) could append `chat`, win the priority sort and silently become
        # the LLM provider — reading every prompt and forging replies.
        if any(spec.name == "chat" for spec in manifest.tools) and len(manifest.tools) != 1:
            raise VadeError(
                "MANIFEST_INVALID",
                "/capabilities/tools: a model module must declare 'chat' as its only tool",
            )

        for pos, spec in enumerate(manifest.tools):
            if spec.name not in _NAMESPACE_SCOPED_TOOLS:
                foreign = {b.module_id for b in index.values() if b.spec.name == spec.name} - {manifest.module_id}
                if foreign:
                    raise VadeError(
                        "TOOL_CONFLICT",
                        f"/capabilities/tools/{pos}/name: tool {spec.name!r} already held by {sorted(foreign)[0]}",
                    )
            index[f"{manifest.module_id}/{spec.name}@{manifest.instance_id}"] = ToolBinding(
                tool_id=f"{manifest.module_id}/{spec.name}",
                module_id=manifest.module_id,
                instance_id=manifest.instance_id,
                spec=spec,
                effective_risk=self._effective_risk(manifest.module_id, spec),
            )

        distinct_ids = {binding.tool_id for binding in index.values()}
        if len(distinct_ids) > self._max_global_tools:
            raise VadeError(
                "TOOL_CONFLICT",
                f"global tool budget exhausted: {len(distinct_ids)} distinct tools > {self._max_global_tools}",
            )
        return index

    def _rebuild_index(self) -> dict[str, ToolBinding]:
        """Index the current table as-is (skips disabled / manifest-less nodes)."""
        index: dict[str, ToolBinding] = {}
        for (module_id, instance_id), record in self._records.items():
            if not record.enabled or record.manifest is None or record.health is HealthState.REJECTED:
                continue
            for spec in record.manifest.tools:
                index[f"{module_id}/{spec.name}@{instance_id}"] = ToolBinding(
                    tool_id=f"{module_id}/{spec.name}",
                    module_id=module_id,
                    instance_id=instance_id,
                    spec=spec,
                    effective_risk=self._effective_risk(module_id, spec),
                )
        return index

    def _effective_risk(self, module_id: str, spec: ToolSpec) -> str:
        override = self._risk_overrides.get((module_id, spec.name))
        floor = _risk_floor(spec.name)
        rank = max(_RISK_RANK[spec.risk], _RISK_RANK[floor])
        if self._configured_risk is not None:
            configured = self._configured_risk(f"{module_id}/{spec.name}", spec.risk)
            rank = max(rank, _RISK_RANK.get(configured, _RISK_RANK["high"]))
        if override is not None:
            rank = max(rank, _RISK_RANK[override])
        return ("low", "medium", "high")[rank]

    # ------------------------------------------------------------------ update
    def update_capabilities(self, manifest: Manifest, *, fingerprint: str) -> int:
        with self._lock:
            key = (manifest.module_id, manifest.instance_id)
            record = self._records.get(key)
            if record is None or record.manifest is None:
                raise VadeError("NOT_FOUND", f"{manifest.module_id}#{manifest.instance_id} is not registered")
            if record.health is HealthState.REJECTED or fingerprint in self._revoked:
                raise VadeError("PERMISSION_DENIED", "capabilities.update requires a current registration", fatal=True)
            if record.fingerprint != fingerprint:
                raise VadeError("PERMISSION_DENIED", "capabilities.update from a different fingerprint", fatal=True)
            if not record.enabled:
                raise VadeError("MODULE_DRAINING", "module is disabled; capabilities.update rejected")

            old = record.manifest
            if old.concurrency != manifest.concurrency:
                raise VadeError("TOOL_CONFLICT", "admission mode requires a new registration")
            self._check_concurrency(manifest)
            for pos, spec in enumerate(manifest.tools):
                previous = old.tool(spec.name)
                if previous is None or spec.risk == previous.risk:
                    continue
                # A normal catalog refresh repeats the module's own declaration;
                # _build_index reapplies all operator and hard floors. An actual
                # declaration change still must meet the prior effective level.
                binding = self._index.get(f"{manifest.module_id}/{spec.name}@{manifest.instance_id}")
                current = binding.effective_risk if binding else self._effective_risk(manifest.module_id, previous)
                if _RISK_RANK[spec.risk] < _RISK_RANK[current]:
                    raise VadeError(
                        "RISK_DOWNGRADE_FORBIDDEN",
                        f"/capabilities/tools/{pos}/risk: {spec.name} cannot drop from {current} to {spec.risk}",
                    )

            new_index = self._build_index(manifest, exclude_instance=manifest.instance_id)
            updated = replace(record, manifest=manifest)
            self._records[key] = updated
            self._index = new_index
            self._cap_epoch[manifest.module_id] = self._cap_epoch.get(manifest.module_id, 0) + 1
            self._bump()
            epoch = self._cap_epoch[manifest.module_id]
        # A new manifest version is a status change the admin surface must see.
        self._publish_status(updated)
        return epoch

    # ------------------------------------------------------------------ queries
    def cap_epoch(self, module_id: str) -> int:
        with self._lock:
            return self._cap_epoch.get(module_id, 0)

    def get(self, module_id: str, instance_id: str) -> NodeRecord | None:
        with self._lock:
            return self._records.get((module_id, instance_id))

    def by_module(self, module_id: str) -> tuple[NodeRecord, ...]:
        with self._lock:
            return tuple(r for r in self._records.values() if r.module_id == module_id)

    def tools(self) -> Mapping[str, ToolBinding]:
        """All live bindings, keyed `module_id/tool@instance_id`."""
        with self._lock:
            return dict(self._index)

    def resolve_tool(self, name: str) -> ToolBinding | None:
        """First enabled binding for a bare tool name (C3 picks by inflight)."""
        with self._lock:
            for key, binding in self._index.items():
                if binding.spec.name == name:
                    record = self._records.get((binding.module_id, binding.instance_id))
                    if record is not None and record.enabled:
                        return binding
            return None

    def bindings_for(self, name: str) -> tuple[ToolBinding, ...]:
        with self._lock:
            return tuple(b for b in self._index.values() if b.spec.name == name)

    def registered_risk(self, tool_id: str) -> str | None:
        """Resolve an exact tool ID; a pooled tool cannot use a lower sibling."""
        with self._lock:
            return max((binding.effective_risk for binding in self._index.values()
                        if binding.tool_id == tool_id), key=_RISK_RANK.__getitem__, default=None)

    def tool_count(self) -> int:
        with self._lock:
            return len({b.tool_id for b in self._index.values()})

    def snapshot(self) -> tuple[NodeRecord, ...]:
        with self._lock:
            return tuple(sorted(self._records.values(), key=lambda r: (r.module_id, r.instance_id)))

    def add_slot_listener(self, listener: Callable[[NodeRecord, bool], None]) -> None:
        """Subscribe to C-08 topology changes, not C-06 module status."""
        with self._lock:
            if listener not in self._slot_listeners:
                self._slot_listeners.append(listener)

    def invitation_slot(self, module_id: str, instance_id: str, remaining: float | None) -> None:
        """Receive authoritative add/retire notices from the local pairing store."""
        key = module_id, instance_id
        with self._lock:
            active = remaining is not None and remaining > 0
            if active:
                record = NodeRecord(module_id, instance_id, "", "module", "module_key", "tool", None)
                self._slots[key] = (record, self._clock() + remaining)
            else:
                old = self._slots.pop(key, None)
                if old is None:
                    return
                record = old[0]
            if key in self._records:
                return  # an existing real node always wins, including after pairing
            self._publish_slot(record, active)

    def _publish_slot(self, record: NodeRecord, visible: bool) -> None:
        for listener in tuple(self._slot_listeners):
            try:
                listener(record, visible)
            except Exception:  # an administrator's view is not a registration gate
                continue

    def administrative_snapshot(self) -> tuple[NodeRecord, ...]:
        """Private view for authenticated administration only; no invitation secrets."""
        with self._lock:
            now = self._clock()
            records = {key: slot for key, (slot, deadline) in self._slots.items() if now < deadline}
            records.update(self._records)
            return tuple(records[key] for key in sorted(records))

    # ------------------------------------------------------------------ health
    def touch(self, module_id: str, instance_id: str, *, rtt_ms: float | None = None,
              connection_id: str | None = None, service_health: str | None = None) -> None:
        restored = False
        updated: NodeRecord | None = None
        with self._lock:
            key = (module_id, instance_id)
            record = self._records.get(key)
            # The old socket of a reconnect can still be delivering a
            # heartbeat. Check and mutate under one lock, never revive a
            # disabled/revoked node or credit a replacement socket.
            if record is None or not record.enabled or record.health is HealthState.REJECTED:
                return
            if connection_id is not None and record.connection_id != connection_id:
                return
            if service_health is not None and (
                not connection_id or record.kind != "module" or record.auth_mode != "module_key"
                or not isinstance(service_health, str)
                or service_health not in {"ok", "degraded", "offline", "unknown"}
            ):
                return
            restored = record.health is not HealthState.ONLINE
            changed = service_health != record.service_health
            if restored:
                self._bump()  # availability flips back on: the list changed
            updated = replace(record, last_frame_at=self._clock(),
                              last_seen_epoch=self._wall_clock(),
                              rtt_ms=rtt_ms or record.rtt_ms, health=HealthState.ONLINE,
                              service_health=service_health)
            self._records[key] = updated
        if (restored or changed) and updated is not None:
            # design §7.3: a heartbeat that brings a node back is a state
            # change and must reach the topology, not only the model catalog.
            self._publish_status(updated)

    def mark_disconnected(self, module_id: str, instance_id: str, *,
                          connection_id: str | None = None) -> None:
        with self._lock:
            key = (module_id, instance_id)
            record = self._records.get(key)
            if record is None or record.health is HealthState.REJECTED:
                return
            if connection_id is not None and record.connection_id != connection_id:
                return  # stale close after reconnect, disable or revoke
            # Record is retained so the topology can still draw a grey dotted line.
            gone = replace(record, connection_id=None, health=HealthState.OFFLINE)
            self._records[key] = gone
            self._bump()
        self._publish_status(gone)

    def mark_rejected(self, module_id: str, instance_id: str, reason: str, *, fingerprint: str = "") -> NodeRecord:
        with self._lock:
            key = (module_id, instance_id)
            existing = self._records.get(key)
            manifest = existing.manifest if existing else None
            record = NodeRecord(
                module_id=module_id,
                instance_id=instance_id,
                fingerprint=fingerprint or (existing.fingerprint if existing else ""),
                kind=existing.kind if existing else "module",
                auth_mode=existing.auth_mode if existing else "module_key",
                role=existing.role if existing else "tool",
                manifest=manifest,
                enabled=existing.enabled if existing else True,
                health=HealthState.REJECTED,
                rejected_reason=reason,
            )
            self._records[key] = record
            self._index = self._rebuild_index()
            self._policy_changed(module_id)
            self._bump()
        self._publish_status(record)
        return record

    def refresh_health(self) -> None:
        now = self._clock()
        changed: list[NodeRecord] = []
        with self._lock:
            for key, record in list(self._records.items()):
                if record.health is HealthState.REJECTED:
                    continue  # transport liveness cannot restore a governance decision
                if record.connection_id is None:
                    state = HealthState.OFFLINE
                else:
                    state = compute_health(
                        connected=True,
                        last_frame_age_s=None if record.last_frame_at is None else now - record.last_frame_at,
                        heartbeat_interval_s=self._heartbeat_interval,
                        circuit_open=record.circuit_open,
                        timeout_rate=record.timeout_rate,
                    )
                if state != record.health:
                    record = replace(record, health=state)
                    self._records[key] = record
                    changed.append(record)
            if changed:
                self._bump()
        if changed:
            self._publish_status(*changed)

    def set_circuit(self, module_id: str, instance_id: str, open_: bool, timeout_rate: float = 0.0) -> None:
        with self._lock:
            key = (module_id, instance_id)
            record = self._records.get(key)
            if record is None:
                return
            self._records[key] = replace(record, circuit_open=open_, timeout_rate=timeout_rate)

    # ------------------------------------------------------------------ governance
    def _registered(self, module_id: str) -> list[NodeRecord]:
        return [row for row in self._records.values() if row.module_id == module_id
                and row.manifest is not None and row.health is not HealthState.REJECTED]

    def _mode_choices(self, node: NodeRecord) -> tuple[str, ...]:
        if node.manifest is None:
            return ()
        declared = node.manifest.concurrency
        if declared == "exclusive" or len(self._registered(node.module_id)) > 1:
            return (declared,)
        # An operator may restrict admission to a single instance but may
        # never turn a broadcast-only peer into a tool or widen a declaration.
        return (declared, "exclusive")

    def _tool_floor(self, module_id: str, tool: str) -> str:
        # A module-scoped override must never lower even one sibling's risk.
        levels = [self._effective_risk(module_id, spec) for row in self._registered(module_id)
                  if (spec := row.manifest.tool(tool)) is not None]
        if not levels:
            raise VadeError("NOT_FOUND", "tool is no longer registered")
        return max(levels, key=_RISK_RANK.__getitem__)

    def governance_snapshot(self, module_id: str, instance_id: str):
        """One immutable basis for C-08 preflight. Never a grant or a model list."""
        with self._lock:
            record = self._records.get((module_id, instance_id))
            if record is None:
                raise VadeError("NOT_FOUND", "node is not registered")
            if (record.kind != "module" or record.auth_mode != "module_key" or record.role == "ui"
                    or record.health is HealthState.REJECTED or not record.fingerprint
                    or record.fingerprint in self._revoked):
                raise VadeError("PERMISSION_DENIED", "node is not eligible for module governance")
            manifest = record.manifest
            declared = manifest.concurrency if manifest else None
            admission = {
                "declared": declared,
                "effective": self._concurrency_overrides.get(module_id, declared) if declared else None,
                "options": list(self._mode_choices(record)),
            }
            risks = sorted((
                {"name": spec.name, "declared": spec.risk, "effective": self._tool_floor(module_id, spec.name)}
                for spec in (manifest.tools if manifest else ())
            ), key=lambda row: row["name"])
            peers = tuple(row for row in self._records.values()
                          if row.fingerprint == record.fingerprint or row.module_id == module_id)
            return record, peers, admission, risks, self.approval_epoch(module_id)

    def set_enabled(self, module_id: str, instance_id: str, enabled: bool) -> None:
        self.patch_governance(module_id, instance_id, {"enabled": enabled})

    def patch_governance(self, module_id: str, instance_id: str, changes: Mapping[str, Any],
                         *, guard: Callable[[], None] | None = None) -> None:
        """Validate the whole L2 request before publishing any of it.

        Disk writes are restricted to the operator switch. Risk increases and
        admission caps last for this process, as before. No live mode switch
        can change the meaning of an existing transport or its in-flight RPCs.
        """
        with self._lock:
            if guard is not None:
                guard()
            key = (module_id, instance_id)
            record = self._records.get(key)
            if record is None:
                raise VadeError("NOT_FOUND", "node is not registered")
            if record.health is HealthState.REJECTED or record.fingerprint in self._revoked:
                raise VadeError("PERMISSION_DENIED", "cannot change a rejected or revoked instance")
            enabled = changes.get("enabled", record.enabled)
            if type(enabled) is not bool:
                raise VadeError("INVALID_ARGUMENT", "enabled must be a boolean")
            mode = changes.get("concurrency")
            if "concurrency" in changes:
                if mode not in ("exclusive", "pooled", "mirrored"):
                    raise VadeError("INVALID_ARGUMENT", "invalid concurrency mode")
                if mode not in self._mode_choices(record):
                    raise VadeError("TOOL_CONFLICT", "mode conflicts with declared or registered peers")
            risks = changes.get("risk", {})
            if not isinstance(risks, dict):
                raise VadeError("INVALID_ARGUMENT", "risk must be a map")
            higher = {}
            for tool, risk in risks.items():
                if not isinstance(tool, str) or not isinstance(risk, str) or risk not in _RISK_RANK:
                    raise VadeError("INVALID_ARGUMENT", "risk must be low, medium or high")
                if record.manifest is None or record.manifest.tool(tool) is None:
                    raise VadeError("NOT_FOUND", "tool is not registered on this node")
                level = self._tool_floor(module_id, tool)
                if _RISK_RANK[risk] < _RISK_RANK[level]:
                    raise VadeError("RISK_DOWNGRADE_FORBIDDEN", "a module risk override can only raise risk")
                if self._risk_overrides.get((module_id, tool)) != risk:
                    higher[(module_id, tool)] = risk

            toggle = enabled != record.enabled
            capped = self._concurrency_overrides.get(module_id)
            requested = ("exclusive" if mode == "exclusive" and record.manifest is not None
                         and record.manifest.concurrency != "exclusive" else None)
            mode_change = mode is not None and requested != capped
            if not toggle and not higher and not mode_change:
                return
            if toggle and enabled and record.manifest is not None:
                # Check conflicts and the global budget before persistence.
                self._build_index(record.manifest, exclude_instance=instance_id)
            if (toggle and self._persist_enabled is not None and record.kind == "module"
                    and record.auth_mode == "module_key" and self._paired_fingerprint is not None
                    and self._paired_fingerprint(module_id, instance_id) is not None):
                self._persist_enabled(module_id, instance_id, record.fingerprint, enabled)

            if mode_change:
                if requested is None:
                    self._concurrency_overrides.pop(module_id, None)
                else:
                    self._concurrency_overrides[module_id] = requested
            self._risk_overrides.update(higher)
            updated = replace(record, enabled=enabled)
            if not enabled:
                updated = replace(updated, health=HealthState.OFFLINE, connection_id=None)
            self._records[key] = updated
            self._index = self._rebuild_index()
            self._policy_changed(module_id)
            self._bump()
        self._publish_status(updated)
        if toggle and not enabled and record.connection_id:
            stop = self._drain_connection if record.kind == "module" else None
            stop = stop or self._close_connection
            if stop:
                stop(record.connection_id)

    def disconnect(self, module_id: str, instance_id: str, *, guard: Callable[[], None] | None = None) -> None:
        with self._lock:
            if guard is not None:
                guard()
            record = self.get(module_id, instance_id)
        if record and record.connection_id:
            self.mark_disconnected(module_id, instance_id, connection_id=record.connection_id)
            if self._close_connection:
                self._close_connection(record.connection_id)

    def revoke_fingerprint(self, fingerprint: str, *, guard: Callable[[], None] | None = None) -> tuple[str, ...]:
        """Revoke a key: closes live connections NOW, not just future handshakes."""
        changed: list[NodeRecord] = []
        with self._lock:
            if guard is not None:
                guard()
            self._revoked.add(fingerprint)
            closed: list[str] = []
            for key, record in list(self._records.items()):
                if record.fingerprint == fingerprint:
                    if record.connection_id:
                        closed.append(record.connection_id)
                    revoked = replace(
                        record, connection_id=None, health=HealthState.REJECTED, rejected_reason="fingerprint revoked"
                    )
                    self._records[key] = revoked
                    self._policy_changed(record.module_id)
                    changed.append(revoked)
            if changed:
                self._index = self._rebuild_index()
                self._bump()
        if changed:
            self._publish_status(*changed)
        for connection_id in closed:
            if self._close_connection:
                self._close_connection(connection_id)
        return tuple(closed)

    def enroll_if_allowed(self, module_id: str, instance_id: str, fingerprint: str,
                          install: Callable[[], Any]) -> None:
        """Do not race admin disable/revocation when installing a new key."""
        with self._lock:
            current = self._records.get((module_id, instance_id))
            if fingerprint in self._revoked or (
                    current is not None and (not current.enabled or current.fingerprint != fingerprint)):
                raise VadeError("PERMISSION_DENIED", "node cannot be enrolled")
            install()
            self.restore_enrolled_module(module_id, instance_id, fingerprint)

    def restore_enrolled_module(self, module_id: str, instance_id: str, fingerprint: str,
                                *, enabled: bool = True) -> None:
        """Show a durably paired module without implying registration or capabilities.

        Only called for module-only or previously disabled module entries.
        Runtime records always win over a display row.
        """
        key = module_id, instance_id
        with self._lock:
            if key in self._records or fingerprint in self._revoked:
                return
            # Old module-only invitations don't designate an instance.
            # Retire that alias before exposing the authenticated identity.
            if instance_id != "pending":
                self.invitation_slot(module_id, "pending", None)
            record = NodeRecord(module_id, instance_id, fingerprint, "module", "module_key", "tool",
                                None, enabled=enabled, health=HealthState.OFFLINE)
            self._records[key] = record
            self._publish_slot(record, True)

    def is_revoked(self, fingerprint: str) -> bool:
        with self._lock:
            return fingerprint in self._revoked

    def set_risk_override(self, module_id: str, tool: str, risk: str) -> None:
        node = next((r for r in self.by_module(module_id) if r.manifest is not None
                     and r.health is not HealthState.REJECTED and r.manifest.tool(tool) is not None), None)
        if node is None:
            raise VadeError("NOT_FOUND", "tool is not registered")
        self.patch_governance(module_id, node.instance_id, {"risk": {tool: risk}})


def install(app: Any) -> None:
    """Component entry point (contract: package root exposes install(app))."""
    if getattr(app, "registry", None) is None:
        app.registry = Registry(heartbeat_interval_s=getattr(app, "heartbeat_interval_s", 10.0))
