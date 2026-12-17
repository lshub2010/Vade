"""Explicit, bounded C-18 module notifications from the admin listener.

The independent admin listener must never seal frames on its own event loop.
The data loop rechecks current identity, manifest and subscription authority.
A set of keys means the notification was enqueued, not remotely acknowledged.
"""
from __future__ import annotations

import asyncio
import os
from typing import Any, Awaitable, Callable

from .recall_policy import FIELDS, send_recall_policy
from .session_policy import BUDGET_LIMITS, CONFIG_KEYS, LIMITS, send_session_policy

RECALL = {source: (wire, low, high) for wire, (source, low, high) in FIELDS.items()}
SESSION = {CONFIG_KEYS.get(wire, f"evolve.{wire}"): (wire, low, high)
           for wire, (low, high) in {**LIMITS, **BUDGET_LIMITS}.items()}
MODULE_LIMITS = {**RECALL, **SESSION}


async def on_connection_loop(conn: Any, operation: Callable[[], Awaitable[frozenset[str]]]) -> frozenset[str]:
    """Schedule the entire check-and-notify, not just the eventual write."""
    owner = getattr(conn, "_loop", None)
    if owner is None or owner is asyncio.get_running_loop():
        return await operation()
    if not owner.is_running() or owner.is_closed():
        return frozenset()

    async def run():
        return await operation()

    job = run()
    try:
        result = asyncio.run_coroutine_threadsafe(job, owner)
    except RuntimeError:
        job.close()
        return frozenset()
    async with asyncio.timeout(3.0):
        return await asyncio.wrap_future(result)


async def dispatch_limit(app: Any, key: str, value: int) -> bool:
    """No broad fan-out. Restrictive recipients are selected outside the UI."""
    registry = getattr(app, "registry", None)
    if key not in MODULE_LIMITS or registry is None:
        return False
    recall = key in RECALL
    selector = os.getenv("VADE_MEMORY_RECALL_PEER" if recall else "VADE_MEMORY_POLICY_PEER", "")
    module, _, instance = selector.partition("@")[0].partition("#")
    if not module or not instance:
        return False
    record = registry.get(module, instance)
    if record is None or not record.enabled or not record.connection_id or record.manifest is None:
        return False
    conn = app._connections().get(record.connection_id)
    if conn is None:
        return False

    async def send():
        if (registry.get(module, instance) is None or app.config.get(key) != value
                or app._connections().get(record.connection_id) is not conn):
            return frozenset()
        if recall:
            return await send_recall_policy(app, conn, record.manifest)
        bus = getattr(app, "event_bus", None)
        if bus is None:
            return frozenset()
        epoch = bus._prepared
        return await send_session_policy(
            app, conn, lambda link, topic: bus._permitted(link, topic, epoch),
        )

    sent = await on_connection_loop(conn, send)
    return MODULE_LIMITS[key][0] in sent and app.config.get(key) == value
