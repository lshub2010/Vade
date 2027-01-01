"""Tool history is re-sent to the model, never re-executed or exposed in snapshots."""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from vade.session import SQLiteStore, _history_of
from vade.session.models import Message, Session


def _call(key):
    return {"id": key, "type": "function",
            "function": {"name": "echo", "arguments": '{"text": "private-测试"}'}}


def _batch():
    return [Message("a", "s", "assistant", "checking", turn_id="t", tool_calls=(_call("x"), _call("y"))),
            Message("t1", "s", "tool", "one", turn_id="t", name="echo", tool_call_id="x"),
            Message("t2", "s", "tool", "two", turn_id="t", name="echo", tool_call_id="y")]


def _prompt(store):
    return _history_of(SimpleNamespace(get_session=store.load))("s")


def test_multiple_tool_calls_round_trip_without_exposing_arguments(tmp_path):
    path = tmp_path / "sessions.db"
    store = SQLiteStore(path)
    batch = _batch()
    try:
        store.create_session(Session("s", created_at=1))
        store.append("s", batch, [])
        assert list(_prompt(store)) == batch
    finally:
        store.close()
    store = SQLiteStore(path)
    try:
        assert [m.to_llm() for m in _prompt(store)] == [m.to_llm() for m in batch]
        assert "private-" not in json.dumps([m.to_snapshot() for m in store.load("s").messages])
    finally:
        store.close()


def test_old_schema_keeps_ui_log_and_filters_unrecoverable_pairs(tmp_path):
    path = tmp_path / "sessions.db"
    # The deployed schema had IDs on tool results, but no calls on assistant rows.
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE messages(
            id TEXT PRIMARY KEY, session_id TEXT, turn_id TEXT, role TEXT, content TEXT, seq INTEGER,
            name TEXT, tool_call_id TEXT, created_at INTEGER, parts TEXT, partial INTEGER, superseded_by TEXT)""")
        conn.executemany("INSERT INTO messages VALUES(?, 's', 'old', ?, ?, ?, NULL, ?, 0, NULL, 0, NULL)",
                         [("q", "user", "question", 1, None), ("a1", "assistant", "", 2, None),
                          ("z1", "tool", "orphan", 3, "x"), ("a2", "assistant", "progress", 4, None),
                          ("z2", "tool", "orphan", 5, "y"), ("end", "assistant", "finished", 6, None)])
    conn.close()
    batch = _batch()
    for attempt in range(2):
        store = SQLiteStore(path)
        try:
            if not attempt:
                store.create_session(Session("s", created_at=1))
                store.append("s", batch, [])
            rows = store.load("s").messages
            assert [m.id for m in rows[:6]] == ["q", "a1", "z1", "a2", "z2", "end"]
            assert [m.id for m in _prompt(store)] == ["q", "a2", "end", "a", "t1", "t2"]
            assert list(_prompt(store)[-3:]) == batch
            assert store.load("s").messages == rows
        finally:
            store.close()


@pytest.mark.parametrize("problem", ["missing", "duplicate", "wrong-turn", "wrong-id", "corrupt"])
def test_broken_batch_cannot_send_dangling_calls_or_results(tmp_path, problem):
    from dataclasses import replace

    store = SQLiteStore(tmp_path / "sessions.db")
    try:
        store.create_session(Session("s", created_at=1))
        batch = _batch()
        if problem == "missing":
            batch.pop()
        elif problem == "wrong-turn":
            batch[-1] = replace(batch[-1], turn_id="other")
        elif problem in ("duplicate", "wrong-id"):
            batch[-1] = replace(batch[-1], tool_call_id="x" if problem == "duplicate" else "bad")
        store.append("s", [*batch, Message("next", "s", "user", "continue")], [])
        if problem == "corrupt":
            store._conn.execute("UPDATE messages SET tool_calls='not-json' WHERE id='a'")
        assert [m.to_llm() for m in _prompt(store)] == [
            {"role": "assistant", "content": "checking"}, {"role": "user", "content": "continue"}]
        assert len(store.load("s").messages) == len(batch) + 1
    finally:
        store.close()
