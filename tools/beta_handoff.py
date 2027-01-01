"""Offline comparison of independently acquired pre-release inputs (optional fresh output only).

No credentials, network, checkout, execution of artifact code, tags or publishing.
A matching receipt is consistency evidence, NOT a GitHub signature or authorization.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import shutil
import tempfile
import struct
import sys
import tomllib
import zipfile

import beta_release as beta
from beta_release import commit, distinct, require
from check_linux_sources import compare_sources, expected_sources, git

CORE = "lshub2010/Vade"
CLIENT = "lshub2010/vade-client"
CI_FILE = "module-shas.json"
META_LIMIT = 1024 * 1024
COMPRESSED_META_LIMIT = META_LIMIT + 64 * 1024
ASSET_LIMIT = 2 * 1024**3
DIRECTORY_LIMIT = 256 * 1024
EOCD = struct.Struct("<4s4H2IH")
ZIP64_LOCATOR = struct.Struct("<4sIQI")
ZIP64_EOCD = struct.Struct("<4sQ2H2I4Q")


def positive(value):
    require(type(value) is int and value > 0, "expected a positive integer")
    return value


def read_json(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= META_LIMIT,
            "expected a small regular JSON file")
    body = beta.read(path)
    require(isinstance(body, dict), "expected a JSON object")
    return body


def groups(root, names):
    require(root.is_dir() and not root.is_symlink()
            and {p.name for p in root.iterdir()} == names, "unexpected handoff inputs")


def check_zip_directory(stream, expected_count):
    """Bound the reads and entry allocations done by ZipFile's constructor."""
    length = stream.seek(0, os.SEEK_END)
    require(EOCD.size <= length <= ASSET_LIMIT, "invalid artifact ZIP size")
    start = max(0, length - EOCD.size - 65535)
    stream.seek(start)
    tail = stream.read(length - start)
    marker = b"PK\x05\x06"
    index = len(tail) - EOCD.size
    # Match the stdlib's no-comment fast path, otherwise its last-marker search.
    if tail[index:index + 4] != marker or tail[-2:] != b"\0\0":
        index = tail.rfind(marker)
    require(0 <= index <= len(tail) - EOCD.size, "missing ZIP end-of-directory record")
    _, disk, directory_disk, disk_count, count, size, offset, comment = EOCD.unpack_from(tail, index)
    require(index + EOCD.size + comment == len(tail), "wrong ZIP end-of-directory length")
    require(disk == directory_disk == 0, "multi-disk ZIP is not a handoff artifact")
    end = start + index

    # The stdlib looks for this locator even if no classic value is a sentinel.
    if end >= ZIP64_LOCATOR.size:
        stream.seek(end - ZIP64_LOCATOR.size)
        signature, record_disk, record, disks = ZIP64_LOCATOR.unpack(stream.read(ZIP64_LOCATOR.size))
        if signature == b"PK\x06\x07":
            end -= ZIP64_LOCATOR.size + ZIP64_EOCD.size
            require(record_disk == 0 and disks == 1 and record == end and end >= 0,
                    "invalid ZIP64 directory locator")
            stream.seek(end)
            fields = ZIP64_EOCD.unpack(stream.read(ZIP64_EOCD.size))
            require(fields[:2] == (b"PK\x06\x06", ZIP64_EOCD.size - 12)
                    and fields[4:6] == (0, 0), "unsupported ZIP64 end-of-directory record")
            expanded = fields[6:]
            for legacy, maximum, value in zip((disk_count, count, size, offset),
                                               (65535, 65535, 2**32 - 1, 2**32 - 1), expanded):
                require(legacy in (maximum, value), "inconsistent ZIP64 directory metadata")
            disk_count, count, size, offset = expanded

    require(disk_count == count == expected_count, "wrong ZIP directory entry count")
    require(46 * count <= size <= DIRECTORY_LIMIT, "ZIP central directory exceeds handoff size limits")
    require(offset + size == end, "invalid ZIP central directory bounds")

    # Verify the physical count too: bogus footer counts must not make ZipFile
    # allocate entries for a larger directory. No filename/extra fields are read.
    cursor = offset
    for _ in range(count):
        require(cursor + 46 <= end, "truncated ZIP directory entry")
        stream.seek(cursor)
        header = stream.read(46)
        require(len(header) == 46 and header[:4] == b"PK\x01\x02", "invalid ZIP directory entry")
        cursor += 46 + sum(struct.unpack_from("<3H", header, 28))
    require(cursor == end, "ZIP directory contains trailing data or extra entries")


def zip_data(path, names, metadata):
    """Read only the single named JSON payload; stream the other files into hashes."""
    with path.open("rb") as source:
        check_zip_directory(source, len(names))
        return read_zip_data(source, names, metadata)


def read_zip_metadata(archive, entry):
    require(entry.file_size <= META_LIMIT, "oversized ZIP metadata")
    require(0 < entry.compress_size <= COMPRESSED_META_LIMIT, "oversized or empty compressed ZIP metadata")
    # ZipExtFile.read(n) bounds how much deflate output is requested; never
    # issue an unrestricted read based just on the directory's declared size.
    with archive.open(entry) as stream:
        raw = stream.read(META_LIMIT + 1)
    require(len(raw) == entry.file_size, "ZIP metadata size differs from directory")
    return raw


def read_zip_data(source, names, metadata):
    with zipfile.ZipFile(source) as archive:
        entries = archive.infolist()
        require(len(entries) == len(names) and {i.orig_filename for i in entries} == names,
                "missing, duplicate or unexpected ZIP member")
        require(sum(i.file_size for i in entries) <= ASSET_LIMIT, "oversized artifact")
        hashes = {}
        for entry in entries:
            require(entry.filename == entry.orig_filename and entry.file_size > 0
                    and not entry.flag_bits & 1 and entry.compress_type in (0, 8)
                    and stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG),
                    "invalid ZIP member")
            if entry.filename == metadata:
                raw = read_zip_metadata(archive, entry)
            else:
                with archive.open(entry) as stream:
                    hashes[entry.filename] = hashlib.file_digest(stream, "sha256").hexdigest()
        data = json.loads(raw, object_pairs_hook=distinct)
        require(isinstance(data, dict), "expected an object in artifact")
        return data, hashlib.sha256(raw).hexdigest(), hashes


def envelope(directory, repo, sha, *, server=False):
    groups(directory, {"run.json", "artifact.json", "artifact.zip"})
    run = read_json(directory / "run.json")
    artifact = read_json(directory / "artifact.json")
    run_id = positive(run["id"])
    repository_id = positive(run["repository"]["id"])
    for owner in (run["repository"], run["head_repository"]):
        require(owner["full_name"] == repo and positive(owner["id"]) == repository_id,
                "wrong repository or fork")
    workflow = "ci" if repo == CORE and not server else "release"
    if server and beta.TAG == beta.NUMBERED_BETA:
        workflow = "beta1-candidate"
    if beta.TAG == beta.NUMBERED_BETA:
        require(run["run_attempt"] == 1, "numbered handoff must use first-attempt inputs")
        require(run["head_branch"] == beta.NUMBERED_BRANCH, "wrong numbered candidate branch")
        if repo == CLIENT:
            require(run["workflow_id"] == 419144835, "wrong registered client candidate workflow")
    require(run["path"] == f".github/workflows/{workflow}.yml" and run["head_sha"] == sha
            and run["event"] == "workflow_dispatch" and run["status"] == "completed"
            and run["conclusion"] == "success", "wrong workflow, source or outcome")
    expected = "candidate-module-shas" if repo == CORE else f"vade-client-{sha}-{run_id}"
    if server:
        require(repo == CORE and run["head_branch"] == (beta.NUMBERED_BRANCH if beta.TAG == beta.NUMBERED_BETA
                                                         else beta.TAG), "wrong server build ref")
        expected = beta.SERVER_NAME
    origin = artifact["workflow_run"]
    require(artifact["name"] == expected and artifact["expired"] is False
            and positive(origin["id"]) == run_id and origin["head_sha"] == sha
            and positive(origin["repository_id"]) == repository_id
            and positive(origin["head_repository_id"]) == repository_id,
            "artifact is not from the required run")
    path = directory / "artifact.zip"
    require(positive(artifact["size_in_bytes"]) <= ASSET_LIMIT and path.is_file()
            and not path.is_symlink() and path.stat().st_size == artifact["size_in_bytes"],
            "artifact size mismatch")
    digest = beta.digest(path)
    require(artifact["digest"] == "sha256:" + digest, "artifact digest mismatch")
    return {"repository": repo, "repository_id": repository_id, "commit": sha,
            "run_id": str(run_id), "run_attempt": positive(run["run_attempt"]),
            "artifact_id": positive(artifact["id"]), "zip_sha256": digest}


def head(root):
    return commit(git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip())


def blob(root, sha, filename):
    row = git(root, "ls-tree", sha, "--", filename)
    require(row.startswith(b"100644 blob "), "missing regular Git blob")
    return git(root, "cat-file", "blob", sha + ":" + filename)


def inspect(packet, sources, server=None):
    groups(packet, {"ci", "client"})
    groups(sources, {"Vade", "vade-client"} | set(beta.REPOS))
    core = head(sources / "Vade")
    app = sources / "vade-client"
    client = head(app)
    ci = envelope(packet / "ci", CORE, core)
    build = envelope(packet / "client", CLIENT, client)
    raw, ci["receipt_sha256"], _ = zip_data(packet / "ci/artifact.zip", {CI_FILE}, CI_FILE)
    pins = beta.check_ci(raw, core)
    manifest, build["manifest_sha256"], hashes = zip_data(
        packet / "client/artifact.zip", beta.CLIENT | {beta.MANIFEST}, beta.MANIFEST)
    require(manifest == {"tag": beta.TAG, "client": client, "core": core,
                         "run_id": build["run_id"], "files": hashes}, "client receipt mismatch")
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    require(hashlib.sha256(canonical).hexdigest() == build["manifest_sha256"],
            "noncanonical client manifest")
    require(git(app, "ls-tree", client, "--", "contracts/vade")
            == f"160000 commit {core}\tcontracts/vade\n".encode(), "wrong Core gitlink")
    versions = re.findall(rb"^vadeVersion=(\S+)\r?$", blob(app, client, "gradle.properties"), re.M)
    require(versions == [beta.TAG[1:].encode()], "wrong client version")
    modules = {}
    for repo, module in sorted(beta.REPOS.items()):
        root = sources / repo
        sha = head(root)
        require(sha == pins[module], "module differs from candidate CI")
        project = tomllib.loads(blob(root, sha, "pyproject.toml").decode())["project"]
        require(project["name"] == module + "-module", "wrong module project")
        modules[module] = {
            "repository": "lshub2010/" + repo, "commit": sha,
            "tree": commit(git(root, "rev-parse", sha + "^{tree}").decode().strip()),
            "manifest_sha256": hashlib.sha256(blob(root, sha, "manifest.json")).hexdigest(),
        }
    receipt = {"schema": 1, "tag": beta.TAG, "core_ci": ci, "client_build": build,
               "files": hashes, "modules": modules}
    if server is not None:
        archive = envelope(server, CORE, core, server=True)
        # Artifact metadata cannot disambiguate retry generations. Never combine retries.
        require(all(row["run_attempt"] == 1 for row in (ci, build, archive)),
                "use new workflow runs instead of retries")
        require(archive["repository_id"] == ci["repository_id"]
                and archive["run_id"] != ci["run_id"]
                and archive["artifact_id"] != ci["artifact_id"], "wrong server run or repository")
        info, archive["receipt_sha256"], server_hashes = zip_data(
            server / "artifact.zip", beta.server_files() | {beta.SERVER}, beta.SERVER)
        require(info == {"tag": beta.TAG, "core": core, "modules": pins,
                         "ci_run_id": ci["run_id"], "build_run_id": archive["run_id"],
                         "client_manifest_sha256": build["manifest_sha256"], "files": server_hashes},
                "server packet differs from candidates")
        for name, module in modules.items():
            require(module["manifest_sha256"] == server_hashes[name + "-manifest.json"],
                    "different server module manifest")
        receipt.update(schema=2, server_build=archive, server_files=server_hashes)
    return receipt


def copy_members(packet, folder, seal, names):
    """Copy only verified, fixed basenames into a private, fresh directory."""
    folder.mkdir()
    with (packet / "artifact.zip").open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == seal, "packet changed")
        check_zip_directory(stream, len(names))
        with zipfile.ZipFile(stream) as archive:
            # inspect already checked the physical layout, member types, names and bounds.
            for name in sorted(names):
                with archive.open(name) as src, (folder / name).open("xb") as target:
                    shutil.copyfileobj(src, target, length=64 * 1024)


def stage_offline(receipt, packet, server, out, *, core_source):
    """Produce the prospective 32 files, without running any downloaded payload."""
    archive = receipt["server_build"]
    out.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(dir=out) as temp:
        work = Path(temp)
        copy_members(server, work / "server", archive["zip_sha256"], beta.server_files() | {beta.SERVER})
        copy_members(packet / "client", work / "client", receipt["client_build"]["zip_sha256"],
                     beta.CLIENT | {beta.MANIFEST})
        approved = beta.combine(work / "server", work / "client", work / "checked", archive["commit"],
                                archive["run_id"], archive["receipt_sha256"])
        reconcile(receipt, work / "checked", approved, core_source=core_source)
        (work / "checked").rename(out / "checked")
    print(f"Review independently before promotion: SHA256SUMS digest {approved}")


def reconcile(receipt, checked, sums_digest, *, core_source):
    """Check the subsequent 32-file aggregate against the prior independent seal."""
    ci, build = receipt["core_ci"], receipt["client_build"]
    beta.verify(checked, sums_digest, ci["commit"])
    if "server_files" in receipt:
        require(receipt["server_files"] == {n: beta.digest(checked / n) for n in beta.server_files()},
                "aggregate server bytes differ from the prepublication handoff")
        static = expected_sources(core_source, ci["commit"])
        for arch, name in beta.CORES.items():
            compare_sources(checked / name, arch, static)
    aggregate = beta.read(checked / beta.RECEIPT)
    require(aggregate["client"] == build["commit"] and aggregate["ci_run_id"] == ci["run_id"]
            and aggregate["client_manifest_sha256"] == build["manifest_sha256"],
            "aggregate differs from the prepublication handoff")
    for name, pin in receipt["modules"].items():
        require(aggregate["modules"][name] == pin["commit"]
                and beta.digest(checked / f"{name}-manifest.json") == pin["manifest_sha256"],
                "aggregate module differs from the reviewed source")


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("inspect", "verify"))
    parser.add_argument("packet", type=Path)
    parser.add_argument("sources", type=Path)
    parser.add_argument("--reviewed-sha256", help="independent SHA-256 of inspect stdout")
    parser.add_argument("--server", type=Path, help="Core server artifact packet to bind before first release")
    parser.add_argument("--stage-out", type=Path, help="new review directory for verified 32-file aggregate")
    parser.add_argument("--checked", type=Path, help="optional later aggregate to reconcile")
    parser.add_argument("--checksums-sha256", help="independently reviewed SHA256SUMS digest")
    parser.add_argument("--tag", choices=tuple(beta.COORDINATED), default=beta.COORDINATED_BETA)
    opts = parser.parse_args(argv)
    beta.select_lane(opts.tag)
    if ((opts.mode == "verify") != (opts.reviewed_sha256 is not None)
            or (opts.checked is None) != (opts.checksums_sha256 is None)
            or opts.mode == "inspect" and opts.checked is not None):
        parser.error("verify requires an independent digest; aggregate options must be paired")
    if opts.stage_out is not None and (
            opts.mode != "verify" or opts.server is None or opts.checked is not None):
        parser.error("--stage-out requires verify with --server and without --checked")
    if opts.stage_out is not None:
        dest = opts.stage_out.resolve()
        require(not any(dest.is_relative_to(p.resolve()) for p in (opts.packet, opts.server, opts.sources)),
                "review output must be outside inputs")
    receipt = inspect(opts.packet, opts.sources, opts.server)
    canonical = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    if opts.mode == "inspect":
        sys.stdout.buffer.write(canonical)
        return
    require(hashlib.sha256(canonical).hexdigest() == opts.reviewed_sha256,
            "different from the independently reviewed handoff")
    if opts.stage_out is not None:
        stage_offline(receipt, opts.packet, opts.server, opts.stage_out, core_source=opts.sources / "Vade")
    if opts.checked is not None:
        reconcile(receipt, opts.checked, opts.checksums_sha256, core_source=opts.sources / "Vade")
    print("Offline handoff matched; not authorization to publish.")


if __name__ == "__main__":
    main(sys.argv[1:])
