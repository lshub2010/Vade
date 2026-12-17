"""A quote is model context, never a new invocation, trigger or opt-out."""
import pytest

from tests.test_skill.helpers import write_skill
from vade.app import App, install_components
from vade.config import load_config
from vade.llm.base import Delta
from vade.llm.mock import MockLLMProvider


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["legacy", "layered"])
@pytest.mark.parametrize("quoted,reply,expected", [
    ("试试 @translate", "多谢", []),
    ("试试 @!translate", "@translate", ["translate"]),
    ("papertrail", "普通回复", []),
])
async def test_quote_is_inert_across_submit_regenerate_and_edit(tmp_path, mode, quoted, reply, expected):
    write_skill(tmp_path / "skills", "translate", triggers=["papertrail"], body_prefix="TRANSLATE-BODY")
    app = App(load_config(cli={"core.data_dir": str(tmp_path), "prompt.injection": mode}))
    await app.startup()
    try:
        install_components(app, strict=False)
        app.llm = app.loop.llm = llm = MockLLMProvider([[Delta(text=quoted)]] + [[Delta(text="ok")]]*3)
        sid = app.session.create_session().id
        log = app.session
        await log.submit(sid, [{"type": "text", "text": "hello"}], "hello")
        await log.wait_idle(sid)
        source = next(m for m in log.get_session(sid).messages if m.role == "assistant")
        parts = [{"type": "quote", "message_id": source.id, "text": source.content},
                 {"type": "text", "text": reply}]
        reply_turn, _ = await log.submit(sid, parts, "reply", quote_v1=True)
        await log.wait_idle(sid)
        await log.regenerate(sid, reply_turn.id, "again")
        await log.wait_idle(sid)
        edited = "@translate" if not expected else "plain"
        await log.edit_resubmit(sid, reply_turn.user_message_id, [{"type": "text", "text": edited}], "edit")
        await log.wait_idle(sid)
        events = log.store.read_since(sid, 0)
        completed = [e.payload["skills"] for e in events if e.type == "turn.completed"]
        assert completed == [[], expected, expected, [] if expected else ["translate"]]
        for i, call in enumerate(llm.calls[1:]):
            msg = edited if i == 2 else reply
            assert {"role": "user", "content": f"> {quoted}\n{msg}"} in call["messages"]
            assert ("TRANSLATE-BODY" in str(call["messages"])) is bool(completed[i+1])
    finally:
        await app.shutdown()
