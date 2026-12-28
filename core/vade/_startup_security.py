"""Local preflight at the Core process boundary, before key or socket creation."""

from __future__ import annotations

import datetime as dt
import ipaddress
import ssl
import sys
from pathlib import Path

from .errors import VadeError


def data_bind(value: object) -> tuple[str, int]:
    """Parse once; the host we check is the host we pass to the ASGI server."""
    host, sep, port = str(value or "").strip().rpartition(":")
    if (not sep or not host or not port.isascii() or not port.isdecimal()
            or len(port) > 5 or int(port) > 65535):
        raise VadeError("INVALID_ARGUMENT", "core.listen must be host:port (0–65535)")
    if host.lower() == "localhost":
        # Do not trust name resolution to keep this exception on loopback.
        host = "127.0.0.1"
    elif ":" in host or "[" in host or "]" in host:
        if host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise VadeError("INVALID_ARGUMENT", "invalid core.listen host") from None
    return host, int(port)


def require_data_tls(host: str, cert: str | None, key: str | None) -> None:
    """Only an explicit loopback bind may omit both PEM paths."""
    if cert is None and key is None:
        try:
            if ipaddress.ip_address(host).is_loopback:
                return
        except ValueError:
            pass  # arbitrary DNS names are never a local-transport exemption
        raise VadeError(
            "INVALID_ARGUMENT",
            "refusing to start the data plane on a non-loopback host without TLS; "
            "set [tls].cert and [tls].key or bind core.listen to 127.0.0.1",
        )
    if not all(isinstance(p, str) and p.strip() for p in (cert, key)):
        raise VadeError(
            "INVALID_ARGUMENT",
            "TLS requires both [tls].cert and [tls].key; only loopback may omit both",
        )


def _no_prompt() -> bytes:
    # OpenSSL's default password callback may read the daemon's stdin.
    raise ValueError("interactive private keys are unsupported")


def validate_tls_pair(cert: str, key: str) -> None:
    """Reject unusable inputs without echoing PEMs, file paths or OpenSSL errors.

    Server-side preflight cannot certify a client's trust roots or DNS name:
    wildcard binds and a pinned self-signed certificate are both legitimate.
    """
    try:
        from cryptography import x509
        from cryptography.x509.oid import ExtendedKeyUsageOID
    except ImportError:
        raise VadeError("UNSUPPORTED", "TLS validation requires cryptography") from None

    try:
        if not Path(cert).is_file() or not Path(key).is_file():
            raise ValueError("non-file TLS input")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile=cert, keyfile=key, password=_no_prompt)
        leaf = x509.load_pem_x509_certificate(Path(cert).read_bytes())
        now = dt.datetime.now(dt.timezone.utc)
        if not leaf.not_valid_before_utc <= now <= leaf.not_valid_after_utc:
            raise ValueError("certificate outside its validity period")
        try:
            usage = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        except x509.ExtensionNotFound:
            pass
        else:
            if not any(oid in usage for oid in (
                ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.ANY_EXTENDED_KEY_USAGE,
            )):
                raise ValueError("certificate not valid for a TLS server")
    except Exception:
        raise VadeError(
            "INVALID_ARGUMENT",
            "invalid TLS configuration: supply a readable, current server certificate "
            "chain and matching unencrypted private key in PEM format",
        ) from None


def _linux_no_dumps() -> None:
    """Linux prctl(2), per process; never change sysctl or the host collector."""
    import ctypes

    prctl = ctypes.CDLL(None, use_errno=True).prctl
    prctl.argtypes = [ctypes.c_int, *([ctypes.c_ulong] * 4)]
    prctl.restype = ctypes.c_int
    pr_get_dumpable, pr_set_dumpable = 3, 4
    if prctl(pr_set_dumpable, 0, 0, 0, 0) != 0 or prctl(pr_get_dumpable, 0, 0, 0, 0) != 0:
        raise OSError("cannot verify process dump protection")


def _macos_no_core_files() -> None:
    """No prctl on macOS; suppress traditional core files for this process."""
    import resource

    _, hard = resource.getrlimit(resource.RLIMIT_CORE)
    resource.setrlimit(resource.RLIMIT_CORE, (0, hard))
    if resource.getrlimit(resource.RLIMIT_CORE)[0] != 0:
        raise OSError("cannot verify process core-file limit")


def protect_process() -> None:
    """Fail closed if a supported platform cannot apply its process guard."""
    try:
        if sys.platform == "linux":
            _linux_no_dumps()
            return
        if sys.platform == "darwin":
            _macos_no_core_files()
            print("vade: PR_SET_DUMPABLE unsupported on macOS; process RLIMIT_CORE=0 "
                  "does not cover OS crash reports", file=sys.stderr, flush=True)
            return
    except (AttributeError, ImportError, OSError, ValueError):
        raise VadeError(
            "UNSUPPORTED",
            "cannot verify process core-dump protection; refusing to load private keys",
        ) from None
    raise VadeError("UNSUPPORTED", "Core dump protection requires Linux or macOS")


def production_settings(config) -> None:
    """Validate the effective service settings. Never contact the upstream."""
    import os
    import re
    from urllib.parse import urlsplit

    def reject(message: str) -> None:
        raise VadeError("INVALID_ARGUMENT", message)

    if config.get("dev.allow_all"):
        reject("production requires dev.allow_all=false")
    if not Path(config.get("core.data_dir")).is_absolute():
        reject("production requires an absolute core.data_dir")
    provider = config.get("llm.provider")
    if provider == "module" and not config.get("llm.fallback_to_builtin", True):
        return  # modules may register after Core starts
    if provider not in ("module", "openai", "openai_compatible", "builtin"):
        reject("production requires a supported model provider")
    if not config.get("llm.model", "").strip():
        reject("configure llm.model or disable the module's builtin fallback")
    value = config.get("llm.base_url", "")
    try:
        url = urlsplit(value)
        valid = (url.scheme == "https" and url.hostname and url.port != 0
                 and url.username is None and not url.query and not url.fragment
                 and "\\" not in value and not any(c.isspace() or ord(c) < 32 for c in value))
    except ValueError:
        valid = False
    if not valid:
        reject("production requires an HTTPS llm.base_url without credentials, query or fragment")
    key = config.get("llm.api_key_env", "")
    # An empty name explicitly selects a credential-free private endpoint.
    if key and (not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key)
                or os.environ.get(key, "").strip() in ("", "[REDACTED]")):
        reject("the variable named by llm.api_key_env is missing or invalid")
