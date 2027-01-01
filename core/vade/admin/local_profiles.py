"""D112 format 2: strictly enumerated, independently reviewed public inputs.

The host must approve the catalogue and a separate public review record.
No package, admin API or connected module can supply a value, grant its own
approval or select a path. This is not a secret transport or a sandbox.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from ..config import is_secret_arg_key, looks_like_secret_value

_SHA = re.compile(r"[a-f0-9]{64}")
_FIELD = re.compile(r"[a-z][a-z0-9_]{0,31}")
_PRIVATE = re.compile(r"(^|_)(authorization|bearer|cookie|credential|credentials|key|password|secret|token)(_|$)")


def _require(ok: object) -> None:
    if not ok:
        raise ValueError("invalid reviewed public launch")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("ascii")


def _unique(pairs: list) -> dict:
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _object(data: bytes) -> dict:
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise ValueError("invalid reviewed public launch") from None
    _require(type(value) is dict)
    return value


def check_reference(ref: object) -> None:
    _require(type(ref) is dict and set(ref) == {"schema_sha256", "sha256", "size"}
             and type(ref["size"]) is int and 1 <= ref["size"] <= 1024
             and all(type(ref[k]) is str and _SHA.fullmatch(ref[k]) for k in ("sha256", "schema_sha256")))


def _read(root: Path, parts: tuple[str, ...], limit: int, pin: str) -> bytes:
    """Hold each private path component open; read one pinned immutable byte string."""
    _require(root.is_absolute() and ".." not in root.parts and type(pin) is str and _SHA.fullmatch(pin))
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    directory = os.open("/", flags | os.O_DIRECTORY)
    try:
        # The root may be mounted under /tmp or a home directory. Ancestors
        # select the pinned root only and cannot substitute different bytes.
        for index, component in enumerate((*root.parts[1:], *parts[:-1]), start=1):
            nxt = os.open(component, flags | os.O_DIRECTORY, dir_fd=directory)
            os.close(directory)
            directory = nxt
            if index >= len(root.parts) - 1:
                info = os.fstat(directory)
                _require(info.st_uid in (0, os.geteuid()) and not info.st_mode & 0o222)
        fd = os.open(parts[-1], flags, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            _require(stat.S_ISREG(info.st_mode) and info.st_uid in (0, os.geteuid())
                     and info.st_nlink == 1 and not info.st_mode & 0o222 and 1 <= info.st_size <= limit)
            data = stream.read(limit + 1)
            _require(len(data) == info.st_size and _sha(data) == pin)
            return data
    finally:
        os.close(directory)


def _public(schema: bytes, raw: bytes) -> None:
    """An exact vocabulary is an additional restriction, not a secrets detector."""
    fields, values = _object(schema), _object(raw)
    _require(1 <= len(fields) <= 12 and fields.keys() == values.keys())
    for name, choices in fields.items():
        _require(_FIELD.fullmatch(name) and not _PRIVATE.search(name) and not is_secret_arg_key(name)
                 and type(choices) is list and 1 <= len(choices) <= 32)
        for choice in choices:
            if type(choice) is str:
                _require(1 <= len(choice) <= 256 and all("!" <= c <= "~" for c in choice)
                         and not looks_like_secret_value(choice))
            else:
                _require(type(choice) is bool or type(choice) is int and -65536 <= choice <= 65536)
        _require(len({(type(v), v) for v in choices}) == len(choices)
                 and any(type(v) is type(values[name]) and v == values[name] for v in choices))


@dataclass(frozen=True, slots=True)
class PublicLaunch:
    item_hash: str
    package_hash: str
    schema_hash: str
    content_hash: str
    charged_bytes: int
    payload: bytes = field(repr=False)

    def verify(self, item: dict) -> None:
        """Reconfirm the whole approved tuple, including the staged package."""
        binding = _binding(item)
        _require(self.item_hash == item["sha256"] and self.package_hash == binding["package_sha256"]
                 and self.schema_hash == binding["schema_sha256"]
                 and self.content_hash == binding["config_sha256"] == _sha(self.payload)
                 and len(self.payload) == item["launch"]["size"])


def _binding(item: dict) -> dict:
    ref = item["launch"]
    base = {k: v for k, v in item.items() if k not in ("launch", "sha256")}
    _require(_sha(_canonical({**base, "launch": ref})) == item["sha256"])
    return {"module_id": item["module_id"], "instance_id": item["instance_id"],
            "package_sha256": _sha(_canonical(base)), "schema_sha256": ref["schema_sha256"],
            "config_sha256": ref["sha256"]}


def load_profiles(root: Path, items: dict[str, dict], approval_pin: str) -> dict[str, PublicLaunch]:
    """Only called for closed, validated catalogue items. No filesystem scan."""
    rows = [item for item in items.values() if "launch" in item]
    if not rows:
        return {}
    _require(root.parent != root)
    reviews = _object(_read(root, ("public-profiles.json",), 16 * 1024, approval_pin))
    expected = [_binding(row) for row in rows]
    _require(set(reviews) == {"format", "items"} and type(reviews["format"]) is int
             and reviews["format"] == 1 and reviews["items"] == expected)
    profiles = {}
    for row, binding in zip(rows, expected):
        name, instance, ref = row["module_id"], row["instance_id"], row["launch"]
        schema = _read(root, ("schemas", ref["schema_sha256"] + ".json"), 16384, ref["schema_sha256"])
        raw = _read(root, (name, instance, "launch.json"), ref["size"], ref["sha256"])
        _require(len(raw) == ref["size"])
        _public(schema, raw)
        profiles[name] = PublicLaunch(row["sha256"], binding["package_sha256"], ref["schema_sha256"],
                                      ref["sha256"], len(schema) + len(raw), raw)
    return profiles
