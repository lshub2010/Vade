"""No network, no external packages. Never import or execute a fixture wheel."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

import pytest

from vade.admin import local_bundle, local_modules
from vade.admin.app import COOKIE_NAME, create_admin_app
from vade.admin.local_bundle import catalogue, stage
from vade.admin.local_modules import LocalModules
from vade.identity.whitelist import Whitelist
from vade.registry.table import Registry

from .conftest import PASSWORD, bearer, client_for, login_browser, login_with_device, new_device

LIST = "/admin/api/local-modules"
INSTALL = LIST + "/install"
NAME = "com.example.echo"

# NFR-7: LocalModules.start offers a managed host only on Linux and macOS.
# Do not mock secure-open flags or skip by flag availability on supported hosts.
_MANAGED_HOST = sys.platform in {"linux", "darwin"}
_HOST_ONLY_REASON = "managed local module hosting requires Linux or macOS"
requires_managed_host = pytest.mark.skipif(not _MANAGED_HOST, reason=_HOST_ONLY_REASON)


def test_windows_catalog_offer_is_denied_before_any_file_access(monkeypatch, tmp_path):
    monkeypatch.setenv("VADE_LOCAL_MODULE_CATALOG", str(tmp_path / "catalog.json"))
    monkeypatch.setenv("VADE_LOCAL_MODULE_CATALOG_SHA256", "a" * 64)
    monkeypatch.setattr(local_modules, "sys", SimpleNamespace(platform="win32"))
    path = Mock(side_effect=AssertionError("unexpected certificate or catalogue access"))
    monkeypatch.setattr(local_modules, "Path", path)
    ctx = SimpleNamespace(local_modules=None, write_audit=Mock())

    LocalModules.start(ctx, "127.0.0.1", 8443, str(tmp_path / "tls.pem"))

    path.assert_not_called()  # start also audits read/parse failures; a denial alone is insufficient.
    ctx.write_audit.assert_called_once_with(kind="local_module.catalog", status="denied",
                                            code="INVALID_ARGUMENT", actor="system")
    assert ctx.local_modules is None


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


PAYLOAD = b"raise AssertionError('must not import')"


def write_wheel(path, distribution, members, *, corrupt_record=False):
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
        record = [f"{name},sha256="
                  + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
                  + f",{len(data)}" for name, data in members.items() if not corrupt_record]
        archive.writestr(f"{distribution}-1.0.dist-info/RECORD", "\n".join(record))


def bundle(tmp, bad_member=None, *, entry="echo_module", distribution="echo_module", corrupt_record=False):
    directory = tmp / "operator"
    directory.mkdir()
    from vade.admin.local_bundle import _NATIVE
    (directory / _NATIVE).write_bytes(b"test")
    (directory / "vade_protocol.py").write_bytes(b"")
    for package, dist, member in ((entry, distribution, "__main__.py"), ("vade_sdk", "vade_sdk", "transport.py"),
                                  ("websockets", "websockets", "asyncio/client.py")):
        path = directory / f"{dist}-1.0-py3-none-any.whl"
        members = {f"{package}/__init__.py": b"", f"{package}/{member}": PAYLOAD}
        if package == entry and bad_member:
            members[bad_member] = b"not allowed"
        write_wheel(path, dist, members, corrupt_record=corrupt_record and package == entry)
    row = dict(module_id=NAME, instance_id="main", source="test-echo", version="1.0.0",
               entrypoint=entry, files={p.name: digest(p) for p in directory.iterdir()})
    catalog = directory / "catalog.json"
    catalog.write_text(json.dumps({"format": 1, "items": [row]}))
    return catalog


@requires_managed_host
@pytest.mark.parametrize("member", ["../escape", "/absolute", "a\\b", "startup.pth", "pkg.data/bin/run"])
def test_bundle_rejects_unsafe_members(tmp_path, member):
    catalog = bundle(tmp_path, member)
    row = catalogue(catalog, digest(catalog))[NAME]
    with pytest.raises(ValueError):
        stage(catalog.parent, row, tmp_path / "runtime", b"abc")
    assert not (tmp_path / "runtime" / "escape").exists()


@requires_managed_host
def test_independent_pin_and_bytes_installed_are_the_verified_bytes(tmp_path):
    catalog = bundle(tmp_path)
    with pytest.raises(ValueError):
        catalogue(catalog, "0" * 64)
    row = catalogue(catalog, digest(catalog))[NAME]
    runtime = tmp_path / "runtime"
    stage(catalog.parent, row, runtime, b"abc")
    installed = runtime / "packages/echo_module/__main__.py"
    assert installed.read_bytes() == b"raise AssertionError('must not import')"
    wheel = next(catalog.parent.glob("echo*.whl"))
    original = wheel.read_bytes()
    wheel.write_bytes(b"changed after preview")
    assert installed.read_bytes() == b"raise AssertionError('must not import')"
    with pytest.raises(ValueError):
        stage(catalog.parent, row, tmp_path / "changed", b"abc")
    wheel.write_bytes(original)
    native = catalog.parent / "vade_protocol.py"
    native.rename(tmp_path / "other.py")
    native.symlink_to(tmp_path / "other.py")
    with pytest.raises(OSError):
        stage(catalog.parent, row, tmp_path / "redirected", b"abc")


@pytest.mark.parametrize("decoded_only", [True, pytest.param(False, marks=requires_managed_host)],
                         ids=["decoded-metadata", "pinned-file"])
@pytest.mark.parametrize("field,value", [
    ("entrypoint", "os"), ("entrypoint", "vade_sdk"), ("entrypoint", "mcp_bridge.py"),
    ("entrypoint", "/tmp/echo_module"), ("entrypoint", "echo_module --help"), ("source", "https://example.test"), ("module_id", "../../evil"),
    ("instance_id", "a/b"), ("version", "new; command"), ("argv", ["test"]),
])
def test_no_commands_ids_uploads_or_configuration(tmp_path, monkeypatch, decoded_only, field, value):
    catalog = bundle(tmp_path)
    doc = json.loads(catalog.read_bytes())
    if decoded_only:
        # Isolate schema checks from OS-specific secure I/O. The pinned-file
        # case below still exercises the real file reader on each supported OS.
        reader = Mock(return_value=doc)
        monkeypatch.setattr(local_bundle, "read_object", reader)
        assert NAME in catalogue(catalog, digest(catalog))
    doc["items"][0][field] = value
    catalog.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError):
        catalogue(catalog, digest(catalog))
    if decoded_only:
        reader.assert_called_with(catalog, 256 * 1024, digest(catalog))


@pytest.fixture
def service(ctx, tmp_path):
    # Integration fixture constructs the manager directly, past the start guard.
    if not _MANAGED_HOST:
        pytest.skip(_HOST_ONLY_REASON)
    path = bundle(tmp_path)
    ctx.whitelist = Whitelist(tmp_path / "identity/whitelist.json")
    ctx.registry = Registry(paired_fingerprint=ctx.whitelist.fingerprint_for)
    ctx._app = SimpleNamespace(identity=SimpleNamespace(public_key_hex="ab" * 32), stopping=False)
    ctx.local_modules = LocalModules(ctx, path, digest(path), "wss://127.0.0.1:1", b"abc")
    return ctx, create_admin_app(ctx)


async def authorized(client, ctx):
    dev, key = new_device(ctx)
    signed = await login_with_device(client, ctx, dev, key)
    return bearer(signed.json()["access_token"])


def body(row):
    return {"module_id": NAME, "instance_id": "main", "sha256": row["sha256"], "password": PASSWORD}


@pytest.mark.asyncio
async def test_ambient_or_unsigned_credentials_have_no_install_authority(service):
    ctx, app = service
    async with client_for(app) as client:
        signed = await authorized(client, ctx)
        token = signed["Authorization"].split()[1]
        cli = bearer(ctx.sessions.issue(mode="device")["access_token"])
        fake = bearer(ctx.sessions.issue(mode="device", device_id="fake")["access_token"])
        cookie = {"Cookie": COOKIE_NAME + "=" + token, "Origin": "https://127.0.0.1:8444"}
        for headers in (cli, fake, cookie, {**signed, **cookie}):
            result = await client.get(LIST, headers=headers)
            assert "etag" not in result.text
            assert (await client.post(INSTALL, headers=headers, json={})).status_code in {401, 403}
        await login_browser(client, ctx)
        origin = {"Origin": "https://127.0.0.1:8444"}
        assert "etag" not in (await client.get(LIST, headers=origin)).text
        result = await client.post(INSTALL, headers=origin, json={})
        assert result.status_code == 403 and "READ_ONLY_SESSION" in result.text
        assert not ctx.local_modules.jobs


@pytest.mark.asyncio
async def test_strict_selection_step_up_and_manual_ownership(service, monkeypatch):
    ctx, app = service
    manager = ctx.local_modules
    monkeypatch.setattr(manager, "_allowed_host", lambda: True)  # no launches on any host
    async with client_for(app) as client:
        signed = await authorized(client, ctx)
        [row] = (await client.get(LIST, headers=signed)).json()["items"]
        assert row["state"] == "available"
        assert sorted(row) == sorted(["module_id", "instance_id", "source", "version", "state", "sha256", "etag"])
        assert row == (await client.get(LIST, headers=signed)).json()["items"][0]
        chosen = body(row)
        edit = {**signed, "If-Match": row["etag"]}
        result = await client.post(INSTALL, headers=edit, json={**chosen, "password": "wrong"})
        assert result.status_code == 403 and "PERMISSION_DENIED" in result.text
        for key in ("path", "script", "command", "argv", "url", "environment"):
            result = await client.post(INSTALL, headers=edit, json={**chosen, key: "dummy"})
            assert result.status_code == 400
        duplicate = json.dumps(chosen)[:-1] + ', "module_id":"com.example.echo"}'
        assert (await client.post(INSTALL, headers={**edit, "Content-Type": "application/json"},
                                  content=duplicate)).status_code == 400
        for headers in (signed, {**signed, "If-Match": "*"},
                        {**edit, **await authorized(client, ctx)}):
            assert (await client.post(INSTALL, headers=headers, json=chosen)).status_code == 409
        assert (await client.post(INSTALL, headers=edit, json={**chosen, "sha256": "0" * 64})).status_code == 409
        ctx.registry.invitation_slot(NAME, "pending", 60)
        assert manager.state(NAME) == "blocked"
        ctx.registry.invitation_slot(NAME, "pending", None)
        manual = ctx.whitelist.enroll_module(NAME, "manual", bytes(range(32)))
        assert manager.state(NAME) == "blocked"
        assert (await client.post(INSTALL, headers=edit, json=chosen)).status_code == 409
        await manager.close()
        assert ctx.whitelist.entries() == (manual,) and not manager.jobs


@pytest.mark.asyncio
async def test_integrity_failure_rollback_explicit_retry_and_spawn_failure(service, monkeypatch):
    ctx, app = service
    manager = ctx.local_modules
    monkeypatch.setattr(manager, "_allowed_host", lambda: True)
    launches = []

    async def fail(*args):
        launches.append(True)
        raise OSError("simulated spawn failure")

    monkeypatch.setattr(manager, "_spawn", fail)
    wheel = next(manager.directory.glob("echo*.whl"))
    original = wheel.read_bytes()
    async with client_for(app) as client:
        signed = await authorized(client, ctx)
        [first] = (await client.get(LIST, headers=signed)).json()["items"]
        wheel.write_bytes(b"tampered")
        previous = None
        for attempt in range(2):
            [row] = (await client.get(LIST, headers=signed)).json()["items"]
            assert row["etag"] != previous
            headers = {**signed, "If-Match": row["etag"]}
            previous = row["etag"]
            assert (await client.post(INSTALL, headers=headers, json=body(first))).status_code == 202
            await asyncio.gather(*(job.task for job in list(manager.jobs.values())))
            assert len(launches) == attempt
            assert manager.state(NAME) == "failed" and not list(manager.root.iterdir())
            assert not ctx.whitelist.entries() and not ctx.pairing.active_refs()
            assert (await client.post(INSTALL, headers=headers, json=body(first))).status_code == 409
            wheel.write_bytes(original)


@pytest.mark.asyncio
async def test_root_and_revoked_device_are_blocked(service, monkeypatch):
    ctx, app = service
    async with client_for(app) as client:
        signed = await authorized(client, ctx)
        with monkeypatch.context() as m:
            m.setattr(os, "geteuid", lambda: 0, raising=False)
            [item] = (await client.get(LIST, headers=signed)).json()["items"]
            assert item["state"] == "blocked" and "etag" not in item
        monkeypatch.setattr(ctx.local_modules, "_allowed_host", lambda: True)
        [item] = (await client.get(LIST, headers=signed)).json()["items"]

        async def revoke_during_step_up(*args):
            ctx.devices.revoke(ctx.devices.all()[0].device_id)
            return True

        monkeypatch.setattr("vade.admin.app.verify_password_async", revoke_during_step_up)
        assert (await client.post(INSTALL, headers={**signed, "If-Match": item["etag"]},
                                  json=body(item))).status_code == 401
        assert not ctx.local_modules.jobs


@pytest.mark.skipif(os.name != "posix", reason="the local runner is POSIX-only")
@pytest.mark.parametrize("end", ["worker_exit", "lease_eof"])
@pytest.mark.asyncio
async def test_only_managed_group_terminates_even_when_helper_ignores_term(tmp_path, end):
    import fcntl
    import sys
    from vade.admin import local_child
    from vade.admin.local_modules import Job

    # A harmless helper holds a lock and ignores TERM. An independent
    # process outside that group must remain alive throughout both cases.
    ready = tmp_path / "helper.lock"
    helper = """
import fcntl, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(sys.argv[1], "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    lock.write("ready")
    lock.flush()
    time.sleep(10)
"""
    worker = """
import runpy, sys, time
runpy.run_path(sys.argv[1])["_supervise"](int(sys.argv[2]))
import subprocess, pathlib
subprocess.Popen([sys.executable, "-I", "-c", sys.argv[3], sys.argv[4]])
path = pathlib.Path(sys.argv[4])
while not path.exists() or not path.stat().st_size:
    time.sleep(0.02)
if sys.argv[5] == "lease_eof":
    time.sleep(10)
"""
    manual = await asyncio.create_subprocess_exec(sys.executable, "-I", "-c", "import time;time.sleep(10)")
    read_end, write_end = os.pipe()
    job = Job(lease=write_end)
    try:
        job.process = proc = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-S", "-c", worker, local_child.__file__, str(read_end), helper, str(ready), end,
            start_new_session=True, pass_fds=(read_end,), stdin=asyncio.subprocess.PIPE)
        for _ in range(150):
            if ready.exists() and ready.stat().st_size:
                break
            await asyncio.sleep(0.02)
        assert ready.read_text() == "ready"
        if end == "lease_eof":
            await asyncio.wait_for(LocalModules._stop(None, job), 3)
        else:
            await asyncio.wait_for(proc.wait(), 3)
        with ready.open() as lock:
            # Group death is concurrent; a scheduled-away helper can
            # release its lock a few scheduler ticks after its leader.
            for _ in range(50):
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.01)
            else:
                pytest.fail("helper survived supervisor shutdown")
        assert manual.returncode is None
    finally:
        os.close(read_end)
        await LocalModules._stop(None, job)
        if manual.returncode is None:
            manual.terminate()
        await manual.wait()


def test_uncommitted_directory_is_quarantined_and_key_retained(service):
    ctx, _ = service
    manager = ctx.local_modules
    manager.root.mkdir(mode=0o700)
    home = manager.root / NAME
    home.mkdir(mode=0o700)
    key = home / "module.key"
    key.write_bytes(b"uncommitted")
    key.chmod(0o600)
    assert manager.state(NAME) == "blocked"
    assert key.read_bytes() == b"uncommitted" and not manager.jobs


def test_local_tls_requires_exact_ip_san(service, tmp_path, monkeypatch):
    from vade.identity.tls import ensure_certificates
    ctx, _ = service
    path = ctx.local_modules.directory / "catalog.json"
    monkeypatch.setenv("VADE_LOCAL_MODULE_CATALOG", str(path))
    monkeypatch.setenv("VADE_LOCAL_MODULE_CATALOG_SHA256", digest(path))
    cert, _ = ensure_certificates(None, None, tmp_path)
    ctx.local_modules = None
    LocalModules.start(ctx, "::1", 8443, cert)
    assert ctx.local_modules is None
    LocalModules.start(ctx, "127.0.0.1", 8443, cert)
    assert ctx.local_modules is not None


def test_managed_updates_bind_epoch_version_role_socket_and_no_takeover(service):
    from dataclasses import replace
    from vade.admin.local_modules import Job
    from tests.registry.test_table import manifest
    ctx, _ = service
    manager = ctx.local_modules
    public = bytes(range(32))
    entry = ctx.whitelist.enroll_module(NAME, "main", public)
    fp = entry.fingerprint
    ctx.registry.restore_enrolled_module(NAME, "main", fp)
    current = replace(manifest(module=NAME, instance="main"), version="1.0.0")
    manager.jobs[NAME] = Job(public=public.hex())
    item = manager.items[NAME]
    assert manager._resumable(item, public.hex())
    assert manager.accepts(current, fp, "a")
    ctx.registry.register(current, fingerprint=fp, connection_id="a")
    manager.registered(current, fp, "a")
    assert not manager._resumable(item, public.hex())
    assert not manager.accepts(current, fp, "b")
    assert manager.accepts(current, fp, "a", update=True)
    for changed in (replace(current, version="2.0.0"), replace(current, instance_id="other"),
                    replace(current, role="ui"), replace(current, role="model")):
        assert not manager.accepts(changed, fp, "a", update=True)
    assert not manager.accepts(current, fp, "b", update=True)
    assert manager.accepts(replace(current, module_id="com.example.other"), fp, "b", update=True)


@requires_managed_host
@pytest.mark.parametrize("entry,distribution", [
    ("echo_module", "echo_module"),
    ("mcp_bridge", "mcp_bridge_module"),
    ("different_package", "independent_distribution"),
])
def test_entrypoint_is_proven_by_own_wheel_record(tmp_path, entry, distribution):
    path = bundle(tmp_path, entry=entry, distribution=distribution)
    row = catalogue(path, digest(path))[NAME]
    runtime = tmp_path / "runtime"
    stage(path.parent, row, runtime, b"abc")
    assert (runtime / "packages" / entry / "__main__.py").read_bytes() == PAYLOAD


@requires_managed_host
def test_reject_entrypoint_not_attested_by_its_wheel(tmp_path):
    path = bundle(tmp_path, entry="reviewed_package", distribution="other_project", corrupt_record=True)
    row = catalogue(path, digest(path))[NAME]
    runtime = tmp_path / "runtime"
    with pytest.raises(ValueError, match="invalid local module bundle"):
        stage(path.parent, row, runtime, b"abc")
    assert not (runtime / "env").exists()


@pytest.mark.parametrize("receipt", [
    b"[" * 1100 + b"]" * 1100,
    b'{"core":{"secret":"not displayable"}, "core": "repeat"}',
    b'{"public": [1,2,3],"core":null,"sha256":null,"ready":true}',
    b'{"public": [1,2,3],"core":"@core@","sha256":"@sha@","ready":true}',
    b'{"public":"@public@","core":"@core@","sha256":"@sha@","ready":1}',
    b"[]", b'{"secret":"unterminated', b"\xff",
], ids=["too-deep", "duplicate", "null-fields", "wrong-public-type", "nonboolean",
        "non-object", "truncated", "invalid-utf8"])
@pytest.mark.asyncio
async def test_corrupt_receipt_only_blocks_its_owned_item_on_start(service, monkeypatch, tmp_path, receipt):
    from dataclasses import replace
    from tests.registry.test_table import manifest
    from vade.identity.tls import ensure_certificates

    ctx, _ = service
    manager = ctx.local_modules
    path = manager.directory / "catalog.json"
    doc = json.loads(path.read_text())
    good, manual = "com.example.other", "com.example.manual"
    doc["items"].append({**doc["items"][0], "module_id": good})
    path.write_text(json.dumps(doc))
    pin = digest(path)
    rows = catalogue(path, pin)
    manager.root.mkdir(mode=0o700)
    public = bytes(range(32))
    corrupt = receipt.replace(b"@core@", manager.core_key.encode())
    corrupt = corrupt.replace(b"@sha@", rows[NAME]["sha256"].encode()).replace(b"@public@", public.hex().encode())
    receipt_paths = {}
    for mod, blob in [(NAME, corrupt), (good, json.dumps({
            "core": manager.core_key, "sha256": rows[good]["sha256"], "public": public.hex(), "ready": True,
    }).encode())]:
        home = manager.root / mod
        home.mkdir(mode=0o700)
        rp = receipt_paths[mod] = home / "receipt.json"
        rp.write_bytes(blob)
        (home / "module.key").touch(mode=0o600)
    managed_key = ctx.whitelist.enroll_module(good, "main", public)
    ctx.registry.restore_enrolled_module(good, "main", managed_key.fingerprint)
    manual_key = ctx.whitelist.enroll_module(manual, "main", b"z" * 32)
    ctx.registry.register(replace(manifest(module=manual, instance="main"), version="1.0.0"),
                          fingerprint=manual_key.fingerprint, connection_id="unrelated")
    prior = ctx.registry.get(manual, "main")
    launched = []
    monkeypatch.setattr(LocalModules, "_allowed_host", lambda self: True)
    monkeypatch.setattr(LocalModules, "_begin", lambda self, name, session: launched.append((name, session)))
    monkeypatch.setenv("VADE_LOCAL_MODULE_CATALOG", str(path))
    monkeypatch.setenv("VADE_LOCAL_MODULE_CATALOG_SHA256", pin)
    cert, _ = ensure_certificates(None, None, tmp_path)
    LocalModules.start(ctx, "127.0.0.1", 12345, cert)
    assert launched == [(good, None)]
    assert ctx.registry.get(manual, "main") is prior
    assert ctx.whitelist.entries() == (manual_key, managed_key)
    async with client_for(create_admin_app(ctx)) as client:
        result = await client.get(LIST, headers=await authorized(client, ctx))
        assert result.status_code == 200
        bad, valid = result.json()["items"]
        assert bad == {k: rows[NAME][k] for k in ("module_id", "instance_id", "version", "sha256", "source")} | {"state": "blocked"}
        assert valid["state"] == "offline" and "etag" in valid
        assert "not displayable" not in result.text and "secret" not in result.text
        assert receipt_paths[NAME].read_bytes() == corrupt and not ctx.local_modules.jobs
