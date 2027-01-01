"""AC-25: send only approved, explicitly named active revisions at close.

Separate opt-in on Core and Memory. Uses RFC-0018; no additional RPC, no
catalog enumeration, no skill text, no storage or approval on this path.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from typing import Any

from ..config import looks_like_secret_value
from ..registry.config_push import filter_values, revision_for

KEY = "active_skill_revisions"
MODULE_ID = "com.example.memory"
MAX_NAMES = 64
MAX_BYTES = 4096
NAME = re.compile(r"[a-z][a-z0-9-]{1,31}")


def _allowed_names() -> tuple[str, ...]:
    raw = os.getenv("VADE_ACTIVE_REVISION_NAMES", "")
    if not raw or len(raw) > MAX_NAMES * 33:
        return ()
    names = raw.split(",")
    if (len(names) > MAX_NAMES or len(set(names)) != len(names)
            or any(not NAME.fullmatch(n) or looks_like_secret_value(n) for n in names)):
        return ()
    return tuple(names)


async def send_active_revisions(app: Any, conn: Any, permit: Any) -> None:
    peer = os.getenv("VADE_ACTIVE_REVISION_PEER", "")
    if not peer or not callable(permit) or not permit(conn, "session.closed"):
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
    if (peer != f"{who.module_id}#{who.instance_id}@{sha}"
            or who.fingerprint != sha[:16] or app._paired_fingerprint(*key) != who.fingerprint
            or app._connections().get(who.connection_id) is not conn):
        return
    record = next((node for node in app.registry.snapshot()
                   if node.connection_id == who.connection_id), None)
    if (record is None or not record.enabled or record.role != "evolve"
            or record.fingerprint != who.fingerprint or record.manifest is None
            or not app._evolve_consumer(conn, record.manifest)):
        return
    declared = record.manifest.config_schema or {}
    if KEY not in declared:
        return
    names = _allowed_names()
    if not names:
        return

    # Never enumerate. Even the local lookup excludes pending-only entries.
    revisions: dict[str, int] = {}
    for name in names:
        state = app.skill_loader.get(name, include_pending=False)
        if state is None or state.status != "active" or state.available is not True:
            continue
        if (state.name != name or type(state.revision) is not int
                or not 0 <= state.revision < 2**63):
            return
        revisions[name] = state.revision
    encoded = json.dumps(revisions, sort_keys=True, separators=(",", ":"))
    if len(encoded) > MAX_BYTES:
        return
    values, rejected = filter_values(declared, {KEY: encoded})
    if rejected or KEY not in values or not permit(conn, "session.closed"):
        return
    # Share the existing monotonic config revision counter, but never cache
    # this transient catalog. An ordinary config refresh gets a fresh number.
    previous, _ = app._config_pushes.get(key, (None, None))
    revision = revision_for(previous, changed=True)
    app._config_pushes[key] = (revision, {})
    async with asyncio.timeout(0.5):
        await conn.notify("module/config", {"revision": revision, "values": values})
