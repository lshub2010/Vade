"""`task/*` RPC surface (RFC-0007 §6, appended to C-05).

Same shape as `session/rpc.py`: `async handler(connection, params)` returning a
plain dict, `VadeError` for refusals. `install()` in this package merges these
four names into `app.session_handlers`, which is the one place the dispatcher
looks — a second table would be a second entry point to keep in sync.

Read-only is decided **here**, not by hiding a button: §6.5 allows `task/list`
and `task/log_tail` on an explicitly read-only session and refuses
`task/cancel` / `subagent/message` with `READ_ONLY_SESSION`.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Mapping
from uuid import uuid4

from ..errors import VadeError
from ..session.workspaces import live_owner, require_proof
from .models import Task, TaskState

__all__ = ["TaskRPC"]

_WAIT_DEFAULT_MS = 10000
_REASON_MAX = 200
_TEXT_MAX = 2000


def _read_only(connection: Any) -> bool:
    """Only an *explicitly* read-only session is refused (AMEND-22 #14 / D76)."""
    return bool(getattr(connection, "read_only", False))


class TaskRPC:
    def __init__(self, registry: Any, *, session_log: Any = None) -> None:
        self.registry = registry
        self._sessions = session_log

    def handlers(self) -> dict[str, Callable[[Any, Mapping[str, Any]], Awaitable[Any]]]:
        return {
            "task/list": self.task_list,
            "task/log_tail": self.task_log_tail,
            "task/cancel": self.task_cancel,
            "subagent/message": self.subagent_message,
        }

    # ------------------------------------------------------------- task/list
    async def task_list(self, connection: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        session_id = params.get("session_id")
        if session_id is not None and not isinstance(session_id, str):
            raise VadeError(
                "INVALID_ARGUMENT", "session_id must be a string or null",
                data={"field": "session_id"},
            )
        kinds = params.get("kinds")
        states = params.get("states")
        limit = params.get("limit")
        cursor = params.get("cursor")
        if cursor is not None and not isinstance(cursor, str):
            raise VadeError(
                "INVALID_ARGUMENT", "cursor must be a string or null",
                data={"field": "cursor"},
            )
        return self.registry.list_tasks(
            session_id=session_id,
            kinds=kinds,
            states=states,
            limit=limit,
            cursor=cursor,
        )

    # --------------------------------------------------------- task/log_tail
    async def task_log_tail(self, connection: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        task_id = self._task_id(params)
        follow = params.get("follow", False)
        if not isinstance(follow, bool):
            raise VadeError(
                "INVALID_ARGUMENT", "follow must be a boolean", data={"field": "follow"}
            )
        cursor = params.get("cursor")
        if cursor is not None and not isinstance(cursor, str):
            raise VadeError(
                "INVALID_ARGUMENT", "cursor must be a string or null",
                data={"field": "cursor"},
            )
        return await self.registry.log_tail(
            task_id,
            lines=params.get("lines"),
            max_bytes=params.get("max_bytes"),
            cursor=cursor,
            follow=follow,
            wait_ms=params.get("wait_ms", _WAIT_DEFAULT_MS),
        )

    # ------------------------------------------------------------ task/cancel
    async def task_cancel(self, connection: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        if _read_only(connection):
            raise VadeError(
                "READ_ONLY_SESSION", "this session is read-only; task/cancel is a write"
            )
        task_id = self._task_id(params)
        reason = params.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise VadeError(
                "INVALID_ARGUMENT", "reason must be a string", data={"field": "reason"}
            )
        if isinstance(reason, str) and len(reason) > _REASON_MAX:
            raise VadeError(
                "INVALID_ARGUMENT", f"reason must be <= {_REASON_MAX} characters",
                data={"field": "reason"},
            )
        task = await self.registry.cancel(task_id, reason=reason, by=self._who(connection))
        return {"ok": True, "state": task.state.value, "forced": bool(task.forced)}

    # ------------------------------------------------------- subagent/message
    async def subagent_message(self, connection: Any, params: Mapping[str, Any]) -> dict[str, Any]:
        if _read_only(connection):
            raise VadeError(
                "READ_ONLY_SESSION", "this session is read-only; subagent/message is a write"
            )
        task_id = self._task_id(params)
        text = params.get("text")
        if not isinstance(text, str) or not 1 <= len(text) <= _TEXT_MAX:
            raise VadeError(
                "INVALID_ARGUMENT", f"text must be 1..{_TEXT_MAX} characters",
                data={"field": "text"},
            )
        if self._sessions is None or not self.registry.limits.subagent_message:
            return await self.registry.message(task_id, text)

        # Capture the caller on this request only. A registry-wide closure would
        # let a second connection replace the first writer while it was waiting.
        owner = live_owner(connection)
        require_proof(connection, params)

        async def enqueue(task: Task, body: str) -> str:
            parent, target = task.session_id, task.child_session_id

            # Retain only the task binding after commit. A late worker status
            # can overwrite CANCELLING while the cancel token is still set.
            def can_start() -> bool:
                current = self.registry.get(task_id)
                return (current is not None and current.session_id == parent
                        and current.child_session_id == target and not current.is_terminal
                        and current.state is not TaskState.CANCELLING
                        and self.registry.cancel_token(task_id) is None)

            def check() -> None:
                if _read_only(connection) or live_owner(connection) != owner:
                    raise VadeError("READ_ONLY_SESSION", "the requesting device is no longer writable")
                require_proof(connection, params)
                if not target or target == parent or not can_start():
                    raise VadeError("INVALID_ARGUMENT", "the subagent is no longer active")
                for sid in (parent, target):
                    session = self._sessions.session_metadata(sid)
                    if session is None or session.state != "open":
                        raise VadeError("NOT_FOUND", "the conversation is unavailable")

            check()
            # SessionLog owns validation, budget checks, queue limits and events.
            # No redirect by a caller-supplied child id and no in-turn steering.
            turn, _ = await self._sessions.submit(
                target, [{"type": "text", "text": body}], uuid4().hex,
                device_id=owner, before_commit=check, can_start=can_start,
            )
            return turn.id

        return await self.registry.message(task_id, text, enqueue=enqueue)

    # --------------------------------------------------------------- helpers
    @staticmethod
    def _task_id(params: Mapping[str, Any]) -> str:
        task_id = params.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise VadeError(
                "INVALID_ARGUMENT", "task_id is required", data={"field": "task_id"}
            )
        return task_id

    @staticmethod
    def _who(connection: Any) -> str:
        return str(
            getattr(connection, "device_id", None)
            or getattr(connection, "connection_id", "user")
        )
