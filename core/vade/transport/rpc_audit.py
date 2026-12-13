"""FR-10.1: one metadata-only row per data-plane RPC, not per stream delta.

The encryption/session code cannot depend on the admin/audit implementation.
Only `record(event)` crosses that boundary. Nothing here records a payload, a
caller-chosen id, a free-form key, an exception message, or a response body.
Even hashing the entire payload would be an oracle for short user answers.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any, Mapping

from ..errors import ERROR_CODES, VadeError
from ..logging import get_logger

_log = get_logger("vade.transport.rpc_audit")
# Untrusted method names can themselves contain credentials. Use exactly C-05,
# not a punctuation-based "looks like a method" test.
_DIRECTIONS = json.loads(
    (Path(__file__).resolve().parents[3] / "schema" / "rpc.json").read_text(encoding="utf-8")
)["directions"]
_METHODS = frozenset(name for methods in _DIRECTIONS.values() for name in methods)
_INTERNAL_ID = re.compile(r"[0-9a-f]{32}")


class RpcTrace:
    """Lifetime ends at a reply, notification enqueue, refusal or exception."""

    def __init__(self, connection: Any, message: Mapping[str, Any], *, inbound: bool) -> None:
        self.connection = connection
        self.inbound = inbound
        method = message.get("method")
        self.method = method if isinstance(method, str) and method in _METHODS else "unknown"
        self.notification = message.get("id") is None
        self.started = time.perf_counter()
        self.code: str | None = None
        self.result: Any = None
        self.params = message.get("params")

    def __enter__(self) -> RpcTrace:
        return self

    def __exit__(self, _type: Any, exc: BaseException | None, _tb: Any) -> None:
        audit = self.connection.audit
        if audit is None:
            return
        try:
            self._record(audit, exc)
        except Exception:
            # A failed observation must not change an RPC result or replace a
            # cancellation with an unrelated audit exception. No exc_info:
            # even the sink's error text could include user data.
            _log.warning("RPC audit unavailable", extra={"code": None, "msg": "rpc_audit_failed"})

    def _record(self, audit: Any, exc: BaseException | None) -> None:
        params = self.params if isinstance(self.params, Mapping) else {}
        result = self.result if isinstance(self.result, Mapping) else {}
        code = self.code
        status = "ok"
        if isinstance(exc, asyncio.CancelledError):
            status = "cancelled"
        elif isinstance(exc, TimeoutError):
            code = "TIMEOUT"
        elif isinstance(exc, VadeError):
            code = exc.code
        elif exc is not None:
            code = "INTERNAL"
        elif not self.inbound and self.method == "tools/call" and result.get("ok") is False:
            error = result.get("error")
            code = error.get("code") if isinstance(error, Mapping) else "INTERNAL"
            code = code or "INTERNAL"
        if code is not None:
            status = "error"
            if not isinstance(code, str) or code not in ERROR_CODES:
                code = "INTERNAL"
        summary = {"fields": len(params)}
        if isinstance(params.get("content"), list):
            summary["parts"] = len(params["content"])
        if isinstance(params.get("args"), Mapping):
            summary["arguments"] = len(params["args"])
        conn = self.connection
        module, instance = conn.registered_node or (None, None)
        extra = {
            "direction": "in" if self.inbound else "out",
            "notification": self.notification,
            "e2e": not conn.browser_session and conn.crypto is not None,
            "channel": "browser" if conn.browser_session else "module" if module else "native",
        }
        event: dict[str, Any] = {
            "kind": "rpc", "method": self.method, "status": status, "code": code,
            "module_id": module, "instance_id": instance, "extra": extra,
            "duration_ms": max(0, int((time.perf_counter() - self.started) * 1000)),
            "args_redacted": summary,
        }
        if status == "ok" and self.inbound and self.method in {
            "ui/submit", "ui/attach", "turn/regenerate", "message/edit_resubmit",
        }:
            # Correlate only ids the core just resolved or minted, never one
            # supplied to a failed lookup (or a client_msg_id / JSON-RPC id).
            for key, value in (("session_id", result.get("session_id") or params.get("session_id")),
                               ("turn_id", result.get("turn_id"))):
                if isinstance(value, str) and _INTERNAL_ID.fullmatch(value):
                    event[key] = value
        audit.record(event)
