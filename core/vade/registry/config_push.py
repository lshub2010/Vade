"""RFC-0018: push a module's own runtime configuration over `module/config`.

Direction and ownership
-----------------------
The module declares what it accepts (`capabilities.config`); core only sends
keys from that declaration. There is deliberately no "guess": a key the module
never declared is dropped with an audit line, because the alternative — sending
it anyway — is exactly the dead setting RFC-0017 §3 refused to add to C-18.

Two rules are enforced here, not in the module:

* **A secret is never sent.** A key whose name looks like a credential
  (`api_key` / `token` / `secret` / `password` / `access_key` / `authorization`
  / `bearer` …) is rejected outright, and so is a value that *is* one:
  a URL with userinfo on ANY scheme (`https://u:p@host/v1`,
  `postgres://u:p@db/vade`, `redis://:pw@cache`), an auth header value
  (`Bearer …`, `Basic …`), a PEM private key (`-----BEGIN …`), or a value
  starting with a known key prefix (`sk-`, `ghp_`, `AKIA`, …). Secrets travel as
  environment-variable NAMES only (design §7.9.1 rule 4), so this payload can be
  logged and audited.
* **A value must fit the declared shape.** The subset is `type` / `enum` /
  `minimum` / `maximum` / `maxLength`; core validates before sending so a
  module never has to defend against its own configuration.

The notification has no reply. A module that dislikes a value logs it and keeps
running; a config push must never block registration or a turn.
"""

from __future__ import annotations

from typing import Any, Mapping

#: Reused, not duplicated: `core.toml` and the wire must agree on what a key
#: name or a value means, or one path accepts what the other refuses. Both
#: definitions live in `config` (the lower layer); re-exported here so existing
#: `from vade.registry.config_push import SECRET_KEY_RE` keeps working.
from ..config import SECRET_KEY_RE, is_secret_key, looks_like_secret_value

__all__ = [
    "SECRET_KEY_RE",
    "CONFIG_METHOD",
    "looks_like_secret_value",
    "filter_values",
    "revision_for",
    "build_notification",
]

CONFIG_METHOD = "module/config"


def filter_values(
    declared: Mapping[str, Any],
    configured: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """`configured` narrowed to what `declared` accepts.

    Returns `(values, rejected)` where each rejection is `(key, reason)`.
    Reasons are stable strings so the audit line is greppable:
    `secret_key`, `secret_value`, `not_declared`, `wrong_type`, `not_in_enum`,
    `below_minimum`, `above_maximum`, `too_long`.
    """
    values: dict[str, Any] = {}
    rejected: list[tuple[str, str]] = []
    for key, value in (configured or {}).items():
        if not isinstance(key, str) or not key:
            rejected.append((str(key), "bad_key"))
            continue
        if is_secret_key(key):
            # Never forwarded, even if the module declared it: the module is
            # not the authority on what a credential is.
            rejected.append((key, "secret_key"))
            continue
        spec = declared.get(key)
        if not isinstance(spec, Mapping):
            rejected.append((key, "not_declared"))
            continue
        if looks_like_secret_value(value):
            # Same reason as above, one level down: `base_url` / `endpoint` /
            # `headers` are fine key names and still must not carry
            # `postgres://u:p@db` or `Bearer ...`.
            rejected.append((key, "secret_value"))
            continue
        reason = _mismatch(spec, value)
        if reason is not None:
            rejected.append((key, reason))
            continue
        values[key] = value
    return values, rejected


def _mismatch(spec: Mapping[str, Any], value: Any) -> str | None:
    """`None` when `value` fits `spec`, else the stable reason string."""
    kind = spec.get("type")
    if kind == "string":
        if not isinstance(value, str):
            return "wrong_type"
        limit = spec.get("maxLength")
        if isinstance(limit, int) and len(value) > limit:
            return "too_long"
    elif kind == "boolean":
        if not isinstance(value, bool):
            return "wrong_type"
    elif kind in ("integer", "number"):
        # `bool` is an `int` in Python; a module asking for a number does not
        # mean `true`.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return "wrong_type"
        if kind == "integer" and not isinstance(value, int):
            return "wrong_type"
        low = spec.get("minimum")
        if isinstance(low, (int, float)) and value < low:
            return "below_minimum"
        high = spec.get("maximum")
        if isinstance(high, (int, float)) and value > high:
            return "above_maximum"
    enum = spec.get("enum")
    if isinstance(enum, list) and enum and value not in enum:
        return "not_in_enum"
    return None


def revision_for(previous: int | None, *, changed: bool = True) -> int:
    """Monotonic revision for one module instance.

    `changed=False` returns the revision already in force: a reconnect carrying
    the SAME values must not reset runtime state, and the module ignores a
    revision it has applied. `changed=True` bumps, because a module drops
    `revision <= applied` — resending an old number with new values would be
    silently ignored.
    """
    if previous is None:
        return 1
    return previous + 1 if changed else previous


def build_notification(revision: int, values: Mapping[str, Any]) -> dict[str, Any]:
    """The `module/config` frame core sends (notification: no `id`)."""
    return {
        "jsonrpc": "2.0",
        "method": CONFIG_METHOD,
        "params": {"revision": int(revision), "values": dict(values)},
    }
