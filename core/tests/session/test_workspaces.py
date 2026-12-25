"""C-05 collection UI: real in-process browser transport and SQLite; no external service."""
import hashlib
from types import SimpleNamespace

import pytest

from vade.app import make_rpc_handler
from vade.session.manager import SessionLog
from vade.session.rpc import SessionRPC
from vade.session.sqlite_store import SQLiteStore
from vade.transport.server import CoreApp
from .test_text_outbox import paired
from ..model.helpers import ScriptedExecutor

PROOF = {"csrf": "test-proof"}
BODY = "# 文档\n\n  x² + y²\n"


def fixture(db, owner="one"):
    log = SessionLog(SQLiteStore(db))
    log.set_executor(ScriptedExecutor(text=BODY))
    rpc = SessionRPC(log)
    handlers = {k: (lambda c, p, name=k: rpc.dispatch(c, name, p)) for k in rpc.handlers()}
    app = CoreApp(config={}, on_rpc=make_rpc_handler(SimpleNamespace(session_handlers=handlers)))
    app._sessions["fixture"] = {"device_id": owner, "read_only": False, "revoked": False,
                               "csrf_hash": hashlib.sha256(b"test-proof").hexdigest()}
    return app, log


@pytest.mark.asyncio
async def test_explicit_document_round_trip_reopen_and_device_isolation(tmp_path):
    path = tmp_path / "sessions.db"
    app, log = fixture(path)
    try:
        async with paired(app) as call:
            assert await call("workspace/list") == {"workspaces": [], "active_workspace_id": None}
            one = (await call("workspace/create", title="研究", **PROOF))["workspace_id"]
            assert (await call("workspace/create", title="研究", **PROOF))["workspace_id"] == one
            two = (await call("workspace/create", title="写作", **PROOF))["workspace_id"]
            assert (await call("workspace/list"))["active_workspace_id"] == one
            assert (await call("ui/attach", session_id=None, workspace_id=one, **PROOF))["code"] == "PERMISSION_DENIED"
            old = (await call("ui/attach", session_id=None, **PROOF))["session_id"]
            assert (await call("workspace/sessions.add", workspace_id=one, session_id=old, **PROOF))["code"] == "NOT_FOUND"
            new = await call("ui/attach", session_id=None, workspace_shared_origin_v1=True, **PROOF)
            assert new["workspace_shared_origin_v1"] is True
            sid = new["session_id"]
            assert (await call("workspace/sessions.list", workspace_id=one))["sessions"] == []
            receipt = {"session_id": sid, "workspace_id": one}
            assert await call("workspace/sessions.add", **receipt, **PROOF) == receipt
            assert await call("workspace/sessions.add", **receipt, **PROOF) == receipt
            assert (await call("workspace/sessions.list",workspace_id=one))["sessions"][0]["session_id"] == sid
            assert (await call("ui/attach", **receipt))["workspace_id"] == one
            assert (await call("ui/submit", session_id=sid, content=[{"type":"text","text":"起草"}],
                               client_msg_id="q", **PROOF))["turn_id"]
            await log.wait_idle(sid)
            rows = log.get_session(sid).messages
            user = next(m.id for m in rows if m.role=="user")
            mid = next(m.id for m in rows if m.role=="assistant")
            assert (await call("workspace/artifacts.save", **receipt, title="文稿",message_id=user, **PROOF))["code"] == "NOT_FOUND"
            aid = (await call("workspace/artifacts.save", **receipt,title="文稿",message_id=mid, **PROOF))["artifact_id"]
            assert (await call("workspace/artifacts.save", **receipt,title="文稿",message_id=mid, **PROOF))["artifact_id"] == aid
            assert await call("workspace/artifacts.list",workspace_id=one) == {
                "workspace_id":one, "artifacts":[{"artifact_id":aid,"kind":"document","title":"文稿"}],"has_more":False}
            assert (await call("workspace/select",workspace_id=two,**PROOF))["workspace_id"] == two
            assert (await call("workspace/artifacts.list",workspace_id=two))["artifacts"] == []
            assert (await call("workspace/artifacts.list",workspace_id=one))["code"] == "NOT_FOUND"
            assert (await call("workspace/artifacts.get",workspace_id=two,artifact_id=aid))["code"] == "NOT_FOUND"
            assert (await call("ui/attach",session_id=sid,workspace_id=two))["code"] == "NOT_FOUND"
    finally:
        await log.close()
    app, log = fixture(path)
    try:
        async with paired(app) as call:
            assert (await call("workspace/list"))["active_workspace_id"] == two
            await call("workspace/select",workspace_id=one, **PROOF)
            assert (await call("workspace/artifacts.get",workspace_id=one,artifact_id=aid))["content"] == BODY
            assert (await call("ui/attach",session_id=sid,workspace_shared_origin_v1=True))["workspace_shared_origin_v1"] is True
        app._sessions["fixture"]["device_id"] = "two"
        async with paired(app) as call:
            assert (await call("workspace/list"))["workspaces"] == []
            assert (await call("workspace/select",workspace_id=one, **PROOF))["code"] == "NOT_FOUND"
            assert (await call("workspace/artifacts.get",workspace_id=one,artifact_id=aid))["code"] == "NOT_FOUND"
            # Existing shared chat remains visible, its source attribution cannot be claimed.
            assert "workspace_shared_origin_v1" not in await call("ui/attach",session_id=sid,workspace_shared_origin_v1=True)
            theirs = (await call("workspace/create",title="研究", **PROOF))["workspace_id"]
            assert (await call("workspace/sessions.add",workspace_id=theirs,session_id=sid, **PROOF))["code"] == "NOT_FOUND"
    finally:
        await log.close()


@pytest.mark.asyncio
async def test_browser_proof_required_each_write_and_read_only_cannot_modify(tmp_path):
    app, log = fixture(tmp_path / "sessions.db")
    try:
        async with paired(app) as call:
            one = (await call("workspace/create",title="A",**PROOF))["workspace_id"]
            assert (await call("workspace/select",workspace_id=one))["code"] == "ORIGIN_MISMATCH"
            assert (await call("workspace/select",workspace_id=one,csrf="stale"))["code"] == "ORIGIN_MISMATCH"
            assert (await call("workspace/artifacts.list",workspace_id=one,limit=51))["code"] == "INVALID_ARGUMENT"
            assert (await call("workspace/create",title="x",extra="unknown",**PROOF))["code"] == "INVALID_ARGUMENT"
            assert (await call("ui/attach",session_id=None,workspace_shared_origin_v1=True))["code"] == "ORIGIN_MISMATCH"
        app._sessions["fixture"]["read_only"] = True
        async with paired(app) as call:
            assert (await call("workspace/create",title="other",**PROOF))["code"] == "READ_ONLY_SESSION"
            assert (await call("workspace/list"))["code"] == "PERMISSION_DENIED"
    finally:
        await log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("retire", ["revoke", "expire"])
async def test_open_connection_stops_projecting_after_grant_retires(tmp_path, retire):
    app, log = fixture(tmp_path / "sessions.db")
    from vade.llm.catalog import ModelResolver
    from ..model.test_session_reasoning import A, cfg
    log.set_model_resolver(ModelResolver(cfg()))
    try:
        async with paired(app) as call:
            ws = (await call("workspace/create", title="Private", **PROOF))["workspace_id"]
            sid = (await call("ui/attach", session_id=None, **PROOF))["session_id"]
            # The exact socket already holds a named attachment. Don't wait for
            # periodic transport cleanup: the live predicate governs this frame.
            assert (await call("ui/attach", session_id=sid))["session_id"] == sid
            assert (await call("session/reasoning.get", session_id=sid))["model_id"] == A
            row = app._sessions["fixture"]
            if retire == "revoke":
                row["revoked"] = True
            else:
                row["created_at"] = 0
            assert (await call("workspace/list"))["code"] == "PERMISSION_DENIED"
            assert (await call("workspace/artifacts.list", workspace_id=ws))["code"] == "PERMISSION_DENIED"
            assert (await call("session/reasoning.get", session_id=sid))["code"] == "PERMISSION_DENIED"
    finally:
        await log.close()


@pytest.mark.asyncio
async def test_hard_deleted_source_purges_saved_document_and_membership(tmp_path):
    app, log = fixture(tmp_path / "sessions.db")
    try:
        async with paired(app) as call:
            ws = (await call("workspace/create", title="Private", **PROOF))["workspace_id"]
            sid = (await call("ui/attach", session_id=None, workspace_shared_origin_v1=True, **PROOF))["session_id"]
            await call("workspace/sessions.add", workspace_id=ws, session_id=sid, **PROOF)
            await call("ui/submit", session_id=sid, client_msg_id="origin",
                       content=[{"type": "text", "text": "make a document"}], **PROOF)
            await log.wait_idle(sid)
            mid = next(m.id for m in log.get_session(sid).messages if m.role == "assistant")
            aid = (await call("workspace/artifacts.save", workspace_id=ws, session_id=sid,
                              message_id=mid, title="Sample", **PROOF))["artifact_id"]
            assert (await call("workspace/artifacts.get", workspace_id=ws, artifact_id=aid))["content"] == BODY
            assert (await call("session/delete", session_id=sid, **PROOF))["ok"]
            assert (await call("workspace/artifacts.get", workspace_id=ws, artifact_id=aid))["code"] == "NOT_FOUND"
            assert (await call("workspace/artifacts.list", workspace_id=ws))["artifacts"] == []
            assert (await call("workspace/sessions.list", workspace_id=ws))["sessions"] == []
    finally:
        await log.close()
