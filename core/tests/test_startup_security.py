"""FR-3.1/3.11: synthetic credentials and pre-bind sentinels, never a remote socket."""

from __future__ import annotations

import datetime as dt
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from vade import __main__ as cli
from vade import _startup_security as security
from vade.admin import locks
from vade.app import App
from vade.config import load_config
from vade.errors import VadeError
from vade.identity.tls import ensure_certificates


class BeforeBind(Exception):
    """A successful preflight has reached the mocked server builder."""


def app_at(tmp_path, listen="127.0.0.1:0", **overrides):
    return App(load_config(environ={}, cli={
        "core.data_dir": str(tmp_path / "state"),
        "core.listen": listen,
        "core.admin_host": "127.0.0.1:0",
        **overrides,
    }))


@pytest.fixture
def before_lock(monkeypatch):
    calls = []
    monkeypatch.setattr(security, "protect_process", lambda: calls.append("protect"))
    monkeypatch.setattr(locks, "acquire_instance_lock", lambda *_: pytest.fail("lock before refusal"))
    return calls


@pytest.mark.parametrize("listen", [
    "0.0.0.0:8443", "192.0.2.10:0", "vade.invalid:443", "localhost.invalid:8443",
    "[::]:8443", "[2001:db8::1]:8443", "127.0.0.1.invalid:8443",
])
def test_nonlocal_data_without_tls_refused_before_startup(tmp_path, before_lock, listen):
    obj = app_at(tmp_path, listen, **{"dev.allow_all": True})
    with pytest.raises(VadeError) as caught:
        cli._serve(obj, object(), strict=False, pair_banner=False)
    assert caught.value.code == "INVALID_ARGUMENT" and "data plane" in caught.value.message
    assert "TLS" in caught.value.message
    assert before_lock == [] and not obj.started and not (tmp_path / "state").exists()


def test_remote_admin_gate_is_independent(tmp_path, before_lock):
    obj = app_at(tmp_path, **{"core.admin_host": "0.0.0.0:8444"})
    with pytest.raises(VadeError, match="admin plane"):
        cli._serve(obj, object(), strict=False)
    assert before_lock == [] and not (tmp_path / "state").exists()


@pytest.mark.parametrize("value", ["host", "localhost:65536", "[::1]:-1", ":0", "host:1:2", "host:"])
def test_malformed_bind_is_configuration_error(value):
    with pytest.raises(VadeError, match="INVALID_ARGUMENT"):
        security.data_bind(value)


@pytest.mark.parametrize("tls", [
    {"tls.cert": "certificate-only"}, {"tls.key": "key-only"},
    {"tls.cert": "", "tls.key": ""}, {"tls.cert": " ", "tls.key": "placeholder"},
])
def test_partial_or_blank_tls_never_degrades_to_plaintext_even_locally(tmp_path, before_lock, tls):
    with pytest.raises(VadeError, match="requires both"):
        cli._serve(app_at(tmp_path, **tls), object(), strict=False)
    assert before_lock == [] and not (tmp_path / "state").exists()


def pem_pair(path, *, start=-1, end=1, client_only=False, encrypted=False):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    private = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "unit.invalid")])
    builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
               .serial_number(x509.random_serial_number()).public_key(private.public_key())
               .not_valid_before(now + dt.timedelta(days=start))
               .not_valid_after(now + dt.timedelta(days=end)))
    if client_only:
        builder = builder.add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=True)
    leaf = builder.sign(private, hashes.SHA256())
    cert, key = path / "sample.crt", path / "sample.key"
    cert.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    enc = (serialization.BestAvailableEncryption(b"synthetic-test-passphrase") if encrypted
           else serialization.NoEncryption())
    key.write_bytes(private.private_bytes(serialization.Encoding.PEM,
                                          serialization.PrivateFormat.PKCS8, enc))
    return str(cert), str(key)


@pytest.mark.parametrize("case", [
    "missing", "invalid", "directory", "mismatch", "expired", "future", "client_only", "encrypted",
])
def test_invalid_tls_before_state_creation_redacts_paths(tmp_path, before_lock, case):
    attrs = {"expired": {"start": -3, "end": -2}, "future": {"start": 1, "end": 3},
             "client_only": {"client_only": True}, "encrypted": {"encrypted": True}}
    cert, key = pem_pair(tmp_path, **attrs.get(case, {}))
    if case == "missing":
        key = str(tmp_path / "missing.key")
    elif case == "invalid":
        Path(key).write_bytes(b"synthetic-private-material")
    elif case == "directory":
        cert = str(tmp_path)
    elif case == "mismatch":
        _, key = ensure_certificates(None, None, tmp_path / "other")
    obj = app_at(tmp_path, "0.0.0.0:8443", **{"tls.cert": cert, "tls.key": key})
    with pytest.raises(VadeError) as err:
        cli._serve(obj, object(), strict=False)
    assert err.value.code == "INVALID_ARGUMENT" and "invalid TLS" in err.value.message
    assert str(tmp_path) not in str(err.value) and "synthetic" not in str(err.value)
    assert before_lock == ["protect"] and not (tmp_path / "state").exists()


@pytest.mark.parametrize("listen,host,use_tls", [
    ("127.0.0.1:0", "127.0.0.1", False),
    ("localhost:0", "127.0.0.1", False),
    ("[::1]:0", "::1", False),
    ("127.0.0.1:0", "127.0.0.1", True),
    ("0.0.0.0:0", "0.0.0.0", True),
])
def test_listener_receives_exact_checked_options_without_binding(tmp_path, monkeypatch,
                                                                 listen, host, use_tls):
    from vade import app as app_module
    from vade.transport import server

    kwargs = {}
    if use_tls:
        cert, key = pem_pair(tmp_path)
        kwargs = {"tls.cert": cert, "tls.key": key}
    obj = app_at(tmp_path, listen, **kwargs)
    calls = []

    def capture(_app, **options):
        assert options["host"] == host and options["port"] == 0
        assert options["proxy_headers"] is False
        assert options.get("ssl_certfile") == kwargs.get("tls.cert")
        assert options.get("ssl_keyfile") == kwargs.get("tls.key")
        calls.append("config")
        raise BeforeBind()

    def checked(certfile, keyfile):
        assert calls == ["protect"]
        calls.append("tls")
        validate(certfile, keyfile)

    async def startup():
        calls.append("started")

    validate = security.validate_tls_pair
    monkeypatch.setattr(security, "protect_process", lambda: calls.append("protect"))
    monkeypatch.setattr(security, "validate_tls_pair", checked)
    monkeypatch.setattr(locks, "acquire_instance_lock", lambda *_: calls.append("lock"))
    monkeypatch.setattr(obj, "startup", startup)
    monkeypatch.setattr(app_module, "install_components", lambda *args, **kwargs: None)
    monkeypatch.setattr(server, "CoreApp", lambda **kwargs: None)
    monkeypatch.setattr(cli, "build_module_crypto", lambda _: None)
    fake_uvicorn = SimpleNamespace(Config=capture, Server=object)
    with pytest.raises(BeforeBind):
        cli._serve(obj, fake_uvicorn, strict=False)
    assert calls == ["protect", *(["tls"] if use_tls else []), "lock", "started", "config"]
    assert not (tmp_path / "state").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="the kernel prctl check is Linux-only")
def test_verified_linux_dump_guard_in_disposable_child():
    # Never crash a process, generate a dump, or change the test runner's flags.
    child = subprocess.run(
        [sys.executable, "-c", """import ctypes
from vade._startup_security import protect_process
protect_process()
protect_process()
assert ctypes.CDLL(None).prctl(3, 0, 0, 0, 0) == 0
print("protected")"""],
        cwd=Path(__file__).resolve().parents[1], check=True, timeout=10,
        env={"PYTHONDONTWRITEBYTECODE": "1"}, text=True, capture_output=True,
    )
    assert child.stdout.strip() == "protected"


@pytest.mark.parametrize("setter,getter", [(-1, 0), (0, 1), (0, -1)])
def test_linux_failure_to_apply_or_verify_stops_before_reading_tls(tmp_path, monkeypatch,
                                                                  setter, getter):
    import ctypes

    class Lib:
        def __call__(self, option, *args):
            assert args == (0, 0, 0, 0)
            return setter if option == 4 else getter

    obj = app_at(tmp_path, "0.0.0.0:0", **{"tls.cert": "sample.crt", "tls.key": "sample.key"})
    monkeypatch.setattr(security, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **kw: SimpleNamespace(prctl=Lib()))
    monkeypatch.setattr(security, "validate_tls_pair", lambda *_: pytest.fail("read before guard"))
    monkeypatch.setattr(locks, "acquire_instance_lock", lambda *_: pytest.fail("lock before guard"))
    with pytest.raises(VadeError) as err:
        cli._serve(obj, object(), strict=False)
    assert err.value.code == "UNSUPPORTED"
    assert not (tmp_path / "state").exists()


def test_macos_fallback_is_process_scoped_and_explicit(monkeypatch, capsys):
    # The test models macOS even on hosts with no Unix resource module.
    resource = SimpleNamespace(RLIMIT_CORE=4, getrlimit=None, setrlimit=None)
    monkeypatch.setitem(sys.modules, "resource", resource)
    limits = [4, 10]
    monkeypatch.setattr(security, "sys", SimpleNamespace(platform="darwin", stderr=sys.stderr))
    monkeypatch.setattr(resource, "getrlimit", lambda key: tuple(limits))

    def apply(key, value):
        assert key == resource.RLIMIT_CORE
        limits[:] = value

    monkeypatch.setattr(resource, "setrlimit", apply)
    security.protect_process()
    assert limits == [0, 10]
    assert "does not cover OS crash reports" in capsys.readouterr().err
    monkeypatch.setattr(resource, "getrlimit", lambda key: (1, 10))
    with pytest.raises(VadeError, match="cannot verify"):
        security.protect_process()


@pytest.mark.parametrize("platform", ["win32", "other"])
def test_unknown_platform_refuses_explicitly(monkeypatch, platform):
    monkeypatch.setattr(security, "sys", SimpleNamespace(platform=platform))
    with pytest.raises(VadeError) as caught:
        security.protect_process()
    assert caught.value.code == "UNSUPPORTED"


def test_cli_bad_bind_exits_two_without_material_or_traceback(tmp_path, before_lock, monkeypatch, capsys):
    obj = app_at(tmp_path, "0.0.0.0:8443")
    monkeypatch.setattr(cli, "load_config", lambda **kwargs: obj.config)
    assert cli.main(["--no-pair-banner"]) == 2
    captured = capsys.readouterr()
    assert "INVALID_ARGUMENT" in captured.err and "data plane" in captured.err
    assert not captured.out and "Traceback" not in captured.err
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("mode", [[], ["--print-fingerprint"]])
def test_windows_native_cli_refuses_before_any_key_or_lock_io(tmp_path, monkeypatch, capsys, mode):
    obj = app_at(tmp_path)
    monkeypatch.setattr(security, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(cli, "load_config", lambda **kwargs: obj.config)
    monkeypatch.setattr(locks, "acquire_instance_lock", lambda *_: pytest.fail("lock before guard"))
    monkeypatch.setattr(App, "print_fingerprint", lambda *_: pytest.fail("key before guard"))
    assert cli.main(mode) == 2
    captured = capsys.readouterr()
    assert "UNSUPPORTED" in captured.err and "Linux or macOS" in captured.err
    assert not captured.out and not (tmp_path / "state").exists()


@pytest.mark.usefixtures("disposable_process_guard")
def test_serving_lease_released_after_constructor_failure(tmp_path, monkeypatch):
    obj = app_at(tmp_path)
    data_dir = tmp_path / "state"

    def fail_before_bind(*args, **kwargs):
        with pytest.raises(OSError):
            locks.acquire_instance_lock(data_dir)
        raise BeforeBind()

    monkeypatch.setattr(cli, "_serve_locked", fail_before_bind)
    with pytest.raises(BeforeBind):
        cli._serve(obj, object(), strict=False)
    fd = locks.acquire_instance_lock(data_dir)
    locks.release_instance_lock(fd)


def _service_file(tmp_path, model='provider = "module"\nfallback_to_builtin = false'):
    path = tmp_path / "service.toml"
    state = (tmp_path / "state").as_posix()
    path.write_text(f'[core]\ndata_dir = "{state}"\n[llm]\n{model}\n', encoding="utf-8")
    return str(path)


def test_check_config_has_no_startup_side_effects(tmp_path, monkeypatch, before_lock, capsys):
    path = _service_file(tmp_path)
    monkeypatch.setattr(cli, "App", lambda *_: pytest.fail("no live app during preflight"))
    args = ["--config", path, "--check-config", "--production"]
    assert cli.main(args) == 0
    assert before_lock == ["protect"]
    assert cli.main(args + ["--bind", "0.0.0.0:8443"]) == 2
    assert cli.main(args + ["--admin-bind", "127.0.0.1:8443"]) == 2
    assert not (tmp_path / "state").exists()
    assert "Traceback" not in capsys.readouterr().err


def test_explicit_missing_or_invalid_config_never_uses_defaults(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "App", lambda *_: pytest.fail("must fail before App"))
    config = tmp_path / "missing.toml"
    for content in (None, b'[core\nsecret = "test-marker"', b'\xff'):
        if content:
            config.write_bytes(content)
        assert cli.main(["--config", str(config)]) == 2
        err = capsys.readouterr().err
        assert "INVALID_ARGUMENT" in err and "Traceback" not in err and "test-marker" not in err


@pytest.mark.parametrize("model", [
    'provider = "mock"',
    'provider = "unknown"',
    'provider = "module"\nfallback_to_builtin = true',
    'model = "test"\nbase_url = "http://model.invalid/v1"',
    'model = "test"\nbase_url = "https://model.invalid:99999/v1"',
    'model = "test"\nbase_url = "https://model.invalid/v1?test-marker"',
    'model = "test"\nbase_url = "https://model.invalid/v1"\napi_key_env = "SERVICE_TEST_KEY"',
])
def test_service_rejects_unusable_or_unsafe_upstream(tmp_path, before_lock, monkeypatch, capsys, model):
    monkeypatch.delenv("SERVICE_TEST_KEY", raising=False)
    assert cli.main(["--production", "--check-config", "--config", _service_file(tmp_path, model)]) == 2
    err = capsys.readouterr().err
    assert "test-marker" not in err and "INVALID_ARGUMENT" in err
    assert before_lock == []


def test_production_respects_effective_overrides_and_suppresses_codes(tmp_path, monkeypatch, capsys):
    path = _service_file(tmp_path, 'model = "test"\nbase_url = "https://model.invalid/v1"\n'
                         'api_key_env = "SERVICE_TEST_KEY"')
    monkeypatch.setenv("SERVICE_TEST_KEY", "fixture-key-never-print")
    monkeypatch.setenv("VADE_DEV__ALLOW_ALL", "true")
    args = ["--config", path, "--production"]
    assert cli.main(args + ["--check-config"]) == 2
    monkeypatch.delenv("VADE_DEV__ALLOW_ALL")
    captured = {}
    monkeypatch.setattr(cli, "_serve", lambda *a, **kw: captured.update(kw) or 0)
    assert cli.main(args) == 0
    assert captured["strict"] and not captured["pair_banner"] and not captured["print_setup_token"]
    with pytest.raises(SystemExit) as refused:
        cli.main(args + ["--print-setup-token"])
    assert refused.value.code == 2
    stdout, stderr = capsys.readouterr()
    assert "fixture-key-never-print" not in stdout + stderr


def test_preflight_does_not_echo_invalid_environment_value(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VADE_DEV__ALLOW_ALL", "private-test-value")
    assert cli.main(["--config", _service_file(tmp_path), "--check-config"]) == 2
    err = capsys.readouterr().err
    assert "dev.allow_all" in err and "private-test-value" not in err


@pytest.mark.parametrize("data", ["127.0.0.1:18443", "127.0.0.1:8443"])
def test_reserved_admin_port_refused_before_state_io(tmp_path, before_lock, data):
    path = _service_file(tmp_path)
    admin = "127.0.0.1:8443"
    assert cli.main(["--config", path, "--production", "--check-config",
                     "--bind", data, "--admin-bind", admin]) == 2
    with pytest.raises(VadeError, match="8443"):
        cli._serve(app_at(tmp_path, data, **{"core.admin_host": admin}), object(), strict=False)
    assert not before_lock
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize(("data", "admin"), [
    ("[::1]:18443", "[0:0:0:0:0:0:0:1]:18443"),
    ("[0000:0000:0000:0000:0000:0000:0000:0001]:18443", "[::1]:18443"),
    ("127.0.0.1:47161", "localhost:47161"),
    ("localhost:47161", "127.0.0.1:47161"),
    ("[::1]:47161", "localhost:47161"),
])
def test_equivalent_listeners_refused_before_state_io(tmp_path, before_lock, data, admin, capsys):
    args = ["--config", _service_file(tmp_path), "--production", "--check-config",
            "--bind", data, "--admin-bind", admin]
    assert cli.main(args) == 2
    assert "cannot share" in capsys.readouterr().err
    with pytest.raises(VadeError, match="cannot share"):
        cli._serve(app_at(tmp_path, data, **{"core.admin_host": admin}), object(), strict=False)
    assert not before_lock
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize(("data", "admin"), [
    ("[::1]:18443", "[0:0:0:0:0:0:0:1]:18444"),
    ("[::1]:0", "[0:0:0:0:0:0:0:1]:0"),
    ("127.0.0.1:18443", "[::1]:18443"),
    # data_bind pins localhost to IPv4, so an explicit IPv6 admin bind is distinct.
    ("localhost:47161", "[0:0:0:0:0:0:0:1]:47161"),
    ("localhost:18443", "127.0.0.1:18444"),
    ("127.0.0.2:18443", "localhost:18443"),
    ("localhost:0", "127.0.0.1:0"),
])
def test_distinct_or_ephemeral_listeners_allowed(tmp_path, before_lock, data, admin):
    assert cli.main(["--config", _service_file(tmp_path), "--production", "--check-config",
                     "--bind", data, "--admin-bind", admin]) == 0
    assert before_lock == ["protect"]
    assert not (tmp_path / "state").exists()
