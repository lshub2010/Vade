"""C-08 RFC-0033: in-process ASGI, real admin challenge, loader and audit.

Fixtures are inert text, private per-test device keys and temporary stores.
This does not assert TLS transport, native picker or a rendered UI.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import re
import threading
from types import SimpleNamespace

import pytest
import yaml

from vade.admin import skills
from vade.admin.app import create_admin_app
from vade.skill import local_zip
from vade.skill.loader import SkillLoader

from ..test_skill.helpers import skill_text, zip_bytes
from .conftest import ORIGIN, PASSWORD, bearer, client_for, login_browser, login_with_device, new_device
from .test_admin_flood_and_layout import _audit_rows

SKILLS = "/admin/api/skills"
INSTALL = SKILLS + "/install"
PREVIEW = INSTALL + "/preview"
DETAIL = SKILLS + "/kb-guide"
REVIEW = DETAIL + "/review"
ZIP = {"Content-Type": "application/zip"}
BODY = skill_text(requires=["notes/read"], body_suffix="无脚本的正文 🧭\n" * 1200)
NOTE = '<p>参考原文</p> [example](https://example.invalid/) "αβ"\n'
DATA = zip_bytes({"SKILL.md": BODY, "references/one.md": NOTE})


async def _login(client, ctx):
    device, key = new_device(ctx)
    result = await login_with_device(client, ctx, device, key)
    assert result.status_code == 200
    return bearer(result.json()["access_token"])


def _app(ctx, tmp_path):
    ctx.skills = SkillLoader(tmp_path / "skills", tool_snapshot=[])
    return create_admin_app(ctx)


async def _preview(client, auth, data=DATA):
    response = await client.post(PREVIEW, content=data, headers={**auth, **ZIP})
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert "access-control-allow-origin" not in response.headers
    return response.json()


async def _review(client, auth, revision=0, *, password=PASSWORD):
    return await client.post(REVIEW, headers=auth, json={"revision": revision, "password": password})


def _post(preview, auth):
    return {"json": {"preview_token": preview["preview_token"]},
            "headers": {**auth, "If-Match": preview["zip_review"]["etag"]}}


def test_device_exact_review_pending_approve_history_and_audit(ctx, tmp_path, monkeypatch):
    def no_remote(*args, **kwargs):
        raise AssertionError("offline archive must not load URLs")

    monkeypatch.setattr("vade.skill.loader._download", no_remote)
    app = _app(ctx, tmp_path)

    async def scenario():
        async with client_for(app) as client:
            auth = await _login(client, ctx)
            preview = await _preview(client, auth)
            review = preview["zip_review"]
            assert preview["files"] == ["references/one.md"]
            assert preview["missing_tools"] == ["notes/read"]
            assert preview["valid"] and not preview["conflict"]
            assert review["document"] == BODY and review["entries"][1]["text"] == NOTE
            assert review["sha256"] == hashlib.sha256(DATA).hexdigest()
            assert re.fullmatch('"skill-zip-v1-[0-9a-f]{64}"', review["etag"])
            assert review["sha256"] not in review["etag"]
            assert not (tmp_path / "skills").exists()

            post = _post(preview, auth)
            response = await client.post(INSTALL, **post)
            assert response.status_code == 200 and response.json()["status"] == "pending"
            assert (await client.post(INSTALL, **post)).status_code == 400
            assert not ctx.skills.catalog()
            again = await _preview(client, auth)
            assert again["conflict_with"] == "pending" and not again["preview_token"]
            decision = {"headers": post["headers"], "json": {"revision": response.json()["revision"]}}
            assert (await client.post(DETAIL + "/approve", **decision)).status_code == 409
            assert (await client.delete(DETAIL, headers=auth)).status_code == 409
            ctx.skills.reload()
            detail = (await _review(client, auth)).json()
            exact = detail["zip_review"]
            assert exact["etag"] != review["etag"]
            assert {**exact, "etag": review["etag"]} == review and "preview_token" not in detail
            assert (await client.post(DETAIL + "/approve", **decision)).status_code == 409
            assert (await client.post(DETAIL + "/approve", headers=auth, json={"revision": 0})).status_code == 409
            decision["headers"]["If-Match"] = exact["etag"]
            assert not ctx.skills.catalog()
            accepted = await client.post(DETAIL + "/approve", **decision)
            assert accepted.status_code == 200 and accepted.json()["status"] == "active"
            assert (await client.post(DETAIL + "/approve", **decision)).status_code != 200
            assert (tmp_path / "skills/.history/kb-guide/1.md").read_bytes() == BODY.encode()
            assert (tmp_path / "skills/kb-guide/references/one.md").read_bytes() == NOTE.encode()
            assert len(ctx.skills.catalog()) == 1
            assert "zip_review" not in (await client.get(DETAIL, headers=auth)).json()
            assert (await _preview(client, auth))["conflict_with"] == "active"
            return auth["Authorization"].split()[1], preview["preview_token"], review["etag"]

    secrets = asyncio.run(scenario())
    assert not ctx.audit_failures
    events = []
    for kind, count in [("skill.zip.preview", 3), ("skill.install", 1), ("skill.zip.review", 1), ("skill.approve", 1)]:
        rows = _audit_rows(ctx.audit.path, kind=kind)
        assert len(rows) == count
        events.extend(rows)
    audit = json.dumps(events, ensure_ascii=False)
    assert not any(t in audit for t in (*secrets, PASSWORD, NOTE, "无脚本的正文"))


def test_device_isolation_no_cookie_cli_non_tls_or_cross_device_consumption(ctx, tmp_path):
    app = _app(ctx, tmp_path)

    async def scenario():
        async with client_for(app) as client, client_for(app) as browser:
            owner = await _login(client, ctx)
            other = await _login(client, ctx)
            assert (await login_browser(browser, ctx)).status_code == 200
            cookie = {"Sec-Fetch-Site": "same-origin"}
            denied = await browser.post(PREVIEW, headers={**cookie, **ZIP}, content=DATA)
            assert denied.status_code == 403 and denied.json()["code"] == "READ_ONLY_SESSION"
            cli = bearer(ctx.sessions.issue(mode="device")["access_token"])
            for headers in [cli, {**owner, "Cookie": "other=1"}, {"Origin": ORIGIN}]:
                result = await client.post(PREVIEW, headers={**ZIP, **headers}, content=DATA)
                assert result.status_code in (401, 403)
            result = await client.post("http://127.0.0.1:8444" + PREVIEW,
                                       headers={**ZIP, **owner}, content=DATA)
            assert result.status_code == 403
            preview = await _preview(client, owner)
            for who in (other, cli, {**owner, "Cookie": "other=1"}):
                result = await client.post(INSTALL, **_post(preview, who))
                assert result.status_code != 200 and preview["preview_token"] not in result.text
            assert (await client.post(INSTALL, **_post(preview, owner))).status_code == 200
            for c, headers in ((browser, cookie), (client, cli), (client, owner)):
                detail = await c.get(DETAIL, headers=headers)
                assert detail.status_code == 403
                assert "zip_review" not in detail.text and "参考原文" not in detail.text
                assert "无脚本的正文" not in detail.text
                listing = await c.get(SKILLS, headers=headers)
                assert listing.status_code == 200
                assert listing.json()["items"][0]["description"] == ""
                assert "参考原文" not in listing.text and "无脚本的正文" not in listing.text
            owner_detail = await _review(client, owner)
            owner_tag = owner_detail.json()["zip_review"]["etag"]
            decision = {"headers": {**other, "If-Match": owner_tag}, "json": {"revision": 0}}
            assert (await client.post(DETAIL + "/approve", **decision)).status_code == 409
            other_detail = await _review(client, other)
            assert other_detail.status_code == 200
            assert (await client.post(DETAIL + "/approve", **decision)).status_code == 409
            decision["headers"]["If-Match"] = other_detail.json()["zip_review"]["etag"]
            assert (await client.post(DETAIL + "/approve", **decision)).status_code == 200

    asyncio.run(scenario())


def test_expiry_owner_rotation_and_unique_review_after_rejection(ctx, tmp_path, monkeypatch):
    app = _app(ctx, tmp_path)

    async def scenario():
        async with client_for(app) as client:
            device, key = new_device(ctx)

            async def login():
                return bearer((await login_with_device(client, ctx, device, key)).json()["access_token"])

            owner = await login()
            first = await _preview(client, owner)
            owner = await login()
            assert (await client.post(INSTALL, **_post(first, owner))).status_code == 400
            monkeypatch.setattr(skills, "PREVIEW_TTL_S", 0)
            expired = await _preview(client, owner)
            assert (await client.post(INSTALL, **_post(expired, owner))).status_code == 400
            monkeypatch.setattr(skills, "PREVIEW_TTL_S", 60)
            before = await _preview(client, owner)
            assert (await client.post(INSTALL, **_post(before, owner))).status_code == 200
            monkeypatch.setattr(skills, "PREVIEW_TTL_S", 0)
            stale = (await _review(client, owner)).json()["zip_review"]["etag"]
            assert (await client.post(DETAIL + "/approve", headers={**owner, "If-Match": stale},
                                      json={"revision": 0})).status_code == 409
            monkeypatch.setattr(skills, "PREVIEW_TTL_S", 60)
            current = (await _review(client, owner)).json()["zip_review"]["etag"]
            assert current != stale
            headers = {**owner, "If-Match": current}
            rejection = await client.post(DETAIL + "/reject", headers=headers,
                                          json={"revision": 0, "reason": "test"})
            assert rejection.status_code == 200 and not ctx.skills.list_all(include_pending=True)
            after = await _preview(client, owner)
            assert before["zip_review"]["sha256"] == after["zip_review"]["sha256"]
            assert before["zip_review"]["etag"] != after["zip_review"]["etag"]
            assert (await client.post(INSTALL, **_post(after, owner))).status_code == 200
            await _review(client, owner)
            assert (await client.post(DETAIL + "/approve", headers=headers, json={"revision": 0})).status_code == 409
            assert ctx.skills.pending("kb-guide") and not ctx.skills.catalog()

    asyncio.run(scenario())


def test_password_commit_revokes_pending_zip_review_and_requires_fresh_step_up(ctx, tmp_path):
    app = _app(ctx, tmp_path)
    replacement = "fresh-local-test-phrase"

    async def scenario():
        async with client_for(app) as client:
            device, key = new_device(ctx)
            original = await login_with_device(client, ctx, device, key)
            assert original.status_code == 200
            owner = bearer(original.json()["access_token"])
            staged = await client.post(INSTALL, **_post(await _preview(client, owner), owner))
            assert staged.status_code == 200
            revision = staged.json()["revision"]
            review = await _review(client, owner, revision)
            assert review.status_code == 200
            old_tag = review.json()["zip_review"]["etag"]

            changed = await client.post("/admin/api/password", headers=owner, json={
                "old_password": PASSWORD, "new_password": replacement,
            })
            assert changed.status_code == 200
            stale = await client.post(DETAIL + "/approve", headers={**owner, "If-Match": old_tag},
                                      json={"revision": revision})
            assert stale.status_code == 401
            assert not ctx.skills.catalog()

            fresh_login = await login_with_device(client, ctx, device, key, password=replacement)
            assert fresh_login.status_code == 200
            renewed = bearer(fresh_login.json()["access_token"])
            no_proof = await client.post(DETAIL + "/approve", headers={**renewed, "If-Match": old_tag},
                                         json={"revision": revision})
            assert no_proof.status_code == 409
            rejected = await _review(client, renewed, revision)
            assert rejected.status_code == 401 and NOTE not in rejected.text
            assert ctx.skills.pending("kb-guide") and not ctx.skills.catalog()

            reviewed = await _review(client, renewed, revision, password=replacement)
            assert reviewed.status_code == 200
            tag = reviewed.json()["zip_review"]["etag"]
            assert tag != old_tag
            approved = await client.post(DETAIL + "/approve", headers={**renewed, "If-Match": tag},
                                         json={"revision": revision})
            assert approved.status_code == 200 and approved.json()["status"] == "active"

    asyncio.run(scenario())


def test_missing_duplicate_wrong_tags_and_extra_body_never_confirm(ctx, tmp_path):
    app = _app(ctx, tmp_path)

    async def scenario():
        async with client_for(app) as client:
            auth = await _login(client, ctx)
            for change in ("missing", "duplicate", "wrong", "extra"):
                preview = await _preview(client, auth)
                post = _post(preview, auth)
                if change == "missing":
                    post["headers"].pop("If-Match")
                if change == "wrong":
                    post["headers"]["If-Match"] = '"not-current"'
                if change == "duplicate":
                    post["headers"] = [*post["headers"].items(), ("If-Match", preview["zip_review"]["etag"])]
                if change == "extra":
                    post["json"]["content"] = "different"
                result = await client.post(INSTALL, **post)
                assert result.status_code in (400, 409)
                assert preview["preview_token"] not in result.text
                assert (await client.post(INSTALL, **_post(preview, auth))).status_code == 400
            assert not ctx.skills.list_all(include_pending=True)

    asyncio.run(scenario())


def test_raw_protocol_caps_and_recheck_after_upload(ctx, tmp_path, monkeypatch):
    app = _app(ctx, tmp_path)

    async def scenario():
        async with client_for(app) as client:
            auth = await _login(client, ctx)
            headers = {**auth, **ZIP}

            async def large():
                yield b"x" * (1 << 20)
                yield b"y"

            for data in [b"x" * ((1 << 20) + 1), large()]:
                reply = await client.post(PREVIEW, headers=headers, content=data)
                assert reply.status_code == 413 and reply.json()["code"] == "PAYLOAD_TOO_LARGE"
            for h in [{**headers, "Content-Encoding": "gzip"},
                      {**auth, "Content-Type": "application/octet-stream"},
                      [*headers.items(), ("Content-Type", "application/zip")]]:
                reply = await client.post(PREVIEW, headers=h, content=DATA)
                assert reply.status_code == 400
            bad = await client.post(PREVIEW, headers=headers, content=zip_bytes({"other.txt": "note"}))
            assert bad.status_code == 400 and bad.json()["code"] == "INVALID_ARGUMENT"
            monkeypatch.setattr(skills.local_zip, "MAX_RESPONSE", 512)
            assert (await client.post(PREVIEW, headers=headers, content=DATA)).status_code == 413

            async def expired():
                yield DATA[:20]
                ctx.sessions.revoke(auth["Authorization"].split()[1])
                yield DATA[20:]

            result = await client.post(PREVIEW, headers=headers, content=expired())
            assert result.status_code == 401 and "zip_review" not in result.text
            assert not (tmp_path / "skills").exists()

    asyncio.run(scenario())


def test_json_paths_unchanged_and_schema_declares_zip(ctx, tmp_path, monkeypatch):
    app = _app(ctx, tmp_path)
    schema_path = Path(__file__).resolve().parents[3] / "schema/admin-api.yaml"
    schema = yaml.safe_load(schema_path.read_text(encoding="utf-8"))
    media = schema["paths"][PREVIEW]["post"]["requestBody"]["content"]
    assert media["application/json"]["schema"]["properties"]["source"]["enum"] == ["upload", "url"]
    assert media["application/zip"]["schema"]["maxLength"] == 1 << 20
    assert "zip_review" not in schema["paths"][SKILLS + "/{name}"]["get"]["responses"]["200"][
        "content"]["application/json"]["schema"]["properties"]
    review_post = schema["paths"][SKILLS + "/{name}/review"]["post"]
    assert review_post["security"] == [{"bearerAuth": []}]
    assert review_post["requestBody"]["content"]["application/json"]["schema"]["required"] == [
        "revision", "password"
    ]
    monkeypatch.setattr("vade.skill.loader._download", lambda url: skill_text("offline-fixture").encode())

    async def scenario():
        async with client_for(app) as client:
            auth = await _login(client, ctx)
            for body in [{"source": "upload", "content": skill_text()},
                         {"source": "url", "url": "https://example.invalid/skill.md"}]:
                response = await client.post(PREVIEW, headers=auth, json=body)
                assert response.status_code == 200 and "zip_review" not in response.json()
                post = {"preview_token": response.json()["preview_token"]}
                assert (await client.post(INSTALL, headers=auth, json=post)).status_code == 200

    asyncio.run(scenario())


def test_both_receipts_lost_remains_quarantined_after_core_restart(ctx, tmp_path):
    app = _app(ctx, tmp_path)

    async def scenario():
        async with client_for(app) as client:
            auth = await _login(client, ctx)
            preview = await _preview(client, auth)
            assert (await client.post(INSTALL, **_post(preview, auth))).status_code == 200
            directory = tmp_path / "skills" / "pending" / local_zip.NAMESPACE / "kb-guide"
            for sidecar in (local_zip.STAMP, local_zip.REVIEW_ID):
                (directory / sidecar).rename(tmp_path / sidecar)
            assert (directory / "SKILL.md").read_text(encoding="utf-8") == BODY
            assert not (tmp_path / "skills/pending/kb-guide").exists()
        # Recreate both the loader's pending index and the API's review cache.
        restarted = _app(ctx, tmp_path)
        ctx.skills.reload()
        async with client_for(restarted) as client, client_for(restarted) as browser:
            auth = await _login(client, ctx)
            assert (await login_browser(browser, ctx)).status_code == 200
            browser_headers = {"Sec-Fetch-Site": "same-origin"}
            row = (await browser.get(SKILLS, headers=browser_headers)).json()["items"][0]
            assert row["status"] == "pending" and not row["description"]
            for response, expected in ((await _review(client, auth), 409),
                                       (await browser.get(DETAIL, headers=browser_headers), 403),
                                       (await client.get(DETAIL, headers=auth), 403)):
                assert response.status_code == expected
                assert "无脚本的正文" not in response.text and "参考原文" not in response.text
                assert ".local-zip" not in response.text
            for mode in ["approve", "reject"]:
                body = {"revision": 0}
                if mode == "reject":
                    body["reason"] = "restore check"
                for headers in [auth, _post(preview, auth)["headers"]]:
                    reply = await client.post(DETAIL + "/" + mode, headers=headers, json=body)
                    assert reply.status_code == 409
            assert (await client.delete(DETAIL, headers=auth)).status_code == 409
            assert not ctx.skills.catalog()
            assert directory.exists() and not (tmp_path / "skills/kb-guide").exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("method", ["approve", "reject"])
@pytest.mark.parametrize("authority_change", ["access", "device", "deadline"])
def test_verdict_revalidates_after_waiting_for_loader_lock(ctx, tmp_path, monkeypatch,
                                                        method, authority_change):
    app = _app(ctx, tmp_path)
    initial = [1000.0]
    monkeypatch.setattr(skills, "time", SimpleNamespace(monotonic=lambda: initial[0]))

    async def scenario():
        async with client_for(app) as client:
            device, key = new_device(ctx)
            result = await login_with_device(client, ctx, device, key)
            token = result.json()["access_token"]
            auth = bearer(token)
            preview = await _preview(client, auth)
            assert (await client.post(INSTALL, **_post(preview, auth))).status_code == 200
            detail = await _review(client, auth)
            assert detail.status_code == 200
            old_tag = detail.json()["zip_review"]["etag"]
            reviewed_headers = {**auth, "If-Match": old_tag}
            original = getattr(ctx.skills, method)
            routed, locked = threading.Event(), threading.Event()
            exceptions = []

            def queued(*args, **kwargs):
                # Route has already consumed a valid lease and admitted this
                # request. The real loader mutation now queues on its lock.
                assert kwargs["before_zip_verdict"] is not None
                routed.set()
                return original(*args, **kwargs)

            def blocker():
                try:
                    with ctx.skills._lock:
                        locked.set()
                        assert routed.wait(5)
                        if authority_change == "access":
                            ctx.sessions.revoke(token)
                        elif authority_change == "device":
                            assert ctx.devices.revoke(device.device_id)
                        else:
                            initial[0] += skills.PREVIEW_TTL_S
                except BaseException as exc:
                    exceptions.append(exc)

            monkeypatch.setattr(ctx.skills, method, queued)
            other = threading.Thread(target=blocker)
            other.start()
            try:
                assert locked.wait(5)
                body = {"revision": 0}
                if method == "reject":
                    body["reason"] = "test decision"
                reply = await client.post(DETAIL + "/" + method, json=body,
                                          headers=reviewed_headers)
                expected = (409,) if authority_change == "deadline" else (401, 403)
                assert reply.status_code in expected
                assert "test decision" not in reply.text and token not in reply.text
            finally:
                other.join(timeout=5)
            assert not other.is_alive() and not exceptions
            assert ctx.skills.pending("kb-guide") is not None
            assert not ctx.skills.catalog()
            assert not list((tmp_path / "skills/.rejected").glob("*"))
            assert not _audit_rows(ctx.audit.path, kind="skill." + method)
            if authority_change == "deadline":
                # A freshly read proposal is actionable; the stale request
                # did not destroy the candidate or make the old lease live.
                read_again = await _review(client, auth)
                assert read_again.status_code == 200
                next_tag = read_again.json()["zip_review"]["etag"]
                assert next_tag != old_tag
                assert (await client.post(DETAIL + "/" + method, json=body,
                                          headers=reviewed_headers)).status_code == 409
                assert (await client.post(DETAIL + "/" + method, json=body,
                                          headers={**auth, "If-Match": next_tag})).status_code == 200

    asyncio.run(scenario())


def _no_pending_contents(response, *, preview=None):
    body = response.json()
    assert not {"zip_review", "body", "pending_diff", "etag", "preview_token", "password"} & body.keys()
    assert "无脚本的正文" not in response.text and "参考原文" not in response.text
    if preview is not None:
        assert preview["preview_token"] not in response.text
        assert preview["zip_review"]["etag"] not in response.text


def test_webview_with_same_bearer_and_forged_native_hint_no_review(ctx, tmp_path):
    app = _app(ctx, tmp_path)

    async def scenario():
        async with client_for(app) as client, client_for(app) as browser:
            auth = await _login(client, ctx)
            preview = await _preview(client, auth)
            assert (await client.post(INSTALL, **_post(preview, auth))).status_code == 200
            web = {**auth, "Origin": ORIGIN, "Referer": ORIGIN + "/admin",
                   "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors"}
            for headers in (web, auth):
                denied = await client.get(DETAIL, headers=headers)
                assert denied.status_code == 403
                _no_pending_contents(denied, preview=preview)
                public = (await client.get(SKILLS, headers=headers)).json()["items"]
                assert public[0]["status"] == "pending" and not public[0]["description"]
                assert "notes/read" not in str(public)
            # Browser context denial is additional; the password factor does
            # the actual authentication even if browser metadata is removed.
            correct = {"revision": 0, "password": PASSWORD}
            for marker in ("Origin", "Referer", "Sec-Fetch-Site", "Sec-Fetch-Mode"):
                denied = await client.post(REVIEW, headers={**auth, marker: web[marker]}, json=correct)
                assert denied.status_code == 403
                _no_pending_contents(denied)
            for body, expected in [({"revision": 0}, 400),
                                   ({"revision": 0, "password": "wrong key fixture"}, 401)]:
                denied = await client.post(REVIEW, headers={**auth, "X-Ac-Client": "native"}, json=body)
                assert denied.status_code == expected
                _no_pending_contents(denied)
                assert body.get("password", PASSWORD) not in denied.text
            cli = bearer(ctx.sessions.issue(mode="device")["access_token"])
            denied = await client.post(REVIEW, headers=cli, json=correct)
            assert denied.status_code == 403
            assert (await login_browser(browser, ctx)).status_code == 200
            denied = await browser.post(REVIEW, headers={"Sec-Fetch-Site": "same-origin"}, json=correct)
            assert denied.status_code == 403 and denied.json()["code"] == "READ_ONLY_SESSION"
            _no_pending_contents(denied)
            assert (await client.get(REVIEW, headers=auth)).status_code == 405
            good = await _review(client, auth)
            assert good.status_code == 200
            assert good.headers["cache-control"] == "no-store"
            assert good.headers["x-content-type-options"] == "nosniff"
            proof = good.json()["zip_review"]["etag"]
            decision = {"revision": 0}
            # Even a tagged browser request cannot consume a native proof.
            blocked = await client.post(DETAIL + "/approve", headers={**web, "If-Match": proof}, json=decision)
            assert blocked.status_code == 403
            _no_pending_contents(blocked)
            assert proof not in blocked.text and PASSWORD not in good.text
            final = await client.post(DETAIL + "/approve", headers={**auth, "If-Match": proof}, json=decision)
            assert final.status_code == 200

    asyncio.run(scenario())


def test_native_review_bounded_json_and_shared_stepup_budget(ctx, tmp_path):
    app = _app(ctx, tmp_path)

    async def scenario():
        async with client_for(app) as client:
            auth = await _login(client, ctx)
            preview = await _preview(client, auth)
            assert (await client.post(INSTALL, **_post(preview, auth))).status_code == 200

            async def large():
                yield b"x" * skills.REVIEW_REQUEST_BYTES
                yield b"y"

            headers = {**auth, "Content-Type": "application/json"}
            for body in [b"x" * (skills.REVIEW_REQUEST_BYTES + 1), large()]:
                reply = await client.post(REVIEW, headers=headers, content=body)
                assert reply.status_code == 413
                _no_pending_contents(reply)
            for data in ({"revision": True, "password": PASSWORD},
                         {"revision": 0, "password": "x" * 257},
                         {"revision": 0, "password": PASSWORD, "name": "elsewhere"}):
                reply = await client.post(REVIEW, headers=auth, json=data)
                assert reply.status_code == 400
                _no_pending_contents(reply)
            reply = await client.post(REVIEW, headers=headers,
                                      content=b'{"revision":0,"revision":1,"password":"fixture"}')
            assert reply.status_code == 400
            assert (await _review(client, auth, revision=1)).status_code == 409
            for _ in range(4):
                denied = await client.post(REVIEW, headers=auth, json={"revision": 0, "password": "wrong fixture"})
                assert denied.status_code == 401
                _no_pending_contents(denied)
            # Spend the final try on the existing device step-up, not ZIP.
            denied = await client.post("/admin/api/devices/ticket", headers=auth, json={"password": "wrong fixture"})
            assert denied.status_code == 401
            denied = await _review(client, auth)
            assert denied.status_code == 429 and denied.json()["code"] == "ADMIN_LOCKED"
            _no_pending_contents(denied)
            return auth["Authorization"].split()[1]

    token = asyncio.run(scenario())
    rows = _audit_rows(ctx.audit.path, kind="admin.step_up")
    assert len(rows) == 5
    assert [row["extra"]["action"] for row in rows] == ["skill.zip.review"] * 4 + ["device.ticket"]
    assert not _audit_rows(ctx.audit.path, kind="skill.zip.review")
    data = json.dumps(rows, ensure_ascii=False)
    assert not any(secret in data for secret in (PASSWORD, "wrong fixture", token))


@pytest.mark.parametrize("changed", ["archive", "password_epoch", "access"])
def test_no_review_leak_when_pending_or_authority_changes_during_stepup(ctx, tmp_path, monkeypatch, changed):
    from vade.admin import app as admin_app
    from vade.skill.loader import InstallSource

    app = _app(ctx, tmp_path)
    verify = admin_app.verify_password_async

    async def scenario():
        async with client_for(app) as client:
            auth = await _login(client, ctx)
            preview = await _preview(client, auth)
            assert (await client.post(INSTALL, **_post(preview, auth))).status_code == 200

            async def change_while_checking(password, password_hash):
                verified = await verify(password, password_hash)
                assert verified is True
                if changed == "archive":
                    # Simulate another *already authorized* operator finishing
                    # independently. The replacement happens to reuse rev 0.
                    current = ctx.skills.pending("kb-guide")
                    text = ctx.skills.pending_zip_review("kb-guide", current.revision)
                    ctx.skills.reject("kb-guide", expect_revision=current.revision, zip_etag=text["etag"],
                                      before_zip_verdict=lambda: None)
                    source = InstallSource("local_zip", data=zip_bytes({"SKILL.md": skill_text()}))
                    another = ctx.skills.preview(source)
                    state = ctx.skills.install(source, another.preview_token, before_zip_commit=lambda: None)
                    assert state.revision == current.revision
                elif changed == "password_epoch":
                    old = ctx.setup.password_version()
                    monkeypatch.setattr(type(ctx.setup), "password_version", lambda self: old + 1)
                else:
                    ctx.sessions.revoke(auth["Authorization"].split()[1])
                return verified

            monkeypatch.setattr(admin_app, "verify_password_async", change_while_checking)
            response = await _review(client, auth)
            assert response.status_code == (409 if changed == "archive" else 401), response.text
            _no_pending_contents(response, preview=preview)
            assert PASSWORD not in response.text
            assert ctx.skills.pending("kb-guide") is not None
            assert not _audit_rows(ctx.audit.path, kind="skill.zip.review")

    asyncio.run(scenario())
