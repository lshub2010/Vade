"""Configuration loading (C-18).

Priority (later overridden by earlier):  CLI > env > overrides > core.toml > defaults

* Defaults, types, ranges, `hot|restart` and owner come from
  `schema/config.schema.json` — the single source of truth. Nothing here
  hardcodes a number, so C3/C3b/M4a/M4b cannot drift from the contract.
* Unknown keys abort startup with UNKNOWN_CONFIG_KEY. A typo must never fall
  back to a default silently.
* Secrets are env-var NAMES only. A literal `sk-...` in core.toml aborts.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, MutableMapping
from urllib.parse import parse_qsl, urlsplit

from ._jsonschema import SchemaError, validate
from .errors import VadeError

__all__ = [
    "Config",
    "ConfigError",
    "load_config",
    "SCHEMA_PATH",
    "ENV_PREFIX",
    "SECRET_KEY_RE",
    "is_secret_key",
    "ARGUMENT_SECRET_KEYS",
    "is_secret_arg_key",
    "SECRET_VALUE_PREFIXES",
    "looks_like_secret_value",
]

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema" / "config.schema.json"
ENV_PREFIX = "VADE_"
ENV_NESTING = "__"

#: A key name that could carry a credential. Defined HERE, not in `config_push`,
#: so `core.toml` and the `module/config` wire share one definition: a key core
#: aborts on at startup is never a key core later forwards. Matched on the
#: normalised name so `apiKey`, `api_key`, `API-KEY` and `x-api-key` all trip.
#: `access_key` / `session_key` / `signing_key` are the AK/SK spellings cloud
#: SDKs use; `authorization` / `bearer` / `cookie` cover the header names a
#: module might mistake for a plain setting.
#: Keys that talk ABOUT tokens (a count, a budget, a limit) rather than being one.
#: `max_tokens`, `input_tokens`, `tokens_per_request`, `token_count` are ordinary
#: model parameters; treating them as credentials aborted startup and turned them
#: into dead keys. A bare `token` / `github_token` IS a credential, so a quantity
#: key must be qualified on one side or the other.
_TOKEN_UNITS = (
    "count|limit|budget|size|len|length|usage|total|max|min|per|avg|input|output|"
    "prompt|completion|context|request|requests|used|remaining"
)
_TOKEN_QUANTIFIERS = (
    "max|min|num|total|per|avg|input|output|prompt|completion|context|budget|"
    "count|used|remaining"
)
#: `<quantifier>_...token(s)` with an optional unit tail: max_tokens, max_tokens_per_request
_TOKEN_QUANTITY_PREFIX_RE = re.compile(
    rf"^(?:{_TOKEN_QUANTIFIERS})[_-](?:[a-z0-9]+[_-])*tokens?(?:[_-](?:{_TOKEN_UNITS}))*$",
    re.IGNORECASE,
)
#: `token(s)_<unit>`: tokens_per_request, token_count
_TOKEN_QUANTITY_SUFFIX_RE = re.compile(
    rf"^tokens?[_-](?:{_TOKEN_UNITS})(?:[_-](?:{_TOKEN_UNITS}))*$",
    re.IGNORECASE,
)


def _is_token_quantity(key: str) -> bool:
    return bool(
        _TOKEN_QUANTITY_PREFIX_RE.match(key) or _TOKEN_QUANTITY_SUFFIX_RE.match(key)
    )


SECRET_KEY_RE = re.compile(
    r"("
    r"api[_-]?key|apikey"
    # `token` IS a credential word (`token`, `github_token`, `webhook_token`,
    # `token_value`), but a bare substring rule also caught `max_tokens`,
    # `input_tokens`, `tokens_per_request` and `token_count` — ordinary model
    # parameters, which it then aborted at startup and turned into dead keys.
    # So: whole word or suffix, EXCEPT the quantity prefixes below.
    r"|tokens?(?![a-z])"
    r"|[a-z0-9]+[_-]tokens?(?![a-z])"
    r"|secret"
    r"|password|passwd"
    r"|credential"
    r"|private[_-]?key"
    r"|auth[_-]?key"
    r"|access[_-]?key"
    r"|secret[_-]?key"
    r"|session[_-]?key"
    r"|signing[_-]?key"
    r"|authorization"
    r"|passphrase"
    r"|signature"
    r"|bearer"
    r"|cookie"
    r"|dsn"
    r"|connection[_-]?string"
    r")",
    re.IGNORECASE,
)

#: Prefixes that make a *value* a credential rather than a setting.
SECRET_VALUE_PREFIXES = ("sk-", "sk_", "ghp_", "xoxb-", "AKIA")

#: Auth schemes whose value is a credential, not prose: `Bearer eyJ...`,
#: `Basic <base64>`. `\s` covers a tab, which is legal after the scheme.
_AUTH_SCHEME_RE = re.compile(
    r"^(?:[a-z0-9-]*authorization:\s*)?(?:bearer|basic|digest|negotiate)\s",
    re.IGNORECASE,
)

#: A PEM private key is a credential no matter which key name carries it.
#: Schemes where `user@host` is an account name, not a credential.
_USERNAME_ONLY_SCHEMES = re.compile(r"^(?:ssh|git|svn|ftp|sftp)$", re.IGNORECASE)

#: `jdbc:<subprotocol>://<rest>`: the authority is inside the path, not the netloc.
_JDBC_RE = re.compile(r"^jdbc:[a-z0-9]+:(.+)$", re.IGNORECASE)
_PEM_PREFIX = "-----BEGIN "

#: A `name: value` / `name=value` line inside a multi-line value (a YAML or env
#: blob a module stores as one string). The NAME decides, exactly as it does for
#: a dotted config key: `profile:\n  password: hunter2` is a credential no
#: matter what the value looks like.
_KEY_VALUE_LINE_RE = re.compile(r"^([a-z0-9][a-z0-9_.-]*)\s*[:=]\s*\S", re.IGNORECASE)

#: Line keys that are ordinary prose inside a template. `token: 100` and
#: `signature: 此致` appear in prompts; `is_secret_key` would call them
#: credentials, so they are exempt ON A LINE only (a config KEY named `token`
#: is still a credential).
_PROSE_LINE_KEY_RE = re.compile(r"^(?:tokens?|signature)$", re.IGNORECASE)

#: Line keys that are credential PARAMS (not config keys): `auth:`, `x-auth:`.
_LINE_AUTH_PARAM_RE = re.compile(r"^(?:x-)?auth$", re.IGNORECASE)


def is_secret_key(key: str) -> bool:
    """True when a config KEY names a credential.

    The one place both `core.toml` validation and the `module/config` filter
    ask, so a key core aborts on at startup is never a key core later forwards.
    Quantity keys (`max_tokens`, `token_count`) are explicitly not credentials.
    """
    if _is_token_quantity(key):
        return False
    return bool(SECRET_KEY_RE.search(key))


#: Argument keys that carry a credential by POSITION, not by word.
#:
#: `is_secret_key` answers a CONFIG question, so bare `auth` is deliberately
#: not a credential there: as a `core.toml` key it is `auth_mode` / `auth_url`
#: (settings), and aborting startup on `auth_*` was the bug RFC-0018 fixed.
#: A runtime ARGUMENT named `auth` / `x-auth` is still the header a request
#: carries (`headers: {auth: "Bearer ..."}`), which the value checks only catch
#: when the value is recognisably a token — an opaque one would pass.
#: `psk` and `session_id` are the same story: a pre-shared key and a bearer
#: value, but never `core.toml` key names, so they stay out of `SECRET_KEY_RE`
#: and cannot abort a startup.
#:
#: Audit rows and tool-card previews redact runtime arguments, so they ask
#: here — one list, next to the key rule it extends, instead of one copy per
#: consumer (which is how the audit and tool-card rules drifted apart).
ARGUMENT_SECRET_KEYS = frozenset({"auth", "x_auth", "psk", "session_id"})


def is_secret_arg_key(key: str) -> bool:
    """True when a runtime ARGUMENT key carries a credential.

    `is_secret_key` plus `ARGUMENT_SECRET_KEYS`. This is the single rule every
    redactor calls (audit rows, tool-card previews); the extra names live here
    rather than in each caller so the two can never disagree again.
    """
    normalized = str(key).strip().lower().replace("-", "_")
    if normalized in ARGUMENT_SECRET_KEYS:
        return True
    return is_secret_key(key)


def looks_like_secret_value(value: Any) -> bool:
    """True when `value` itself looks like a credential, not just its key.

    Four shapes trip, because the alternative — trusting the key name — lets
    `endpoint` / `auth` / `database_url` through:

    * a URL with an embedded password, on ANY scheme (`https://user:pw@host/v1`,
      `postgres://vade:***@db:5432/vade`, `redis://:pw@cache`). A base_url or a
      DSN is a legitimate setting; an embedded password is not. The credential
      may hide in the fragment rather than the query (`#access_token=x`), which
      `urlsplit` keeps in a separate field, so both are parsed.
    * an auth header value (`Bearer ...`, `Basic ...`, `Digest ...`,
      `Negotiate ...`), including a templated base64 blob after `Basic`.
    * a PEM private key (`-----BEGIN RSA PRIVATE KEY-----`).
    * a value starting with a known key prefix (`sk-`, `ghp_`, `AKIA`, ...).

    Every line is checked, not just the first: a module setting is a string,
    and `"foo\nBearer x"` or `"note\n-----BEGIN RSA PRIVATE KEY-----"` are
    multi-line values where the credential is on line two. Checking only the
    head left those through.
    """
    if not isinstance(value, str):
        return False
    return any(_line_looks_like_secret(line) for line in value.splitlines())


def _line_looks_like_secret(line: str) -> bool:
    """One line of a value: the anchored prefix/PEM/auth/URL checks."""
    # Leading whitespace is not a disguise: `" Bearer ..."` and
    # `" -----BEGIN ..."` used to slip past the anchored checks.
    stripped = line.lstrip()
    if not stripped:
        return False
    if stripped.startswith(SECRET_VALUE_PREFIXES):
        return True
    if stripped.startswith(_PEM_PREFIX):
        return True
    if _AUTH_SCHEME_RE.match(stripped):
        return True
    # `dotenv: OPENAI_API_KEY=sk-abc` — the credential name sits mid-line after
    # a `NAME=` token, which the leading-key rule cannot see.
    for match in re.finditer(r"([A-Za-z_][A-Za-z0-9_]*)\s*=", stripped):
        name = match.group(1)
        if _PROSE_LINE_KEY_RE.match(name):
            continue
        if is_secret_key(name):
            return True
    pair = _KEY_VALUE_LINE_RE.match(stripped)
    if pair is not None:
        name = pair.group(1)
        # A qualified key names the credential in its last segment:
        # `db.password`, `aws.secret_key`, `oauth.access_token`. Matching the
        # whole key with `^...$` missed every one of them.
        # `db.password` -> `password`; `aws.secret_key` keeps its underscore,
        # because `secret_key` is one credential word, not `secret` + `key`.
        leaf = name.rsplit(".", 1)[-1]
        # Reuse the KEY rule, not a hand-maintained whitelist: an anchored list
        # missed `client_secret:` and env blobs (`OPENAI_API_KEY=...`) that the
        # key rule already covers. The only exceptions are words that are
        # ordinary prose inside a template (`token:`, `signature:`), which
        # `is_secret_key` would otherwise treat as credentials.
        for candidate in (name, leaf):
            if _PROSE_LINE_KEY_RE.match(candidate):
                # `token: 100` / `signature: 此致` inside a template.
                continue
            # `auth` / `x-auth` as a line key is a credential param
            # (`headers:\n  auth: Bearer x`); everything else defers to the
            # same key rule `core.toml` uses, so `client_secret:` and
            # `OPENAI_API_KEY=` are covered without a second whitelist.
            if is_secret_key(candidate) or _LINE_AUTH_PARAM_RE.match(candidate):
                return True
    # `jdbc:postgresql://u:***@h/db` puts the whole DSN in the path: urlsplit sees
    # scheme `jdbc` and an empty netloc, so the authority check below never runs.
    jdbc = _JDBC_RE.match(stripped)
    if jdbc is not None:
        return _url_carries_credentials(jdbc.group(1))
    try:
        parts = urlsplit(stripped)
    except ValueError:
        # A malformed authority (bad IPv6 literal, stray bracket) is not
        # provably safe, but it is also not a credential we can see; let the
        # declared-shape check reject it on its own terms.
        return False
    # `urlsplit` parses `host/db` as a path with an empty netloc, so requiring
    # BOTH a scheme and a netloc keeps a bare word or a Windows path from being
    # mistaken for an authority. Every real `scheme://` is covered, which is the
    # point: `postgres://`, `redis://`, `s3://`, `mongodb+srv://`, `amqp://` are
    # as credential-bearing as `https://`.
    if parts.scheme and parts.netloc:
        if parts.password:
            return True
        if parts.username and not _USERNAME_ONLY_SCHEMES.match(parts.scheme):
            # `git@github.com/org/repo` names an account, not a secret;
            # every other scheme treats a bare user as a credential.
            return True
        # `https://api.example.com/v1?password=hunter2` — a signed URL carries
        # the credential in the query, not in the authority.
        if _query_carries_credentials(parts.query):
            return True
        # `https://host/v1#access_token=x` — the OAuth implicit-flow spelling:
        # the token sits after `#`, which `urlsplit` puts in `.fragment`.
        return _query_carries_credentials(parts.fragment)
    # Not `scheme://` (a bare `host/v1#access_token=x`, or a comment-looking
    # line). A fragment that is shaped like a query string is still a credential
    # carrier; requiring `=` keeps prose after a `#` from tripping this.
    if parts.fragment and "=" in parts.fragment:
        return _query_carries_credentials(parts.fragment)
    return False


def _url_carries_credentials(value: str) -> bool:
    """True when `value` (a `scheme://...` string) has a userinfo or a secret query."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    if parts.username or parts.password:
        return True
    if _query_carries_credentials(parts.query):
        return True
    return _query_carries_credentials(parts.fragment)


#: Query/param names that are credentials. Deliberately separate from
#: `SECRET_KEY_RE`: `auth` as a CONFIG KEY is `auth_mode` / `auth_url` /
#: `auth_provider` (ordinary settings), while `?auth=hunter2` in a URL is a
#: credential. One regex for both either missed the query or blocked the config.
_PARAM_SECRET_RE = re.compile(
    # Deliberately NOT `key` / `session` / `ticket` / `sig`: `?key=sort` and
    # `?session=abc` are ordinary query parameters, and treating them as
    # credentials aborted startup on legitimate config.
    r"^(?:x-)?(?:auth|passphrase|signature|token|credential|apikey|api[_-]?key)$",
    re.IGNORECASE,
)


def _query_carries_credentials(query: str) -> bool:
    """True when the query string names a credential (signed URLs, `?api_key=`)."""
    if not query:
        return False
    try:
        pairs = parse_qsl(query, keep_blank_values=True)
    except ValueError:
        return False
    return any(is_secret_key(name) or _PARAM_SECRET_RE.match(name) for name, _ in pairs)


class ConfigError(VadeError):
    def __init__(self, key: str, message: str, *, code: str = "UNKNOWN_CONFIG_KEY") -> None:
        self.key = key
        super().__init__(code, f"{key}: {message}")


@dataclass(frozen=True, slots=True)
class Config:
    values: Mapping[str, Any]
    schema: Mapping[str, Any]
    # Preserve *names*, never a second copy of values or the raw environment.
    # Equal-valued overrides still win over the administrator's writable layer.
    env_keys: frozenset[str] = frozenset()
    cli_keys: frozenset[str] = frozenset()
    toml_keys: frozenset[str] = frozenset()
    loaded_override_keys: frozenset[str] = frozenset()

    # ---------------------------------------------------------------- access
    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.values
        for part in dotted.split("."):
            if not isinstance(node, Mapping) or part not in node:
                return default
            node = node[part]
        return node

    def section(self, name: str) -> Mapping[str, Any]:
        value = self.values.get(name, {})
        return value if isinstance(value, Mapping) else {}

    def flat(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        _flatten(self.values, "", out)
        return out

    # ---------------------------------------------------------------- metadata
    def meta(self, dotted: str) -> Mapping[str, Any]:
        node: Mapping[str, Any] = self.schema
        for part in dotted.split("."):
            props = node.get("properties", {})
            if part not in props:
                return {}
            node = props[part]
        return node.get("x-vade", {})

    def apply_of(self, dotted: str) -> str:
        return str(self.meta(dotted).get("apply", "restart"))

    def owner_of(self, dotted: str) -> str:
        return str(self.meta(dotted).get("owner", "?"))

    def requires_confirm(self, dotted: str) -> bool:
        return bool(self.meta(dotted).get("confirm_required", False))

    def dumps(self) -> str:
        return json.dumps(self.values, sort_keys=True, indent=2, ensure_ascii=False)


def _flatten(node: Mapping[str, Any], prefix: str, out: MutableMapping[str, Any]) -> None:
    for key, value in node.items():
        dotted = f"{prefix}.{key}" if prefix else key
        if isinstance(value, Mapping):
            _flatten(value, dotted, out)
        else:
            out[dotted] = value


def _defaults(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Materialise every key from the schema's `default`."""
    out: dict[str, Any] = {}
    for section, sub in schema.get("properties", {}).items():
        block: dict[str, Any] = {}
        for key, leaf in sub.get("properties", {}).items():
            block[key] = json.loads(json.dumps(leaf.get("default"))) if "default" in leaf else None
        out[section] = block
    return out


def _coerce(value: Any, leaf: Mapping[str, Any], key: str) -> Any:
    expected = leaf.get("type")
    types = expected if isinstance(expected, list) else [expected] if expected else []
    if "boolean" in types and isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off"):
            return False
        raise ConfigError(key, f"expected boolean, got {value!r}", code="INVALID_ARGUMENT")
    if "integer" in types and isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            raise ConfigError(key, f"expected integer, got {value!r}", code="INVALID_ARGUMENT") from None
    if "number" in types and isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            raise ConfigError(key, f"expected number, got {value!r}", code="INVALID_ARGUMENT") from None
    if "array" in types and isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            raise ConfigError(key, f"expected JSON array, got {value!r}", code="INVALID_ARGUMENT") from None
    return value


def _matches_type(value: Any, name: str | None) -> bool:
    """Schema type check; `bool` is never an `integer` (JSON Schema rule)."""
    if name == "object":
        return isinstance(value, Mapping)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "null":
        return value is None
    return True


def _child_schema(node: Mapping[str, Any], key: str) -> Mapping[str, Any] | None:
    """Schema for one key of `node`'s table, or None when the key is illegal.

    Three sources, in the order JSON Schema applies them: a declared
    `properties` entry, a `patternProperties` match (the dynamic
    `[modules."<module_id>"]` table), or an explicit `additionalProperties`
    schema. An ABSENT `additionalProperties` stays strict on purpose: C-18's
    contract is that a misspelled key aborts startup, never defaults.
    """
    props = node.get("properties") or {}
    if key in props:
        return props[key]
    for pattern, sub in (node.get("patternProperties") or {}).items():
        if isinstance(sub, Mapping) and re.search(pattern, str(key)):
            return sub
    extra = node.get("additionalProperties")
    if isinstance(extra, Mapping):
        return extra
    if extra is True:
        return {}  # explicitly free-form (`[llm.capabilities]`): any value is legal
    return None


def _free_value(value: Any, node: Mapping[str, Any], dotted: str) -> Any:
    """One dynamic-table leaf: keep the TOML type, coerce only a string that could not match.

    A `[modules]` leaf declares `["string","integer","number","boolean"]`, so a
    value like "vendor-small" must stay a string — `_coerce` alone tries the
    boolean branch first for every string and would reject it.
    """
    expected = node.get("type")
    types = expected if isinstance(expected, list) else [expected] if expected else []
    if not types or any(_matches_type(value, t) for t in types):
        return value
    if isinstance(value, str):
        return _coerce(value, node, dotted)
    raise ConfigError(
        dotted, f"expected {'/'.join(types)}, got {type(value).__name__}", code="INVALID_ARGUMENT"
    )


def _free_table(value: Any, node: Mapping[str, Any], dotted: str, *, source: str) -> dict[str, Any]:
    """Walk a table whose keys the schema does not enumerate.

    `[modules."com.example.memory"]` and `[policy.tool_risk.<module>]` are the
    two of these. A key is ONE segment: the module id keeps its dots instead of
    being split into a path, which is why this cannot reuse the dotted lookups.
    """
    if not isinstance(value, Mapping):
        raise ConfigError(
            dotted, f"{source}: expected a table, got {type(value).__name__}", code="INVALID_ARGUMENT"
        )
    out: dict[str, Any] = {}
    for key, sub in value.items():
        child_dotted = f"{dotted}.{key}"
        child = _child_schema(node, str(key))
        if child is None:
            raise ConfigError(
                child_dotted, f"unknown key in {source} (spelling errors are not defaulted)"
            )
        if isinstance(sub, Mapping) and ("object" in (child.get("type") or ()) or not child.get("type")):
            out[key] = _free_table(sub, child, child_dotted, source=source)
        else:
            out[key] = _free_value(sub, child, child_dotted)
    return out


def _deep_merge(
    base: dict[str, Any],
    overlay: Mapping[str, Any],
    *,
    source: str,
    schema: Mapping[str, Any],
    prefix: str = "",
    node: Mapping[str, Any] | None = None,
) -> None:
    """Merge overlay into base, rejecting unknown keys with a dotted path.

    `node` is the schema for `base`. A key that `_defaults()` never seeded is
    still legal when the schema names it through `patternProperties` or an
    explicit `additionalProperties` object — without that branch the documented
    free-form tables (`[modules]`, `[policy.tool_risk]`) rejected every entry as
    UNKNOWN_CONFIG_KEY, so RFC-0018's config source could not be written at all.
    """
    node = schema if node is None else node
    for key, value in overlay.items():
        dotted = f"{prefix}.{key}" if prefix else key
        child = _child_schema(node, key)
        if key in base and isinstance(base[key], Mapping):
            if not isinstance(value, Mapping):
                raise ConfigError(dotted, f"{source}: expected a table, got {type(value).__name__}", code="INVALID_ARGUMENT")
            _deep_merge(base[key], value, source=source, schema=schema, prefix=dotted, node=child or {})
        elif key in base or child is not None:
            leaf = child or {}
            types = leaf.get("type")
            types = types if isinstance(types, list) else [types] if types else []
            if isinstance(value, Mapping) and (not types or "object" in types):
                base[key] = _free_table(value, leaf, dotted, source=source)
            else:
                base[key] = _free_value(value, leaf, dotted)
        else:
            raise ConfigError(dotted, f"unknown key in {source} (spelling errors are not defaulted)")


def _from_env(schema: Mapping[str, Any], environ: Mapping[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, raw in environ.items():
        if not name.startswith(ENV_PREFIX) or ENV_NESTING not in name:
            continue
        dotted = name[len(ENV_PREFIX):].lower().replace(ENV_NESTING, ".")
        node: MutableMapping[str, Any] = out
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})  # type: ignore[assignment]
        node[parts[-1]] = raw
    return out


def _check_secrets(values: Mapping[str, Any], schema: Mapping[str, Any], prefix: str = "") -> None:
    """No literal credentials anywhere in core.toml/overrides/env.

    Key names and values use the SAME definition as `config_push`
    (`SECRET_KEY_RE` / `looks_like_secret_value`), so `[modules."<id>"]` cannot
    carry a key or a value the wire would later refuse to send: the invariant
    "a literal credential in core.toml aborts startup" holds on both sides.
    """
    for key, value in values.items():
        dotted = f"{prefix}.{key}" if prefix else key
        if isinstance(value, Mapping):
            _check_secrets(value, schema, dotted)
            continue
        if str(key).endswith("_env"):
            continue  # env var NAME, allowed
        if isinstance(value, str) and value and is_secret_key(str(key)):
            raise ConfigError(
                dotted,
                "secret literals are forbidden; put the value in an environment variable and use <name>_env = \"ENV_VAR_NAME\"",
                code="INVALID_ARGUMENT",
            )
        if isinstance(value, str) and looks_like_secret_value(value):
            raise ConfigError(dotted, "value looks like a credential; store it in an environment variable", code="INVALID_ARGUMENT")


def valid_compaction_ratios(threshold: Any, target: Any) -> bool:
    """One invariant at load and before an admin edit reaches the overrides."""
    return (type(threshold) in (int, float) and type(target) in (int, float)
            and 0 < target < threshold <= 1)


def _check_origins(cfg: Config) -> None:
    hosts = {str(h) for h in (cfg.get("server.listen_hosts") or [])}
    for origin in cfg.get("server.ui_origins") or []:
        if origin == "*":
            raise ConfigError("server.ui_origins", "'*' is forbidden: cookies with SameSite=Strict need an exact origin", code="INVALID_ARGUMENT")
        host = str(origin).split("://", 1)[-1].split("/", 1)[0]
        host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
        if host not in hosts:
            raise ConfigError(
                "server.ui_origins",
                f"origin host {host!r} is not in server.listen_hosts {sorted(hosts)}; "
                "SameSite=Strict cookies are not sent cross-site, so login would succeed and every request 401",
                code="INVALID_ARGUMENT",
            )


def _expand_dotted_overrides(data: Mapping[str, Any]) -> dict[str, Any]:
    """`{"a.b": 1}` -> `{"a": {"b": 1}}`; explicit nested keys win on collision."""
    flat: dict[str, Any] = {}
    nested: dict[str, Any] = {}
    for key, value in data.items():
        if not isinstance(key, str) or "." not in key:
            nested[key] = value
            continue
        node: dict[str, Any] = flat
        parts = key.split(".")
        for part in parts[:-1]:
            child = node.get(part)
            if not isinstance(child, dict):
                child = {}
                node[part] = child
            node = child
        node[parts[-1]] = value
    expanded: dict[str, Any] = {}
    _merge_plain(expanded, flat)
    _merge_plain(expanded, nested)
    return expanded


def _merge_plain(base: dict[str, Any], overlay: Mapping[str, Any]) -> None:
    for key, value in overlay.items():
        if isinstance(value, Mapping) and isinstance(base.get(key), dict):
            _merge_plain(base[key], value)  # type: ignore[arg-type]
        else:
            base[key] = value


def _override_path(
    explicit: Path | str | None,
    defaults_and_toml: Mapping[str, Any],
    env: Mapping[str, Any],
    cli: Mapping[str, Any],
) -> Path:
    """Pick the one admin file before merging its contents, not before knowing its root."""
    if explicit is not None:
        return Path(explicit)
    for layer in (cli, env, defaults_and_toml):
        core = layer.get("core")
        if isinstance(core, Mapping) and "data_dir" in core:
            root = core["data_dir"]
            if not isinstance(root, str) or not root.strip():
                raise ConfigError("core.data_dir", "expected a non-empty path", code="INVALID_ARGUMENT")
            return Path(root) / "config.overrides.json"
    raise ConfigError("core.data_dir", "missing data directory", code="INVALID_ARGUMENT")


def _read_overrides(target: Path) -> Mapping[str, Any]:
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}  # First launch. Never try a lower-priority data directory.
    except (OSError, ValueError):
        # Do not disclose paths or configuration values in the startup error.
        raise ConfigError("overrides", "cannot read configuration as UTF-8 JSON", code="INVALID_ARGUMENT") from None
    if not isinstance(data, Mapping):
        raise ConfigError("overrides", "root must be an object", code="INVALID_ARGUMENT")
    return data


def load_config(
    *,
    toml_path: Path | str | None = None,
    require_toml: bool = False,
    overrides_path: Path | str | None = None,
    cli: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
    schema_path: Path | str | None = None,
) -> Config:
    schema = json.loads(Path(schema_path or SCHEMA_PATH).read_text(encoding="utf-8"))
    merged = _defaults(schema)

    # Maintenance with an explicit --config must open this exact file. Do
    # not ignore a missing or unreadable path and initialize the default root.
    if require_toml and toml_path is None:
        raise ConfigError("core.toml", "configuration path required", code="INVALID_ARGUMENT")
    toml: Mapping[str, Any] = {}
    if toml_path is not None and (require_toml or Path(toml_path).exists()):
        with open(toml_path, "rb") as fh:
            toml = tomllib.load(fh)
            _deep_merge(merged, toml, source="core.toml", schema=schema)

    # Resolve the directory in C-18 order *without* merging env/CLI values
    # early. Otherwise a moved instance reads a different directory's limits
    # at startup than the admin plane writes to on the next management edit.
    env_overlay = _from_env(schema, environ if environ is not None else os.environ)
    overlay: dict[str, Any] = {}
    for dotted, value in (cli or {}).items():
        if value is None:
            continue
        node: MutableMapping[str, Any] = overlay
        parts = dotted.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})  # type: ignore[assignment]
        node[parts[-1]] = value

    data = _read_overrides(_override_path(overrides_path, merged, env_overlay, overlay))
    if data:
        # Older admin builds wrote flat dotted keys (`policy.approval_timeout_s`).
        # Expand them HERE, before `_deep_merge` walks the schema: otherwise a
        # data dir written by that build can never start again (the merge
        # rejects the dotted root key before AdminContext's migration runs).
        data = _expand_dotted_overrides(data)
        _deep_merge(merged, data, source="overrides.json", schema=schema)

    if env_overlay:
        _deep_merge(merged, env_overlay, source="env", schema=schema)

    if overlay:
        _deep_merge(merged, overlay, source="cli", schema=schema)

    _check_secrets(merged, schema)

    try:
        validate(merged, schema)
    except SchemaError as exc:
        raise ConfigError(exc.pointer.lstrip("/") or "config", exc.message, code="INVALID_ARGUMENT") from None

    def keys_of(layer: Mapping[str, Any]) -> frozenset[str]:
        names: dict[str, Any] = {}
        _flatten(layer, "", names)
        return frozenset(names)

    cfg = Config(
        values=merged, schema=schema, env_keys=keys_of(env_overlay),
        cli_keys=keys_of(overlay), toml_keys=keys_of(toml), loaded_override_keys=keys_of(data),
    )
    _check_origins(cfg)
    # Schema bounds on individual numbers cannot express this relationship
    # and comparisons against NaN alone are not a finite-number check.
    threshold = cfg.get("compaction.threshold")
    target = cfg.get("compaction.target_ratio")
    if not valid_compaction_ratios(threshold, target):
        raise ConfigError("compaction", "need 0 < target_ratio < threshold <= 1",
                          code="INVALID_ARGUMENT")
    return cfg
