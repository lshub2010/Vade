"""Offline fixtures only: never contact GitHub or create a tag, release, or deployment."""
import hashlib
import io
import json
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

import beta_handoff as handoff
import beta_release as beta
import check_linux_sources as linux
from test_beta_release import fixture as stage_fixture, tar


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode() + b"\n"


def create_source(path, files, gitlink=None):
    def git(*args):
        return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()
    path.mkdir()
    git("init", "-q")
    for name, content in files.items():
        (path / name).parent.mkdir(exist_ok=True, parents=True)
        (path / name).write_bytes(content.encode())
    git("add", "-f", "--", *files)
    if gitlink:
        git("update-index", "--add", "--cacheinfo", f"160000,{gitlink},contracts/vade")
    git("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
        "commit", "-qm", "test only")
    return git("rev-parse", "HEAD")


def source_fixture():
    files = {name: "fixture " + name for name in linux.PUBLIC}
    files.update({
        "tools/package_core.sh": """cat > "${STAGE}/install.sh" <<'INSTALL'
echo fixture
INSTALL
""",
        "core/vade/__init__.py": '__version__ = "0.2.0-beta.1"',
        "core/vade/__main__.py": "fixture runtime",
        "core/tests/test.py": "excluded fixture",
        "schema/manifest.schema.json": "{}",
        "sdk/python/vade_sdk/__init__.py": '__version__ = "0.1.0"',
        "sdk/python/pyproject.toml": 'version = "0.1.0"',
    })
    return files


def extra_files():
    # The tar helper supplies the two stamped __init__.py files, native and UI.
    files = source_fixture()
    for path in ("core/vade/__init__.py", "sdk/python/vade_sdk/__init__.py",
                 "tools/package_core.sh", "core/tests/test.py"):
        del files[path]
    files["README.md"] = files.pop("README.linux.md")
    files["README.zh-CN.md"] = files.pop("README.linux.zh-CN.md")
    files["install.sh"] = "echo fixture\n"
    files["sdk/python/pyproject.toml"] = 'version = "0.8.0+b00"'
    return {k: v.encode() for k, v in files.items()}


@pytest.fixture(scope="module")
def sources(tmp_path_factory):
    root = tmp_path_factory.mktemp("sources")
    sha = create_source(root / "Vade", source_fixture())
    create_source(root / "vade-client", {"gradle.properties": "vadeVersion=0.8.0-beta\n"}, sha)
    for repo, module in beta.REPOS.items():
        create_source(root / repo, {"manifest.json": json.dumps({"id": module}),
                                    "pyproject.toml": f'[project]\nname = "{module}-module"\n'})
    return root


def packet_zip(group, entries, symlink=None):
    path = group / "artifact.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for name, value in entries.items():
            info = zipfile.ZipInfo(name)
            if name == symlink:
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, value)
    meta = beta.read(group / "artifact.json")
    meta.update(size_in_bytes=path.stat().st_size, digest="sha256:" + beta.digest(path))
    (group / "artifact.json").write_bytes(encode(meta))


def write_packet(root, label, repo, sha, run_id, files):
    folder = root / label
    folder.mkdir(parents=True)
    workflow = "ci" if label == "ci" else "release"
    owner = {"full_name": repo, "id": run_id + 10}
    (folder / "run.json").write_bytes(encode(dict(
        repository=owner, head_repository=owner, head_sha=sha,
        id=run_id, run_attempt=1, path=f".github/workflows/{workflow}.yml",
        event="workflow_dispatch", status="completed", conclusion="success")))
    (folder / "artifact.json").write_bytes(encode(dict(
        id=run_id + 20, expired=False, workflow_run=dict(
            id=run_id, head_sha=sha, repository_id=owner["id"], head_repository_id=owner["id"]),
        name="candidate-module-shas" if label == "ci" else f"vade-client-{sha}-{run_id}")))
    packet_zip(folder, files)


@pytest.fixture
def packet(sources, tmp_path):
    return make_packet(sources, tmp_path)


def make_packet(sources, tmp_path):
    root = tmp_path / "packet"
    parts = tmp_path / "parts"
    stage_fixture(parts)
    core, client = (handoff.head(sources / repo) for repo in ("Vade", "vade-client"))
    pins = {module: handoff.head(sources / repo) for repo, module in beta.REPOS.items()}
    for repo, module in beta.REPOS.items():
        folder = parts / ("module-" + module)
        (folder / "commit.txt").write_text(pins[module])
        (folder / "manifest.json").write_bytes((sources / repo / "manifest.json").read_bytes())
    ci = parts / "candidate-module-shas/module-shas.json"
    ci.write_bytes(encode({"core": core, "modules": pins}))
    manifest = parts / "client" / beta.MANIFEST
    manifest.write_bytes(encode(dict(beta.read(manifest), client=client, core=core)))
    write_packet(root, "ci", handoff.CORE, core, 33, {ci.name: ci.read_bytes()})
    write_packet(root, "client", handoff.CLIENT, client, 23,
                 {f.name: f.read_bytes() for f in manifest.parent.iterdir()})
    return root


def members(folder):
    with zipfile.ZipFile(folder / "artifact.zip") as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def test_local_receipt_and_aggregate(packet, sources, tmp_path):
    tool = [sys.executable, str(Path(handoff.__file__))]
    raw = subprocess.check_output(tool + ["inspect", packet, sources])
    seal = hashlib.sha256(raw).hexdigest()
    assert json.loads(raw) == handoff.inspect(packet, sources)
    assert b"scheduler" not in raw and b"example.invalid" not in raw
    args = ["verify", str(packet), str(sources), "--reviewed-sha256", seal]
    subprocess.run(tool + args, check=True)
    parts, checked = tmp_path / "parts", tmp_path / "checked"
    beta.assemble(parts, checked, handoff.head(sources / "Vade"),
                  beta.digest(parts / "client" / beta.MANIFEST), "33")
    subprocess.run(tool + args + ["--checked", checked, "--checksums-sha256",
                                  beta.digest(checked / beta.SUMS)], check=True)
    with pytest.raises(SystemExit):
        handoff.main(args[:-2])
    with pytest.raises(SystemExit):
        handoff.main(args + ["--checked", str(checked)])
    # Even a different, internally consistent GitHub artifact with identical files is not accepted.
    meta = packet / "client/artifact.json"
    meta.write_bytes(encode(dict(beta.read(meta), id=123)))
    with pytest.raises(ValueError, match="independently reviewed"):
        handoff.main(args)


@pytest.mark.parametrize("filename,field,value", [
    ("run", "status", "in_progress"), ("run", "conclusion", "failure"),
    ("run", "path", ".github/workflows/other.yml"), ("run", "head_sha", "f" * 40),
    ("run", "event", "pull_request"), ("run", "id", True), ("run", "run_attempt", 0),
    ("run", "head_repository", {"full_name": "other/Vade", "id": 43}),
    ("artifact", "name", "other"), ("artifact", "expired", True), ("artifact", "id", -1),
    ("artifact", "size_in_bytes", 1), ("artifact", "digest", "sha256:" + "f" * 64),
    ("artifact", "workflow_run.id", 44), ("artifact", "workflow_run.head_repository_id", 10),
])
def test_bad_provenance(packet, sources, filename, field, value):
    path = packet / "ci" / (filename + ".json")
    data = beta.read(path)
    if "." in field:
        parent, key = field.split(".")
        data[parent][key] = value
    else:
        data[field] = value
    path.write_bytes(encode(data))
    with pytest.raises(ValueError):
        handoff.inspect(packet, sources)


@pytest.mark.parametrize("case", [
    "private", "traversal", "symlink", "bad-receipt", "duplicate-json", "different-bytes",
    "wrong-run", "wrong-core", "empty", "wrong-module", "private-pin", "noncanonical",
])
def test_reject_even_rehashed_inputs(packet, sources, case):
    ci = case in {"wrong-module", "private-pin"}
    directory = packet / ("ci" if ci else "client")
    content = members(directory)
    item = sorted(beta.CLIENT)[0]
    if ci:
        receipt = json.loads(content[handoff.CI_FILE])
        receipt["modules"]["echo" if case == "wrong-module" else "scheduler"] = "a" * 40
        content[handoff.CI_FILE] = encode(receipt)
    elif case in {"private", "traversal"}:
        content["scheduler.whl" if case == "private" else "../out"] = b"forbidden"
    elif case == "bad-receipt":
        del content[beta.MANIFEST]
    elif case == "duplicate-json":
        content[beta.MANIFEST] = b'{"tag":"different",' + content[beta.MANIFEST][1:]
    elif case == "noncanonical":
        content[beta.MANIFEST] += b" "
    elif case in {"wrong-run", "wrong-core"}:
        receipt = json.loads(content[beta.MANIFEST])
        if case == "wrong-run":
            receipt["run_id"] = "24"
        else:
            receipt["core"] = "1" * 40
        content[beta.MANIFEST] = encode(receipt)
    elif case in {"different-bytes", "empty"}:
        content[item] = b"different" if case == "different-bytes" else b""
    packet_zip(directory, content, symlink=item if case == "symlink" else None)
    with pytest.raises(ValueError):
        handoff.inspect(packet, sources)


@pytest.mark.parametrize("case", ["ci-run", "module-pin", "module-manifest", "changed-client"])
def test_reject_resealed_aggregate(packet, sources, tmp_path, case):
    receipt = handoff.inspect(packet, sources)
    parts, checked = tmp_path / "parts", tmp_path / "checked"
    if case == "module-pin":
        ci = parts / "candidate-module-shas/module-shas.json"
        altered = beta.read(ci)
        altered["modules"]["echo"] = "c" * 40
        ci.write_bytes(encode(altered))
        (parts / "module-echo/commit.txt").write_text("c" * 40)
    elif case == "module-manifest":
        (parts / "module-echo/manifest.json").write_bytes(b"{}")
    elif case == "changed-client":
        manifest = parts / "client" / beta.MANIFEST
        manifest.write_bytes(encode(dict(beta.read(manifest), run_id="99")))
    beta.assemble(parts, checked, receipt["core_ci"]["commit"],
                  beta.digest(parts / "client" / beta.MANIFEST), "88" if case == "ci-run" else "33")
    with pytest.raises(ValueError, match="aggregate"):
        handoff.reconcile(receipt, checked, beta.digest(checked / beta.SUMS), core_source=sources / "Vade")


@pytest.mark.parametrize("case", ["wrong-gitlink", "bad-version", "misnamed-project"])
def test_internally_consistent_receipts_must_match_actual_sources(tmp_path, case):
    base = tmp_path / "reviewed"
    base.mkdir()
    core = create_source(base / "Vade", {"file": "core"})
    version = "0.7.0" if case == "bad-version" else "0.8.0-beta"
    create_source(base / "vade-client", {"gradle.properties": "vadeVersion=" + version + "\n"},
                  "e" * 40 if case == "wrong-gitlink" else core)
    for repo, module in beta.REPOS.items():
        name = "other" if case == "misnamed-project" and module == "echo" else module
        create_source(base / repo, {"manifest.json": "{}", "pyproject.toml":
                                   f'[project]\nname = "{name}-module"\n'})
    root = make_packet(base, tmp_path)
    with pytest.raises(ValueError, match="gitlink|version|project"):
        handoff.inspect(root, base)


def test_mixed_private_or_extra_inputs_do_not_join_public_receipt(packet, sources):
    (packet / "scheduler").mkdir()
    with pytest.raises(ValueError, match="unexpected handoff inputs"):
        handoff.inspect(packet, sources)


@pytest.mark.parametrize("zip64", [False, True])
def test_bounded_directory_accepts_classic_and_zip64(tmp_path, monkeypatch, zip64):
    path = tmp_path / "artifact.zip"
    with monkeypatch.context() as patch:
        if zip64:
            # Make the real stdlib writer produce ZIP64 end records for a tiny fixture.
            patch.setattr(zipfile, "ZIP64_LIMIT", 1)
        with zipfile.ZipFile(path, "w") as archive:
            archive.comment = b"ordinary ZIP comment"
            archive.writestr(handoff.CI_FILE, b"{}")
        assert (b"PK\x06\x06" in path.read_bytes()) is zip64
    receipt, digest, rest = handoff.zip_data(path, {handoff.CI_FILE}, handoff.CI_FILE)
    assert receipt == rest == {}
    assert digest == hashlib.sha256(b"{}").hexdigest()


@pytest.mark.parametrize("case,diagnostic", [
    ("excess-size", "directory exceeds"),
    ("extra-entry", "entry count"),
    ("false-count", "extra entries"),
    ("zip64-size", "directory exceeds"),
    ("zip64-locator", "invalid ZIP64 directory locator"),
])
def test_bounds_reject_before_zipfile_allocates_entries(tmp_path, monkeypatch, case, diagnostic):
    path = tmp_path / "untrusted.zip"
    names = {handoff.CI_FILE}
    with monkeypatch.context() as patch:
        if case.startswith("zip64"):
            patch.setattr(zipfile, "ZIP64_LIMIT", 1)
        if case == "excess-size":
            names |= {f"asset-{i}" for i in range(4)}
        with zipfile.ZipFile(path, "w") as archive:
            for name in sorted(names):
                item = zipfile.ZipInfo(name)
                if case == "excess-size":
                    item.comment = b"x" * 65535
                archive.writestr(item, b"{}")
            if case in {"extra-entry", "false-count"}:
                archive.writestr("extra", b"{}")
    data = path.read_bytes()
    if case == "false-count":
        end = len(data) - handoff.EOCD.size
        data = data[:end + 8] + b"\x01\0\x01\0" + data[end + 12:]
    elif case == "zip64-size":
        # Keep the legacy size a valid sentinel, with an out-of-policy ZIP64 value.
        end = len(data) - handoff.EOCD.size
        record = end - handoff.ZIP64_LOCATOR.size - handoff.ZIP64_EOCD.size
        big = (handoff.DIRECTORY_LIMIT + 1).to_bytes(8, "little")
        data = data[:record + 40] + big + data[record + 48:end + 12] + b"\xff" * 4 + data[end + 16:]
    elif case == "zip64-locator":
        locator = len(data) - handoff.EOCD.size - handoff.ZIP64_LOCATOR.size
        data = data[:locator + 8] + b"\0" * 8 + data[locator + 16:]
    path.write_bytes(data)

    def must_not_open(*args, **kwargs):
        pytest.fail("ZipFile called before the directory passed its bounds")

    monkeypatch.setattr(zipfile, "ZipFile", must_not_open)
    with pytest.raises(ValueError, match=diagnostic):
        handoff.zip_data(path, names, handoff.CI_FILE)


@pytest.mark.parametrize("declared,actual,valid", [(8, 8, True), (8, 6, False), (8, 9, False)])
def test_zip_metadata_reader_limits_requested_bytes(monkeypatch, declared, actual, valid):
    monkeypatch.setattr(handoff, "META_LIMIT", 8)
    reads = []

    class CheckedStream(io.BytesIO):
        def read(self, limit):
            reads.append(limit)
            assert limit == handoff.META_LIMIT + 1
            return super().read(limit)

    class Archive:
        def open(self, item):
            return CheckedStream(b"x" * actual)

    entry = zipfile.ZipInfo(handoff.CI_FILE)
    entry.file_size = entry.compress_size = declared
    if valid:
        assert handoff.read_zip_metadata(Archive(), entry) == b"x" * declared
    else:
        with pytest.raises(ValueError, match="differs from directory"):
            handoff.read_zip_metadata(Archive(), entry)
    assert reads == [9]


@pytest.mark.parametrize("plain,compressed,diagnostic", [
    (9, 3, "oversized ZIP metadata"),
    (8, 0, "compressed ZIP metadata"),
    (8, 13, "compressed ZIP metadata"),
])
def test_zip_metadata_sizes_checked_before_open(monkeypatch, plain, compressed, diagnostic):
    monkeypatch.setattr(handoff, "META_LIMIT", 8)
    monkeypatch.setattr(handoff, "COMPRESSED_META_LIMIT", 12)

    class Archive:
        def open(self, item):
            pytest.fail("metadata stream opened before its size passed the bounds")

    entry = zipfile.ZipInfo(handoff.CI_FILE)
    entry.file_size, entry.compress_size = plain, compressed
    with pytest.raises(ValueError, match=diagnostic):
        handoff.read_zip_metadata(Archive(), entry)


@pytest.fixture
def server(sources, packet, tmp_path):
    """Original server build does not read client release bytes, only the approved manifest hash."""
    parts, freeze = tmp_path / "parts", tmp_path / "freeze"
    for arch, name in beta.CORES.items():
        tar(parts / ("core-" + arch) / name, 62 if arch == "x86_64" else 183, extra=extra_files().items())
    manifest_sha = beta.digest(parts / "client" / beta.MANIFEST)
    (parts / "client").rename(tmp_path / "client-candidate")
    sha = handoff.head(sources / "Vade")
    subprocess.run([sys.executable, beta.__file__, "prepare", parts, freeze, sha,
                    manifest_sha, "33", "49"], check=True)
    names = {p.name for p in freeze.iterdir()}
    assert names == beta.server_files() | {beta.SERVER} and len(names) == 26
    assert not names.intersection({beta.MANIFEST, beta.RECEIPT, beta.SUMS} | beta.CLIENT)
    write_packet(tmp_path, "server", handoff.CORE, sha, 49, {p.name: p.read_bytes() for p in freeze.iterdir()})
    folder = tmp_path / "server"
    run = beta.read(folder / "run.json")
    repo = beta.read(packet / "ci/run.json")["repository"]
    (folder / "run.json").write_bytes(encode(dict(run, repository=repo, head_repository=repo, head_branch=beta.TAG)))
    artifact = beta.read(folder / "artifact.json")
    artifact.update(name=beta.SERVER_NAME)
    artifact["workflow_run"].update(repository_id=repo["id"], head_repository_id=repo["id"])
    (folder / "artifact.json").write_bytes(encode(artifact))
    return folder


def test_full_offline_and_hosted_reproduction_agree(tmp_path, packet, sources, server):
    tool = [sys.executable, handoff.__file__]
    inputs = [packet, sources, "--server", server]
    raw = subprocess.check_output(tool + ["inspect"] + inputs)
    info = json.loads(raw)
    assert info["schema"] == 2
    assert len(info["server_files"]) == 25
    assert info["server_build"]["run_id"] == "49"
    digest = hashlib.sha256(raw).hexdigest()
    review = tmp_path / "review"
    verify = tool + ["verify"] + inputs + ["--reviewed-sha256", digest]
    subprocess.run(verify + ["--stage-out", review], check=True)
    checked = review / "checked"
    expected = beta.digest(checked / beta.SUMS)
    subprocess.run(verify + ["--checked", checked, "--checksums-sha256", expected], check=True)
    assert len(list(checked.iterdir())) == 32
    assert not (checked / beta.SERVER).exists()
    from_hosted_job = tmp_path / "reproduction"
    subprocess.run([sys.executable, beta.__file__, "reproduce", tmp_path / "freeze",
                    tmp_path / "client-candidate", sources / "vade-client", from_hosted_job,
                    handoff.head(sources / "Vade"), "49", info["server_build"]["receipt_sha256"], expected],
                   check=True)
    assert {p.name: p.read_bytes() for p in checked.iterdir()} == {
        p.name: p.read_bytes() for p in from_hosted_job.iterdir()}
    with pytest.raises(FileExistsError):
        handoff.stage_offline(info, packet, server, review, core_source=sources / "Vade")
    with pytest.raises(ValueError, match="outside inputs"):
        handoff.main(["verify", str(packet), str(sources), "--server", str(server),
                      "--stage-out", str(sources / "review"), "--reviewed-sha256", digest])


@pytest.mark.parametrize("bad", [
    "ci-retry", "client-retry", "server-retry", "branch", "failed-build", "wrong-artifact",
    "run", "ci-run", "client-digest", "module", "manifest", "not-server", "unexpected-asset",
])
def test_reject_inconsistent_private_handoff(bad, tmp_path, packet, sources, server):
    if bad.endswith("retry") or bad in {"branch", "failed-build"}:
        group = bad.split("-")[0]
        path = (packet / group if group in {"ci", "client"} else server) / "run.json"
        data = beta.read(path)
        if bad == "branch":
            data["head_branch"] = "main"
        elif bad == "failed-build":
            data["conclusion"] = "failure"
        else:
            data["run_attempt"] = 2
        path.write_bytes(encode(data))
    elif bad == "wrong-artifact":
        path = server / "artifact.json"
        path.write_bytes(encode(dict(beta.read(path), name="not-the-candidate")))
    else:
        content = members(server)
        row = json.loads(content[beta.SERVER])
        if bad == "run":
            row["build_run_id"] = "1"
        elif bad == "ci-run":
            row["ci_run_id"] = "2"
        elif bad == "client-digest":
            row["client_manifest_sha256"] = "f" * 64
        elif bad == "module":
            row["modules"]["echo"] = "a" * 40
        elif bad == "manifest":
            content["echo-manifest.json"] = b"{}"
            row["files"]["echo-manifest.json"] = hashlib.sha256(b"{}").hexdigest()
        elif bad == "not-server":
            content[beta.CORES["x86_64"]] = b"other"
        else:
            content["unused"] = b"other"
        content[beta.SERVER] = encode(row)
        packet_zip(server, content)
    with pytest.raises(ValueError):
        handoff.inspect(packet, sources, server)


@pytest.mark.parametrize("bad", ["seal", "run", "checksums", "client", "server"])
def test_promotion_cannot_change_prepublication_bytes(bad, tmp_path, packet, sources, server):
    info = handoff.inspect(packet, sources, server)
    review = tmp_path / "private"
    handoff.stage_offline(info, packet, server, review, core_source=sources / "Vade")
    server_root, client = tmp_path / "freeze", tmp_path / "client-candidate"
    approval = info["server_build"]["receipt_sha256"]
    expected = beta.digest(review / "checked" / beta.SUMS)
    run = "49"
    if bad == "seal":
        approval = "1" * 64
    elif bad == "run":
        run = "42"
    elif bad == "checksums":
        expected = "2" * 64
    elif bad == "client":
        (client / sorted(beta.CLIENT)[0]).write_bytes(b"changed")
    else:
        (server_root / sorted(beta.server_files())[0]).write_bytes(b"changed")
    with pytest.raises(ValueError):
        beta.reproduce(server_root, client, sources / "vade-client", tmp_path / "reproduce",
                       handoff.head(sources / "Vade"), run, approval, expected)


def test_verified_stage_needs_original_archive_and_independent_seal(packet, sources, server, tmp_path):
    info = handoff.inspect(packet, sources, server)
    out = tmp_path / "review"
    with pytest.raises(ValueError, match="independently reviewed"):
        handoff.main(["verify", str(packet), str(sources), "--server", str(server),
                      "--reviewed-sha256", "f" * 64, "--stage-out", str(out)])
    assert not out.exists()
    (server / "artifact.zip").write_bytes(b"wrong")
    with pytest.raises(ValueError, match="changed"):
        handoff.stage_offline(info, packet, server, out, core_source=sources / "Vade")
    assert not (out / "checked").exists()


@pytest.mark.parametrize("name", [
    "README.md", "README.zh-CN.md", "deploy/start_local.py", "deploy/check_service.py", "deploy/local-cp312-x64.txt",
    "install.sh", "schema/manifest.schema.json", "sdk/python/pyproject.toml",
    "protocol/core/python/vade_protocol.py", "core/vade/__main__.py",
])
def test_linux_cli_reads_committed_sources_only(tmp_path, name):
    repo = tmp_path / "Vade"
    commit = create_source(repo, source_fixture())
    archive = tmp_path / beta.CORES["x86_64"]
    extra = extra_files()
    tar(archive, extra=extra.items())
    command = [sys.executable, linux.__file__, repo, commit, archive, "--sha256"]
    # An uncommitted edit must never change which payload is approved.
    (repo / "deploy/start_local.py").write_bytes(b"changed")
    subprocess.run(command + [beta.digest(archive)], check=True)
    assert subprocess.run(command + ["0" * 64], capture_output=True).returncode != 0
    extra[name] = b"changed"
    tar(archive, extra=extra.items())
    bad = subprocess.run(command + [beta.digest(archive)], capture_output=True)
    assert bad.returncode != 0 and b"differs from reviewed source" in bad.stderr


@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
@pytest.mark.parametrize("case", ["omitted", "extra", "stale-launcher", "wrong-en"])
def test_even_resealed_linux_payload_must_match_checked_commit(
        tmp_path, packet, sources, server, arch, case):
    extra = extra_files()
    if case == "omitted":
        del extra["deploy/start_local.py"]
    elif case == "extra":
        extra["core/tests/test.py"] = b"excluded fixture"
    elif case == "wrong-en":
        extra["README.md"] = extra["README.zh-CN.md"]
    else:
        extra["deploy/start_local.py"] = b"different candidate"
    name = beta.CORES[arch]
    tar(tmp_path / name, 62 if arch == "x86_64" else 183, extra=extra.items())
    body = members(server)
    body[name] = (tmp_path / name).read_bytes()
    receipt = json.loads(body[beta.SERVER])
    receipt["files"][name] = beta.digest(tmp_path / name)
    body[beta.SERVER] = encode(receipt)
    packet_zip(server, body)
    # All digests and the initial structural inspection are consistent.
    info = handoff.inspect(packet, sources, server)
    output = tmp_path / "review"
    with pytest.raises(ValueError, match="Linux archive|Linux source"):
        handoff.stage_offline(info, packet, server, output, core_source=sources / "Vade")
    assert not (output / "checked").exists()


def test_linux_sources_require_commit_not_tree(sources):
    repo = sources / "Vade"
    tree = linux.git(repo, "rev-parse", "HEAD^{tree}").decode().strip()
    with pytest.raises(ValueError, match="commit object"):
        linux.expected_sources(repo, tree)


@pytest.mark.parametrize("name", ["sdk/python/pyproject.toml", "tools/package_core.sh"])
def test_linux_sources_fail_closed_on_unreviewed_stamping_or_generator(tmp_path, name):
    source = source_fixture()
    source[name] = "unreviewed new source shape"
    repo = tmp_path / "Vade"
    commit = create_source(repo, source)
    with pytest.raises(ValueError, match="marker|generator"):
        linux.expected_sources(repo, commit)
