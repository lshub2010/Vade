"""RFC-0018: what core is allowed to push, and what it must never push."""

from __future__ import annotations

import pytest

from vade.registry.config_push import (
    SECRET_KEY_RE,
    build_notification,
    filter_values,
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


@pytest.mark.parametrize("key", ["api_key", "apiKey", "API-KEY", "x-api-key", "token", "client_secret", "password"])
def test_secret_key_pattern_covers_the_usual_spellings(key):
    assert SECRET_KEY_RE.search(key)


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
