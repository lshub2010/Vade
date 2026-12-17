"""Private review, custody, lifecycle and no-ambient-fallback regressions."""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
import json
import os
import socket
from types import SimpleNamespace

import pytest

from vade.admin.local_bundle import catalogue, stage
from vade.admin.local_modules import Job, LocalModules
from vade.admin.local_profiles import _public, load_profiles
from vade.identity.pairing import ModuleConfirmation
from vade.identity.whitelist import Whitelist
from vade.registry.table import Registry

from .conftest import new_device
from .test_local_modules import NAME, bundle

pytestmark = pytest.mark.skipif(os.name != "posix", reason="local installer requires POSIX")


def digest(raw):
    return sha256(raw).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


@pytest.fixture
def reviewed(tmp_path):
    path = bundle(tmp_path)
    row = json.loads(path.read_text())["items"][0]
    row["source"] = "public-profile-test"
    schema, raw = encode({"format": [1], "name": ["fixture"]}), encode({"format": 1, "name": "fixture"})
    ref = {"schema_sha256": digest(schema), "sha256": digest(raw), "size": len(raw)}
    approval = {"module_id": NAME, "instance_id": "main", "package_sha256": digest(encode(row)),
                "schema_sha256": digest(schema), "config_sha256": digest(raw)}
    review = encode({"format": 1, "items": [approval]})
    contents = encode({"format": 2, "items": [{**row, "launch": ref}]})
    root = path.parent
    path.write_bytes(contents)
    (root / "public-profiles.json").write_bytes(review)
    (root / "schemas").mkdir()
    (root / "schemas" / (digest(schema) + ".json")).write_bytes(schema)
    parent = root / NAME / "main"
    parent.mkdir(parents=True)
    (parent / "launch.json").write_bytes(raw)
    for p in list(root.rglob("*")) + [root]:
        p.chmod(0o500 if p.is_dir() else 0o400)
    yield path, digest(contents), digest(review), raw
    for p in (root, root / "schemas", root / NAME, parent):
        if p.is_dir() and not p.is_symlink():
            p.chmod(0o700)


def test_public_reference_approval_and_payload_charge_are_independent(reviewed, tmp_path):
    path, pin, second, raw = reviewed
    rows = catalogue(path, pin)
    row = rows[NAME]
    with pytest.raises(ValueError):
        load_profiles(path.parent, rows, "")
    with pytest.raises(ValueError):
        load_profiles(path.parent, rows, "0" * 64)
    valid = load_profiles(path.parent, rows, second)[NAME]
    assert valid.item_hash == row["sha256"] and valid.payload == raw
    assert "fixture" not in repr(valid)
    with pytest.raises(ValueError):
        stage(path.parent, row, tmp_path / "unverified", b"abc")
    runtime = tmp_path / "runtime"
    stage(path.parent, row, runtime, b"abc", extra_bytes=valid.charged_bytes)
    assert not list(runtime.rglob("launch.json"))
    assert not list(runtime.rglob("public-profiles.json"))
    other = {k: v for k, v in row.items() if k != "sha256"}
    other["version"] = "2.0.0"
    changed = encode({"format": 2, "items": [other]})
    candidate = tmp_path / "changed.json"
    candidate.write_bytes(changed)
    with pytest.raises(ValueError):
        load_profiles(path.parent, catalogue(candidate, digest(changed)), second)


@pytest.mark.parametrize("override", [
    {"format": 1}, {"size": True}, {"size": 0}, {"size": 1025},
    {"sha256": "f" * 63}, {"schema_sha256": "X" * 64}, {"argv": []},
    {"source": "reviewed-module"}, {"path": "launch.json"}, {"environment": {}},
])
def test_only_closed_versioned_public_references(reviewed, tmp_path, override):
    data = json.loads(reviewed[0].read_bytes())
    row = data["items"][0]
    if "format" in override:
        data.update(override)
    elif "source" in override:
        row.update(override)
    else:
        row["launch"].update(override)
    candidate = tmp_path / "changed.json"
    candidate.write_bytes(encode(data))
    with pytest.raises(ValueError):
        catalogue(candidate, digest(candidate.read_bytes()))


@pytest.mark.parametrize("change", ["writable", "symlink-file", "symlink-dir", "hard-link", "stale", "truncated"])
def test_single_pinned_private_regular_input(reviewed, change, tmp_path):
    path, pin, second, raw = reviewed
    rows = catalogue(path, pin)
    cfg = path.parent / NAME / "main" / "launch.json"
    if change == "writable":
        cfg.chmod(0o600)
    elif change == "symlink-file":
        cfg.parent.chmod(0o700)
        target = tmp_path / "moved"
        cfg.rename(target)
        cfg.symlink_to(target)
        cfg.parent.chmod(0o500)
    elif change == "symlink-dir":
        parent = cfg.parent
        parent.parent.chmod(0o700)
        target = tmp_path / "moved"
        parent.chmod(0o700)
        parent.rename(target)
        target.chmod(0o500)
        parent.symlink_to(target, target_is_directory=True)
        parent.parent.chmod(0o500)
    elif change == "hard-link":
        os.link(cfg, tmp_path / "linked")
    else:
        cfg.chmod(0o600)
        cfg.write_bytes(raw[:-1] if change == "truncated" else raw.replace(b"fixture", b"another"))
        cfg.chmod(0o400)
    with pytest.raises((OSError, ValueError)):
        load_profiles(path.parent, rows, second)


@pytest.mark.parametrize("policy,value", [
    ({"name": ["x"]}, {"name": "X"}), ({"token": ["x"]}, {"token": "x"}),
    ({"psk": ["x"]}, {"psk": "x"}), ({"passwd": ["x"]}, {"passwd": "x"}),
    ({"name": ["x", "https://fixture:marker@example.invalid"]}, {"name": "x"}),
    ({"endpoint": ["http://local/?token=marker"]}, {"endpoint": "http://local/?token=marker"}),
    ({"api_key": ["x"]}, {"api_key": "x"}), ({"name": ["x"]}, {"name": "x", "other": 3}),
    ({"format": [True]}, {"format": 1}), ({"format": [1]}, {"format": True}),
    ({"format": [1]}, {"format": 1.0}), ({"a": [1, 1]}, {"a": 1}), ({"a": []}, {"a": "1"}),
    ({"name": ["a b"]}, {"name": "a b"}), ({"name": [{"a": 1}]}, {"name": {"a": 1}}),
    ({"name": ["x" * 257]}, {"name": "x" * 257}), ({"n": [65537]}, {"n": 65537}),
    ({"name": list(range(33))}, {"name": 1}), ({}, {}),
])
def test_public_vocabulary_is_closed_and_typed(policy, value):
    with pytest.raises(ValueError):
        _public(encode(policy), encode(value))


@pytest.mark.parametrize("case", [
    "ok", "resume", "resume-wrong-key", "resume-unfinished", "expired-session", "changed-epoch",
    "changed-job", "changed-generation", "changed-profile", "changed-item", "changed-payload", "wrong-core-key", "wrong-module-key",
    "missing-witness", "disabled", "no-lease", "closed", "wrong-challenge-shape",
])
def test_publish_once_after_matching_enrollment_or_no_bytes(ctx, reviewed, monkeypatch, case):
    path, pin, second, raw = reviewed
    monkeypatch.setenv("VADE_LOCAL_MODULE_PUBLIC_PROFILES_SHA256", second)
    ctx._app = SimpleNamespace(identity=SimpleNamespace(public_key_hex="cd" * 32), stopping=False)
    ctx.whitelist = Whitelist(ctx.config.data_dir / "identity" / "whitelist.json")
    ctx.registry = Registry(paired_fingerprint=ctx.whitelist.fingerprint_for)
    manager = LocalModules(ctx, path, pin, "wss://127.0.0.1:1", b"test")
    monkeypatch.setattr(manager, "_allowed_host", lambda: True)
    entry = ctx.whitelist.enroll_module(NAME, "main", bytes(range(32)))
    ctx.registry.restore_enrolled_module(NAME, "main", entry.fingerprint)
    item, profile = manager.items[NAME], manager.profiles[NAME]
    device, _ = new_device(ctx)
    session = ctx.sessions.resolve(ctx.sessions.issue(mode="device", device_id=device.device_id)["access_token"])
    resume = case.startswith("resume")
    if resume:
        session = None
    proof = None if resume else ModuleConfirmation(bytes(range(32)))
    receipt = {"public": entry.public_key, "ready": resume and case != "resume-unfinished"}
    monkeypatch.setattr(manager, "_receipt", lambda row: receipt)
    challenge = b"a" * 64 + b"\n"
    manager.revisions[NAME] = "01" * 32
    sender, recipient = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    with sender, recipient:
        sender.setblocking(False)
        recipient.setblocking(False)
        job = Job(process=SimpleNamespace(returncode=None), lease=100, public=entry.public_key,
                  expected=entry.public_key if resume else "", generation=manager.revisions[NAME],
                  launch_socket=sender, epoch=ctx.registry.approval_epoch(NAME))
        manager.jobs[NAME] = job
        if case == "resume-wrong-key":
            job.expected = "ab" * 32
        elif case == "expired-session":
            ctx.sessions.revoke(session.token)
        elif case == "changed-epoch":
            job.epoch -= 1
        elif case == "changed-job":
            manager.jobs[NAME] = Job()
        elif case == "changed-generation":
            manager.revisions[NAME] = "02" * 32
        elif case == "changed-profile":
            profile = replace(profile, payload=b"{}")
        elif case == "changed-payload":
            manager.profiles[NAME] = profile = replace(profile, payload=b"{}")
        elif case == "changed-item":
            item["version"] = "2.0.0"
        elif case == "wrong-core-key":
            ctx._app.identity.public_key_hex = "02" * 32
        elif case == "wrong-module-key":
            proof = ModuleConfirmation(b"b" * 32)
        elif case == "missing-witness":
            proof = None
        elif case == "disabled":
            ctx.whitelist.set_module_enabled(NAME, "main", entry.fingerprint, False)
        elif case == "no-lease":
            job.lease = None
        elif case == "closed":
            job.process.returncode = 0
        elif case == "wrong-challenge-shape":
            challenge = b"x\n"
        args = (item, session, job, profile, proof, challenge)
        if case in ("ok", "resume"):
            manager._publish(*args)
            assert job.published
            data = recipient.recv(1281)
            assert data[256:] == raw and data[:32].hex() == "a" * 64 and data[32:64].hex() == job.generation
            assert data[64:96].hex() == manager.core_key and data[96:128].hex() == entry.public_key
            assert data[128:160].hex() == item["sha256"] and data[224:256].hex() == digest(raw)
        else:
            with pytest.raises(ValueError):
                manager._publish(*args)
            assert not job.published
        assert job.launch_socket is None and sender.fileno() == -1
        with pytest.raises(ValueError):
            manager._publish(*args)
        with pytest.raises(BlockingIOError):
            recipient.recv(1281)
