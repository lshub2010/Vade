"""C-05 / C-19 SDK page reads. No network, no implicit page or tool."""
import asyncio
import hashlib
import json
import math

import pytest

from vade_sdk import ModuleApp, ToolError
from vade_sdk.transport import Client

pytestmark = pytest.mark.asyncio
QUERY = {"page_id": "summary"}
TREE = {"type": "text", "props": {"text": "概览"}}
BOUND = {"type": "text", "data_ref": "page.state.status"}


def page(schema=TREE, **kwargs):
    return {"id": "summary", "title": "Summary", "version": 1, "schema": schema, **kwargs}


def app(*pages, **kwargs):
    return ModuleApp("com.example.dashboard", "1.0.0", ui_pages=pages, **kwargs)


def ref(tree):
    raw = json.dumps(tree, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    return {"ref": {**QUERY, "sha256": hashlib.sha256(raw).hexdigest()}}


async def failure(module, method, query, code):
    with pytest.raises(ToolError) as caught:
        await module.dispatch_rpc(method, query)
    assert caught.value.code == code
    assert "private fixture" not in str(caught.value)


async def test_inline_without_bindings_returns_empty_and_never_advertises_a_tool():
    module = app(page())
    manifest = module.manifest_json()
    reply = await module.dispatch_rpc("state/get", QUERY)
    assert reply == {"rev": 0, "state": {}}
    reply["state"]["changed"] = True
    assert await module.dispatch_rpc("state/get", QUERY) == {"rev": 0, "state": {}}
    assert module.manifest_json() == manifest
    assert "state/get" not in manifest and "page/get" not in manifest


@pytest.mark.parametrize("declaration", [
    page(BOUND), page({"type": "box", "children": [{"visible": {"bind": "page.state.ready"}}]}),
    page(refresh_s=5), page(ref(TREE)),
])
async def test_missing_dynamic_provider_is_unavailable_not_fake_success(declaration):
    await failure(app(declaration), "state/get", QUERY, "UNSUPPORTED")


@pytest.mark.parametrize("query,code", [
    (None, "INVALID_ARGUMENT"), ([], "INVALID_ARGUMENT"), ({}, "INVALID_ARGUMENT"),
    ({"page_id": 0}, "INVALID_ARGUMENT"), ({"page_id": "summary\n"}, "INVALID_ARGUMENT"),
    ({**QUERY, "session_id": "other"}, "INVALID_ARGUMENT"), ({"page_id": "other"}, "NOT_FOUND"),
])
@pytest.mark.parametrize("method", ["page/get", "state/get"])
async def test_validate_before_calling_any_provider(method, query, code):
    module = app(page(ref(TREE)))
    module.on_rpc(method, lambda _: pytest.fail("invalid selector reached provider"))
    await failure(module, method, query, code)


async def test_unadvertised_pages_and_inline_bodies_never_reach_handler():
    module = app()
    module.on_rpc("state/get", lambda _: pytest.fail("not declared"))
    await failure(module, "state/get", QUERY, "NOT_FOUND")
    module = app(page())
    module.on_rpc("page/get", lambda _: pytest.fail("inline"))
    await failure(module, "page/get", QUERY, "UNSUPPORTED")
    await failure(app(page(), page()), "state/get", QUERY, "NOT_FOUND")


async def test_explicit_sync_and_async_readers_are_checked_snapshots():
    module = app(page(ref(TREE)))
    source = {"rev": 7, "state": {"status": "可用", "n": 2, "ready": True, "empty": None}}
    seen = []

    async def state(params):
        seen.append(params)
        return source

    module.on_rpc("state/get", state)
    module.on_rpc("page/get", lambda params: {"schema": TREE})
    first = await module.dispatch_rpc("state/get", QUERY)
    assert first == source and seen == [QUERY]
    assert (await module.dispatch_rpc("page/get", QUERY))["schema"] == TREE
    source["state"].clear()
    assert first["state"]["n"] == 2
    module.on_rpc("page/get", lambda _: {"schema": {"type": "text", "props": {"text": "private fixture"}}})
    await failure(module, "page/get", QUERY, "UNSUPPORTED")


@pytest.mark.parametrize("invalid", [
    None, {}, {"state": {}}, {"rev": -1, "state": {}}, {"rev": True, "state": {}},
    {"rev": 1, "state": None}, {"rev": 1, "state": {"a": math.nan}},
    {"rev": 1, "state": {"a": []}}, {"rev": 1, "state": {"a.b": 1}},
    {"rev": 1, "state": {"a": "字" * 3000}}, {"rev": 1, "state": {"a": "x" * 4097}},
    {"rev": 1, "state": {"x%d" % i: True for i in range(65)}},
    {"rev": 1, "state": {}, "other": "private fixture"},
])
async def test_malformed_state_is_never_a_valid_value_or_an_error_echo(invalid):
    module = app(page(BOUND)).on_rpc("state/get", lambda _: invalid)
    await failure(module, "state/get", QUERY, "UNSUPPORTED")


def wire(module):
    link = Client(module, "wss://fixture.invalid/ws", None, None)
    link._reader = asyncio.current_task()
    link._registration_accepted = True
    link._registration_epoch = 1
    module._transport = link
    replies = []

    async def capture(_kind, payload):
        replies.append(payload)

    link._send_json = capture
    return link, replies


async def invoke(link, method="state/get", **overrides):
    link._dispatch({"jsonrpc": "2.0", "id": "r1", "method": method, "params": QUERY, **overrides})
    if link._tasks:
        await asyncio.gather(*list(link._tasks))


async def test_wire_no_declaration_is_unsupported_and_static_page_returns_state():
    link, replies = wire(app())
    await invoke(link)
    assert replies[-1]["error"]["code"] == "UNSUPPORTED"
    link, replies = wire(app(page()))
    await invoke(link)
    assert replies == [{"jsonrpc": "2.0", "id": "r1", "result": {"rev": 0, "state": {}}}]


async def test_live_requests_only_and_no_private_error_details():
    calls = []

    def unavailable(payload):
        calls.append(payload)
        raise RuntimeError("private fixture")

    link, replies = wire(app(page(BOUND)).on_rpc("state/get", unavailable))
    await invoke(link, id=None)
    link._registration_accepted = False
    await invoke(link)
    assert not calls
    link._registration_accepted = True
    await invoke(link)
    assert len(calls) == 1 and replies[-1]["error"]["code"] == "UNSUPPORTED"
    assert "private fixture" not in json.dumps(replies)


async def test_reply_must_fit_encrypted_envelope_not_just_schema_budget():
    tree = {"type": "text", "props": {"text": "语" * 340}}
    module = app(page(ref(tree)), max_payload=1024)
    link, replies = wire(module.on_rpc("page/get", lambda _: {"schema": tree}))
    await invoke(link, "page/get")
    assert replies[0]["error"]["code"] == "UNSUPPORTED"
    assert "语" not in json.dumps(replies, ensure_ascii=False)


async def test_late_reply_cannot_cross_registration_generation():
    started = asyncio.Event()
    release = asyncio.Event()

    async def delayed(_):
        started.set()
        await release.wait()
        return {"rev": 1, "state": {"v": "private fixture"}}

    link, replies = wire(app(page(BOUND)).on_rpc("state/get", delayed))
    link._dispatch({"jsonrpc": "2.0", "id": 1, "method": "state/get", "params": QUERY})
    await asyncio.wait_for(started.wait(), 1)
    link._registration_epoch += 1
    release.set()
    await asyncio.gather(*list(link._tasks))
    assert not any("result" in payload for payload in replies)


async def test_utf8_state_boundary_inclusive_and_no_partial_return():
    values = {"a": "界" * 2000, "b": ""}
    overhead = len(json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode())
    values["b"] = "x" * (8192 - overhead)
    module = app(page(BOUND)).on_rpc("state/get", lambda _: {"rev": 0, "state": values})
    first = await module.dispatch_rpc("state/get", QUERY)
    assert first["state"] == values
    values["b"] += "x"
    await failure(module, "state/get", QUERY, "UNSUPPORTED")


async def test_ref_never_uses_another_page_or_a_recursive_reference():
    cross = ref(TREE)
    cross["ref"]["page_id"] = "other"
    module = app(page(cross)).on_rpc("page/get", lambda _: pytest.fail("wrong locator"))
    await failure(module, "page/get", QUERY, "UNSUPPORTED")
    nested = ref(TREE)
    module = app(page(ref(nested))).on_rpc("page/get", lambda _: {"schema": nested})
    await failure(module, "page/get", QUERY, "UNSUPPORTED")


async def test_matching_digest_cannot_exceed_nominal_reference_budget():
    large = {"type": "column", "children": [TREE] * 2000}
    module = app(page(ref(large))).on_rpc("page/get", lambda _: {"schema": large})
    await failure(module, "page/get", QUERY, "UNSUPPORTED")


async def test_declared_wire_timeout_never_returns_a_partial_or_fabricated_result():
    async def delayed(_):
        await asyncio.Event().wait()

    link, replies = wire(app(page(BOUND)).on_rpc("state/get", delayed))
    link.rpc_timeout = 0.01
    await invoke(link)
    assert replies[-1]["error"]["code"] == "UNSUPPORTED"
    assert "result" not in replies[-1]
