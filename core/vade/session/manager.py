"""SessionLog: the single source of truth for one core process.

Every outbound event goes through `emit()` (or `emit_batch()`), which (1)
allocates the next seq on the store, (2) persists the event, its messages and —
since RFC-0006 — the turn rows it describes in ONE transaction, then (3) queues
it for attached sinks. Persist-before-broadcast is not optional: a reconnect
replays from `events`, so broadcasting first means a crash leaves a hole the
client can never fill.

`emit_batch` exists because two RFC-0006 flows must commit several rows and
several events atomically: an interrupt (turn row + partial message +
`turn.interrupted`) and a regenerate/edit-resubmit (old pointer + new turn/new
message + `turn.superseded`/`message.edited` + `turn.queued`).

Sinks are decoupled through a bounded per-connection queue. A slow or dead UI
never blocks a turn — the queue fills, the socket is closed with 1013 and an
audit row is written, and the turn goes on.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Mapping, Sequence
from weakref import WeakValueDictionary

from ..errors import VadeError
from ..logging import get_logger
from ..transport.connection import CLOSE_TRY_AGAIN, MAX_REPLY_BYTES
from .limits import check_content_limits, content_text
from .search import LIMIT_DEFAULT, validate_query
from .models import (
    TERMINAL_STATES, Event, Message, Session, SessionGroup, Turn, TurnState, new_id, now_ms,
)
from .parts import (
    PartLimits,
    apply_attachment_metadata,
    attachment_ids,
    check_limits,
    has_renderable,
    normalize,
    parts_text,
    require_shape,
    resolve_attachments,
)
from .queue import TurnQueue
from .quote import QUOTE, verify_quote
from .replay import ReplayBuffer
from .seq import SeqAllocator
from .store import UNSET, SessionStore

__all__ = ["SessionLog", "SinkWorker", "AttachResult", "EventSink",
           "ICON_NAMES", "ICON_PATTERN", "COLOR_PATTERN", "ICON_NAME_MAX",
           "GROUP_NAME_MAX", "SESSION_TITLE_MAX", "validate_icon", "validate_color",
           "validate_group_name", "validate_session_title"]

EventSink = Any  # duck-typed: async send(dict) -> None

log = get_logger("vade.session.manager")

#: C-06 rule 4: payload-only events. After a terminal event for a turn, these
#: are dropped on arrival (RFC-0006 §4.2 tombstone) instead of being appended
#: after `turn.interrupted` — a late delta must not reopen a closed turn.
PAYLOAD_ONLY_EVENTS = frozenset({"turn.delta", "turn.tool_call", "turn.tool_result"})
#: `turn.approval_resolved` is dropped for the same reason even though it is a
#: state-change event: a device that answers a dialog after the turn was
#: interrupted must not reopen it (C-06: no `turn.*` after the terminal event).
TOMBSTONED_EVENTS = PAYLOAD_ONLY_EVENTS | frozenset({"turn.approval_resolved"})
TERMINAL_EVENT_TYPES = frozenset(
    {"turn.completed", "turn.failed", "turn.interrupted", "turn.cancelled"}
)
#: Terminal turns kept for the tombstone check. Bounded so the set cannot grow
#: one id per turn for the life of the process.
_TOMBSTONE_LIMIT = 1024
#: Room a replay must leave behind in the bounded per-connection sink queue:
#: `session.attached`, the `turn.completed` + `queue.updated` pair a finalizing
#: turn emits back to back, and slack for whatever live traffic arrives while
#: the writer task has not been scheduled yet. A backlog that does not fit is
#: answered with a snapshot instead of a replay the sink worker would silently
#: drop (`SinkWorker.drop()` also unregisters itself, so the client would end up
#: attached to nothing).
#:
#: It was 2 — exactly one short of that pair — so a backlog of `cap - 2` was
#: accepted and then overflowed on the frames the attach itself provoked.
ATTACH_REPLAY_RESERVE = 8

#: Bytes of a `ui/attach` reply reserved for the JSON-RPC envelope and the
#: `{session_id, from_seq, snapshot}` wrapper. `snapshot` is bounded against
#: `MAX_REPLY_BYTES - this`, because `Connection._send_result` judges the
#: ENCODED envelope: a snapshot that only fits on its own does not fit at all,
#: and the whole reply is replaced by PAYLOAD_TOO_LARGE when it does not.
SNAPSHOT_ENVELOPE_RESERVE = 2048

#: f15: the snapshot's text travels ONCE. `Message.to_snapshot` elides a
#: text-only `parts` list (`content` is its exact projection) and
#: `Turn.to_snapshot` elides `user_text` (it is the `content` of the turn's
#: user row). C-05 1.7.0 still DECLARES both fields — no RFC-less version bump
#: and no append block — but a reader must be told the row arrived in the
#: elided form, so every snapshot carries this marker verbatim. Additive and
#: always present, like the bounding counters: the shape never changes only
#: because a session happens to be small.
SNAPSHOT_DEDUP_PATHS: tuple[str, ...] = ("messages[].parts:text-only", "turns[].user_text")


def _dedup_marker() -> dict[str, Any]:
    """The `x-vade.dedup` block: what was elided and how to rebuild it."""
    return {
        "dedup": {
            "version": 1,
            "elided": list(SNAPSHOT_DEDUP_PATHS),
            # Machine-readable fallback chain; the same text is in the
            # `ui/attach` notes (C-05) and `docs/agents/22-C3-session-loop.md`.
            "fallback": {
                "messages[].parts": "content",
                "turns[].user_text": "user_message_id -> messages[].id; "
                                     "messages[].turn_id == turn.id when NULL",
            },
        },
    }


class _ArgsTooComplex(Exception):
    """A pending approval's `args` exceeded the bounded-copy limits.

    Not an error for the caller of `snapshot()`: the row is kept whole and
    counted (`pending_copy_failed`), it is simply never clipped in place.
    """


def _wire_size(obj: Any) -> int:
    """UTF-8 byte count of the exact encoding the transport seals."""
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

#: RFC-0006 §6.4 reasons carried on `turn.queued` / `turn.superseded`.
REASON_SUBMIT = "submit"
REASON_REGENERATE = "regenerate"
REASON_EDIT = "edit_resubmit"

# ------------------------------------------------------------------ RFC-0010
#: RFC-0010 §7.1: Tabler semantic names a session/group icon may carry. The
#: whitelist is the gate (not just the pattern) so three clients render the
#: same set; new names are a contract revision, not a client-side hope.
ICON_NAMES: frozenset[str] = frozenset({
    "archive", "book", "bookmark", "brain", "briefcase", "bulb", "calendar", "chart-bar",
    "chat", "clock", "cloud", "code", "database", "file", "file-text", "flag", "folder",
    "heart", "home", "list", "lock", "mail", "map", "music", "note", "pencil", "phone",
    "photo", "robot", "rocket", "search", "settings", "star", "tag", "terminal-2", "trash",
    "video", "wallet", "world",
})
#: §7.1: shape cap and pattern. Both are contract constants (§1 #10), not
#: config: a limit that varies per deployment is not a rendering contract.
ICON_NAME_MAX = 64
ICON_PATTERN = re.compile(r"^[a-z][a-z0-9-]*$")
#: §7.2: `#RRGGBB` only — no alpha, no named colors, no theme tokens (N4).
COLOR_PATTERN = re.compile(r"^#[0-9a-fA-F]{6}$")
#: §7.3: group names are folder labels, session titles are list rows.
GROUP_NAME_MAX = 64
SESSION_TITLE_MAX = 200


def validate_icon(value: Any) -> str | None:
    """§7.1: whitelist member + shape + length, or INVALID_ARGUMENT.

    `None` passes through (absent / explicit clear). A shape-valid name that
    is not a member is refused all the same — unknown metadata must not be
    written, because it becomes synced contract data on the next list pull.
    """
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise VadeError("INVALID_ARGUMENT", "icon must be a whitelist name or null",
                        data={"field": "icon"})
    if len(value) > ICON_NAME_MAX or not ICON_PATTERN.match(value) or value not in ICON_NAMES:
        raise VadeError("INVALID_ARGUMENT",
                        f"icon {value!r} is not a known icon name (Tabler whitelist)",
                        data={"field": "icon"})
    return value


def validate_color(value: Any) -> str | None:
    """§7.2: `#RRGGBB` or INVALID_ARGUMENT; `None` passes through."""
    if value is None:
        return None
    if not isinstance(value, str) or not COLOR_PATTERN.match(value):
        raise VadeError("INVALID_ARGUMENT", "color must be #RRGGBB",
                        data={"field": "color"})
    return value


def validate_group_name(value: Any) -> str:
    """§7.3: strip; 1..GROUP_NAME_MAX or INVALID_ARGUMENT."""
    if not isinstance(value, str):
        raise VadeError("INVALID_ARGUMENT", "group name must be a string",
                        data={"field": "name"})
    clean = value.strip()
    if not clean or len(clean) > GROUP_NAME_MAX:
        raise VadeError("INVALID_ARGUMENT",
                        f"group name must be 1..{GROUP_NAME_MAX} characters after trimming",
                        data={"field": "name"})
    return clean


def validate_session_title(value: Any) -> str:
    """§7.3: strip; 1..SESSION_TITLE_MAX or INVALID_ARGUMENT."""
    if not isinstance(value, str):
        raise VadeError("INVALID_ARGUMENT", "title must be a string",
                        data={"field": "title"})
    clean = value.strip()
    if not clean or len(clean) > SESSION_TITLE_MAX:
        raise VadeError("INVALID_ARGUMENT",
                        f"title must be 1..{SESSION_TITLE_MAX} characters after trimming",
                        data={"field": "title"})
    return clean


def _validate_sort_order(value: Any) -> int:
    """§5 `group.create/update`: a manual ordering integer, >= 0."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise VadeError("INVALID_ARGUMENT", "sort_order must be a non-negative integer",
                        data={"field": "sort_order"})
    return value


class SinkWorker:
    """Bounded outbound queue + writer task for one attached connection.

    Overflow is a first-class outcome, not a silent detach. `offer` used to
    return `False`, `_broadcast` threw the value away, and `drop()` quietly
    unregistered the worker: the client stayed "attached" to a session it
    would never hear from again, with no error and no close. Now an overflow
    calls `on_overflow`, which the log uses to write an audit row and close the
    socket with 1013 — a client that cannot keep up loses the connection (and
    reconnects to a snapshot), never the truth.
    """

    def __init__(self, sink: EventSink, *, maxsize: int = 256,
                 on_drop: Callable[[str], None] | None = None,
                 on_overflow: Callable[["SinkWorker"], None] | None = None) -> None:
        self.sink = sink
        self.sink_id = new_id()
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=maxsize)
        self._task: asyncio.Task[None] | None = None
        self._on_drop = on_drop
        self._on_overflow = on_overflow
        self.dropped = False
        #: Frames that never made it into the queue. Counted, not swallowed:
        #: the audit row and the close code both come from this event.
        self.overflowed = 0

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._writer(), name=f"sink-{self.sink_id[:8]}")

    def offer(self, event: dict[str, Any]) -> bool:
        if self.dropped:
            return False
        try:
            self._queue.put_nowait(event)
            return True
        except asyncio.QueueFull:
            self._overflow()
            return False

    def _overflow(self) -> None:
        """Full queue: stop accepting, then tell the owner (close + audit)."""
        if self.dropped:
            return
        self.overflowed += 1
        self.drop()
        if self._on_overflow is not None:
            try:
                self._on_overflow(self)
            except Exception:  # pragma: no cover - never let a hook break the turn
                pass

    def drop(self) -> None:
        if self.dropped:
            return
        self.dropped = True
        if self._task is not None:
            self._task.cancel()
        if self._on_drop is not None:
            try:
                self._on_drop(self.sink_id)
            except Exception:  # pragma: no cover - never let a hook break the turn
                pass


    async def _writer(self) -> None:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            try:
                await self.sink.send(item)
            except Exception:
                self.drop()
                return

    async def stop(self) -> None:
        if self._task is not None:
            try:
                self._queue.put_nowait(None)
            except asyncio.QueueFull:
                self._task.cancel()
            self._task = None


@dataclass(frozen=True, slots=True)
class AttachResult:
    session_id: str
    from_seq: int
    snapshot: dict[str, Any] | None
    replay: tuple[Event, ...] = ()
    sink_id: str = ""


class SessionLog:
    def __init__(
        self,
        store: SessionStore,
        *,
        replay: ReplayBuffer | None = None,
        clock: Callable[[], float] = time.time,
        max_pending: int = 100,
        sink_queue: int = 256,
        blobs: Any = None,
        limits: PartLimits | None = None,
    ) -> None:
        self.store = store
        self.replay = replay or ReplayBuffer()
        #: Optional store hook run after every committed batch. SQLite uses it
        #: for the WAL checkpoint probe (`SQLiteStore.schedule_checkpoint`: one
        #: stat, the page copy runs on a worker thread). Resolved once, so a
        #: non-SQLite store or a test double simply has no hook.
        self._after_commit = getattr(store, "schedule_checkpoint", None)
        self._clock = clock
        self._seq = SeqAllocator(store)
        self._queues: dict[str, TurnQueue] = {}
        self._sinks: dict[str, dict[str, SinkWorker]] = {}
        self._emit_locks: dict[str, asyncio.Lock] = {}
        # Serialize retries of exactly (session, client_msg_id) across any UI
        # connection. No permanent state per message; active tasks own the lock.
        self._submitting: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
        self._executor: Callable[[Turn, tuple[dict[str, Any], ...]], Awaitable[Any]] | None = None
        self._cancel_hook: Callable[[str], None] | None = None
        self._cancel_clear_hook: Callable[[str], None] | None = None
        self._max_pending = max_pending
        self._sink_queue = sink_queue
        #: RFC-0004 §6.4 step 4: `ui/submit` verifies `file_id`s against the live
        #: blob service. A callable is accepted so the session component can be
        #: installed before (or without) the upload channel; `None` means
        #: attachments are unavailable, not "skip the check".
        self._blobs = blobs
        self.limits = limits or PartLimits()
        self.approval_port: Any = None
        #: RFC-0005 read models, wired by `install()`. `None` means "not
        #: configured" (unit tests, a bare core): the session layer then keeps
        #: its pre-RFC behaviour instead of refusing every turn.
        self.models: Any = None
        self.usage: Any = None
        #: RFC-0008: the ask-user channel, resolved lazily because the `input`
        #: component installs before `session` (alphabetical scan). `None` means
        #: no channel: the snapshot simply has no `pending_inputs` rows.
        self.input_port: Any = None
        #: RFC-0007: `TaskRegistry`, installed by `vade.tasks.install()`. Two
        #: things read it — `snapshot()` (tasks are reconnect truth) and
        #: `interrupt()` (a stopped turn cancels its subagents). `None` means
        #: the tasks component is absent, and `snapshot` then omits the key
        #: entirely so a client can tell "no tasks" from "core predates tasks".
        self.tasks: Any = None
        #: RFC-0012 §7.3: `SubagentManager`, installed by `vade.subagents.install()`.
        #: One thing reads it — `_turn_ending()` (a finished parent turn sweeps
        #: its unfinished child runs before the terminal event). `None` means
        #: the subagents component is absent and turns end exactly as before.
        self.subagents: Any = None
        #: Audit sink (duck-typed `record(event)`), wired by `install()` from
        #: `app.audit`. Today only the slow-consumer close writes a row here: a
        #: client dropped for backpressure must leave a trace, otherwise the
        #: only evidence is a socket that vanished.
        self.audit: Any = None
        self._closed = False
        self._quiescing = False
        self._end_locks: dict[str, asyncio.Lock] = {}
        self._terminal_hooks: Sequence[Any] = ()
        self._delete_hooks: Sequence[Any] = ()
        #: `app.on_session_end` hooks (C3d's `session.closed` beat, C5a's grant
        #: cleanup). Stored by REFERENCE: components append after this install.
        self._session_end_hooks: list[Any] = []
        #: Sessions whose end beat already fired (`close()` is called once per
        #: process, but a second close must not double-publish).
        self._ended: set[str] = set()
        #: RFC-0006 §4.2: the text already streamed for a live turn. The queue
        #: reads it through `partial_text()` when it finalizes an interrupt, so
        #: the partial message is the *same* text the client was rendered.
        self._partial: dict[str, list[str]] = {}
        #: Turns whose terminal event has been persisted: late `turn.delta` /
        #: `turn.tool_*` writes are dropped instead of appended after it.
        self._terminal: OrderedDict[str, None] = OrderedDict()
        #: Bound on the first async call; `status.ModuleStatusPublisher` needs
        #: to know which loop to hop onto when the registry (sync) changes.
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop

    # ------------------------------------------------------------------ wiring
    def set_executor(self, fn: Callable[[Turn, tuple[dict[str, Any], ...]], Awaitable[Any]]) -> None:
        self._executor = fn

    def set_cancel_hook(self, fn: Callable[[str], None]) -> None:
        self._cancel_hook = fn

    def set_cancel_clear_hook(self, fn: Callable[[str], None]) -> None:
        """Paired with `set_cancel_hook`: forget a turn's cancel flag.

        The queue calls it after the turn's terminal event (or, for a turn
        that was only queued, immediately), so the router's per-turn set does
        not grow for the life of the process.
        """
        self._cancel_clear_hook = fn

    def set_session_end_hooks(self, hooks: Sequence[Any]) -> None:
        """`app.on_session_end` (RFC: the list every component appends to).

        Without this the list was never traversed, so C3d's `session.closed`
        beat and C5a's grant cleanup never fired for any session. The list is
        kept by reference, not copied: `skill`/`subagents` may append later.
        """
        self._session_end_hooks = hooks  # type: ignore[assignment]

    def set_lifecycle_hooks(self, *, on_terminal: Sequence[Any], on_delete: Sequence[Any]) -> None:
        """Post-commit notifications. Hooks may enqueue work but never do IO here."""
        self._terminal_hooks = on_terminal
        self._delete_hooks = on_delete

    @staticmethod
    def _notify(hooks: Sequence[Any], session_id: str) -> None:
        for callback in tuple(hooks):
            try:
                callback(session_id)
            except Exception as exc:
                # A subscriber failure cannot undo a committed turn or delete.
                log.warning("session notification failed", extra={
                    "code": "INTERNAL", "session_id": session_id, "msg": type(exc).__name__,
                })

    # ------------------------------------------------------------------ sessions
    def create_session(self, *, session_id: str | None = None, title: str | None = None) -> Session:
        sid = session_id or new_id()
        session = Session(id=sid, created_at=now_ms(), title=title)
        self.store.create_session(session)
        return session

    def get_session(self, session_id: str) -> Session | None:
        return self.store.load(session_id)

    # ------------------------------------------------------------------ RFC-0010 §5
    def list_sessions_page(
        self, *, limit: int = 50, cursor: int = 0,
        group_id: Any = UNSET, archived: bool = False,
    ) -> dict[str, Any]:
        """`session/list`: one light page in FR-8.26 order (§7.4)."""
        if group_id is not UNSET and group_id is not None:
            self._require_group(group_id)  # unknown filter -> NOT_FOUND (§7.3)
        rows = self.store.list_session_rows(
            limit=limit, offset=cursor, group_id=group_id, archived=archived,
        )
        # §1 #8: a full page MIGHT have a successor; a short page is the end.
        next_cursor = cursor + len(rows) if len(rows) == limit else None
        return {"sessions": [row.to_wire() for row in rows], "next_cursor": next_cursor}

    # ------------------------------------------------------------------ RFC-0014 §5
    def search(self, raw_query: Any, *, limit: Any = LIMIT_DEFAULT,
               offset: Any = 0, session_id: Any = None) -> dict[str, Any]:
        """`session/search`: titles + live bodies, two-tier order, clipped snippets.

        The limit/offset type+range checks live in exactly ONE place — the
        `session_search` handler (mirroring `session_list`); duplicating them
        here would let a future edit delete one copy and leave the mutation
        tests green. This method only normalizes the query and resolves the
        optional scope.
        """
        query = validate_query(raw_query)
        if session_id is not None:
            self._require_session(session_id, metadata_only=True)
        hits, total = self.store.search_sessions(
            query, limit=limit, offset=offset, session_id=session_id,
        )
        return {"results": [hit.to_wire() for hit in hits], "total": total}

    async def rename_session(self, session_id: str, title: Any, *, by: str = "user") -> Session:
        """`session/rename`: title only — content is never touched (§5)."""
        clean = validate_session_title(title)
        self._require_session(session_id)
        self.store.update_session_meta(session_id, {"title": clean})
        await self._emit_meta_updated(session_id, by)
        return self._require_session(session_id)

    async def set_pinned(self, session_id: str, pinned: Any, *, by: str = "user") -> Session:
        """`session/pin`: the FR-8.26 ordering primary key (§7.4)."""
        if not isinstance(pinned, bool):
            raise VadeError("INVALID_ARGUMENT", "pinned must be a boolean",
                            data={"field": "pinned"})
        self._require_session(session_id)
        self.store.update_session_meta(
            session_id, {"pinned_at": now_ms() if pinned else None}
        )
        await self._emit_meta_updated(session_id, by)
        return self._require_session(session_id)

    async def set_archived(self, session_id: str, archived: Any, *, by: str = "user") -> Session:
        """`session/archive`: leaves the default list, orthogonal to `state` (Q5)."""
        if not isinstance(archived, bool):
            raise VadeError("INVALID_ARGUMENT", "archived must be a boolean",
                            data={"field": "archived"})
        self._require_session(session_id)
        self.store.update_session_meta(
            session_id, {"archived_at": now_ms() if archived else None}
        )
        await self._emit_meta_updated(session_id, by)
        return self._require_session(session_id)

    async def assign_group(
        self, session_id: str, group_id: Any, *, by: str = "user",
    ) -> Session:
        """`session/group.assign`: move to a group (or out, with `None`)."""
        self._require_session(session_id)
        if group_id is not None:
            self._require_group(group_id)
        self.store.update_session_meta(session_id, {"group_id": group_id})
        await self._emit_meta_updated(session_id, by)
        return self._require_session(session_id)

    async def _finish_idle(self, session_id: str) -> None:
        """End an idle session before persisting its close or hard deletion.

        An as-yet unconsumed enqueue claim is a live turn. Mark the end before
        any hook can yield, so a concurrent writer cannot re-open this queue.
        """
        session = self._require_session(session_id)
        queue = self._queues.get(session_id)
        if queue is not None and not queue.is_idle():
            raise VadeError(
                "INVALID_ARGUMENT", "stop all queued or running turns before ending the session",
                data={"reason": "turn_active", "turn_id": queue.state().get("running")},
            )
        if queue is not None:
            # For an idle queue this sets _stopped without yielding.
            await queue.shutdown()
        if session.state == "open":
            await self._end_session(session_id)

    async def close_session(self, session_id: str, *, by: str = "user") -> Session:
        """RFC-0021: explicitly and permanently close; retain searchable history."""
        self._require_session(session_id)
        async with self._end_locks.setdefault(session_id, asyncio.Lock()):
            session = self._require_session(session_id)
            if session.state == "closed":
                return session
            await self._finish_idle(session_id)
            self.store.close_session(session_id)
            await self._emit_meta_updated(session_id, by)
            return self._require_session(session_id)

    async def delete_session(self, session_id: str, *, by: str = "user") -> None:
        """`session/delete`: hard-delete (§8.2), refuse while turns are live.

        The confirmation dialog is client-side (FR-8.26); core's only guard is
        the active-turn one — a deleted session with a running turn would
        leave the queue executor writing into rows that no longer exist.

        The guard asks the QUEUE (`is_idle()`), not `state()`. `state()` only
        reports turns that already have a `QueueItem`, so a `submit` that had
        taken a pending slot (`claim`) but had not enqueued yet was invisible:
        delete removed the session under it and the submit then allocated a seq
        against rows that were gone (`next_seq` → `NOT_FOUND`) — an announced
        turn with no session, or (worse) a turn row written into a
        half-deleted session. `is_idle()` counts claims, so that window now
        answers `turn_active` instead.
        """
        self._require_session(session_id)
        async with self._end_locks.setdefault(session_id, asyncio.Lock()):
            # C3 close hooks need the final turns before the foreign-key cascade.
            # Invalidate replay immediately after commit, before yielding.
            await self._finish_idle(session_id)
            self.store.delete_session(session_id)
            self._notify(self._delete_hooks, session_id)
        self._end_locks.pop(session_id, None)
        # Truth first, then the announcement: persist-then-broadcast (§6.2).
        await self._fanout_session_list_changed(session_id, "removed", by=by)
        await self.detach(session_id)
        self._queues.pop(session_id, None)
        # The seq space is gone: keeping its replay window is a per-session
        # leak (one buffer + one emit lock per deleted id), and a later session
        # that reuses the id would inherit a coverage claim over events that no
        # longer exist.
        self.replay.discard(session_id)
        self._emit_locks.pop(session_id, None)
        self._ended.discard(session_id)

    async def _fanout_session_list_changed(
        self, session_id: str, change: str, *, by: str = "system",
    ) -> None:
        """§6.2: one `session.list_changed` per OTHER attached session.

        `module.status` precedent: list-level changes have no owning stream,
        so every attached stream carries the trigger and each client re-pulls
        `session/list`. The changed session itself is skipped — its own
        client either just created it or is about to lose it.
        """
        for target in self.attached_sessions():
            if target == session_id:
                continue
            try:
                await self.emit(target, "session.list_changed",
                                {"session_id": session_id, "change": change, "by": by})
            except VadeError:
                # A target deleted mid-fanout must not abort the remaining ones.
                continue

    async def _emit_meta_updated(self, session_id: str, by: str) -> None:
        """§6.1: one `session.updated` on the changed session's OWN stream."""
        session = self.session_metadata(session_id)
        if session is None:  # deleted between the write and the emit
            return
        payload = session.to_wire()
        payload["by"] = by
        await self.emit(session_id, "session.updated", payload)

    def create_group(self, name: Any, *, icon: Any = None, color: Any = None,
                     sort_order: Any = 0) -> SessionGroup:
        """`session/group.create`: one level, whitelist icon, #RRGGBB (§7)."""
        group = SessionGroup(
            group_id=new_id(), name=validate_group_name(name),
            icon=validate_icon(icon), color=validate_color(color),
            sort_order=_validate_sort_order(sort_order),
        )
        self.store.create_group(group)
        return group

    def update_group(self, group_id: str, fields: Mapping[str, Any]) -> SessionGroup:
        """`session/group.update`: partial — only present keys change (§5)."""
        self._require_group(group_id)
        updates: dict[str, Any] = {}
        if "name" in fields:
            if fields["name"] is None:
                raise VadeError("INVALID_ARGUMENT", "name cannot be cleared",
                                data={"field": "name"})
            updates["name"] = validate_group_name(fields["name"])
        if "icon" in fields:
            updates["icon"] = validate_icon(fields["icon"])
        if "color" in fields:
            updates["color"] = validate_color(fields["color"])
        if "sort_order" in fields:
            updates["sort_order"] = _validate_sort_order(fields["sort_order"])
        if not updates:
            raise VadeError("INVALID_ARGUMENT",
                            "at least one of name/icon/color/sort_order is required",
                            data={"field": "fields"})
        self.store.update_group_fields(group_id, updates)
        return self._require_group(group_id)

    def delete_group(self, group_id: str) -> int:
        """`session/group.delete`: §8.1 — members survive, unassigned."""
        self._require_group(group_id)
        return self.store.delete_group(group_id)

    def list_groups(self) -> list[dict[str, Any]]:
        """`session/group.list`: groups in contract order + member counts."""
        counts = self.store.group_session_counts()
        return [
            {**group.to_wire(), "session_count": counts.get(group.group_id, 0)}
            for group in self.store.list_groups()
        ]

    def _require_group(self, group_id: Any) -> SessionGroup:
        if not isinstance(group_id, str) or not group_id:
            raise VadeError("INVALID_ARGUMENT", "group_id must be a non-empty string",
                            data={"field": "group_id"})
        group = self.store.get_group(group_id)
        if group is None:
            raise VadeError("NOT_FOUND", f"group {group_id!r} does not exist",
                            data={"reason": "unknown_group"})
        return group

    # ------------------------------------------------------------------ models
    def set_model_resolver(self, resolver: Any) -> None:
        self.models = resolver

    def set_usage_accounting(self, accounting: Any) -> None:
        self.usage = accounting

    def resolve_model(self, session_id: str) -> Any:
        """Selection for one session (§5.2), or `None` when unwired."""
        session = self._require_session(session_id, metadata_only=True)
        if self.models is None:
            return None
        return self.models.resolve(session.model_id)

    def set_session_model(self, session_id: str, model_id: str | None) -> Any:
        """Persist/clear the session override. Takes effect next turn (§5.3)."""
        session = self._require_session(session_id, metadata_only=True)
        if session.state != "open":
            raise VadeError("READ_ONLY_SESSION", "session is closed; its model cannot be changed")
        self.store.set_session_model(session_id, model_id)
        return self.resolve_model(session_id)

    def reasoning_state(self, session_id: str) -> dict[str, Any]:
        from ..llm.reasoning import options

        selection = self.resolve_model(session_id)
        if selection is None:
            raise VadeError("UNAVAILABLE", "the model catalog is not wired")
        model = selection.effective.id if selection.resolved and selection.effective else None
        choices = options(self.models.config, model)
        effort = self.store.get_reasoning(session_id, model) if choices else None
        return {"session_id": session_id, "model_id": model, "options": list(choices),
                "effort": effort if effort in choices else None, "effective_at": "next_turn"}

    def _dequeue_effort(self, session_id: str, model_id: str | None) -> str | None:
        from ..llm.reasoning import options

        choices = options(self.models.config, model_id)
        effort = self.store.get_reasoning(session_id, model_id) if choices else None
        return effort if effort in choices else None

    def _resolve_turn_model(self, turn: Turn) -> tuple[str | None, str | None]:
        """Turn-dequeue resolution hook (§5.3).

        An explicit session choice that no longer resolves is an error, never a
        quiet substitution: the user asked for B and must not get A. With no
        explicit choice there is nothing to violate, so a core that has no
        model configured keeps letting its provider raise the error it already
        raises (`UNAVAILABLE: no LLM provider is configured`).
        """
        if self.models is None:
            return None, None
        session = self.session_metadata(turn.session_id)
        explicit = session.model_id if session is not None else None
        selection = self.models.resolve(explicit)
        if not selection.resolved:
            if explicit:
                raise VadeError(
                    "UNAVAILABLE",
                    f"session model {explicit!r} is not available; switch models and retry",
                    data={"reason": "model_unavailable"},
                )
            return None, selection.source
        return selection.model_id, selection.source

    def session_metadata(self, session_id: str) -> Session | None:
        # Older external stores can continue to implement only load().
        return getattr(self.store, "load_metadata", self.store.load)(session_id)

    def _require_session(self, session_id: str, *, metadata_only: bool = False) -> Session:
        session = self.session_metadata(session_id) if metadata_only else self.store.load(session_id)
        if session is None:
            raise VadeError("NOT_FOUND", f"session {session_id!r} does not exist")
        return session

    def _emit_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._emit_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._emit_locks[session_id] = lock
        return lock

    # ------------------------------------------------------------------ events
    async def emit(
        self,
        session_id: str,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        *,
        messages: Sequence[Message] = (),
        turns: Sequence[Turn] = (),
        message_updates: Sequence[tuple[str, str | None]] = (),
        coalesce: bool = False,
        _before_append: Callable[[], None] | None = None,
    ) -> Event | None:
        """Allocate seq, persist (turns + messages + event), replay, broadcast.

        `coalesce=True` is RFC-0007 §5.5 R5: the row is persisted and broadcast
        like any other, but it does not count as a continuity witness for
        `ui/attach(last_seq=...)` — only droppable, absolute-value updates
        (`task.progress`) may pass it.
        """
        events = await self.emit_batch(
            session_id, [(event_type, payload)], messages=messages, turns=turns,
            message_updates=message_updates, coalesce=coalesce, _before_append=_before_append,
        )
        return events[0] if events else None

    async def emit_batch(
        self,
        session_id: str,
        events: Sequence[tuple[str, Mapping[str, Any] | None]],
        *,
        messages: Sequence[Message] = (),
        turns: Sequence[Turn] = (),
        message_updates: Sequence[tuple[str, str | None]] = (),
        coalesce: bool = False,
        _before_append: Callable[[], None] | None = None,
    ) -> list[Event]:
        """Persist several events (strict seq order) in the SAME transaction.

        RFC-0006 §6.4: an edit must land `message.edited` → `turn.superseded` →
        `turn.queued` before any of them is broadcast, otherwise an attached UI
        can observe the new turn before it knows the old one was replaced.
        `coalesce` stamps every event of the batch (RFC-0007 §5.5 R5); it is
        only meaningful for a lone droppable update, which is why
        `task.progress` never batches with anything else.
        """
        self._loop = asyncio.get_running_loop()
        kept: list[tuple[str, dict[str, Any]]] = []
        for event_type, payload in events:
            body = dict(payload or {})
            if event_type == "turn.queued":
                # RFC-0022: a body is a per-sink projection, never a field
                # an internal emitter may carry into durable or replay rows.
                body.pop("user_message", None)
                body.pop("user_message_truncated", None)
            if event_type in TOMBSTONED_EVENTS and body.get("turn_id") in self._terminal:
                continue  # tombstone: the turn is closed, drop the late write
            kept.append((event_type, body))
        if not kept:
            # RFC-0006 §4.2: the tombstone drops the *write*, not just the
            # event. A late `turn.tool_call`/`turn.delta` may carry the messages
            # it meant to persist; appending them with no event to anchor them
            # wrote a `seq=0` assistant bubble into a turn that had already
            # closed. Nothing left to announce means nothing left to write.
            return []

        async with self._emit_lock(session_id):
            # No suspension between current authority and durable store append.
            if _before_append is not None:
                _before_append()
            sequenced = getattr(self.store, "append_sequenced", None)
            if sequenced is not None:
                # One transaction per batch: the store allocates the seqs of
                # this batch inside the same BEGIN IMMEDIATE as the rows (see
                # `SQLiteStore.append_sequenced`). The drafts carry no seq; the
                # events it returns are the persisted ones, and those are what
                # gets broadcast.
                drafts = [
                    Event(session_id=session_id, seq=0, type=event_type, payload=body,
                          ts=int(self._clock()), coalesce=bool(coalesce))
                    for event_type, body in kept
                ]
                stamped = list(sequenced(
                    session_id, list(messages), drafts, turns=tuple(turns),
                    message_updates=tuple(message_updates),
                ))
            else:
                stamped = [
                    Event(session_id=session_id, seq=self._seq.next(session_id),
                          type=event_type, payload=body, ts=int(self._clock()),
                          coalesce=bool(coalesce))
                    for event_type, body in kept
                ]
                anchor = stamped[0].seq if stamped else 0
                stamped_messages = [replace(m, seq=anchor) for m in messages]
                self.store.append(
                    session_id, stamped_messages, stamped, turns=tuple(turns),
                    message_updates=tuple(message_updates),
                )
            # WAL maintenance is *scheduled* here, never run here: the hook is
            # one stat() and returns (the page copy happens on a worker thread
            # via `asyncio.to_thread` inside `SQLiteStore`). Called after the
            # commit — so the write that crossed the threshold pays nothing —
            # and without awaiting, so it can never hold this session's emit
            # lock or delay the broadcast below.
            if self._after_commit is not None:
                self._after_commit()
            for event in stamped:
                self.replay.add(event)
            self._track(stamped)
            if any(event.type in TERMINAL_EVENT_TYPES for event in stamped):
                self._notify(self._terminal_hooks, session_id)
            for event in stamped:
                message = None
                if (event.type == "turn.queued" and
                        event.payload.get("reason") in (REASON_SUBMIT, REASON_EDIT)):
                    # Take the exact input from this committed transaction.
                    # No history scan or second attach is needed. As in
                    # append_sequenced, the batch's FIRST seq anchors the row.
                    for candidate in messages:
                        if (candidate.session_id == session_id and candidate.role == "user"
                                and candidate.id == event.payload.get("user_message_id")
                                and candidate.turn_id == event.payload.get("turn_id")
                                and not candidate.tool_calls and not candidate.partial
                                and any(t.session_id == session_id and t.id == candidate.turn_id
                                        and t.user_message_id == candidate.id for t in turns)):
                            message = replace(candidate, seq=stamped[0].seq)
                            break
                await self._broadcast(session_id, event, message=message)
            return stamped

    def _track(self, events: Sequence[Event]) -> None:
        """Maintain the partial accumulator and the terminal tombstone set."""
        for event in events:
            turn_id = event.payload.get("turn_id")
            if not isinstance(turn_id, str):
                continue
            if event.type == "turn.delta":
                text = event.payload.get("text")
                if text:
                    self._partial.setdefault(turn_id, []).append(str(text))
            elif event.type in TERMINAL_EVENT_TYPES:
                self._partial.pop(turn_id, None)
                self._terminal[turn_id] = None
                self._terminal.move_to_end(turn_id)
                while len(self._terminal) > _TOMBSTONE_LIMIT:
                    self._terminal.popitem(last=False)

    def partial_text(self, turn_id: str) -> str:
        """Text already streamed for `turn_id` (RFC-0006 §4.2 partial provider)."""
        return "".join(self._partial.get(turn_id, ()))

    def is_terminal(self, turn_id: str) -> bool:
        return turn_id in self._terminal

    @staticmethod
    def _queued_user_wire(wire: dict[str, Any], message: Message, *,
                          quote_v1: bool) -> dict[str, Any]:
        """RFC-0022: a bounded per-format copy, not an additional durable event."""
        def size(params: dict[str, Any]) -> int:
            return _wire_size({"jsonrpc": "2.0", "method": "event", "params": params})

        payload = dict(wire["payload"])
        out = {**wire, "payload": payload}
        if size(out) > MAX_REPLY_BYTES:
            # A legacy caller may use virtually the entire frame for the
            # optional client id. Never crop it into another idempotency key.
            payload.pop("client_msg_id", None)
        row = message.to_snapshot(quote_v1=quote_v1)
        payload["user_message"] = row
        if size(out) <= MAX_REPLY_BYTES:
            return out
        # No partial file descriptors, quote references or split code points.
        # A projection is display-only; a fresh snapshot is authoritative.
        row.pop("parts", None)
        payload["user_message_truncated"] = True
        text = row["content"]
        if size(out) <= MAX_REPLY_BYTES:
            return out
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            row["content"] = text[:mid]
            if size(out) <= MAX_REPLY_BYTES:
                low = mid
            else:
                high = mid - 1
        if low:
            row["content"] = text[:low]
        else:
            payload.pop("user_message")
            payload.pop("user_message_truncated")
        return out

    async def _broadcast(self, session_id: str, event: Event, *,
                         message: Message | None = None) -> None:
        """Fan one committed event out to every sink of THIS session.

        `SinkWorker.offer` returning `False` is an outcome, not noise: the
        worker refused the frame (queue full or already dropped). Ignoring it
        is how a "successful" broadcast ended up delivered to nobody, so the
        value is consumed here — the sink has already unregistered itself and
        `_sink_overflowed` has closed its socket with 1013.
        """
        wire = event.to_wire()
        projections: dict[bool, dict[str, Any]] = {}
        for worker in list(self._sinks.get(session_id, {}).values()):
            outgoing = wire
            if message is not None and getattr(worker.sink, "queued_user_v1", False) is True:
                structured = getattr(worker.sink, "quote_v1", False) is True
                if structured not in projections:
                    projections[structured] = self._queued_user_wire(
                        wire, message, quote_v1=structured,
                    )
                outgoing = projections[structured]
            if not worker.offer(outgoing):
                log.warning("sink refused a frame", extra={
                    "code": None, "msg": f"session={session_id} sink={worker.sink_id[:8]} "
                                          f"overflowed={worker.overflowed}"})

    def _sink_overflowed(self, session_id: str, worker: SinkWorker) -> None:
        """A UI that cannot keep up loses the socket, not the events.

        Two obligations, both synchronous so they survive any caller: leave a
        row in the audit trail, and close the connection with 1013 (the WS
        code for "try again later") so the client reconnects and resumes from
        a snapshot instead of believing it is still attached. `drop()` has
        already unregistered the worker, so no further frame can be offered to
        it; the socket close is what makes the failure visible to the peer.
        """
        self._audit_sink_overflow(session_id, worker)
        connection = getattr(getattr(worker, "sink", None), "connection", None)
        request_close = getattr(connection, "request_close", None)
        if not callable(request_close):
            return
        try:
            request_close(CLOSE_TRY_AGAIN, "slow consumer: event sink overflow")
        except Exception:  # pragma: no cover - a dead loop must not break the turn
            pass

    def _audit_sink_overflow(self, session_id: str, worker: SinkWorker) -> None:
        audit = self.audit
        if audit is None:
            return
        try:
            audit.record({
                "kind": "session.sink_overflow",
                "status": "closed",
                "session_id": session_id,
                "method": "event/broadcast",
                "extra": {
                    "sink_id": worker.sink_id,
                    "queue_max": self._sink_queue,
                    "overflowed": worker.overflowed,
                    "close_code": CLOSE_TRY_AGAIN,
                    "reason": "slow_consumer",
                },
            })
        except Exception as exc:  # pragma: no cover - audit must never break a turn
            log.error("audit write failed (kind=session.sink_overflow): %s", exc,
                      extra={"code": None, "msg": "audit_unavailable"})


    # ------------------------------------------------------------------ attach
    async def attach(self, session_id: str | None, last_seq: int | None, sink: EventSink) -> AttachResult:
        if session_id is None:
            session = self.create_session()
            session_id = session.id
            # RFC-0010 §6.2: the auto-created session must reach the lists of
            # every OTHER attached device (`added`; this client gets its own
            # snapshot below and does not need the trigger).
            await self._fanout_session_list_changed(session_id, "added")
        else:
            session = self._require_session(session_id)

        # `durable_last_seq` is what makes the upper bound honest: the replay
        # window only holds coalescible-free events, so a client whose cursor
        # sits on a `task.progress` (RFC-0007 §9.4) is still covered by the
        # store even though the buffer's own newest is older.
        if (last_seq is not None and last_seq >= 0
                and self.replay.covers(session_id, last_seq,
                                       durable_last_seq=self.store.last_seq(session_id))):
            # Coalesced rows are droppable by contract (RFC-0007 §5.5 R5):
            # they must not force a snapshot, and they must not consume sink
            # queue slots. `result.replay` still reports the full row set so
            # callers can audit what was skipped.
            replay_events = tuple(self.store.read_since(session_id, last_seq))
            replay_frames = sum(1 for event in replay_events if not event.coalesce)
            # Capacity FIRST: the sink's outbound queue is bounded, and
            # `SinkWorker.offer` drops the worker (and unregisters it) the
            # moment it overflows. Replaying a backlog larger than the queue
            # therefore used to return "ok + snapshot=null + zero events": the
            # client believed it had caught up and the history was gone for
            # good. A backlog that cannot fit behind live traffic is answered
            # with a snapshot instead — slower, but never lossy.
            # The journal deliberately stores pointers only. A peer that
            # missed a new user input needs an authoritative bounded snapshot,
            # not a successful cursor replay with a silent hole in history.
            missed_input = getattr(sink, "queued_user_v1", False) is True and any(
                event.type == "turn.queued" and event.payload.get("reason") != REASON_REGENERATE
                for event in replay_events
            )
            if not missed_input and replay_frames <= self._sink_queue - ATTACH_REPLAY_RESERVE:
                worker = self._register_sink(session_id, sink)
                # Replay first, on the same per-connection queue as live events,
                # so the sink can never observe `session.attached` before the
                # backlog.
                for replayed in replay_events:
                    if replayed.coalesce:
                        continue  # droppable state; never occupies a queue slot
                    if not worker.offer(replayed.to_wire()):
                        break  # the sink died mid-replay: snapshot below
                else:
                    # The reservation is only room if the replay has actually
                    # MOVED OUT of the queue. Without this yield the queue is
                    # still full at `cap - reserve` when `session.attached` is
                    # offered a tick later, and the announcement itself is the
                    # frame that overflows — that is how a "successful" attach
                    # returned zero frames.
                    await asyncio.sleep(0)
                if not worker.dropped:
                    event = await self.emit(
                        session_id,
                        "session.attached",
                        {
                            "session_id": session_id,
                            "from_seq": last_seq + 1,
                            "state": self._require_session(session_id).state,
                            "snapshot": False,
                            "replay_count": len(replay_events),
                        },
                    )
                    if event is not None and not worker.dropped:
                        return AttachResult(session_id, event.seq, None, replay_events,
                                            worker.sink_id)
                # Losing the sink between the replay and its announcement is the
                # silent-detach bug: `drop()` unregisters the worker, so
                # returning here would tell the client it is attached while
                # nothing is registered and no error is coming. Retire the
                # corpse and answer with a snapshot instead — slower, but the
                # client ends up attached to something that exists.
                await self.detach(session_id, worker.sink_id)

        # Not covered (or a fresh client, or a backlog too large for the sink
        # queue): snapshot is the only honest answer.
        snapshot = self.snapshot(session_id, quote_v1=getattr(sink, "quote_v1", False) is True)
        worker = self._register_sink(session_id, sink)
        event = await self.emit(
            session_id,
            "session.attached",
            {
                "session_id": session_id,
                "from_seq": snapshot["from_seq"],
                "state": snapshot["session"]["state"],
                "snapshot": True,
            },
        )
        # `from_seq` is the snapshot point (rpc.json): the client resumes live
        # from the attached event, which is seq+1, and dedupes by seq.
        return AttachResult(session_id, snapshot["from_seq"], snapshot, (), worker.sink_id)

    def _register_sink(self, session_id: str, sink: EventSink) -> SinkWorker:
        worker = SinkWorker(
            sink,
            maxsize=self._sink_queue,
            on_drop=lambda sink_id: self._sinks.get(session_id, {}).pop(sink_id, None),
            # Overflow has its own hook: `on_drop` is also the "the writer
            # died" path and must stay quiet, while a full queue is the one
            # case the client has to be told about (close 1013 + audit).
            on_overflow=lambda worker: self._sink_overflowed(session_id, worker),
        )
        worker.start()
        self._sinks.setdefault(session_id, {})[worker.sink_id] = worker
        return worker

    async def detach(self, session_id: str, sink_id: str | None = None) -> bool:
        workers = self._sinks.get(session_id, {})
        if sink_id is None:
            removed = list(workers.values())
            workers.clear()
        else:
            worker = workers.pop(sink_id, None)
            removed = [worker] if worker else []
        for worker in removed:
            await worker.stop()
        return bool(removed)

    def attached_count(self, session_id: str) -> int:
        return len(self._sinks.get(session_id, {}))

    def attached_sessions(self) -> tuple[str, ...]:
        """Sessions with at least one live sink (module.status fan-out)."""
        return tuple(session_id for session_id, workers in self._sinks.items() if workers)

    # ------------------------------------------------------------------ snapshot
    def snapshot(self, session_id: str, *, quote_v1: bool = False) -> dict[str, Any]:
        """The wire truth for one session, bounded to fit ONE RPC frame.

        `ui/attach` is the only channel that returns history (C-05 has no
        paged-history method), so a snapshot that cannot fit the 65 519-byte
        frame cap makes the session permanently unopenable — not slow, not
        truncated, unopenable. Four things keep it honest:

        * the text travels once: `Message.to_snapshot` elides a text-only
          `parts` list (its exact projection is `content`) and
          `Turn.to_snapshot` elides `user_text` (it is the `content` of the
          turn's user row). Both elisions are DECLARED on the wire in
          `x-vade.dedup` with the rebuild fallback, so nothing is silently
          absent — C-05 1.7.0 still declares both fields, and this is an
          encoding of the snapshot, not a field removal or a version bump;
        * when that is still too much, the OLDEST rows are dropped and the
          caller is told (`truncated`/`omitted`/`truncated_before_seq`);
        * a single row bigger than the whole budget is clipped, never refused
          (`content_truncated` + per-row `truncated`), and every truncated
          attach leaves an audit row;
        * dropping a BLOCKING dialog is never silent: the recoverable `tasks`
          block goes first, BEFORE any message/turn row or approval argument is
          touched, and the frame is re-measured; if approvals/inputs still
          cannot fit they carry `pending_truncated` + `omitted_approvals`/
          `omitted_inputs` and force `truncated=true`.
        """
        session = self._require_session(session_id)
        queue = self._queues.get(session_id)
        pending: list[Any] = []
        #: Rows whose `args` could not be detached from the port. `_clip_one_text`
        #: must never mutate those: the approval's digest decides what runs, and
        #: the port owns the live value. They stay in the snapshot WHOLE and are
        #: counted (`pending_copy_failed`) — keeping a dialog is always better
        #: than silently losing every dialog because one row was too complex.
        protected_args: set[int] = set()
        copy_failed = 0
        if self.approval_port is not None and hasattr(self.approval_port, "pending"):
            try:
                rows = self.approval_port.pending(session_id)
            except Exception:  # pragma: no cover - approval port is C5a's
                rows = []
                log.warning("pending approvals unavailable while snapshotting",
                            extra={"code": None, "msg": f"session={session_id}"})
            # Per-row, not one list comprehension: a single pathological row
            # must not take the whole blocking-state block down with it (that
            # was the P0: one RecursionError -> `except` -> pending=[]).
            for row in rows:
                try:
                    copied, args_copied = self._copy_pending_row(row)
                except Exception:  # pragma: no cover - _copy_pending_row is total
                    copied, args_copied = row, False
                if not args_copied and isinstance(copied, Mapping):
                    protected_args.add(id(copied))
                if not args_copied:
                    copy_failed += 1
                pending.append(copied)
        # RFC-0008 §8.2: a reconnecting client that fell outside the replay
        # window only gets this snapshot, so a pending question MUST be here —
        # otherwise the dialog exists on the phone and not on the desktop.
        pending_inputs: list[dict[str, Any]] = []
        if self.input_port is not None and hasattr(self.input_port, "pending"):
            try:
                pending_inputs = [dict(row) for row in self.input_port.pending(session_id)]
            except Exception:  # pragma: no cover - input port is RFC-0008's
                pending_inputs = []
        queue_state = queue.state() if queue is not None else {"running": None, "pending": []}
        # RFC-0006 §4.2: the assistant text already streamed for the running
        # turn lives ONLY in `turn.delta` events and in the process-local
        # accumulator — never in a message row until the turn finalises. A
        # client that attaches mid-turn used to get the user message and
        # `queue.running`, then only the SECOND half of the deltas, so that
        # answer stayed half-rendered forever (no event ever says "re-snapshot
        # now"). `pending_inputs` solved the same "state only in events" hole.
        running_turn_id = queue_state.get("running")
        running_text = self.partial_text(running_turn_id) if isinstance(running_turn_id, str) else ""
        running_partial = (
            {"turn_id": running_turn_id, "text": running_text, "chars": len(running_text)}
            if isinstance(running_turn_id, str) else None
        )
        snapshot: dict[str, Any] = {
            "from_seq": self.store.last_seq(session_id),
            # f15: `messages[].parts` (text-only rows) and `turns[].user_text`
            # are elided by `to_snapshot()` — the text travels once. The
            # marker is additive, always present and machine-readable so no
            # client has to infer the elided shape from a missing key.
            "x-vade": _dedup_marker(),
            "session": {
                "id": session.id,
                "created_at": session.created_at,
                "title": session.title,
                "state": session.state,
                "seq_counter": session.seq_counter,
                # §5.1: the badge is lit by attach alone; a reconnecting device
                # must not have to call session/model.get first.
                "model": self._model_block(session),
            },
            "messages": [message.to_snapshot(quote_v1=quote_v1) for message in session.messages],
            # RFC-0006 §6.1: the version chain is stored, not a client-side
            # "greyed out" set — a refresh has to show the same thing.
            "turns": [turn.to_snapshot() for turn in session.turns],
            "queue": queue_state,
            "pending_approvals": pending,
            "pending_inputs": pending_inputs,
            # Additive, always present so the shape does not change only when
            # a session happens to be large (C-05 `ui/attach`). The `pending_*`
            # pair is NOT optional padding: an approval blocks its turn until
            # it is answered, so dropping one has to be visible even when no
            # message row was lost (`truncated` covers the aggregate).
            # `pending_truncated` also covers a row kept WHOLE because its args
            # could not be copied: the dialog survived, but the snapshot could
            # not be bounded inside it — say so instead of pretending.
            "pending_truncated": bool(copy_failed),
            "omitted_approvals": 0,
            "omitted_inputs": 0,
            "pending_copy_failed": copy_failed,
            "running_partial": running_partial,
            "truncated": False,
            "omitted": 0,
            "omitted_turns": 0,
            "truncated_before_seq": None,
            "content_truncated": False,
        }
        if self.tasks is not None:
            # RFC-0007 §5.6: `attach()` sends a snapshot *instead of* the events
            # that led here, so a task missing from this dict is a task that
            # vanishes on reconnect (FR-8.59). Omitted when the component is
            # absent — a missing key is the documented "not implemented" signal.
            tasks, truncated = self.tasks.snapshot(session_id)
            snapshot["tasks"] = tasks
            snapshot["tasks_truncated"] = bool(truncated)
            snapshot["omitted_tasks"] = 0
        return self._bound_snapshot(session_id, snapshot, protected_args=protected_args)

    def _reply_bytes(self, session_id: str, snapshot: dict[str, Any]) -> int:
        """Bytes the `ui/attach` reply occupies with this snapshot inside it.

        Measured on the same wrapper `SessionRPC.ui_attach` returns, not on the
        snapshot alone: the frame carries the envelope and `session_id`, and
        `_send_result` refuses the whole reply when the total is over the cap.
        """
        return _wire_size({
            "session_id": session_id,
            "from_seq": snapshot.get("from_seq"),
            "snapshot": snapshot,
        })

    def _bound_snapshot(
        self, session_id: str, snapshot: dict[str, Any], *,
        protected_args: frozenset[int] | set[int] = frozenset(),
    ) -> dict[str, Any]:
        """Trim `snapshot` until it fits one frame; never return a refusal.

        Order matters: the recoverable, non-conversation block (`tasks`) goes
        FIRST; only then are the oldest conversation rows dropped, the largest
        text fields clipped, and — last — the blocking dialogs dropped counted.
        A running turn's partial is the newest text and survives longest; a
        single message may still be larger than the entire budget (RFC-0006 §8
        allows 32 000 code points ≈ 96 KB of CJK), which is the one case where
        clipping is the only answer.
        """
        budget = MAX_REPLY_BYTES - SNAPSHOT_ENVELOPE_RESERVE
        size = self._reply_bytes(session_id, snapshot)
        if size <= budget and not snapshot.get("pending_copy_failed"):
            return snapshot

        # ⓪ Optional blocks go BEFORE any conversation row. `tasks` has its own
        # recovery channel (`task/list`); messages/turns are the conversation
        # and `pending_approvals[].args` is what the approver must see. Dropping
        # the task list only after ①②③ let it eat messages and shrink approval
        # args down to the last 64 characters (f15 review P1-1).
        if size > budget:
            self._drop_tasks(snapshot)
            size = self._reply_bytes(session_id, snapshot)

        # ① Messages, oldest first. Subtractive sizes keep this O(n) for a
        # 1 000-row session instead of re-encoding the snapshot per row. The
        # NEWEST message is never dropped here: a single row may be larger than
        # the whole budget (next step clips it), and losing the most recent
        # context is the worst of the available outcomes.
        messages = snapshot["messages"]
        while len(messages) > 1 and size > budget:
            size -= _wire_size(messages.pop(0)) + 1
            snapshot["omitted"] += 1
        # ② Turns, oldest first. The queue's own tail (queued/running) is at
        # the end of the list, so it is the last thing to go.
        turns = snapshot["turns"]
        while turns and size > budget:
            size -= _wire_size(turns.pop(0)) + 1
            snapshot["omitted_turns"] += 1
        # ③ Clip the largest remaining text fields until the exact size fits.
        # Halving each time bounds this to O(log n) rounds, and `_clip_one_text`
        # refuses once every field is already short, so it cannot spin.
        while True:
            before = self._reply_bytes(session_id, snapshot)
            if before <= budget or not self._clip_one_text(snapshot, protected_args):
                break
            if self._reply_bytes(session_id, snapshot) >= before:
                break  # no progress: never spin on a floor-sized field
        # ④ Last resort: blocking dialogs go before the session does. When they
        # still do not fit they go — counted, flagged and audited
        # (`pending_truncated` + `omitted_approvals`/`omitted_inputs`, and
        # `truncated=true`), never silently.
        if self._reply_bytes(session_id, snapshot) > budget:
            self._drop_pending(snapshot)
            while True:
                before = self._reply_bytes(session_id, snapshot)
                if before <= budget or not self._clip_one_text(snapshot, protected_args):
                    break
                if self._reply_bytes(session_id, snapshot) >= before:
                    break  # no progress: never spin on a floor-sized field
        # ⑤ Absolute floor: no reply the transport will refuse. Reached only by
        # a pathological session (thousands of one-word rows), but "attach is
        # impossible" must not be reachable at all.
        while snapshot["messages"] and self._reply_bytes(session_id, snapshot) > budget:
            snapshot["messages"].pop(0)
            snapshot["omitted"] += 1
        while len(snapshot["turns"]) > 1 and self._reply_bytes(session_id, snapshot) > budget:
            snapshot["turns"].pop(0)
            snapshot["omitted_turns"] += 1
        # ⑥ The floor under ⑤: metadata alone can be over the budget (a turn
        # carrying a 32 000-character tool-call argument). Clearing the optional
        # blocks keeps attach reachable; the counters still describe the loss.
        if self._reply_bytes(session_id, snapshot) > budget:  # pragma: no cover
            snapshot["omitted"] += len(snapshot["messages"])
            snapshot["messages"] = []
            snapshot["omitted_turns"] += len(snapshot["turns"])
            snapshot["turns"] = []
            self._drop_tasks(snapshot)
            self._drop_pending(snapshot)

        if snapshot["omitted"]:
            kept = snapshot["messages"]
            first = kept[0].get("seq") if kept else None
            if isinstance(first, int) and first > 0:
                snapshot["truncated_before_seq"] = first
            else:
                snapshot["truncated_before_seq"] = int(snapshot["from_seq"]) + (0 if kept else 1)
        if (snapshot["omitted"] or snapshot["omitted_turns"] or snapshot["content_truncated"]
                or snapshot["pending_truncated"] or snapshot.get("omitted_tasks")
                or snapshot.get("pending_copy_failed")):
            snapshot["truncated"] = True
            self._audit_snapshot_truncated(session_id, snapshot)
        return snapshot

    #: Bounds for detaching a pending approval's `args` from the port. The
    #: clipper walks to the SAME depth (see `_longest_arg_text`), so every row
    #: that was copied successfully is reachable by `_clip_one_text`: a legal
    #: request at depth 9–64 used to be copied (hence not `protected`) and then
    #: unreachable to the clipper, and step ④ dropped the whole dialog
    #: (f15 review P1-3). The node/char budgets stop a legal-looking but
    #: enormous Mapping. A value past a bound is NOT dropped by the copy: the
    #: row is kept whole and counted, and `protected_args` keeps the clipper
    #: from mutating the live request.
    _ARGS_COPY_MAX_DEPTH = 64
    _ARGS_COPY_MAX_NODES = 50_000
    _ARGS_COPY_MAX_CHARS = 4_000_000

    @classmethod
    def _bounded_copy(
        cls, value: Any, depth: int = 0, state: list[int] | None = None,
    ) -> Any:
        """Copy a JSON-ish approval argument without `deepcopy`'s recursion limit.

        `copy.deepcopy` blows up at ~900 nested objects — a legal 6 KB `args`
        the approval port itself minted — and the old caller turned that
        RecursionError into `pending=[]`: every dialog vanished unflagged
        (f15 review P0-1). This walker is explicit about its bounds and raises
        `_ArgsTooComplex` instead of recursing forever.
        """
        if state is None:
            state = [0, 0]
        state[0] += 1
        if depth > cls._ARGS_COPY_MAX_DEPTH or state[0] > cls._ARGS_COPY_MAX_NODES:
            raise _ArgsTooComplex("approval args exceed the copy bound")
        if isinstance(value, str):
            state[1] += len(value)
            if state[1] > cls._ARGS_COPY_MAX_CHARS:
                raise _ArgsTooComplex("approval args exceed the copy bound")
            return value
        if isinstance(value, (bytes, bytearray)):
            state[1] += len(value)
            if state[1] > cls._ARGS_COPY_MAX_CHARS:
                raise _ArgsTooComplex("approval args exceed the copy bound")
            return value
        if isinstance(value, Mapping):
            return {key: cls._bounded_copy(child, depth + 1, state)
                    for key, child in value.items()}
        if isinstance(value, (list, tuple)):
            copied = [cls._bounded_copy(child, depth + 1, state) for child in value]
            return tuple(copied) if isinstance(value, tuple) else copied
        return value

    @classmethod
    def _copy_pending_row(cls, row: Any) -> tuple[Any, bool]:
        """Detach a pending approval from the port before clipping it.

        `args` is a nested Mapping and the port keeps using it (its digest
        decides the approval), so clipping the shared value would rewrite the
        live request. Returns `(row, args_detached)`: when the copy bound is
        hit the BARE row is returned with `args_detached=False`, and the caller
        keeps the dialog (never drops it) while protecting `args` from clipping.
        """
        if not isinstance(row, Mapping):
            return row, True
        copied = dict(row)
        args = copied.get("args")
        if isinstance(args, (Mapping, list, tuple)):
            try:
                copied["args"] = cls._bounded_copy(args)
            except Exception:
                return copied, False
        return copied, True

    @staticmethod
    def _drop_tasks(snapshot: dict[str, Any]) -> int:
        """Drop `tasks` only when the key exists AND holds rows.

        A core without the task component must never grow a `tasks`/
        `tasks_truncated` pair during bounding — MISSING `tasks` is the
        documented "this core predates RFC-0007" signal — and an already-empty
        list has nothing to lose: `tasks_truncated=true` for it would advertise
        history that never existed.

        Bounding runs this FIRST (before messages/turns/clipping): the task
        list is recoverable through `task/list`, while a dropped message or a
        clipped approval argument is not. A bounding drop also sets
        `tasks_truncated=true` — the same flag `Tasks.snapshot()` uses for
        "older history exists" — and `omitted_tasks` says how many rows are
        gone from THIS snapshot.
        """
        tasks = snapshot.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            return 0
        dropped = len(tasks)
        snapshot["tasks"] = []
        snapshot["tasks_truncated"] = True
        snapshot["omitted_tasks"] = int(snapshot.get("omitted_tasks") or 0) + dropped
        return dropped

    @staticmethod
    def _drop_pending(snapshot: dict[str, Any]) -> tuple[int, int]:
        """Drop the blocking dialogs, counted and flagged — never silently.

        Returns `(approvals, inputs)` dropped. `pending_truncated` is the
        signal a client keys "a dialog may be missing; re-query" off: without
        it a snapshot that lost an approval is byte-for-byte an idle session,
        and the turn behind it only ends by timeout.
        """
        approvals = snapshot.get("pending_approvals") or []
        inputs = snapshot.get("pending_inputs") or []
        dropped_approvals = len(approvals) if isinstance(approvals, list) else 0
        dropped_inputs = len(inputs) if isinstance(inputs, list) else 0
        if not dropped_approvals and not dropped_inputs:
            return 0, 0
        snapshot["pending_approvals"] = []
        snapshot["pending_inputs"] = []
        snapshot["pending_truncated"] = True
        snapshot["omitted_approvals"] = (
            int(snapshot.get("omitted_approvals") or 0) + dropped_approvals)
        snapshot["omitted_inputs"] = (
            int(snapshot.get("omitted_inputs") or 0) + dropped_inputs)
        return dropped_approvals, dropped_inputs

    @staticmethod
    def _set_at(container: Any, path: Sequence[Any], value: str) -> None:
        node = container
        for step in path[:-1]:
            node = node[step]
        node[path[-1]] = value

    @classmethod
    def _longest_arg_text(
        cls, value: Any, path: tuple[Any, ...] = (), depth: int = 0,
    ) -> tuple[tuple[Any, ...], str] | None:
        """The largest string leaf inside a JSON-ish `args` object.

        `pending_approvals[].args` is an arbitrary tool-argument Mapping, not a
        flat string field: one legal 32 000-character `fs__write_file.content`
        used to be invisible to the clipper, blow the frame, and take the whole
        approval with it in step ④.

        The walk uses the SAME depth bound as `_bounded_copy`. Alignment is the
        contract: a row whose `args` was detached successfully is by
        construction within `_ARGS_COPY_MAX_DEPTH`, so every clippable row is
        reachable. A fixed depth of 8 was NOT aligned — a depth-9 `args` was
        copied (so not `protected_args`) and still unreachable, and ④ dropped
        the dialog (f15 review P1-3). Rows the copy could not detach are
        `protected_args` and skipped by the caller anyway.
        """
        if depth > cls._ARGS_COPY_MAX_DEPTH:
            return None
        if isinstance(value, str):
            return path, value
        if isinstance(value, Mapping):
            items: Any = value.items()
        elif isinstance(value, (list, tuple)):
            items = enumerate(value)
        else:
            return None
        best: tuple[tuple[Any, ...], str] | None = None
        for key, child in items:
            found = cls._longest_arg_text(child, path + (key,), depth + 1)
            if found is not None and (best is None or len(found[1]) > len(best[1])):
                best = found
        return best

    def _clip_one_text(
        self, snapshot: dict[str, Any], protected_args: frozenset[int] | set[int] = frozenset(),
    ) -> bool:
        """Shorten the largest text field; False when nothing is left to cut.

        A completed message keeps its HEAD (it is read top-down); a running
        partial keeps its TAIL, so the deltas that arrive after this snapshot
        still land on the end of that bubble instead of leaving a hole in the
        middle. A pending approval's `args` is a nested Mapping — its largest
        string leaf is clipped too, because one 32 000-character write argument
        is a legal request that would otherwise cost the whole dialog. Every
        clipped row is marked (`truncated` / `args_truncated` + omitted counts)
        so it is never mistakable for a short one. Rows in `protected_args`
        share their `args` with the approval port (the copy bound was hit), so
        their args are never touched.
        """
        # (container, path-within-container, original text, row to mark)
        candidates: list[tuple[Any, tuple[Any, ...], str, dict[str, Any]]] = []
        for message in snapshot.get("messages", ()):
            if not isinstance(message, dict):
                continue
            parts = message.get("parts")
            text_parts = [
                (index, part) for index, part in enumerate(parts)
                if isinstance(part, dict) and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            ] if isinstance(parts, list) else []
            long_parts = [(index, part) for index, part in text_parts
                          if len(part["text"]) > 64]
            if long_parts:
                # Clip the parts, never the derived `content`: halving
                # `content` and rebuilding it from untouched parts is a no-op
                # that used to spin forever.
                for index, part in long_parts:
                    candidates.append(
                        (message, ("parts", index, "text"), part["text"], message))
            elif not text_parts and isinstance(message.get("content"), str) \
                    and len(message["content"]) > 64:
                candidates.append((message, ("content",), message["content"], message))
        running = snapshot.get("running_partial")
        if isinstance(running, dict) and len(str(running.get("text") or "")) > 64:
            candidates.append((running, ("text",), str(running["text"]), running))
        for block in ("pending_inputs", "pending_approvals"):
            for row in snapshot.get(block) or ():
                if not isinstance(row, dict):
                    continue
                for key in ("prompt", "detail", "title", "question", "summary"):
                    if isinstance(row.get(key), str) and len(row[key]) > 256:
                        candidates.append((row, (key,), row[key], row))
                if block == "pending_approvals" and id(row) in protected_args:
                    # `args` still belongs to the approval port (copy failed):
                    # a clip here would rewrite the live request the digest
                    # decides on. The row itself is kept, counted by
                    # `pending_copy_failed`.
                    continue
                args = row.get("args")
                if isinstance(args, Mapping):
                    found = self._longest_arg_text(args)
                    if found is not None and len(found[1]) > 64:
                        candidates.append((row, ("args",) + found[0], found[1], row))
        if not candidates:
            return False
        container, path, text, mark = max(candidates, key=lambda item: len(item[2]))
        keep = max(64, len(text) // 2)
        if mark is running:
            # A running partial keeps its tail: the deltas that follow this
            # snapshot append to the end of the bubble, so dropping the tail
            # would leave a hole right where the stream continues.
            container["text"] = text[-keep:]
            container["chars"] = len(container["text"])
            mark["omitted_chars"] = (
                int(mark.get("omitted_chars") or 0) + max(0, len(text) - keep))
        else:
            before_content = len(str(mark.get("content") or ""))
            self._set_at(container, path, text[:keep])
            if path[0] == "args":
                # Keep the dialog able to say WHICH argument was cut; the
                # execution copy is untouched (pending rows are copies).
                mark["args_truncated"] = True
                mark["args_omitted_chars"] = (
                    int(mark.get("args_omitted_chars") or 0) + len(text) - keep)
            elif path[0] == "parts":
                mark["content"] = parts_text(mark["parts"]) or mark.get("content") or ""
                mark["omitted_chars"] = (
                    int(mark.get("omitted_chars") or 0)
                    + max(0, before_content - len(str(mark["content"]))))
            else:
                mark["omitted_chars"] = (
                    int(mark.get("omitted_chars") or 0) + max(0, len(text) - keep))
        mark["truncated"] = True
        snapshot["content_truncated"] = True
        return True

    def _audit_snapshot_truncated(self, session_id: str, snapshot: dict[str, Any]) -> None:
        """A truncated attach is an outcome, not noise: leave a row."""
        approvals = [row for row in (snapshot.get("pending_approvals") or ())
                     if isinstance(row, Mapping)]
        detail = {
            "omitted": snapshot["omitted"],
            "omitted_turns": snapshot["omitted_turns"],
            "truncated_before_seq": snapshot["truncated_before_seq"],
            "content_truncated": snapshot["content_truncated"],
            # A dropped approval blocks its turn: it belongs in the audit row
            # even when no message/turn row was lost.
            "pending_truncated": snapshot["pending_truncated"],
            "omitted_approvals": snapshot["omitted_approvals"],
            "omitted_inputs": snapshot["omitted_inputs"],
            "pending_copy_failed": snapshot.get("pending_copy_failed", 0),
            "omitted_tasks": snapshot.get("omitted_tasks", 0),
            # Security audit: clipping an approval's args must be visible even
            # when the row itself survived (`args_truncated` was row-local).
            "args_truncated": any(row.get("args_truncated") for row in approvals),
            "args_omitted_chars": sum(
                int(row.get("args_omitted_chars") or 0) for row in approvals),
            "bytes": self._reply_bytes(session_id, snapshot),
            "budget": MAX_REPLY_BYTES - SNAPSHOT_ENVELOPE_RESERVE,
        }
        log.warning("attach snapshot truncated", extra={
            "code": None, "msg": f"session={session_id} {detail}"})
        audit = self.audit
        if audit is None:
            return
        try:
            audit.record({
                "kind": "session.snapshot_truncated",
                "status": "ok",
                "session_id": session_id,
                "method": "ui/attach",
                "extra": detail,
            })
        except Exception as exc:  # pragma: no cover - audit must never break attach
            log.error("audit write failed (kind=session.snapshot_truncated): %s", exc,
                      extra={"code": None, "msg": "audit_unavailable"})

    def _model_block(self, session: Session) -> dict[str, Any]:
        if self.models is None:
            return {"model_id": session.model_id,
                    "source": "session" if session.model_id else "none"}
        selection = self.models.resolve(session.model_id)
        return {"model_id": selection.model_id, "source": selection.source}

    # ------------------------------------------------------------------ turns
    def _queue(self, session_id: str) -> TurnQueue:
        q = self._queues.get(session_id)
        if q is None:
            if self._executor is None:
                raise VadeError("UNAVAILABLE", "no turn executor installed")
            q = TurnQueue(
                session_id,
                executor=self._executor,
                emit=self.emit,
                save_turn=self.store.update_turn,
                cancel_hook=self._cancel_hook,
                cancel_clear_hook=self._cancel_clear_hook,
                max_pending=self._max_pending,
                resolve_model=self._resolve_turn_model if self.models is not None else None,
                resolve_effort=self._dequeue_effort if self.models is not None else None,
                pre_terminal_hook=self._turn_ending(session_id),
                partial_provider=self.partial_text,
            )
            self._queues[session_id] = q
        return q

    @staticmethod
    def _overloaded(queue: TurnQueue) -> VadeError:
        """The one `OVERLOADED` refusal for a full queue.

        One message source matters: `data.reason` is what the client keys its
        "wait for a turn to finish" hint off. `_queue_for_new_turn` is the only
        place a manager path can be refused for capacity, and it CLAIMS the
        slot before the caller writes anything — so there is no second refusal
        to keep in sync, and no announced turn can be refused afterwards.
        """
        return VadeError(
            "OVERLOADED",
            f"queue is full ({queue.max_pending} pending turns); wait for a turn to finish",
            data={"reason": "queue_full"},
        )

    def _queue_for_new_turn(self, session_id: str) -> tuple[TurnQueue, int]:
        """Resolve the queue AND claim one pending slot for the turn to come.

        Called BEFORE the first write of `submit`/`regenerate`/`edit_resubmit`,
        and the CLAIM is what makes this refusal authoritative instead of a
        sample: the slot is reserved here and consumed by
        `enqueue(turn, parts, claim=...)`, so nothing that runs in between can
        take it — not even an `emit` that yields to the loop.

        Announcing first and hitting a full queue in `enqueue` is the bug this
        shape exists to kill: `turn.queued` (and, for regenerate/edit,
        `turn.superseded`/`message.edited`) was already durable and broadcast,
        leaving a turn stuck in `queued` for the life of the process — the
        client showed it forever, `regenerate`/`edit` refused with
        `turn_active`, and the idempotent retry handed the same corpse back.
        A `turn.queued` write must never be followed by a capacity refusal, so
        capacity is decided (and taken) before it.

        Every path that does not reach `enqueue` — a failed announcement — must
        hand the claim back with `queue.release(claim)`, or that slot is lost
        for the life of the queue.
        """
        # Last check before the durable claim. Submit can yield while
        # checking usage; a close/delete may have finished in the meantime.
        if self._quiescing or session_id in self._ended or self._require_session(session_id, metadata_only=True).state != "open":
            raise VadeError("READ_ONLY_SESSION", "this session has ended",
                            data={"reason": "session_closed"})
        queue = self._queue(session_id)
        claim = queue.claim()
        if claim is None:
            raise self._overloaded(queue)
        return queue, claim

    async def _enqueue_and_refresh(
        self,
        queue: TurnQueue,
        turn: Turn,
        content: Sequence[Mapping[str, Any]],
        *,
        claim: int,
        pinned: Sequence[str] = (),
        can_start: Callable[[], bool] | None = None,
    ) -> int:
        """Insert the turn, then publish the new queue state — one step.

        The two writes have different failure contracts, and the old shape
        (both at the call site, `enqueue` outside the `try` that guarded the
        announcement) got them wrong in both directions:

          * `enqueue` CONSUMES the claim, so an insert that never happened must
            hand the slot back (`max_pending` would otherwise shrink for the
            life of the queue) and un-pin its blobs (§4.7: pinned files are
            exempt from TTL GC, so an orphan is storage nobody can free);
          * a failed `queue.updated` happens AFTER `turn.queued` is durable and
            broadcast. The turn IS in the queue, so the worker must still start
            — otherwise an announced turn sits in `queued` forever, which is
            exactly the state this claim-before-write shape exists to prevent.

        `BaseException` is caught for the release so a cancelled caller cannot
        take the slot with it; the refresh swallows only `Exception` (a
        cancellation must still propagate).
        """
        try:
            pos = queue.enqueue(turn, content, claim=claim, can_start=can_start)
        except BaseException:
            queue.release(claim)
            self._unpin(pinned)
            raise
        try:
            await self.emit(turn.session_id, "queue.updated", queue.state_payload())
        except Exception as exc:
            queue.ensure_worker()
            log.warning("queue.updated after enqueue failed", extra={
                "code": None, "session_id": turn.session_id,
                "msg": f"turn={turn.id} error={exc}",
            })
            return pos
        queue.ensure_worker()
        return pos

    async def reconcile_restarts(self) -> int:
        """Startup: non-terminal turns from a dead process are `interrupted`.

        The queue lives in memory only, so a row left in `running`/`queued`/
        `waiting_*` by the previous process can never finish: `session/list`
        and every snapshot would advertise a turn that runs forever and the
        version chain would refuse `regenerate`/`edit` with `turn_active`.
        Called once from `install()`, before any client can attach.
        """
        reconcile = getattr(self.store, "reconcile_unfinished_turns", None)
        if not callable(reconcile):
            return 0
        try:
            count = int(reconcile(reason="restart") or 0)  # type: ignore[arg-type]
        except Exception as exc:  # pragma: no cover - startup must not fail here
            log.warning("turn reconcile failed", extra={"code": "INTERNAL", "msg": str(exc)})
            return 0
        if count:
            log.warning("turns left running by a previous process", extra={
                "code": None, "msg": f"reconciled={count} state=interrupted reason=restart",
            })
        return count

    async def submit(
        self,
        session_id: str,
        content: Sequence[Mapping[str, Any]],
        client_msg_id: str,
        *,
        device_id: str | None = None,
        quote_v1: bool = False,
        before_commit: Callable[[], None] | None = None,
        can_start: Callable[[], bool] | None = None,
    ) -> tuple[Turn, int]:
        """Store a user message and queue its turn (RFC-0004 §6.4, in order).

        The ladder is contractual: each step below is one numbered item of §6.4.
        Reordering two of them changes which `data.field` a client sees, and the
        UI keys its highlighting off that pointer — so this function is not the
        place for "while we are here" fixes.
        """
        # 0. The session must exist before anything else can be answered.
        self._require_session(session_id, metadata_only=True)

        # 1. Shape: a non-empty array of at most 20 parts, and a client id.
        if not isinstance(client_msg_id, str) or not client_msg_id.strip():
            raise VadeError(
                "INVALID_ARGUMENT", "client_msg_id is required", data={"field": "client_msg_id"}
            )
        blocks = require_shape(content)
        key = (session_id, client_msg_id)
        lock = self._submitting.get(key)
        if lock is None:
            self._submitting[key] = lock = asyncio.Lock()
        async with lock:
            if before_commit is not None:
                before_commit()  # also guard idempotent replies after waiting
            return await self._submit(
                session_id, blocks, client_msg_id, device_id, quote_v1, before_commit, can_start,
            )

    async def _submit(
        self, session_id: str, blocks: Sequence[Mapping[str, Any]], client_msg_id: str,
        device_id: str | None, quote_v1: bool, before_commit: Callable[[], None] | None,
        can_start: Callable[[], bool] | None,
    ) -> tuple[Turn, int]:
        # 2. Idempotency BEFORE validation. A retry of the same submit must
        #    return the original turn even if a TTL expired or the effective
        #    model changed in between — otherwise the retry "fixes" itself into
        #    a different error and the UI shows a phantom failure. A capacity
        #    refusal never reaches this point: it happens before the first
        #    write, so no turn row exists for a refused `client_msg_id`.
        existing = self.store.find_turn_by_client_msg(session_id, client_msg_id)
        if existing is not None:
            # Idempotent replay of the same submit: same turn, no new queue entry.
            return existing, self._queue(session_id).position(existing.id)

        if self.usage is not None:
            # RFC-0005 §6.4: a new turn is refused when the budget is exceeded
            # and the ledger is trustworthy. Already-queued turns are never
            # retracted (the refusal is for NEW submissions only).
            decision = await self.usage.gate(self._require_session(session_id))
            if before_commit is not None:
                before_commit()
            if not decision.get("allowed", True):
                raise VadeError(
                    decision.get("code") or "BUDGET_EXCEEDED",
                    "the usage budget is exhausted; raise [usage] limits or start a new day",
                    data=decision.get("data"),
                )

        # Text budget: RFC-0006 §8 caps one message at 32,000 code points
        # (unit `codepoints`, not UTF-16 units — 16,500 non-BMP emoji pass).
        # Checked before `normalize` so the refusal carries the exact
        # field-level payload C-05 documents; `normalize` re-applies the same
        # ceiling per part as a second gate.
        check_content_limits(blocks)

        # 3. Part types, required fields, per-turn text budget and part count.
        parts = normalize(blocks, self.limits, quote_v1=quote_v1)
        if parts[0]["type"] == QUOTE:
            parts = (verify_quote(parts[0], self._require_session(session_id)), *parts[1:])

        # 4. Every file_id: shape, exists, visible, owned, unexpired, scanned.
        records = resolve_attachments(self._blob_service(), parts, device_id=device_id)

        # 4b. The blob store owns the metadata: replace the client's declared
        #     mime/name/size/width/height/sha256 with the measured record before
        #     step 5 judges them — otherwise "check the size" checks a number the
        #     client chose. The part type is re-checked against the record here.
        parts = apply_attachment_metadata(parts, records)

        # 5. Static `[attach]` ceilings on the authoritative bytes and pixels.
        #    Per-model caps need RFC-0005 (§9) and are deliberately absent, not
        #    forgotten.
        check_limits(parts, self.limits)

        # 6. At least one part a renderer can draw (a pure-image turn passes).
        user_text = parts_text(parts)
        if not has_renderable(parts):
            raise VadeError(
                "INVALID_ARGUMENT",
                "content has no renderable part",
                data={"field": "content"},
            )

        # 7. Persist: turn row, message (+ its parts), pinned blobs, one emit.
        #    Capacity is CLAIMED before that write: a queue that cannot take
        #    the turn must refuse without leaving a `queued` row behind, and the
        #    claim is what carries that decision past the emit to `enqueue`.
        queue, claim = self._queue_for_new_turn(session_id)
        turn_id = new_id()
        message_id = new_id()
        turn = Turn(
            id=turn_id, session_id=session_id, state=TurnState.QUEUED,
            client_msg_id=client_msg_id, user_text=user_text, guard_pending=can_start is not None,
            root_turn_id=turn_id, parent_turn_id=None, version=1,
            user_message_id=message_id, user_parts=_parts_of(blocks),
        )
        message = Message(
            id=message_id, session_id=session_id, turn_id=turn.id, role="user",
            content=user_text, parts=parts,
        )
        # `_pin` runs INSIDE the try: a pin that raises must give the claim
        # back exactly like a failed emit does. Claiming before the write is
        # what makes `OVERLOADED` authoritative, but a claim dropped on a raise
        # here is never consumed by `enqueue` — it would shrink `max_pending`
        # and keep `is_idle()` False for the life of the queue, which answers
        # `turn_active` to every `session/delete` forever.
        pinned: list[str] = []
        try:
            pinned = self._pin(records, device_id)
            await self.emit(
                session_id, "turn.queued",
                {
                    "turn_id": turn.id, "state": turn.state.value,
                    "client_msg_id": client_msg_id,
                    "root_turn_id": turn.root_id, "version": turn.version,
                    "parent_turn_id": turn.parent_turn_id,
                    "user_message_id": message_id, "reason": REASON_SUBMIT,
                },
                messages=[message],
                # Turn row + user message + event in one transaction: a crash
                # after `turn.queued` must never lose the message it announced.
                turns=[turn],
                **({"_before_append": before_commit} if before_commit is not None else {}),
            )
        except BaseException:
            # The turn never reached the queue, so its claim goes back: a lost
            # claim would shrink `max_pending` for the life of the queue. A
            # message that never landed must also not leave its blobs immortal:
            # pinned blobs are exempt from TTL GC (§4.7), so an orphan here is
            # storage that no future session can free.
            queue.release(claim)
            self._unpin(pinned)
            raise
        pos = await self._enqueue_and_refresh(
            queue, turn, parts, claim=claim, pinned=pinned, can_start=can_start,
        )
        return turn, pos

    # ------------------------------------------------------------------ blobs
    def _blob_service(self) -> Any:
        """Resolve the blob service (or `None`): callable → `BlobApp` → service."""
        blobs = self._blobs
        if callable(blobs):
            blobs = blobs()
        if blobs is None:
            return None
        return getattr(blobs, "service", blobs)

    def _pin(self, records: Sequence[Any], device_id: str | None) -> list[str]:
        """§4.7: pin in the same breath as the message write."""
        service = self._blob_service()
        ids = attachment_ids(records)
        if service is None or not ids:
            return []
        pin = getattr(service, "pin", None)
        if not callable(pin):
            return []
        pinned: Any = pin(ids, device_id=device_id)
        return [str(item) for item in (pinned or [])]

    def _unpin(self, file_ids: Sequence[str]) -> None:
        service = self._blob_service()
        if service is None or not file_ids:
            return
        unpin = getattr(service, "unpin", None)
        if callable(unpin):
            unpin(list(file_ids))

    async def interrupt(self, session_id: str, turn_id: str, *, by: str = "user") -> bool:
        self._require_session(session_id)
        stopped = await self._queue(session_id).interrupt(turn_id, by=by)
        if stopped and self.tasks is not None:
            # RFC-0007 §5.7: stopping a turn cancels its subagents, never its
            # jobs. "Stop thinking for me" is not "cancel that download".
            await self.tasks.cancel_turn(session_id, turn_id, by="parent")
        return stopped

    async def cancel(self, session_id: str, turn_id: str, *, by: str = "user") -> bool:
        self._require_session(session_id)
        return await self._queue(session_id).cancel(turn_id, by=by)

    # ------------------------------------------------------------------ versions
    async def regenerate(
        self,
        session_id: str,
        turn_id: str,
        client_msg_id: str,
    ) -> dict[str, Any]:
        """RFC-0006 §6.2: a NEW turn for the same user message, old one superseded."""
        session = self._require_session(session_id)
        _require_client_msg_id(client_msg_id)
        old = self._find_turn(session, turn_id)

        existing = self.store.find_turn_by_client_msg(session_id, client_msg_id)
        if existing is not None:
            if existing.parent_turn_id != turn_id:
                raise VadeError(
                    "INVALID_ARGUMENT",
                    "client_msg_id is already used by another turn",
                    data={"reason": "client_msg_id_conflict"},
                )
            return self._version_result(session_id, existing)

        if old.state not in TERMINAL_STATES:
            raise VadeError("INVALID_ARGUMENT", "turn is still active",
                            data={"reason": "turn_active", "turn_id": turn_id})
        head = self._head_of(session, old)
        if old.superseded_by is not None:
            raise VadeError("INVALID_ARGUMENT", "turn has already been superseded",
                            data={"reason": "not_head", "head_turn_id": head.id if head else None})
        tail = session.turns[-1] if session.turns else None
        if tail is None or tail.id != old.id:
            raise VadeError("INVALID_ARGUMENT", "only the tail of the session can be regenerated",
                            data={"reason": "not_tail",
                                  "head_turn_id": tail.id if tail is not None else None})

        user_message = self._user_message_of(session, old)
        if user_message is None:
            raise VadeError("INVALID_ARGUMENT", "turn has no user message to rebuild from")
        if old.user_parts:
            # RFC-0006 §6.2: RFC-0004 parts are not landed, so an attachment
            # reference cannot be rebuilt (`text` is all a turn stores). The
            # old code rebuilt the text and silently dropped the rest; refuse
            # before any row/event is written instead.
            raise VadeError(
                "UNSUPPORTED",
                "turn has non-text content parts that cannot be rebuilt yet",
                data={"capability": "parts", "turn_id": old.id,
                      "parts": list(old.user_parts)},
            )

        # Capacity is CLAIMED before `turn.superseded` is persisted: a queue
        # that is ALREADY full is refused here, so the old turn never points at
        # a version that was not even announced. The claim (not a bare
        # `has_capacity()` sample) is what carries that decision past the emit
        # to `enqueue`, so no concurrent submit can take the slot in between.
        queue, claim = self._queue_for_new_turn(session_id)
        new_turn_id = new_id()
        new_turn = Turn(
            id=new_turn_id, session_id=session_id, state=TurnState.QUEUED,
            client_msg_id=client_msg_id, user_text=user_message.content,
            root_turn_id=old.root_id, parent_turn_id=old.id,
            version=(old.version or 1) + 1, user_message_id=user_message.id,
        )
        superseded = replace(old, superseded_by=new_turn_id,
                             superseded_reason=REASON_REGENERATE)
        try:
            await self.emit_batch(
                session_id,
                [
                    ("turn.superseded", {
                        "turn_id": old.id, "superseded_by": new_turn_id,
                        "reason": REASON_REGENERATE, "root_turn_id": old.root_id,
                        "version": new_turn.version,
                    }),
                    ("turn.queued", self._queued_payload(new_turn, REASON_REGENERATE)),
                ],
                turns=[superseded, new_turn],
            )
        except BaseException:
            # `turn.superseded` never landed, so the queue slot must not stay
            # claimed for a version that was never announced.
            queue.release(claim)
            raise
        pos = await self._enqueue_and_refresh(
            queue, new_turn, user_message.wire_parts(),
            claim=claim,
        )
        return {
            "turn_id": new_turn_id, "root_turn_id": old.root_id,
            "version": new_turn.version, "supersedes_turn_id": old.id,
            "queue_pos": pos,
        }

    async def edit_resubmit(
        self,
        session_id: str,
        message_id: str,
        content: Sequence[Mapping[str, Any]],
        client_msg_id: str,
    ) -> dict[str, Any]:
        """RFC-0006 §6.3: a NEW user message; the old one is pointed at, never edited."""
        session = self._require_session(session_id)
        _require_client_msg_id(client_msg_id)
        if not isinstance(content, (list, tuple)):
            raise VadeError("INVALID_ARGUMENT", "content must be an array of blocks")
        blocks = tuple(dict(block) for block in content)
        if any(block.get("type") == QUOTE for block in blocks):
            raise VadeError("INVALID_ARGUMENT", "editing cannot replace a quote", data={"field": "content"})
        check_content_limits(blocks)
        new_text = _text_of(blocks)
        if not new_text.strip():
            raise VadeError("INVALID_ARGUMENT", "content has no text block")

        message = next((m for m in session.messages if m.id == message_id), None)
        if message is None:
            raise VadeError("NOT_FOUND", f"message {message_id!r} does not exist")
        if message.role != "user":
            raise VadeError("INVALID_ARGUMENT", "only user messages can be edited")
        born_in = self._find_turn(session, message.turn_id) if message.turn_id else None
        if born_in is None:
            raise VadeError("NOT_FOUND", "message does not belong to a turn")
        # RFC-0006 §6.3 + §6.2: `regenerate` reuses the user message but leaves
        # its `turn_id` pointing at v1, so the turn an edit actually replaces is
        # the head of that message's version chain. Reading `message.turn_id`
        # directly made every edit after a regenerate fail `not_head` and the
        # edit capability dead on a version chain.
        old_turn = self._head_of(session, born_in)
        if old_turn is None:  # pragma: no cover - a chain always has one head
            raise VadeError("INVALID_ARGUMENT", "turn has no live head",
                            data={"reason": "not_head", "head_turn_id": None})

        existing = self.store.find_turn_by_client_msg(session_id, client_msg_id)
        if existing is not None:
            # Idempotency keys on the user-message chain (one root per message,
            # unchanged by regenerate/edit), not on the head row: after a
            # successful edit the head IS the turn this id created, and a retry
            # must return it instead of `client_msg_id_conflict`.
            if existing.root_id != born_in.root_id:
                raise VadeError(
                    "INVALID_ARGUMENT",
                    "client_msg_id is already used by another turn",
                    data={"reason": "client_msg_id_conflict"},
                )
            return self._version_result(session_id, existing)

        if message.superseded_by is not None:
            raise VadeError("INVALID_ARGUMENT", "message has already been superseded",
                            data={"reason": "already_superseded",
                                  "superseded_by": message.superseded_by})
        users = [m for m in session.messages if m.role == "user"]
        if not users or users[-1].id != message_id:
            raise VadeError("INVALID_ARGUMENT", "only the last user message can be edited",
                            data={"reason": "not_tail",
                                  "head_turn_id": old_turn.id})
        if old_turn.state not in TERMINAL_STATES:
            raise VadeError("INVALID_ARGUMENT", "turn is still active",
                            data={"reason": "turn_active", "turn_id": old_turn.id})
        if old_turn.superseded_by is not None:
            raise VadeError("INVALID_ARGUMENT", "turn has already been superseded",
                            data={"reason": "not_head", "head_turn_id": old_turn.superseded_by})

        # A text edit preserves the original quoted snapshot; it cannot
        # swap its id/body or silently discard attachments. The event remains
        # text-only: a fresh attach is authoritative for structured parts.
        edition_parts: tuple[dict[str, Any], ...] = ()
        if message.parts and message.parts[0].get("type") == QUOTE:
            if old_turn.user_parts or any(b.get("type") != "text" for b in blocks):
                raise VadeError("UNSUPPORTED", "only text replies to quotes can be edited")
            edition_parts = normalize((message.parts[0], *blocks), self.limits, quote_v1=True)
            blocks = edition_parts

        # Capacity is CLAIMED before `message.edited`/`turn.superseded` are
        # persisted: a queue that is ALREADY full is refused here, so the old
        # message and turn are never tombstoned for a version that was not even
        # announced. The claim is what carries that decision past the emit to
        # `enqueue`, so no concurrent submit can take the slot in between.
        queue, claim = self._queue_for_new_turn(session_id)
        new_message_id = new_id()
        new_turn_id = new_id()
        edition = Message(
            id=new_message_id, session_id=session_id, turn_id=new_turn_id,
            role="user", content=new_text, parts=edition_parts,
        )
        new_turn = Turn(
            id=new_turn_id, session_id=session_id, state=TurnState.QUEUED,
            client_msg_id=client_msg_id, user_text=edition.content,
            root_turn_id=old_turn.root_id, parent_turn_id=old_turn.id,
            version=(old_turn.version or 1) + 1, user_message_id=new_message_id,
            user_parts=_parts_of(blocks),
        )
        superseded = replace(old_turn, superseded_by=new_turn_id,
                             superseded_reason=REASON_EDIT)
        try:
            await self.emit_batch(
                session_id,
                [
                    ("message.edited", {
                        "message_id": message_id, "session_id": session_id,
                        "superseded_by_message_id": new_message_id,
                        "new_turn_id": new_turn_id, "text": new_text,
                        "edited_at": now_ms(),
                    }),
                    ("turn.superseded", {
                        "turn_id": old_turn.id, "superseded_by": new_turn_id,
                        "reason": REASON_EDIT, "root_turn_id": old_turn.root_id,
                        "version": new_turn.version,
                    }),
                    ("turn.queued", self._queued_payload(new_turn, REASON_EDIT)),
                ],
                messages=[edition],
                turns=[superseded, new_turn],
                message_updates=[(message_id, new_message_id)],
            )
        except BaseException:
            # Neither the edition nor the supersede landed, so the slot goes
            # back instead of shrinking `max_pending` for the queue's life.
            queue.release(claim)
            raise
        pos = await self._enqueue_and_refresh(queue, new_turn, blocks, claim=claim)
        return {
            "turn_id": new_turn_id, "message_id": new_message_id,
            "supersedes_turn_id": old_turn.id, "root_turn_id": old_turn.root_id,
            "version": new_turn.version, "queue_pos": pos,
        }

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _queued_payload(turn: Turn, reason: str) -> dict[str, Any]:
        return {
            "turn_id": turn.id, "state": turn.state.value,
            "client_msg_id": turn.client_msg_id,
            "root_turn_id": turn.root_id, "version": turn.version,
            "parent_turn_id": turn.parent_turn_id,
            "user_message_id": turn.user_message_id, "reason": reason,
        }

    def _version_result(self, session_id: str, turn: Turn) -> dict[str, Any]:
        return {
            "turn_id": turn.id, "root_turn_id": turn.root_id,
            "version": turn.version or 1, "supersedes_turn_id": turn.parent_turn_id,
            "queue_pos": self._queue(session_id).position(turn.id),
        }

    @staticmethod
    def _find_turn(session: Session, turn_id: Any) -> Turn:
        if not isinstance(turn_id, str) or not turn_id:
            raise VadeError("INVALID_ARGUMENT", "turn_id is required")
        for turn in session.turns:
            if turn.id == turn_id:
                return turn
        raise VadeError("NOT_FOUND", f"turn {turn_id!r} does not exist")

    @staticmethod
    def _head_of(session: Session, turn: Turn) -> Turn | None:
        for candidate in session.turns:
            if candidate.root_id == turn.root_id and candidate.superseded_by is None:
                return candidate
        return None

    @staticmethod
    def _user_message_of(session: Session, turn: Turn) -> Message | None:
        if turn.user_message_id:
            for message in session.messages:
                if message.id == turn.user_message_id:
                    return message
        for message in session.messages:
            if message.role == "user" and message.turn_id == turn.id:
                return message
        return None

    # ------------------------------------------------------------------ misc
    def queue_state(self, session_id: str) -> dict[str, Any]:
        q = self._queues.get(session_id)
        return q.state() if q is not None else {"running": None, "pending": []}

    async def mark_state(
        self, session_id: str, turn_id: str, state: TurnState | str,
    ) -> bool:
        """Forward the queue's verdict for a blocking-state move.

        `state` is accepted as the enum or as its wire string: the RFC-0008
        input channel calls the state hook with `"waiting_input"` while the
        approval path passes `TurnState.WAITING_APPROVAL`, and both must land.

        The bool is returned, not swallowed: callers ask "did the turn actually
        move?" (a dialog that opened on a turn which was interrupted a tick
        earlier must not report success). `False` also covers a session with no
        live queue — nothing is running, so nothing moved.
        """
        q = self._queues.get(session_id)
        if q is None:
            return False
        return bool(await q.mark_state(turn_id, state))

    def turn_state(self, session_id: str, turn_id: str) -> str | None:
        """Live state of one turn for RFC-0008's single-slot gate (S2/S3/S6).

        The queue knows running and queued turns; a finished turn is no longer in
        it, so the persisted row answers "this turn is terminal" (S6) instead of
        the probe going silent and letting a late request reopen a closed turn.
        """
        q = self._queues.get(session_id)
        if q is not None:
            state = q.state_of(turn_id)
            if state is not None:
                return state
        session = self.store.load(session_id)
        if session is not None:
            for turn in session.turns:
                if turn.id == turn_id:
                    return turn.state.value
        return None

    def _turn_ending(self, session_id: str) -> Any:
        """RFC-0008 S5 + RFC-0012 §7.3: everything that must happen BEFORE a
        turn's terminal event is written, chained in one place.

        The queue calls this with `(turn_id, state)`; the session id is bound
        here because the queue is per-session. Order is contractual: the
        RFC-0008 input dialog closes first, then every approval still pending on
        this turn is denied, then every unfinished subagent run of the ending
        turn is cancelled — so `subagent.result(cancelled)` rows land before
        `turn.completed` / `turn.failed` / `turn.interrupted` / `turn.cancelled`,
        and a client never sees a finished parent with a running child or an
        open dialog. The subagents component is duck-typed (`log.subagents`,
        set by `vade.subagents.install()`): a core without that component
        still ends turns exactly as before. Errors must not block
        finalization — `_finalize` already guards the whole hook.
        """

        async def hook(turn_id: str, state: TurnState, reason: str | None = None) -> None:
            await self._input_pre_terminal(turn_id, state, reason)
            # C-06: no `turn.*` may follow the terminal event, and a dialog left
            # open behind it can never be closed (the tool call is gone; only a
            # 60s deadline would reap it). Publish the deny here, while the
            # tombstone still accepts the event.
            await self._approval_pre_terminal(session_id, turn_id, state, reason)
            runs: Any = getattr(self, "subagents", None)
            sweep: Any = getattr(runs, "cancel_for_turn", None)
            if callable(sweep):
                await sweep(session_id, turn_id)

        return hook

    async def _input_pre_terminal(
        self, turn_id: str, state: TurnState, reason: str | None = None,
    ) -> None:
        """RFC-0008 S5: close pending inputs before the terminal event is written.

        `TurnQueue._finalize` awaits this first, so a dialog is never left open
        behind a `turn.interrupted` (after which C-06 forbids any turn event).
        """
        port: Any = self.input_port
        resolver: Any = getattr(port, "resolve_turn", None)
        if not callable(resolver):
            return
        if reason == "shutdown":
            # RFC-0008 close-order table: a session going away closes its dialogs
            # as `session_closed`, not as an ordinary turn interrupt.
            reason, target = "session_closed", "interrupted"
        elif state is TurnState.INTERRUPTED:
            reason, target = "turn_interrupted", "interrupted"
        elif state is TurnState.CANCELLED:
            reason, target = "session_closed", "interrupted"
        else:
            # A turn cannot legitimately finish while a question is open; if it
            # does (a crashed executor path), close the dialog rather than strand it.
            reason, target = "superseded", state.value
        await resolver(turn_id, reason=reason, state=target)

    async def _approval_pre_terminal(
        self, session_id: str, turn_id: str, state: TurnState,
        reason: str | None = None,
    ) -> None:
        """Close every approval dialog still open on a turn that is ending.

        The approval table is C5a's and in memory only; nothing in it is keyed
        to the turn's end. A stopped turn therefore left its
        `turn.approval_required` card on every attached device with no signal
        that would ever close it — the tool call is gone, and the other devices
        only learn about a decision through `turn.approval_resolved`.

        One `{decision: deny, state: interrupted}` per still-pending request is
        the only honest and contract-legal close: the turn stopped, nobody
        approved, so the call did not run. `by: "system"` says the channel
        decided, not a person (a device answering after this event is refused
        by the tombstone instead of reopening a closed turn).

        Announcing and dequeuing are ONE step: `close_turn` pops the rows (and
        wakes any waiter with a denial) under the approval manager's lock,
        then hands them back for the event. Emitting without dequeuing — the
        old behaviour — closed the dialogs while `pending_requests()` and the
        session snapshot kept advertising a request nobody could answer, so a
        reconnecting client re-opened a card for a dead turn.
        """
        port: Any = self.approval_port
        target = (
            "interrupted"
            if state in (TurnState.INTERRUPTED, TurnState.CANCELLED)
            else state.value
        )
        if state is TurnState.INTERRUPTED:
            reason = "turn_interrupted"
        elif state is TurnState.CANCELLED:
            reason = "session_closed"
        else:
            reason = "turn_ended"

        rows: list[Mapping[str, Any]] | None = None
        closer: Any = getattr(port, "close_turn", None)
        if callable(closer):
            try:
                closed = closer(session_id, turn_id, reason=reason)
                if inspect.isawaitable(closed):
                    closed = await closed
                if closed is not None:
                    rows = [row for row in closed if isinstance(row, Mapping)]
            except Exception:  # pragma: no cover - approval port is C5a's
                rows = None
        if rows is None:
            # A port without a turn-end closer (an older/fake implementation):
            # announce-only, exactly as before. It cannot be dequeued here —
            # the session layer must not reach into the manager's table.
            lister: Any = getattr(port, "pending", None)
            if not callable(lister):
                return
            try:
                rows = [row for row in lister(session_id) if isinstance(row, Mapping)]
            except Exception:  # pragma: no cover - approval port is C5a's
                return

        for row in rows:
            if row.get("turn_id") != turn_id:
                continue
            request_id = row.get("request_id")
            if not isinstance(request_id, str) or not request_id:
                continue
            payload: dict[str, Any] = {
                "turn_id": turn_id, "request_id": request_id,
                "decision": "deny", "by": "system", "scope": "once",
                "state": target, "session_id": session_id,
            }
            # RFC-0007 §7.1: a device that missed the prompt still closes the
            # right card only if the resolution names the same task.
            for key in ("task_id", "task_name", "depth"):
                if key in row:
                    payload[key] = row[key]
            await self.emit(session_id, "turn.approval_resolved", payload)

    async def wait_idle(self, session_id: str, timeout: float = 5.0) -> None:
        q = self._queues.get(session_id)
        if q is not None:
            await asyncio.wait_for(q.drain(), timeout)

    async def quiesce(self) -> None:
        """Finish active queues and emit closing beats while transports live.

        A process stop ends the runtime, not the user's persistent history.
        Only an explicit session/close permanently changes the stored state.
        """
        if self._quiescing:
            return
        self._quiescing = True
        session_ids = list(dict.fromkeys([*self._queues, *self._sinks]))
        for q in list(self._queues.values()):
            await q.shutdown()
        for session_id in session_ids:
            if session_id in self._ended:
                continue
            session = self.get_session(session_id)
            if session is not None and session.state == "open":
                await self._end_session(session_id)

    async def close(self) -> None:
        """End every turn and session this process owns, then stop the machinery.

        Order is contractual and each step needs the one before it alive:
          1. `queue.shutdown()` — every running/queued turn gets its terminal
             `turn.interrupted{by: system, data.reason: shutdown}` while the
             store, the sink workers and the seq bus are still up. A client that
             received `session.closed` before this could never learn its turn
             ended: the queue was only cancelled, so the row stayed
             `running`/`queued` and the terminal event was never written.
             (`_finalize` is the sole terminal writer, so a turn that was
             interrupted a moment earlier is refused, not written twice.)
          2. `app.on_session_end` hooks — C3d's `session.closed` beat and C5a's
             grant cleanup. The beat reads the transcript from the store and
             emits onto the seq bus, so it must run while the store is open and
             the sinks are still attached — and AFTER step 1, so its `seq_to`
             covers the terminal events it now describes.
          3. the RFC-0008 dialog closer — `turn.input_resolved{session_closed}`
             has to reach the devices before their socket goes away.
          4. `detach()` — stop the sink workers, drop the connections.
          5. the store — last, it is what everything above wrote through.

        Idempotent: a transport teardown racing `App.shutdown` must not
        re-publish `session.closed` or close the store twice.
        """
        if self._closed:
            return
        self._closed = True
        await self.quiesce()
        for session_id in list(self._sinks):
            await self.detach(session_id)
        # The store goes last, it is what everything above wrote through. Its
        # `aclose()` runs the closing WAL checkpoint on a worker thread: a
        # `TRUNCATE` is a page copy proportional to the WAL, and this coroutine
        # is still the shutdown path (the transport, the audit writer and the
        # process exit all wait on it). A store without `aclose` is closed on a
        # thread too — same reason.
        aclose = getattr(self.store, "aclose", None)
        if callable(aclose):
            result = aclose()
            if inspect.isawaitable(result):
                await result
        else:
            close = getattr(self.store, "close", None)
            if callable(close):
                await asyncio.to_thread(close)

    async def _end_session(self, session_id: str) -> None:
        """Fire the end beat + close the dialogs of one session, exactly once.

        `_ended` is checked BEFORE the hooks run so a hook that re-enters
        (`session.closed` delivering into a handler that calls back) cannot
        publish the beat twice; `delete_session` drops the id from the set
        because that session's end belongs to the delete, not to shutdown.
        """
        if session_id in self._ended:
            return
        self._ended.add(session_id)
        for hook in list(self._session_end_hooks):
            try:
                result = hook(session_id)
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # pragma: no cover - closing must not raise
                log.warning("session end hook failed", extra={
                    "code": "INTERNAL", "session_id": session_id, "msg": str(exc),
                })
        closer: Any = getattr(self.input_port, "on_session_end", None)
        if not callable(closer):
            return
        try:
            result = closer(session_id)
            if inspect.isawaitable(result):
                await result
        except Exception:  # pragma: no cover - closing must not raise
            pass


def _require_client_msg_id(client_msg_id: Any) -> None:
    if not isinstance(client_msg_id, str) or not client_msg_id:
        raise VadeError("INVALID_ARGUMENT", "client_msg_id is required")


def _text_of(blocks: Sequence[Mapping[str, Any]]) -> str:
    return content_text(blocks)


def _parts_of(blocks: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    """Non-text content part types on a user message (RFC-0006 §6.2).

    Only `text` becomes a stored `Message`, so the *types* of everything else
    are remembered on the turn row: `regenerate` must refuse a turn whose
    attachments it cannot rebuild rather than silently dropping them.
    """
    seen: list[str] = []
    for block in blocks:
        kind = str(block.get("type", "text"))
        # A quote is reconstructible from the immutable message itself.
        # This list only tracks parts that block regeneration (attachments).
        if kind not in ("text", QUOTE) and kind not in seen:
            seen.append(kind)
    return tuple(seen)
