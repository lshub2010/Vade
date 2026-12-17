"""AC-68: inspect the real legacy provider request, not just loader fields."""

from types import SimpleNamespace

import pytest

from tests.test_skill.helpers import write_skill
from vade.app import App, install_components
from vade.config import load_config
from vade.llm.base import Delta
from vade.llm.mock import MockLLMProvider
from vade.loop.context import ContextBuilder
from vade.session.models import Message
from vade.skill.render import CATALOG_HEADER, render_bodies, render_catalog


@pytest.mark.asyncio
@pytest.mark.parametrize("glyph,size", [("中", 1630), ("🌿", 1120), ("a", 4150)])
async def test_legacy_full_catalog_and_three_activations(tmp_path, glyph, size):
    for n in range(64):
        # Two non-mention matches compete with the explicitly requested three.
        triggers = {60: ["记录", "旅程"], 59: ["记录"]}.get(n, [])
        directory = write_skill(
            tmp_path / "skills", f"guide-{n:02d}", description=glyph * 200,
            body_prefix=f"SECTION-{n:02d}", body_suffix=glyph * size, triggers=triggers,
        )
        refs = directory / "references"
        refs.mkdir()
        (refs / "notes.md").write_text(f"REFERENCE-ONLY-{n:02d}", encoding="utf-8")

    app = App(load_config(cli={"core.data_dir": str(tmp_path), "prompt.injection": "legacy"}))
    await app.startup()
    try:
        install_components(app, strict=False)
        states = app.skill_loader.catalog()
        assert len(states) == 64 and all(s.status == "active" for s in states)
        assert app.skill_loader.l0_token_budget == 3000
        assert app.skill_loader.body_budget_chars == 12288
        assert isinstance(app.loop.context, ContextBuilder)
        app.llm = app.loop.llm = llm = MockLLMProvider([[Delta(text="ok")]] * 2)
        session = app.session.create_session()
        text = "记录旅程 @guide-63 @guide-62 @guide-61"
        for i in range(2):
            await app.session.submit(session.id, [{"type": "text", "text": text}], f"c{i}")
            await app.session.wait_idle(session.id)

        assert len(llm.calls) == 2
        expected = ["guide-61", "guide-62", "guide-63"]
        snapshots = []
        for call in llm.calls:
            prompt = call["messages"]
            system = [m["content"] for m in prompt if m["role"] == "system"]
            catalog, = [s for s in system if s.startswith(CATALOG_HEADER)]
            bodies, = [s for s in system if s.startswith("## skill:")]
            snapshots.append((catalog, bodies))

            # The context estimate includes envelope overhead. Separately
            # check the worst-case UTF-8 byte-token count, without using the
            # production packing function as its own oracle.
            row = Message(id="catalog", session_id=session.id, role="system", content=catalog)
            assert app.loop.context.tokens([row]) <= 3000
            assert 0 < len(catalog.encode("utf-8")) <= 3000
            lines = catalog.splitlines()[1:]
            names = [line[2:].split(":")[0] for line in lines]
            assert names == sorted(names) and set(expected) <= set(names)
            assert all(line.endswith(": " + glyph * 200) for line in lines)
            if glyph == "中":
                assert names == ["guide-60", *expected]  # two hits beat one, even at the tail

            assert [s.splitlines()[0] for s in bodies.split("## skill: ")[1:]] == expected
            assert bodies.count("SECTION-") == 3
            assert "[... truncated" in bodies and "\ufffd" not in bodies
            assert 11_990 <= len(bodies.encode("utf-8")) <= 12_000
            assert len(bodies) <= app.skill_loader.body_budget_chars
            assert all("REFERENCE-ONLY" not in m["content"] and "references/" not in m["content"]
                       for m in prompt)
        assert snapshots[0] == snapshots[1]
        completed = [e for e in app.session_store.read_since(session.id, 0) if e.type == "turn.completed"]
        assert [e.payload["skills"] for e in completed] == [expected, expected]
    finally:
        await app.session.close()
        await app.shutdown()


def test_legacy_exact_catalog_budget_includes_header_and_separators():
    skill = SimpleNamespace(name="guide", description="记录🌿", marker="[stale]")
    expected = CATALOG_HEADER + "\n- guide: 记录🌿 [stale]"
    size = len(expected.encode("utf-8"))
    assert render_catalog([skill], [], token_budget=size) == (expected, ())
    assert render_catalog([skill], [], token_budget=size - 1) == ("", ("guide",))


def test_legacy_byte_boundary_and_smaller_character_budget():
    heading = "## skill: guide\n"
    exact = SimpleNamespace(name="guide", body="a" * (12_000 - len(heading)))
    text, names, dropped = render_bodies([exact], ["guide"], budget_chars=12_288)
    assert text == heading + exact.body and names == ("guide",) and not dropped
    exact.body += "b"
    text, _, _ = render_bodies([exact], ["guide"], budget_chars=12_288)
    assert len(text.encode("utf-8")) <= 12_000 and "[... truncated" in text
    smaller = SimpleNamespace(name="guide", body="中" * 1500)
    text, _, _ = render_bodies([smaller], ["guide"], budget_chars=800)
    assert len(text) == 800 and "[... truncated" in text
    assert len(text.encode("utf-8")) > 800  # characters and UTF-8 bytes are distinct


@pytest.mark.asyncio
@pytest.mark.parametrize("glyph,size", [("中", 1550), ("🌿", 1130), ("a", 4200)])
async def test_layered_catalog_and_body_envelopes_with_three_invocations(tmp_path, glyph, size):
    from vade.loop.catalog import parse_catalog_digest

    for n in range(64):
        directory = write_skill(tmp_path / "skills", f"guide-{n:02d}", description=glyph * 200,
                                body_prefix=f"SECTION-{n:02d}", body_suffix=glyph * size)
        refs = directory / "references"
        refs.mkdir()
        (refs / "notes.md").write_text("MUST-NOT-BE-INJECTED", encoding="utf-8")
    app = App(load_config(cli={"core.data_dir": str(tmp_path), "prompt.injection": "layered"}))
    await app.startup()
    try:
        install_components(app, strict=False)
        assert len(app.skill_loader.catalog()) == 64
        app.llm = app.loop.llm = llm = MockLLMProvider([[Delta(text="ok")]])
        sid = app.session.create_session().id
        await app.session.submit(sid, [{"type": "text", "text": "@guide-63 @guide-62 @guide-61"}], "a")
        await app.session.wait_idle(sid)
        prompt = llm.calls[0]["messages"]
        users = [m["content"] for m in prompt if m["role"] == "user"]
        catalog, = [s for s in users if parse_catalog_digest(s)]
        content, = [s for s in users if s.startswith("<skill_content ")]
        assert len(catalog.encode()) <= 3000
        assert all(f"guide-{n}" in catalog for n in (61, 62, 63))
        assert content.count("<skill_content ") == content.count("</skill_content>") == 3
        assert 11_990 <= len(content.encode()) <= 12_000 and "truncated" in content
        assert "�" not in content and "MUST-NOT-BE-INJECTED" not in str(prompt)
        events = app.session_store.read_since(sid, 0)
        catalog_event, = [e for e in events if e.type == "turn.skill_catalog"]
        assert catalog_event.payload["digest"] == parse_catalog_digest(catalog)
        assert [row.split("`")[1] for row in catalog.splitlines() if row.startswith("- ")] == catalog_event.payload["entries"]
        completed, = [e for e in events if e.type == "turn.completed"]
        assert completed.payload["skills"] == ["guide-61", "guide-62", "guide-63"]
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_layered_tool_bodies_and_explicit_mentions_share_one_turn_budget(tmp_path):
    import json
    from vade.llm.base import ToolCallDelta

    for name in ("first", "second"):
        write_skill(tmp_path / "skills", name, body_suffix="原" * 2300)
    app = App(load_config(cli={"core.data_dir": str(tmp_path), "prompt.injection": "layered"}))
    await app.startup()
    try:
        install_components(app, strict=False)
        app.llm = app.loop.llm = llm = MockLLMProvider([
            [Delta(tool_calls=(ToolCallDelta(index=0, id="load1", name="skill_load",
                                             arguments='{"name":"second"}'),))],
            [Delta(text="done")],
        ])
        sid = app.session.create_session().id
        await app.session.submit(sid, [{"type": "text", "text": "@first"}], "one")
        await app.session.wait_idle(sid)
        second = llm.calls[1]["messages"]
        prompt, = [m["content"] for m in second if m["content"] and str(m["content"]).startswith("<skill_content ")]
        result, = [json.loads(m["content"]) for m in second if m["role"] == "tool"]
        assert result["truncated"] is True
        assert "�" not in result["body"]
        assert 11990 <= len(prompt.encode()) + len(result["body"].encode()) <= 12000
        assert not app.loop._core_tools["skill_load"].body_budget._active
    finally:
        await app.shutdown()


def test_small_catalog_budget_still_retires_previous_entries():
    from vade.loop.catalog import CatalogEntry, bounded_catalog, parse_catalog_digest

    view = bounded_catalog([CatalogEntry("one", "中" * 200)], token_budget=128)
    assert view.empty and not view.names and len(view.text.encode("utf-8")) <= 128
    assert parse_catalog_digest(view.text) == view.digest
