"""Optional, restrictive C-18 snapshot to an explicitly pinned Memory subscriber."""
from __future__ import annotations

import asyncio
import hashlib
import os
from typing import Any

from .config_push import filter_values, revision_for

MODULE_ID = "com.example.memory"
LIMITS = {"flush_min_turns": (2, 20), "session_char_limit": (600, 20_000)}


def managed_manifest(manifest: Any) -> bool:
    # Never reserve somebody else's module-specific keys.
    declared = getattr(manifest, "config_schema", None) or {}
    return (manifest.module_id == MODULE_ID and manifest.role == "evolve"
            and all(declared.get(key, {}) == {"type": "integer", "minimum": low, "maximum": high}
                    for key, (low, high) in LIMITS.items()))


async def send_session_policy(app: Any, conn: Any, permit: Any) -> None:
    """Only an existing grant may receive limits. These never grant any access."""
    peer = os.getenv("VADE_MEMORY_POLICY_PEER", "")
    if not peer or not callable(permit):
        return
    bus = app.event_bus
    who = bus.identify(conn)
    key = (who.module_id, who.instance_id)
    pub = getattr(getattr(conn, "crypto", None), "remote_static", None)
    if (who.module_id != MODULE_ID or who.role != "evolve"
            or getattr(conn, "registered_node", None) != key
            or getattr(conn, "auth_mode", None) != "module_key"
            or not isinstance(pub, bytes) or len(pub) != 32):
        return
    sha = hashlib.sha256(pub).hexdigest()
    if (peer != f"{who.module_id}#{who.instance_id}@{sha}" or who.fingerprint != sha[:16]
            or app._paired_fingerprint(*key) != who.fingerprint
            or app._connections().get(who.connection_id) is not conn):
        return
    record = next((r for r in app.registry.snapshot() if r.connection_id == who.connection_id), None)
    if (record is None or not record.enabled or record.role != "evolve"
            or record.fingerprint != who.fingerprint or record.manifest is None
            or (record.module_id, record.instance_id) != key
            or not managed_manifest(record.manifest) or not app._evolve_consumer(conn, record.manifest)):
        return

    # permit captures the delivery queue's grant epoch; require both topics.
    sub = bus.table.get(who.connection_id)
    if not sub or not all(permit(conn, t) for t in ("session.turn", "session.closed")):
        return
    snapshot = {}
    for name, (low, high) in LIMITS.items():
        value = app.config.get(f"evolve.{name}")
        if type(value) is not int or not low <= value <= high:
            app._audit_config(record.manifest, name, "outside_policy_range")
            return
        snapshot[name] = value
    values, rejected = filter_values(record.manifest.config_schema, snapshot)
    if rejected or values != snapshot:
        return
    if (bus.table.get(who.connection_id) is not sub
            or not all(permit(conn, t) for t in ("session.turn", "session.closed"))):
        return
    # A resend before the next event remains idempotent. RFC-0018 has no ACK;
    # never mark remote application as confirmed on a successful socket send.
    previous, cached = app._config_pushes.get(key, (None, None))
    revision = revision_for(previous, changed=values != cached)
    app._config_pushes[key] = (revision, dict(values))
    async with asyncio.timeout(0.5):
        await conn.notify("module/config", {"revision": revision, "values": values})
