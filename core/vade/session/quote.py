"""Proposed RFC-0019: explicit opt-in quotes. No change to C-05 defaults."""

from __future__ import annotations

import html
import re
from typing import Any, Mapping

from ..errors import VadeError

QUOTE = "quote"
QUOTE_MAX_CHARS = 120
_ID = re.compile("[0-9a-f]{32}")


def _invalid(field: str, reason: str) -> VadeError:
    return VadeError("INVALID_ARGUMENT", reason, data={"field": field})


def normalize_quote(block: Mapping[str, Any], index: int) -> dict[str, str]:
    field = f"content[{index}]"
    if index != 0:
        raise _invalid(f"{field}.type", "a single quote may appear only as the first part")
    source = block.get("message_id")
    if not isinstance(source, str) or not _ID.fullmatch(source):
        raise _invalid(f"{field}.message_id", "expected a persisted message id")
    text = block.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > QUOTE_MAX_CHARS:
        raise _invalid(f"{field}.text", "expected 1..120 nonblank quote code points")
    return {"type": QUOTE, "message_id": source, "text": text}


def verify_quote(part: Mapping[str, Any], session: Any) -> dict[str, str]:
    """Resolve only within the session loaded by the existing write path.

    User-role rows also include machine-generated skill catalogs. Only a
    turn's actual input or final persisted assistant reply can be quoted.
    Nothing in an error tells the caller whether some other session has it.
    """
    message = next((m for m in session.messages if m.id == part["message_id"]), None)
    turn = next((t for t in session.turns if message and t.id == message.turn_id), None)
    source_ok = (
        message is not None and message.session_id == session.id and turn is not None
        and not message.partial and not message.tool_calls
        and (message.role == "assistant"
             or (message.role == "user" and turn.user_message_id == message.id))
    )
    if not source_ok:
        raise _invalid("content[0].message_id", "quote source is unavailable")
    # Exclude any older quote and attachment placeholders. A quote of a
    # reply therefore quotes its own text, never a recursively nested chain.
    text = "\n".join(p["text"] for p in message.wire_parts() if p.get("type") == "text")
    snapshot = text[:QUOTE_MAX_CHARS]
    if not snapshot.strip() or snapshot != part["text"]:
        raise _invalid("content[0].text", "quote does not match the source text")
    return {"type": QUOTE, "message_id": message.id, "text": snapshot}


def quote_text(part: Mapping[str, Any]) -> str:
    """Inert, line-prefixed fallback for text consumers and the LLM user role."""
    value = html.escape(str(part["text"]), quote=False)
    # The old renderer can parse Markdown. A quote must not create inline
    # images/links or a fence that consumes the actual reply.
    value = re.sub(r"([\\`\[\]*_~])", r"\\\1", value)
    return "\n".join("> " + line for line in value.splitlines())
