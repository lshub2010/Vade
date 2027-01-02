"""Durable AC-20 intent is scoped to a proved module key and instance."""
import hashlib

import pytest

from vade.app import App
from vade.config import load_config
from vade.errors import VadeError
from vade.identity.whitelist import Whitelist
from tests.registry.test_table import manifest

KEY = bytes(range(32))
FP = hashlib.sha256(KEY).hexdigest()[:16]
MODULE = "com.example.fs"
INSTANCE = "fs-01"


def enrolled(app, *, module_only=True, instance=INSTANCE):
    if module_only:
        app.whitelist.enroll_module(MODULE, instance, KEY)
    else:
        app.whitelist.add(MODULE, instance, FP, public_key=KEY)


@pytest.mark.asyncio
@pytest.mark.parametrize("module_only", [True, False])
async def test_disabled_instance_survives_reopen_without_activating_an_unrelated_legacy_key(tmp_path, module_only):
    cfg = load_config(environ={}, cli={"core.data_dir": str(tmp_path)})
    app = App(cfg)
    await app.startup()
    try:
        enrolled(app, module_only=module_only)
        other = bytes(reversed(KEY))
        app.whitelist.add("com.example.legacy", "untouched", hashlib.sha256(other).hexdigest()[:16],
                          public_key=other)
        app.registry.register(manifest(), fingerprint=FP, connection_id="original")
        await app.registry_api.set_enabled(MODULE, INSTANCE, False)
        # Retrying enrollment with the same identity cannot clear governance.
        enrolled(app, module_only=module_only)
        assert not app.registry.tools()
    finally:
        await app.shutdown()
    second = App(cfg)
    await second.startup()
    try:
        [node] = second.registry.snapshot()
        assert not node.enabled and not node.manifest and node.health.value == "offline"
        assert node.fingerprint == FP and second.whitelist.module_only(FP) is module_only
        with pytest.raises(VadeError, match="disabled"):
            second.registry.register(manifest(), fingerprint=FP, connection_id="not-yet")
        assert not second.registry.tools()
        await second.registry_api.set_enabled(MODULE, INSTANCE, True)
        assert not second.registry.tools() and not second.registry.get(MODULE, INSTANCE).connection_id
    finally:
        await second.shutdown()
    third = App(cfg)
    await third.startup()
    try:
        assert not third.registry.tools()
        assert third.registry.register(manifest(), fingerprint=FP, connection_id="fresh").accepted
        assert third.registry.resolve_tool("read_file") is not None
        assert third.registry.get("com.example.legacy", "untouched") is None
    finally:
        await third.shutdown()


@pytest.mark.asyncio
async def test_no_partial_enable_or_disable_on_storage_failure(tmp_path, monkeypatch):
    app = App(load_config(environ={}, cli={"core.data_dir": str(tmp_path)}))
    await app.startup()
    try:
        enrolled(app)
        app.registry.register(manifest(), fingerprint=FP, connection_id="original")
        store = app.whitelist
        for enabled in (False, True):
            record = app.registry.get(MODULE, INSTANCE)
            before = app.registry.tools()
            epoch = app.registry.approval_epoch(MODULE)
            with monkeypatch.context() as patch:
                def fail(_):
                    raise OSError("fixture: unavailable disk")
                patch.setattr(store, "_flush", fail)
                with pytest.raises(VadeError, match="cannot persist"):
                    await app.registry_api.set_enabled(MODULE, INSTANCE, enabled)
            assert record is app.registry.get(MODULE, INSTANCE)
            assert before == app.registry.tools()
            assert epoch == app.registry.approval_epoch(MODULE)
            assert Whitelist(store._path).entries()[0].module_disabled == enabled
            await app.registry_api.set_enabled(MODULE, INSTANCE, enabled)
    finally:
        await app.shutdown()


def test_persist_no_other_key_no_sibling_and_revoke_removes_the_setting(tmp_path):
    path = tmp_path / "whitelist.json"
    wl = Whitelist(path)
    wl.enroll_module(MODULE, INSTANCE, KEY)
    wl.enroll_module(MODULE, "fs-02", KEY)
    with pytest.raises(VadeError):
        wl.set_module_enabled(MODULE, INSTANCE, "0" * 16, False)
    with pytest.raises(VadeError):
        wl.set_module_enabled(MODULE, "fs-03", FP, False)
    wl.set_module_enabled(MODULE, INSTANCE, FP, False)
    assert [e.module_disabled for e in Whitelist(path).entries()] == [True, False]
    wl.revoke(FP)
    assert not Whitelist(path).entries()
