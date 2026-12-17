"""High-risk tools must be denied by silence (31-C5a §六: 审批超时 → 拒绝).

The clock is injected / the timeout is shrunk to milliseconds: the test suite
never waits 60 real seconds.
"""

from __future__ import annotations

import asyncio

import pytest

from vade.audit.reader import AuditReader
from vade.audit.writer import AuditWriter
from vade.errors import VadeError
from vade.loop.engine import LoopConfig, LoopEngine
from vade.loop.ports import ApprovalRequest
from vade.llm.base import Delta, ToolCallDelta
from vade.llm.mock import MockLLMProvider
from vade.policy.adapter import PolicyAdapter
from vade.policy.approval import ApprovalManager
from vade.policy.engine import PolicyEngine
from vade.router.dispatch import ToolCallResult
from vade.session.models import Turn


def _writer(tmp_path):
    writer = AuditWriter(tmp_path / "audit" / "audit.db", sync=True)
    return writer


def test_high_risk_without_a_decision_is_denied_at_the_deadline(tmp_path):
    async def scenario():
        writer = _writer(tmp_path)
        manager = ApprovalManager(timeout_s=0.05, engine=PolicyEngine(), audit=writer)
        events: list[tuple[str, dict]] = []

        async def emit(event_type, payload):
            events.append((event_type, dict(payload)))

        decision = await manager.request(ApprovalRequest(
            session_id="s1", turn_id="t1", tool_id="com.example.fs/write_file",
            args={"path": "/etc/passwd", "content": "x"}, risk="high",
            expires_at=0, emit=emit,
        ))

        assert decision.allowed is False
        assert "审批超时" in decision.reason
        assert decision.by == "system"
        # The UI saw the full arguments, not a digest.
        assert events[0][0] == "turn.approval_required"
        assert events[0][1]["args"] == {"path": "/etc/passwd", "content": "x"}
        assert events[0][1]["risk"] == "high"

        rows = AuditReader(writer.path).query(kind="approval_timeout")["items"]
        assert len(rows) == 1
        row = rows[0]
        assert row["status"] == "denied"
        assert row["code"] == "PERMISSION_DENIED"
        assert row["actor"] == "system"
        assert row["request_id"] == decision.request_id
        assert row["args_digest"]
        assert row["args_redacted"] == {"path": "/etc/passwd", "content": "x"}
        assert row["duration_ms"] >= 45
        writer.close()

    asyncio.run(scenario())


def test_a_reply_waiting_for_the_lock_cannot_grant_a_session_at_expiry(tmp_path):
    async def scenario():
        writer = _writer(tmp_path)
        mono = 100.0
        manager = ApprovalManager(timeout_s=60, clock=lambda: mono, audit=writer)
        waiting = asyncio.Event()

        def state(_sid, _tid, value):
            if value == "waiting_approval":
                waiting.set()

        manager.set_state_hook(state)
        request = asyncio.create_task(manager.request(ApprovalRequest(
            session_id="s1", turn_id="t1", tool_id="com.example.fs/write_file",
            args={"path": "notes.md"}, risk="high", expires_at=0,
        )))
        await asyncio.wait_for(waiting.wait(), timeout=2)
        [row] = manager.pending_requests()
        async with manager._lock:
            reply = asyncio.create_task(manager.decide(
                row["request_id"], "approve", "session", by="dev-1", actor_kind="device_key",
            ))
            await asyncio.sleep(0)  # the pre-lock reap has already run
            assert not reply.done()
            mono = 160.0
            visible = manager.pending_requests()
        with pytest.raises(VadeError) as error:
            await reply
        assert error.value.code == "INVALID_ARGUMENT"
        assert visible == []
        decision = await asyncio.wait_for(request, timeout=2)
        assert not decision.allowed and "approval_timeout" in decision.reason
        assert manager.decision_of(row["request_id"]) == "timeout"
        assert manager.pending_count == 0 and not manager.grants()
        assert len(AuditReader(writer.path).query(kind="approval_timeout")["items"]) == 1
        writer.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("approve_before_expiry", [False, True])
def test_waiter_uses_only_the_time_remaining_after_delivery(tmp_path, approve_before_expiry):
    async def scenario():
        mono = 100.0
        manager = ApprovalManager(timeout_s=60, clock=lambda: mono)
        events = []

        async def emit(kind, payload):
            nonlocal mono
            events.append(kind)
            if kind == "turn.approval_required":
                mono = 159.999
                if approve_before_expiry:
                    await manager.decide(payload["request_id"], "approve", "once",
                                         by="dev-1", actor_kind="device_key")
                manager.timeout_s = 120.0
                mono = 160.0

        decision = await asyncio.wait_for(manager.request(ApprovalRequest(
            session_id="s1", turn_id="t1", tool_id="com.example.fs/write_file",
            args={"path": "notes.md"}, risk="high", expires_at=0, emit=emit,
        )), timeout=2)
        assert decision.allowed is approve_before_expiry
        if approve_before_expiry:
            assert events.count("turn.approval_resolved") == 1
            assert manager.decision_of(decision.request_id) == "allowed"
        else:
            assert "60s" in decision.reason and "approval_timeout" in decision.reason
            assert manager.decision_of(decision.request_id) == "timeout"
        assert manager.pending_count == 0

    asyncio.run(scenario())


def test_the_denial_reason_reaches_the_model_as_a_tool_result(tmp_path):
    """End-to-end through C3's engine: `ok=false` and the model is told why."""

    class Snapshot:
        def __init__(self):
            self._entry = type("Entry", (), {
                "llm_name": "fs__write_file", "tool_id": "com.example.fs/write_file",
                "risk": "high", "description": "d",
            })()

        def get(self, name):
            return self._entry if name == "fs__write_file" else None

        def names(self):
            return ("fs__write_file",)

        def schemas(self):
            return []

        def render_block(self):
            return "tools"

        def __bool__(self):
            return True

    class Router:
        def __init__(self):
            self.calls = []

        async def call(self, *args, **kwargs):
            self.calls.append(args)
            return ToolCallResult(True, "com.example.fs/write_file", result={})

    async def scenario():
        writer = _writer(tmp_path)
        manager = ApprovalManager(timeout_s=0.05, engine=PolicyEngine(), audit=writer)
        llm = MockLLMProvider([
            [Delta(tool_calls=(ToolCallDelta(index=0, id="c1", name="fs__write_file",
                                             arguments='{"path":"a"}'),))],
            [Delta(text="ok, skipped")],
        ])
        router = Router()
        recorder = Recorder()
        engine = LoopEngine(router, llm, Snapshot, recorder, approval=PolicyAdapter(manager),
                            audit=writer, config=LoopConfig(approval_timeout_s=0.05))
        outcome = await engine.run_turn(Turn(id="t1", session_id="s1", user_text="write"), ())

        [prompt] = [payload for kind, payload in recorder.events if kind == "turn.approval_required"]
        [closed] = [payload for kind, payload in recorder.events if kind == "turn.approval_resolved"]
        # AMEND-24 / D111: a timeout denies this call, not the whole turn.
        assert closed["request_id"] == prompt["request_id"]
        assert closed["turn_id"] == "t1"
        assert (closed["decision"], closed["by"], closed["state"]) == ("deny", "system", "running")
        assert outcome.assistant_text == "ok, skipped"
        assert router.calls == []              # the tool never ran
        assert outcome.tool_calls[0]["ok"] is False
        tool_messages = [m for m in llm.calls[1]["messages"] if m["role"] == "tool"]
        assert "审批超时" in tool_messages[0]["content"]
        assert "Tool call denied" in tool_messages[0]["content"]
        writer.close()

    asyncio.run(scenario())


class Recorder:
    def __init__(self):
        self.events = []

    async def __call__(self, session_id, event_type, payload=None, messages=()):
        self.events.append((event_type, dict(payload or {})))

    def types(self):
        return [e[0] for e in self.events]
