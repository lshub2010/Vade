"""Static bundle mount: the release tree must serve the SPA, not only index.html."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from vade.admin.app import create_admin_app

from .conftest import make_context

ADMIN_HOST = "127.0.0.1:8444"


def test_login_and_assets_are_served_from_the_packaged_dist(ctx, tmp_path: Path) -> None:
    dist = tmp_path / "admin-ui" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id=root></div>", encoding="utf-8")
    (dist / "assets" / "index.js").write_text("console.log('vade')", encoding="utf-8")

    async def scenario() -> None:
        app = create_admin_app(ctx, static_dist=dist)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=f"http://{ADMIN_HOST}"
        ) as client:
            index = await client.get("/login")
            assert index.status_code == 200
            assert "text/html" in index.headers["content-type"]
            assert "id=root" in index.text

            asset = await client.get("/assets/index.js")
            assert asset.status_code == 200
            assert "console.log" in asset.text

    asyncio.run(scenario())


@pytest.mark.parametrize("initialized", [False, True])
def test_admin_identity_is_local_document_metadata_only(tmp_path: Path, initialized: bool) -> None:
    dist = tmp_path / "admin-ui" / "dist"
    (dist / "assets").mkdir(parents=True)
    index = "<!doctype html><html><head></head><body></body></html>"
    (dist / "index.html").write_text(index, encoding="utf-8")
    (dist / "assets" / "index.js").write_text("/* static */", encoding="utf-8")
    context = make_context(tmp_path, initialize=initialized)
    fp8 = context.identity.fp8
    tag = f'<meta name="vade-fp8" content="{fp8}" />'

    async def scenario() -> None:
        app = create_admin_app(context, static_dist=dist)
        for peer, scheme, site, expected in [
            ("127.0.0.1", "https", "none", True),
            ("127.0.0.1", "https", "same-origin", True),
            ("127.0.0.1", "https", None, False),
            ("127.0.0.1", "http", "none", False),
            ("192.0.2.1", "https", "none", False),
        ]:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=(peer, 8321)),
                base_url=f"{scheme}://{ADMIN_HOST}",
                headers={"Sec-Fetch-Site": site} if site else {},
            ) as client:
                for path in ("/", "/login"):
                    res = await client.get(path)
                    assert res.status_code == 200
                    assert res.headers["cache-control"] == "no-store"
                    assert "frame-ancestors 'none'" in res.headers["content-security-policy"]
                    assert "access-control-allow-origin" not in res.headers
                    assert res.text == (index.replace("</head>", tag + "\n  </head>") if expected else index)
                assert (await client.get("/assets/index.js")).text == "/* static */"
                assert "fp8" not in (await client.get("/admin/api/health")).json()
                if not initialized and peer != "127.0.0.1":
                    locked = await client.get("/admin/setup")
                    assert locked.json() == {"setup_required": True, "requires_token": True}
        assert (dist / "index.html").read_text(encoding="utf-8") == index

    try:
        asyncio.run(scenario())
    finally:
        context.audit.close()
