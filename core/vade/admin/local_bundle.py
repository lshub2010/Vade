"""RFC-0031: offline local wheel set, trusted *as Core service code*.

There is no name resolution, shell, pip or upload here. The service operator
pins a catalogue separately from its bytes; admin credentials can select, but
cannot extend, that trust. Parsing/package verification never imports a wheel.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import ssl
import stat
import sys
from typing import Any
import venv
import zipfile

from ..identity.pairing import valid_instance_id, valid_module_id
from .local_profiles import check_reference

_HEX = r"[a-f0-9]{64}"
_WHEEL = r"[A-Za-z0-9][A-Za-z0-9._+-]{1,190}\.whl"
_NATIVE = "libvade_protocol.dylib" if sys.platform == "darwin" else "libvade_protocol.so"
_MAX = 128 * 1024 * 1024
_IMPORT = r"[a-z][a-z0-9_]{0,63}"
_BOOTSTRAP_IMPORTS = sys.stdlib_module_names | {"vade_sdk", "vade_protocol", "websockets"}


def _require(ok: Any) -> None:
    if not ok:
        raise ValueError("invalid local module bundle")


def _object(pairs: list) -> dict:
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def read_object(path: Path, limit: int, digest: str | None = None) -> dict:
    """Bounds and unique typed object; JSON parse failures never escape as-is."""
    raw = _read(path, limit, digest)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    except (ValueError, RecursionError):
        raise ValueError("invalid local module JSON") from None
    _require(type(data) is dict)
    return data


def _read(path: Path, limit: int, digest: str | None = None) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_size <= limit)
        raw = f.read(limit + 1)
        _require(len(raw) == info.st_size)
        if digest is not None:
            _require(hashlib.sha256(raw).hexdigest() == digest)
        return raw


def catalogue(path: Path, expected: str) -> dict[str, dict]:
    """Closed, bounded format; an ambiguous entry disables the whole file."""
    _require(path.is_absolute() and re.fullmatch(_HEX, expected))
    doc = read_object(path, 256 * 1024, expected)
    _require(type(doc) is dict and set(doc) == {"format", "items"}
             and type(doc["format"]) is int and doc["format"] in (1, 2)
             and type(doc["items"]) is list and len(doc["items"]) <= 16)
    items = {}
    for row in doc["items"]:
        _require(type(row) is dict)
        fields = {"module_id", "instance_id", "version", "source", "entrypoint", "files"}
        if doc["format"] == 2 and "launch" in row:
            check_reference(row["launch"])
            fields.add("launch")
        _require(set(row) == fields)
        name = row["module_id"]
        _require(valid_module_id(name) and name not in items and valid_instance_id(row["instance_id"]))
        version, source, entrypoint = (row[field] for field in ("version", "source", "entrypoint"))
        _require(isinstance(version, str) and re.fullmatch(r"[0-9][A-Za-z0-9.+_-]{0,63}", version)
                 and isinstance(source, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", source)
                 and isinstance(entrypoint, str) and re.fullmatch(_IMPORT, entrypoint)
                 and entrypoint not in _BOOTSTRAP_IMPORTS)
        if "launch" in row:
            _require(source.startswith("public-profile-") and len(source) > len("public-profile-"))
        files = row["files"]
        _require(type(files) is dict and 5 <= len(files) <= 64 and {_NATIVE, "vade_protocol.py"} <= files.keys())
        for file, sha in files.items():
            _require((file in {_NATIVE, "vade_protocol.py", "ca.pem"} or re.fullmatch(_WHEEL, file))
                     and isinstance(sha, str) and re.fullmatch(_HEX, sha))
        for package in ("vade_sdk", "websockets"):
            _require(sum(file.startswith(package + "-") for file in files) == 1)
        digest = hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        items[name] = {**row, "sha256": digest}
    return items


def _write(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as f:
        f.write(raw)


def _bind_entrypoint(archive: zipfile.ZipFile, wheel: str, package: str, staged: Path) -> None:
    """Prove the fixed import's source belongs to this exact reviewed wheel.

    PEP 427 allows an import and its distribution to use different names.
    Only inspect the containing wheel's RECORD; do not import, inspect a
    plugin hook or resolve a pip package name to discover an entrypoint.
    """
    wheel_parts = wheel.removesuffix(".whl").split("-")
    _require(len(wheel_parts) in {5, 6})
    dist_info = "-".join(wheel_parts[:2]) + ".dist-info"
    record = archive.getinfo(f"{dist_info}/RECORD")
    _require(record.file_size <= 256 * 1024)
    rows = list(csv.reader(io.StringIO(archive.read(record).decode("utf-8"), newline=""), strict=True))
    for filename in ("__init__.py", "__main__.py"):
        path = f"{package}/{filename}"
        member = archive.getinfo(path)
        _require(not member.is_dir())
        body = (staged / path).read_bytes()
        digest = base64.urlsafe_b64encode(hashlib.sha256(body).digest()).decode("ascii").rstrip("=")
        matches = [fields for fields in rows if fields and fields[0] == path]
        _require(matches == [[path, f"sha256={digest}", str(len(body))]])


def stage(directory: Path, row: dict, runtime: Path, certificate: bytes, *, extra_bytes: int = 0) -> None:
    """Rehydrate a disposable isolated venv from verified bytes on *each* start.

    Flat wheel roots only, no .data relocation, .pth startup files, symlinks,
    package metadata hooks or pre-built environments supplied by the caller.
    """
    site = runtime / "packages"
    package = row["entrypoint"]
    main = f"{package}/__main__.py"
    found_entrypoint = False
    _require(type(extra_bytes) is int and 0 <= extra_bytes <= 17 * 1024
             and bool(extra_bytes) == ("launch" in row))
    compressed = expanded = extra_bytes
    entries = 0
    for name, digest in row["files"].items():
        raw = _read(directory / name, _MAX - compressed, digest)
        compressed += len(raw)
        if name == "ca.pem":
            _write(runtime / "ca.pem", raw)
        elif name.endswith(".whl"):
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                for member in archive.infolist():
                    parts = member.filename.removesuffix("/").split("/")
                    entries += 1
                    expanded += member.file_size
                    _require(entries <= 8192 and expanded <= 2 * _MAX and len(parts) <= 32
                             and all(p not in {"", ".", ".."} and "\\" not in p and ":" not in p
                                     and p.isprintable() for p in parts)
                             and member.orig_filename == member.filename
                             and not parts[0].endswith(".data") and not parts[-1].endswith(".pth")
                             and stat.S_IFMT(member.external_attr >> 16) in (0, stat.S_IFREG, stat.S_IFDIR))
                    if not member.is_dir():
                        _write(site.joinpath(*parts), archive.read(member))
                if main in archive.namelist():
                    _require(not found_entrypoint)
                    try:
                        _bind_entrypoint(archive, name, package, site)
                    except (KeyError, OSError, UnicodeError, csv.Error):
                        raise ValueError("invalid local entrypoint metadata") from None
                    found_entrypoint = True
        else:
            _write(site / name, raw)
    _require(found_entrypoint
             and (site / "vade_sdk" / "transport.py").is_file()
             and (site / "websockets" / "asyncio" / "client.py").is_file())
    if "ca.pem" not in row["files"]:
        _write(runtime / "ca.pem", ssl.DER_cert_to_PEM_cert(certificate).encode("ascii"))
    venv.EnvBuilder(symlinks=True, with_pip=False).create(runtime / "env")
