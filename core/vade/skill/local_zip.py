"""RFC-0033's *local* upload profile. No general-purpose file extraction.

Read only the small, explicit classic ZIP subset in the RFC. Checking local
records as well as the central directory lets us independently bound the
actual DEFLATE output and reject unused/ambiguous bytes. The generic path /
URL loader remains separate and is never used as a fallback.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..errors import VadeError
from .contract import Contract

MAX_ZIP = 1 << 20
MAX_FILE = 64 << 10
MAX_DIRECTORY = 8 << 10
MAX_HEADER = 8 << 10
MAX_RESPONSE = 5 << 20
NAMESPACE = ".local-zip"
STAMP = ".zip-review"
REVIEW_ID = ".zip-review-id"
_END = struct.Struct("<4s4H2IH")
_CENTRAL = struct.Struct("<4s6H3I5H2I")
_LOCAL = struct.Struct("<4s5H3I2H")
_DESCRIPTOR = struct.Struct("<4s3I")
_BASE = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"
_REFERENCE = re.compile(rf"references/{_BASE}\.(md|txt)")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]")


def _require(ok: bool, message: str = "unsupported or corrupt local skill ZIP") -> None:
    if not ok:
        raise VadeError("INVALID_ARGUMENT", message)


def _text(raw: bytes) -> str:
    text = raw.decode("utf-8")
    _require(not _CONTROL.search(text) and not text.lstrip("\ufeff").startswith("#!"),
             "expected plain UTF-8 skill text")
    return text


def _header(text: str) -> None:
    """Bound the YAML grammar *before* the usual C-11 safe_load + validation."""
    lines = text.lstrip("\ufeff").splitlines(keepends=True)
    end = next((i for i, line in enumerate(lines[1:], 1)
                if line.strip() in ("---", "...")), None)
    _require(bool(lines) and lines[0].strip() == "---" and end is not None,
             "missing SKILL.md frontmatter")
    raw = "".join(lines[1:end])
    _require(len(raw.encode()) <= MAX_HEADER, "SKILL.md frontmatter exceeds 8 KiB")
    depth, key = 0, True
    fields: set[str] = set()
    for event in yaml.parse(raw, Loader=yaml.SafeLoader):
        _require(getattr(event, "anchor", None) is None and getattr(event, "tag", None) is None)
        if isinstance(event, yaml.MappingStartEvent):
            _require(depth == 0)
            depth = 1
        elif isinstance(event, yaml.SequenceStartEvent):
            _require(depth == 1 and not key)
            depth = 2
        elif isinstance(event, yaml.SequenceEndEvent):
            depth, key = 1, True
        elif isinstance(event, yaml.ScalarEvent):
            _require(depth in (1, 2) and not _CONTROL.search(event.value))
            if depth == 1:
                if key:
                    _require(event.value not in fields and event.value != "<<")
                    fields.add(event.value)
                key = not key


def validate_document(text: str) -> None:
    try:
        _header(text)
    except (yaml.YAMLError, ValueError, RecursionError):
        raise VadeError("INVALID_ARGUMENT", "invalid bounded skill frontmatter") from None


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class Archive:
    sha256: str
    document: str
    references: dict[str, bytes]

    def _manifest(self, *, show_text: bool = False) -> list[dict[str, Any]]:
        files = {"SKILL.md": self.document.encode(), **self.references}
        rows = []
        for name, raw in sorted(files.items()):
            row = {"path": name, "bytes": len(raw), "sha256": _sha(raw)}
            if show_text and name != "SKILL.md":
                row["text"] = raw.decode("utf-8")
            rows.append(row)
        return rows

    @property
    def stamp(self) -> str:
        # C-11 meta.json remains unchanged. Also bind every reference and
        # the original envelope: a different ZIP of identical text is NOT it.
        manifest = json.dumps(self._manifest(), sort_keys=True, separators=(",", ":"))
        return self.sha256 + ":" + _sha(manifest.encode())

    def review(self, review_id: str) -> dict[str, Any]:
        return {"sha256": self.sha256, "etag": f'"skill-zip-v1-{review_id}"',
                "document": self.document, "entries": self._manifest(show_text=True)}


def _inflate(data: bytes, method: int, expected: int, crc: int) -> bytes:
    if method == 8:
        stream = zlib.decompressobj(-15)
        data = stream.decompress(data, expected + 1)
        _require(stream.eof and not stream.unused_data and not stream.unconsumed_tail)
    _require(len(data) == expected and zlib.crc32(data) == crc)
    return data


def _entries(payload: bytes, contract: Contract) -> dict[str, bytes]:
    end = len(payload) - _END.size
    _require(end > 0 and len(payload) <= MAX_ZIP)
    sig, disk, start, here, count, size, offset, comment = _END.unpack_from(payload, end)
    _require(sig == b"PK\x05\x06" and disk == start == comment == 0 and here == count)
    _require(0 < count <= min(32, contract.max_entries), "expected 1–32 ZIP entries")
    _require(size <= MAX_DIRECTORY and offset + size == end)
    cursor = offset
    position = total = 0
    names: set[str] = set()
    files: dict[str, bytes] = {}
    # Require contiguous records in directory order, no prefixes, extra
    # fields, comments, ZIP64, alternate names or unsigned descriptors.
    for _ in range(count):
        (sig, maker, version, flags, method, mtime, mdate, crc, packed, length,
         n, extra, comment, disk, _attr, external, local) = _CENTRAL.unpack_from(payload, cursor)
        _require(sig == b"PK\x01\x02" and disk == extra == comment == 0 and local == position)
        _require(maker >> 8 in (0, 3) and version <= 20 and method in (0, 8))
        _require(not flags & ~(0x808 | (6 if method == 8 else 0)))
        _require(0 < n <= 96 and length <= MAX_FILE, "invalid ZIP name or file over 64 KiB")
        _require(total + length <= min(5 << 20, contract.max_uncompressed_bytes))
        cursor += _CENTRAL.size
        raw_name = payload[cursor:cursor + n]
        cursor += n
        name = raw_name.decode("ascii")
        _require(cursor <= end and name.casefold() not in names, "duplicate ZIP path")
        names.add(name.casefold())
        directory = name.endswith("/")
        mode = external >> 16
        _require(stat.S_IFMT(mode) in (0, stat.S_IFDIR if directory else stat.S_IFREG))
        _require(not external & 0xffff & ~(0x31 if directory else 0x21))
        if directory:
            _require(length == 0 and re.fullmatch(_BASE + "/", name) is not None)
        else:
            _require(not mode & 0o111, "executable ZIP entries are not allowed")
            base = name.rsplit("/", 1)[-1].lower()
            _require(base not in contract.forbidden_names and not base.endswith(tuple(contract.forbidden_suffixes)))
            _require(name == "SKILL.md" or re.fullmatch(_BASE + r"/SKILL\.md", name) is not None
                     or _REFERENCE.fullmatch(name) is not None and base != "skill.md",
                     "expected SKILL.md and optional text references")
        header = _LOCAL.unpack_from(payload, position)
        _require(header[:6] == (b"PK\x03\x04", version, flags, method, mtime, mdate))
        _require(header[6:9] == ((0, 0, 0) if flags & 8 else (crc, packed, length)))
        _require(header[9:] == (n, 0))
        position += _LOCAL.size
        _require(payload[position:position + n] == raw_name)
        position += n
        _require(position + packed <= offset)
        raw = _inflate(payload[position:position + packed], method, length, crc)
        position += packed
        if flags & 8:
            _require(_DESCRIPTOR.unpack_from(payload, position) == (b"PK\x07\x08", crc, packed, length))
            position += _DESCRIPTOR.size
        total += len(raw)
        files[name] = raw
    _require(cursor == end and position == offset)
    return files


def decode(payload: bytes, contract: Contract) -> Archive:
    try:
        files = _entries(payload, contract)
        documents = [name for name in files if name.rsplit("/", 1)[-1] == "SKILL.md"]
        _require(len(documents) == 1, "expected exactly one SKILL.md")
        name = documents[0]
        _require(len(name.split("/")) <= contract.max_skill_md_depth)
        document = _text(files.pop(name))
        validate_document(document)
        if "/" in name:
            wrapper = name.split("/")[0]
            _require(wrapper.lower() not in contract.reserved_names)
            files.pop(wrapper + "/", None)
            _require(not files, "wrapped SKILL.md must be the only file")
        elif files.pop("references/", None) is not None:
            _require(bool(files), "empty references directory")
        for path, data in files.items():
            _require(_REFERENCE.fullmatch(path) is not None)
            _text(data)
        return Archive(_sha(payload), document, files)
    except (ValueError, OverflowError, RecursionError, struct.error, zlib.error, yaml.YAMLError):
        raise VadeError("INVALID_ARGUMENT", "unsupported or corrupt local skill ZIP") from None


def _read_file(path: Path, limit: int) -> bytes:
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= limit)
    with path.open("rb") as inp:
        data = inp.read(limit + 1)
    _require(len(data) == info.st_size)
    return data


def read_stamp(directory: Path, *, required: bool = False) -> str:
    """Missing evidence is invalid in the ZIP namespace, legacy elsewhere."""
    # The namespace, not the presence of either receipt file, owns
    # provenance. Loss of both is still a damaged ZIP, never a legacy skill.
    if not (os.path.lexists(directory / STAMP) or os.path.lexists(directory / REVIEW_ID)):
        return "invalid" if required else ""
    try:
        fingerprint = _read_file(directory / STAMP, 129).decode("ascii")
        review_id = _read_file(directory / REVIEW_ID, 64).decode("ascii")
        value = fingerprint + ":" + review_id
        return value if re.fullmatch("[0-9a-f]{64}(:[0-9a-f]{64}){2}", value) else "invalid"
    except (OSError, UnicodeError, VadeError):
        return "invalid"


def _read_meta(directory: Path) -> dict[str, Any]:
    meta = json.loads(_read_file(directory / "meta.json", MAX_HEADER))
    _require(isinstance(meta, dict) and meta.get("origin") == "install" and meta.get("status") == "pending"
             and type(meta.get("revision")) is int and meta["revision"] >= 0)
    return meta


def pending_revision(directory: Path) -> int:
    try:
        return _read_meta(directory)["revision"]
    except (OSError, ValueError, VadeError, RecursionError):
        raise VadeError("TOOL_CONFLICT", "pending ZIP review changed; inspect the proposal") from None


def pending_archive(directory: Path, stamp: str, revision: int) -> Archive:
    """Rebuild from private pending bytes, never from paths in the receipt."""
    try:
        _require(bool(re.fullmatch("[0-9a-f]{64}(:[0-9a-f]{64}){2}", stamp)))
        _require(not directory.is_symlink() and not directory.parent.is_symlink())
        _require(read_stamp(directory, required=True) == stamp)
        refs: dict[str, bytes] = {}
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name == "references":
                    _require(entry.is_dir(follow_symlinks=False))
                    with os.scandir(directory / "references") as children:
                        for child in children:
                            key = "references/" + child.name
                            _require(len(refs) < 31 and _REFERENCE.fullmatch(key) is not None)
                            refs[key] = _read_file(directory / key, MAX_FILE)
                    _require(bool(refs))
                else:
                    _require(entry.name in {"SKILL.md", "meta.json", STAMP, REVIEW_ID}
                             and entry.is_file(follow_symlinks=False))
        text = _text(_read_file(directory / "SKILL.md", MAX_FILE))
        meta = _read_meta(directory)
        _require(meta.get("sha256") == _sha(text.encode()) and meta["revision"] == revision)
        archive = Archive(stamp[:64], text, refs)
        _require(archive.stamp == stamp[:129])
        return archive
    except (VadeError, OSError, ValueError, RecursionError):
        raise VadeError("TOOL_CONFLICT", "pending ZIP review changed; inspect the proposal") from None
