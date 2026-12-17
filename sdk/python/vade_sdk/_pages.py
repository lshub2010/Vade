"""C-19 reader envelopes. Core still owns validation of the page tree and access."""
from __future__ import annotations

import hashlib
import inspect
import json
import re
from typing import Any, Callable, Mapping, Sequence

from .errors import ToolError


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
                      sort_keys=True).encode("utf-8")


def _bound(value: Any) -> bool:
    if isinstance(value, dict):
        return any((key in ("bind", "data_ref") and isinstance(item, str)
                    and (item == "page.state" or item.startswith("page.state.")))
                   or _bound(item) for key, item in value.items())
    if isinstance(value, list):
        return any(_bound(item) for item in value)
    return False


def _static(page: Mapping[str, Any], schema: Mapping[str, Any]) -> bool:
    # Do not mask missing dynamic data with a successful empty snapshot.
    # A reference is opaque here; no speculative page/get call or state cache.
    if "ref" in schema or page.get("refresh_s") or not isinstance(schema.get("type"), str):
        return False
    encoded = _canonical(dict(schema))
    return len(encoded) <= 8192 and not _bound(json.loads(encoded))


def _state(reply: Mapping[str, Any]) -> dict[str, Any]:
    rev, state = reply.get("rev"), reply.get("state")
    if (set(reply) != {"rev", "state"} or type(rev) is not int or not 0 <= rev < 2**63
            or not isinstance(state, Mapping) or len(state) > 64):
        raise ValueError
    flat = {}
    for key, value in state.items():
        if (not isinstance(key, str) or not re.fullmatch("[a-z0-9_]{1,32}", key)
                or type(value) not in (str, bool, int, float, type(None))
                or (isinstance(value, str) and len(value) > 4096)):
            raise ValueError
        flat[key] = value
    if len(_canonical(flat)) > 8192:
        raise ValueError
    return {"rev": rev, "state": flat}


def _reference(reply: Mapping[str, Any], ref: Mapping[str, Any]) -> dict[str, Any]:
    tree = reply.get("schema")
    if set(reply) != {"schema"} or not isinstance(tree, Mapping) or "ref" in tree:
        raise ValueError
    encoded = _canonical(dict(tree))
    if len(encoded) > 65536 or hashlib.sha256(encoded).hexdigest() != ref["sha256"]:
        raise ValueError
    return {"schema": json.loads(encoded)}


async def dispatch(pages: Sequence[Mapping[str, Any]], method: str, params: Any,
                   handler: Callable[..., Any] | None) -> dict[str, Any]:
    """A page read accepts a locator, never session or other-module data."""
    page_id = params.get("page_id") if isinstance(params, Mapping) else None
    if (not isinstance(page_id, str) or not re.fullmatch("[a-z][a-z0-9_-]{0,31}", page_id)
            or set(params) != {"page_id"}):
        raise ToolError("INVALID_ARGUMENT", "expected only a page_id")
    matches = [item for item in pages if item["id"] == page_id]
    if len(matches) != 1:
        raise ToolError("NOT_FOUND", "page is not uniquely declared")
    page = matches[0]
    schema = page.get("schema")
    if not isinstance(schema, Mapping):
        raise ToolError("UNSUPPORTED", "page schema unavailable")
    ref = schema.get("ref")
    if method == "page/get" and (
        set(schema) != {"ref"} or not isinstance(ref, Mapping) or set(ref) != {"page_id", "sha256"}
        or ref.get("page_id") != page_id or not isinstance(ref.get("sha256"), str)
        or not re.fullmatch("[a-f0-9]{64}", ref["sha256"])
    ):
        raise ToolError("UNSUPPORTED", "page/get requires a pinned reference")
    try:
        if handler is None:
            if method == "state/get" and _static(page, schema):
                return {"rev": 0, "state": {}}
            raise ValueError
        reply = handler({"page_id": page_id})
        if inspect.isawaitable(reply):
            reply = await reply
        if not isinstance(reply, Mapping):
            raise ValueError
        return _state(reply) if method == "state/get" else _reference(reply, ref)
    except ToolError as exc:
        code = exc.code if exc.code in {"INVALID_ARGUMENT", "NOT_FOUND", "UNSUPPORTED"} else "UNSUPPORTED"
        raise ToolError(code, "page read unavailable") from None
    except Exception:
        # Provider exceptions and unvalidated values must not cross the wire.
        raise ToolError("UNSUPPORTED", "page read unavailable") from None
