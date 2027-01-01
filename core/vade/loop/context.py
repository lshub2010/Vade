"""Context fitting and read-only session-memory injection policy.

No hardcoded 0.5/0.2/20/3 here: a config change must change behaviour without
touching code, and `tail_mode` is a restart item (it breaks prefix cache), so it
is read but never rewritten by this module.

Order of attack (22-C3 §T4):
  1. no-LLM pruning first: old oversized tool results -> summary + blob_id;
  2. then drop the earliest assistant text;
  3. only then drop whole oldest non-protected messages.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..session.models import Message

__all__ = ["CompactionConfig", "BlobStore", "ContextBuilder", "estimate_tokens",
           "filter_superseded"]


def filter_superseded(messages: Sequence[Message], turns: Sequence[Any]) -> list[Message]:
    """History for a new turn must not contain content a version replaced.

    RFC-0006 §6.6: without this, regenerating a turn shows the model its own
    previous answer and a fresh tool result set, so it "continues" the rejected
    attempt instead of answering again. Runs BEFORE `fit()` — fitting a history
    that still holds replaced text would spend the budget on it and could drop
    the live turn instead.

    Rules: a user message is kept only while `superseded_by is None`; an
    assistant/tool message is kept only while its turn is a head. A message
    whose turn is unknown (pre-RFC data) is kept.
    """
    known = {turn.id for turn in turns}
    heads = {turn.id for turn in turns if getattr(turn, "superseded_by", None) is None}
    kept: list[Message] = []
    for message in messages:
        if getattr(message, "superseded_by", None) is not None:
            continue
        if message.role == "user":
            # Rule ①: the user's words are kept while the message is current.
            # Regenerate reuses the *same* message, whose turn is now superseded,
            # so filtering users by turn would hide the prompt being answered.
            kept.append(message)
            continue
        turn_id = message.turn_id
        if turn_id is not None and turn_id in known and turn_id not in heads:
            continue  # rule ②: an assistant/tool message of a replaced turn
        kept.append(message)
    return kept


def estimate_tokens(text: str) -> int:
    """Cheap deterministic estimate (~4 chars/token); good enough for a budget."""
    if not text:
        return 0
    return max(1, len(text) // 4)


@dataclass(frozen=True, slots=True)
class CompactionConfig:
    threshold: float = 0.50
    target_ratio: float = 0.20
    protect_last_n: int = 20
    protect_first_n: int = 3
    tail_mode: str = "restart"
    proactive_prune_tokens: int = 0
    min_result_chars: int = 2000
    max_tool_result_tokens: int = 4000
    ctx_tokens: int = 32_000

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> "CompactionConfig":
        data = data or {}
        defaults = cls()
        values: dict[str, Any] = {}
        for name in ("threshold", "target_ratio", "protect_last_n", "protect_first_n",
                     "tail_mode", "proactive_prune_tokens", "min_result_chars",
                     "max_tool_result_tokens"):
            if name in data:
                values[name] = data[name]
        cfg = cls(**values)
        if not (0 < cfg.threshold <= 1) or not (0 < cfg.target_ratio < cfg.threshold):
            raise ValueError("invalid [compaction]: need 0 < target_ratio < threshold <= 1")
        return cfg


class BlobStore:
    """Full tool output kept out of the context window (`data/blobs/`)."""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def put(self, text: str) -> str:
        blob_id = hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]
        path = self.directory / f"{blob_id}.txt"
        if not path.exists():
            path.write_text(text, encoding="utf-8")
        return blob_id

    def get(self, blob_id: str) -> str | None:
        path = self.directory / f"{blob_id}.txt"
        return path.read_text(encoding="utf-8") if path.exists() else None


@dataclass(frozen=True, slots=True)
class SessionMemoryBudget:
    """A read-only cap on the ranked C-16 prefix, never a storage quota."""
    char_limit: int = 4200

    def __post_init__(self) -> None:
        # C-18 also permits legacy settings outside the narrower UI range.
        if type(self.char_limit) is not int or self.char_limit < 0:
            raise ValueError("invalid session memory character limit")

    def render(self, items: Sequence[Any]) -> str:
        # Preserve MemoryPort's existing 50-row default even with an
        # over-returning port. Never split a fact or skip ahead on overflow.
        rows: list[str] = []
        remaining = self.char_limit
        for item in items[:50]:
            text = getattr(item, "text", "")
            if not isinstance(text, str) or not text:
                continue
            cost = len(text) + int(bool(rows))  # include the join newline
            if cost > remaining:
                break
            rows.append(text)
            remaining -= cost
        return "\n".join(rows)


class ContextBuilder:
    def __init__(
        self,
        config: CompactionConfig | None = None,
        *,
        blob_store: BlobStore | None = None,
        token_counter: Callable[[str], int] = estimate_tokens,
    ) -> None:
        self.config = config or CompactionConfig()
        self.blobs = blob_store
        self._count = token_counter
        self.memory_budget = SessionMemoryBudget()

    def apply_memory_limit(self, limit: int) -> None:
        self.memory_budget = SessionMemoryBudget(limit)

    def apply_policy(self, *, threshold: float, target_ratio: float, protect_last_n: int) -> None:
        """Publish one immutable snapshot; never replace the blob store or token counter."""
        from ..config import valid_compaction_ratios

        if (not valid_compaction_ratios(threshold, target_ratio)
                or type(protect_last_n) is not int or protect_last_n < 0):
            raise ValueError("invalid compaction policy")
        self.config = replace(self.config, threshold=threshold, target_ratio=target_ratio,
                              protect_last_n=protect_last_n)

    def _message_tokens(self, message: Message) -> int:
        total = self._count(message.content) + 4
        for call in message.tool_calls:
            total += self._count(str(call.get("function", {}).get("arguments", "")))
        return total

    def tokens(self, messages: Sequence[Message]) -> int:
        return sum(self._message_tokens(message) for message in messages)

    def fit(
        self,
        messages: Sequence[Message],
        *,
        ctx_tokens: int | None = None,
        reserved_tokens: int = 0,
        current_turn_id: str | None = None,
        protect: Callable[[Message], bool] | None = None,
    ) -> list[Message]:
        """Fit `messages` into the window; `protect` marks semantic survivors.

        `protect(message) -> True` spares a message from every attack below —
        it is never pruned (step 1), never trimmed (step 2) and never dropped
        (step 3). The caller owns the predicate because whether a message is
        semantically load-bearing is the CALLER's knowledge, not the fitter's:
        the loop (RFC-0003 Q5) marks the durable skill-catalog reminder, whose
        loss would not even be noticed by the resend decision (it compares
        against the raw log, not the fitted view). Protection must not turn
        compaction into a no-op: everything the predicate rejects still goes
        through steps 1–3 unchanged.
        """
        # One policy for the entire fit, even if a caller's token counter
        # re-enters the configuration surface between the three phases.
        cfg = self.config
        ctx = ctx_tokens or cfg.ctx_tokens
        # The assembled prefix consumes context too, but is outside the
        # history windows (protect_first_n still refers to session rows).
        threshold = cfg.threshold * ctx - reserved_tokens
        target = cfg.target_ratio * ctx - reserved_tokens
        costs = [self._message_tokens(message) for message in messages]
        total = sum(costs)
        if total <= threshold:
            return list(messages)

        keep = self._protected_indices(messages, current_turn_id, cfg=cfg, protect=protect)
        working = list(messages)

        def replace_text(index: int, text: str) -> None:
            nonlocal total
            working[index] = _replace_content(working[index], text)
            revised = self._message_tokens(working[index])
            total += revised - costs[index]
            costs[index] = revised

        # 1) prune old oversized tool results without calling a model
        if cfg.proactive_prune_tokens > 0 and self.blobs is not None:
            for index, message in enumerate(working):
                if index in keep or message.role != "tool":
                    continue
                if len(message.content) <= cfg.min_result_chars:
                    continue
                blob_id = self.blobs.put(message.content)
                replace_text(index, f"[pruned tool result blob_id={blob_id}] " + message.content[:200])
                if total <= threshold:
                    break

        # 2) earliest assistant text first
        for index, message in enumerate(working):
            if total <= target:
                return working
            if index in keep or message.role != "assistant" or message.tool_calls:
                continue
            replace_text(index, "[trimmed]")

        # 3) Drop oldest batches in one pass. Keeping original indices avoids
        # rescanning the entire transcript after every discarded message.
        retained: list[Message] = []
        index = 0
        while index < len(working) and total > target:
            end = self._batch_end(working, index)
            if index in keep:
                retained.extend(working[index:end])
            else:
                total -= sum(costs[index:end])
            index = end
        retained.extend(working[index:])
        return retained

    @staticmethod
    def _batch_end(messages: Sequence[Message], start: int) -> int:
        """An assistant tool-call row and its following results form one unit."""
        head = messages[start]
        end = start + 1
        if head.role == "assistant" and head.tool_calls:
            while end < len(messages) and messages[end].role == "tool":
                end += 1
        return end

    def _protected_indices(
        self,
        messages: Sequence[Message],
        current_turn_id: str | None,
        *,
        cfg: CompactionConfig,
        protect: Callable[[Message], bool] | None = None,
    ) -> set[int]:
        protected: set[int] = set()
        for index, message in enumerate(messages):
            if message.role == "system":
                protected.add(index)
            if current_turn_id is not None and message.turn_id == current_turn_id:
                protected.add(index)
            if protect is not None and protect(message):
                protected.add(index)
        protected.update(range(min(cfg.protect_first_n, len(messages))))
        if cfg.protect_last_n:
            protected.update(range(max(0, len(messages) - cfg.protect_last_n), len(messages)))
        for i, message in enumerate(messages):
            if message.role != "assistant" or not message.tool_calls:
                continue
            batch = range(i, self._batch_end(messages, i))
            if any(index in protected for index in batch):
                protected.update(batch)
        return protected


def _replace_content(message: Message, content: str) -> Message:
    return replace(message, content=content)
