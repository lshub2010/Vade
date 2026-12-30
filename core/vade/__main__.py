"""`python -m vade` entry point.

Pre-placed `admin` subparser (v1.18): `python -m vade admin <cmd>` is forwarded
to C5a's `vade.admin.cli:main`. Before C5a lands, the import failure must say
"admin module not installed" instead of dumping a traceback.

`--print-fingerprint` prints ONLY the core identity fp8. TLS fingerprint is a
separate command (`--print-tls-fingerprint`) and a separate value.

First run pairing (alpha A1-2): a browser can only attach after redeeming a
`purpose=browser` pair code, and there was no way to obtain one without a
cookie or the Noise handshake. On startup, once the listener is bound, the core
now mints one single-use browser code and prints a machine-parseable line:

    pair_code=青松-A7K2M9 purpose=browser expires_in=600s

`--no-pair-banner` suppresses both the mint and the print (scripts/tests).
The code is printed with `print`, never logged: `setup_logging` emits JSON
lines and a live pair code must not reach a log sink.

The admin plane (C5a) shares this process and this event loop. `_serve` starts
a second uvicorn listener on `[core].admin_host` (default `127.0.0.1:8444`)
next to the data plane, and one SIGTERM sets `should_exit` on both. A
non-loopback bind on either plane without `[tls].cert`/`[tls].key` is refused before any
socket exists: `/admin` carries the password and the setup token, so plain
HTTP there is not a "dev mode", it is the whole credential on the wire.
A non-loopback admin listener also requires a usable setup token before
initialisation, or a nonempty device table after it (AC-40).

First-run setup: on every start of an uninitialised core, `setup.token` is
regenerated (D59) — unless `VADE_SETUP_TOKEN` pins it — and its **masked**
form is printed with the listener banner. To read the value use the file
(0600) or `python -m vade admin print-setup-token`. Only the complete startup
flag `--print-setup-token` also prints the current value on a separate stdout line.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import Any, Callable

from .app import App, create_app
from . import _startup_security as security
from .config import ConfigError, load_config
from .identity import tls as tls_module
from .identity.pairing import Purpose
from .errors import VadeError

__all__ = [
    "main",
    "build_parser",
    "build_module_crypto",
    "announce_pair_code",
    "announce_setup_token",
    "mint_browser_pair_code",
    "pair_banner_lines",
    "setup_banner_lines",
    "install_shutdown_handlers",
    "PAIR_BANNER_TTL",
]

#: Browser pair codes are short-lived on purpose: the banner prints once, and
#: a code that outlives the terminal scrolls away with its own blast radius.
PAIR_BANNER_TTL = 600


def build_parser() -> argparse.ArgumentParser:
    # Never let an abbreviated diagnostic option reveal a setup credential.
    parser = argparse.ArgumentParser(prog="vade", description="Vade core", allow_abbrev=False)
    parser.add_argument("--config", default=None, help="path to core.toml")
    parser.add_argument("--bind", default=None, help="override [core].listen, e.g. 0.0.0.0:8443")
    parser.add_argument("--admin-bind", default=None, help="override [core].admin_host (C5a listener)")
    parser.add_argument("--admin-allow-cidr", action="append", default=None,
                        help="restrict admin peers to this IPv4/IPv6 CIDR (repeatable; direct peers only)")
    parser.add_argument("--san", action="append", default=None, help="extra TLS SAN (repeatable)")
    parser.add_argument("--print-fingerprint", action="store_true", help="print core identity fp8 and exit")
    parser.add_argument(
        "--print-tls-fingerprint",
        action="store_true",
        help="print the TLS SPKI fingerprint SHA-256(SPKI)[:16] (the `tls=` pin) and exit",
    )
    parser.add_argument(
        "--no-pair-banner",
        action="store_true",
        help="do not mint/print the browser pair code on startup (scripts and tests)",
    )
    parser.add_argument(
        "--print-setup-token",
        action="store_true",
        help="print this startup's setup secret to stdout once, before initialisation only; "
             "do not use when stdout is logged or shared",
    )
    parser.add_argument("--strict", action="store_true", help="refuse to start when core components are missing")

    parser.add_argument("--check-config", action="store_true",
                        help="validate effective configuration and TLS offline, without starting Core")
    parser.add_argument("--production", action="store_true",
                        help="require explicit service configuration, strict assembly and no startup secrets")

    subparsers = parser.add_subparsers(dest="command")
    admin = subparsers.add_parser("admin", add_help=False, help="admin CLI (owned by C5a)")
    # `add_help=False` is needed so the subcommand flags reach REMAINDER untouched,
    # but argparse then rejects a bare `--help` before REMAINDER starts. Accept it
    # here and hand it to C5a's own parser instead of erroring with exit 2.
    admin.add_argument("-h", "--help", action="store_true", dest="admin_help",
                       help="show the admin CLI help")
    admin.add_argument("args", nargs=argparse.REMAINDER)
    admin.set_defaults(func=_admin_main)
    return parser


def _admin_main(args: argparse.Namespace) -> int:
    try:
        from .admin.cli import main as admin_main  # type: ignore
    except ImportError:
        print("vade: admin module is not installed (C5a has not landed yet)", file=sys.stderr)
        return 2
    forwarded = ["--help"] if getattr(args, "admin_help", False) else args.args
    return int(admin_main(forwarded, config_path=args.config) or 0)


def pair_banner_lines(code: str, *, purpose: str = "browser", ttl: int = PAIR_BANNER_TTL) -> tuple[str, str]:
    """Startup banner: line 1 machine-parseable, line 2 for humans.

    Line 1's shape is documented in `docs/PAIRING.md`: split on single spaces
    and read `pair_code=`, `purpose=`, `expires_in=` (always seconds).
    """
    machine = f"pair_code={code} purpose={purpose} expires_in={ttl}s"
    human = (
        "vade: first-run pairing — enter this code in the app/browser (it redeems via POST /ui/session). "
        f"Single-use, expires in {ttl}s; restart the core for a fresh one. "
        "Pass --no-pair-banner to hide this."
    )
    return machine, human


def mint_browser_pair_code(pairing: Any | None, *, ttl: int = PAIR_BANNER_TTL) -> str:
    """Mint one short-lived browser code; raise a C-04 error when pairing is off."""
    if pairing is None:
        raise VadeError("CODE_INVALID", "pairing is not configured; no browser pair code was minted")
    return pairing.create(Purpose.BROWSER, ttl=ttl)


def announce_pair_code(
    pairing: Any | None,
    *,
    enabled: bool = True,
    stream: Any = None,
    error_stream: Any = None,
    ttl: int = PAIR_BANNER_TTL,
) -> str | None:
    """Mint and print the first-run pair banner; return the code (or None).

    `print`, never `log`: `setup_logging` writes JSON lines, and a live pair
    code must not land in a log sink. `enabled=False` (`--no-pair-banner`)
    also skips minting, so a scripted start leaves no live row behind.
    """
    if not enabled:
        return None
    out = sys.stdout if stream is None else stream
    err = sys.stderr if error_stream is None else error_stream
    try:
        code = mint_browser_pair_code(pairing, ttl=ttl)
    except VadeError as exc:
        # Readable failure (pairing disabled), never a traceback: the core is
        # still usable for modules, it just cannot pair a browser this run.
        print(f"vade: {exc.code}: {exc.message}", file=err)
        return None
    except Exception as exc:  # noqa: BLE001 - a banner must not kill a live core
        print(f"vade: pair banner failed ({type(exc).__name__}): {exc}", file=err)
        return None
    machine, human = pair_banner_lines(code, ttl=ttl)
    # Flush: stdout is block-buffered when redirected to a pipe/file, and a
    # banner that only appears at process exit is useless for first-run setup.
    print(machine, file=out, flush=True)
    print(human, file=out, flush=True)
    return code


def _mask_setup_token(token: str) -> str:
    """Lazy import: `vade.admin` pulls Starlette, and `--print-fingerprint`
    must keep working on an install without it."""
    from .admin.setup_token import mask

    return mask(token)


def setup_banner_lines(token: str, *, admin_url: str, token_file: str | Path) -> tuple[str, str]:
    """First-run banner: line 1 machine-parseable, line 2 for humans.

    The token is **masked** on purpose: this line lands in terminal scrollback,
    CI logs and `docker logs`. The full value is in `token_file` (0600) and can
    be printed explicitly with `admin print-setup-token`.
    """
    machine = f"setup_token={_mask_setup_token(token)} setup_path={token_file}"
    human = (
        f"vade: first-run admin setup — open {admin_url}/#/setup in the bundled UI. JSON API: {admin_url}/admin/setup. "
        "A loopback request is already authorised; a remote browser needs the full token "
        "from the file above (`python -m vade admin print-setup-token`). "
        "The token rotates on every restart until setup completes."
    )
    return machine, human


def announce_setup_token(
    token: str | None,
    *,
    admin_url: str,
    token_file: str | Path,
    stream: Any = None,
) -> str | None:
    """Print the masked setup banner; return the mask (or None when initialised).

    `print`, never `log`: even a masked token does not belong in a JSON log
    record that may be shipped off-box.
    """
    if not token:
        return None
    out = sys.stdout if stream is None else stream
    machine, human = setup_banner_lines(token, admin_url=admin_url, token_file=token_file)
    print(machine, file=out, flush=True)
    print(human, file=out, flush=True)
    return _mask_setup_token(token)


def install_shutdown_handlers(loop: Any, servers: list[Any] | tuple[Any, ...]) -> list[int]:
    """Route SIGTERM/SIGINT to **every** listener, not just the last one.

    `uvicorn.Server.serve()` installs its own handler per server, and the second
    install silently replaces the first. The composed CLI disables per-listener
    signal ownership and installs this before either listener can bind.
    """
    def request_exit(*_args: Any) -> None:
        for server in servers:
            server.should_exit = True

    installed: list[int] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, request_exit)
        except (NotImplementedError, RuntimeError, ValueError, OSError):
            # Windows (no add_signal_handler) or a worker thread (tests): fall
            # back to signal.signal, which still works in the main thread.
            try:
                signal.signal(sig, request_exit)
            except (ValueError, OSError):
                continue
        installed.append(sig)
    return installed


def _bound_port(server: Any) -> int | None:
    """Actual port after `startup()` — `:0` is replaced by the OS."""
    for listener in getattr(server, "servers", None) or []:
        for sock in getattr(listener, "sockets", None) or []:
            try:
                return int(sock.getsockname()[1])
            except (OSError, IndexError, TypeError):
                continue
    return None


def _authority(host: str, port: int) -> str:
    """Socket APIs need bare IPv6; URLs, Host and the signed C-17 authority need brackets."""
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _adopt_bound_port(ctx: Any, host: str, port: int) -> None:
    """`admin_host = host:0` must not leave the Host allow-list at `:0`."""
    bound = _authority(host, port)
    if bound == ctx.config.admin_host:
        return
    ctx.config.admin_host = bound
    ctx.config.allowed_hosts = frozenset(set(ctx.config.allowed_hosts) | {bound, f"localhost:{port}"})
    # `bind_url` and the bind-hello signature embed the admin host:port; a
    # `:0` in a QR code points the App at nothing.
    ctx.setup.admin_host = bound


def _cli_overrides(args: argparse.Namespace) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    if args.bind:
        overrides["core.listen"] = args.bind
    if args.admin_bind:
        overrides["core.admin_host"] = args.admin_bind
    if args.san:
        overrides["tls.san"] = list(args.san)
    return overrides


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.production or args.check_config:
        if args.command or args.print_fingerprint or args.print_tls_fingerprint or args.print_setup_token:
            parser.error("service checks cannot be combined with admin or credential output")
        if not args.config:
            parser.error("--production and --check-config require --config")
    if getattr(args, "func", None) is not None:
        return int(args.func(args))

    try:
        config = load_config(toml_path=args.config, require_toml=args.config is not None,
                             cli=_cli_overrides(args))
        if args.production:
            security.production_settings(config)
        if args.check_config:
            _preflight(config, args.admin_allow_cidr)
            print("vade: configuration OK (offline only)")
            return 0
    except (OSError, ValueError):
        print("vade: INVALID_ARGUMENT: cannot read configuration as UTF-8 TOML", file=sys.stderr)
        return 2
    except ConfigError as exc:
        # Type conversion errors can include raw environment values. The
        # setting name is sufficient to diagnose a failed service preflight.
        print(f"vade: {exc.code}: invalid configuration at {exc.key}", file=sys.stderr)
        return 2
    except VadeError as exc:
        print(f"vade: {exc.code}: {exc.message}", file=sys.stderr)
        return 2

    app = App(config)
    if args.print_fingerprint:
        try:
            security.protect_process()
            print(app.print_fingerprint())
        except VadeError as exc:
            print(f"vade: {exc.code}: {exc}", file=sys.stderr)
            return 2
        return 0
    if args.print_tls_fingerprint:
        cert = config.get("tls.cert")
        if not cert:
            print("vade: [tls].cert is not configured; supply a PEM certificate to print its pin", file=sys.stderr)
            return 2
        # The `tls=` pin is SHA-256(SPKI)[:16] (D78), the SAME value `/admin/setup`
        # shows and the App stores. Hashing the certificate DER instead produced
        # a different 16-hex string under the same-looking command, so the pin
        # comparison could never match. `spki_fingerprint_hex` already truncates;
        # it raises UNSUPPORTED (never a DER fallback) without `cryptography`.
        try:
            print(tls_module.spki_fingerprint_hex(cert))
        except VadeError as exc:
            print(f"vade: {exc.code}: {exc}", file=sys.stderr)
            return 2
        return 0

    # Starting a live listener needs an ASGI server (uvicorn). Keep the import
    # local so `--print-fingerprint` and config checks work on a bare install.
    try:
        import uvicorn
    except ImportError:
        print(
            "vade: uvicorn is not installed; config loaded OK but no listener was started",
            file=sys.stderr,
        )
        return 3

    try:
        return int(_serve(app, uvicorn, strict=args.strict or args.production,
                          pair_banner=not (args.no_pair_banner or args.production),
                          print_setup_token=args.print_setup_token, admin_allow_cidr=args.admin_allow_cidr))
    except VadeError as exc:
        # A refused admin bind (non-loopback without TLS, port clash) is an
        # operator mistake, not a crash: one readable line, exit 2.
        print(f"vade: {exc.code}: {exc.message}", file=sys.stderr)
        return 2


def build_module_crypto(app: App) -> Any:
    """IK responder factory for inbound modules.

    A stored fingerprint cannot be turned back into a public key, so the
    factory hands the gateway the whole whitelist pool and lets it try each key
    on msg1 (`CandidateKeySession`). An empty pool raises and `CoreApp` closes
    the socket with 1011 — fail closed, no anonymous session.
    """
    from .crypto_gateway.session import CandidateKeySession
    from .transport.framing import MAX_FRAME_PLAINTEXT

    whitelist = app.whitelist

    def make_crypto(connection_id: str) -> CandidateKeySession:
        if app.identity is None or whitelist is None:
            raise VadeError("INTERNAL", "core identity or whitelist is not loaded")
        return CandidateKeySession(
            app.identity.ffi,
            whitelist.candidate_keys(),
            connection="module_initiated",
            whitelist=whitelist,
            max_payload=MAX_FRAME_PLAINTEXT,
        )

    return make_crypto


def _prepare_admin_token(ctx: Any, data_dir: Path, host: str) -> str | None:
    """AC-40: check the appropriate startup credential, not the login mode."""
    from .admin.server import is_loopback_host
    from .admin.setup_token import compare, ensure_setup_token, read_token

    remote = not is_loopback_host(host)
    if ctx is None:
        if remote:
            raise VadeError("INTERNAL", "cannot verify remote admin credentials: admin plane unavailable")
        return None

    initialized = ctx.setup.initialized()
    try:
        # D59 applies even when devices.json is empty: a leftover token is
        # never a fallback after setup. Before setup the file is what unlock()
        # reads, including when the operator pins its value via the environment.
        token = ensure_setup_token(data_dir, initialized=initialized)
        if remote and not initialized and not compare(read_token(data_dir), token):
            raise VadeError("INTERNAL", "cannot verify setup.token for remote admin setup")
    except (OSError, UnicodeError):
        action = "remove stale" if initialized else "write or verify"
        raise VadeError("INTERNAL", f"refusing to start: cannot {action} setup.token") from None

    if remote and initialized:
        try:
            empty = len(ctx.devices) == 0
        except (OSError, ValueError, TypeError, AttributeError, OverflowError):
            raise VadeError("INTERNAL", "cannot read devices.json for remote admin startup") from None
        if empty:
            raise VadeError(
                "INVALID_ARGUMENT",
                "refusing non-loopback admin startup: devices.json has no registered devices; "
                "use a loopback admin bind or register a rescue device with offline admin trust-key",
            )
    return token


def _preflight(config: Any, admin_allow_cidr: list[str] | None):
    """Same checks for the offline command and the serving process, before state I/O."""
    from .admin import server as admin_server

    peer_networks = admin_server.parse_source_networks(admin_allow_cidr)
    admin_host, admin_port = admin_server.parse_bind(config.get("core.admin_host"))
    data_host, data_port = security.data_bind(config.get("core.listen"))
    tls_cert, tls_key = config.get("tls.cert"), config.get("tls.key")
    # Before any side effect: a remote admin bind without TLS would serve
    # /admin (password, bearer, setup token) over plain HTTP. Refusing here
    # also means no data listener and no data-dir mutation on a bad config.
    admin_server.require_tls(admin_host, tls_cert, tls_key)
    security.require_data_tls(data_host, tls_cert, tls_key)
    if admin_port != 0 and (admin_host, admin_port) == (data_host, data_port):
        raise VadeError(
            "INVALID_ARGUMENT",
            f"the admin plane and the data plane cannot share {data_host}:{data_port}; "
            "set [core].admin_host to a different port",
        )
    admin_server.assert_isolated(admin_host, admin_port)

    # TLS preflight itself loads the private key. Set and verify the
    # process-only dump guard first; neither step may create the data dir.
    security.protect_process()
    if tls_cert and tls_key:
        security.validate_tls_pair(tls_cert, tls_key)

    return peer_networks, admin_host, admin_port, data_host, data_port, tls_cert, tls_key


def _serve(
    app: App,
    uvicorn: Any,
    *,
    strict: bool,
    pair_banner: bool = True,
    print_setup_token: bool = False,
    admin_allow_cidr: list[str] | None = None,
    on_ready: Callable[[dict[str, Any]], None] | None = None,
) -> int:
    """Run both listeners on one loop until a signal (or a test) stops them.

    `on_ready` is a test/integration hook: it fires once both sockets are bound
    and receives the live `uvicorn.Server` objects (so a test can set
    `should_exit`), the actual bound ports, and the **masked** setup token.
    """
    import asyncio

    from .admin.locks import acquire_instance_lock, release_instance_lock

    data_dir = Path(str(app.config.get("core.data_dir", "./data")))

    (peer_networks, admin_host, admin_port, data_host, data_port,
     tls_cert, tls_key) = _preflight(app.config, admin_allow_cidr)

    # design.md:899 / 31 §T4: exactly one core per data directory. Acquired
    # after the cheap config refusals above (which must not create `data/`) and
    # before *any* side effect (`startup()` writes, token rotation, listeners):
    # a second process would rotate `setup.token` under the first one (D59)
    # and keep a private DeviceStore/SessionStore the others cannot see.
    # `main()` turns this into one readable line and exit code 2.
    try:
        instance_lock_fd = acquire_instance_lock(data_dir)
    except OSError:
        raise VadeError(
            "INTERNAL",
            f"another core is already running with data dir {data_dir} "
            f"(held: {data_dir / 'core.lock'})",
        ) from None
    try:
        return _serve_locked(
            app, uvicorn, strict=strict, pair_banner=pair_banner, print_setup_token=print_setup_token,
            on_ready=on_ready, data_dir=data_dir, data_host=data_host, data_port=data_port,
            admin_host=admin_host, admin_port=admin_port, peer_networks=peer_networks,
            tls_cert=tls_cert, tls_key=tls_key,
        )
    except BaseException:
        # The listener loop owns its normal shutdown. Constructor failures
        # before it exists must also release stores before handing over the lock.
        if getattr(app, "started", False) and not getattr(app, "stopping", False):
            with suppress(Exception):
                asyncio.run(app.shutdown())
        raise
    finally:
        # OS process exit is not a cleanup strategy for embedded hosts/tests.
        release_instance_lock(instance_lock_fd)


def _serve_locked(
    app: App, uvicorn: Any, *, strict: bool, pair_banner: bool, print_setup_token: bool,
    on_ready: Callable[[dict[str, Any]], None] | None,
    data_dir: Path, data_host: str, data_port: int, admin_host: str, admin_port: int,
    peer_networks: tuple[Any, ...], tls_cert: str | None, tls_key: str | None,
) -> int:
    """Run startup and serving only within the exclusive directory lease."""
    import asyncio

    from .admin import server as admin_server
    from .admin.app import create_admin_app
    from .admin.setup_token import compare, read_token
    from .app import install_components, make_rpc_handler
    from .transport.server import CoreApp

    asyncio.run(app.startup())
    install_components(app, strict=strict)

    admin_ctx = getattr(app, "admin", None)
    if admin_ctx is not None:
        from .identity.tls import self_signed_invitation_pin

        # Derive once from the same validated certificate passed to make_server.
        admin_ctx.setup.tls_pin = self_signed_invitation_pin(tls_cert) if tls_cert else None
    # Ship the built admin UI with the core: when the release tree contains
    # `admin-ui/dist`, mount it so `/admin` is a browser experience rather than
    # the JSON discovery response. Tests and source checkouts that did not run
    # `npm run build` keep the old JSON behaviour.
    _admin_dist = Path(__file__).resolve().parents[2] / "admin-ui" / "dist"
    admin_app = (
        create_admin_app(admin_ctx, static_dist=_admin_dist if _admin_dist.is_dir() else None)
        if admin_ctx is not None
        else None
    )
    setup_token_value = _prepare_admin_token(admin_ctx, data_dir, admin_host)
    if admin_ctx is None:
        print(
            "vade: admin plane was not assembled; /admin will not listen",
            file=sys.stderr,
            flush=True,
        )

    accepting = False

    def ready_for_traffic() -> bool:
        return (accepting and app.started and not app.stopping
                and all(server.started and not server.should_exit for server in servers))

    core_app = CoreApp(
        ready_for_traffic=ready_for_traffic,
        config=app.config,
        identity=app.identity,
        registry=app.registry,
        pairing=app.pairing,
        # RFC-0004 §6.4: the same trust table the Noise handshake checks, used
        # to name a native peer after the handshake proved its key.
        whitelist=app.whitelist,
        make_crypto=build_module_crypto(app),
        on_rpc=make_rpc_handler(app),
        policy_mode="allow_all" if app.config.get("dev.allow_all") else "default",
        # RFC-0004: `/ui/blob*` lives on this listener, mounted by `vade.blob`.
        blob=getattr(app, "blob", None),
        # Same audit chain the admin plane writes to: `DELETE /ui/session`
        # records `ui.unpaired` (ok/denied). `install_components` has already
        # run, so this is the live `AuditAdapter`, not None.
        audit=getattr(app, "audit", None),
        # Browser sessions outlive a core restart: the table is reloaded from
        # `<data_dir>/ui_sessions.json` (digests only, 0600) so a browser that
        # paired yesterday is not asked to pair again after an upgrade. Same
        # directory as the identity and the pairing codes, so one backup covers
        # all three, and deleting it is the "log everyone out" switch.
        data_dir=data_dir,
    )

    tls_opts = {"ssl_certfile": tls_cert, "ssl_keyfile": tls_key} if tls_cert else {}
    class ManagedListener(uvicorn.Server):
        async def shutdown(self, sockets=None):
            # Uvicorn closes its websockets at the beginning of shutdown.
            # Send the last turn and closing beat first, on this same loop.
            try:
                if self is data_server:
                    await app.quiesce()
            finally:
                await super().shutdown(sockets=sockets)

        def capture_signals(self):
            # The CLI owns process signals across both listeners, including
            # the interval between the first bound socket and the ready banner.
            return nullcontext()

    data_server = ManagedListener(
        uvicorn.Config(
            core_app,
            host=data_host,
            port=data_port,
            log_level="warning",
            # uvicorn's ProxyHeadersMiddleware trusts X-Forwarded-For from
            # 127.0.0.1 by default and rewrites scope["client"]. That silently
            # defeats the pair-code rate limit (any client can rotate the header).
            # Behind a real reverse proxy, enable it deliberately AND construct
            # CoreApp(trust_forwarded_for=True).
            proxy_headers=False,
            **tls_opts,
        )
    )

    servers: list[Any] = [data_server]
    admin_server_obj = None
    if admin_app is not None:
        admin_server_obj = admin_server.make_server(
            admin_server.restrict_sources(admin_app, peer_networks),
            host=admin_host, port=admin_port, cert=tls_cert, key=tls_key,
            server_factory=ManagedListener,
        )
        servers.append(admin_server_obj)

    ready: dict[str, Any] = {}
    ws_scheme, http_scheme = ("wss", "https") if tls_cert else ("ws", "http")

    async def serve_until_stopped() -> None:
        nonlocal accepting
        # `uvicorn.run` blocks with no "ready" hook, so drive `Server` by hand
        # and announce only once every socket is bound: a failed bind must
        # never advertise a live pair code / setup token pointing at nothing.
        loop = asyncio.get_running_loop()
        bus = getattr(app, "event_bus", None)
        if bus is not None:
            bus.bind_data_loop()
        installed = install_shutdown_handlers(loop, servers)
        tasks = [loop.create_task(server.serve()) for server in servers]
        try:
            while not all(server.started for server in servers) and not any(t.done() for t in tasks):
                await asyncio.sleep(0.02)
            if all(server.started for server in servers) and not any(server.should_exit for server in servers):
                data_actual = _bound_port(data_server) or data_port
                admin_actual = _bound_port(admin_server_obj) if admin_server_obj is not None else None
                if admin_ctx is not None and admin_actual:
                    _adopt_bound_port(admin_ctx, admin_host, admin_actual)
                if admin_ctx is not None:
                    from .admin.local_modules import LocalModules
                    LocalModules.start(admin_ctx, data_host, data_actual, tls_cert)
                data_url = f"{ws_scheme}://{_authority(data_host, data_actual)}"
                if admin_server_obj is not None:
                    admin_url = f"{http_scheme}://{_authority(admin_host, admin_actual or admin_port)}"
                    print(
                        f"vade: listeners up — data {data_url} admin {admin_url}",
                        flush=True,
                    )
                else:
                    admin_url = None
                    print(f"vade: listener up — data {data_url}", flush=True)
                announce_pair_code(app.pairing, enabled=pair_banner)
                if admin_url is not None:
                    announce_setup_token(
                        setup_token_value, admin_url=admin_url,
                        token_file=data_dir / "setup.token",
                    )
                    # AC-39: both listeners are up and this process holds core.lock.
                    # Never expose a stale token if setup finished during startup. Keep the
                    # normal banner, JSON logs and the readiness callback masked even here.
                    if (print_setup_token and setup_token_value and admin_ctx is not None
                            and not admin_ctx.setup.initialized()
                            and compare(setup_token_value, read_token(data_dir))):
                        print(setup_token_value, flush=True)
                ready.update({
                    "data": data_server, "admin": admin_server_obj,
                    "data_host": data_host, "data_port": data_actual,
                    "admin_host": admin_host, "admin_port": admin_actual or admin_port,
                    "admin_url": admin_url, "servers": servers,
                    "setup_token": _mask_setup_token(setup_token_value) if setup_token_value else None,
                })
                accepting = True
                if on_ready is not None:
                    on_ready(ready)
            # A listener can return normally (including lifespan failure).
            # Avoid leaving the sibling serving indefinitely on its own.
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            accepting = False
            unexpected = not all(server.should_exit for server in servers)
            for server in servers:
                server.should_exit = True
            await asyncio.gather(*tasks)
            if unexpected:
                raise VadeError("UNAVAILABLE", "a Core listener stopped unexpectedly")
        except BaseException:
            # One plane failed to bind: stop the other instead of leaving a
            # half-alive core that looks healthy from one port.
            for server in servers:
                server.should_exit = True
            pending = [task for task in tasks if not task.done()]
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            raise
        finally:
            accepting = False
            for sig in installed:
                try:
                    loop.remove_signal_handler(sig)
                except (NotImplementedError, RuntimeError, ValueError, OSError):
                    pass

            # Session workers, SQLite maintenance, and event queues belong
            # to this loop. asyncio.run() would cancel them on return.
            with suppress(Exception):
                await app.shutdown()

    asyncio.run(serve_until_stopped())
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
