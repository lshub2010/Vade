"""Connection-local callback ownership; no dependency on the networking stack."""

from __future__ import annotations

import asyncio
import weakref
from concurrent.futures import Future, wait
from contextvars import ContextVar
from functools import wraps
from typing import Any, Iterable, NamedTuple

from .errors import ToolError


class CallbackLink(NamedTuple):
    key: object
    client: weakref.ReferenceType[Any]
    loop: weakref.ReferenceType[asyncio.AbstractEventLoop] | None = None


CALLBACK_LINK: ContextVar[CallbackLink | None] = ContextVar("vade_callback_link", default=None)

# asyncio keeps only weak references to tasks. After a link drops, keep owning
# cooperative cancellation cleanup until it actually exits, even after retry.
_retiring: set[asyncio.Task[Any]] = set()
CALLBACK_GRACE_S = 0.1


def observe_outcome(task: asyncio.Future[Any]) -> None:
    if not task.cancelled():
        task.exception()


def _forget_callback(task: asyncio.Task[Any]) -> None:
    _retiring.discard(task)
    observe_outcome(task)


def retire_callbacks(tasks: Iterable[asyncio.Task[Any]], *,
                     skip: asyncio.Task[Any] | None = None) -> set[asyncio.Task[Any]]:
    pending = {task for task in tasks if task is not skip and not task.done()}
    for task in pending - _retiring:
        _retiring.add(task)
        task.add_done_callback(_forget_callback)
        task.cancel()
    return pending


async def wait_callback_grace(tasks: set[asyncio.Task[Any]]) -> None:
    if tasks:
        # wait_for(gather(...)) can wait indefinitely for cancellation cleanup.
        # asyncio.wait leaves the already cancelled, still-owned tasks alone.
        await asyncio.wait(tasks, timeout=CALLBACK_GRACE_S)


def call_slot(call_id: str) -> str | tuple[object, str]:
    origin = CALLBACK_LINK.get()
    return (origin.key, call_id) if origin is not None and call_id else call_id


def callback_mutation(method):
    """Apply a synchronous SDK mutation on its marked callback's owner loop.

    Standalone/owner calls have no link marker and keep their existing API.
    Worker-thread callbacks retain the marker copied by the SDK; their check
    and mutation must run together on the connection loop, not race shutdown.
    """
    @wraps(method)
    def guarded(app, *args, **kwargs):
        origin = CALLBACK_LINK.get()

        def apply():
            app._require_callback_link()
            return method(app, *args, **kwargs)

        if origin is None:
            return apply()
        loop = origin.loop() if origin.loop is not None else None
        if loop is None or not loop.is_running():
            raise ToolError("UNAVAILABLE", "callback connection closed")
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            return apply()

        pending: Future[Any] = Future()

        def on_owner_loop():
            if pending.set_running_or_notify_cancel():
                try:
                    pending.set_result(apply())
                except BaseException as exc:
                    pending.set_exception(exc)

        try:
            loop.call_soon_threadsafe(on_owner_loop)
        except RuntimeError:
            raise ToolError("UNAVAILABLE", "callback connection closed") from None
        # If the loop shuts down before processing the callback, don't leave an
        # executor thread waiting forever or a deferred mutation ready to run.
        while not wait((pending,), timeout=0.05).done:
            link = origin.client()
            if (link is None or link._closed.is_set() or not loop.is_running()) and pending.cancel():
                raise ToolError("UNAVAILABLE", "callback connection closed")
        return pending.result()

    return guarded
