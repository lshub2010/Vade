"""Exercise the numbered candidate / verify route locally. No tag, network, or release writes."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import zipfile

import pytest
import yaml

import beta_release as beta
from stamp_sdk_version import COORDINATED, NUMBERED_BETA, release_pin, stage_module
from test_beta_release import fixture, tar, PINS, CORE, CLIENT, WORKFLOWS
import test_stamp_sdk_version as stamp_tests

TAG = NUMBERED_BETA
BRANCH = "release/" + TAG
SDK, MODULE = COORDINATED[TAG]
FILES = Path(__file__).resolve().parent


@pytest.fixture
def numbered():
    beta.select_lane(TAG)
    yield
    beta.select_lane(beta.COORDINATED_BETA)


def call(*args):
    return subprocess.run([sys.executable, str(FILES / "beta_release.py"), *map(str, args)],
                          capture_output=True, text=True)


def command(doc, job, index):
    return doc["jobs"][job]["steps"][index]["run"]


def run_guard(script, **env):
    # Only the gate preceding its first network query is tested here.
    script = script.split('gh api "repos/', 1)[0]
    return subprocess.run(["bash", "-euo", "pipefail", "-c", script],
                          env={"PATH": os.defpath, **env}, capture_output=True).returncode


def write_meta(parts, project, version, sdk=SDK, *, bad=None):
    stem = project.replace("-", "_") + "-" + version
    out = parts / ("sdk" if project == "vade-sdk" else "module-" + project.removesuffix("-module"))
    deps = (['cryptography>=42; extra == "core"', 'websockets>=13; extra == "core"']
            if project == "vade-sdk" else [f"vade-sdk=={sdk}", 'vade-sdk[core]; extra == "core"'])
    if project == "model-module":
        deps += ['pytest>=8; extra == "test"', 'pytest-asyncio>=0.23; extra == "test"']
    meta = (f"Metadata-Version: 2.4\nName: {project}\nVersion: {version}\n" +
            "".join(f"Requires-Dist: {d}\n" for d in deps) + "\n").encode()
    with zipfile.ZipFile(out / (stem + "-py3-none-any.whl"), "w") as z:
        z.writestr(stem + ".dist-info/METADATA", meta)
    raw = meta if bad is None else meta.replace(version.encode(), bad.encode())
    with tarfile.open(out / (stem + ".tar.gz"), "w:gz") as t:
        e = tarfile.TarInfo(stem + "/PKG-INFO"); e.size = len(raw)
        t.addfile(e, io.BytesIO(raw))


def numbered_parts(parts):
    digest = fixture(parts)
    for arch, name in beta.CORES.items():
        path = parts / ("core-" + arch) / name
        tar(path, 62 if arch == "x86_64" else 183, TAG[1:])
        with tarfile.open(path) as src:
            files = [(e.name, src.extractfile(e).read().replace(b"0.8.0+b00", SDK.encode())) for e in src]
        with tarfile.open(path, "w:gz") as dest:
            for n, raw in files:
                e = tarfile.TarInfo(n); e.size = len(raw); dest.addfile(e, io.BytesIO(raw))
    for m in PINS:
        write_meta(parts, m + "-module", MODULE)
    write_meta(parts, "vade-sdk", SDK)
    return digest


def test_registered_versions_and_sdk_normal_use(tmp_path):
    assert release_pin(TAG) == "==0.8.*"
    for s in (TAG.upper(), TAG + "0", TAG + ".1", TAG.replace(".1", ".01")):
        with pytest.raises(ValueError):
            release_pin(s)
    for version in (SDK, "0.8.0+b00"):
        p = tmp_path / "pyproject.toml"
        p.write_text(stamp_tests.CoordinatedReleaseTests.SOURCE)
        if version != SDK:
            with pytest.raises(ValueError):
                stage_module(tmp_path, TAG, "echo", version)
        else:
            stage_module(tmp_path, TAG, "echo", version)
            assert f'"vade-sdk=={SDK}"' in p.read_text() and MODULE in p.read_text()


def test_direct_dispatch_guard_and_branch_only_jobs():
    w = yaml.safe_load((WORKFLOWS / "beta1-candidate.yml").read_text())
    assert set(w[True]) == {"workflow_dispatch"} and w["permissions"] == {"actions": "read", "contents": "read"}
    assert set(w["jobs"]) == {"source", "core", "modules", "sdk", "stage"}
    assert all("permissions" not in j for j in w["jobs"].values())
    assert w["jobs"]["source"]["steps"][0].get("uses") is None
    guard = command(w, "source", 0)
    env = dict(GITHUB_REPOSITORY="lshub2010/Vade", GITHUB_EVENT_NAME="workflow_dispatch",
               GITHUB_REF="refs/heads/" + BRANCH, GITHUB_RUN_ATTEMPT="1", EXPECTED_CORE=CORE,
               GITHUB_SHA=CORE, WORKFLOW_SHA=CORE, CI_RUN="12", CLIENT_DIGEST="9" * 64)
    assert run_guard(guard, **env) == 0
    for field, value in (("GITHUB_REF", "refs/tags/" + TAG), ("GITHUB_REF", "refs/heads/main"),
                         ("EXPECTED_CORE", CLIENT), ("WORKFLOW_SHA", CLIENT), ("GITHUB_EVENT_NAME", "push"),
                         ("GITHUB_REPOSITORY", "other/Vade"), ("CI_RUN", ""), ("GITHUB_RUN_ATTEMPT", "2"),
                         ("CLIENT_DIGEST", "")):
        assert run_guard(guard, **{**env, field: value}) != 0
    assert "actions/checkout" not in guard and "gh release" not in str(w)
    for job in w["jobs"].values():
        for step in job.get("steps", []):
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["ref"] in ("${{ github.sha }}", "${{ github.workflow_sha }}")
                assert step["with"]["persist-credentials"] is False
    promoted = yaml.safe_load((WORKFLOWS / "promote-beta1.yml").read_text())
    assert set(promoted[True]) == {"workflow_dispatch"}
    assert promoted[True]["workflow_dispatch"]["inputs"]["publish"]["default"] is False
    assert "verify-tags" in command(promoted, "publish", -1)
    assert "candidate.yml" in command(promoted, "verify", 0)
    assert "release/v0.8.0-beta.1" in command(promoted, "verify", 0)


def test_raw_numbered_branch_ci_receipt_without_tags(tmp_path):
    r = tmp_path / "ci"; r.mkdir()
    (r / "module-shas.json").write_text(json.dumps({"core": CORE, "modules": PINS}))
    out = call("--tag", TAG, "ci-pins", r, CORE)
    assert out.returncode == 0 and json.loads(out.stdout) == PINS
    assert call("ci-pins", r, CORE).returncode != 0
    assert call("--tag", TAG, "ci-pins", r, CLIENT).returncode != 0


@pytest.mark.parametrize("bad", [None, "old-archive", "wrong-module-pin", "old-sdist-metadata"])
def test_server_candidate_and_32_file_handoff(numbered, tmp_path, bad):
    parts = tmp_path / "parts"
    digest = numbered_parts(parts)
    if bad == "old-archive":
        name = beta.CORES["x86_64"]
        tar(parts / "core-x86_64" / name, 62)
    elif bad == "wrong-module-pin":
        write_meta(parts, "echo-module", MODULE, "0.8.0+b00")
    elif bad == "old-sdist-metadata":
        write_meta(parts, "echo-module", MODULE, bad="1.0.0+sdk080b00")
    server = tmp_path / "server"
    out = call("--tag", TAG, "prepare", parts, server, CORE, digest, "14", "15")
    if bad:
        assert out.returncode != 0
        return
    assert out.returncode == 0, out.stderr
    assert not call("--tag", TAG, "stage", parts, tmp_path / "approved", CORE, digest, "14").returncode
    approved = tmp_path / "approved"
    expected = beta.digest(approved / "SHA256SUMS")
    assert len(list(approved.iterdir())) == 32
    assert call("--tag", TAG, "verify", approved, expected, CORE).returncode == 0
    assert call("verify", approved, expected, CORE).returncode != 0
    assert call("--tag", TAG, "verify", approved, "0"*64, CORE).returncode != 0


def test_numbered_client_receipt_rejects_other_workflow_and_branch(numbered, tmp_path):
    import beta_handoff as handoff
    from test_beta_handoff import write_packet
    write_packet(tmp_path, "client", handoff.CLIENT, CLIENT, 19, {"probe": b"receipt fixture"})
    packet = tmp_path / "client"
    path = packet / "run.json"
    run = json.loads(path.read_text())
    for branch, workflow, works in ((BRANCH, 419144835, True),
                                     ("main", 419144835, False), (BRANCH, 419144836, False)):
        path.write_text(json.dumps(dict(run, head_branch=branch, workflow_id=workflow)))
        if works:
            assert handoff.envelope(packet, handoff.CLIENT, CLIENT)["commit"] == CLIENT
        else:
            with pytest.raises(ValueError):
                handoff.envelope(packet, handoff.CLIENT, CLIENT)
