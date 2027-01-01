"""C-08 device-only preview of a module operation, not a new authority.

The validator binds the *current* membership of a shared key as well as the
selected module. It contains neither a public key nor an endpoint. Heartbeat
timestamps, transient health and unrelated activity are not edit conflicts.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Callable

from ..errors import VadeError
from ..identity.pairing import valid_instance_id, valid_module_id


def preview(ctx: Any, record: Any) -> dict[str, Any]:
    current, peers, modes, risks, epoch = ctx.registry.governance_snapshot(record.module_id, record.instance_id)
    if current.fingerprint != record.fingerprint:
        raise VadeError("TOOL_CONFLICT", "node enrollment changed")
    same_key = [row for row in peers if row.fingerprint == current.fingerprint]
    module_ids = {row.node_id for row in peers if row.module_id == current.module_id
                  and row.kind == "module" and row.role != "ui" and row.health.value != "rejected"}
    bound = {row.node_id for row in same_key}
    if ctx.whitelist is not None:
        bound.update(ctx.whitelist.devices_for_fingerprint(current.fingerprint))
    names = [entry["name"] for entry in risks]
    affected = {f"{row.module_id}/{tool.name}" for row in same_key
                for tool in (row.manifest.tools if row.manifest else ())}
    if len(bound) > 64 or len(module_ids) > 64 or len(affected) > 256 or len(names) > 64:
        raise VadeError("UNSUPPORTED", "too many affected bindings to preview safely")
    for node_id in bound | module_ids:
        name, _, instance = node_id.partition("#")
        if not valid_module_id(name) or not valid_instance_id(instance):
            raise VadeError("UNSUPPORTED", "legacy binding cannot be represented by the preview")
    count = ctx.sessions_provider() if ctx.sessions_provider else None
    payload = {
        "id": current.node_id,
        "module_node_ids": sorted(module_ids),
        "enabled": current.enabled,
        "connected": current.connection_id is not None,
        "impact": {"tool_count": len(names), "tool_names": names,
                   "sessions_affected": count if type(count) is int and count >= 0 else None},
        "revocation": {"node_ids": sorted(bound), "tool_count": len(affected), "tool_names": sorted(affected)},
        "concurrency": modes,
        "risks": risks,
    }
    bindings = sorted(
        (row.node_id, row.fingerprint, row.enabled, row.connection_id,
         row.manifest.digest if row.manifest else None) for row in peers
    )
    encoded = json.dumps([payload, bindings, epoch], sort_keys=True, separators=(",", ":")).encode()
    digest = hmac.new(ctx._node_tag_key, encoded, hashlib.sha256).hexdigest()[:32]
    return {**payload, "etag": f'"node-v1-{digest}"'}


def precondition(ctx: Any, request: Any, record: Any) -> Callable[[], None] | None:
    """Called under the same registry lock as the mutation. No network or awaits."""
    supplied = request.headers.getlist("if-match")
    if not supplied:
        return None  # compatible with signed clients that predate the optional preview

    def check() -> None:
        actual = preview(ctx, record)
        if supplied != [actual["etag"]]:
            raise VadeError("TOOL_CONFLICT", "review the current node and affected bindings before saving")

    return check
