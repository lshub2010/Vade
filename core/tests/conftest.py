from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / "core"
PROTOCOL_PY = ROOT / "protocol" / "core" / "python"

for entry in (str(CORE), str(PROTOCOL_PY)):
    if entry not in sys.path:
        sys.path.insert(0, entry)


def pytest_configure(config):
    config.addinivalue_line("markers", "rust: requires libvade_protocol.so")


@pytest.fixture
def disposable_process_guard(monkeypatch):
    """Isolate portable, in-process loopback tests from the host dump API.

    Only explicit users of this fixture, only on Windows, only disposable
    test data. NFR-7 excludes a Windows Core server. The actual native CLI is
    tested separately and must still refuse before accessing private keys.
    """
    if sys.platform != "win32":
        yield
        return
    from unittest.mock import Mock
    from vade import _startup_security as security
    from vade.errors import VadeError

    with pytest.raises(VadeError, match="Linux or macOS"):
        security.protect_process()
    guard = Mock(return_value=None)
    monkeypatch.setattr(security, "protect_process", guard)
    yield
    guard.assert_called()
