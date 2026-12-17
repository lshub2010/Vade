"""Offline native enrollment is not a module membership or admin signing key."""
import json
import os
from contextlib import closing
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from vade.admin.cli import main
from vade.admin.locks import acquire_instance_lock, release_instance_lock
from vade.blob.store import BlobStore, TokenRecord
from vade.errors import VadeError
from vade.identity.whitelist import Whitelist, fp8_hex
from vade.transport.server import CoreApp


def _key():
    return X25519PrivateKey.generate().public_key().public_bytes_raw()


def test_disjoint_membership_persists_across_module_updates_and_revoke(tmp_path):
    path = tmp_path / "whitelist.json"
    device, worker = _key(), _key()
    fp = fp8_hex(device)
    registry = Whitelist(path)
    assert registry.enroll_ui(device) == "ui-" + fp
    assert registry.enroll_ui(device) == "ui-" + fp
    assert registry.entries() == () and registry.devices_for_fingerprint(fp) == frozenset()
    assert registry.module_only(fp) is False
    with pytest.raises(VadeError, match="UI device"):
        registry.enroll_module("com.example.worker", "main", device)
    with pytest.raises(VadeError, match="UI device"):
        registry.add("com.example.legacy", "main", fp, public_key=device)
    record = registry.enroll_module("com.example.worker", "main", worker)
    with pytest.raises(VadeError, match="different scope"):
        registry.enroll_ui(worker)
    registry.set_module_enabled(record.module_id, record.instance_id, record.fingerprint, False)
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    revoked = []
    loaded = Whitelist(path, on_revoke=lambda *row: revoked.append(row))
    assert set(loaded.candidate_keys()) == {device, worker}
    assert loaded.ui_device_for_key(device) == loaded.device_for_fingerprint(fp) == "ui-" + fp
    assert loaded.ui_device_for_key(worker) is None
    assert loaded.revoke(fp) == ("ui-" + fp,)
    assert revoked == [(fp, ("ui-" + fp,))]
    assert not loaded.allows(fp) and Whitelist(path).candidate_keys() == (worker,)


def test_invalid_records_and_inexact_ik_proof_never_grant_identity(tmp_path):
    key, other = _key(), _key()
    path = tmp_path / "whitelist.json"
    registry = Whitelist(path)
    for invalid in (b"", bytes(32), bytes([255]) * 32, b"\x01" + bytes(31), key + b"\x00"):
        with pytest.raises(VadeError, match="X25519"):
            registry.enroll_ui(invalid)

    registry.enroll_ui(key)
    crypto = SimpleNamespace(mode="ik", remote_static=other, remote_fingerprint=fp8_hex(key))
    peer = SimpleNamespace(crypto=crypto, native_ui_tls=True, device_id=None)
    CoreApp._bind_device_identity(SimpleNamespace(_whitelist=registry), peer)
    assert peer.device_id is None and not peer.native_ui_live()

    registry.enroll_module("com.example.demo", "main", other)
    data = json.loads(path.read_text())
    data["ui_devices"] = {fp8_hex(other): other.hex(), fp8_hex(key): other.hex(),
                          "not-a-key": "bad", fp8_hex(bytes(32)): bytes(32).hex()}
    path.write_text(json.dumps(data))
    loaded = Whitelist(path)
    assert loaded.ui_device_for_key(other) is None
    assert loaded.ui_device_for_key(key) is None
    assert loaded.candidate_keys() == (other,)


def test_offline_mutations_require_exclusive_lock_and_revoke_only_this_devices_tokens(tmp_path, capsys):
    key = _key()
    device = "ui-" + fp8_hex(key)
    public = tmp_path / "device.pub"
    enroll = ["trust-ui", "--pubkey-file", str(public), "--data-dir", str(tmp_path)]
    remove = ["revoke-ui", "--id", device, "--data-dir", str(tmp_path)]
    for bad in (b"", b"A" * 64, key.hex().encode() + b"\n" * 3, b" " + key.hex().encode()):
        public.write_bytes(bad)
        with pytest.raises(SystemExit, match="lowercase hex"):
            main(enroll)
    public.write_bytes(key.hex().encode() + b"\r\n")
    assert main(enroll) == 0
    assert json.loads(capsys.readouterr().out) == {"device_id": device}
    fd = acquire_instance_lock(tmp_path)
    try:
        for args in (enroll, remove):
            with pytest.raises(SystemExit, match="running"):
                main(args)
    finally:
        release_instance_lock(fd)
    path = tmp_path / "blob.sqlite3"
    with closing(BlobStore(path)) as store:
        store.add_token("first", TokenRecord(device, 10, False, None))
        store.add_token("second", TokenRecord("another", 10, False, None))
    with pytest.raises(SystemExit, match="unknown native"):
        main(["revoke-ui", "--id", "com.example.demo#main", "--data-dir", str(tmp_path)])
    assert main(remove) == 0
    with pytest.raises(SystemExit, match="unknown native"):
        main(remove)
    assert main(enroll) == 0
    with closing(BlobStore(path)) as store:
        assert store.get_token("first", 1) is None
        assert store.get_token("second", 1).device_id == "another"
    assert not (tmp_path / "admin" / "devices.json").exists()
