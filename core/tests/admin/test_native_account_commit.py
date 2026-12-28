"""FR-9.38: disposable ASGI fixture, real credential mutation, controlled scheduling."""
from __future__ import annotations

import asyncio
import threading

from argon2 import PasswordHasher

import pytest

from vade.admin import app as admin_app, auth
from vade.admin.auth import verify_password
from vade.audit.reader import AuditReader

from .conftest import PASSWORD, bearer, client_for, login_browser, login_with_device, new_device

PATH = "/admin/api/password"
NEXT = "fresh-fixture-phrase-1"
ALTERNATE = "fresh-fixture-phrase-2"


def _body(new=NEXT, old=PASSWORD):
    return {"old_password": old, "new_password": new}


async def _native(ctx, app):
    dev, key = new_device(ctx)
    result = await login_with_device(client_for(app), ctx, dev, key)
    assert result.status_code == 200
    return dev.device_id, result.json()


def _pause_worker(monkeypatch, method, count=1):
    """Pause after real work, immediately before returning to the request's commit."""
    reached = asyncio.Event()
    release = asyncio.Event()
    number = 0
    real = admin_app.run_argon2

    async def worker(fn, *args, **kwargs):
        nonlocal number
        result = await real(fn, *args, **kwargs)
        if fn.__name__ == method:
            number += 1
            if number == count:
                reached.set()
            await release.wait()
        return result

    monkeypatch.setattr(admin_app, "run_argon2", worker)
    return reached, release


def _no_tokens(response, status=401):
    assert response.status_code == status
    assert "access_token" not in response.json() and "refresh_token" not in response.json()
    assert "set-cookie" not in response.headers


def test_concurrent_changes_with_same_old_password_only_one_commit(ctx, app, monkeypatch):
    async def exercise():
        first_device, first = await _native(ctx, app)
        second_device, second = await _native(ctx, app)
        browser = client_for(app)
        assert (await login_browser(browser, ctx)).status_code == 200
        before = ctx.setup.password_credential()
        ctx.setup.wall = lambda: (before[1] - 10_000) / 1000
        reached, release = _pause_worker(monkeypatch, "prepare_password_change", count=2)
        a = asyncio.create_task(client_for(app).post(PATH, headers=bearer(first["access_token"]), json=_body()))
        b = asyncio.create_task(client_for(app).post(PATH, headers=bearer(second["access_token"]), json=_body(ALTERNATE)))
        try:
            await asyncio.wait_for(reached.wait(), 10)
        finally:
            release.set()
        a_result, b_result = await asyncio.gather(a, b)
        assert sorted([a_result.status_code, b_result.status_code]) == [200, 401]
        winner, loser, identity, winning_password = ((a_result, b_result, first_device, NEXT)
            if a_result.status_code == 200 else (b_result, a_result, second_device, ALTERNATE))
        _no_tokens(loser)
        fresh = winner.json()
        assert fresh["ok"] and fresh["mode"] == "device"
        assert winner.headers["Cache-Control"] == "no-store"
        assert ctx.setup.password_version() > before[1]
        assert verify_password(winning_password, ctx.setup.password_hash())
        assert not verify_password(PASSWORD, ctx.setup.password_hash())
        for obsolete in (first, second):
            for field in ("access_token", "refresh_token", "refresh_jti"):
                assert fresh[field] != obsolete[field]
            assert ctx.sessions.resolve(obsolete["access_token"]) is None
            assert ctx.sessions.peek_refresh(obsolete["refresh_token"]) is None
        assert (await browser.get("/admin/api/nodes", headers={"Sec-Fetch-Site": "same-origin"})).status_code == 401
        assert ctx.sessions.resolve(fresh["access_token"]).device_id == identity
        assert ctx.sessions.peek_refresh(fresh["refresh_token"])["device_id"] == identity
        assert (await client_for(app).get("/admin/api/nodes", headers=bearer(fresh["access_token"]))).status_code == 200
        assert {d.device_id for d in ctx.devices.all()} == {first_device, second_device}
        rows = AuditReader(ctx.audit.path).query(kind="admin.password_changed")["items"]
        assert len(rows) == 1 and rows[0]["actor"] == identity
        assert all(secret not in repr(rows) for secret in (PASSWORD, NEXT, ALTERNATE, fresh["refresh_token"]))

    asyncio.run(exercise())


@pytest.mark.parametrize("interference", ["logout-all", "revoke", "replace", "expiry", "cancel"])
def test_prepared_change_cannot_commit_after_losing_its_exact_session(ctx, app, monkeypatch, interference):
    async def exercise():
        device, original = await _native(ctx, app)
        _, other = await _native(ctx, app)
        initial = ctx.setup.password_credential()
        access = bearer(original["access_token"])
        other_access = bearer(other["access_token"])
        reached, release = _pause_worker(monkeypatch, "prepare_password_change")
        pending = asyncio.create_task(client_for(app).post(PATH, headers=access, json=_body()))
        try:
            await asyncio.wait_for(reached.wait(), 10)
            if interference == "logout-all":
                result = await client_for(app).post("/admin/api/logout-all", headers=other_access)
                assert result.status_code == 200 and result.json() == {"ok": True, "revoked": 2}
                assert len(ctx.devices.all()) == 2
                for pair in (original, other):
                    assert ctx.sessions.resolve(pair["access_token"]) is None
                    assert ctx.sessions.peek_refresh(pair["refresh_token"]) is None
            elif interference == "revoke":
                result = await client_for(app).post(f"/admin/api/devices/{device}/revoke", headers=other_access)
                assert result.status_code == 200
                assert not ctx.devices.is_active(device)
            elif interference == "replace":
                current = ctx.sessions.issue(mode="device", device_id=device)
                assert ctx.sessions.resolve(current["access_token"]) is not None
            elif interference == "expiry":
                saved = ctx.sessions.resolve(original["access_token"])
                ctx.sessions._wall = lambda: saved.expires_at + 1
            else:
                pending.cancel()
        finally:
            release.set()
        if interference == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await pending
        else:
            _no_tokens(await pending)
        assert ctx.setup.password_credential() == initial
        assert not AuditReader(ctx.audit.path).query(kind="admin.password_changed")["items"]

    asyncio.run(exercise())


def test_verified_old_login_cannot_issue_in_new_epoch(ctx, app, monkeypatch):
    async def exercise():
        _, original = await _native(ctx, app)
        reached, release = _pause_worker(monkeypatch, "rehash_password")
        waiting_browser = asyncio.create_task(login_browser(client_for(app), ctx))
        try:
            await asyncio.wait_for(reached.wait(), 10)
            result = await client_for(app).post(PATH, headers=bearer(original["access_token"]), json=_body())
            assert result.status_code == 200
        finally:
            release.set()
        _no_tokens(await waiting_browser)
        assert ctx.sessions.active_count() == 1
        again = await login_browser(client_for(app), ctx, password=NEXT)
        assert again.status_code == 200

    asyncio.run(exercise())


def test_legacy_rehash_cannot_overwrite_a_committed_password(ctx, app, monkeypatch):
    async def exercise():
        _, original = await _native(ctx, app)
        doc = ctx.setup.load_admin()
        doc["password"] = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1).hash(PASSWORD)
        ctx.setup._write_admin(doc)
        reached = threading.Event()
        release = threading.Event()
        real = auth.hash_password

        def rehash(value):
            digest = real(value)
            reached.set()
            assert release.wait(10)
            return digest

        monkeypatch.setattr(auth, "hash_password", rehash)
        waiting = asyncio.create_task(login_browser(client_for(app), ctx))
        try:
            assert await asyncio.to_thread(reached.wait, 10)
            result = await client_for(app).post(PATH, headers=bearer(original["access_token"]), json=_body())
            assert result.status_code == 200
        finally:
            release.set()
        _no_tokens(await waiting)
        assert verify_password(NEXT, ctx.setup.password_hash())
        assert not AuditReader(ctx.audit.path).query(kind="admin.password_rehashed")["items"]

    asyncio.run(exercise())


def test_wrong_password_is_denied_without_implicit_login_and_audited(ctx, app):
    async def exercise():
        _, original = await _native(ctx, app)
        initial = ctx.setup.password_credential()
        result = await client_for(app).post(
            PATH, headers=bearer(original["access_token"]), json=_body(old="incorrect fixture password"),
        )
        _no_tokens(result)
        assert ctx.setup.password_credential() == initial
        assert ctx.sessions.active_count() == 1
        assert ctx.sessions.resolve(original["access_token"]) is not None
        assert ctx.sessions.peek_refresh(original["refresh_token"]) is not None
        rows = AuditReader(ctx.audit.path).query(kind="admin.step_up")["items"]
        assert len(rows) == 1 and rows[0]["code"] == "AUTH_FAILED"
        assert "incorrect fixture password" not in repr(rows)

    asyncio.run(exercise())
