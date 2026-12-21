"""Operator-verified capabilities for the builtin Chat Completions adapter only."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# Schema enum is a ceiling, not a declaration that any particular model supports it.
CHAT_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def options(config: Any, model_id: str | None) -> tuple[str, ...]:
    if (not model_id or not model_id.startswith("builtin/") or
            config.get("llm.provider") not in ("openai", "builtin", "openai_compatible") or
            not config.get("llm.base_url")):
        return ()
    mapping = config.get("llm.reasoning_efforts_by_model")
    values = mapping.get(model_id) if isinstance(mapping, Mapping) else None
    if not isinstance(values, (list, tuple)) or len(values) > len(CHAT_EFFORTS):
        return ()
    if not all(isinstance(v, str) and v in CHAT_EFFORTS for v in values):
        return ()  # malformed declarations do not advertise partial support
    return tuple(v for v in CHAT_EFFORTS if v in values)
