"""Optional C-18 read limits for one paired consumer, without transcript access.

Nothing here runs recall or interprets memory content. The module enforces its
own ceilings; a config send is not an acknowledgement of remote application.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
from typing import Any

from .config_push import filter_values, revision_for
from .session_policy import MODULE_ID

# The general RFC-0018 filter reserves names containing "token" for secrets.
# This numeric field counts recall output units; do not change that filter.
FIELDS = {
    "recall_k_max": ("memory.recall_k_max", 1, 20),
    "recall_unit_limit": ("memory.recall_token_limit", 200, 2000),
}


def reserved_fields(manifest: Any) -> frozenset[str]:
    if manifest.module_id == MODULE_ID and manifest.role == "evolve":
        return frozenset(FIELDS)
    return frozenset()


def eligible(app: Any, conn: Any, manifest: Any) -> bool:
    peer = os.getenv("VADE_MEMORY_RECALL_PEER", "")
    if not peer or not reserved_fields(manifest):
        return False
    declared = manifest.config_schema or {}
    for name, (_, lo, hi) in FIELDS.items():
        spec = declared.get(name)
        if (spec != {"type": "integer", "minimum": lo, "maximum": hi}
                or type(spec["minimum"]) is not int or type(spec["maximum"]) is not int):
            return False
    key = (manifest.module_id, manifest.instance_id)
    cid = getattr(conn, "connection_id", None)
    crypto = getattr(conn, "crypto", None)
    public = getattr(crypto, "remote_static", None)
    if (not cid or getattr(conn, "registered_node", None) != key
            or getattr(conn, "auth_mode", None) != "module_key"
            or getattr(conn, "browser_session", False) or getattr(conn, "_closed", False)
            or getattr(conn, "_drain_requested", False)
            or not isinstance(public, bytes) or len(public) != 32
            or app._connections().get(cid) is not conn):
        return False
    digest = hashlib.sha256(public).hexdigest()
    fp = digest[:16]
    record = app.registry.get(*key)
    return bool(peer == f"{key[0]}#{key[1]}@{digest}" and record is not None
                and record.enabled and record.role == manifest.role and record.manifest is manifest
                and record.connection_id == cid and (record.module_id, record.instance_id) == key
                and fp == record.fingerprint == getattr(crypto, "remote_fingerprint", None)
                and not app.registry.is_revoked(fp) and app._paired_fingerprint(*key) == fp
                and app.whitelist.public_key_for(fp) == public)


async def send_recall_policy(app: Any, conn: Any, manifest: Any) -> frozenset[str]:
    """Use the loaded config, never modules.* or a supplied config payload."""
    if not eligible(app, conn, manifest):
        return frozenset()
    snapshot = {}
    for wire_key, (source, low, high) in FIELDS.items():
        value = app.config.get(source)
        if type(value) is not int or not low <= value <= high:
            app._audit_config(manifest, wire_key, "outside_policy_range")
            return frozenset()
        snapshot[wire_key] = value
    values, rejected = filter_values(manifest.config_schema, snapshot)
    if rejected or values != snapshot or not eligible(app, conn, manifest):
        return frozenset()
    key = (manifest.module_id, manifest.instance_id)
    previous, cached = app._config_pushes.get(key, (None, None))
    revision = revision_for(previous, changed=values != cached)
    app._config_pushes[key] = (revision, dict(values))
    try:
        async with asyncio.timeout(0.5):
            await conn.notify("module/config", {"revision": revision, "values": values})
    except Exception:
        app._audit_config(manifest, "recall_k_max", "policy_send_failed")
        return frozenset()
    return frozenset(values)
