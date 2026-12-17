"""Pair-code normalisation and PSK derivation against C-02's vectors.

`protocol/v1/kat.json` carries four spellings of the same code (canonical,
full-width, lowercase, middle-dot) plus the expected PSK. Using the vectors as
the judge is the only way to prove the SDK and core agree — a hand-written
expectation would just repeat our own bug.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vade_sdk._pairing import derive_psk, normalize

REPO = Path(__file__).resolve().parents[3]
KAT = REPO / "protocol" / "v1" / "kat.json"


def _kat() -> dict:
    if not KAT.exists():
        pytest.skip("protocol/v1/kat.json is not present")
    return json.loads(KAT.read_text(encoding="utf-8"))


def test_normalize_matches_kat():
    for vector in _kat()["normalize"]:
        assert normalize(vector["input"]) == vector["expected"], vector["name"]


def test_all_four_spellings_derive_one_psk():
    vectors = _kat()["hkdf"]
    psks = {derive_psk(v["pair_code"], bytes.fromhex(v["core_pub"])).hex() for v in vectors}
    assert len(psks) == 1, psks
    assert psks.pop() == vectors[0]["psk"]


def test_bad_code_shape_is_rejected():
    with pytest.raises(ValueError):
        derive_psk("nope", b"\x00" * 32)


@pytest.mark.parametrize("url", [
    "ws://localhost:8443/ws", "wss://name@localhost/ws", "wss://localhost/ws?x=1",
    "wss://localhost/ws#fragment", "wss://localhost/path", "wss://localhost/ws?",
])
def test_first_pairing_requires_direct_wss_only(url):
    from vade_sdk.transport import _pair_url, TransportError
    with pytest.raises(TransportError):
        _pair_url(url)
    assert _pair_url("wss://localhost:8443/ws") == "wss://localhost:8443/ws/module-pair/v1"


def test_first_pairing_does_not_overwrite_configured_or_saved_identity(tmp_path, monkeypatch):
    from vade_sdk.transport import _matching_pin, save_core_pin, TransportError

    monkeypatch.setenv("VADE_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CORE_PUBLIC_KEY", raising=False)
    public, other = bytes(range(32)), bytes(range(32, 64))
    assert not _matching_pin(None, public)
    save_core_pin(None, public, only_new=True)
    assert _matching_pin(None, public)
    with pytest.raises(FileExistsError):
        save_core_pin(None, other, only_new=True)
    monkeypatch.setenv("CORE_PUBLIC_KEY", other.hex())
    for key in (public, other):
        with pytest.raises(TransportError):
            _matching_pin(None, key)
    monkeypatch.delenv("CORE_PUBLIC_KEY")
    (tmp_path / "core_pin.json").write_text("not-json")
    with pytest.raises(TransportError):
        _matching_pin(None, public)
