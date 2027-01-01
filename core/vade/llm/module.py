"""`LLMProvider` backed by an M6 `model` module (T5, second half).

Select the provider module by priority and heartbeat. Its eligible instances
share the same `Router` scheduling, deadlines, circuit breaking and error
mapping as other tools.

v1 is non-streaming on the module side (45-M6 §六): the module returns one
complete OpenAI-shaped message and this adapter yields it as a single `Delta`.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, AsyncIterator, Mapping, Sequence

from ..errors import VadeError
from ..router.dispatch import MAX_DEADLINE_MS, MAX_TOOL_CALL_PLAINTEXT, Router
from .base import Delta, MessageRetention, ToolCallDelta, flatten_usage

__all__ = ["ModuleLLMProvider", "to_deltas"]

#: M6's single tool; a candidate that does not declare it is not a model module.
MODEL_TOOL = "chat"
# M6 §四 limits the complete list, including the prompt and tool results.
MAX_MESSAGES = 200


def _module_message(message: Mapping[str, Any]) -> dict[str, Any]:
    """M6 v1 accepts strings. RFC-0004 file hints are already text blocks."""
    payload = dict(message)
    blocks = payload.get("content")
    # Convert the whole text projection or leave it untouched. Never discard
    # real image blocks, stringify arbitrary input or mutate the session view.
    if isinstance(blocks, (list, tuple)) and blocks and all(
        isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str)
        for block in blocks
    ):
        payload["content"] = "\n".join(block["text"] for block in blocks)
    return payload


def _fit_request(args: dict[str, Any], call_id: str, retention: MessageRetention | None) -> None:
    """Fit the private M6 request after rendering, without splitting tool batches.

    The router's single-frame limit is tighter than M6's 64/512 KiB limits.
    Count the full tools/call envelope using its JSON spacing and the widest
    possible deadline. The router still independently enforces the frame cap.
    """
    rows = args["messages"]
    params = {"call_id": call_id, "tool": MODEL_TOOL, "args": args, "deadline_ms": MAX_DEADLINE_MS}
    size = len(json.dumps(params, ensure_ascii=False).encode("utf-8"))
    count = len(rows)
    if count <= MAX_MESSAGES and size <= MAX_TOOL_CALL_PLAINTEXT:
        return

    # Direct callers have no turn IDs. Keep the latest user input and all
    # follow-up calls/results after it. The loop supplies exact indices for
    # retries, skill reminders and the assembled prompt.
    if retention is None:
        last = next((i for i in reversed(range(count)) if rows[i]["role"] == "user"), count - 1)
        retention = MessageRetention(frozenset(range(last, count)), frozenset())
    ordinary, preferred = [], []
    start = 0
    while start < len(rows):
        end = start + 1
        if rows[start]["role"] == "assistant" and rows[start].get("tool_calls"):
            while end < len(rows) and rows[end]["role"] == "tool":
                end += 1
        batch = range(start, end)
        if rows[start]["role"] != "system" and retention.required.isdisjoint(batch):
            queue = ordinary if retention.preferred.isdisjoint(batch) else preferred
            queue.append(batch)
        start = end

    # The configured first/last windows are preferences when they alone
    # exceed a hard provider limit. Drop oldest first within each tier.
    removed: set[int] = set()
    for batch in (*ordinary, *preferred):
        removed.update(batch)
        count -= len(batch)
        # The two array brackets cost exactly one inter-message ", ".
        size -= len(json.dumps(rows[batch.start:batch.stop], ensure_ascii=False).encode("utf-8"))
        if count <= MAX_MESSAGES and size <= MAX_TOOL_CALL_PLAINTEXT:
            args["messages"] = [row for i, row in enumerate(rows) if i not in removed]
            return
    raise VadeError("PAYLOAD_TOO_LARGE", "required model input exceeds the module request limits")


def _serves(manifest: Any, model: str | None) -> bool:
    """Apply the same model constraint at provider selection and dispatch."""
    tools = getattr(manifest, "tools", None)
    if manifest.tool(MODEL_TOOL) is None or (tools is not None and len(tools) != 1):
        # A memory/fs module with an extra chat tool must never receive prompts.
        return False
    if model is None:
        return True
    provider, _, name = model.partition("/")
    if provider and manifest.module_id != provider:
        return False
    declared = getattr(manifest, "models", ()) or ()
    if name == "*":
        # Only an instance without a model list contributes this catalog entry.
        return not declared
    return not name or any(spec.name == name for spec in declared)


class ModuleLLMProvider:
    def __init__(
        self,
        router: Router | None,
        registry: Any,
        *,
        model_module: str | None = None,
        fallback: Any = None,
        temperature: float = 0.7,
        timeout_ms: int = 120_000,
    ) -> None:
        self.router = router
        self.registry = registry
        # C-18 uses "" for an unpinned provider. Keep non-empty pins exact.
        self.model_module = None if model_module == "" else model_module
        self.fallback = fallback
        self.temperature = temperature
        self.timeout_ms = timeout_ms

    # ------------------------------------------------------------------ selection
    def select(self, model: str | None = None) -> Any | None:
        """Highest-priority online model instance, or None.

        RFC-0005 §5.3: `model` is the id a turn resolved at dequeue. When it is
        a module id (`com/<name>` or `com/*`) only an instance that really
        serves that model is eligible — a pin must never be served by a
        neighbour, or a switch would silently answer with the old model.
        """
        if self.registry is None:
            return None
        candidates = []
        for record in self.registry.snapshot():
            manifest = record.manifest
            if manifest is None or record.connection_id is None or not getattr(record, "enabled", True):
                continue
            if self.model_module is not None and manifest.module_id != self.model_module:
                continue
            if not _serves(manifest, model):
                continue
            health = getattr(record.health, "value", str(record.health))
            if health in ("offline", "rejected"):
                continue
            candidates.append(record)
        if not candidates:
            return None
        candidates.sort(key=lambda r: (-r.manifest.priority, -(r.last_frame_at or 0.0)))
        return candidates[0]

    # ------------------------------------------------------------------ provider
    async def chat(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        stream: bool = True,
        model: str | None = None,
        attribution: dict[str, Any] | None = None,
        message_retention: MessageRetention | None = None,
    ) -> AsyncIterator[Delta]:
        if model is not None and model.startswith("builtin/"):
            # The resolver picked the builtin: this adapter is only a facade in
            # module mode, so hand the call to the builtin provider it wraps.
            if self.fallback is None:
                raise VadeError("UNAVAILABLE", f"model {model!r} is not available")
            async for delta in self.fallback.chat(messages, tools=tools, stream=stream, model=model):
                yield delta
            return

        record = self.select(model)
        if record is None or self.router is None:
            if self.fallback is not None and model is None:
                async for delta in self.fallback.chat(messages, tools=tools, stream=stream):
                    yield delta
                return
            raise VadeError("UNAVAILABLE", "no model module is online")

        args: dict[str, Any] = {"messages": [_module_message(m) for m in messages]}
        _, _, chosen = (model or "").partition("/")
        if chosen and chosen != "*":
            # §4.3: `/<module>/*` means "the module's own default", so the
            # request body carries no `model` at all in that case.
            args["model"] = chosen
        if tools:
            args["tools"] = list(tools)
        args["temperature"] = self.temperature
        call_id = f"llm-{uuid.uuid4().hex}"
        _fit_request(args, call_id, message_retention)
        tool_id = f"{record.manifest.module_id}/{MODEL_TOOL}"
        # A model module is not session scoped: no `injects` on M6, so no ctx.
        # A pool can serve different models per instance. Recheck the live
        # manifest, then let Router balance the eligible peers and identify the
        # actual target for audit. Cancellation stays scoped to this call_id.
        result = await self.router.call(
            tool_id, args, session_id="", call_id=call_id, deadline_ms=self.timeout_ms,
            manifest_filter=lambda manifest: _serves(manifest, model), attribution=attribution,
        )
        if not result.ok:
            raise VadeError(result.code or "UNAVAILABLE", result.message or "model module call failed")
        for delta in to_deltas(result.result):
            yield delta


def to_deltas(payload: Any) -> tuple[Delta, ...]:
    """Translate M6's reply into unified deltas (v1: exactly one)."""
    if not isinstance(payload, Mapping):
        raise VadeError("INTERNAL", "model module returned a non-object result")
    message = payload.get("message")
    if not isinstance(message, Mapping):
        # Not fatal on its own: an empty answer is still an answer.
        message = {}
    text = message.get("content")
    calls: list[ToolCallDelta] = []
    raw_calls = message.get("tool_calls") or ()
    if not isinstance(raw_calls, (list, tuple)):
        raise VadeError("INTERNAL", "model module returned tool_calls that is not an array")
    for index, raw in enumerate(raw_calls):
        if not isinstance(raw, Mapping):
            raise VadeError("INTERNAL", "model module returned a malformed tool call")
        function = raw.get("function") or {}
        arguments = function.get("arguments", "")
        if isinstance(arguments, Mapping):
            # 45-M6 §五: arguments MUST be a string; an object silently loses
            # the call downstream, so normalise instead of trusting it.
            arguments = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
        calls.append(
            ToolCallDelta(
                index=index,
                id=str(raw.get("id")) if raw.get("id") is not None else None,
                name=function.get("name"),
                arguments=str(arguments or ""),
            )
        )
    usage_raw = payload.get("usage")
    usage = flatten_usage(usage_raw) if isinstance(usage_raw, Mapping) else None
    return (
        Delta(
            text=str(text or ""),
            tool_calls=tuple(calls),
            usage=usage,
            finish_reason=payload.get("finish_reason"),
        ),
    )
