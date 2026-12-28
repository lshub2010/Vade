"""Stage and reverify an exact v0.8.0-beta receipt; never write a Git ref or release."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile

from check_beta_packages import inspect_python_packages
from checkout_ci_module import REPOS, commit, distinct, validate
from stamp_sdk_version import BASELINE, COORDINATED, COORDINATED_BETA, NUMBERED_BETA

RECEIPT = "release-sources.json"
SUMS = "SHA256SUMS"
SERVER = "server-sources.json"
NUMBERED_BRANCH = "release/v0.8.0-beta.1"


def select_lane(tag):
    """Process-local CLI policy selected by the operator, never by a downloaded receipt."""
    global TAG, BETA_SDK, BETA_MODULE, MANIFEST, CLIENT, CORES, SERVER_NAME
    if tag not in COORDINATED:
        raise ValueError("unknown coordinated release")
    TAG = tag
    BETA_SDK, BETA_MODULE = COORDINATED[tag]
    version = tag[1:]
    MANIFEST = f"vade-ui-{version}-manifest.json"
    CLIENT = {f"vade-ui-{version}-{suffix}" for suffix in
              ("android.apk", "windows-x64.zip", "windows-x64.msi", "web.zip")}
    CORES = {arch: f"vade-core-{version}-linux-{arch}.tar.gz" for arch in ("x86_64", "aarch64")}
    SERVER_NAME = f"vade-{version}-server"


# Existing unsuffixed commands keep their historical behavior. Numbered CLI
# usage must explicitly pass --tag before the operation.
select_lane(COORDINATED_BETA)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size, f"missing regular file: {path}")
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=distinct)


def exact(root, names):
    require(root.is_dir() and not root.is_symlink(), f"unexpected path: {root}")
    require({p.name for p in root.iterdir()} == names, f"wrong contents: {root}")
    for name in names:
        digest(root / name)


def package(name, version):
    stem = f"{name.replace('-', '_')}-{version}"
    return {stem + ".tar.gz", stem + "-py3-none-any.whl"}


def files():
    result = set(CORES.values()) | CLIENT | {MANIFEST, RECEIPT} | package("vade_sdk", BETA_SDK)
    for m in BASELINE:
        result.update(package(m + "-module", BETA_MODULE) | {m + "-manifest.json"})
    return result


def check_ci(receipt, core):
    require(isinstance(receipt, dict) and set(receipt) == {"core", "modules"}, "bad CI schema")
    require(receipt["core"] == commit(core), "different Core than CI")
    return validate(receipt["modules"])


def tag_commit(repo):
    ref = f"refs/tags/{TAG}"
    peeled = ref + "^{}"
    rows = subprocess.check_output([
        "git", "ls-remote", "--exit-code", "--tags",
        f"https://github.com/lshub2010/{repo}.git", ref, peeled,
    ], text=True)
    refs = distinct([(name, commit(sha)) for sha, name in
                     (line.split("\t") for line in rows.splitlines())])
    require(set(refs) in ({ref}, {ref, peeled}), f"unexpected tag response: {repo}")
    return refs.get(peeled, refs[ref])


def preflight(root, core):
    # Check before executing *any* module build hook. The checkout and stage
    # jobs recheck this same map to catch ref changes after ls-remote.
    exact(root, {"module-shas.json"})
    pins = check_ci(read(root / "module-shas.json"), core)
    for repo, module in sorted(REPOS.items()):
        require(tag_commit(repo) == pins[module], f"{repo} tag differs from CI")
    return pins


def check_client(root, expected, core, client):
    require(digest(root / MANIFEST) == expected, "client approval digest mismatch")
    receipt = read(root / MANIFEST)
    require(set(receipt) == {"tag", "client", "core", "run_id", "files"}, "bad client receipt shape")
    require(receipt["tag"] == TAG and receipt["core"] == commit(core)
            and receipt["client"] == commit(client), "wrong client/core tag or source")
    require(isinstance(receipt["run_id"], str) and re.fullmatch(r"[1-9][0-9]*", receipt["run_id"]),
            "bad client build run")
    require(receipt["files"] == {name: digest(root / name) for name in CLIENT}, "wrong client assets")


def client_check(root, expected, core, checkout):
    exact(root, CLIENT | {MANIFEST})
    client = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True).strip()
    gitlink = subprocess.check_output(
        ["git", "ls-tree", "HEAD", "contracts/vade"], cwd=checkout, text=True,
    )
    require(gitlink == f"160000 commit {commit(core)}\tcontracts/vade\n", "wrong client Core gitlink")
    check_client(root, expected, core, client)


def check_core(archive, arch):
    prefix = CORES[arch].removesuffix(".tar.gz") + "/"
    with tarfile.open(archive, "r:gz") as tar:
        entries = {}
        for member in tar:
            require(member.isdir() or member.isfile(), "non-regular entry in Core archive")
            require((member.name == prefix.rstrip("/") or member.name.startswith(prefix))
                    and ".." not in Path(member.name).parts, "wrong archive root")
            require(member.name not in entries, "duplicate Core archive member")
            entries[member.name] = member

        def grab(name):
            entry = entries[prefix + name]
            require(entry.isfile() and entry.size > 0, f"missing archive runtime: {name}")
            return tar.extractfile(entry).read(65536)

        for name, version in (("core/vade/__init__.py", TAG[1:]),
                              ("sdk/python/vade_sdk/__init__.py", BETA_SDK)):
            matches = re.findall(rb'^__version__\s*=.*$', grab(name), re.M)
            require(matches == [f'__version__ = "{version}"'.encode()], f"wrong runtime version: {name}")
        grab("admin-ui/dist/index.html")
        elf = grab("protocol/core/python/libvade_protocol.so")
        require(elf[:6] == b"\x7fELF\x02\x01" and int.from_bytes(elf[18:20], "little")
                == {"x86_64": 62, "aarch64": 183}[arch], "wrong native architecture")


def sums(root):
    return "".join(f"{digest(root / name)}  {name}\n" for name in sorted(files())).encode()


def verify(root, expected, core):
    exact(root, files() | {SUMS})
    require(digest(root / SUMS) == expected, "reviewed SHA256SUMS digest mismatch")
    require((root / SUMS).read_bytes() == sums(root), "checksum or asset mismatch")
    receipt = read(root / RECEIPT)
    require(set(receipt) == {"tag", "core", "client", "modules", "client_manifest_sha256", "ci_run_id"}
            and receipt["tag"] == TAG and receipt["core"] == commit(core), "wrong release receipt")
    require(re.fullmatch(r"[1-9][0-9]*", receipt["ci_run_id"]), "missing CI run")
    validate(receipt["modules"])
    check_client(root, receipt["client_manifest_sha256"], core, receipt["client"])
    if TAG == NUMBERED_BETA:
        inspect_python_packages(root, BETA_SDK, BETA_MODULE, BASELINE)
    for arch, name in CORES.items():
        check_core(root / name, arch)


def server_files():
    return files() - CLIENT - {MANIFEST, RECEIPT}


def copy_server_parts(src, out, pins):
    groups = {"sdk": package("vade_sdk", BETA_SDK)}
    groups.update({"core-" + arch: {name} for arch, name in CORES.items()})
    for m in BASELINE:
        folder = "module-" + m
        groups[folder] = package(m + "-module", BETA_MODULE) | {"manifest.json", "commit.txt"}
        require((src / folder / "commit.txt").read_text().strip() == pins[m], f"{m} differs from CI")
    out.mkdir()
    for group, names in groups.items():
        exact(src / group, names)
        for name in names - {"commit.txt"}:
            renamed = group.removeprefix("module-") + "-manifest.json" if name == "manifest.json" else name
            shutil.copyfile(src / group / name, out / renamed)


def server_receipt(root, core, run):
    """Private intermediate only. Never publish this receipt alongside the release."""
    exact(root, server_files() | {SERVER})
    require((root / SERVER).stat().st_size <= 1024**2, "oversized server receipt")
    result = read(root / SERVER)
    require(isinstance(result, dict)
            and set(result) == {"tag", "core", "modules", "ci_run_id", "build_run_id",
                                "client_manifest_sha256", "files"}
            and result["tag"] == TAG and result["core"] == commit(core)
            and result["build_run_id"] == run, "bad server receipt")
    for key in ("ci_run_id", "build_run_id"):
        require(isinstance(result[key], str) and re.fullmatch(r"[1-9][0-9]*", result[key]),
                "invalid server run")
    fingerprint = result["client_manifest_sha256"]
    require(isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", fingerprint),
            "bad candidate client digest")
    validate(result["modules"])
    require(result["files"] == {name: digest(root / name) for name in server_files()},
            "server asset mismatch")
    if TAG == NUMBERED_BETA:
        inspect_python_packages(root, BETA_SDK, BETA_MODULE, BASELINE)
    for arch, name in CORES.items():
        check_core(root / name, arch)
    return result


def prepare(src, out, core, client_digest, ci_run_id, run):
    """Freeze the 25 server-side bytes without fetching any public client release."""
    exact(src / "candidate-module-shas", {"module-shas.json"})
    pins = check_ci(read(src / "candidate-module-shas/module-shas.json"), core)
    copy_server_parts(src, out, pins)
    (out / SERVER).write_text(json.dumps({
        "tag": TAG, "core": core, "modules": pins, "ci_run_id": ci_run_id, "build_run_id": run,
        "client_manifest_sha256": client_digest,
        "files": {name: digest(out / name) for name in server_files()},
    }, sort_keys=True) + "\n", encoding="utf-8")
    server_receipt(out, core, run)
    print(f"Review separately: server receipt SHA256 {digest(out / SERVER)}")


def finish(out, client_root, core, client_digest, ci_run_id, pins):
    exact(client_root, CLIENT | {MANIFEST})
    client = read(client_root / MANIFEST)["client"]
    check_client(client_root, client_digest, core, client)
    for name in CLIENT | {MANIFEST}:
        shutil.copyfile(client_root / name, out / name)
    # Explicit LF bytes: offline reviewers and the hosted job may run on different OSes.
    (out / RECEIPT).write_bytes((json.dumps({
        "tag": TAG, "core": core, "modules": pins, "client": client,
        "client_manifest_sha256": client_digest, "ci_run_id": ci_run_id,
    }, sort_keys=True) + "\n").encode())
    (out / SUMS).write_bytes(sums(out))
    reviewed = digest(out / SUMS)
    verify(out, reviewed, core)
    return reviewed


def combine(server, client_root, out, core, run, approved_server):
    require(digest(server / SERVER) == approved_server, "server approval digest mismatch")
    info = server_receipt(server, core, run)
    out.mkdir()
    for name in server_files():
        shutil.copyfile(server / name, out / name)
    return finish(out, client_root, core, info["client_manifest_sha256"], info["ci_run_id"], info["modules"])


def reproduce(server, client_root, checkout, out, core, run, approved_server, expected):
    """Promotion may only reuse the independently accepted, prepublication bytes."""
    reviewed = combine(server, client_root, out, core, run, approved_server)
    require(reviewed == expected, "aggregate differs from the prepublication checksums")
    client_check(client_root, digest(out / MANIFEST), core, checkout)
    verify(out, expected, core)


def assemble(src, out, core, client_digest, ci_run_id):
    # Retain the original local, all-parts interface. Never a promotion input by itself.
    pins = check_ci(read(src / "candidate-module-shas/module-shas.json"), core)
    copy_server_parts(src, out, pins)
    reviewed = finish(out, src / "client", core, client_digest, ci_run_id, pins)
    print(f"Review independently before promotion: SHA256SUMS digest {reviewed}")


if __name__ == "__main__":
    argv = sys.argv[1:]
    if argv[:1] == ["--tag"] and len(argv) >= 2:
        select_lane(argv[1])
        argv = argv[2:]
    match argv:
        case ["ci-pins", root, core] if TAG == NUMBERED_BETA:
            path = Path(root)
            exact(path, {"module-shas.json"})
            print(json.dumps(check_ci(read(path / "module-shas.json"), core), sort_keys=True,
                             separators=(",", ":")))
        case ["promotion-tags", server, core, run, approved] if TAG == NUMBERED_BETA:
            path = Path(server)
            require(digest(path / SERVER) == approved, "unapproved server receipt")
            info = server_receipt(path, core, run)
            require(tag_commit("Vade") == commit(core), "Core tag differs from candidate")
            for repo, module in sorted(REPOS.items()):
                require(tag_commit(repo) == info["modules"][module], "module tag differs from CI")

        case ["verify-tags", root, expected, core] if TAG == NUMBERED_BETA:
            path = Path(root)
            verify(path, expected, core)
            receipt = read(path / RECEIPT)
            pins = {"Vade": core, "vade-client": receipt["client"]}
            pins.update({repo: receipt["modules"][module] for repo, module in REPOS.items()})
            for repo, sha in pins.items():
                require(tag_commit(repo) == sha, f"{repo} tag differs from approved candidate")
        case ["preflight", root, core]:
            print(json.dumps(preflight(Path(root), core), separators=(",", ":"), sort_keys=True))
        case ["client", root, expected, core, checkout]:
            client_check(Path(root), expected, core, Path(checkout))
        case ["prepare", src, out, core, client_digest, ci_run_id, run]:
            prepare(Path(src), Path(out), core, client_digest, ci_run_id, run)
        case ["reproduce", server, client, checkout, out, core, run, approved_server, expected]:
            reproduce(Path(server), Path(client), Path(checkout), Path(out), core, run, approved_server, expected)
        case ["stage", root, out, core, expected, run_id]:
            assemble(Path(root), Path(out), core, expected, run_id)
        case ["verify", root, expected, core]:
            verify(Path(root), expected, core)
        case _:
            raise SystemExit("expected preflight, client, prepare, reproduce, stage, or verify")
