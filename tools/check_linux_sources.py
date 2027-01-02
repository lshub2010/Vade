"""Offline v0.8.0-beta Linux archive comparison against an independently reviewed Git commit.

Never extract, import, build or run a packaged file. Native code and compiled
admin UI require their own build provenance and acceptance, not a Git blob check.
"""
from __future__ import annotations

import argparse
import io
import os
from pathlib import Path
import re
import subprocess
import tarfile

import beta_release as beta
from beta_release import commit, require


def git(root, *args, input=None):
    # Reviewer-owned, full offline clones, never .git directories from the packet.
    db = root / ".git"
    require(root.is_dir() and not root.is_symlink() and db.is_dir() and not db.is_symlink(),
            "expected a dedicated local clone")
    return subprocess.check_output(
        ["git", "--no-replace-objects", "--git-dir", str(db.resolve()), *args], input=input,
        env={"PATH": os.environ["PATH"], "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1",
             "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
    )


# Mirror the explicitly reviewed copy list. Never infer permission to ship a
# deployment file just because it happens to be present in the source tree.
PUBLIC = {
    "LICENSE", "NOTICE", "requirements.txt", "README.linux.md", "README.linux.zh-CN.md",
    "docs/DEPLOYMENT.md", "docs/DEPLOYMENT.zh-CN.md", "docs/PAIRING.md", "docs/QUICKSTART.md",
    "docs/rfc/RFC-0031-local-module-install.md", "protocol/core/python/vade_protocol.py",
    "protocol/core/python/README.md", "tools/package_core.sh",
} | {"deploy/" + name for name in (
    ".dockerignore", "Caddyfile", "Dockerfile", "README.md", "container.toml.example",
    "container_health.py", "container_verify.py", "check_service.py", "start_local.py", "local-cp312-x64.txt",
    "core.toml.example", "docker-compose.yml", "env.example", "docker-compose.production.yml", "docker-compose.modules.yml",
    "modules.env.example", "nginx.conf", "systemd/vade-core.service",
)}


def stamps():
    return {
        "core/vade/__init__.py": ("__version__", "0.2.0-beta.1", beta.TAG[1:]),
        "sdk/python/pyproject.toml": ("version", "0.1.0", beta.BETA_SDK),
        "sdk/python/vade_sdk/__init__.py": ("__version__", "0.1.0", beta.BETA_SDK),
    }


NATIVE = "protocol/core/python/libvade_protocol.so"


def expected_sources(root: Path, sha: str) -> dict[str, bytes]:
    """Read commit objects, never HEAD worktree contents or index overrides."""
    require(git(root, "cat-file", "-t", commit(sha)) == b"commit\n", "expected a Core commit object")
    rows = git(root, "ls-tree", "-r", "-z", "-l", sha, "--",
               "core", "sdk/python", "schema", *sorted(PUBLIC))
    records = {}
    size = 0
    for row in rows.split(b"\0"):
        if not row:
            continue
        meta, raw = row.split(b"\t", 1)
        name = raw.decode("utf-8")
        if name.startswith("core/tests/"):
            continue
        mode, kind, oid, length = meta.split()
        require(kind == b"blob" and mode in (b"100644", b"100755"), "expected regular Git file")
        require(name not in records and (name in PUBLIC or name.startswith(("core/", "sdk/python/", "schema/"))),
                "unexpected Git path in Linux runtime")
        records[name] = (oid, int(length))
        size += int(length)
    require(PUBLIC | set(stamps()) | {"core/vade/__main__.py", "schema/manifest.schema.json"}
            <= records.keys(), "missing required source for Linux runtime")
    require(size <= 32 * 1024**2 and len(records) <= 4096, "review changed runtime size limits")
    request = b"".join(oid + b"\n" for oid, _ in records.values())
    batch = io.BytesIO(git(root, "cat-file", "--batch", input=request))
    files = {}
    for name, (oid, length) in records.items():
        require(batch.readline() == oid + b" blob %d\n" % length, "unexpected Git blob response")
        files[name] = batch.read(length)
        require(batch.read(1) == b"\n", "incomplete Git payload")
    require(not batch.read(1), "trailing Git data")

    for name, (key, old, new) in stamps().items():
        original = f'{key} = "{old}"'.encode()
        require(re.findall(rb"^" + key.encode() + rb"\s*=.*$", files[name], re.M) == [original],
                f"unexpected version marker in {name}")
        files[name] = re.sub(rb"^" + re.escape(original) + b"$", f'{key} = "{new}"'.encode(),
                             files[name], flags=re.M)
    for lang in ("", ".zh-CN"):
        files[f"README{lang}.md"] = files.pop(f"README.linux{lang}.md")
    # This is a literal, single-quoted here-document. Never run the build script.
    installers = re.findall(rb"""^cat > "\$\{STAGE\}/install\.sh" <<'INSTALL'\n(.*?)^INSTALL$""",
                            files.pop("tools/package_core.sh"), re.M | re.S)
    require(len(installers) == 1 and installers[0], "review changed install.sh generator")
    files["install.sh"] = installers[0]
    return files


def compare_sources(archive: Path, arch: str, expected: dict[str, bytes]) -> None:
    """After beta.check_core's outer checks, require exact static file coverage."""
    prefix = beta.CORES[arch].removesuffix(".tar.gz") + "/"
    seen = set()
    with tarfile.open(archive, "r|gz") as stream:
        for member in stream:
            if member.isdir() and member.name == prefix[:-1]:
                continue
            name = member.name.removeprefix(prefix)
            require(member.name.startswith(prefix) and not {"", ".", ".."}.intersection(name.split("/"))
                    and "\\" not in name, "noncanonical Linux archive path")
            if member.isdir():
                continue
            require(member.type in (tarfile.REGTYPE, tarfile.AREGTYPE), "not a regular Linux file")
            if name == NATIVE or name.startswith("admin-ui/dist/"):
                continue
            require(name in expected and name not in seen, "unexpected or duplicate Linux source file")
            data = expected[name]
            require(member.size == len(data) and stream.extractfile(member).read(len(data) + 1) == data,
                    f"Linux archive differs from reviewed source: {name}")
            seen.add(name)
    require(seen == expected.keys(), "Linux archive is missing reviewed source files")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repository", type=Path)
    parser.add_argument("commit", help="independently reviewed full Core commit")
    parser.add_argument("archive", type=Path)
    parser.add_argument("--sha256", required=True, help="independently obtained archive SHA-256")
    parser.add_argument("--tag", choices=tuple(beta.COORDINATED), default=beta.COORDINATED_BETA)
    args = parser.parse_args()
    beta.select_lane(args.tag)
    names = {name: arch for arch, name in beta.CORES.items()}
    require(args.archive.name in names, "expected the original Linux archive name")
    arch = names[args.archive.name]
    require(beta.digest(args.archive) == args.sha256, "Linux archive SHA-256 mismatch")
    expected = expected_sources(args.repository, args.commit)
    beta.check_core(args.archive, arch)
    compare_sources(args.archive, arch, expected)
    print(f"{arch}: {len(expected)} static files match {args.commit}; "
          "native and compiled UI provenance not established. Not approval to publish.")


if __name__ == "__main__":
    main()
