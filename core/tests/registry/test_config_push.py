"""RFC-0018: what core is allowed to push, and what it must never push."""

from __future__ import annotations

import pytest

from vade.config import is_secret_key
from vade.registry.config_push import (
    SECRET_KEY_RE,
    build_notification,
    filter_values,
    looks_like_secret_value,
    revision_for,
)


DECLARED = {
    "evolve_llm_base_url": {"type": "string", "maxLength": 512},
    "evolve_llm_model": {"type": "string", "maxLength": 128},
    "nudge_interval": {"type": "integer", "minimum": 1, "maximum": 100},
    "allow_transcript": {"type": "boolean"},
    "mode": {"type": "string", "enum": ["cheap", "smart"]},
}


def test_only_declared_keys_are_sent():
    values, rejected = filter_values(DECLARED, {"evolve_llm_model": "m", "unknown": "x"})
    assert values == {"evolve_llm_model": "m"}
    assert rejected == [("unknown", "not_declared")]


def test_a_secret_looking_key_is_never_sent_even_when_declared():
    """The module is not the authority on what a credential is."""
    declared = dict(DECLARED, **{"upstream_api_key": {"type": "string"}})
    values, rejected = filter_values(declared, {"upstream_api_key": "sk-live-x"})
    assert values == {}
    assert rejected == [("upstream_api_key", "secret_key")]


@pytest.mark.parametrize(
    "key",
    ["api_key", "apiKey", "API-KEY", "x-api-key", "auth_token", "access_token",
     "client_secret", "password"],
)
def test_secret_key_pattern_covers_the_usual_spellings(key):
    """Bare `token` is deliberately NOT here.

    `max_tokens` / `input_tokens` / `tokens_per_request` are model parameters;
    a substring rule for `token` aborted startup on ordinary LLM config. Only
    the credential-shaped spellings (`auth_token`, `access_token`, ...) count.
    """
    assert SECRET_KEY_RE.search(key)


@pytest.mark.parametrize(
    "key",
    [
        "authorization",
        "Authorization",
        "bearer",
        "bearer_token",
        "aws_access_key",
        "accessKey",
        "access-key",
        "session_key",
        "signing_key",
        "cookie",
        "dsn",
        "connection_string",
        "connectionString",
    ],
)
def test_secret_key_pattern_covers_cloud_and_header_spellings(key):
    """AK/SK and header names are the ones a module is most likely to declare."""
    assert SECRET_KEY_RE.search(key)
    values, rejected = filter_values({key: {"type": "string"}}, {key: "literal"})
    assert values == {}
    assert rejected == [(key, "secret_key")]


def test_a_url_with_embedded_credentials_is_never_sent():
    """`endpoint` is an innocent key name; userinfo makes the value a secret."""
    declared = {"endpoint": {"type": "string", "maxLength": 512}}
    values, rejected = filter_values(declared, {"endpoint": "https://user:pw@host/v1"})
    assert values == {}
    assert rejected == [("endpoint", "secret_value")]


def test_a_plain_url_still_passes():
    declared = {"endpoint": {"type": "string", "maxLength": 512}}
    values, rejected = filter_values(declared, {"endpoint": "https://host/v1"})
    assert values == {"endpoint": "https://host/v1"}
    assert rejected == []


def test_a_username_without_a_password_still_counts_as_userinfo():
    assert looks_like_secret_value("http://user@host/v1")


@pytest.mark.parametrize(
    "value",
    [
        "postgres://vade:pw@db:5432/vade",
        "redis://:pw@cache:6379/0",
        "mongodb+srv://u:p@cluster.example/db",
        "amqp://guest:guest@rabbit:5672/",
        "s3://AKIAFAKE:secret@bucket/key",
    ],
)
def test_a_dsn_with_embedded_credentials_is_a_secret_value(value):
    """`DATABASE_URL` is the canonical shape: non-http schemes carry userinfo too."""
    declared = {"database_url": {"type": "string", "maxLength": 512}}
    values, rejected = filter_values(declared, {"database_url": value})
    assert values == {}
    assert rejected == [("database_url", "secret_value")]
    assert looks_like_secret_value(value)


@pytest.mark.parametrize(
    "value",
    ["postgres://db:5432/vade", "redis://cache:6379/0", "s3://bucket/key", "amqp://rabbit:5672/"],
)
def test_a_dsn_without_credentials_still_passes(value):
    """A DSN is a legitimate setting; only the userinfo section makes it a secret."""
    declared = {"database_url": {"type": "string", "maxLength": 512}}
    values, rejected = filter_values(declared, {"database_url": value})
    assert values == {"database_url": value}
    assert rejected == []
    assert looks_like_secret_value(value) is False


@pytest.mark.parametrize(
    "value",
    [
        "Bearer test-token",
        "bearer\teyJhbGciOiJIUzI1NiJ9.x.y",
        "Basic dXNlcjpwdw==",
        "Digest username=\"u\", realm=\"r\"",
        "Negotiate abcdef",
    ],
)
def test_an_auth_header_value_is_a_secret_value(value):
    """`headers` / `endpoint` are innocent key names; the scheme is not.

    `auth` itself is a credential word now, so this uses `headers`: the
    value-shape check has to stand on its own.
    """
    declared = {"headers": {"type": "string", "maxLength": 512}}
    values, rejected = filter_values(declared, {"headers": value})
    assert values == {}
    assert rejected == [("headers", "secret_value")]
    assert looks_like_secret_value(value)


@pytest.mark.parametrize(
    "value",
    ["-----BEGIN RSA PRIVATE KEY-----", "-----BEGIN OPENSSH PRIVATE KEY-----"],
)
def test_a_pem_private_key_is_a_secret_value(value):
    declared = {"signing_material": {"type": "string"}}
    values, rejected = filter_values(declared, {"signing_material": value})
    assert values == {}
    assert rejected == [("signing_material", "secret_value")]
    assert looks_like_secret_value(value)


def test_the_reported_bypass_is_closed():
    """Regression: innocent-looking key names, credentials, zero sent."""
    declared = {
        "database_url": {"type": "string"},
        "headers": {"type": "string"},
        "auth": {"type": "string"},
        "endpoint": {"type": "string"},
    }
    configured = {
        "database_url": "postgres://vade:pw@db:5432/vade",
        "headers": "Bearer test-token",
        # `auth` as a config KEY is legitimate (`auth_mode`, `auth_url`); the
        # credential spelling is `?auth=` in a URL, covered by the param rule.
        "auth": "device_code",
        "endpoint": "Basic dXNlcjpwdw==",
    }
    values, rejected = filter_values(declared, configured)
    assert values == {"auth": "device_code"}
    assert rejected == [
        ("database_url", "secret_value"),
        ("headers", "secret_value"),
        ("endpoint", "secret_value"),
    ]


def test_a_value_with_a_known_key_prefix_is_never_sent():
    declared = {"keyish": {"type": "string"}}
    values, rejected = filter_values(declared, {"keyish": "sk-live-abc"})
    assert values == {}
    assert rejected == [("keyish", "secret_value")]
    assert looks_like_secret_value("ghp_deadbeef")
    assert looks_like_secret_value("AKIA" + "FAKE0EXAMPLE")


def test_a_malformed_url_does_not_raise():
    """`urlsplit` raises on a broken authority; that must not abort the push."""
    assert looks_like_secret_value("https://[::1/v1") is False


def test_non_string_values_are_not_value_checked():
    """The value check is for strings only; numbers keep their own semantics."""
    declared = {"nudge_interval": {"type": "integer", "minimum": 1, "maximum": 100}}
    values, rejected = filter_values(declared, {"nudge_interval": 5})
    assert values == {"nudge_interval": 5} and rejected == []


def test_values_must_fit_the_declared_shape():
    values, rejected = filter_values(
        DECLARED,
        {
            "evolve_llm_base_url": "x" * 513,   # maxLength
            "nudge_interval": 0,                 # minimum
            "allow_transcript": "yes",           # type
            "mode": "nope",                      # enum
        },
    )
    assert values == {}
    assert dict(rejected) == {
        "evolve_llm_base_url": "too_long",
        "nudge_interval": "below_minimum",
        "allow_transcript": "wrong_type",
        "mode": "not_in_enum",
    }


def test_a_boolean_is_not_a_number():
    values, rejected = filter_values(
        {"nudge_interval": {"type": "integer"}}, {"nudge_interval": True}
    )
    assert values == {} and rejected == [("nudge_interval", "wrong_type")]


def test_revision_is_monotonic_and_a_resend_keeps_the_same_number():
    assert revision_for(None) == 1
    # A changed value must be newer than what the module holds; the module
    # drops anything `<= config_revision`.
    assert revision_for(1, changed=True) == 2
    # A reconnect carrying the same values resends the revision in force, so the
    # module ignores it instead of resetting runtime state already correct.
    assert revision_for(7, changed=False) == 7


def test_the_notification_has_no_id():
    frame = build_notification(3, {"k": "v"})
    assert "id" not in frame
    assert frame["method"] == "module/config"
    assert frame["params"] == {"revision": 3, "values": {"k": "v"}}


def test_token_matching_does_not_swallow_tokenizer():
    """`token` is a credential word; `tokenizer` is a setting.

    A plain substring match rejected `tokenizer = "cl100k"` at startup, which is
    a legitimate config key — over-blocking is its own kind of bug.
    """
    declared = {"tokenizer": {"type": "string"}, "auth_token": {"type": "string"}}
    values, rejected = filter_values(
        declared, {"tokenizer": "cl100k", "auth_token": "abc"}
    )
    assert values == {"tokenizer": "cl100k"}
    assert rejected == [("auth_token", "secret_key")]


def test_llm_token_parameters_are_not_credentials():
    """`max_tokens` / `input_tokens` are model parameters, not secrets.

    Treating them as credential-shaped aborted startup and turned ordinary LLM
    settings into dead keys — over-blocking is a bug, not extra safety.
    """
    declared = {k: {"type": "integer"} for k in
                ("max_tokens", "input_tokens", "tokens_per_request", "token_count")}
    values, rejected = filter_values(
        declared, {"max_tokens": 1024, "input_tokens": 800,
                   "tokens_per_request": 4096, "token_count": 3},
    )
    assert len(values) == 4 and rejected == []


def test_credential_shaped_token_keys_are_still_refused():
    declared = {k: {"type": "string"} for k in
                ("auth_token", "access_token", "api_token", "x-token",
                 "token", "github_token", "webhook_token", "token_value")}
    _values, rejected = filter_values(
        declared, {k: "v" for k in declared},
    )
    assert {key for key, reason in rejected if reason == "secret_key"} == set(declared)


def test_jdbc_and_query_string_credentials_are_refused():
    """A DSN hides its authority in the path; a signed URL hides it in the query."""
    from vade.config import looks_like_secret_value

    for value in (
        "jdbc:postgresql://u:pw@h:5432/db",
        "https://api.example.com/v1?password=hunter2",
        "https://api.example.com/v1?api_key=abc",
        "Authorization: Bearer xyz",
        " Bearer abc",              # leading whitespace is not a disguise
    ):
        assert looks_like_secret_value(value), value
    for value in (
        "jdbc:postgresql://host:5432/db",
        "https://api.example.com/v1",
        "https://x.com/v1?limit=10",
        "ssh://git@github.com/org/repo",   # account name, not a secret
    ):
        assert not looks_like_secret_value(value), value


def test_a_fragment_carries_a_credential_too():
    """`#access_token=` is the OAuth implicit-flow spelling; `urlsplit` hides it.

    `.query` and `.fragment` are separate fields, so a check that only looked at
    the query let a signed URL through verbatim.
    """
    declared = {"authorize_url": {"type": "string", "maxLength": 512}}
    for value in (
        "https://host/v1#password=x",
        "https://host/v1#access_token=x",
        "https://host/v1/cb#access_token=x&token_type=bearer",
        "host/v1#access_token=x",  # no scheme: still a fragment, still a token
    ):
        assert looks_like_secret_value(value), value
        values, rejected = filter_values(declared, {"authorize_url": value})
        assert values == {} and rejected == [("authorize_url", "secret_value")], value
    # A plain anchor is not a credential.
    for value in ("https://host/v1#section-2", "https://host/v1#top"):
        assert looks_like_secret_value(value) is False, value
        assert filter_values(declared, {"authorize_url": value})[0] == {"authorize_url": value}


def test_a_credential_on_a_later_line_is_still_a_credential():
    """A module setting is one string; the credential may be on line two.

    Checking only the first line let `"foo\\nBearer x"` through, whether the
    value came from `core.toml` or from the `module/config` filter.
    """
    declared = {"note": {"type": "string", "maxLength": 512}}
    for value in (
        "foo\nBearer x",
        "note\n-----BEGIN RSA PRIVATE KEY-----",
        "note\nsk-live-abc",
        "profile:\n  auth: Basic dXNlcjpwdw==",
    ):
        assert looks_like_secret_value(value), value
        values, rejected = filter_values(declared, {"note": value})
        assert values == {} and rejected == [("note", "secret_value")], value
    # Multi-line prose stays prose: every line must be clean for the value to pass.
    for value in ("line one\nline two", "https://a/v1\nhttps://b/v1", ""):
        assert looks_like_secret_value(value) is False, value


@pytest.mark.parametrize("key", ["passphrase", "signature_secret", "auth_key"])
def test_passphrase_and_signature_are_credential_key_names(key):
    """These stay credential-shaped as config keys."""
    assert SECRET_KEY_RE.search(key), key
    values, rejected = filter_values({key: {"type": "string"}}, {key: "literal"})
    assert values == {} and rejected == [(key, "secret_key")]


@pytest.mark.parametrize("key", ["auth", "x-auth"])
def test_bare_auth_is_a_credential_param_not_a_config_key(key):
    """`auth` moved out of the key-name rule on purpose.

    As a config key it is `auth_mode` / `auth_url` / `auth_provider` — ordinary
    settings that aborted startup when the rule matched them. As a URL/header
    param (`?auth=`, `x-auth`) it is still a credential, checked by
    `_PARAM_SECRET_RE` and by the `name: value` line rule.
    """
    assert not is_secret_key(key), key
    assert looks_like_secret_value(f"https://h/v1?{key}=hunter2"), key
    assert looks_like_secret_value(f"headers:\n  {key}: Bearer x"), key


@pytest.mark.parametrize(
    "key",
    ["author", "authority", "authorized_keys", "author_email", "oauth", "oauth2",
     "oauth_client_name", "oauth_provider", "authenticated", "authn_realm"],
)
def test_words_containing_auth_are_not_credential_key_names(key):
    """Over-blocking is its own bug: `author` / `authority` / `oauth2` must survive.

    `auth` is the only new alternative with a substring hazard, so it carries a
    letter lookaround on both sides: `author` continues with a letter, `oauth2`
    is preceded by one. Config keys spelled that way stay plain settings.
    """
    assert not SECRET_KEY_RE.search(key), key
    values, rejected = filter_values({key: {"type": "string"}}, {key: "public-value"})
    assert values == {key: "public-value"} and rejected == []


def test_auth_star_config_keys_are_not_credentials():
    """`auth_mode` / `auth_url` are settings; only `auth` as a PARAM is a secret.

    Blocking `auth_*` by key name aborted startup on legitimate module config
    and had no escape hatch (`auth_mode_env` was blocked too), which is worse
    than the leak it was meant to close.
    """
    for key in ("auth_mode", "auth_type", "auth_provider", "auth_url",
                "auth_timeout", "auth0_domain", "auth_method", "x_auth"):
        assert not is_secret_key(key), key
    for key in ("auth_token", "access_token", "api_key", "passphrase"):
        assert is_secret_key(key), key
    # In a query string `auth` IS the credential.
    assert looks_like_secret_value("https://h/v1?auth=hunter2")
    assert not looks_like_secret_value("https://h/v1?limit=10")


def test_multiline_templates_are_not_mistaken_for_credentials():
    """`token:` / `signature:` are ordinary words inside a prompt template."""
    for value in ("You are terse.\nsignature: 此致", "rules:\ntoken: 100",
                  "note:\nauthor: 张三", "steps:\ncount: 3"):
        assert not looks_like_secret_value(value), value
    for value in ("profile:\n  password: hunter2", "x:\napi_key: abc",
                  "cfg:\nauth_token: t"):
        assert looks_like_secret_value(value), value


def test_qualified_line_keys_are_still_credentials():
    """`db.password` / `aws.secret_key` name the credential in the last segment.

    Anchoring the line rule with `^...$` dropped every qualified key — a YAML
    blob's literal password went straight to the module.
    """
    for value in ("db:\n  db.password: hunter2", "x:\naws.secret_key: abc",
                  "y:\noauth.access_token: t", "z:\npassphrase: p",
                  "a:\nauth_key: k"):
        assert looks_like_secret_value(value), value


def test_ordinary_query_parameters_are_not_credentials():
    """`?key=sort` and `?session=abc` are settings, not secrets.

    Treating them as credentials aborted startup on legitimate config, which is
    worse than the leak it was meant to close.
    """
    for value in ("https://x/v1?key=sort", "https://x/v1?session=abc",
                  "https://x/v1?key=price&order=asc"):
        assert not looks_like_secret_value(value), value
    # ...while the credential params still trip.
    for value in ("https://h/v1?auth=hunter2", "https://h/v1?token=abc",
                  "https://h/v1?signature=x"):
        assert looks_like_secret_value(value), value


def test_line_keys_reuse_the_key_rule():
    """A YAML/env blob's credential line is caught by the same rule as a config key.

    An anchored whitelist missed `client_secret:` and `OPENAI_API_KEY=`; reusing
    `is_secret_key` covers them without a second list to keep in sync.
    """
    for value in ("settings:\n  client_secret: hunter2",
                  "dotenv: OPENAI_API_KEY=sk-abc",
                  "db:\n  db.password: h",
                  "x:\naws.secret_key: abc",
                  "z:\npassphrase: p",
                  "a:\nauth_key: k",
                  "headers:\n  auth: Bearer x"):
        assert looks_like_secret_value(value), value


def test_prose_and_ordinary_parameters_stay_allowed():
    """Templates and query parameters must not be blocked."""
    for value in ("rules:\ntoken: 100", "You are terse.\nsignature: 此致",
                  "steps:\ncount: 3", "note:\nauthor: 张三",
                  "https://x/v1?key=sort", "https://x/v1?session=abc",
                  "max_tokens=4096"):
        assert not looks_like_secret_value(value), value
