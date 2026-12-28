"""The native identity must not depend on late cyclic GC to release its owner."""
import weakref

import pytest

from vade.app import App
from vade.config import load_config
from vade.errors import VadeError


@pytest.mark.asyncio
@pytest.mark.parametrize("component_error", [False, True])
async def test_native_identity_released_before_application_graph_and_reopened(tmp_path, component_error):
    cfg = load_config(environ={}, cli={"core.data_dir": str(tmp_path)})
    app = App(cfg)
    await app.startup()
    identity = app.identity
    public = identity.public_key
    ref = weakref.ref(identity.ffi)
    # Keep the application and crypto factory graph reachable across shutdown.
    factories = app.crypto_gateway
    assert ref() is not None and factories

    if component_error:
        class FakeWriter:
            def close(self):
                raise RuntimeError("fixture: writer already stopped")

        app.audit_writer = FakeWriter()
        with pytest.raises(RuntimeError, match="writer already stopped"):
            await app.shutdown()
    else:
        await app.shutdown()
    assert ref() is None
    assert not app.started and app.identity is identity and identity.public_key == public
    assert app.crypto_gateway is factories
    identity.close()
    with pytest.raises(VadeError, match="identity is closed"):
        _ = identity.ffi
    with pytest.raises(VadeError, match="identity is closed"):
        identity.secret_hex()

    fresh = App(cfg)
    await fresh.startup()
    try:
        assert fresh.identity.public_key == public and fresh.identity.ffi is not None
    finally:
        await fresh.shutdown()
