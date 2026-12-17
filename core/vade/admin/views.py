"""The single exit for node data (`to_public_view`). Nothing else may serialise a node.

Whitelist only (31-C5a §T4). `manifest` bodies, public keys, PSKs, pair codes and
raw headers never pass through here. `endpoint` is reduced to
`scheme://host:port`: a URL with `?token=...` in it must not become an admin
response.
"""

from __future__ import annotations

import math
import threading
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

__all__ = ["sanitize_endpoint", "to_public_view", "public_layout", "capability_kinds", "NODE_FIELDS", "CAPABILITY_KINDS"]

NODE_FIELDS = (
    "id", "kind", "module_id", "instance_id", "label", "capabilities", "state",
    "endpoint", "protocol", "version", "auth_mode", "rtt_ms", "last_seen",
    "x", "y", "revoked", "tool_count", "tool_names",
)

#: Canonical capability kinds (design §7.2/§7.7, 32-C5b T2). This is the set the
#: canvas reads to pick a shape; tool names are NOT capabilities and live in
#: `tool_names` only. Order is stable so a diff is meaningful.
CAPABILITY_KINDS = ("tools", "prompts", "events", "model", "memory", "bridge")


def capability_kinds(record: Any) -> list[str]:
    """Capability *kinds* for a node, never tool names (design §7.2).

    `manifest.capabilities` declares four sections (tools/prompts/events/models);
    `models` is published as the singular `model` because that is the node-type
    vocabulary in §7.7 / 32-C5b T2. `memory` and `bridge` have no manifest flag,
    so they follow the module-id convention the canvas already used: core owns
    that derivation now, so a client does not have to string-match `module_id`
    twice and get a different answer.
    """
    manifest = getattr(record, "manifest", None)
    kinds: set[str] = set()
    if manifest is not None:
        if getattr(manifest, "tools", ()):
            kinds.add("tools")
        if getattr(manifest, "prompts", ()):
            kinds.add("prompts")
        if getattr(manifest, "events", ()):
            kinds.add("events")
        if getattr(manifest, "models", ()):
            kinds.add("model")
    module_id = str(getattr(record, "module_id", "") or "").lower()
    if "memory" in module_id:
        kinds.add("memory")
    if "mcp" in module_id or "bridge" in module_id:
        kinds.add("bridge")
    return [kind for kind in CAPABILITY_KINDS if kind in kinds]


def _placement(row: Mapping[str, Any]) -> dict[str, Any]:
    """Only C-08 scalars may cross from stored layout data into a public view."""
    fields: dict[str, Any] = {}
    for key in ("x", "y"):
        value = row.get(key)
        if type(value) is int or (type(value) is float and math.isfinite(value)):
            fields[key] = value
    for key in ("label", "group_id"):
        if key in row:
            fields[key] = row[key] if isinstance(row[key], str) else None
    return fields


def public_layout(layout: Mapping[str, Any]) -> dict[str, Any]:
    """C-08 Layout: mirror useLayout.ts, without modifying the stored revision or annotations."""
    nodes = []
    for row in layout.get("nodes", []):
        if not isinstance(row, Mapping):
            continue
        node_id = row.get("id")
        fields = _placement(row)
        if isinstance(node_id, str) and node_id and "x" in fields and "y" in fields:
            nodes.append({"id": node_id, **fields})
    rev = layout.get("rev")
    return {"rev": rev if type(rev) is int else 0, "nodes": nodes}


def sanitize_endpoint(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parts = urlsplit(str(value))
        host, number = parts.hostname, parts.port
    except ValueError:
        return None
    if not parts.scheme or not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    port = f":{number}" if number else ""
    return f"{parts.scheme}://{host}{port}"


class ModulePeers:
    """Process-local, admin-only display cache for the last registered link.

    No socket metadata in NodeRecord, module.status, RPC replies or audit.
    Only the public tuple, scoped to an exact identity and registration,
    survives a disconnect. Stale snapshots never update a newer registration.
    """

    def __init__(self) -> None:
        self._last: dict[tuple[str, str], tuple[str, float, str, str]] = {}
        self._lock = threading.Lock()

    def endpoint(self, app: Any, record: Any) -> str | None:
        if (getattr(app, "registry", None) is None
                or not callable(getattr(app, "_connections", None))
                or not callable(getattr(app, "_paired_fingerprint", None))):
            return None
        key = (record.module_id, record.instance_id)
        with self._lock:
            if app.registry.get(*key) is not record:
                return None
            if (record.kind != "module" or record.role == "ui" or record.auth_mode != "module_key"
                    or record.connected_at is None or not record.fingerprint
                    or record.health.value == "rejected" or app.registry.is_revoked(record.fingerprint)
                    or app._paired_fingerprint(*key) != record.fingerprint):
                self._last.pop(key, None)
                return None
            identity = (record.fingerprint, record.connected_at)
            last = self._last.get(key)
            if not record.connection_id:
                if last and last[:2] == identity and record.health.value == "offline":
                    return last[3]
                return None
            # The registry publishes synchronously during register(), before
            # registered_node is assigned. Its record and the already verified
            # socket identity must agree; the manifest is not the address source.
            link = app._connections().get(record.connection_id)
            stamp = (*identity, record.connection_id)
            if link is None and last and last[:3] == stamp:
                # _forget removes the socket just before marking it offline.
                # A concurrent read must not discard its last known peer.
                return None
            peer = getattr(link, "_admin_peer", None)
            if (getattr(link, "connection_id", None) != record.connection_id
                    or getattr(link, "browser_session", False)
                    or getattr(link, "auth_mode", None) != "module_key"
                    or getattr(link, "device_id", None) != record.node_id
                    or getattr(getattr(link, "crypto", None), "remote_fingerprint", None) != record.fingerprint
                    or not isinstance(peer, str) or not peer.startswith(("ws://", "wss://"))
                    or peer != sanitize_endpoint(peer)):
                self._last.pop(key, None)
                return None
            self._last[key] = (*stamp, peer)
            return peer


def to_public_view(
    record: Any,
    *,
    tool_names: Iterable[str] = (),
    layout: Mapping[str, Any] | None = None,
    revoked: bool = False,
) -> dict[str, Any]:
    names = list(tool_names)
    health = getattr(record, "health", None)
    state = getattr(health, "value", health) or "unknown"
    # C-08 keeps its existing five-state projection. A service can only
    # downgrade its own live node, never hide a failed or rejected transport.
    service = getattr(record, "service_health", None)
    if state in ("online", "degraded") and service == "offline":
        state = "offline"
    elif state == "online" and service in ("degraded", "unknown"):
        state = "degraded"
    node_id = getattr(record, "node_id", None) or f"{record.module_id}#{record.instance_id}"
    position = _placement(layout or {})
    return {
        "id": node_id,
        "kind": getattr(record, "kind", "module"),
        "module_id": getattr(record, "module_id", None),
        "instance_id": getattr(record, "instance_id", None),
        "label": position.get("label") or getattr(record, "module_id", None),
        "capabilities": [] if state == "pending" else capability_kinds(record),
        "state": state,
        "endpoint": sanitize_endpoint(getattr(record, "endpoint", None)),
        "protocol": "vade/v1",
        "version": getattr(getattr(record, "manifest", None), "version", None),
        "auth_mode": getattr(record, "auth_mode", None),
        "rtt_ms": getattr(record, "rtt_ms", None),
        "last_seen": getattr(record, "last_seen_epoch", None),
        "x": position.get("x"),
        "y": position.get("y"),
        "revoked": bool(revoked or state == "rejected"),
        "tool_count": len(names),
        "tool_names": names,
    }
