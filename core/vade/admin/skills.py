"""`/admin/api/skills*` — the admin surface over C3b's `SkillLoader`.

Every read and every mutation goes through the loader: `list_all`, `preview`,
`install`, `approve`, `reject`, `rollback`, `uninstall`, `set_status`. This
module never opens `SKILL.md` and never re-implements frontmatter validation —
two copies of those rules would drift, and the loader is also the only owner of
`pending/`, `.history/`, `.trash/` and `.rejected/`.

Two things are thin here on purpose:

* the install stash. `SkillLoader.install` wants the source bytes *and* the
  preview token, while the schema's install body carries only the token. The
  token is bound to `(name, sha256(content))` by the loader, so keeping the
  source in this process for the same 60 s the loader keeps the token is not a
  second validation rule — it is the same content handed back to the same gate.
* `pending_diff`. The diff is computed here (the UI must not parse YAML), from
  bodies the loader already truncated, so a hostile 8 MB skill cannot blow up
  the response.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from ..errors import VadeError
from ..skill import local_zip
from ..skill.loader import InstallSource

__all__ = ["build_routes", "PREVIEW_TTL_S"]

#: Mirrors `SkillLoader`'s own preview TTL. Longer here would be a lie: the
#: loader refuses an expired token no matter what this stash still holds.
PREVIEW_TTL_S = 60.0
#: Bounded so a preview loop cannot grow the process's memory without limit:
#: a body is at most 1 MiB, so this caps the stash at ~16 MiB.
STASH_LIMIT = 16
REVIEW_REQUEST_BYTES = 4 * 1024
MAX_DIFF_CHARS = 20_000
#: `schema/admin-api.yaml#SkillSummary.status`. `invalid` lives in the loader's
#: `_invalid` map and never reaches a state; anything unexpected is reported as
#: unavailable rather than inventing a status the UI cannot render.
STATUSES = frozenset({"active", "pending", "disabled", "stale", "unavailable"})


@dataclass(frozen=True)
class _Staged:
    expires: float
    source: InstallSource
    etag: str = ""
    owner: str = ""  # only local ZIPs; digest of the exact signed-in access credential


@dataclass
class _VerdictLease:
    expires: float
    etag: str
    pending_etag: str
    epoch: int
    submitted: bool = False


class _PreviewStash:
    """One-shot, bounded, process-local. No raw access token or archive on disk."""

    def __init__(self) -> None:
        self._items: dict[str, _Staged] = {}

    def _prune(self) -> None:
        now = time.monotonic()
        for token in [t for t, item in self._items.items() if item.expires <= now]:
            self._items.pop(token, None)

    def put(self, token: str, source: InstallSource, owner: str, etag: str) -> None:
        self._prune()
        while len(self._items) >= STASH_LIMIT:
            self._items.pop(next(iter(self._items)))
        self._items[token] = _Staged(time.monotonic() + PREVIEW_TTL_S, source, etag, owner)

    def pop(self, token: str, owner: str) -> _Staged | None:
        self._prune()
        item = self._items.get(token)
        if item is None or item.owner and item.owner != owner:
            return None  # another caller cannot consume the owner's confirmation
        return self._items.pop(token)


def _device_owner(ctx: Any, request: Request, session: Any) -> str:
    # A loopback CLI can have mode=device without a registered signing key.
    if (request.url.scheme != "https" or session.mode != "device"
            or not session.device_id or not ctx.devices.is_active(session.device_id)
            or request.headers.getlist("cookie")
            or len(request.headers.getlist("authorization")) != 1
            or not request.headers["authorization"].lower().startswith("bearer ")):
        return ""
    return hashlib.sha256(session.token.encode()).hexdigest()


def _exclude_browser_context(request: Request) -> None:
    # Defense in depth, NOT native authentication. The load-bearing proof
    # is a live registered device access plus the current admin password.
    if any(key in request.headers for key in (
        "origin", "referer", "sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest", "sec-fetch-user"
    )):
        raise VadeError("PERMISSION_DENIED", "use the native skill review screen")


async def _review_credentials(request: Request) -> tuple[int, str]:
    content_types = request.headers.getlist("content-type")
    if (len(content_types) != 1 or
            content_types[0].split(";", 1)[0].strip().lower() != "application/json"
            or "content-encoding" in request.headers or request.url.query):
        raise VadeError("INVALID_ARGUMENT", "expected a native skill review JSON body")
    raw = bytearray()
    try:
        declared = request.headers.getlist("content-length")
        if len(declared) > 1 or (declared and int(declared[0]) < 0):
            raise ValueError()
        if declared and int(declared[0]) > REVIEW_REQUEST_BYTES:
            raise VadeError("PAYLOAD_TOO_LARGE", "skill review request exceeds 4 KiB")
        async for chunk in request.stream():
            if len(raw) + len(chunk) > REVIEW_REQUEST_BYTES:
                raise VadeError("PAYLOAD_TOO_LARGE", "skill review request exceeds 4 KiB")
            raw.extend(chunk)

        def strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result = dict(pairs)
            if len(result) != len(pairs):
                raise ValueError()
            return result

        data = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
        if not isinstance(data, dict) or data.keys() != {"revision", "password"}:
            raise ValueError()
        password = data["password"]
        if (not isinstance(password, str) or not 1 <= len(password) <= 256
                or len(password.encode("utf-8")) > 1024):
            raise ValueError()
    except (ValueError, RecursionError):
        raise VadeError("INVALID_ARGUMENT", "expected an exact revision and current password") from None
    finally:
        raw[:] = bytes(len(raw))
    return _integer(data, "revision"), password


async def _zip_upload(request: Request) -> InstallSource:
    # The global middleware already rejects an excessive Content-Length.
    if (len(request.headers.getlist("content-type")) != 1
            or request.headers["content-type"].strip().lower() != "application/zip"
            or request.headers.getlist("content-encoding")):
        raise VadeError("INVALID_ARGUMENT", "send a single unencoded application/zip body")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > local_zip.MAX_ZIP:
            raise VadeError("PAYLOAD_TOO_LARGE", "skill ZIP exceeds 1 MiB")
        data.extend(chunk)
    return InstallSource("local_zip", data=bytes(data))


def _review_response(fields: dict[str, Any], review: dict[str, Any] | None) -> JSONResponse:
    if review is not None:
        fields["zip_review"] = review
    response = JSONResponse(fields)
    if review is not None and len(response.body) > local_zip.MAX_RESPONSE:
        raise VadeError("PAYLOAD_TOO_LARGE", "skill ZIP review exceeds 5 MiB")
    return response


# ------------------------------------------------------------------ helpers
def _loader(ctx: Any) -> Any:
    loader = getattr(ctx, "skills", None)
    if loader is None:
        # A build without C3b keeps the honest 501: the schema declares these
        # routes, and "not in this build" is a label the UI can show.
        raise VadeError("UNSUPPORTED", "skill loader is not installed")
    return loader


def _status(value: Any) -> str:
    text = str(value or "")
    return text if text in STATUSES else "unavailable"


def _summary(state: Any) -> dict[str, Any]:
    """One row for `SkillSummary`. Works for `SkillState` and `SkillSummary`."""
    return {
        "name": str(getattr(state, "name", "")),
        "description": str(getattr(state, "description", "")),
        "revision": int(getattr(state, "revision", 0) or 0),
        "status": _status(getattr(state, "status", "")),
        "origin": str(getattr(state, "origin", "manual")),
        "available": bool(getattr(state, "available", True)),
        "unavailable_reason": str(getattr(state, "unavailable_reason", "") or ""),
        "last_used_at": getattr(state, "last_used_at", None),
        "fail_count": int(getattr(state, "fail_count", 0) or 0),
        "derived_from": getattr(state, "derived_from", None),
        "hardware": getattr(state, "hardware", None),
    }


def _pending_state(loader: Any, name: str) -> Any:
    """The pending proposal for `name`, or None.

    `get(include_pending=True)` returns the ACTIVE state when both exist, so the
    loader exposes `pending()` (a read-only accessor over the same map). Older
    loaders fall back to `get`, which is still correct when nothing is active.
    """
    accessor = getattr(loader, "pending", None)
    if callable(accessor):
        return accessor(name)
    state = loader.get(name, include_pending=True)
    return state if state is not None and getattr(state, "status", "") == "pending" else None


def _history(loader: Any, name: str) -> list[dict[str, Any]]:
    """Revision index from `.history/<name>/`, names only — never the content."""
    root = getattr(loader, "skills_dir", None)
    if root is None:
        return []
    directory = Path(root) / ".history" / name
    try:
        entries = sorted(directory.glob("*.md"))
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for entry in entries:
        stem = entry.stem
        if not stem.isdigit():
            continue
        try:
            size = entry.stat().st_size
        except OSError:
            continue
        rows.append({"revision": int(stem), "bytes": size})
    rows.sort(key=lambda row: row["revision"])
    return rows


def _diff(active: Any, pending: Any) -> str | None:
    before = active.body.splitlines() if active is not None else []
    after = pending.body.splitlines()
    text = "\n".join(difflib.unified_diff(
        before, after,
        fromfile=f"{pending.name}@{active.revision}" if active is not None else "/dev/null",
        tofile=f"{pending.name}@pending",
        lineterm="",
    ))
    if not text:
        return None
    return text[:MAX_DIFF_CHARS]


def _integer(body: Mapping[str, Any], field: str) -> int:
    value = body.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise VadeError("INVALID_ARGUMENT", f"{field} must be an integer")
    if value < 0:
        raise VadeError("INVALID_ARGUMENT", f"{field} must be >= 0")
    return value


def _source(body: Mapping[str, Any]) -> InstallSource:
    kind = body.get("source")
    if kind == "upload":
        content = body.get("content")
        if not isinstance(content, str) or not content.strip():
            raise VadeError("INVALID_ARGUMENT", "content is required when source=upload")
        return InstallSource(kind="text", text=content)
    if kind == "url":
        url = body.get("url")
        if not isinstance(url, str) or not url.strip():
            raise VadeError("INVALID_ARGUMENT", "url is required when source=url")
        return InstallSource(kind="url", url=url.strip())
    raise VadeError("INVALID_ARGUMENT", "source must be one of upload|url")


def _plain(value: Any) -> Any:
    """Frontmatter is YAML: a date or a custom scalar must not 500 the route."""
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return {}


def _audit(ctx: Any, session: Any, event: str, **fields: Any) -> None:
    ctx.write_audit(
        kind=event, status="ok", actor=getattr(session, "device_id", None) or "loopback_admin",
        extra=fields,
    )


# ------------------------------------------------------------------- routes
def build_routes(ctx: Any, guard: Callable[..., Any], read_json: Callable[..., Any],
                 step_up: Callable[..., Any]) -> list[Route]:
    """The `/admin/api/skills*` paths, wired onto `ctx.skills`."""
    stash = _PreviewStash()
    # Approval is independent from install. Require a fresh read by this
    # exact live reviewer; no device may approve from another's preview.
    seen: dict[tuple[str, str, int], _VerdictLease] = {}
    review_lock = threading.Lock()

    async def list_skills(request: Request) -> Response:
        guard(request)
        loader = _loader(ctx)
        # Pending IS a status the list must show (the UI approves from here);
        # `loader.list_all()` without the flag is what proves install is inert.
        items = []
        for state in loader.list_all(include_pending=True):
            item = _summary(state)
            if getattr(state, "native_review_only", False):
                item.update(description="", unavailable_reason="")
            items.append(item)
        return JSONResponse({"items": items})

    def live_device(request: Request, session: Any) -> str:
        owner = _device_owner(ctx, request, session)
        if not owner or guard(request) is not session:
            raise VadeError("PERMISSION_DENIED", "local ZIP requires an active signed-in device")
        return owner

    def reviewed(request: Request, session: Any, loader: Any, name: str,
                 revision: int) -> dict[str, Any]:
        tags = request.headers.getlist("if-match")
        if (not getattr(_pending_state(loader, name), "zip_stamp", "")
                and not any(t.startswith('"skill-zip-v1-') for t in tags)):
            return {}
        _exclude_browser_context(request)
        owner = live_device(request, session)
        epoch = ctx.setup.password_version()
        if len(tags) != 1:
            raise VadeError("TOOL_CONFLICT", "review and confirm the pending ZIP")
        # Reserve only this exact proof. Wrong/stale submissions must not
        # remove the current proof. A valid attempt cannot be queued twice.
        key = (owner, name, revision)
        with review_lock:
            lease = seen.get(key)
            if (lease is None or lease.submitted or lease.etag != tags[0] or lease.epoch != epoch
                    or lease.expires <= time.monotonic()):
                raise VadeError("TOOL_CONFLICT", "review and confirm the pending ZIP")
            lease.submitted = True

        def revalidate() -> None:
            # Called at the rename boundary UNDER the loader mutation lock.
            # A reread, timeout, or session change while queued cannot renew
            # this request. Never resolve or consume a replacement lease.
            current_owner = live_device(request, session)
            with review_lock:
                if (current_owner != owner or seen.get(key) is not lease
                        or ctx.setup.password_version() != lease.epoch or lease.expires <= time.monotonic()):
                    raise VadeError("TOOL_CONFLICT", "ZIP review expired; refresh the proposal")
                seen.pop(key)

        return {"zip_etag": lease.pending_etag, "before_zip_verdict": revalidate}

    async def preview_install(request: Request) -> Response:
        session = guard(request)
        loader = _loader(ctx)
        owner = ""
        if any(value.partition(";")[0].strip().lower() == "application/zip"
               for value in request.headers.getlist("content-type")):
            owner = live_device(request, session)
            source = await _zip_upload(request)
            live_device(request, session)
            try:
                result = loader.preview(source)
            except VadeError as exc:
                ctx.write_audit(kind="skill.zip.preview", status="denied",
                                code=exc.code, actor=session.device_id)
                raise
            live_device(request, session)
            _audit(ctx, session, "skill.zip.preview", name=result.name,
                   archive_sha12=result.zip_review["sha256"][:12], conflict=bool(result.conflict))
        else:
            try:
                source = _source(await read_json(request))
            except (ValueError, RecursionError):
                raise VadeError("INVALID_ARGUMENT", "expected skill JSON or application/zip") from None
            result = loader.preview(source)
        response = _review_response({
            "preview_token": result.preview_token,
            "name": result.name,
            "frontmatter": _plain(dict(result.frontmatter)),
            "excerpt": result.body_head,
            "missing_tools": list(result.missing_tools),
            "conflict": bool(result.conflict),
            "conflict_with": result.conflict or None,
            "valid": result.valid,
            "missing_sections": list(result.missing_sections),
            "files": list(result.files),
        }, result.zip_review)
        if result.preview_token:
            stash.put(result.preview_token, source, owner, result.zip_review["etag"] if owner else "")
        return response

    async def install(request: Request) -> Response:
        session = guard(request)
        loader = _loader(ctx)
        body = await read_json(request)
        token = body.get("preview_token")
        if not isinstance(token, str) or not token.strip():
            # 31-C5a §T4: "没有 preview_token 一律拒绝" — server side, not a
            # disabled button on the client.
            raise VadeError("INVALID_ARGUMENT",
                            "preview_token is required; call /admin/api/skills/install/preview first")
        token = token.strip()
        staged = stash.pop(token, _device_owner(ctx, request, session))
        if staged is None:
            raise VadeError("INVALID_ARGUMENT",
                            "preview_token is unknown or expired; preview the skill again")
        extra: dict[str, Any] = {}
        if staged.source.kind == "local_zip":
            def revalidate() -> None:
                if (live_device(request, session) != staged.owner
                        or staged.expires <= time.monotonic()):
                    raise VadeError("INVALID_ARGUMENT", "ZIP preview expired; preview again")

            revalidate()
            digest = hashlib.sha256(staged.source.data).hexdigest()
            if body != {"preview_token": token}:
                raise VadeError("INVALID_ARGUMENT", "only the ZIP preview_token is accepted")
            if request.headers.getlist("if-match") != [staged.etag]:
                raise VadeError("TOOL_CONFLICT", "review and confirm the exact ZIP first")
            state = loader.install(staged.source, token, before_zip_commit=revalidate)
            extra = {"source": "local_zip", "archive_sha12": digest[:12]}
        else:
            if any(t.startswith('"skill-zip-v1-') for t in request.headers.getlist("if-match")):
                raise VadeError("TOOL_CONFLICT", "skill preview does not match the ZIP")
            state = loader.install(staged.source, token)
        _audit(ctx, session, "skill.install", name=state.name, revision=state.revision, **extra)
        return JSONResponse(_summary(state))

    async def get_skill(request: Request) -> Response:
        guard(request)
        loader = _loader(ctx)
        name = request.path_params["name"]
        state = loader.get(name, include_pending=True)
        if state is None:
            raise VadeError("NOT_FOUND", f"no skill named {name!r}")
        pending = _pending_state(loader, name)
        if getattr(state, "zip_stamp", "") or getattr(pending, "zip_stamp", ""):
            # This very endpoint is available to the SPA with the same
            # device Bearer. Never leak even the generic body/diff fields.
            raise VadeError("PERMISSION_DENIED", "use the native skill review screen")
        active = loader.get(name)
        return JSONResponse({
            **_summary(state),
            "when_to_use": str(getattr(state, "when_to_use", "")),
            "triggers": list(getattr(state, "triggers", ()) or ()),
            "requires_tools": list(getattr(state, "requires_tools", ()) or ()),
            "body": getattr(state, "body", ""),
            "pending_diff": _diff(active, pending) if pending is not None else None,
            "pending_revision": getattr(pending, "revision", None),
            "history": _history(loader, str(getattr(state, "name", name))),
        })

    async def review_zip(request: Request) -> Response:
        session = guard(request)
        _exclude_browser_context(request)
        owner = live_device(request, session)
        epoch = ctx.setup.password_version()
        loader = _loader(ctx)
        name = request.path_params["name"]
        candidate = _pending_state(loader, name)
        stamp = getattr(candidate, "zip_stamp", "")
        revision, password = await _review_credentials(request)
        try:
            if live_device(request, session) != owner or ctx.setup.password_version() != epoch:
                raise VadeError("AUTH_FAILED", "skill review authorization changed")
            # Never query disk content or mint a proof on the strength of the
            # same Bearer already shared with WebView JavaScript.
            await step_up(request, password, session, action="skill.zip.review")
        finally:
            del password
        if live_device(request, session) != owner or ctx.setup.password_version() != epoch:
            raise VadeError("AUTH_FAILED", "skill review authorization changed")
        if not stamp or getattr(candidate, "revision", None) != revision:
            raise VadeError("TOOL_CONFLICT", "no matching pending ZIP; refresh the skill list")
        exact = loader.pending_zip_review(name, revision, expected_stamp=stamp)
        etag = f'"skill-zip-v1-{secrets.token_hex(32)}"'
        lease = _VerdictLease(time.monotonic() + PREVIEW_TTL_S, etag, exact["etag"], epoch)
        response = _review_response({"name": name, "pending_revision": revision}, {**exact, "etag": etag})
        _audit(ctx, session, "skill.zip.review", name=name, revision=revision)
        if live_device(request, session) != owner or ctx.setup.password_version() != epoch:
            raise VadeError("AUTH_FAILED", "skill review authorization changed")
        with review_lock:
            seen.pop((owner, name, revision), None)
            while len(seen) >= STASH_LIMIT:
                seen.pop(next(iter(seen)))
            seen[owner, name, revision] = lease
        return response

    async def patch_skill(request: Request) -> Response:
        session = guard(request)
        loader = _loader(ctx)
        name = request.path_params["name"]
        body = await read_json(request)
        status = body.get("status")
        if status not in ("active", "disabled"):
            raise VadeError("INVALID_ARGUMENT",
                            "status must be active|disabled; use approve to accept a proposal")
        state = loader.set_status(name, str(status))
        _audit(ctx, session, "skill.status", name=name, status=status)
        return JSONResponse(_summary(state))

    async def delete_skill(request: Request) -> Response:
        session = guard(request)
        loader = _loader(ctx)
        name = request.path_params["name"]
        if getattr(_pending_state(loader, name), "zip_stamp", ""):
            raise VadeError("TOOL_CONFLICT", "review and reject the pending ZIP first")
        loader.uninstall(name)
        _audit(ctx, session, "skill.uninstall", name=name)
        return JSONResponse({"ok": True})

    async def approve_skill(request: Request) -> Response:
        session = guard(request)
        loader = _loader(ctx)
        name = request.path_params["name"]
        body = await read_json(request)
        revision = _integer(body, "revision")
        # The revision the reviewer saw is a CAS token, and the loader checks it
        # inside the lock that also moves the proposal. Comparing
        # `pending.revision` here and calling `approve` after would be a TOCTOU:
        # an install landing in between promotes bytes nobody read.
        state = loader.approve(name, expect_revision=revision,
                               **reviewed(request, session, loader, name, revision))
        _audit(ctx, session, "skill.approve", name=name, revision=state.revision,
               reviewed_revision=revision)
        return JSONResponse(_summary(state))

    async def reject_skill(request: Request) -> Response:
        session = guard(request)
        loader = _loader(ctx)
        name = request.path_params["name"]
        body = await read_json(request)
        revision = _integer(body, "revision")
        reason = body.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise VadeError("INVALID_ARGUMENT", "reason is required to reject a proposal")
        loader.reject(name, reason.strip()[:300], expect_revision=revision,
                      **reviewed(request, session, loader, name, revision))
        _audit(ctx, session, "skill.reject", name=name, revision=revision)
        return JSONResponse({"ok": True})

    async def rollback_skill(request: Request) -> Response:
        session = guard(request)
        loader = _loader(ctx)
        name = request.path_params["name"]
        body = await read_json(request)
        to_revision = _integer(body, "to_revision")
        state = loader.rollback(name, to_revision)
        _audit(ctx, session, "skill.rollback", name=name, revision=state.revision,
               from_revision=to_revision)
        return JSONResponse(_summary(state))

    return [
        # `/install*` must precede `/{name}`: Starlette matches in order, and
        # `install` is not a skill name.
        Route("/admin/api/skills", list_skills, methods=["GET"]),
        Route("/admin/api/skills/install/preview", preview_install, methods=["POST"]),
        Route("/admin/api/skills/install", install, methods=["POST"]),
        Route("/admin/api/skills/{name}", get_skill, methods=["GET"]),
        Route("/admin/api/skills/{name}", patch_skill, methods=["PATCH"]),
        Route("/admin/api/skills/{name}", delete_skill, methods=["DELETE"]),
        Route("/admin/api/skills/{name}/review", review_zip, methods=["POST"]),
        Route("/admin/api/skills/{name}/approve", approve_skill, methods=["POST"]),
        Route("/admin/api/skills/{name}/reject", reject_skill, methods=["POST"]),
        Route("/admin/api/skills/{name}/rollback", rollback_skill, methods=["POST"]),
    ]
