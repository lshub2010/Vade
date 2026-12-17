"""Purpose-bound enrollment lifecycle using a private, synthetic table."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from vade.errors import VadeError
from vade.identity.pairing import (PairingStore, Purpose, _derive_psk, _legacy_hash,
                                   _verify, normalize)
from vade.identity.whitelist import Whitelist, fp8_hex

MODULE = "com.example.test"
PEER = "127.0.0.1"
KEY = bytes(range(32))
FP = fp8_hex(KEY)


@pytest.fixture
def store(tmp_path):
    now, audit = [1000], []
    pairing = PairingStore(tmp_path / "pair.db", core_public_key=bytes(reversed(KEY)),
                           clock=lambda: now[0], on_invalidate=lambda *row: audit.append(row))
    try:
        yield pairing, now, audit
    finally:
        pairing.close()


def test_protocol_kat():
    kat = Path(__file__).resolve().parents[3] / "protocol/v1/kat.json"
    for row in json.loads(kat.read_text("utf-8"))["hkdf"]:
        assert _derive_psk(normalize(row["pair_code"]), bytes.fromhex(row["core_pub"])).hex() == row["psk"]


def test_bound_instance_is_checked_at_completion_and_cannot_use_unbound_consume(store):
    p, _, _ = store
    slots = []
    p.add_slot_listener(lambda *args: slots.append(args))
    code = p.create(Purpose.MODULE, MODULE, ttl=60, instance_id="target")
    assert slots == [(MODULE, "target", 60)]
    with pytest.raises(VadeError, match="valid"):
        p.consume(code, Purpose.MODULE, ip=PEER, fingerprint=FP)
    for wrong in (None, "other"):
        with pytest.raises(VadeError, match="invalid module invitation"):
            p.finish_module(p.begin_module(MODULE, PEER), FP, lambda: pytest.fail("installed"),
                            instance_id=wrong)
    assert len(slots) == 1
    calls = []
    p.finish_module(p.begin_module(MODULE, PEER), FP, lambda: calls.append("ok"), instance_id="target")
    assert calls == ["ok"] and slots[-1] == (MODULE, "target", None)
    assert len(slots) == 2 and not p.active_refs()


@pytest.mark.parametrize("end", ["revoke", "expire", "attempts", "install_failure"])
def test_slot_listener_is_secret_free_and_retires_once_even_on_failure(store, end):
    p, now, _ = store
    code = p.create(Purpose.MODULE, MODULE, ttl=60)
    slots = []
    p.add_slot_listener(lambda *args: slots.append(args))
    if end == "revoke":
        assert p.revoke_by_ref(p.revocation_ref(code))
    elif end == "expire":
        now[0] += 60
        p.sweep_expired()
    elif end == "attempts":
        for i in range(5):
            p.abort_module(p.begin_module(MODULE, f"127.0.0.{i + 1}"))
    else:
        with pytest.raises(OSError):
            p.finish_module(p.begin_module(MODULE, PEER), FP,
                            lambda: (_ for _ in ()).throw(OSError()), instance_id="main")
    p.sweep_expired()
    assert slots == [(MODULE, "pending", 60), (MODULE, "pending", None)]
    assert not p.active_refs()


def test_fresh_phc_and_legacy_scrypt_compatibility(store):
    p, _, _ = store
    code = p.create(Purpose.MODULE, MODULE, expected_fp=FP)
    stored = p._db.execute("SELECT code_hash FROM pair_codes").fetchone()[0]
    assert stored.startswith("$argon2id$v=19$m=65536,t=3,p=1$")
    assert _verify(normalize(code), stored)
    assert _verify(normalize(code), _legacy_hash(normalize(code), bytes(range(16))))
    assert not _verify(normalize(code), "$argon2id$invalid")
    assert code not in p.revocation_ref(code)
    attempt = p.begin_module(MODULE, PEER)
    assert attempt.psk.hex() not in repr(attempt) and code not in repr(attempt)
    installed = []
    p.finish_module(attempt, FP, lambda: installed.append(FP))
    with pytest.raises(VadeError):
        p.finish_module(attempt, FP, lambda: installed.append(FP))
    assert installed == [FP]
    assert not p._module_attempts and not p._module_invites
    assert p._db.execute("SELECT count(*) FROM pair_attempts").fetchone()[0] == 0


@pytest.mark.parametrize("change", ["expire", "revoke", "replace", "wrong_fp", "purpose", "used", "failure"])
def test_completion_rechecks_exact_attempt_and_never_installs_after_loss_of_authority(store, change):
    p, now, audit = store
    code = (p.create(Purpose.BROWSER) if change == "purpose"
            else p.create(Purpose.MODULE, MODULE, ttl=10, expected_fp=FP))
    ticket = p.begin_module(MODULE, PEER)
    if change == "expire":
        now[0] += 10
    elif change in ("revoke", "replace"):
        assert p.revoke_by_ref(p.revocation_ref(code))
        if change == "replace":
            p.create(Purpose.MODULE, MODULE)
    elif change == "used":
        p.consume(code, Purpose.MODULE, ip=PEER, fingerprint=FP)
    elif change == "failure":
        for _ in range(5):
            p.note_failure(code)
    with pytest.raises(VadeError):
        p.finish_module(ticket, "0"*16 if change == "wrong_fp" else FP, lambda: pytest.fail("installed"))
    assert not p._module_attempts
    if change == "expire":
        assert audit == [(MODULE, "expired")]
    elif change == "failure":
        assert audit == [(MODULE, "attempts")]
    elif change == "replace":
        assert MODULE in p._module_invites
    elif change == "purpose":
        assert p.consume(code, Purpose.BROWSER, ip=PEER)


def test_reject_duplicates_and_reserve_shared_budget_then_charge_failures_once(store):
    p, _, audit = store
    for invalid in ("not_dns", "com.example.ui#main", "a." + "b"*128):
        with pytest.raises(VadeError):
            p.create("module", invalid)
    with pytest.raises(VadeError):
        p.create("module", MODULE, ttl=181)
    p.create("module", MODULE)
    with pytest.raises(VadeError):
        p.create("module", MODULE)
    for idx in range(5):
        attempt = p.begin_module(MODULE, PEER)
        with pytest.raises(VadeError):
            p.begin_module(MODULE, "127.0.0.2")
        if idx == 4:
            with pytest.raises(VadeError):
                p.begin_setup_attempt(PEER)
        p.abort_module(attempt)
        p.abort_module(attempt)
    assert p._db.execute("SELECT count(*) FROM pair_attempts").fetchone()[0] == 5
    assert not p._module_invites and audit == [(MODULE, "attempts")]
    with pytest.raises(VadeError) as error:
        p.begin_setup_attempt(PEER)
    assert error.value.code == "ADMIN_LOCKED"


def test_global_lock_outlives_counting_window_and_restart(tmp_path):
    now = [2000]
    def open_store():
        return PairingStore(tmp_path / "pairing.db", core_public_key=KEY, clock=lambda: now[0])
    p = open_store()
    for i in range(20):
        p.begin_setup_attempt(f"192.0.2.{i}")
    p.close()
    now[0] += 360
    p = open_store()
    try:
        with pytest.raises(VadeError) as blocked:
            p.begin_module(MODULE, PEER)
        assert blocked.value.code == "ADMIN_LOCKED" and blocked.value.data["retry_after"] == 540
        now[0] += 541
        p.begin_setup_attempt(PEER)
    finally:
        p.close()


def test_enrollment_is_durable_or_unpublished_and_does_not_upgrade_old_keys(tmp_path, monkeypatch):
    path = tmp_path / "whitelist.json"
    w = Whitelist(path)
    with monkeypatch.context() as patch:
        def unavailable(entries):
            raise OSError("test write unavailable")
        patch.setattr(w, "_flush", unavailable)
        with pytest.raises(OSError):
            w.enroll_module(MODULE, "main", KEY)
        assert not w.entries() and not path.exists()
    w.add(MODULE, "main", FP, public_key=KEY)
    with pytest.raises(VadeError):
        w.enroll_module(MODULE, "main", KEY)
    assert not w.module_only(FP)
    w.revoke(FP)
    w.enroll_module(MODULE, "main", KEY)
    with pytest.raises(VadeError):
        w.add(MODULE, "main", FP, public_key=KEY)
    with pytest.raises(VadeError):
        w.enroll_module("com.example.second", "main", KEY)
    with pytest.raises(VadeError):
        w.enroll_module(MODULE, "sibling", bytes(reversed(KEY)))
    assert Whitelist(path).module_only(FP)


@pytest.mark.parametrize("outcome", ["complete", "revoked", "replaced", "failed-install"])
def test_private_local_observer_names_an_exact_authenticated_invitation(store, outcome):
    p, _, _ = store
    code = p.create(Purpose.MODULE, MODULE, expected_fp=FP, instance_id="main")
    ref = p.revocation_ref(code)
    witness = p.watch_module(MODULE, "main", ref)
    assert witness.public is None
    with pytest.raises(VadeError):
        p.watch_module(MODULE, "other", ref)
    with pytest.raises(VadeError):
        p.watch_module(MODULE, "main", "f" * 64)
    if outcome in ("revoked", "replaced"):
        assert p.revoke_by_ref(ref)
        with pytest.raises(VadeError):
            p.watch_module(MODULE, "main", ref)
        if outcome == "revoked":
            assert witness.public is None
            return
        code = p.create(Purpose.MODULE, MODULE, expected_fp=FP, instance_id="main")
        other = p.watch_module(MODULE, "main", p.revocation_ref(code))
        assert other is not witness
    attempt = p.begin_module(MODULE, PEER)
    if outcome == "failed-install":
        with pytest.raises(OSError):
            p.finish_module(attempt, FP, lambda: (_ for _ in ()).throw(OSError()),
                            instance_id="main", authenticated_key=KEY)
    else:
        p.finish_module(attempt, FP, lambda: None, instance_id="main", authenticated_key=KEY)
    assert witness.public == (KEY if outcome == "complete" else None)
    if outcome == "replaced":
        assert other.public == KEY
