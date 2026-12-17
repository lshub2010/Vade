"""One-command offline, non-root trial of a verified Linux Core archive.

A separate operator provisions TLS; no public bind, credential discovery,
trust-store changes, system service, model API, or automatic pairing here.
Use a dedicated account, trusted parent paths and a private terminal.
"""
from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import os
from pathlib import Path
import platform
import re
import ssl
import stat
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "deploy/local-cp312-x64.txt"
HOST = "127.0.0.1"
DATA, ADMIN = 8443, 8444
MARKER = b"vade-local-trial-v1\n"


class Refused(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Refused(message)


def private(path: Path, *, directory=False):
    try:
        info = path.lstat()
    except OSError:
        raise Refused("Missing private directory, trial file or TLS input; see README.") from None
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    require(kind(info.st_mode) and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077 and (directory or info.st_nlink == 1),
            "Use account-owned 0700 directories and 0600 regular files, without links.")


def preflight(state: Path, pair: bool):
    require(sys.platform == "linux" and platform.machine() == "x86_64"
            and sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 12),
            "Use the Linux x86_64 archive, glibc >= 2.34 and CPython 3.12.")
    require(os.getuid() == os.geteuid() != 0 and os.getgid() == os.getegid() != 0
            and 0 not in os.getgroups(), "Use a dedicated unprivileged account.")
    require(not pair or sys.stdin.isatty() and sys.stdout.isatty() and sys.stderr.isatty(),
            "Browser code requires a private interactive terminal without redirection.")
    require(state.is_absolute() and state.resolve() == state and str(state).isprintable()
            and not state.is_relative_to(ROOT) and not ROOT.is_relative_to(state),
            "Use a separate absolute private directory without symlinks.")
    private(state, directory=True)
    private(state / "tls", directory=True)
    for name in ("server.crt", "ca.crt", "server.key"):
        private(state / "tls" / name)
    for name in ("core/vade/__main__.py", "protocol/core/python/libvade_protocol.so",
                 "protocol/core/python/vade_protocol.py", "admin-ui/dist/index.html",
                 "schema/config.schema.json", "deploy/local-cp312-x64.txt"):
        require((ROOT / name).is_file(), "Use the complete, verified Linux archive, not a checkout.")


def install(state: Path, target: Path):
    """The release lock pins every wheel, including transitive requirements."""
    wheels = state / "wheels"
    private(wheels, directory=True)
    entries = list(wheels.iterdir())
    require(entries and all(p.is_file() and not p.is_symlink()
                            and re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", p.name) for p in entries),
            "Provide only the matching local wheels in wheels/.")
    result = subprocess.run(
        [sys.executable, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check",
         "--no-input", "install", "--no-index", "--no-cache-dir", "--no-deps",
         "--require-hashes", "--only-binary=:all:", "--ignore-installed", "--no-compile",
         "--target", str(target), "--find-links", wheels.as_uri(), "-r", str(LOCK)],
        cwd=target.parent, env={"PATH": "/usr/bin:/bin", "HOME": str(target.parent),
                                "TMPDIR": str(target.parent), "LANG": "C.UTF-8",
                                "PIP_CONFIG_FILE": os.devnull},
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=120, check=False)
    require(result.returncode == 0, "Offline install failed. Check pip, platform and locked wheels.")


def tls_context(state: Path):
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client.load_verify_locations(cafile=str(state / "tls/ca.crt"))
    client.hostname_checks_common_name = False
    return client


def check(state: Path, archive_version: str):
    """Validate both peers, including exact leaf, without a proxy or redirect."""
    context = tls_context(state)
    leaf = (state / "tls/server.crt").read_text(encoding="ascii").split("-----END CERTIFICATE-----")[0]
    expected = ssl.PEM_cert_to_DER_cert(leaf + "-----END CERTIFICATE-----\n")
    version = None
    for port, path in ((DATA, "/healthz"), (ADMIN, "/admin/api/health")):
        conn = http.client.HTTPSConnection(HOST, port, context=context, timeout=3)
        try:
            conn.connect()
            require(conn.sock.getpeercert(binary_form=True) == expected, "Unexpected Core certificate.")
            conn.request("GET", path)
            response = conn.getresponse()
            raw = response.read(8193)
            require(response.status == 200 and len(raw) <= 8192, "Core health check failed.")
            obj = json.loads(raw)
            require(type(obj) is dict and obj.get("ok") is True, "Core is not ready.")
            if port == DATA:
                version = obj.get("version")
                require(version == archive_version, "Listener version does not match this Core archive.")
                require(obj.get("policy_mode") == "default",
                        "Expected the normal Core approval policy.")
            else:
                require(obj.get("version") == version, "Core listener versions disagree.")
        finally:
            conn.close()
    print(f"Trusted TLS and health OK on both local ports, Core {version}. "
          "Pairing and model not tested.")


def verify_tls(state: Path, cert: str, key: str):
    """Complete an in-memory handshake with the supplied CA before creating any data."""
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, key, password=lambda: b"")
    cin, cout, sin, sout = (ssl.MemoryBIO() for _ in range(4))
    c = tls_context(state).wrap_bio(cin, cout, server_hostname=HOST)
    s = server.wrap_bio(sin, sout, server_side=True)
    for _ in range(12):
        done = True
        for peer, source, dest in ((c, cout, sin), (s, sout, cin)):
            try:
                peer.do_handshake()
            except ssl.SSLWantReadError:
                done = False
            dest.write(source.read())
        if done:
            return
    raise Refused("Incomplete TLS handshake.")


def existing_trial(data: Path, *, resume: bool) -> bool:
    """An update must not silently become first boot or regenerate a missing key."""
    if not os.path.lexists(data):
        require(not resume, "No previous trial here. Check the state directory before resuming.")
        return False
    private(data, directory=True)
    marker = data / ".local-trial"
    private(marker)
    require(marker.read_bytes() == MARKER, "Refusing to adopt an unrelated data directory.")
    identity = data / "core.key"
    require(os.path.lexists(identity), "Trial identity is missing. Stop and check your backup.")
    private(identity)
    require(identity.stat().st_size in (64, 65), "Unexpected identity file size. Check your backup.")
    overrides = data / "config.overrides.json"
    if os.path.lexists(overrides):
        private(overrides)
    return True


def run_trial(state: Path, packages: Path, *, pair: bool, resume: bool, dry_run: bool):
    sys.path[:0] = [str(ROOT / "core"), str(ROOT / "protocol/core/python"), str(packages)]
    import uvicorn
    from vade import __main__ as cli, __version__
    from vade.identity.tls import spki_fingerprint_hex

    cli.security.protect_process()
    # Load the actual bundled native library. UniFFI checks its own ABI at import.
    try:
        import vade_protocol
        require(vade_protocol.protocol_version() == 1, "Expected Vade protocol v1.")
    except (ImportError, OSError, RuntimeError):
        raise Refused("Cannot load the matching native protocol; verify the Linux archive.") from None
    cert, key = (str(state / "tls" / n) for n in ("server.crt", "server.key"))
    cli.security.validate_tls_pair(cert, key)
    verify_tls(state, cert, key)
    pin = spki_fingerprint_hex(cert)
    data = state / "trial-data"
    existing = existing_trial(data, resume=resume)
    try:
        config = cli.load_config(cli={
            "core.data_dir": str(data), "core.listen": f"{HOST}:{DATA}",
            "core.admin_host": f"{HOST}:{ADMIN}", "tls.cert": cert, "tls.key": key,
            "llm.provider": "mock", "dev.allow_all": False,
        })
    except cli.ConfigError:
        raise Refused("Settings are incompatible. Preserve the overrides and check the release notes.") from None
    print(f"Local trial only · Core {__version__} · mock model · TLS SPKI[:16] {pin}", flush=True)
    if dry_run:
        kind = "existing trial" if existing else "new trial"
        print(f"Preflight OK ({kind}): offline dependencies, protocol, TLS and settings. "
              "No startup, database, pairing or client check.")
        return 0
    if not existing:
        data.mkdir(mode=0o700)
        with (data / ".local-trial").open("xb") as f:
            f.write(MARKER)
    print("Wait for both listeners. Verify with --check in a second terminal. "
          "Compare the TLS pin over a trusted channel; never ignore a certificate warning.",
          flush=True)
    app = cli.App(config)
    return cli._serve(app, uvicorn, strict=True, pair_banner=pair,
                      print_setup_token=False, on_ready=lambda ready: show_admin_fp8(app, ready))


def show_admin_fp8(app, ready):
    """A trusted terminal comparison for the bundled UI, not a TLS pin."""
    if not sys.stdout.isatty() or ready.get("admin_url") != f"https://{HOST}:{ADMIN}":
        return
    admin = getattr(app, "admin", None)
    if admin is not None and re.fullmatch(r"[0-9a-f]{16}", admin.identity.fp8):
        print(f"Admin fp8: {admin.identity.fp8} (compare before entering the password)", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("state", type=Path, help="private trial directory outside the archive")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="probe both TLS health endpoints only")
    modes.add_argument("--browser-code", action="store_true", help="mint a short-lived code on a private TTY")
    modes.add_argument("--preflight", action="store_true", help="check offline runtime, TLS and settings without starting Core")
    parser.add_argument("--resume", action="store_true", help="require an existing trial and identity; never initialize a new trial")
    args = parser.parse_args()
    if args.resume and args.check:
        parser.error("--resume cannot be combined with --check")
    require(sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode,
            "Use python3.12 -ISB deploy/start_local.py.")
    os.umask(0o077)
    state = args.state
    preflight(state, args.browser_code)
    os.environ.clear()
    tempfile.tempdir = str(state)
    os.environ.update(PATH="/usr/bin:/bin", HOME=str(state), LANG="C.UTF-8")
    os.chdir(state)
    if args.check:
        sys.path.insert(0, str(ROOT / "core"))
        from vade import __version__
        check(state, __version__)
        return 0
    fd = os.open(state, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("A local trial already owns this directory.") from None
        with tempfile.TemporaryDirectory(dir=state, prefix=".offline-") as tmp:
            packages = Path(tmp) / "packages"
            install(state, packages)
            return run_trial(state, packages, pair=args.browser_code, resume=args.resume,
                             dry_run=args.preflight)
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Refused as err:
        sys.exit(f"vade-local: {err}")
    except Exception:
        sys.exit("vade-local: check the verified archive, local CA, server key, "
                 "127.0.0.1 IP SAN, permissions, ports and Core health.")
