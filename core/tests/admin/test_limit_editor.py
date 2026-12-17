"""§7.9: device-only bounded edits, truthful delivery and both catalog paths."""
import re

import pytest

from tests.test_skill.helpers import write_skill
from vade.admin.app import LIMIT_EDITOR, create_admin_app
from vade.app import App, install_components
from vade.config import load_config
from vade.llm.base import Delta
from vade.llm.mock import MockLLMProvider
from vade.loop.catalog import is_catalog_message
from vade.skill.render import CATALOG_HEADER

from .conftest import ORIGIN, PASSWORD, bearer, client_for, login_browser
from .test_config_plane import items_of, loaded, token_for, wire


PATH = "/admin/api/config"
BUDGET = "evolve.daily_token_budget"
CATALOG = "skills.l0_token_budget"
BOUNDS = {
    "memory.recall_k_max": (1, 20),
    "memory.recall_token_limit": (200, 2_000),
    "evolve.flush_min_turns": (2, 20),
    "evolve.session_char_limit": (600, 20_000),
    BUDGET: (0, 1_000_000),
    "evolve.daily_budget_skills": (0, 20),
    "evolve.session_budget_skills": (0, 3),
    CATALOG: (1_000, 8_000),
}


@pytest.mark.asyncio
async def test_policy_editor_enforces_bounds_sources_etags_and_zero_confirmation(tmp_path):
    assert LIMIT_EDITOR == BOUNDS
    ctx, app = wire(tmp_path)
    try:
        async with client_for(app) as admin:
            headers = bearer(await token_for(admin, ctx))

            async def read():
                return items_of((await admin.get(PATH, headers=headers)).json())

            rows = await read()
            for key, (lo, hi) in BOUNDS.items():
                row = rows[key]
                assert row["mode"] == "hot" and row["writable"] is True
                assert (row["min"], row["max"]) == (lo, hi)
                tag = row["etag"]
                assert re.fullmatch('"limit-v1-[0-9a-f]{32}"', tag)
                edit = {**headers, "If-Match": tag}
                data = {"key": key, "value": lo, "confirm": True}
                if key != BUDGET:
                    assert (await admin.put(PATH, headers=headers, json=data)).status_code == 409
                assert (await admin.put(PATH, headers={**headers, "If-Match": "*"}, json=data)).status_code == 409
                for invalid in (lo-1, hi+1, True, str(lo), lo+0.5):
                    assert (await admin.put(PATH, headers=edit, json={**data, "value": invalid})).status_code == 400
                if key == BUDGET:
                    missing = await admin.put(PATH, headers=edit, json={"key": key, "value": 0})
                    assert missing.status_code == 409 and "CONFIRM_REQUIRED" in missing.text
                    assert "stops generation" not in missing.text
                changed = await admin.put(PATH, headers=edit, json=data)
                assert changed.status_code == 200
                result = changed.json()
                assert result["needs_restart"] and not result["applied"]
                if key != CATALOG:
                    assert result["delivery"] == "not_sent"
                else:
                    assert "delivery" not in result
                updated = (await read())[key]
                assert updated["etag"] != tag and updated["value"] == lo and updated["source"] == "overrides"
                assert (await admin.put(PATH, headers=edit, json=data)).status_code == 409

        config = loaded(tmp_path)
        assert all(config.get(name) == lo for name, (lo, _) in BOUNDS.items())
        async with client_for(app) as browser:
            browser.headers["origin"] = ORIGIN
            assert (await login_browser(browser, ctx)).status_code == 200
            rows = items_of((await browser.get(PATH)).json())
            assert all(not rows[name]["writable"] for name in BOUNDS)
            denied = await browser.put(PATH, headers={"If-Match": rows[CATALOG]["etag"]},
                                       json={"key": CATALOG, "value": 5_000})
            assert denied.status_code == 403
    finally:
        ctx.audit.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("injection", ["legacy", "layered"])
async def test_signed_change_updates_the_next_actual_catalog_in_priority_order(tmp_path, injection):
    # Each envelope has different overhead. Leave room for precisely four
    # complete rows: three activated skills and the two-hit runner up.
    width = 30 if injection == "layered" else 62
    for i in range(30):
        write_skill(tmp_path / "skills", f"guide-{i:02d}", description="中" * width,
                    triggers={25: ["alpha"], 26: ["alpha", "beta"]}.get(i, []))
    cli = {"core.data_dir": str(tmp_path), "prompt.injection": injection, "memory.recall_k_max": 11}
    app = App(load_config(environ={"VADE_EVOLVE__DAILY_BUDGET_SKILLS": "2"}, cli=cli))
    await app.startup()
    try:
        install_components(app, strict=False)
        ctx = app.admin
        ctx.setup.initialize(password=PASSWORD, loopback=True, ip="127.0.0.1")
        app.llm = app.loop.llm = provider = MockLLMProvider([[Delta(text="answer")]] * 2)
        sid = app.session.create_session().id

        async def prompt(n):
            text = "alpha beta @guide-29 @guide-28 @guide-27"
            await app.session.submit(sid, [{"type": "text", "text": text}], f"msg-{n}")
            await app.session.wait_idle(sid)
            contents = [m["content"] for m in provider.calls[-1]["messages"]]
            return [s for s in contents if is_catalog_message(s) or s.startswith(CATALOG_HEADER)][-1]

        before = await prompt(1)
        assert len(before.encode()) > 1_000 and "guide-00" in before
        async with client_for(create_admin_app(ctx)) as admin:
            headers = bearer(await token_for(admin, ctx))
            rows = items_of((await admin.get(PATH, headers=headers)).json())
            for key, source in (("memory.recall_k_max", "cli"), ("evolve.daily_budget_skills", "env")):
                row = rows[key]
                assert row["source"] == source and not row["writable"]
                denied = await admin.put(PATH, headers={**headers, "If-Match": row["etag"]},
                                         json={"key": key, "value": 7})
                assert denied.status_code == 403
            saved = await admin.put(PATH, headers={**headers, "If-Match": rows[CATALOG]["etag"]},
                                    json={"key": CATALOG, "value": 1_000})
            assert saved.status_code == 200 and saved.json()["applied"]
            assert not saved.json()["needs_restart"] and "delivery" not in saved.json()
        after = await prompt(2)
        assert 0 < len(after.encode()) <= 1_000
        assert "guide-00" not in after and "guide-25" not in after and "guide-26" in after
        assert all(f"guide-{i}" in after for i in (27, 28, 29))
        assert len(app.skill_loader.catalog()) == 30
    finally:
        await app.session.close()
        await app.shutdown()


@pytest.mark.asyncio
async def test_evolve_controls_validate_any_supplied_version_and_preserve_legacy_no_header(tmp_path):
    ctx, app = wire(tmp_path, toml="[evolve]\nenabled = true\nnudge_interval = 10\n")
    toggle, nudge = "evolve.enabled", "evolve.nudge_interval"
    try:
        async with client_for(app) as admin:
            headers = bearer(await token_for(admin, ctx))

            async def rows():
                return items_of((await admin.get(PATH, headers=headers)).json())

            initial = await rows()
            tags = {key: initial[key]["etag"] for key in (toggle, nudge)}
            assert len(set(tags.values())) == 2
            assert all(re.fullmatch('"limit-v1-[0-9a-f]{32}"', value) for value in tags.values())
            for key, value in ((toggle, False), (nudge, 5)):
                draft = {"key": key, "value": value}
                valid = {**headers, "If-Match": tags[key]}
                for wrong in ("*", "", 'W/' + tags[key], tags[toggle if key == nudge else nudge]):
                    bad = await admin.put(PATH, headers={**headers, "If-Match": wrong}, json=draft)
                    assert bad.status_code == 409 and "TOOL_CONFLICT" in bad.text
                duplicate = [*headers.items(), ("If-Match", tags[key]), ("If-Match", tags[key])]
                assert (await admin.put(PATH, headers=duplicate, json=draft)).status_code == 409
                missing = await admin.put(PATH, headers=valid, json=draft)
                assert missing.status_code == 409 and "CONFIRM_REQUIRED" in missing.text
                draft["confirm"] = True
                assert (await admin.put(PATH, headers=valid, json=draft)).status_code == 200
                assert (await rows())[key]["value"] == value
                # An older caller may restore the previous value. Even this
                # ABA must not make the first operator's draft current again.
                draft["value"] = initial[key]["value"]
                assert (await admin.put(PATH, headers=headers, json=draft)).status_code == 200
                current = (await rows())[key]
                assert current["value"] == draft["value"] and current["etag"] != tags[key]
                assert (await admin.put(PATH, headers=valid, json=draft)).status_code == 409
        async with client_for(app) as browser:
            browser.headers["origin"] = ORIGIN
            assert (await login_browser(browser, ctx)).status_code == 200
            snapshot = items_of((await browser.get(PATH)).json())
            assert all(not snapshot[name]["writable"] for name in tags)
    finally:
        ctx.audit.close()
