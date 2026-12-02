"""漂移回归：审计脱敏必须和 `config.is_secret_key` 是同一个判断。

两处曾经各维护一套规则，而且是双向漂移：

* 误伤 —— `max_tokens` / `auth_mode` / `auth_url` 被脱敏，审计页看不到合法
  的模型参数与 auth 配置；
* 漏脱 —— `signature` / `dsn` / `connection_string` 不脱敏，凭据直接进了
  审计行。

规则现在只有一份（`config.is_secret_key`，经 `is_secret_arg_key` 补上运行时
参数里按位置才是凭据的 `auth` / `psk` / `session_id`）。这个文件钉住它：
以后再有人往 `redact.py` 里塞第二条正则，这里就红。
"""

from __future__ import annotations

import json

import pytest

from vade.audit.redact import SAFE_METRIC_KEYS, redact_args
from vade.config import is_secret_arg_key, is_secret_key

#: 合法设置：审计行要原样保留，否则审计页看不到真实调用参数。
NOT_CREDENTIALS = ("max_tokens", "auth_mode", "auth_url")
#: 凭据：审计行必须替换掉。
CREDENTIALS = ("signature", "dsn", "connection_string")


@pytest.mark.parametrize("key", NOT_CREDENTIALS)
def test_a_legitimate_setting_survives_redaction(key):
    redacted = redact_args({key: "public-value"})
    assert is_secret_key(key) is False
    assert is_secret_arg_key(key) is False
    assert redacted[key] == "public-value"


@pytest.mark.parametrize("key", CREDENTIALS)
def test_a_credential_key_is_redacted_before_it_reaches_the_trail(key):
    redacted = redact_args({key: "hunter2"})
    assert is_secret_key(key) is True
    assert redacted[key] == "[redacted]"
    assert "hunter2" not in json.dumps(redacted)


@pytest.mark.parametrize("key", NOT_CREDENTIALS + CREDENTIALS)
def test_redaction_agrees_with_the_key_rule(key):
    """不变量：某一个键是否被脱敏 == `is_secret_arg_key(key)`。"""
    redacted = redact_args({key: "x"})
    assert (redacted[key] == "[redacted]") == is_secret_arg_key(key)


def test_nested_arguments_use_the_same_rule():
    """嵌套参数不能走另一条路：`headers.dsn` 与顶层 `dsn` 同判。"""
    redacted = redact_args({"headers": {"dsn": "postgres://u:pw@h/db",
                                        "auth_mode": "bearer"}})
    assert redacted["headers"]["dsn"] == "[redacted]"
    assert redacted["headers"]["auth_mode"] == "bearer"


def test_the_metric_whitelist_only_lists_names_the_rule_would_flag():
    """白名单只装「规则会误伤的数字指标」；冗余项迟早和规则漂开。

    `max_tokens` / `input_tokens` / `tokens_per_request` 已由 `is_secret_key`
    的量词豁免放行，不需要白名单条目。
    """
    for key in SAFE_METRIC_KEYS:
        assert is_secret_arg_key(key), key
    assert redact_args(
        {"tokens": 42, "cached_tokens": 7, "max_tokens": 4096,
         "input_tokens": 12, "tokens_per_request": 1}
    ) == {"tokens": 42, "cached_tokens": 7, "max_tokens": 4096,
          "input_tokens": 12, "tokens_per_request": 1}


def test_a_credential_hidden_in_a_value_is_redacted():
    """Key-name redaction cannot see `{"note": "Bearer x"}`.

    An audit row is readable by a read-only browser session, so a credential in
    an innocent-looking value must not survive to the row either.
    """
    from vade.audit.redact import redact_args

    for args in (
        {"note": "Bearer abcdefghijklmnop"},
        {"endpoint": "https://user:pw@host/v1"},
        {"config": "profile:\n  password: hunter2"},
        {"blob": "-----BEGIN RSA PRIVATE KEY-----"},
    ):
        assert redact_args(args) == {next(iter(args)): "[redacted]"}, args


def test_ordinary_values_survive():
    from vade.audit.redact import redact_args

    assert redact_args({"note": "hello world"}) == {"note": "hello world"}
    assert redact_args({"url": "https://api.example.com/v1"}) == {
        "url": "https://api.example.com/v1"
    }
    assert redact_args({"max_tokens": 4096}) == {"max_tokens": 4096}


def test_a_sha256_digest_is_not_redacted_again():
    """`value_digest` IS the redaction product (RFC-0008 §8: store the digest).

    Masking a bare digest erases the only record that an answer arrived — the
    `ask_user` audit row would say `[redacted]` instead of "answered, here is
    the fingerprint".
    """
    from vade.audit.redact import redact_args

    digest = "a" * 64
    assert redact_args({"value_digest": digest}) == {"value_digest": digest}
    # A digest-shaped value is fine; a real secret next to it still is not.
    assert redact_args({"value_digest": digest, "note": "Bearer abcdefghijklmnop"}) == {
        "value_digest": digest,
        "note": "[redacted]",
    }
