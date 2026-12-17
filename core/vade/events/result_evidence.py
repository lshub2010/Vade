"""Optional C-14 opaque observations, not tool output or public attestations.

Never stored in the session, UI, journal or audit. Bind actual successful
module replies to the one explicitly selected recipient and the current
consent epoch. Check all grants again immediately before projection.
"""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import hmac
import json
import os
import secrets
from typing import Any, Mapping

from .subscribe import EVOLVE_TOPICS

KEY = "transcript_result_digest_v1"
PEER_ENV = "VADE_TRANSCRIPT_RESULT_PEER"
MAX_CALLS = 16
MAX_TURNS = 512
MAX_FRAME = 65_519
HIDDEN = frozenset({
    "session_id", "turns", "turn_id", "tool_calls", "tool", "ok", "args_digest",
    "result_digest", "result", "tool_result", "tool_results",
})


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                      sort_keys=True, allow_nan=False).encode("utf-8")


class ResultEvidence:
    def __init__(self, bus: Any):
        self._bus = bus
        # One exact instance + full public-key digest. No list, wildcard,
        # module-specific logic, config fallback or unpinned default.
        self._peer = os.environ.get(PEER_ENV)
        self._rows: OrderedDict[tuple[str, str], dict[int, tuple[str, str, str]]] = OrderedDict()
        self._failed: set[tuple[str, str]] = set()
        self.reset()

    def reset(self) -> None:
        self._rows.clear()
        self._failed.clear()
        self._secret = secrets.token_bytes(32) if self._peer else None

    def forget(self, session_id: str) -> None:
        for key in tuple(self._rows):
            if key[0] == session_id:
                self._rows.pop(key)
                self._failed.discard(key)

    def _node(self, conn: Any, role: str) -> tuple[Any, str] | None:
        bus = self._bus
        app = bus._app
        cid = getattr(conn, "connection_id", None)
        pair = getattr(conn, "registered_node", None)
        if (not cid or not pair or getattr(conn, "auth_mode", None) != "module_key"
                or getattr(conn, "browser_session", False) or getattr(conn, "_closed", False)
                or getattr(conn, "_drain_requested", False)
                or app._connections().get(cid) is not conn):
            return None
        record = app.registry.get(*pair)
        crypto = getattr(conn, "crypto", None)
        public = getattr(crypto, "remote_static", None)
        if (record is None or not record.enabled or record.connection_id != cid
                or record.role != role or record.manifest is None
                or not isinstance(public, bytes) or len(public) != 32):
            return None
        sha = hashlib.sha256(public).hexdigest()
        fp = sha[:16]
        if (record.fingerprint != fp or crypto.remote_fingerprint != fp or app.registry.is_revoked(fp)
                or app._paired_fingerprint(*pair) != fp or app.whitelist.public_key_for(fp) != public):
            return None
        return record, sha

    def _granted(self, conn: Any) -> bool:
        bus = self._bus
        if not self._peer or bus._app is None:
            return False
        identity = self._node(conn, "evolve")
        if not identity:
            return False
        record, sha = identity
        selector = f"{record.module_id}#{record.instance_id}@{sha}"
        sub = bus.table.get(record.connection_id)
        return bool(self._peer == selector
                    and record.manifest.config_schema.get(KEY) == {"type": "boolean"}
                    and sub and not HIDDEN.intersection(sub.redact)
                    and not HIDDEN.intersection(bus.table.redact)
                    and all(bus._permitted(conn, topic, bus._prepared) for topic in EVOLVE_TOPICS))

    def capture(self, turn: Any, index: int, call_id: str, entry: Any, args_digest: str, reply: Any) -> None:
        """At most one commitment per index in a bounded, in-memory window.

        The router supplies the observed connection only on a complete,
        successful reply. The Loop supplies the exact LLM-side name and
        index; neither a message, argument nor a model-supplied result is
        consulted as a source of evidence.
        """
        if not self._peer or self._secret is None or not 0 <= index < MAX_CALLS:
            return
        if (reply.ok is not True or not reply.observed_connection or reply.tool_id != entry.tool_id
                or entry.risk != "low" or not call_id or len(call_id) > 256
                or len(entry.llm_name) > 128 or reply.result is None):
            return
        bus = self._bus
        connections = bus._connection_table() or {}
        if not any(self._granted(connections.get(sub.connection_id))
                   for sub in bus.table.subscribers("session.turn")):
            return
        identity = self._node(connections.get(reply.observed_connection), "tool")
        if not identity:
            return
        source, source_sha = identity
        module, _, tool = reply.tool_id.partition("/")
        spec = source.manifest.tool(tool)
        if (source.module_id != module or source.instance_id != reply.instance_id
                or spec is None or spec.risk != "low"):
            return
        # A domain-separated HMAC, not an enumerable plain hash of a short
        # result. Never persist the key, the source data or the clear call ID.
        raw = _json(reply.result)
        if len(raw) > MAX_FRAME:
            return
        session_id, turn_id = turn.session_id, turn.id
        context = _json([self._peer, session_id, turn_id, index, call_id, entry.llm_name,
                         reply.tool_id, source.instance_id, source_sha, args_digest])
        mac = hmac.digest(self._secret, b"vade/c14/result/v1\x00" + context + b"\x00" + raw, "sha256")
        key = (session_id, turn_id)
        self._rows.setdefault(key, {})[index] = (entry.llm_name, args_digest, "sha256:" + mac.hex())
        self._rows.move_to_end(key)
        while len(self._rows) > MAX_TURNS:
            old, _ = self._rows.popitem(last=False)
            self._failed.discard(old)

    def mark_failed(self, turn: Any, recorded: list[dict[str, Any]]) -> None:
        """Remember only *prior observed successes* if the next step failed.

        A failed turn lacks a normal TurnOutcome. Link back to its loop's
        bounded invocation list so a duplicate tool can never be mistaken
        for unique evidence. Never persist these names, args or results.
        """
        key = (turn.session_id, turn.id)
        rows = self._rows.get(key)
        if not rows or not 0 < len(recorded) <= MAX_CALLS:
            return
        names = [c["tool"] for c in recorded]
        matches = {i: row for i, row in rows.items()
                   if i < len(recorded) and recorded[i].get("ok") is True
                   and names[i] == row[0] and names.count(row[0]) == 1
                   and recorded[i].get("args_digest") == row[1]}
        if matches:
            self._rows[key] = matches
            self._failed.add(key)

    def _project_turn(self, session_id: str, turn: Any) -> Any:
        if not isinstance(turn, Mapping):
            return turn
        key = (session_id, turn.get("turn_id"))
        rows = self._rows.get(key)
        calls = turn.get("tool_calls")
        if not rows or not isinstance(calls, list) or len(calls) > MAX_CALLS:
            return turn
        if turn.get("state") == "failed" and not calls and key in self._failed:
            return {**turn, "tool_calls": [
                {"tool": name, "args_digest": args_digest, "ok": True, "result_digest": mac}
                for name, args_digest, mac in rows.values()
            ]}
        if turn.get("state") != "completed" or key in self._failed:
            return turn
        names = [c.get("tool") if isinstance(c, Mapping) else None for c in calls]
        out = list(calls)
        changed = False
        for index, (name, args_digest, mac) in rows.items():
            if index >= len(calls) or names[index] != name or names.count(name) != 1:
                continue
            call = calls[index]
            if call.get("ok") is True and call.get("args_digest") == args_digest:
                out[index] = {**call, "result_digest": mac}
                changed = True
        return {**turn, "tool_calls": out} if changed else turn

    def project(self, conn: Any, frame: Mapping[str, Any]) -> Mapping[str, Any]:
        if not self._rows or not self._granted(conn):
            return frame
        params = frame["params"]
        body = params["payload"]
        sid = params.get("session_id")
        if not isinstance(sid, str) or body.get("session_id") != sid:
            return frame
        if params["topic"] == "session.turn":
            enriched = self._project_turn(sid, body)
        elif params["topic"] == "session.closed" and isinstance(body.get("turns"), list):
            turns = [self._project_turn(sid, turn) for turn in body["turns"]]
            enriched = {**body, "turns": turns}
        else:
            return frame
        # All-or-nothing enrichment. Never turn a deliverable base event
        # into an oversize frame or forward a partially cut commitment.
        candidate = {**frame, "params": {**params, "payload": enriched}}
        return candidate if len(_json(candidate)) <= MAX_FRAME else frame
