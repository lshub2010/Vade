"""Device-owned collections over existing Core conversations, not a filesystem or a new session ACL."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import unicodedata
import uuid
from functools import partial

from ..errors import VadeError

WRITE = frozenset({"workspace/create", "workspace/select", "workspace/sessions.add", "workspace/artifacts.save"})
READ = frozenset({"workspace/list", "workspace/sessions.list", "workspace/artifacts.list", "workspace/artifacts.get"})
METHODS = READ | WRITE
ARTIFACT_BYTES = 16_384
ID = re.compile(r"[a-zA-Z0-9._:-]{1,128}\Z")

SCHEMA = """
CREATE TABLE IF NOT EXISTS ws_catalog(
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, title TEXT NOT NULL, UNIQUE(owner,title)
);
CREATE TABLE IF NOT EXISTS ws_selection(owner TEXT PRIMARY KEY, id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ws_origins(session_id TEXT PRIMARY KEY, owner TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ws_members(
    workspace_id TEXT NOT NULL, session_id TEXT NOT NULL, PRIMARY KEY(workspace_id, session_id)
);
CREATE TABLE IF NOT EXISTS ws_documents(
    id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, session_id TEXT NOT NULL,
    message_id TEXT NOT NULL, title TEXT NOT NULL, content TEXT NOT NULL,
    UNIQUE(workspace_id,session_id,message_id)
);
CREATE INDEX IF NOT EXISTS ws_documents_page ON ws_documents(workspace_id);
"""


def fail(code, message):
    raise VadeError(code, message)


def opaque(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        fail("INVALID_ARGUMENT", "opaque identifier required")
    return value


def label(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 100
            or not value.strip() or len(value.encode("utf-8", "replace")) > 200
            or any(unicodedata.category(c).startswith("C") for c in value)):
        fail("INVALID_ARGUMENT", "invalid display label")
    return value.strip()


def live_owner(conn):
    owner = getattr(conn, "device_id", None)
    mode = getattr(conn, "auth_mode", None)
    predicate = (getattr(conn, "native_ui_live", None) if mode == "device_key" else
                 getattr(conn, "browser_ui_live", None) if mode == "browser_session"
                 and getattr(conn, "browser_session", False) is True
                 and getattr(conn, "csrf_required", False) is True else None)
    if not isinstance(owner, str) or not owner or not callable(predicate) or predicate() is not True:
        fail("PERMISSION_DENIED", "a live paired UI is required")
    return owner


def require_proof(conn, params):
    # Deliberately not accepts_csrf: its successful checks are sticky to the socket.
    if getattr(conn, "csrf_required", False):
        value = params.get("csrf")
        expected = getattr(conn, "csrf_hash", None)
        if isinstance(value, str) and 1 <= len(value) <= 1024 and isinstance(expected, str):
            try:
                if hmac.compare_digest(hashlib.sha256(value.encode()).hexdigest(), expected):
                    return
            except (UnicodeEncodeError, TypeError):
                pass  # malformed JSON strings are never valid proof
        fail("ORIGIN_MISMATCH", "this write needs the current CSRF proof")


def active(db, owner, ws):
    if not db.execute("SELECT 1 FROM ws_selection s JOIN ws_catalog c ON c.id=s.id"
                      " WHERE s.owner=? AND s.id=? AND c.owner=s.owner", (owner, ws)).fetchone():
        fail("NOT_FOUND", "workspace not active")


def member(db, owner, ws, sid):
    if not db.execute("SELECT 1 FROM ws_members m JOIN ws_origins o ON o.session_id=m.session_id"
                      " JOIN sessions s ON s.id=m.session_id"
                      " WHERE m.workspace_id=? AND m.session_id=? AND o.owner=?", (ws, sid, owner)).fetchone():
        fail("NOT_FOUND", "session not in workspace")


def page(params):
    offset, limit = params.get("offset", 0), params.get("limit", 50)
    if type(offset) is not int or not 0 <= offset <= 10000 or type(limit) is not int or not 1 <= limit <= 50:
        fail("INVALID_ARGUMENT", "invalid workspace page")
    return offset, limit


def check_keys(p, permitted):
    if set(p) - set(permitted):
        fail("INVALID_ARGUMENT", "unexpected workspace parameter")


class Workspaces:
    def __init__(self, rpc):
        self.rpc = rpc

    def handlers(self):
        return {method: partial(self.call, method=method) for method in METHODS}

    @property
    def store(self):
        # The beta production SessionStore is SQLite. Do not emulate a directory
        # in process memory if an alternative store lacks durable support.
        store = self.rpc.log.store
        if not callable(getattr(store, "workspace_transaction", None)):
            fail("UNAVAILABLE", "workspace storage unavailable")
        return store

    def attach(self, conn, params, sid):
        """Called only when the client explicitly negotiated a workspace_id."""
        owner, ws = live_owner(conn), opaque(params.get("workspace_id"))
        if sid is None:
            fail("PERMISSION_DENIED", "Core conversations are shared; create a shared chat separately")
        with self.store.workspace_transaction() as db:
            active(db, owner, ws)
            member(db, owner, ws, opaque(sid))
        return sid

    def resolve_origin(self, conn, sid, *, created, original_owner):
        owner = live_owner(conn)
        if owner != original_owner:
            fail("PERMISSION_DENIED", "UI identity changed")
        with self.store.workspace_transaction() as db:
            if created:
                db.execute("INSERT INTO ws_origins VALUES(?,?)", (sid, owner))
                return True
            return bool(db.execute("SELECT 1 FROM ws_origins WHERE session_id=? AND owner=?",
                                   (sid, owner)).fetchone())

    async def call(self, conn, params, *, method):
        owner = live_owner(conn)
        p = dict(params)
        with self.store.workspace_transaction() as db:
            if method == "workspace/list":
                check_keys(p, ())
                rows = db.execute("SELECT id AS workspace_id,title FROM ws_catalog WHERE owner=? ORDER BY rowid",
                                  (owner,)).fetchall()
                selected = db.execute("SELECT id FROM ws_selection WHERE owner=?", (owner,)).fetchone()
                return {"workspaces": list(map(dict, rows)), "active_workspace_id": selected[0] if selected else None}
            if method == "workspace/create":
                check_keys(p, ("title",))
                name = label(p.get("title"))
                row = db.execute("SELECT id FROM ws_catalog WHERE owner=? AND title=?", (owner, name)).fetchone()
                if row:
                    return {"workspace_id": row[0]}
                if db.execute("SELECT COUNT(*) FROM ws_catalog WHERE owner=?", (owner,)).fetchone()[0] >= 100:
                    fail("OVERLOADED", "workspace capacity reached")
                ws = "ws_" + uuid.uuid4().hex
                db.execute("INSERT INTO ws_catalog VALUES(?,?,?)", (ws, owner, name))
                db.execute("INSERT OR IGNORE INTO ws_selection VALUES(?,?)", (owner, ws))
                return {"workspace_id": ws}
            ws = opaque(p.get("workspace_id"))
            if method == "workspace/select":
                check_keys(p, ("workspace_id",))
                if not db.execute("SELECT 1 FROM ws_catalog WHERE owner=? AND id=?", (owner, ws)).fetchone():
                    fail("NOT_FOUND", "workspace not available")
                db.execute("INSERT OR REPLACE INTO ws_selection VALUES(?,?)", (owner, ws))
                return {"workspace_id": ws}
            active(db, owner, ws)
            if method in {"workspace/sessions.list", "workspace/artifacts.list"}:
                check_keys(p, ("workspace_id", "limit", "offset"))
                offset, limit = page(p)
                if method == "workspace/sessions.list":
                    key = "sessions"
                    rows = db.execute("SELECT s.id AS session_id,s.title FROM ws_members m JOIN sessions s"
                                      " ON s.id=m.session_id WHERE m.workspace_id=?"
                                      " ORDER BY s.updated_at DESC,s.id LIMIT ? OFFSET ?", (ws, limit+1, offset)).fetchall()
                    items = []
                    for row in rows[:limit]:
                        try:
                            name = label(row["title"])
                        except VadeError:
                            name = "未命名会话"
                        items.append({"session_id": row["session_id"], "title": name})
                else:
                    key = "artifacts"
                    rows = db.execute("SELECT id AS artifact_id,title,'document' AS kind FROM ws_documents"
                                      " WHERE workspace_id=? ORDER BY rowid DESC LIMIT ? OFFSET ?",
                                      (ws, limit+1, offset)).fetchall()
                    items = list(map(dict, rows[:limit]))
                return {"workspace_id": ws, key: items, "has_more": len(rows) > limit}
            if method == "workspace/artifacts.get":
                check_keys(p, ("workspace_id", "artifact_id"))
                aid = opaque(p.get("artifact_id"))
                record = db.execute("SELECT title,content FROM ws_documents WHERE workspace_id=? AND id=?",
                                    (ws, aid)).fetchone()
                if not record:
                    fail("NOT_FOUND", "document not available")
                return {"workspace_id": ws, "artifact_id": aid, "kind": "document", **dict(record)}
            sid = opaque(p.get("session_id"))
            if self.rpc._active_sink(conn, sid) is None or not self.rpc._outbox_writable(conn, sid):
                fail("PERMISSION_DENIED", "current writable UI attachment required")
            if method == "workspace/sessions.add":
                check_keys(p, ("workspace_id", "session_id"))
                if not db.execute("SELECT 1 FROM ws_origins WHERE session_id=? AND owner=?", (sid, owner)).fetchone():
                    fail("NOT_FOUND", "session not available to this collection")
                db.execute("INSERT OR IGNORE INTO ws_members VALUES(?,?)", (ws, sid))
                return {"workspace_id": ws, "session_id": sid}
            check_keys(p, ("workspace_id", "session_id", "message_id", "title"))
            member(db, owner, ws, sid)
            mid, name = opaque(p.get("message_id")), label(p.get("title"))
            existing = db.execute("SELECT id FROM ws_documents WHERE workspace_id=? AND session_id=? AND message_id=?",
                                  (ws,sid,mid)).fetchone()
            if existing:
                return {"workspace_id": ws, "artifact_id": existing[0]}
            # Canonical final assistant row only. Never use text from the caller,
            # a pending delta, tool output, attached file, or an obsolete turn.
            row = db.execute("SELECT m.content,m.parts FROM messages m JOIN turns t ON t.id=m.turn_id"
                             " AND t.session_id=m.session_id WHERE m.id=? AND m.session_id=?"
                             " AND m.role='assistant' AND m.partial=0 AND m.superseded_by IS NULL"
                             " AND t.state='completed' AND t.superseded_by IS NULL"
                             " AND length(CAST(m.content AS BLOB)) BETWEEN 1 AND ?",
                             (mid,sid,ARTIFACT_BYTES)).fetchone()
            if not row or not row[0].strip():
                fail("NOT_FOUND", "no eligible completed document")
            # Also bound escaped JSON on implementations using ASCII escapes;
            # the RPC envelope itself needs room within one transport frame.
            if len(json.dumps(row[0], ensure_ascii=True)) > 60000:
                fail("PAYLOAD_TOO_LARGE", "document does not fit a single frame")
            if row[1]:
                parts = json.loads(row[1])
                if not isinstance(parts,list) or any(not isinstance(part,dict) or part.get("type") != "text" for part in parts):
                    fail("NOT_FOUND", "only assistant text can become a document")
            if db.execute("SELECT COUNT(*) FROM ws_documents WHERE workspace_id=?", (ws,)).fetchone()[0] >= 1000:
                fail("OVERLOADED", "document capacity reached")
            aid = "doc_" + uuid.uuid4().hex
            db.execute("INSERT INTO ws_documents VALUES(?,?,?,?,?,?)", (aid,ws,sid,mid,name,row[0]))
            return {"workspace_id": ws, "artifact_id": aid}
