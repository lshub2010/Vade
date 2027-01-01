"""Agent loop: tool chain, unknown tools, max_steps, no capability, purity.

The source-grep test below enforces that engine.py contains no concrete tool
name literals (no `f`+`s__` style prefixes and no module ids).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from vade.loop.context import BlobStore, CompactionConfig, ContextBuilder
from vade.loop.engine import LoopConfig, LoopEngine
from vade.loop.ports import ApprovalDecision
from vade.loop.prompt import PromptParts, assemble
from vade.llm.base import Delta, ToolCallDelta
from vade.llm.mock import MockLLMProvider
from vade.router.dispatch import ToolCallResult
from vade.session.models import Message, Turn


class FakeRouter:
    def __init__(self, result=None):
        self.calls: list[tuple] = []
        self.result = result or ToolCallResult(True, "com.example.fs/read_file", result={"content": "hi"})

    async def call(self, tool_id, args, *, session_id, turn_id=None, call_id=None, deadline_ms=None):
        self.calls.append((tool_id, dict(args), session_id, call_id))
        return self.result


class Recorder:
    def __init__(self):
        self.events: list[tuple[str, dict]] = []

    async def __call__(self, session_id, event_type, payload=None, messages=()):
        self.events.append((event_type, dict(payload or {})))

    def types(self):
        return [e[0] for e in self.events]


class FakeSnapshot:
    def __init__(self, entries=None):
        self._entries = [
            _entry("fs__read_file", "com.example.fs/read_file"),
        ] if entries is None else list(entries)

    def get(self, name):
        for entry in self._entries:
            if entry.llm_name == name:
                return entry
        return None

    def names(self):
        return tuple(e.llm_name for e in self._entries)

    def schemas(self):
        return [{"type": "function", "function": {"name": e.llm_name}} for e in self._entries]

    def render_block(self):
        return "tools"

    def __bool__(self):
        return bool(self._entries)


class _Entry:
    def __init__(self, llm_name, tool_id, risk="low"):
        self.llm_name = llm_name
        self.tool_id = tool_id
        self.risk = risk
        self.description = "d"


def _entry(llm_name, tool_id, risk="low"):
    return _Entry(llm_name, tool_id, risk)


def _turn() -> Turn:
    return Turn(id="t1", session_id="s1", user_text="do it")


def test_tool_chain_emits_call_result_and_delta():
    async def scenario():
        llm = MockLLMProvider([
            [Delta(tool_calls=(ToolCallDelta(index=0, id="c1", name="fs__read_file",
                                             arguments='{"path":"a"}'),))],
            [Delta(text="finished")],
        ])
        router = FakeRouter()
        recorder = Recorder()
        engine = LoopEngine(router, llm, FakeSnapshot, recorder)
        outcome = await engine.run_turn(_turn(), ())
        assert recorder.types() == ["turn.tool_call", "turn.tool_result", "turn.delta"]
        assert router.calls[0][0] == "com.example.fs/read_file"
        assert router.calls[0][1] == {"path": "a"}
        assert outcome.assistant_text == "finished"
        assert outcome.stopped_reason == "stop"
        assert outcome.tool_calls[0]["ok"] is True

    asyncio.run(scenario())


def test_streamed_tool_arguments_are_concatenated_by_index():
    async def scenario():
        llm = MockLLMProvider([
            [Delta(tool_calls=(ToolCallDelta(index=0, id="c1", name="fs__read_", arguments='{"path":'),)),
             Delta(tool_calls=(ToolCallDelta(index=0, name="file", arguments='"a"}'),))],
            [Delta(text="ok")],
        ])
        router = FakeRouter()
        engine = LoopEngine(router, llm, FakeSnapshot, Recorder())
        await engine.run_turn(_turn(), ())
        assert router.calls[0][0] == "com.example.fs/read_file"
        assert router.calls[0][1] == {"path": "a"}

    asyncio.run(scenario())


def test_unknown_tool_does_not_crash_and_model_is_told():
    async def scenario():
        llm = MockLLMProvider([
            [Delta(tool_calls=(ToolCallDelta(index=0, id="c9", name="nope__thing", arguments="{}"),))],
            [Delta(text="fine")],
        ])
        router = FakeRouter()
        recorder = Recorder()
        await LoopEngine(router, llm, FakeSnapshot, recorder).run_turn(_turn(), ())
        assert router.calls == []
        assert "turn.tool_result" in recorder.types()
        results = [p for t, p in recorder.events if t == "turn.tool_result"]
        assert results and results[0]["ok"] is False
        second_call_messages = llm.calls[1]["messages"]
        tool_messages = [m for m in second_call_messages if m["role"] == "tool"]
        assert "does not exist" in tool_messages[0]["content"]
        assert "fs__read_file" in tool_messages[0]["content"]

    asyncio.run(scenario())


def test_max_steps_stops_with_a_readable_message():
    async def scenario():
        step = [Delta(tool_calls=(ToolCallDelta(index=0, id="c", name="fs__read_file",
                                                arguments='{"path":"a"}'),))]
        llm = MockLLMProvider([step, step, step])
        recorder = Recorder()
        outcome = await LoopEngine(FakeRouter(), llm, FakeSnapshot, recorder,
                                   config=LoopConfig(max_steps=2)).run_turn(_turn(), ())
        assert outcome.stopped_reason == "max_steps"
        assert "Stopped after 2 steps" in outcome.assistant_text
        assert len(llm.calls) == 2

    asyncio.run(scenario())


def test_no_modules_returns_readable_no_capability_message():
    async def scenario():
        llm = MockLLMProvider([[Delta(text="should not be used")]])
        recorder = Recorder()
        engine = LoopEngine(FakeRouter(), llm, lambda: FakeSnapshot([]), recorder)
        outcome = await engine.run_turn(_turn(), ())
        assert outcome.stopped_reason == "no_capability"
        assert "No capabilities" in outcome.assistant_text
        assert llm.calls == []

    asyncio.run(scenario())


def test_no_concrete_tool_names_in_loop_source():
    source = (Path(__file__).resolve().parents[3] / "core" / "vade" / "loop" / "engine.py").read_text()
    for literal in ("fs__", "shell__", "com.example", "read_file",
                    "skill_load", "tools_search", "tools/search"):
        assert literal not in source, f"agent-loop must not know {literal!r}"


class _DenyingApproval:
    """C5a's port when a human answered `deny`: a decision with a request id."""

    def __init__(self) -> None:
        self.requests: list[Any] = []

    async def check(self, request):
        self.requests.append(request)
        return ApprovalDecision(False, reason="denied by approver", request_id="rid-1",
                                scope="once", by="dev-1")


class _TaskTurn:
    """A turn spawned by a subagent task, so it carries RFC-0007 §7.1 attribution."""

    id = "t9"
    session_id = "s9"
    model_id = None
    user_text = "do it"
    task_id = "task-1"
    task_name = "writer"
    depth = 2


def test_a_denied_call_publishes_the_same_attribution_as_its_prompt():
    """P3-1: the deny path published only the six required fields, while the
    allow path published `session_id` + the §7.1 triple.

    A device that missed `turn.approval_required` closes the card by matching
    exactly those, so a deny that omits them leaves the dialog up — and the
    prompt/resolution pair must carry the SAME task, or it closes the wrong one.
    """

    async def scenario():
        llm = MockLLMProvider([
            [Delta(tool_calls=(ToolCallDelta(index=0, id="c1", name="fs__read_file",
                                             arguments='{"path":"a"}'),))],
            [Delta(text="denied")],
        ])
        entries = [_entry("fs__read_file", "com.example.fs/read_file", risk="high")]
        snapshot = FakeSnapshot(entries)
        recorder = Recorder()
        approval = _DenyingApproval()
        engine = LoopEngine(FakeRouter(), llm, lambda: snapshot, recorder, approval=approval)
        await engine.run_turn(_TaskTurn(), ())

        [payload] = [p for t, p in recorder.events if t == "turn.approval_resolved"]
        assert payload["decision"] == "deny" and payload["request_id"] == "rid-1"
        assert payload["session_id"] == "s9"
        assert payload["task_id"] == "task-1" and payload["task_name"] == "writer"
        assert payload["depth"] == 2
        request = approval.requests[0]
        assert (request.task_id, request.task_name, request.depth) == (
            payload["task_id"], payload["task_name"], payload["depth"]
        )
        # The call never ran: the denial is a tool result, not a tool call.
        assert [t for t, _ in recorder.events].count("turn.tool_call") == 1

    asyncio.run(scenario())


def test_high_risk_is_denied_when_no_approver_is_installed():
    async def scenario():
        llm = MockLLMProvider([
            [Delta(tool_calls=(ToolCallDelta(index=0, id="c1", name="fs__read_file",
                                             arguments='{"path":"a"}'),))],
            [Delta(text="denied")],
        ])
        router = FakeRouter()
        entries = [_entry("fs__read_file", "com.example.fs/read_file", risk="high")]
        snapshot = FakeSnapshot(entries)
        recorder = Recorder()
        engine = LoopEngine(router, llm, lambda: snapshot, recorder)
        await engine.run_turn(_turn(), ())
        assert router.calls == []
        tool_messages = [m for m in llm.calls[1]["messages"] if m["role"] == "tool"]
        assert "denied" in tool_messages[0]["content"]

    asyncio.run(scenario())


def test_assemble_is_pure_and_ordered():
    parts = PromptParts(persona="P", tool_block="T", skill_catalog="C", skill_bodies="B",
                        session_memory="M", user_message="U", context="X")
    first = assemble(parts)
    second = assemble(parts)
    assert [m.to_dict() for m in first] == [m.to_dict() for m in second]
    assert [m.content for m in first] == ["P", "T", "C", "B", "M", "X"]
    assert all(m.role == "system" for m in first)
    assert "U" not in [m.content for m in first]


def test_context_pruning_uses_config_and_creates_blobs(tmp_path):
    config = CompactionConfig(threshold=0.5, target_ratio=0.2, protect_last_n=2,
                              protect_first_n=1, proactive_prune_tokens=1, min_result_chars=50)
    builder = ContextBuilder(config, blob_store=BlobStore(tmp_path))
    messages = [
        Message(id="s", session_id="s1", role="system", content="sys"),
        Message(id="old", session_id="s1", role="tool", content="x" * 4000, name="fs__read_file"),
    ]
    messages += [Message(id=f"a{i}", session_id="s1", role="assistant", content="y" * 200) for i in range(20)]
    messages += [Message(id="last", session_id="s1", role="user", content="keep me")]
    out = builder.fit(messages, ctx_tokens=500, current_turn_id=None)
    assert builder.tokens(out) <= config.target_ratio * 500
    assert out[0].content == "sys"
    assert out[-1].content == "keep me"
    assert any("blob_id=" in m.content for m in out if m.role == "tool") or not any(
        m.role == "tool" for m in out)

# ------------------------------------------------------------------ RFC-0002


def _skill_hook(names):
    """A C3b-style prompt hook that fills PromptParts.activated_skills."""
    async def hook(parts):
        return replace(parts, activated_skills=tuple(names))
    return hook


def test_hook_activated_skills_reach_the_outcome():
    """RFC-0002 SS2: a hook that fills `PromptParts.activated_skills` carries the
    names through `TurnOutcome` -- names only; a body never exists there."""
    async def scenario():
        llm = MockLLMProvider([[Delta(text="done")]])
        recorder = Recorder()
        engine = LoopEngine(FakeRouter(), llm, FakeSnapshot, recorder,
                            prompt_hooks=lambda: [_skill_hook(("kb-guide",))])
        outcome = await engine.run_turn(_turn(), ())
        assert outcome.activated_skills == ("kb-guide",)
        assert all(isinstance(n, str) for n in outcome.activated_skills)
    asyncio.run(scenario())


def test_outcome_activated_skills_default_empty_without_hooks():
    """RFC-0002 SS2: no hook activation means the outcome field is the tail
    default `()`; existing constructions that never pass it keep working."""
    async def scenario():
        llm = MockLLMProvider([[Delta(text="done")]])
        engine = LoopEngine(FakeRouter(), llm, FakeSnapshot, Recorder())
        outcome = await engine.run_turn(_turn(), ())
        assert outcome.activated_skills == ()
        assert isinstance(outcome.activated_skills, tuple)
    asyncio.run(scenario())


def test_outcome_activated_skills_pass_through_verbatim():
    """RFC-0002 SS2: run_turn records `parts.activated_skills` verbatim. The loop
    never re-sorts, dedups or truncates -- sorted names are the loader's job
    (core/vade/skill/loader.py is the normalization point)."""
    names = ("kb-guide", "code-style", "alpha")

    async def scenario():
        llm = MockLLMProvider([[Delta(text="ok")]])
        engine = LoopEngine(FakeRouter(), llm, FakeSnapshot, Recorder(),
                            prompt_hooks=lambda: [_skill_hook(names)])
        outcome = await engine.run_turn(_turn(), ())
        assert outcome.activated_skills == names
    asyncio.run(scenario())


def test_no_capability_turn_records_no_skills():
    """The no-capability gate returns before hooks run, so no skill can be
    recorded -- `()` even when a hook would have activated one."""
    async def scenario():
        llm = MockLLMProvider([[Delta(text="unused")]])
        engine = LoopEngine(FakeRouter(), llm, lambda: FakeSnapshot([]), Recorder(),
                            prompt_hooks=lambda: [_skill_hook(("kb-guide",))])
        outcome = await engine.run_turn(_turn(), ())
        assert outcome.stopped_reason == "no_capability"
        assert outcome.activated_skills == ()
    asyncio.run(scenario())


def test_schema_declares_skills_verbatim_and_required_frozen():
    """RFC-0002 SS2/SS3: the C-06 payload line is verbatim from the RFC, the
    `required` list stays the frozen three keys, and the append block carries a
    `contract` key, `adds: []` and `rewrites: none`."""
    schema = json.loads((Path(__file__).resolve().parents[3] / "schema" / "events.json")
                        .read_text(encoding="utf-8"))
    entry = schema["events"]["turn.completed"]
    assert entry["payload"]["skills"] == (
        "array<string> (activated skill names, sorted, never bodies; [] when none)")
    assert entry["required"] == ["turn_id", "state", "usage"]
    assert "skills" not in entry["required"]
    blocks = [b for b in schema["x-vade"]["appends"] if "RFC-0002" in b["doc"]]
    assert len(blocks) == 1
    block = blocks[0]
    assert block["contract"] == "C-06"
    assert block["version"] == "1.3.0"
    assert block["adds"] == []
    assert block["fields"] == {"turn.completed": ["skills"]}
    assert block["rewrites"].startswith("none")


def test_skills_and_skill_catalog_payloads_do_not_cross_contaminate():
    """RFC-0002 SS5: one truth for 'which skills ran this turn'. The names live
    on `turn.completed.skills`; `turn.skill_catalog` keeps digest/entries/empty
    and gains nothing -- the two payload shapes share no field names."""
    schema = json.loads((Path(__file__).resolve().parents[3] / "schema" / "events.json")
                        .read_text(encoding="utf-8"))
    completed = set(schema["events"]["turn.completed"]["payload"])
    catalog = set(schema["events"]["turn.skill_catalog"]["payload"])
    assert "skills" in completed
    assert not {"digest", "entries", "empty"} & completed
    assert "skills" not in catalog
    assert {"digest", "entries", "empty"} <= catalog


def test_skills_addition_is_additive_for_old_clients():
    """RFC-0002 SS4: an old client that ignores unknown keys is unaffected --
    `skills` is the ONLY key the payload gains beyond the frozen shape."""
    schema = json.loads((Path(__file__).resolve().parents[3] / "schema" / "events.json")
                        .read_text(encoding="utf-8"))
    payload = set(schema["events"]["turn.completed"]["payload"])
    assert payload == {"turn_id", "state", "usage", "stopped_reason", "skills"}


def test_turn_audit_has_ordered_model_tool_chain_and_skill_names_only():
    from types import SimpleNamespace

    async def scenario():
        llm = MockLLMProvider([
            [Delta(tool_calls=(ToolCallDelta(index=0, id="t", name="fs__read_file",
                                             arguments='{"path":"private-value"}'),))],
            [Delta(text="done")],
        ])
        rows = []
        engine = LoopEngine(FakeRouter(), llm, FakeSnapshot, Recorder(),
                            audit=SimpleNamespace(record=rows.append),
                            prompt_hooks=lambda: [_skill_hook(("kb-guide",))])
        await engine.run_turn(_turn(), ())
        assert [r["kind"] for r in rows] == ["llm.call", "tool_call", "llm.call", "turn_completed"]
        assert all(r["turn_id"] == "t1" and r["session_id"] == "s1" for r in rows)
        assert rows[1]["duration_ms"] == 0 and rows[1]["step"] == 1
        assert rows[1]["module_id"] == "com.example.fs" and rows[1]["status"] == "ok"
        assert rows[1]["args_digest"] and rows[-1]["skills"] == ["kb-guide"]
        assert "private-value" not in json.dumps(rows)

    asyncio.run(scenario())


def test_each_tool_step_counts_the_system_prefix_and_recent_results():
    """Only the second call goes over threshold when the prefix is included."""
    async def run():
        llm = MockLLMProvider([
            [Delta(tool_calls=(ToolCallDelta(index=0, id="step", name="fs__read_file",
                                             arguments='{"path":"a"}'),))],
            [Delta(text="done")],
        ])
        router = FakeRouter(ToolCallResult(True, "com.example.fs/read_file", result={"text": "x" * 400}))
        rows = [Message("old", "s1", "user", "y" * 240), Message("q", "s1", "user", "do it", turn_id="t1")]
        engine = LoopEngine(router, llm, FakeSnapshot, Recorder(), history=lambda _: rows,
                            config=LoopConfig(ctx_tokens=500, persona="p" * 360),
                            compaction=CompactionConfig(protect_first_n=0, protect_last_n=0))
        result = await engine.run_turn(_turn(), ())
        first, second = (call["messages"] for call in llm.calls)
        assert first[-2]["content"] == rows[0].content
        assert second[:-3] == first[:-2]
        assert second[-3] == first[-1] == {"role": "user", "content": "do it"}
        assert second[-2]["tool_calls"][0]["id"] == second[-1]["tool_call_id"] == "step"
        assert result.assistant_text == "done" and len(router.calls) == 1

    asyncio.run(run())


def test_fitting_long_history_counts_each_original_row_only_once():
    calls = 0

    def counter(text):
        nonlocal calls
        calls += 1
        return len(text)

    rows = [Message(str(i), "s", "user", "abc") for i in range(500)]
    builder = ContextBuilder(CompactionConfig(protect_first_n=0, protect_last_n=0), token_counter=counter)
    assert builder.fit(rows, ctx_tokens=700) == rows[-20:]
    assert calls == len(rows)
