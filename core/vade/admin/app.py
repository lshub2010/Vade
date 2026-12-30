"""`/admin` + `/admin/setup` + `/admin/api/*` routes, auth gates, whitelist views.

One ASGI app, one listener (see `server.py`). Everything here assumes it is *not*
reachable from the data plane: `GET :8443/admin` must be 404 (C2 owns that).

Session model (31-C5a §T4 ⑤):

===========  ==========================================  ===================
mode         credential                                  permission
===========  ==========================================  ===================
``device``   ``Authorization: Bearer``                   full
``browser``  ``__Host-ac_admin`` cookie                  read-only (403 on
                                                         non-GET business ops)
===========  ==========================================  ===================

`browser` is not a lesser implementation, it is the honest answer: a browser has
no raw signing API, so it cannot supply the second factor, so it cannot write.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Mapping

from starlette.applications import Starlette
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .. import __version__
from ..config import (
    Config, ENV_NESTING, ENV_PREFIX, SCHEMA_PATH, looks_like_secret_value, valid_compaction_ratios,
)
from ..errors import VadeError, http_status
from ..identity.pairing import Purpose, TTL_DEFAULT, valid_instance_id, valid_module_id
from ..logging import get_logger
from ..registry.limit_delivery import MODULE_LIMITS, dispatch_limit
from . import bind as bind_service, setup_token
from .auth import (
    ChallengeStore, PasswordPolicyError, Session, SessionStore, hash_password, is_loopback,
    normalize_pubkey, origin_allowed, run_argon2, validate_password,
    verify_password_async,
)
from .devices import DeviceStore
from .identity import CoreIdentity, load_or_create
from .governance import precondition as node_precondition, preview as node_preview
from .memory import build_routes as memory_routes
from .setup import SetupService, setup_commit_lock
from .skills import build_routes as skill_routes
from .stream import EventStream
from .views import ModulePeers, public_layout, to_public_view

__all__ = [
    "AdminConfig", "AdminContext", "create_admin_app", "login_message", "refresh_message",
    "COOKIE_NAME", "CSRF_HEADER",
]

COOKIE_NAME = "__Host-ac_admin"
SETUP_COOKIE = "__Host-ac_setup"
CSRF_HEADER = "x-csrf-token"

log = get_logger("vade.admin")
#: 31-C5a §T4 ⑤ exemption list, exactly: the only paths a browser cookie may
#: reach with a write method. `logout-all` and `password` are deliberately NOT
#: here — both are destructive and device-only. Adding a path to this set is
#: the one way to widen browser writes, and a test pins the set.
READONLY_EXEMPT = frozenset({
    "/admin/api/login", "/admin/api/login/challenge", "/admin/api/logout",
    "/admin/api/token/refresh", "/admin/api/health",
})
#: First-run setup and binding happen before any session exists; `guard()` is
#: never called there. Declared next to the exemption list so every path that
#: escapes the read-only rule lives in one place.
PREAUTH_PREFIXES = ("/admin/setup", "/admin/bind")

#: Every `/admin` request body is capped at 1 MiB. The largest legitimate body is
#: a bind envelope (a 65-byte key, a signature and a password: a few hundred
#: bytes); everything else is a handful of config keys. The cap exists because
#: the pre-auth routes (`/admin/setup`, `/admin/setup/unlock`, `/admin/bind`) are
#: reachable without a session, so an unbounded JSON parse there is free memory
#: for anyone who can reach the port. Enforced twice: `Content-Length` is refused
#: before a byte is read (`GuardedApp`), and `_json` stops a chunked/lying body
#: while streaming it.
MAX_BODY_BYTES = 1024 * 1024

#: POSIX has no `O_BINARY`; OR-ing 0 is a no-op there, and on Windows it stops
#: the CRT from translating `\n` in the atomic-write path (same precedent as
#: `devices.py` / `setup_token.py`).
_O_BINARY = getattr(os, "O_BINARY", 0)

#: Unauthenticated `admin.rejected` rows one peer IP may persist per window.
#: `guard()`/`preauth_gate()` audit *before* authentication, so without a budget
#: anyone who can reach the port writes an unbounded number of rows — and, once
#: the audit queue filled, a synchronous sqlite commit per request on the event
#: loop (review P1-A). 5/minute keeps a real operator's mistakes visible while
#: making a flood cost a counter increment instead of a disk write.
REJECTED_AUDIT_LIMIT = 5
REJECTED_AUDIT_WINDOW_S = 60.0


def readonly_exempt(path: str) -> bool:
    """True iff a browser session may issue a non-GET request to `path`."""
    return path in READONLY_EXEMPT or path.startswith(PREAUTH_PREFIXES)

# The C-18 loader also accepts older installations outside the editor's
# narrower §7.9 limits. C-16 ConfigItem.min/max stay integer schema bounds.
MEMORY_INJECT = "memory.session_inject_char_limit"
MEMORY_INJECT_RANGE = (600, 20_000)
COMPACTION_EDITOR = {
    "compaction.threshold": (0.3, 0.9),
    "compaction.target_ratio": (0.1, 0.4),
    "compaction.protect_last_n": (5, 50),
}


CATALOG_LIMIT = "skills.l0_token_budget"
LIMIT_EDITOR = {name: (lo, hi) for name, (_, lo, hi) in MODULE_LIMITS.items()}
LIMIT_EDITOR[CATALOG_LIMIT] = (1_000, 8_000)
EVOLVE_CONTROLS = frozenset({"evolve.enabled", "evolve.nudge_interval"})


# FR-9.68: expose these C-18 leaves for inspection only. In particular, adding a
# row to GET must not silently grant devices a new override-writing capability.
# global_capacity / ttl_days retain their existing API for older device clients.
RESTART_INSPECTION = (
    "memory.embedding_model", "memory.embedding_dim", "compaction.tail_mode",
    "skills.body_max_chars", "skills.active_limit",
)
RESTART_LEGACY_WRITES = ("memory.global_capacity", "memory.ttl_days")
RESTART_DISPLAY = (*RESTART_LEGACY_WRITES, *RESTART_INSPECTION)


def _restart_value(key: str, value: Any, leaf: Mapping[str, Any]) -> Any:
    """Only project known scalar shapes. Unknown/missing is not the default."""
    if key == "memory.embedding_model":
        # C-18 allows arbitrary strings here, not just public model IDs. Never
        # send a model path, user text or a URL from this field to either UI.
        if not isinstance(value, str):
            return None
        return "[redacted]" if value else ""
    if key == "compaction.tail_mode":
        return value if value in ("lean", "full") else None
    return value if type(value) is int and value >= leaf["minimum"] else None


#: §7.9 whitelist: the ONLY config keys the admin plane lists or writes.
#:
#: The editor narrows a few ranges relative to historical file loading.
#: Every name here must be a real leaf of `schema/config.schema.json`. That is
#: not cosmetic — `load_config()` rejects an unknown key in `overrides.json`
#: with UNKNOWN_CONFIG_KEY, so a whitelist entry that is not a config key turns
#: one admin write into a core that refuses to start. The previous table had
#: four such names (`memory.global_limit`, `memory.staging_ttl_days`,
#: `evolve.review_interval`, `e2e.enabled`).
#:
#: Only `danger` lives here: a C5a UX rule with no schema equivalent. Everything
#: the API reports about an item — default, type, bounds, enum, and the schema's
#: own `x-vade.apply` — is read from the schema at request time. The copy that
#: used to sit here had already drifted (`evolve.enabled` default `True` while
#: the schema says `False`), and nothing could catch it.
CONFIG_ITEMS: dict[str, dict[str, Any]] = {
    **{key: {} for key in LIMIT_EDITOR},
    "evolve.enabled": {"danger": "off"},
    "evolve.daily_token_budget": {"danger": "zero"},
    "evolve.nudge_interval": {"danger": "low"},
    MEMORY_INJECT: {},
    **{key: {} for key in RESTART_DISPLAY},
    "policy.approval_timeout_s": {},
    "audit.retention_days": {},
    "core.log_level": {},
    "llm.default_model": {},
    **{key: {} for key in COMPACTION_EDITOR},
}


@lru_cache(maxsize=1)
def config_schema() -> Mapping[str, Any]:
    """`schema/config.schema.json`, parsed once per process.

    Same file `load_config()` reads, so the config page cannot disagree with the
    loader about a key's name, default or bounds.
    """
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def schema_leaf(dotted: str) -> Mapping[str, Any]:
    """The schema node for `a.b.c`, or `{}` when the key does not exist.

    A missing node is how a stale whitelist entry is *detected*: the item test
    asserts every `CONFIG_ITEMS` key resolves to a leaf carrying a `default`.
    """
    node: Any = config_schema()
    for part in dotted.split("."):
        props = node.get("properties") if isinstance(node, Mapping) else None
        if not isinstance(props, Mapping) or part not in props:
            return {}
        node = props[part]
    return node if isinstance(node, Mapping) else {}


def env_name(dotted: str) -> str:
    """`core.log_level` → `VADE_CORE__LOG_LEVEL` (C-18 nesting)."""
    return ENV_PREFIX + dotted.upper().replace(".", ENV_NESTING)


def item_mode(key: str) -> str:
    """`hot` only when the schema says hot AND an applier is registered.

    The schema's `x-vade.apply` is the contract for *who can change it*, but a
    label alone applies nothing. Reporting `hot` for a key no component re-reads
    is the fake-hot bug: the page said 已生效 while the running core kept the old
    value. Keys without an applier report `restart`, and PUT answers
    `{applied: false, needs_restart: true}`.
    """
    if schema_leaf(key).get("x-vade", {}).get("apply") != "hot":
        return "restart"
    return "hot" if key in HOT_APPLIERS else "restart"


def dotted_get(node: Mapping[str, Any], dotted: str, default: Any = None) -> Any:
    current: Any = node
    for part in dotted.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return default
        current = current[part]
    return current


def has_dotted(node: Mapping[str, Any], dotted: str) -> bool:
    sentinel = object()
    return dotted_get(node, dotted, sentinel) is not sentinel


def set_dotted(node: dict[str, Any], dotted: str, value: Any) -> None:
    """Write `a.b.c` *as nested tables* — never as a flat dotted key.

    `load_config()` walks `properties` per level; a flat `{"evolve.enabled": …}`
    is an unknown section named `evolve.enabled` and aborts startup.
    """
    parts = dotted.split(".")
    cursor: dict[str, Any] = node
    for part in parts[:-1]:
        child = cursor.get(part)
        if not isinstance(child, dict):
            child = {}
            cursor[part] = child
        cursor = child
    cursor[parts[-1]] = value


# --------------------------------------------------------------------- payloads
def login_message(challenge_b64: str, admin_origin: str) -> bytes:
    """`"vade-admin-v2\\n" || challenge || "\\n" || admin_origin`.

    The prefix is domain separation; the origin stops a challenge minted for one
    host from being replayed against another.
    """
    return f"vade-admin-v2\n{challenge_b64}\n{admin_origin}".encode("utf-8")


def refresh_message(jti: str, device_id: str) -> bytes:
    return f"vade-admin-v2\nrefresh\n{jti}\n{device_id}".encode("utf-8")


@dataclass(slots=True)
class AdminConfig:
    data_dir: Path
    admin_host: str = "127.0.0.1:8444"
    allowed_hosts: frozenset[str] = frozenset({"127.0.0.1:8444", "localhost:8444"})
    access_ttl_s: int = 900
    refresh_ttl_s: int = 30 * 86_400
    challenge_ttl_s: int = 60
    unlock_ttl_s: int = 600
    version: str = __version__
    e2e_enabled: bool = False
    allow_remote_readonly: bool = True
    remote_writes_require_device: bool = True

    @classmethod
    def from_app(cls, app: Any) -> "AdminConfig":
        data_dir = Path(str(app.config.get("core.data_dir", "./data")))
        # `core.admin_host` is the only config leaf for this (there is no
        # `[admin]` section in config.schema.json). Reading `admin.admin_host`
        # always fell back to the default, so `--admin-bind` and a remote
        # `core.admin_host` never reached the Host allow-list and every remote
        # request was 403 ORIGIN_MISMATCH (review P1-4).
        admin_host = str(app.config.get("core.admin_host", "127.0.0.1:8444"))
        hosts = app.config.get("admin.allowed_hosts", None) or [admin_host, "127.0.0.1:8444", "localhost:8444"]
        return cls(
            data_dir=data_dir, admin_host=admin_host, allowed_hosts=frozenset(hosts),
            access_ttl_s=int(app.config.get("admin.access_ttl_s", 900)),
            refresh_ttl_s=int(app.config.get("admin.refresh_ttl_s", 30 * 86_400)),
            version=__version__,  # mirror the packaged data listener, not a schema placeholder
            e2e_enabled=bool(app.config.get("e2e.enabled", False)),
            # 远端策略。两个键此前**从未被读过**：`allow_remote_readonly` 恒为
            # dataclass 默认值 True，`remote_writes_require_device` 更是全仓零
            # 读取点。产品决策「允许手机连管理面」落地后，这两条就是远端边界
            # 本身，配置写了不生效比没这个配置更危险 —— 它让人以为防线在那儿。
            allow_remote_readonly=bool(app.config.get("admin.allow_remote_readonly", True)),
            remote_writes_require_device=bool(
                app.config.get("admin.remote_writes_require_device", True)
            ),
        )


@dataclass
class AdminContext:
    config: AdminConfig
    identity: CoreIdentity
    setup: SetupService
    devices: DeviceStore
    sessions: SessionStore
    challenges: ChallengeStore
    registry: Any = None
    registry_api: Any = None
    audit: Any = None
    approvals: Any = None
    pairing: Any = None
    #: C3b's `SkillLoader` (`app.skill_loader`). Resolved again in `bind_ports`
    #: because `admin` installs BEFORE `skill` (alphabetical), so it does not
    #: exist yet when this context is built.
    skills: Any = None
    #: C3's `MemoryPort` adapter (`app.memory_port`, installed by `vade.memory`).
    #: Resolved again in `bind_ports` for the same alphabetical reason
    #: (`admin` < `memory`). `None` means the component is absent, which the
    #: memory routes answer with UNSUPPORTED/501, never a fake empty list.
    memory: Any = None
    #: The trust table (`vade.identity.whitelist.Whitelist`). Revoking a node
    #: must unbind it HERE as well as in the registry, because the registry's
    #: `_revoked` set is process memory: whitelist.json is what survives a
    #: restart (otherwise the same key handshakes again).
    whitelist: Any = None
    stream: EventStream = field(default_factory=EventStream)
    sessions_provider: Callable[[], int] | None = None
    #: The loaded `vade.config.Config` (`app.config`). GET reads values from here
    #: so the page shows what the process actually holds, not the schema default
    #: it used to echo for every key (`source: "default"` forever, even when
    #: core.toml or overrides said otherwise).
    app_config: Any = None
    version: str = __version__
    e2e_enabled: bool = False
    allow_remote_readonly: bool = True
    #: The assembled `App`, kept only so `bind_ports()` can resolve components
    #: installed AFTER this one (alphabetical order: admin < audit < policy).
    _app: Any = None
    #: unlock cookies are process-local (10 min); they die with a restart, which
    #: is the right failure mode for a QR gate.
    _unlocks: dict[str, float] = field(default_factory=dict)
    _bind_sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    _config_overrides: dict[str, Any] = field(default_factory=dict)
    # In hand-built contexts without a loaded Config, preserve the two
    # legacy scalar rows' pre-write projection instead of echoing staged data.
    _restart_fallback: dict[str, tuple[Any, str]] = field(default_factory=dict)
    # An ABA-safe version for the whole dependency group, not a credential.
    _compaction_revision: str = field(default_factory=lambda: secrets.token_hex(16))
    _injection_revision: str = field(default_factory=lambda: secrets.token_hex(16))
    _limit_revisions: dict[str, str] = field(default_factory=dict)
    _node_tag_key: bytes = field(default_factory=lambda: secrets.token_bytes(32), repr=False)
    _layout: dict[str, Any] = field(default_factory=lambda: {"rev": 0, "nodes": []})
    #: Per-IP window for unauthenticated `admin.rejected` rows (see
    #: `write_rejected`). Process-local: the budget is about load shedding, not
    #: about a durable per-attacker ledger.
    _rejected_window: dict[str, list[float]] = field(default_factory=dict)
    #: IPs already warned about in the current window. Without it the WARN
    #: fired for *every* suppressed row — a minute-long flood produced one log
    #: line per request, i.e. the log became the disk-filling vector instead.
    _rejected_warned: set[str] = field(default_factory=set)
    _rejected_lock: Any = field(default_factory=lambda: __import__("threading").Lock())
    #: Rows dropped because the per-IP budget was spent / the audit writer's
    #: queues were full. Published on `/admin/api/health` so the loss is a
    #: number an operator can see (review P1-A).
    rejected_suppressed: int = 0
    #: Rows that did make it into the audit store through `write_rejected`.
    rejected_persisted: int = 0
    #: The registry listener that turns health flips into `node.upsert`; kept so
    #: the attachment is idempotent when `create_admin_app` runs twice in tests.
    _registry_listener: Any = None
    local_modules: Any = None
    _module_peers: ModulePeers = field(default_factory=ModulePeers, repr=False)
    _limits: dict[str, list[float]] = field(default_factory=dict)
    _global_failures: list[float] = field(default_factory=list)
    _locked_until: float = 0.0
    _rate_lock: Any = field(default_factory=lambda: __import__("threading").RLock())
    #: Count of audit writes that raised. Monotonic, per process: the counter is
    #: the only trace an operator gets when `audit.db` is unwritable and the
    #: API keeps answering 200 (review P0-4).
    audit_failures: int = 0
    #: `config_usage` is polled by the UI but only changes when an `llm.call`
    #: lands, so one aggregate query per minute per day is plenty. Shape:
    #: `(day, monotonic_ts, tokens)`.
    _usage_cache: tuple[str, float, int] | None = None
    usage_cache_s: float = 60.0

    # ------------------------------------------------------------- construction
    @classmethod
    def from_app(cls, app: Any) -> "AdminContext":
        config = AdminConfig.from_app(app)
        identity = load_or_create(config.data_dir)
        return cls(
            config=config,
            identity=identity,
            setup=SetupService(config.data_dir, config.admin_host, identity.fp8),
            devices=DeviceStore(config.data_dir / "admin" / "devices.json"),
            sessions=SessionStore(
                access_ttl_s=config.access_ttl_s, refresh_ttl_s=config.refresh_ttl_s,
                # 31-C5a §T4 ⑥ / design §7.12.6: a 30-day refresh survives a
                # core restart. Only sha256(refresh) + jti + device_id +
                # password_version + expires_at are written (0600).
                persist_path=config.data_dir / "admin" / "sessions.json",
            ),
            challenges=ChallengeStore(ttl_s=config.challenge_ttl_s),
            registry=getattr(app, "registry", None),
            registry_api=getattr(app, "registry_api", None),
            audit=getattr(app, "audit_writer", None),
            approvals=getattr(app, "approvals", None),
            pairing=getattr(app, "pairing", None),
            whitelist=getattr(app, "whitelist", None),
            skills=getattr(app, "skill_loader", None),
            memory=getattr(app, "memory_port", None),
            app_config=getattr(app, "config", None),
            version=config.version,
            e2e_enabled=config.e2e_enabled,
            allow_remote_readonly=config.allow_remote_readonly,
            _app=app,
        )

    def bind_ports(self, app: Any | None = None) -> None:
        """Resolve ports owned by components that install after `admin`.

        `install_components()` is alphabetical, so `audit_writer` and
        `approvals` do not exist when this context is built. Without a second
        pass `ctx.audit`/`ctx.approvals` stayed `None` forever: the audit page
        was always empty and `approval/decide` always answered 501 (review D2).
        Idempotent, and it never overwrites a port a test injected directly.
        """
        source = app if app is not None else self._app
        if source is None:
            return
        if self.registry is None:
            self.registry = getattr(source, "registry", None)
        if self.registry_api is None:
            self.registry_api = getattr(source, "registry_api", None)
        if self.audit is None:
            self.audit = getattr(source, "audit_writer", None)
        if self.approvals is None:
            self.approvals = getattr(source, "approvals", None)
        if self.pairing is None:
            self.pairing = getattr(source, "pairing", None)
        if self.skills is None:
            self.skills = getattr(source, "skill_loader", None)
        if self.memory is None:
            self.memory = getattr(source, "memory_port", None)

    def __post_init__(self) -> None:
        self.sessions.set_device_checker(self.devices.is_active)
        # The session version must follow `admin.json`, not process memory: a
        # restart (or an offline `admin reset-password`) has to invalidate the
        # persisted refresh rows (review P2-20).
        self.sessions.set_password_version_source(self.setup.password_version)
        self._load_overrides()
        self._load_layout()
        self.bind_ports()

    # --------------------------------------------------------------- overrides
    @property
    def overrides_path(self) -> Path:
        return Path(self.config.data_dir) / "config.overrides.json"

    def _load_overrides(self) -> None:
        """Read `config.overrides.json`, repairing the flat-key shape.

        The old PUT handler dumped `{"evolve.enabled": false}`. `load_config()`
        only understands nested tables, so the next start answered
        UNKNOWN_CONFIG_KEY with `evolve.enabled` as the *section* name — one
        admin write and the core never came up again. Expanding a flat key here
        (and rewriting the file) rescues a data dir that already holds that
        shape; a nested table and a flat key for the same leaf: last one wins.
        """
        try:
            data = json.loads(self.overrides_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            self._config_overrides = {}
            return
        if not isinstance(data, dict):
            self._config_overrides = {}
            return
        flat = [key for key in data if "." in key]
        if not flat:
            self._config_overrides = data
            return
        nested: dict[str, Any] = {}
        for key, value in data.items():
            if "." in key:
                set_dotted(nested, key, value)
            elif isinstance(value, dict) and isinstance(nested.get(key), dict):
                nested[key] = {**nested[key], **value}
            else:
                nested[key] = value
        self._config_overrides = nested
        log.warning(
            "config.overrides.json held flat keys %s; rewrote them as nested tables",
            flat, extra={"code": None, "msg": "overrides_flat_keys_repaired"},
        )
        try:
            self._save_overrides()
        except OSError:  # noqa: BLE001 - a read-only data dir must not block startup
            log.error("could not rewrite the repaired overrides file",
                      extra={"code": None, "msg": "overrides_repair_failed"})

    def _save_overrides(self) -> None:
        path = self.overrides_path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._config_overrides, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    # ------------------------------------------------------------------- layout
    @property
    def layout_path(self) -> Path | None:
        """`<data_dir>/admin/layout.json`, or None for a context with no data dir.

        Same directory and same atomic-replace discipline as `devices.json` /
        `sessions.json`. A context without a data dir keeps the layout in
        memory only — which is what every hand-built test context used to do.
        """
        data_dir = getattr(self.config, "data_dir", None)
        if data_dir is None:
            return None
        return Path(data_dir) / "admin" / "layout.json"

    def _load_layout(self) -> None:
        """Read `admin/layout.json`; absent or broken means an empty layout.

        The layout (node x/y plus the L1 `label` alias) lived only in process
        memory: every restart dropped it and reset `rev` to 0 while the UI still
        showed 「布局已保存 · rev N」 (review P1-C). Bad JSON must not stop the
        core — an empty canvas is annoying, an admin plane that will not boot is
        not — but it is logged rather than silently discarded.
        """
        path = self.layout_path
        if path is None:
            return
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            log.warning(
                "could not read %s (%s); starting with an empty layout", path, exc,
                extra={"code": None, "msg": "admin_layout_unreadable"},
            )
            return
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            log.warning(
                "%s is not valid JSON (%s); starting with an empty layout", path, exc,
                extra={"code": None, "msg": "admin_layout_corrupt"},
            )
            return
        nodes = data.get("nodes") if isinstance(data, dict) else None
        if not isinstance(nodes, list):
            log.warning(
                "%s has no `nodes` list; starting with an empty layout", path,
                extra={"code": None, "msg": "admin_layout_corrupt"},
            )
            return
        try:
            rev = int(data.get("rev", 0))
        except (TypeError, ValueError):
            rev = 0
        self._layout = {
            "rev": max(rev, 0),
            "nodes": [node for node in nodes if isinstance(node, dict)],
        }

    def set_layout(self, layout: dict[str, Any]) -> dict[str, Any]:
        """Replace the layout and persist it *before* the response is built.

        `rev` is part of the document, so it keeps climbing across restarts —
        a client that saw rev 7 before the restart must not be handed 7 again
        for a different canvas.
        """
        self._layout = layout
        self._persist_layout()
        return layout

    def _persist_layout(self) -> bool:
        """Atomic write of `layout.json` (0600). False = memory-only.

        tmp + `os.replace` so a crash mid-write cannot leave a half file that
        the next start rejects; `os.open(..., 0o600)` + `O_BINARY` is the same
        shape `devices.py` uses, so a POSIX umask and a Windows CRT line-ending
        translation both stay out of the way.
        """
        path = self.layout_path
        if path is None:
            return False
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | _O_BINARY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(self._layout, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            if os.name != "nt":
                os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except OSError as exc:
            # A read-only data dir must not 500 a layout patch: the in-memory
            # layout still serves the session, and the log says why the
            # 「已保存」 claim does not survive a restart.
            log.error(
                "could not persist the admin layout to %s: %s", path, exc,
                extra={"code": None, "msg": "admin_layout_persist_failed"},
            )
            return False
        return True

    # ------------------------------------------------------- live config values
    def live_value(self, key: str, default: Any = None) -> Any:
        """What `app.config.get(key)` answers right now.

        Falls back to the overrides file only when no `Config` is attached (a
        hand-built context in a test), so production always reports the loaded
        value rather than a copy kept on the side.
        """
        if self.app_config is not None:
            return self.app_config.get(key, default)
        return dotted_get(self._config_overrides, key, default)

    def source_of(self, key: str) -> str:
        """Which layer the effective value comes from, in `load_config()` order.

        CLI and environment settings outrank the writable overrides layer,
        even if the configured value happens to match the default.
        """
        if key in getattr(self.app_config, "cli_keys", ()):
            return "cli"
        if key in getattr(self.app_config, "env_keys", ()) or env_name(key) in os.environ:
            return "env"
        if has_dotted(self._config_overrides, key):
            return "overrides"
        # A file can explicitly set the schema default. Do not mislabel it
        # as absent; retain the value-based fallback for older Config objects.
        if key in getattr(self.app_config, "toml_keys", ()):
            return "core.toml"
        default = schema_leaf(key).get("default")
        if self.app_config is not None and self.live_value(key, default) != default:
            return "core.toml"
        return "default"

    def restart_snapshot(self, key: str, default: Any) -> tuple[Any, str]:
        """The running FR-9.68 row, not a setting just saved for the next boot."""
        cfg = self.app_config
        if isinstance(cfg, Config):
            # Use the exact startup layers. The process environment and the
            # writable file may have changed since load_config() picked a winner.
            for source, keys in (
                ("cli", cfg.cli_keys), ("env", cfg.env_keys),
                ("overrides", cfg.loaded_override_keys), ("core.toml", cfg.toml_keys),
            ):
                if key in keys:
                    return cfg.get(key), source
            return cfg.get(key), "default"
        if key in self._restart_fallback:
            return self._restart_fallback[key]
        return self.live_value(key, default if cfg is None else None), self.source_of(key)

    def set_live(self, key: str, value: Any) -> None:
        """Write the value into `app.config` so live readers see it at once.

        `Config.values` is a plain nested dict behind a frozen dataclass; the
        freeze blocks rebinding attributes, not the values. Components that call
        `config.get(...)` per use therefore see the new value immediately, while
        components that snapshot at install time only get it on the next start —
        which is exactly what `needs_restart` reports.
        """
        values = getattr(self.app_config, "values", None)
        if isinstance(values, dict):
            set_dotted(values, key, value)

    def apply_hot(self, key: str, value: Any, *,
                  pending: list[asyncio.Task[Any]] | None = None) -> bool:
        """Run the registered applier for a hot key. False = it did not apply.

        A failure is logged and reported as `needs_restart`, never swallowed
        into a success response: a `hot` key that only *looks* applied is worse
        than an honest restart.
        """
        applier = HOT_APPLIERS.get(key)
        if applier is None:
            return False
        try:
            applier(self, value)
            if key in {"evolve.enabled", "evolve.nudge_interval"}:
                refresh = getattr(self._app, "refresh_evolve", None)
                tasks = refresh(key) if callable(refresh) else []
                if pending is not None:
                    pending.extend(tasks)
                if key == "evolve.nudge_interval" and not tasks:
                    return False  # no live Memory consumer to apply this interval
        except Exception as exc:  # noqa: BLE001 - report, never 500 a saved write
            log.error("hot apply failed (key=%s): %s", key, exc,
                      extra={"code": None, "msg": "config_apply_failed"})
            return False
        return True

    # ------------------------------------------------------------------- audit
    def write_audit(self, **event: Any) -> str | None:
        """Queue an audit row. Returns the audit id, or None when it was lost.

        `None` has two very different meanings and the API must not conflate
        them: no writer installed at all (a test/dev core) versus a writer that
        raised. The second one used to be swallowed with no log and no counter,
        so a full disk broke the audit chain while every route kept answering
        200 with `audit_id: null` (review P0-4).
        """
        if self.audit is None:
            return None
        try:
            return self.audit.record(event)
        except Exception as exc:  # noqa: BLE001 - a bad audit row must not 500 the write
            self.audit_failures += 1
            log.error(
                "audit write failed (kind=%s failures=%s): %s",
                event.get("kind"), self.audit_failures, exc,
                extra={"code": None, "msg": "audit_unavailable"},
            )
            return None

    def write_rejected(self, request: Request, *, reason: str, code: str = "ORIGIN_MISMATCH",
                       **event: Any) -> str | None:
        """Audit an unauthenticated rejection, at most `REJECTED_AUDIT_LIMIT`/IP/min.

        Every gate below runs *before* authentication, so this is the one audit
        kind an anonymous caller can trigger. Unbounded, it was a free disk
        filler and — once the writer's queue filled — a synchronous sqlite
        commit on the event loop for every forged request (review P1-A). The
        peer IP comes from `_client(request)` (the socket, never a header), so
        the budget cannot be dodged with a forged `X-Forwarded-For`.

        A suppressed rejection still *happened*; the endpoint still answers 403.
        What changes is that it costs a counter, not a disk write.
        """
        ip = _client(request) or "unknown"
        now = time.monotonic()
        suppressed = False
        warn = False
        with self._rejected_lock:
            window = [
                stamp for stamp in self._rejected_window.get(ip, ())
                if now - stamp < REJECTED_AUDIT_WINDOW_S
            ]
            if len(window) >= REJECTED_AUDIT_LIMIT:
                suppressed = True
                if ip not in self._rejected_warned:
                    # One WARN per IP per window: enough to notice, bounded
                    # enough that the log is not the new flood target.
                    self._rejected_warned.add(ip)
                    warn = True
            else:
                window.append(now)
                self._rejected_warned.discard(ip)
            self._rejected_window[ip] = window
            if len(self._rejected_window) > 512:
                # A flood from many peers must not turn the budget table into
                # the memory leak; expired windows carry no information.
                self._rejected_window = {
                    key: stamps for key, stamps in self._rejected_window.items()
                    if stamps and now - stamps[-1] < REJECTED_AUDIT_WINDOW_S
                }
                self._rejected_warned &= set(self._rejected_window)
        if warn:
            log.warning(
                "suppressing admin.rejected audits for %s (>%s in %.0fs)",
                ip, REJECTED_AUDIT_LIMIT, REJECTED_AUDIT_WINDOW_S,
                extra={"code": None, "msg": "admin_rejected_suppressed"},
            )
        if suppressed:
            self.rejected_suppressed += 1
            return None
        self.rejected_persisted += 1
        extra = {"reason": reason, **event}
        return self.write_audit(
            kind="admin.rejected", status="denied", code=code,
            actor=extra.pop("actor", None), method=extra.pop("method", None),
            extra=extra,
        )

    def _count_usage_tokens(self, day: str) -> int:
        """EVOLVE tokens spent on `day`; one aggregate SELECT over one table.

        Raises `~vade.audit.reader.AuditReadError` when the store cannot be
        read: the caller must tell "no calls" apart from "cannot tell"
        (review P2-1).
        """
        if self.audit is None:
            return 0
        from ..audit.reader import AuditReader

        return AuditReader(self.audit.path).sum_extra_int(
            day=day, kind="llm.call", field="tokens",
            # RFC-0005 §6.5 / A12: this budget gates SELF-EVOLUTION only. Chat
            # turns write `llm.call` rows too, so the exclusion belongs in the
            # SQL — filtering in Python forced every chat row through the loop.
            exclude={"purpose": "chat"},
        )

    async def usage_tokens_today(self, day: str) -> int:
        """Cached (60 s) token total, computed off the event loop.

        The scan is pure sqlite: running it inline froze heartbeat, SSE and
        module RPC for as long as the table took (26.9 s on 200k rows), which
        is enough to time out every module connection (review P0-2).

        A failed read propagates (`AuditReadError`) and is *not* cached: caching
        it would turn one bad page into a minute of confident zeros.
        """
        cached = self._usage_cache
        now = time.monotonic()
        if cached is not None and cached[0] == day and now - cached[1] < self.usage_cache_s:
            return cached[2]
        tokens = await asyncio.to_thread(self._count_usage_tokens, day)
        self._usage_cache = (day, now, tokens)
        return tokens


# ----------------------------------------------------------------------- helpers
def _client(request: Request) -> str | None:
    return request.client.host if request.client else None


def _loopback(request: Request) -> bool:
    return is_loopback(request.headers.get("host"), _client(request))


def _error(exc: VadeError, status: int | None = None) -> JSONResponse:
    return JSONResponse(
        {"code": exc.code, "message": exc.message},
        status_code=status if status is not None else http_status(exc.code),
    )


async def _json(request: Request, *, required: bool = True, unique: bool = False) -> dict[str, Any]:
    """Parse a JSON object body, refusing anything over `MAX_BODY_BYTES`.

    The `Content-Length` check happens before reading, and the streaming cap
    covers a chunked upload or a header that lies — a pre-auth route must not be
    able to make the core buffer an arbitrary amount of memory.
    """
    if _declared_too_large(request.headers.get("content-length")):
        raise _too_large()
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise _too_large()
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw:
        if required:
            raise VadeError("INVALID_ARGUMENT", "request body must be a JSON object")
        return {}

    def distinct(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate key")
        return result

    try:
        data = json.loads(raw, object_pairs_hook=distinct if unique else None)
    except (ValueError, RecursionError):
        raise VadeError("INVALID_ARGUMENT", "request body is not valid JSON") from None
    if not isinstance(data, dict):
        raise VadeError("INVALID_ARGUMENT", "request body must be a JSON object")
    return data


def _too_large() -> VadeError:
    return VadeError("PAYLOAD_TOO_LARGE", "request body exceeds 1 MiB")


def _declared_too_large(value: str | None) -> bool:
    """`Content-Length` above the cap — refuse before the body is read."""
    if value is None:
        return False
    try:
        return int(value) > MAX_BODY_BYTES
    except ValueError:
        # A malformed length never reaches here in practice (the server rejects
        # it); the streaming cap in `_json` is the real boundary either way.
        return False


def _node_ids(node_id: str) -> tuple[str, str]:
    if not node_id or "#" not in node_id:
        raise VadeError("NOT_FOUND", "unknown node")
    module_id, instance_id = node_id.split("#", 1)
    return module_id, instance_id


def _audit_id(event: Any) -> str | None:
    """`AuditWriter.record` returns the ULID directly; tolerate both shapes."""
    if isinstance(event, str):
        return event or None
    extra = event.get("extra") if isinstance(event, Mapping) else None
    return extra.get("audit_id") if isinstance(extra, Mapping) else None


def _audit_payload(ctx: "AdminContext", event: Any) -> dict[str, Any]:
    """`audit_id` for the toast, plus an explicit marker when the write failed.

    `write_audit` returns None both when no writer is installed and when the
    writer raised; only the second is an incident. Without this flag a full
    audit disk was indistinguishable from "audit not configured" on the wire
    (review P0-4).
    """
    payload: dict[str, Any] = {"audit_id": _audit_id(event) if event else None}
    if event is None and ctx.audit is not None:
        payload["audit_unavailable"] = True
    return payload


def _audit_health(ctx: "AdminContext") -> dict[str, Any]:
    """Counters for the audit chain itself, surfaced by `/admin/api/health`.

    `write_audit` can only count failures it *sees*, and in production the write
    is asynchronous: `record()` returns a ULID as soon as the row is queued, so a
    full disk or an unopenable `audit.db` never raises there (review P1-3). The
    flusher keeps its own numbers, and this is where they become visible:

    * `request_failures` — rows the API could not even enqueue (`ctx` counter);
    * `writer_failures` — batches the flusher lost after its one retry;
    * `write_retries` — batches that failed once and landed on the retry (a
      healthy core under a racing `prune()`);
    * `dead_letters` — rows parked in `deadletter_path` (they are recoverable,
      so they are not the same incident as a lost batch);
    * `overflow_dropped` / `overflow_written` — the degraded path's own numbers;
    * `rejected_suppressed` / `rejected_persisted` — the unauthenticated
      `admin.rejected` budget (review P1-A);
    * `total_failures` — `request_failures + writer_failures`, for one alert.
    """
    writer = ctx.audit
    request_failures = int(ctx.audit_failures)
    rejections = {
        "rejected_suppressed": int(ctx.rejected_suppressed),
        "rejected_persisted": int(ctx.rejected_persisted),
    }
    if writer is None:
        return {"installed": False, "request_failures": request_failures, **rejections}
    writer_failures = int(getattr(writer, "write_failures", 0) or 0)
    deadletter = getattr(writer, "deadletter_path", None)
    return {
        "installed": True,
        "degraded": bool(getattr(writer, "degraded", False)),
        "request_failures": request_failures,
        "writer_failures": writer_failures,
        "write_retries": int(getattr(writer, "write_retries", 0) or 0),
        "dead_letters": int(getattr(writer, "dead_letters", 0) or 0),
        "total_failures": request_failures + writer_failures,
        # The degraded path's own numbers: `overflow_dropped` is a row the
        # queue could not hold even after the hand-off — it is gone, counted,
        # and must be visible next to the rest (review P1-A).
        "overflow_dropped": int(getattr(writer, "overflow_dropped", 0) or 0),
        "overflow_written": int(getattr(writer, "overflow_written", 0) or 0),
        **rejections,
        "deadletter_path": str(deadletter) if deadletter is not None else None,
    }


class RateLimiter:
    """Log hygiene, not a security boundary: 256-bit tokens cannot be guessed."""

    def __init__(self, ctx: AdminContext) -> None:
        self.ctx = ctx

    def _bucket(self, key: str, window: float) -> list[float]:
        now = time.time()
        with self.ctx._rate_lock:
            items = [t for t in self.ctx._limits.get(key, []) if now - t < window]
            self.ctx._limits[key] = items
            return items

    def hit(self, key: str, window: float) -> int:
        items = self._bucket(key, window)
        items.append(time.time())
        return len(items)

    def locked(self) -> bool:
        return time.time() < self.ctx._locked_until

    def password_failure(self, ip: str | None) -> None:
        """Count a wrong password; lock after 20 in 5 minutes.

        The audit write happens *outside* `_rate_lock`. It used to sit inside,
        and the degraded audit path is a synchronous sqlite commit — so one
        burst of failures held the lock every `check_ip()` needs, and every
        login / bind / step-up stalled behind a disk write (review P1-B).
        `_global_failures` is appended under the lock; only the decision leaves
        it.
        """
        locked_now = False
        with self.ctx._rate_lock:
            now = time.time()
            self.ctx._global_failures = [t for t in self.ctx._global_failures if now - t < 300]
            self.ctx._global_failures.append(now)
            if len(self.ctx._global_failures) >= 20:
                self.ctx._locked_until = now + 900
                locked_now = True
        if locked_now:
            self.ctx.write_audit(
                kind="admin_lockout", status="locked", code="ADMIN_LOCKED",
                actor=None, extra={"reason": "20 failures in 5 minutes"},
            )

    def check_ip(self, ip: str | None) -> None:
        if self.locked():
            raise VadeError("ADMIN_LOCKED", "too many failed attempts; try again later")
        key = f"pw:{ip or 'unknown'}"
        if len(self._bucket(key, 300)) >= 5:
            raise VadeError("ADMIN_LOCKED", "too many failed attempts; try again in 5 minutes")


# ------------------------------------------------------------------------ routes
def create_admin_app(ctx: AdminContext, *, static_dist: Path | str | None = None) -> Starlette:
    limiter = RateLimiter(ctx)
    routes: list[Route] = []

    # ---------------------------------------------------------------- auth core
    def guard(request: Request, *, readonly_check: bool = True) -> Any:
        # Expired access/refresh rows are otherwise only dropped when their own
        # token is presented, so the table grows for the life of the process.
        # This rides on a request that already pays for a dict lookup; a sweep
        # of a handful of rows is cheaper than a background task.
        ctx.sessions.sweep_if_due()
        host = request.headers.get("host")
        if host not in ctx.config.allowed_hosts:
            ctx.write_rejected(request, reason="host not allowed", host=host,
                               path=request.url.path)
            raise VadeError("ORIGIN_MISMATCH", "Host is not the configured admin host")
        origin = request.headers.get("origin")
        if origin and not origin_allowed(origin, ctx.config.admin_host):
            ctx.write_rejected(request, reason="origin mismatch", origin=origin,
                               path=request.url.path)
            raise VadeError("ORIGIN_MISMATCH", "Origin does not match the admin plane")
        fetch_site = request.headers.get("sec-fetch-site")
        if not origin:
            if fetch_site and fetch_site not in {"same-origin", "none"}:
                ctx.write_rejected(request, reason="cross-site fetch", path=request.url.path)
                raise VadeError("ORIGIN_MISMATCH", "cross-site requests are refused")
            if not fetch_site and not request.headers.get("authorization"):
                # No Origin, no Sec-Fetch-Site and no bearer: a cookie-driven
                # request from an unknown context. curl for the API must use a
                # bearer token.
                raise VadeError("ORIGIN_MISMATCH", "missing Origin; use a bearer token")

        session = None
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            session = ctx.sessions.resolve(auth[7:].strip())
        elif request.cookies.get(COOKIE_NAME):
            session = ctx.sessions.resolve(request.cookies.get(COOKIE_NAME))
        if session is None:
            raise VadeError("AUTH_FAILED", "authentication failed")
        if readonly_check and session.mode == "browser" and request.method not in {"GET", "HEAD"}:
            if not readonly_exempt(request.url.path):
                ctx.write_audit(kind="admin.rejected", status="denied", code="READ_ONLY_SESSION",
                                actor=session.device_id or "browser", method=request.method,
                                extra={"path": request.url.path})
                raise VadeError("READ_ONLY_SESSION", "browser sessions are read-only; use the Vade App")
        # CSRF double-submit, for real: the token issued at login must come back
        # in `x-csrf-token` on every state-changing request. 31 §T4 ⑤ names the
        # browser as the reason (cookies are attached automatically), but the
        # check is cheap and uniform — an App already receives `csrf_token` in
        # its TokenPair, and a request that forgets it is exactly the case a
        # stolen/ambient credential would also forget (review P1-5).
        # Bearer (device) sessions do not carry ambient authority, so CSRF is
        # meaningless for them; browser cookies do.
        if (request.method not in {"GET", "HEAD", "OPTIONS"}
                and session.mode == "browser"):
            provided = request.headers.get(CSRF_HEADER) or ""
            if not provided or not hmac.compare_digest(str(session.csrf), str(provided)):
                ctx.write_audit(kind="admin.rejected", status="denied", code="ORIGIN_MISMATCH",
                                actor=session.device_id or session.mode, method=request.method,
                                extra={"reason": "csrf", "path": request.url.path})
                raise VadeError("ORIGIN_MISMATCH", "CSRF token is missing or wrong")
        return session

    def preauth_gate(request: Request, *, require_origin: bool = False) -> None:
        """Origin / Sec-Fetch-Site / Content-Type gate for the unauthenticated routes.

        `guard()` is never called on `PREAUTH_PREFIXES` or the login routes, so
        those handlers used to accept a `text/plain` JSON body from any web
        page: a cross-site `fetch(..., {mode:'no-cors'})` is a CORS-simple
        request, needs no preflight, and — before this — could finish first-run
        setup with the attacker's password (review P0-1). The three checks are
        the same ones `guard()` applies, just without a session:

        * Host must be the configured admin host (DNS rebinding);
        * an `Origin` that is present must be the admin origin;
        * `Sec-Fetch-Site` must be `same-origin` / `none` when present;
        * every POST must be `application/json` — a `no-cors` form cannot send
          that content type, and a cross-origin one triggers a preflight this
          server never approves;
        * `require_origin` additionally refuses a missing Origin from a
          non-loopback peer (setup is the route that creates the administrator).
        """
        host = request.headers.get("host")
        if host not in ctx.config.allowed_hosts:
            ctx.write_rejected(request, reason="host not allowed", host=host,
                               path=request.url.path)
            raise VadeError("ORIGIN_MISMATCH", "Host is not the configured admin host")
        origin = request.headers.get("origin")
        if origin and not origin_allowed(origin, ctx.config.admin_host):
            ctx.write_rejected(request, reason="origin mismatch", origin=origin,
                               path=request.url.path)
            raise VadeError("ORIGIN_MISMATCH", "Origin does not match the admin plane")
        fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        if fetch_site and fetch_site not in {"same-origin", "none"}:
            ctx.write_rejected(request, reason="cross-site fetch", path=request.url.path,
                               sec_fetch_site=fetch_site)
            raise VadeError("ORIGIN_MISMATCH", "cross-site requests are refused")
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            content_type = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            length = request.headers.get("content-length")
            has_body = (length not in (None, "0")) or bool(request.headers.get("transfer-encoding"))
            # A bodyless POST (the documented `login/challenge` shape) has
            # nothing to smuggle; a body must be JSON, which a `no-cors`
            # cross-site fetch cannot declare without a preflight.
            if content_type != "application/json" and has_body:
                ctx.write_rejected(request, reason="content-type", path=request.url.path,
                                   content_type=content_type)
                raise VadeError("ORIGIN_MISMATCH", "Content-Type must be application/json")
        if require_origin and not origin and not _loopback(request):
            ctx.write_rejected(request, reason="missing origin", path=request.url.path)
            raise VadeError("ORIGIN_MISMATCH", "Origin header is required for setup")

    async def step_up(request: Request, password: str, session: Any, *, action: str) -> None:
        """One password check for every step-up route, with one budget.

        `add_device`, `password` and `devices/ticket` used to verify the
        password without spending the login rate limit and without an audit row
        (only `revoke_device` did both, review P1-6). A stolen 15-minute bearer
        could therefore guess the password online for free and leave no trace.
        """
        ip = _client(request)
        limiter.check_ip(ip)
        if not await verify_password_async(password, ctx.setup.password_hash()):
            limiter.hit(f"pw:{ip}", 300)
            limiter.password_failure(ip)
            ctx.write_audit(kind="admin.step_up", status="denied", code="AUTH_FAILED",
                            actor=actor_of(session), extra={"ip": ip, "action": action})
            raise VadeError("AUTH_FAILED", "password or device is incorrect")

    def require_initialized() -> None:
        if not ctx.setup.initialized():
            raise VadeError("NOT_FOUND", "admin plane is not initialised")

    def actor_of(session: Any) -> str:
        return getattr(session, "device_id", None) or "loopback_admin"

    # -------------------------------------------------------------------- setup
    async def get_setup(request: Request) -> Response:
        preauth_gate(request)
        if ctx.setup.initialized():
            return RedirectResponse("/login", status_code=302)
        loopback = _loopback(request)
        unlocked = False
        token = request.cookies.get(SETUP_COOKIE)
        if token:
            expiry = ctx._unlocks.get(token, 0.0)
            unlocked = expiry > time.time()
        try:
            body = ctx.setup.state(loopback=loopback, unlocked=unlocked)
        except VadeError as exc:
            return _error(exc)
        return JSONResponse(body)

    async def post_setup_unlock(request: Request) -> Response:
        preauth_gate(request)
        if ctx.setup.initialized():
            raise VadeError("NOT_FOUND", "admin plane is already initialised")
        ip = _client(request)
        if not _loopback(request):
            # Share the pairing ledger so setup-token guessing and pair-code
            # guessing draw from the same per-IP and global budget.
            pairing = getattr(ctx, "pairing", None)
            if pairing is not None and hasattr(pairing, "begin_setup_attempt"):
                pairing.begin_setup_attempt(ip)
            else:
                if len(limiter._bucket(f"unlock:{ip}", 300)) >= 5:
                    raise VadeError("ADMIN_LOCKED", "too many unlock attempts")
                limiter.hit(f"unlock:{ip}", 300)
        body = await _json(request)
        provided = body.get("setup_token")
        try:
            payload = ctx.setup.unlock(provided if isinstance(provided, str) else "")
        except VadeError as exc:
            # unlock is the gate that decides who becomes administrator; a
            # failed guess must leave a row in audit.db, not only a counter in
            # the pairing ledger (review P1-7).
            ctx.write_audit(kind="setup.attempt", status="denied", code=exc.code, actor=None,
                            extra={"source": "loopback" if _loopback(request) else "token",
                                   "ip": ip, "action": "unlock"})
            raise
        token = secrets.token_urlsafe(32)
        ctx._unlocks[token] = time.time() + ctx.config.unlock_ttl_s
        ctx.write_audit(kind="setup.attempt", status="ok", code=None, actor=None,
                        extra={"source": "loopback" if _loopback(request) else "token", "ip": ip,
                               "action": "unlock"})
        response = JSONResponse(payload)
        # Only the setup routes ever see this cookie; it is not an admin session.
        response.set_cookie(
            SETUP_COOKIE, token, max_age=ctx.config.unlock_ttl_s, secure=True,
            httponly=True, samesite="strict", path="/",
        )
        return response

    async def post_setup(request: Request) -> Response:
        # Non-loopback first-run setup must carry an Origin: the request comes
        # from a browser (a native client uses `/admin/bind`), and a browser
        # POST always has one. A missing Origin from a remote peer is either a
        # hand-rolled client or a stripped-header request — neither is allowed
        # to create the administrator (review P0-1).
        preauth_gate(request, require_origin=True)
        if ctx.setup.initialized():
            raise VadeError("NOT_FOUND", "admin plane is already initialised")
        body = await _json(request)
        loopback = _loopback(request)
        if not loopback:
            pairing = getattr(ctx, "pairing", None)
            if pairing is not None and hasattr(pairing, "begin_setup_attempt"):
                pairing.begin_setup_attempt(_client(request))
            else:
                limiter.hit(f"setup:{_client(request)}", 300)
        try:
            # First-run setup hashes the new password (64 MiB) and writes
            # `admin.json`: both belong off the event loop.
            result = await run_argon2(
                ctx.setup.initialize,
                password=str(body.get("password") or ""),
                setup_token_value=body.get("setup_token"),
                loopback=loopback, ip=_client(request),
                pubkey=body.get("pubkey"), alg=body.get("alg"),
                device_store=ctx.devices,
            )
        except VadeError as exc:
            ctx.write_audit(kind="setup.attempt", status="denied", code=exc.code, actor=None,
                            extra={"source": "loopback" if loopback else "token", "ip": _client(request)})
            raise
        ctx.write_audit(kind="setup.attempt", status="ok", code=None, actor=None,
                        extra={"source": "loopback" if loopback else "token", "ip": _client(request)})
        return JSONResponse({"ok": True, **result})

    # --------------------------------------------------------------------- bind
    async def bind_info(request: Request) -> Response:
        preauth_gate(request)
        ticket = request.headers.get("x-bind-ticket") or ""
        entry = ctx.setup.peek_ticket(ticket)
        if entry is None:
            raise VadeError("BIND_UNAUTHORIZED", "bind ticket is unknown, expired or already used")
        session = bind_service.begin_hello(ctx, ticket, entry, ip=_client(request))
        kex_b64 = base64.b64encode(session["kex_public"]).decode()
        challenge_b64 = base64.b64encode(session["challenge"]).decode()
        hello_sig = ctx.identity.hello_signature(
            kex_pub=kex_b64, challenge=challenge_b64, ticket=ticket, admin_host=ctx.config.admin_host,
        )
        return JSONResponse({
            "core_pub": ctx.identity.public_b64(), "fp8": ctx.identity.fp8,
            "kex_pub": kex_b64, "challenge": challenge_b64,
            "setup_required": not ctx.setup.initialized(),
            "expires_at": int(entry["expires_at"]), "hello_sig": hello_sig,
        })

    async def bind(request: Request) -> Response:
        """§7.12.3 ③–⑤: verify the envelope, then consume the ticket.

        Everything that can reject the request happens in `bind.complete()` —
        including the Argon2 digest, which runs in a worker thread outside both
        the bind lock and the event loop — before the ticket is touched, so a
        failed attempt leaves the QR usable.

        The budget is login's: it is the same password from the same address.
        The 5-per-300 s check runs *before* the envelope is opened, so a
        locked-out caller cannot spend CPU (or 64 MiB) on a digest at all; only
        a `BIND_UNAUTHORIZED` (the one code that means "a credential did not
        check out", not "your clock is wrong" or "your key is at the limit")
        counts against it, both per IP and in the 20-in-5-minutes global ledger.
        """
        ip = _client(request)
        limiter.check_ip(ip)
        preauth_gate(request)
        body = await _json(request)
        try:
            payload = await bind_service.complete(ctx, body, ip=ip)
        except VadeError as exc:
            if exc.code == "BIND_UNAUTHORIZED":
                limiter.hit(f"pw:{ip}", 300)
                limiter.password_failure(ip)
            raise
        return JSONResponse(payload)

    # --------------------------------------------------------------------- auth
    async def login_challenge(request: Request) -> Response:
        require_initialized()
        preauth_gate(request)
        limiter.hit(f"challenge:{_client(request)}", 60)
        if len(limiter._bucket(f"challenge:{_client(request)}", 60)) > 30:
            raise VadeError("OVERLOADED", "too many challenge requests")
        await _json(request, required=False)
        issued = ctx.challenges.issue(_client(request), ctx.devices.version)
        issued["devices"] = ctx.devices.public_list()
        return JSONResponse(issued)

    async def login(request: Request) -> Response:
        require_initialized()
        preauth_gate(request)
        ip = _client(request)
        limiter.check_ip(ip)
        body = await _json(request)
        challenge_id = str(body.get("challenge_id") or "")
        challenge_raw = ctx.challenges.consume(challenge_id, ip, ctx.devices.version)
        challenge_b64 = base64.b64encode(challenge_raw).decode()
        password = str(body.pop("password", "") or "")
        stored, epoch = ctx.setup.password_credential()
        try:
            if not await verify_password_async(password, stored):
                limiter.hit(f"pw:{ip}", 300)
                limiter.password_failure(ip)
                ctx.write_audit(kind="admin.login", status="denied", code="AUTH_FAILED", actor=None,
                                extra={"ip": ip, "reason": "password"})
                raise VadeError("AUTH_FAILED", "password or device is incorrect")
            # A second digest for legacy credentials stays on the same worker lane.
            if await run_argon2(ctx.setup.rehash_password, password, stored):
                ctx.write_audit(kind="admin.password_rehashed", status="ok", actor=None,
                                extra={"ip": ip, "to": "argon2id"})
        finally:
            del password

        def issue_login(mode: str, device_id: str | None = None) -> dict[str, Any]:
            with setup_commit_lock():
                # A genuine verification or rehash from an earlier epoch may
                # finish now, but it cannot mint credentials for a new password.
                if ctx.setup.password_version() != epoch or (
                        device_id is not None and not ctx.devices.is_active(device_id)):
                    raise VadeError("AUTH_FAILED", "password or device is incorrect")
                if device_id is not None:
                    ctx.devices.mark_used(device_id)
                return ctx.sessions.issue(mode=mode, device_id=device_id, ip=ip)

        device_id = body.get("device_id")
        signature = body.get("signature")
        origin = request.headers.get("origin") or f"https://{ctx.config.admin_host}"
        if device_id and signature:
            if not isinstance(device_id, str) or not isinstance(signature, str):
                raise VadeError("AUTH_FAILED", "password or device is incorrect")
            if not ctx.devices.verify(device_id, login_message(challenge_b64, origin), signature):
                limiter.hit(f"pw:{ip}", 300)
                limiter.password_failure(ip)
                ctx.write_audit(kind="admin.login", status="denied", code="AUTH_FAILED",
                                actor=device_id, extra={"ip": ip, "reason": "signature"})
                raise VadeError("AUTH_FAILED", "password or device is incorrect")
            tokens = issue_login("device", device_id)
            ctx.write_audit(kind="admin.login", status="ok", code=None, actor=device_id,
                            extra={"ip": ip, "mode": "device"})
            return JSONResponse(tokens)

        loopback = _loopback(request)
        wants_cli = (request.headers.get("x-ac-client", "").lower() == "cli")
        if loopback and wants_cli:
            tokens = issue_login("device")
            ctx.write_audit(kind="admin.login", status="ok", code=None, actor="loopback_admin",
                            extra={"ip": ip, "mode": "device-cli"})
            return JSONResponse(tokens)
        if not loopback and not ctx.allow_remote_readonly:
            raise VadeError("AUTH_FAILED", "password or device is incorrect")
        tokens = issue_login("browser")
        ctx.write_audit(kind="admin.login", status="ok", code=None, actor="browser",
                        extra={"ip": ip, "mode": "browser", "loopback": loopback})
        # Bearer never goes into a cookie; a browser session never receives a
        # token in the body (XSS would read it out of the DOM/response).
        response = JSONResponse({"mode": "browser", "expires_in": ctx.config.access_ttl_s,
                                 "csrf_token": tokens["csrf_token"]})
        response.set_cookie(COOKIE_NAME, tokens["access_token"], max_age=ctx.config.access_ttl_s,
                            secure=True, httponly=True, samesite="strict", path="/")
        return response

    async def token_refresh(request: Request) -> Response:
        require_initialized()
        body = await _json(request)
        refresh_token = str(body.get("refresh_token") or "")
        entry = ctx.sessions.peek_refresh(refresh_token)
        if entry is None:
            raise VadeError("AUTH_FAILED", "refresh token is unknown or expired")
        device_id = entry.get("device_id")
        signature = body.get("signature")
        if not device_id or not signature:
            # Refreshing without the device key would make a stolen refresh
            # token enough to keep a session alive forever.
            ctx.sessions.drop_refresh(refresh_token)
            raise VadeError("AUTH_FAILED", "refresh requires a device signature")
        if not ctx.devices.verify(str(device_id), refresh_message(entry["jti"], str(device_id)), str(signature)):
            ctx.sessions.drop_refresh(refresh_token)
            raise VadeError("AUTH_FAILED", "refresh signature is invalid")
        tokens = ctx.sessions.refresh(refresh_token, device_id=str(device_id))
        if tokens is None:
            raise VadeError("AUTH_FAILED", "refresh token is unknown or expired")
        ctx.devices.mark_used(str(device_id))
        return JSONResponse(tokens)

    async def browser_csrf(request: Request) -> Response:
        # A new tab shares the HttpOnly cookie, not the login response. Only
        # an authenticated same-origin fetch may recover its existing token.
        session = guard(request)
        if (session.mode != "browser" or "authorization" in request.headers
                or request.headers.get("sec-fetch-site") != "same-origin"):
            raise VadeError("ORIGIN_MISMATCH", "requires a same-origin browser session")
        return JSONResponse({"csrf_token": session.csrf}, headers={"Cache-Control": "no-store"})

    async def logout(request: Request) -> Response:
        session = guard(request, readonly_check=False)
        body = await _json(request, required=False)
        provided = body.get("refresh_token")
        # §7.12.6: delete the refresh row and blacklist its jti. Revoking only
        # the 15-minute access row left a stolen 30-day refresh alive (review
        # P1-6). The session carries the digest of the refresh minted with it,
        # so the client does not have to echo the token.
        ctx.sessions.logout(session, refresh_token=provided if isinstance(provided, str) else None)
        ctx.write_audit(kind="admin.logout", status="ok", actor=actor_of(session))
        response = JSONResponse({"ok": True})
        response.delete_cookie(COOKIE_NAME, path="/", secure=True, httponly=True, samesite="strict")
        return response

    def account_session(request: Request) -> Session:
        session = guard(request)
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if session.mode != "device" or scheme.lower() != "bearer" or token.strip() != session.token:
            raise VadeError("AUTH_FAILED", "authentication failed")
        return session

    async def logout_all(request: Request) -> Response:
        # Use the native device bearer, never a browser cookie. There is no
        # suspension between authorization and revocation on this listener.
        with setup_commit_lock():
            session = account_session(request)
            count = ctx.sessions.revoke_all()
        ctx.write_audit(kind="admin.logout_all", status="ok", actor=actor_of(session),
                        extra={"sessions": count})
        response = JSONResponse({"ok": True, "revoked": count})
        response.delete_cookie(COOKIE_NAME, path="/", secure=True, httponly=True, samesite="strict")
        return response

    async def change_password(request: Request) -> Response:
        session = account_session(request)
        body = await _json(request)
        if account_session(request) is not session:
            raise VadeError("AUTH_FAILED", "authentication failed")
        expected = ctx.setup.password_credential()
        if expected[1] != session.password_version:
            raise VadeError("AUTH_FAILED", "authentication failed")
        ip = _client(request)
        limiter.check_ip(ip)
        old = str(body.pop("old_password", "") or "")
        new = str(body.pop("new_password", "") or "")
        body.clear()
        try:
            # The worker does not write. In particular it cannot commit after
            # cancellation, a logout, re-login, refresh or device revocation.
            digest = await run_argon2(ctx.setup.prepare_password_change, old, new, expected[0])
        except VadeError as exc:
            if exc.code == "AUTH_FAILED":
                limiter.hit(f"pw:{ip}", 300)
                limiter.password_failure(ip)
                ctx.write_audit(kind="admin.step_up", status="denied", code="AUTH_FAILED",
                                actor=actor_of(session), extra={"ip": ip, "action": "password"})
            raise
        finally:
            del old, new

        # One event-loop owner and no await across this commit. The shared
        # document lock also excludes password rehashes finishing on workers.
        with setup_commit_lock():
            if account_session(request) is not session:
                raise VadeError("AUTH_FAILED", "authentication failed")
            ctx.setup.commit_password_change(digest, expected=expected)
            ctx.sessions.bump_password_version()
            tokens = ctx.sessions.issue(mode="device", device_id=session.device_id, ip=ip)
        ctx.write_audit(kind="admin.password_changed", status="ok", actor=actor_of(session))
        return JSONResponse({"ok": True, **tokens})

    # ------------------------------------------------------------------ devices
    async def list_devices(request: Request) -> Response:
        guard(request)
        return JSONResponse({"items": ctx.devices.public_list(), "max": ctx.devices.max_devices})

    async def add_device(request: Request) -> Response:
        session = guard(request)
        body = await _json(request)
        password = str(body.get("password") or "")
        # step-up: the only load-bearing check on this path. A logged-in
        # attacker with a stolen cookie must not be able to enrol a new key.
        await step_up(request, password, session, action="device.add")
        alg, raw = normalize_pubkey(str(body.get("pubkey") or ""), body.get("alg"))
        device = ctx.devices.add(
            pubkey_b64=base64.b64encode(raw).decode(), alg=alg,
            label=str(body.get("label") or "device")[:64], ip=_client(request),
            hardware_backed=bool(body.get("hardware_backed", False)),
        )
        ctx.write_audit(kind="device.added", status="ok", actor=actor_of(session),
                        extra={"device_id": device.device_id, "alg": alg, "label": device.label})
        return JSONResponse(device.public())

    async def revoke_device(request: Request) -> Response:
        session = guard(request)
        device_id = request.path_params["id"]
        body = await _json(request, required=False)
        if body.get("password"):
            # A wrong password here guesses the same secret as `login`, so it
            # spends the same budget and leaves the same audit row (review
            # P1-6): without this, a session holder could brute-force the
            # password offline of every login-side limit.
            await step_up(request, str(body["password"]), session, action="device.revoke")
        if not ctx.devices.revoke(device_id):
            raise VadeError("NOT_FOUND", "unknown device")
        ctx.sessions.revoke_device(device_id)
        ctx.write_audit(kind="device.revoked", status="ok", actor=actor_of(session),
                        extra={"device_id": device_id})
        return JSONResponse({"ok": True})

    async def device_ticket(request: Request) -> Response:
        session = guard(request)
        body = await _json(request)
        await step_up(request, str(body.get("password") or ""), session, action="device.ticket")
        ticket = ctx.setup.create_ticket()
        ctx.write_audit(kind="device.ticket", status="ok", actor=actor_of(session),
                        extra={"expires_at": ticket["expires_at"]})
        return JSONResponse({
            "bind_ticket": ticket["ticket"], "bind_url": ticket["bind_url"],
            "expires_at": ticket["expires_at"],
        })

    # -------------------------------------------------------------------- nodes
    def _view_for(record: Any) -> dict[str, Any]:
        layout = next((n for n in ctx._layout.get("nodes", [])
                       if isinstance(n, dict) and n.get("id") == record.node_id), None)
        if record.health.value == "pending" or (
                record.health.value == "offline" and record.manifest is None):
            return {**to_public_view(record, layout=layout), "capabilities": []}
        names = sorted(
            b.spec.name for b in (ctx.registry.tools().values() if ctx.registry is not None else ())
            if b.module_id == record.module_id and b.instance_id == record.instance_id
        )
        peer = ctx._module_peers.endpoint(ctx._app, record)
        if peer is not None:
            record = replace(record, endpoint=peer)  # transient admin projection only
        return to_public_view(record, tool_names=names, layout=layout,
                              revoked=record.health.value == "rejected")

    def _administrative_records() -> tuple[Any, ...]:
        if ctx.registry is None:
            return ()
        _ensure_status_listener()
        return getattr(ctx.registry, "administrative_snapshot", ctx.registry.snapshot)()

    def _views() -> list[dict[str, Any]]:
        return [_view_for(record) for record in _administrative_records()]

    def _publish_node(record: Any, *, changes: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Publish ONE full public view; `changes` is kept for older consumers.

        The canvas cannot patch a node from `{id, changes}`: enabled/concurrency/
        risk are not in the Node whitelist. `node` therefore carries the whole
        whitelisted view, and `changes` stays additive for audit-style clients.
        """
        view = _view_for(record)
        payload: dict[str, Any] = {"id": view["id"], "node": view}
        if changes is not None:
            payload["changes"] = dict(changes)
        return ctx.stream.publish("node.upsert", payload)

    def _ensure_status_listener() -> None:
        """Bind registry health flips to `node.upsert` once.

        `touch()` (heartbeat restored), `mark_disconnected()`, `refresh_health()`
        and `register()` all notify listeners. Without this bridge the canvas
        only hears about L2 edits, never about a node going offline or coming
        back, which is the one thing the topology exists to show.
        """
        registry = ctx.registry
        if registry is None or ctx._registry_listener is not None:
            return
        add = getattr(registry, "add_listener", None)
        if not callable(add):
            return

        def on_status(payload: Mapping[str, Any]) -> None:
            try:
                record = registry.get(str(payload.get("module_id") or ""),
                                      str(payload.get("instance_id") or ""))
                if record is not None:
                    _publish_node(record)
            except Exception:  # a status event must never break the registry
                return

        add(on_status)
        ctx._registry_listener = on_status
        if hasattr(registry, "add_slot_listener") and hasattr(ctx.pairing, "add_slot_listener"):
            def on_slot(record: Any, active: bool) -> None:
                if active:
                    _publish_node(record)
                else:
                    ctx.stream.publish("node.remove", {"id": record.node_id})

            registry.add_slot_listener(on_slot)
            ctx.pairing.add_slot_listener(registry.invitation_slot)

    def _find(node_id: str) -> Any:
        module_id, instance_id = _node_ids(node_id)
        if ctx.registry is None:
            raise VadeError("NOT_FOUND", "registry is not available")
        record = ctx.registry.get(module_id, instance_id)
        if record is None:
            raise VadeError("NOT_FOUND", "unknown node")
        return record

    def _impact(record: Any, *, changes: Mapping[str, Any]) -> dict[str, Any]:
        bindings = [b for b in (ctx.registry.tools().values() if ctx.registry else [])
                    if b.module_id == record.module_id and b.instance_id == record.instance_id]
        names = sorted(b.spec.name for b in bindings)
        affected = ctx.sessions_provider() if ctx.sessions_provider else 0
        return {"tool_count": len(names), "tool_names": names, "sessions_affected": affected,
                "changes": dict(changes)}

    def local_device(request: Request, session: Any) -> bool:
        # Mode alone includes a loopback CLI. Even a genuine device token
        # carried in a cookie is not an explicit native bearer.
        return bool(request.url.scheme == "https" and session.mode == "device"
                    and session.device_id and ctx.devices.is_active(session.device_id)
                    and not request.headers.getlist("cookie")
                    and len(request.headers.getlist("authorization")) == 1
                    and request.headers["authorization"].lower().startswith("bearer "))

    async def list_local_modules(request: Request) -> Response:
        session = guard(request)
        view = session if local_device(request, session) else None
        manager = ctx.local_modules
        rows = [manager.preview(name, view) for name in manager.items] if manager else []
        return JSONResponse({"items": rows}, headers={"Cache-Control": "no-store"})

    async def install_local_module(request: Request) -> Response:
        session = guard(request)
        target = {}
        try:
            if not local_device(request, session):
                raise VadeError("PERMISSION_DENIED", "a registered device bearer over TLS is required")
            types = request.headers.getlist("content-type")
            if request.query_params or len(types) != 1 or types[0].split(";")[0].strip().lower() != "application/json":
                raise VadeError("INVALID_ARGUMENT", "expected a local catalogue selection")
            body = await _json(request, unique=True)
            password = body.pop("password", None)
            if (not isinstance(password, str) or not 1 <= len(password) <= 1024
                    or any(0xd800 <= ord(c) <= 0xdfff for c in password)
                    or len(password.encode("utf-8")) > 1024
                    or set(body) != {"module_id", "instance_id", "sha256"}
                    or not valid_module_id(body["module_id"]) or not valid_instance_id(body["instance_id"])
                    or not isinstance(body["sha256"], str) or len(body["sha256"]) != 64):
                raise VadeError("INVALID_ARGUMENT", "invalid local catalogue selection")
            manager = ctx.local_modules
            if not manager or body["module_id"] not in manager.items:
                raise VadeError("TOOL_CONFLICT", "local module offer is unavailable")
            selected = manager.items[body["module_id"]]
            target = {"module_id": selected["module_id"], "instance_id": selected["instance_id"]}
            try:
                await step_up(request, password, session, action="local_module.install")
            except VadeError as exc:
                if exc.code == "AUTH_FAILED":
                    raise VadeError("PERMISSION_DENIED", "administrator confirmation failed") from None
                raise
            if guard(request) is not session or not local_device(request, session):
                raise VadeError("AUTH_FAILED", "admin session changed")
            manager.submit(session, body, request.headers.getlist("if-match"))
            return JSONResponse({"state": "installing"}, status_code=202, headers={"Cache-Control": "no-store"})
        except VadeError as exc:
            ctx.write_audit(kind="local_module.install", actor=actor_of(session), status="denied",
                            code=exc.code, **target)
            raise

    async def list_nodes(request: Request) -> Response:
        session = guard(request)
        if request.query_params.getlist("governance_v1") == ["1"]:
            # One immutable registry snapshot. Do not infer operator intent
            # from an offline socket or put new keys in the frozen Node.
            records = _administrative_records()
            return JSONResponse({
                **({"governance_v2": True} if request.query_params.getlist("governance_v2") == ["1"]
                   and session.mode == "device" else {}),
                "items": [_view_for(record) for record in records],
                "disabled_ids": [record.node_id for record in records
                                 if not record.enabled and record.health.value != "rejected"],
            })
        return JSONResponse({"items": _views()})

    async def get_node(request: Request) -> Response:
        guard(request)
        # Never add an invitation fallback to _find: mutations must only
        # address a real identity, not a placeholder without a key.
        node_id = request.path_params["id"]
        record = next((r for r in _administrative_records() if r.node_id == node_id), None)
        if record is None:
            raise VadeError("NOT_FOUND", "unknown node")
        return JSONResponse(_view_for(record))

    async def preview_node(request: Request) -> Response:
        session = guard(request)
        if session.mode != "device":
            raise VadeError("READ_ONLY_SESSION", "module control previews require a device session")
        return JSONResponse(node_preview(ctx, _find(request.path_params["id"])),
                            headers={"Cache-Control": "no-store"})

    async def patch_node(request: Request) -> Response:
        session = guard(request)
        record = _find(request.path_params["id"])
        body = await _json(request)
        unknown = set(body) - {"enabled", "concurrency", "risk", "label"}
        if unknown:
            raise VadeError("INVALID_ARGUMENT", f"unknown fields: {sorted(unknown)}")
        changes: dict[str, Any] = {}
        if "enabled" in body:
            if type(body["enabled"]) is not bool:
                raise VadeError("INVALID_ARGUMENT", "enabled must be a boolean")
            changes["enabled"] = body["enabled"]
        if "concurrency" in body:
            changes["concurrency"] = str(body["concurrency"])
        if "risk" in body:
            risk_map = body["risk"]
            if not isinstance(risk_map, dict):
                raise VadeError("INVALID_ARGUMENT", "risk must be an object of {tool: low|medium|high}")
            changes["risk"] = risk_map
        if "label" in body:
            changes["label"] = str(body["label"])[:64]

        impact = _impact(record, changes=changes)
        check = node_precondition(ctx, request, record)
        if check is not None and "label" in changes:
            # Layout has a separate revision and persistence boundary.
            raise VadeError("INVALID_ARGUMENT", "use the versioned layout editor for labels")
        await ctx.registry_api.patch_governance(record.module_id, record.instance_id, changes, guard=check)
        if "label" in changes:
            # L1 alias. Merge into the existing layout row instead of replacing
            # it: the old one-line replacement dropped x/y and group_id, so
            # renaming a node teleported it back to the origin.
            existing = next((n for n in ctx._layout.get("nodes", [])
                             if isinstance(n, dict) and n.get("id") == record.node_id), None)
            entry = dict(existing) if existing else {"id": record.node_id}
            entry["label"] = changes["label"]
            ctx.set_layout({
                "rev": int(ctx._layout.get("rev", 0)) + 1,
                "nodes": [n for n in ctx._layout.get("nodes", [])
                          if isinstance(n, dict) and n.get("id") != record.node_id] + [entry],
            })
        event = ctx.write_audit(
            kind="node.updated", status="ok", code=None, actor=actor_of(session),
            module_id=record.module_id, instance_id=record.instance_id,
            method="PATCH /admin/api/nodes/{id}",
            extra={"changes": changes, "impact": impact},
        )
        # Re-read: `set_enabled` replaces the record, so the local one is stale
        # and a full view built from it would still say "online".
        current = ctx.registry.get(record.module_id, record.instance_id) if ctx.registry else record
        _publish_node(current or record, changes=changes)
        return JSONResponse({"ok": True, "impact": impact, **_audit_payload(ctx, event),
                             "id": record.node_id})

    async def revoke_node(request: Request) -> Response:
        session = guard(request)
        record = _find(request.path_params["id"])
        if ctx.registry is None:
            raise VadeError("NOT_FOUND", "registry is not available")
        closed = ctx.registry.revoke_fingerprint(
            record.fingerprint, guard=node_precondition(ctx, request, record))
        # P1-2: the registry's `_revoked` set is process memory only, so on its
        # own this revoke is forgotten at the next start and the same key
        # handshakes again with the same (still whitelisted) entry. Unbind the
        # whitelist record too — that write is what survives the restart. Its
        # `on_revoke` callback is the App's, which also closes sockets that
        # never registered and drops the blob tokens minted for them.
        unbound: tuple[str, ...] = ()
        whitelist = getattr(ctx, "whitelist", None)
        if whitelist is not None:
            unbound = tuple(whitelist.revoke(record.fingerprint))
        event = ctx.write_audit(
            kind="node.revoked", status="ok", code=None, actor=actor_of(session),
            module_id=record.module_id, instance_id=record.instance_id,
            method="POST /admin/api/nodes/{id}/revoke",
            extra={"connections_closed": len(closed), "unbound": list(unbound)},
        )
        for removed_id in sorted({record.node_id, *unbound}):
            ctx.stream.publish("node.remove", {"id": removed_id})
        return JSONResponse({"ok": True, "connections_closed": len(closed),
                             "unbound": list(unbound),
                             **_audit_payload(ctx, event)})

    async def disconnect_node(request: Request) -> Response:
        session = guard(request)
        record = _find(request.path_params["id"])
        await ctx.registry_api.disconnect(record.module_id, record.instance_id,
                                          guard=node_precondition(ctx, request, record))
        event = ctx.write_audit(
            kind="node.disconnected", status="ok", code=None, actor=actor_of(session),
            module_id=record.module_id, instance_id=record.instance_id,
            method="POST /admin/api/nodes/{id}/disconnect", extra={},
        )
        return JSONResponse({"ok": True, **_audit_payload(ctx, event)})

    # ------------------------------------------------------------------ invites
    async def list_invites(request: Request) -> Response:
        session = guard(request)
        if session.mode != "device":
            raise VadeError("READ_ONLY_SESSION", "invitation management requires a device session")
        if ctx.pairing is None:
            raise VadeError("UNSUPPORTED", "pairing store is not available")
        items = await asyncio.to_thread(ctx.pairing.admin_invitations)
        return JSONResponse({"items": items}, headers={"Cache-Control": "no-store"})

    async def create_invite(request: Request) -> Response:
        session = guard(request)
        if ctx.pairing is None:
            raise VadeError("UNSUPPORTED", "pairing store is not available")
        body = await _json(request, required=False)
        purpose = body.get("purpose", "module")
        module_id = body.get("module_id")
        instance_id = body.get("instance_id")
        ttl = body.get("ttl", 600)
        if ("instance_id" in body and (purpose != "module" or not valid_instance_id(instance_id))
                or set(body) - {"purpose", "module_id", "instance_id", "ttl"}):
            raise VadeError("INVALID_ARGUMENT", "invalid invite fields or instance_id")
        if purpose not in ("module", "browser") or type(ttl) is not int or not 0 < ttl <= 86400:
            raise VadeError("INVALID_ARGUMENT", "invalid invite purpose or ttl")
        if purpose == "module":
            if not valid_module_id(module_id):
                raise VadeError("INVALID_ARGUMENT", "purpose=module requires a valid module_id")
            # Older admin clients submit 600 explicitly. Preserve them while
            # reporting the actual, shorter lifetime of a module invitation.
            ttl = min(ttl, TTL_DEFAULT)
        # One code, one purpose: a shared code would leak both module identity
        # and browser session at once (31 §T4).
        invite_id, code, expires_at = await run_argon2(
            ctx.pairing.create_admin_invitation, Purpose(purpose),
            module_id=module_id if purpose == "module" else None, instance_id=instance_id, ttl=ttl)
        node_id = f"{module_id}#{instance_id or 'pending'}" if purpose == "module" else None
        ctx.write_audit(kind="invite.created", status="ok", code=None, actor=actor_of(session),
                        extra={"purpose": purpose, "invite_id": invite_id, "node_id": node_id})
        # Plaintext only here; the store keeps `argon2id(normalize(code))`.
        return JSONResponse({
            "invite_id": invite_id, "pair_code": code, "purpose": purpose,
            "node_id": node_id, "expires_at": expires_at,
            "qr_payload": f"vade://pair?c={code}&p={purpose}",
        })

    async def delete_invite(request: Request) -> Response:
        session = guard(request)
        invite_id = request.path_params["id"]
        if ctx.pairing is None:
            raise VadeError("NOT_FOUND", "unknown invite")
        if not await asyncio.to_thread(ctx.pairing.revoke_admin_invitation, invite_id):
            raise VadeError("NOT_FOUND", "invite is no longer active")
        ctx.write_audit(kind="invite.revoked", status="ok", code=None, actor=actor_of(session),
                        extra={"invite_id": invite_id})
        return JSONResponse({"ok": True})

    # -------------------------------------------------------------------- audit
    async def query_audit(request: Request) -> Response:
        guard(request)
        if ctx.audit is None:
            return JSONResponse({"items": [], "next_cursor": None})
        from ..audit.reader import AuditReader

        params = request.query_params
        reader = AuditReader(ctx.audit.path)
        result = reader.query(
            from_ts=_num(params.get("from")),
            to_ts=_num(params.get("to")),
            module_id=params.get("module_id"), kind=params.get("kind"),
            turn_id=params.get("turn_id"),
            limit=int(_num(params.get("limit")) or 100), cursor=params.get("cursor"),
        )
        return JSONResponse(result)

    # ------------------------------------------------------------------- config
    def _default_model_options(session: Any) -> dict[str, Any]:
        # Never take IDs from another data-plane target. This is the exact
        # resolver used when a turn dequeues, and catalog() does no network I/O.
        resolver = getattr(ctx._app, "models", None)
        available = (
            ctx.app_config is not None and getattr(resolver, "config", None) is ctx.app_config
            and callable(getattr(resolver, "catalog", None))
            and callable(getattr(resolver, "default_changed", None))
        )
        choices = [""]
        if available:
            # IDs originate in provider metadata, not in our own schema.
            # Don't offer malformed names or values the config loader would
            # reject as literal credentials on the next start.
            choices.extend(
                entry.id for entry in resolver.catalog().available()
                if entry.id.isprintable() and entry.id == entry.id.strip()
                and not entry.id.endswith("/") and not looks_like_secret_value(entry.id)
                and not looks_like_secret_value(entry.model)
            )
        current = ctx.live_value("llm.default_model", "")
        source = ctx.source_of("llm.default_model")
        # This validator is scoped to this Core + this item. A registry
        # heartbeat or an unrelated config write must not lose an edit. The
        # selected ID is separately revalidated against the *live* catalog.
        digest = hashlib.sha256(json.dumps(
            [ctx.identity.public_b64(), "llm.default_model", current, source]
        ).encode()).hexdigest()
        return {
            "values": choices,
            "writable": available and session.mode == "device" and source not in {"env", "cli"},
            "etag": f'"model-v1-{digest[:32]}"',
        }

    def _injection_options(session: Any) -> dict[str, Any]:
        source = ctx.source_of(MEMORY_INJECT)
        current = ctx.live_value(MEMORY_INJECT, schema_leaf(MEMORY_INJECT)["default"])
        digest = hashlib.sha256(json.dumps([
            ctx.identity.public_b64(), ctx._injection_revision, MEMORY_INJECT, current, source,
        ]).encode()).hexdigest()
        return {
            "etag": f'"inject-v1-{digest[:32]}"',
            "writable": session.mode == "device" and source not in {"env", "cli"},
            "min": MEMORY_INJECT_RANGE[0], "max": MEMORY_INJECT_RANGE[1],
        }

    def _policy_version(session: Any, key: str) -> dict[str, Any]:
        source = ctx.source_of(key)
        current = ctx.live_value(key, schema_leaf(key)["default"])
        stamp = ctx._limit_revisions.setdefault(key, secrets.token_hex(16))
        digest = hashlib.sha256(json.dumps([
            ctx.identity.public_b64(), stamp, key, current, source,
        ]).encode()).hexdigest()
        return {
            "etag": f'"limit-v1-{digest[:32]}"',
            "writable": session.mode == "device" and source not in {"env", "cli"},
        }

    def _limit_options(session: Any, key: str) -> dict[str, Any]:
        low, high = LIMIT_EDITOR[key]
        return {"min": low, "max": high, **_policy_version(session, key)}

    def _compaction_options(session: Any, key: str) -> dict[str, Any]:
        # A draft of either ratio depends on the other ratio. Pin all three
        # controls to this Core + group + key; unrelated edits do not conflict.
        enabled = ctx.live_value("compaction.enabled", True) is True
        values = [(k, ctx.live_value(k, schema_leaf(k)["default"]), ctx.source_of(k))
                  for k in COMPACTION_EDITOR]
        digest = hashlib.sha256(json.dumps([
            ctx.identity.public_b64(), ctx._compaction_revision, key, enabled, values,
        ], allow_nan=False).encode()).hexdigest()
        return {
            "etag": f'"compact-v1-{digest[:32]}"',
            "writable": (enabled and session.mode == "device"
                         and ctx.source_of(key) not in {"env", "cli"}),
        }

    def _config_items(session: Any) -> list[dict[str, Any]]:
        """One row per whitelisted key: live value, origin, and honest mode.

        `value`/`source` come from the loaded config (`ctx.app_config`), not from
        a copy of the defaults: the page exists to answer 改了 toml 为什么没生效,
        and echoing the schema default for every key answered nothing.
        """
        items = []
        for key in CONFIG_ITEMS:
            leaf = schema_leaf(key)
            default = leaf.get("default")
            # A real loaded Config already contains the C-18 defaults. If a
            # partial config omits a restart leaf, do not invent its value.
            if key in RESTART_DISPLAY:
                loaded, source = ctx.restart_snapshot(key, default)
                value = _restart_value(key, loaded, leaf)
                default = _restart_value(key, default, leaf)
            else:
                value, source = ctx.live_value(key, default), ctx.source_of(key)
            item: dict[str, Any] = {
                "key": key,
                "value": value,
                "default": default,
                "source": source,
                "mode": item_mode(key),
            }
            if key in RESTART_INSPECTION:
                item["writable"] = False
            if "minimum" in leaf:
                item["min"] = leaf["minimum"]
            if "maximum" in leaf:
                item["max"] = leaf["maximum"]
            if "enum" in leaf:
                item["values"] = list(leaf["enum"])
            if key in EVOLVE_CONTROLS:
                item.update(_policy_version(session, key))
            if key == "evolve.nudge_interval":
                # The frozen loader accepts historic values >=1. The policy
                # editor is narrower by design (§7.9.1) and matches Memory.
                item.update(min=5, max=50)
            if key in LIMIT_EDITOR:
                item.update(_limit_options(session, key))
            if key == MEMORY_INJECT:
                item.update(_injection_options(session))
            if key in COMPACTION_EDITOR:
                item.update(_compaction_options(session, key))
            if key == "llm.default_model":
                item.update(_default_model_options(session))
            items.append(item)
        return items

    async def get_config(request: Request) -> Response:
        session = guard(request)
        return JSONResponse({"items": _config_items(session)})

    async def put_config(request: Request) -> Response:
        session = guard(request)
        body = await _json(request)
        key = str(body.get("key") or "")
        if key not in CONFIG_ITEMS:
            # Refusing here is what keeps a bad key out of overrides.json: the
            # loader treats an unknown key there as a fatal startup error, so a
            # 400 now is the difference between a rejected write and a core that
            # cannot boot again.
            raise VadeError("UNKNOWN_CONFIG_KEY", f"unknown config key {key!r}")
        if key in RESTART_INSPECTION:
            raise VadeError("PERMISSION_DENIED", "this setting is read-only; configure it at startup")
        leaf = schema_leaf(key)
        value = _coerce_item(key, leaf, body.get("value"))
        if key in LIMIT_EDITOR:
            options = _limit_options(session, key)
            if not options["writable"]:
                raise VadeError("PERMISSION_DENIED", "limit is managed outside this device session")
            supplied = request.headers.getlist("if-match")
            # The previously shipped budget editor had no validators. Keep
            # that one field usable on older clients, but honor every tag supplied.
            legacy = key == "evolve.daily_token_budget" and not supplied
            if not legacy and supplied != [options["etag"]]:
                raise VadeError("TOOL_CONFLICT", "refresh this limit before saving")
            if not options["min"] <= value <= options["max"]:
                raise VadeError("INVALID_ARGUMENT", f"{key} is outside its policy range")
        if key == MEMORY_INJECT:
            options = _injection_options(session)
            if not options["writable"]:
                raise VadeError("PERMISSION_DENIED", "memory policy is managed outside this session")
            if request.headers.getlist("if-match") != [options["etag"]]:
                raise VadeError("TOOL_CONFLICT", "refresh the injection policy before saving")
            if not options["min"] <= value <= options["max"]:
                raise VadeError("INVALID_ARGUMENT", "injection limit must be 600 to 20000 characters")
        if key in COMPACTION_EDITOR:
            options = _compaction_options(session, key)
            if not options["writable"]:
                raise VadeError("PERMISSION_DENIED", "compaction is disabled or externally managed")
            if request.headers.getlist("if-match") != [options["etag"]]:
                raise VadeError("TOOL_CONFLICT", "refresh the compaction policy before saving")
            low, high = COMPACTION_EDITOR[key]
            if not low <= value <= high:
                raise VadeError("INVALID_ARGUMENT", f"{key} must be between {low} and {high}")
            ratios = {k: ctx.live_value(k, schema_leaf(k)["default"]) for k in COMPACTION_EDITOR}
            ratios[key] = value
            if not valid_compaction_ratios(ratios["compaction.threshold"], ratios["compaction.target_ratio"]):
                raise VadeError("INVALID_ARGUMENT", "target_ratio must be lower than threshold")
        if key in EVOLVE_CONTROLS:
            options = _policy_version(session, key)
            if not options["writable"]:
                raise VadeError("PERMISSION_DENIED", "evolve policy is managed outside this session")
            supplied = request.headers.getlist("if-match")
            if supplied and supplied != [options["etag"]]:
                raise VadeError("TOOL_CONFLICT", "refresh the evolve policy before saving")
            if key == "evolve.nudge_interval" and not 5 <= value <= 50:
                raise VadeError("INVALID_ARGUMENT", "review interval must be 5 to 50 turns")
        if key == "llm.default_model":
            options = _default_model_options(session)
            if not options["writable"]:
                raise VadeError("PERMISSION_DENIED", "the global default is managed outside this session")
            if request.headers.getlist("if-match") != [options["etag"]]:
                raise VadeError("TOOL_CONFLICT", "refresh this Core's default model before saving")
            if value not in options["values"]:
                raise VadeError("INVALID_ARGUMENT", "choose an available model or clear the default")
        old = ctx.live_value(key, leaf.get("default"))
        danger = _danger(key, value, old)
        if danger and body.get("confirm") is not True:
            raise VadeError("CONFIRM_REQUIRED", f"{key}={value!r} needs confirm:true ({danger})")
        # Nested, always: `set_dotted` turns `a.b.c` into {"a": {"b": {"c": …}}}
        # because a flat dotted key is an unknown *section* to `load_config()`.
        pending_restart = key in RESTART_LEGACY_WRITES
        fallback = None
        if pending_restart and not isinstance(ctx.app_config, Config):
            loaded, source = ctx.restart_snapshot(key, leaf.get("default"))
            fallback = (_restart_value(key, loaded, leaf), source)
        previous = ctx._config_overrides
        # Deep enough that the revert below really restores nested tables, and
        # cheap because every value here is already JSON-native.
        updated = json.loads(json.dumps(previous)) if previous else {}
        set_dotted(updated, key, value)
        ctx._config_overrides = updated
        try:
            ctx._save_overrides()
        except OSError as exc:
            ctx._config_overrides = previous
            raise VadeError("INTERNAL", f"cannot persist {key}: {exc}") from None
        if pending_restart:
            # Older clients can still write the durable override for next
            # startup; do not change the loaded value or its provenance.
            if fallback is not None:
                ctx._restart_fallback.setdefault(key, fallback)
        else:
            ctx.set_live(key, value)
        if key in LIMIT_EDITOR or key in EVOLVE_CONTROLS:
            ctx._limit_revisions[key] = secrets.token_hex(16)
        if key == MEMORY_INJECT:
            ctx._injection_revision = secrets.token_hex(16)
        if key in COMPACTION_EDITOR:
            ctx._compaction_revision = secrets.token_hex(16)
        mode = item_mode(key)
        pending: list[asyncio.Task[Any]] = []
        applied = bool(mode == "hot" and ctx.apply_hot(key, value, pending=pending))
        if pending:
            # A notification has no peer acknowledgement (RFC-0018). Only
            # claim live dispatch after every selected socket accepted it.
            pushed = await asyncio.gather(*pending, return_exceptions=True)
            wire_key = "evolve_enabled" if key == "evolve.enabled" else "nudge_interval"
            applied = applied and all(isinstance(keys, frozenset) and wire_key in keys for keys in pushed)
        delivery = {}
        if key in MODULE_LIMITS:
            try:
                applied = applied and await dispatch_limit(ctx._app, key, value)
            except Exception:
                # The override is durable. Do not misreport sending it, expose
                # peer data, retry stale values or fail the saved write.
                applied = False
            delivery["delivery"] = "sent_unconfirmed" if applied else "not_sent"
        event = ctx.write_audit(
            kind="config.changed", status="ok", code=None, actor=actor_of(session),
            method="PUT /admin/api/config",
            extra={"key": key, "old": old, "new": value, "mode": mode, "applied": applied,
                   "source": "overrides", **delivery},
        )
        return JSONResponse({
            **delivery,
            "applied": applied,
            "needs_restart": not applied,
            **_audit_payload(ctx, event),
        })

    async def config_usage(request: Request) -> Response:
        guard(request)
        day = time.strftime("%Y-%m-%d", time.gmtime())
        # One aggregate SELECT against *today's* table, off the event loop, with
        # a 60 s cache. The old body paged through every retained day table
        # (30 by default) with no `await` anywhere: 26.9 s of a frozen loop on
        # 200k rows, reachable by any read-only browser session.
        from ..audit.reader import AuditReadError

        tokens = 0
        unavailable = False
        try:
            tokens = await ctx.usage_tokens_today(day)
        except AuditReadError as exc:
            # A read failure is not "no calls yet". The counter keeps its shape
            # (`tokens_used` stays an integer for the UI) but the flag says the
            # number is meaningless — previously a corrupt/locked audit.db was
            # reported as 0 with nothing to distinguish it, so the budget looked
            # untouched and could never fire (review P2-1).
            unavailable = True
            log.error(
                "usage read failed (day=%s): %s", day, exc,
                extra={"code": None, "msg": "audit_unavailable"},
            )
        body: dict[str, Any] = {
            "day": day, "tokens_used": tokens,
            "tokens_budget": ctx.live_value("evolve.daily_token_budget", 0),
            "reviews_today": 0, "proposals_today": 0,
        }
        if unavailable:
            body["tokens_unavailable"] = True
        return JSONResponse(body)

    # ------------------------------------------------------------------- layout
    async def get_layout(request: Request) -> Response:
        guard(request)
        return JSONResponse(public_layout(ctx._layout))

    async def patch_layout(request: Request) -> Response:
        session = guard(request)
        body = await _json(request)
        rev = body.get("rev")
        current_rev = int(ctx._layout.get("rev", 0))
        if rev is not None:
            try:
                provided_rev = int(rev)
            except (TypeError, ValueError):
                raise VadeError("INVALID_ARGUMENT", "rev must be an integer") from None
            if provided_rev != current_rev:
                # design §7.6: rev mismatch is a CONFLICT (409), and the caller
                # is told the server's current rev so it can refresh instead of
                # silently overwriting the other device's layout.
                raise VadeError(
                    "TOOL_CONFLICT",
                    f"layout revision conflict: current rev is {current_rev}",
                )
        nodes = body.get("nodes")
        if not isinstance(nodes, list):
            raise VadeError("INVALID_ARGUMENT", "nodes must be a list")
        clean = []
        for node in nodes[:2000]:
            if not isinstance(node, dict) or "id" not in node:
                continue
            clean.append({
                "id": str(node["id"]), "x": float(node.get("x") or 0), "y": float(node.get("y") or 0),
                "label": (str(node["label"])[:64] if node.get("label") else None),
                "group_id": node.get("group_id"),
            })
        ctx.set_layout({"rev": int(ctx._layout.get("rev", 0)) + 1, "nodes": clean})
        # L1 layout changes (including labels) are deliberately NOT audited:
        # aliasing a node would otherwise flood the audit table (31 §T4).
        return JSONResponse(ctx._layout)

    async def layout_auto(request: Request) -> Response:
        guard(request)
        views = _views()
        count = max(len(views), 1)
        nodes = []
        for index, view in enumerate(views):
            angle = 2 * 3.141592653589793 * index / count
            nodes.append({"id": view["id"], "x": round(600 + 260 * __import__("math").cos(angle), 2),
                          "y": round(360 + 260 * __import__("math").sin(angle), 2),
                          "label": view["label"], "group_id": None})
        ctx.set_layout({"rev": int(ctx._layout.get("rev", 0)) + 1, "nodes": nodes})
        return JSONResponse(ctx._layout)

    # ------------------------------------------------------------------ health
    async def health(request: Request) -> Response:
        if _loopback(request):
            return JSONResponse({
                "ok": True, "version": ctx.version, "e2e_enabled": ctx.e2e_enabled,
                # The audit chain's own counters. `write_audit` only sees the
                # synchronous failures; in production (`sync=False`) the rows
                # die on the flusher thread, where nothing but this endpoint and
                # the log can see them (review P1-3).
                "audit": _audit_health(ctx),
            })
        # Remote: alive is all a probe needs; the version is a fingerprinting gift.
        return JSONResponse({"ok": True})

    async def stream(request: Request) -> Response:
        session = guard(request)
        last = request.headers.get("last-event-id")
        _ensure_status_listener()

        async def generator():
            # Authentication at open is not a perpetual read grant. Check
            # before each queued event, replay and heartbeat. Even an idle
            # connection ends at the next ping after revocation or expiry.
            async with aclosing(ctx.stream.events(last)) as source:
                async for chunk in source:
                    if ctx.sessions.resolve(session.token) is not session:
                        return
                    yield chunk

        return StreamingResponse(generator(), media_type="text/event-stream", headers={
            "Cache-Control": "no-store", "X-Accel-Buffering": "no", "Connection": "keep-alive",
        })

    async def login_page(request: Request) -> Response:
        dist = Path(static_dist) if static_dist else None
        if dist and (dist / "index.html").is_file():
            html = (dist / "index.html").read_text(encoding="utf-8")
            # The same document goes from first-run setup to hash-routed login.
            # Only a direct, trusted local navigation may receive the public
            # admin identity. Locked setup, remote clients and static assets
            # must not acquire an identity channel (FR-9.59).
            host = request.headers.get("host")
            fp8 = ctx.identity.fp8
            if (request.scope.get("scheme") == "https"
                    and host == ctx.config.admin_host and host in ctx.config.allowed_hosts
                    and _loopback(request)
                    and request.headers.get("origin") in (None, f"https://{host}")
                    and request.headers.get("sec-fetch-site") in {"same-origin", "none"}
                    and re.fullmatch(r"[0-9a-f]{16}", fp8)
                    and html.count("</head>") == 1 and "vade-fp8" not in html):
                tag = f'<meta name="vade-fp8" content="{fp8}" />'
                html = html.replace("</head>", f"{tag}\n  </head>", 1)
            return Response(html, media_type="text/html")
        return JSONResponse({
            "login": "POST /admin/api/login", "setup_required": not ctx.setup.initialized(),
            "fp8": ctx.identity.fp8 if _loopback(request) else None,
        })

    # ---------------------------------------------------------------- approvals
    async def decide_approval(request: Request) -> Response:
        session = guard(request)
        if ctx.approvals is None:
            raise VadeError("UNSUPPORTED", "approval channel is not installed")
        body = await _json(request)
        actor_kind = "device_key" if session.mode == "device" else "browser_session"
        try:
            ok, resolved = await ctx.approvals.decide(
                str(body.get("request_id") or ""), str(body.get("decision") or "deny"),
                str(body.get("scope") or "once"), actor_of(session), actor_kind=actor_kind,
            )
        except VadeError as exc:
            if exc.code == "INVALID_ARGUMENT" and "already resolved" in exc.message:
                return _error(exc, status=409)
            raise
        return JSONResponse({"ok": ok, **resolved})

    routes.extend([
        Route("/admin/setup", get_setup, methods=["GET"]),
        Route("/admin/setup/unlock", post_setup_unlock, methods=["POST"]),
        Route("/admin/setup", post_setup, methods=["POST"]),
        Route("/admin/bind/info", bind_info, methods=["GET", "POST"]),
        Route("/admin/bind", bind, methods=["POST"]),
        Route("/admin/api/health", health, methods=["GET"]),
        Route("/admin/api/login/challenge", login_challenge, methods=["POST"]),
        Route("/admin/api/login", login, methods=["POST"]),
        Route("/admin/api/token/refresh", token_refresh, methods=["POST"]),
        Route("/admin/api/session/csrf", browser_csrf, methods=["GET"]),
        Route("/admin/api/logout", logout, methods=["POST"]),
        Route("/admin/api/logout-all", logout_all, methods=["POST"]),
        Route("/admin/api/password", change_password, methods=["POST"]),
        Route("/admin/api/devices", list_devices, methods=["GET"]),
        Route("/admin/api/devices", add_device, methods=["POST"]),
        Route("/admin/api/devices/{id}/revoke", revoke_device, methods=["POST"]),
        Route("/admin/api/devices/ticket", device_ticket, methods=["POST"]),
        Route("/admin/api/local-modules", list_local_modules, methods=["GET"]),
        Route("/admin/api/local-modules/install", install_local_module, methods=["POST"]),
        Route("/admin/api/nodes", list_nodes, methods=["GET"]),
        Route("/admin/api/nodes/{id}", get_node, methods=["GET"]),
        Route("/admin/api/nodes/{id}/governance", preview_node, methods=["GET"]),
        Route("/admin/api/nodes/{id}", patch_node, methods=["PATCH"]),
        Route("/admin/api/nodes/{id}/revoke", revoke_node, methods=["POST"]),
        Route("/admin/api/nodes/{id}/disconnect", disconnect_node, methods=["POST"]),
        Route("/admin/api/invites", list_invites, methods=["GET"]),
        Route("/admin/api/invites", create_invite, methods=["POST"]),
        Route("/admin/api/invites/{id}", delete_invite, methods=["DELETE"]),
        Route("/admin/api/audit", query_audit, methods=["GET"]),
        Route("/admin/api/approvals/decide", decide_approval, methods=["POST"]),
        Route("/admin/api/config", get_config, methods=["GET"]),
        Route("/admin/api/config", put_config, methods=["PUT"]),
        Route("/admin/api/config/usage", config_usage, methods=["GET"]),
        Route("/admin/api/layout", get_layout, methods=["GET"]),
        Route("/admin/api/layout", patch_layout, methods=["PATCH"]),
        Route("/admin/api/layout/auto", layout_auto, methods=["POST"]),
    ])
    # Skills are C5b, implemented in `admin/skills.py`; they sit here rather
    # than in the 501 block below so every schema shape resolves to a handler.
    routes.extend(skill_routes(ctx, guard, _json, step_up))
    routes.extend([
        Route("/admin/api/stream", stream, methods=["GET"]),
        Route("/login", login_page, methods=["GET"]),
        Route("/", login_page, methods=["GET"]),
    ])
    # Memory is C5b's management surface over C3's `MemoryPort`; the adapter
    # forwards to the module's `memory/admin_*` private RPCs (C-16). It sits
    # here rather than in a 501 block so every schema shape resolves to a
    # handler; a missing component still answers UNSUPPORTED from `_port`.
    routes.extend(memory_routes(ctx, guard, _json))

    starlette_app = Starlette(routes=routes)
    # The SPA's JS/CSS live under `/assets`; serving only `index.html` gives an
    # empty `#root`. Mount the prebuilt bundle next to the HTML.
    if static_dist and (Path(static_dist) / "index.html").is_file():
        from .static import mount_static

        mount_static(starlette_app, static_dist)
    # Health flips (heartbeat restored / disconnected / stale) have no HTTP
    # request behind them; bind the registry listener at app construction too,
    # so an SSE client that was already connected gets them.
    _ensure_status_listener()

    def on_vade_error(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, VadeError)
        return _error(exc)

    def on_http_error(request: Request, exc: Exception) -> Response:
        from starlette.exceptions import HTTPException as StarletteHTTPException

        assert isinstance(exc, StarletteHTTPException)
        code = "NOT_FOUND" if exc.status_code == 404 else "INVALID_ARGUMENT"
        return JSONResponse({"code": code, "message": str(exc.detail)[:300]},
                            status_code=exc.status_code)

    def on_unhandled(request: Request, exc: Exception) -> Response:
        # Never echo internals: the message could contain a path or a DSN.
        return JSONResponse({"code": "INTERNAL", "message": "internal error"}, status_code=500)

    from starlette.exceptions import HTTPException as StarletteHTTPException

    starlette_app.add_exception_handler(VadeError, on_vade_error)
    starlette_app.add_exception_handler(StarletteHTTPException, on_http_error)
    starlette_app.add_exception_handler(Exception, on_unhandled)
    return GuardedApp(starlette_app, ctx)


def _num(value: str | None) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        raise VadeError("INVALID_ARGUMENT", f"{value!r} is not a number") from None


def _coerce_item(key: str, leaf: Mapping[str, Any], value: Any) -> Any:
    """Validate against the *schema leaf* (type/bounds/enum), not a local copy.

    Every bound here is the contract's: `policy.approval_timeout_s` is 5..3600
    because the schema says so, and the old table's 10..600 silently rejected
    legal values while accepting none that the loader would.
    """
    declared = leaf.get("type")
    types = declared if isinstance(declared, list) else [declared] if declared else []
    if "boolean" in types:
        if not isinstance(value, bool):
            raise VadeError("INVALID_ARGUMENT", f"{key} must be a boolean")
    elif "integer" in types:
        if isinstance(value, bool) or not isinstance(value, int):
            raise VadeError("INVALID_ARGUMENT", f"{key} must be an integer")
    elif "number" in types:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise VadeError("INVALID_ARGUMENT", f"{key} must be a number")
    elif "string" in types:
        if not isinstance(value, str):
            raise VadeError("INVALID_ARGUMENT", f"{key} must be a string")
        choices = leaf.get("enum")
        if choices is not None and value not in choices:
            raise VadeError("INVALID_ARGUMENT", f"{key} must be one of {list(choices)}")
    minimum, maximum = leaf.get("minimum"), leaf.get("maximum")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if minimum is not None and value < minimum:
            raise VadeError("INVALID_ARGUMENT", f"{key} must be >= {minimum}")
        if maximum is not None and value > maximum:
            raise VadeError("INVALID_ARGUMENT", f"{key} must be <= {maximum}")
    return value


def _danger(key: str, value: Any, old: Any) -> str | None:
    """Confirm gate for the three changes that cost money or stop learning.

    Only fires when the value actually changes. `evolve.enabled` defaults to
    False (schema), so re-saving `false` is not "turning evolution off" and must
    not demand a confirm the caller has no reason to give.
    """
    if value == old:
        return None
    rule = CONFIG_ITEMS.get(key, {}).get("danger")
    if rule == "off" and value is False:
        return "turning evolution off stops new memories and proposals"
    if rule == "zero" and value == 0:
        return "zero removes the Core token cap; local module limits still apply"
    if rule == "low" and value == 5:
        return "reviewing every 5 turns is the highest frequency and may increase cost"
    return None


# ------------------------------------------------------------------ hot appliers
def _apply_default_model(ctx: "AdminContext", value: Any) -> None:
    """Dequeue reads the shared config on each turn. Invalidate cached listings too."""
    resolver = getattr(ctx._app, "models", None)
    if resolver is None or resolver.config is not ctx.app_config or resolver.config.get("llm.default_model") != value:
        raise VadeError("UNSUPPORTED", "no live model resolver for this config")
    resolver.default_changed()


def _apply_log_level(ctx: "AdminContext", value: Any) -> None:
    """`core.log_level`: change the live root logger level.

    `App.startup()` calls `setup_logging(level)` once, so before this the key was
    "hot" only in the schema — the process kept logging at the old level until a
    restart, which the page never said.
    """
    numeric = getattr(logging, str(value).upper(), None)
    if not isinstance(numeric, int):
        raise VadeError("INVALID_ARGUMENT", f"not a log level: {value!r}")
    logging.getLogger().setLevel(numeric)
    for handler in logging.getLogger().handlers:
        handler.setLevel(numeric)


def _apply_approval_timeout(ctx: "AdminContext", value: Any) -> None:
    """`policy.approval_timeout_s`: the next approval waits the new number.

    `ApprovalManager` reads `self.timeout_s` when it mints a request
    (`deadline = now + timeout_s`), so writing the attribute is the hot path.
    Resolved through `app.approvals` at call time: `admin` installs before
    `policy` (alphabetical), and `bind_ports()` may already have captured None.
    """
    manager = getattr(ctx._app, "approvals", None) if ctx._app is not None else None
    if manager is None:
        manager = ctx.approvals
    if manager is None:
        raise VadeError("UNSUPPORTED", "the approval channel is not installed in this core")
    manager.timeout_s = float(value)


def _apply_memory_injection(ctx: AdminContext, value: int) -> None:
    """Only the local prompt ceiling changes; no module config RPC or write."""
    from ..loop.context import ContextBuilder

    config = getattr(ctx._app, "config", None)
    engine = getattr(ctx._app, "loop", None)
    builder = getattr(engine, "context", None)
    # The lazy wrapper can exist even in builds missing the adapter.
    # This proves the local consumer, not that a remote node is online.
    ports = (getattr(engine, "memory", None), getattr(ctx._app, "memory_port", None))
    if (config is None or config is not ctx.app_config or config.get(MEMORY_INJECT) != value
            or not isinstance(builder, ContextBuilder)
            or not all(callable(getattr(port, "read_session", None)) for port in ports)):
        raise VadeError("UNSUPPORTED", "no active session memory prompt consumer")
    builder.apply_memory_limit(value)


def _apply_catalog_limit(ctx: AdminContext, value: int) -> None:
    from ..skill.loader import SkillLoader

    config = getattr(ctx._app, "config", None)
    loader = getattr(ctx._app, "skill_loader", None)
    if (config is None or config is not ctx.app_config or config.get(CATALOG_LIMIT) != value
            or not isinstance(loader, SkillLoader)):
        raise VadeError("UNSUPPORTED", "no active skill catalog")
    # Legacy render and the layered catalog both consult this field per turn.
    loader.l0_token_budget = value


def _module_limit_source(key: str) -> Callable[[AdminContext, Any], None]:
    def require_source(ctx: AdminContext, value: Any) -> None:
        config = getattr(ctx._app, "config", None)
        if config is None or config is not ctx.app_config or config.get(key) != value:
            raise VadeError("UNSUPPORTED", "no active source for this limit")

    return require_source


def _apply_compaction(ctx: AdminContext, _value: Any) -> None:
    from ..loop.context import ContextBuilder

    config = getattr(ctx._app, "config", None)
    builder = getattr(getattr(ctx._app, "loop", None), "context", None)
    if (config is None or config is not ctx.app_config or not isinstance(builder, ContextBuilder)
            or config.get("compaction.enabled") is not True):
        raise VadeError("UNSUPPORTED", "no active context fitter for this configuration")
    builder.apply_policy(**{key.split(".", 1)[1]: config.get(key) for key in COMPACTION_EDITOR})


def _apply_evolve_enabled(ctx: AdminContext, value: Any) -> None:
    bus = getattr(ctx._app, "event_bus", None)
    if bus is None:
        raise VadeError("UNSUPPORTED", "the evolve channel is not installed in this core")
    bus.set_evolve_enabled(value is True)


def _apply_nudge_interval(ctx: AdminContext, value: Any) -> None:
    config = getattr(ctx._app, "config", None)
    if config is None or config is not ctx.app_config or config.get("evolve.nudge_interval") != value:
        raise VadeError("UNSUPPORTED", "no live evolve policy source for this config")


#: Keys whose `hot` label is backed by code that changes the running process.
#: A key missing here reports `mode: "restart"` no matter what the schema says —
#: the schema describes C-18 ownership, not whether this build re-reads the
#: value. Module-owned token budgets still require a live consumer.
HOT_APPLIERS: dict[str, Callable[["AdminContext", Any], None]] = {
    **{key: _apply_compaction for key in COMPACTION_EDITOR},
    **{key: _module_limit_source(key) for key in MODULE_LIMITS},
    CATALOG_LIMIT: _apply_catalog_limit,
    MEMORY_INJECT: _apply_memory_injection,
    "core.log_level": _apply_log_level,
    "evolve.enabled": _apply_evolve_enabled,
    "evolve.nudge_interval": _apply_nudge_interval,
    "llm.default_model": _apply_default_model,
    "policy.approval_timeout_s": _apply_approval_timeout,
}


class GuardedApp:
    """Security headers + Host gate. No CORS header, ever — including OPTIONS."""

    CSP = ("default-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self' data:; "
           "frame-ancestors 'none'; base-uri 'none'")

    def __init__(self, app: ASGIApp, ctx: AdminContext) -> None:
        self.app = app
        self.ctx = ctx

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(raw=message["headers"])
                headers.setdefault("X-Content-Type-Options", "nosniff")
                headers.setdefault("Referrer-Policy", "no-referrer")
                headers.setdefault("X-Frame-Options", "DENY")
                headers.setdefault("Content-Security-Policy", self.CSP)
                headers.setdefault("Strict-Transport-Security", "max-age=31536000")
                headers.setdefault("Cache-Control", "no-store")
                if scope["path"].startswith("/admin/api/"):
                    # A JSON API must never answer with HTML, whatever the
                    # handler did; WebView injection surface (31 §T4 ⑤).
                    content_type = headers.get("content-type", "")
                    if not content_type.startswith("application/json") and not content_type.startswith("text/event-stream"):
                        headers["content-type"] = "application/json"
                message = {**message, "headers": headers.raw}
            await send(message)

        if scope["path"].startswith("/admin"):
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            host = headers.get("host")
            if host not in self.ctx.config.allowed_hosts:
                # DNS rebinding: a page on evil.example resolving to 127.0.0.1
                # still sends its own Host header.
                response = JSONResponse(
                    {"code": "ORIGIN_MISMATCH", "message": "Host is not the configured admin host"},
                    status_code=403,
                    headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"},
                )
                await response(scope, receive, send)
                return
            if _declared_too_large(headers.get("content-length")):
                # Before routing and before any handler: the pre-auth routes
                # (`/admin/bind`, `/admin/setup*`) have no session to rate-limit
                # them, so the size gate cannot wait for `_json`.
                response = JSONResponse(
                    {"code": "PAYLOAD_TOO_LARGE", "message": "request body exceeds 1 MiB"},
                    status_code=413,
                )
                await response(scope, receive, send_with_headers)
                return

        await self.app(scope, receive, send_with_headers)
