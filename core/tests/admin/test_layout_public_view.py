"""Public GET projections are independent of the in-memory L1 document."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace

import httpx

from vade.admin.app import COOKIE_NAME
from vade.admin.views import public_layout, to_public_view
from .conftest import ORIGIN


def test_browser_layout_projection_keeps_canonical_placement_without_returning_extensions(ctx, app):
    expected = {"id": "echo#one", "x": 11.5, "y": -3, "label": "旧布局", "group_id": "demo"}
    plain = {"id": "echo#two", "x": 0, "y": 0}
    ctx._layout = {"rev": 17, "nodes": [{**expected, "private_note": "fixture"}, plain]}
    original = deepcopy(ctx._layout)

    async def scenario():
        session = ctx.sessions.issue(mode="browser", ip="127.0.0.1")
        async with httpx.AsyncClient(
            base_url=ORIGIN, transport=httpx.ASGITransport(app=app), trust_env=False,
            headers={"Origin": ORIGIN}, cookies={COOKIE_NAME: session["access_token"]},
        ) as client:
            read = await client.get("/admin/api/layout")
            assert read.status_code == 200
            assert read.json() == {"rev": 17, "nodes": [expected, plain]}
        assert ctx._layout == original

    asyncio.run(scenario())


def test_only_finite_coordinates_and_scalar_aliases_reach_the_two_public_views():
    label_only = {"id": "echo#one", "label": "旧别名"}
    row = {"id": "echo#two", "x": 1, "y": 2, "label": {}, "group_id": []}
    raw = {"rev": 8, "nodes": [label_only, row, {"id": "old", "x": True, "y": 0}]}
    assert public_layout(raw) == {
        "rev": 8, "nodes": [{"id": "echo#two", "x": 1, "y": 2, "label": None, "group_id": None}],
    }
    # An unpositioned L1 alias still appears in the node list, without inventing coordinates.
    record = SimpleNamespace(module_id="echo", instance_id="one")
    view = to_public_view(record, layout=label_only)
    assert (view["label"], view["x"], view["y"]) == ("旧别名", None, None)
    other = to_public_view(record, layout={"label": {}, "x": float("inf"), "y": 0})
    assert (other["label"], other["x"], other["y"]) == ("echo", None, 0)
