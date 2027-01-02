"""Offline negative controls for the coordinated beta pipeline. No GitHub writes."""
from __future__ import annotations

import io
import json
from pathlib import Path
import tarfile

import pytest
import yaml

import beta_release as beta
from checkout_ci_module import parse

CORE = "a" * 40
CLIENT = "b" * 40
PINS = {m: str(i) * 40 for i, m in enumerate(sorted(beta.BASELINE), 1)}
WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


def tar(path, machine=62, version="0.8.0-beta", *, extra=()):
    prefix = path.name.removesuffix(".tar.gz") + "/"
    with tarfile.open(path, "w:gz") as archive:
        for name, data in (
            *extra,
            ("core/vade/__init__.py", f'__version__ = "{version}"'.encode()),
            ("sdk/python/vade_sdk/__init__.py", b'__version__ = "0.8.0+b00"'),
            ("admin-ui/dist/index.html", b"fixture"),
            ("protocol/core/python/libvade_protocol.so",
             b"\x7fELF\x02\x01" + b"\0" * 12 + machine.to_bytes(2, "little")),
        ):
            entry = tarfile.TarInfo(prefix + name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))


def fixture(root):
    def put(group, name, data=b"fixture"):
        folder = root / group
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data)
    for m, sha in PINS.items():
        for name in beta.package(m + "-module", beta.BETA_MODULE):
            put("module-" + m, name)
        put("module-" + m, "manifest.json", b"{}")
        put("module-" + m, "commit.txt", sha.encode())
    for name in beta.package("vade_sdk", beta.BETA_SDK):
        put("sdk", name)
    for arch, name in beta.CORES.items():
        put("core-" + arch, name)
        tar(root / ("core-" + arch) / name, 62 if arch == "x86_64" else 183)
    for name in beta.CLIENT:
        put("client", name, name.encode())
    put("client", beta.MANIFEST, json.dumps({
        "tag": beta.TAG, "core": CORE, "client": CLIENT, "run_id": "23",
        "files": {name: beta.digest(root / "client" / name) for name in beta.CLIENT},
    }).encode())
    put("candidate-module-shas", "module-shas.json", json.dumps({"core": CORE, "modules": PINS}).encode())
    return beta.digest(root / "client" / beta.MANIFEST)


def test_default_and_candidate_workflows_are_separate():
    ci, build, promote = [yaml.safe_load((WORKFLOWS / (n + ".yml")).read_text()) for n in
                          ("ci", "release", "promote-beta")]
    assert set(ci["jobs"]["candidate"]["needs"]) == set(ci["jobs"]) - {"candidate"}
    assert ci["env"]["MODULE_REF"] == "v0.2.0-beta.1"
    assert build[True]["push"]["tags"][-1] == "!" + beta.TAG
    assert build["permissions"]["contents"] == "read"
    assert "!= 'v0.8.0-beta'" in build["jobs"]["publish"]["if"]
    assert build["jobs"]["stage"]["if"] == "inputs.tag == 'v0.8.0-beta'"
    assert list(promote[True]) == ["workflow_dispatch"]
    assert promote[True]["workflow_dispatch"]["inputs"]["publish"]["default"] is False
    assert "inputs.publish" in promote["jobs"]["publish"]["if"]
    assert promote["jobs"]["publish"]["needs"] == "verify"
    for workflow in (ci, build, promote):
        for name, job in workflow["jobs"].items():
            if name != "publish":
                assert job.get("permissions", {}).get("contents") != "write"


def test_module_json_needs_every_pin_once():
    assert parse(json.dumps(PINS)) == PINS
    for raw in ("", "{}", "null", json.dumps({**PINS, "echo": "main"}),
                json.dumps({**PINS, "scheduler": CORE}), json.dumps({**PINS, "web": "A" * 40}),
                '{"echo":"' + CORE + '",' + json.dumps(PINS)[1:]):
        with pytest.raises(ValueError):
            parse(raw)


def test_every_asset_is_attested_and_rebuilds_are_not_silently_accepted(tmp_path):
    parts, checked = tmp_path / "parts", tmp_path / "checked"
    approved = fixture(parts)
    beta.assemble(parts, checked, CORE, approved, "33")
    expected = beta.digest(checked / beta.SUMS)
    beta.verify(checked, expected, CORE)
    assert len(list(checked.iterdir())) == 32
    assert beta.read(checked / beta.RECEIPT)["modules"] == PINS
    for name in beta.files() | {beta.SUMS}:
        p = checked / name
        original = p.read_bytes()
        p.write_bytes(original + b"changed")
        with pytest.raises(ValueError):
            beta.verify(checked, expected, CORE)
        p.write_bytes(original)
    with pytest.raises(ValueError):
        beta.verify(checked, expected, CLIENT)
    (checked / "extra").write_text("unexpected")
    with pytest.raises(ValueError):
        beta.verify(checked, expected, CORE)


@pytest.mark.parametrize("failure", [
    "module-sha", "ci-core", "client-digest", "client-source", "extra-file",
    "client-asset", "run-id", "wrong-arch", "old-core", "missing-wheel", "symlink",
])
def test_reject_unapproved_inputs(tmp_path, failure):
    parts, checked = tmp_path / "parts", tmp_path / "checked"
    accepted = fixture(parts)
    if failure == "module-sha":
        (parts / "module-echo/commit.txt").write_text(CLIENT)
    elif failure == "ci-core":
        (parts / "candidate-module-shas/module-shas.json").write_text(json.dumps({"core": CLIENT, "modules": PINS}))
    elif failure == "client-digest":
        accepted = "0" * 64
    elif failure in ("client-source", "run-id"):
        path = parts / "client" / beta.MANIFEST
        receipt = beta.read(path)
        if failure == "client-source":
            receipt["core"] = CLIENT
        else:
            receipt["run_id"] = 12
        path.write_text(json.dumps(receipt))
        accepted = beta.digest(path)
    elif failure == "extra-file":
        (parts / "client/extra.zip").write_text("unreviewed")
    elif failure == "client-asset":
        (parts / "client" / sorted(beta.CLIENT)[0]).write_text("different")
    elif failure == "wrong-arch":
        tar(parts / "core-aarch64" / beta.CORES["aarch64"], 62)
    elif failure == "old-core":
        tar(parts / "core-x86_64" / beta.CORES["x86_64"], 62, "0.2.0-beta.1")
    else:
        wheel = next((parts / "sdk").glob("*.whl"))
        wheel.unlink()
        if failure == "symlink":
            wheel.symlink_to(parts / "client" / beta.MANIFEST)
    with pytest.raises(ValueError):
        beta.assemble(parts, checked, CORE, accepted, "33")


def test_preflight_precedes_build_and_the_clones_are_rechecked():
    jobs = yaml.safe_load((WORKFLOWS / "release.yml").read_text())["jobs"]
    source = jobs["source"]
    assert source["steps"][-3]["with"]["name"] == "candidate-module-shas"
    assert "stable_release.py ci" in source["steps"][-2]["run"]
    assert "preflight" in source["steps"][-1]["run"]
    assert "receipt.outputs.pins" in source["outputs"]["pins"]
    for name in ("core", "sdk"):
        assert jobs[name]["needs"] == "source"
        assert "git rev-parse HEAD" in jobs[name]["steps"][1]["run"]
    assert set(jobs["modules"]["needs"]) == {"source", "sdk"}
    build = next(step for step in jobs["modules"]["steps"] if "git clone" in step.get("run", ""))
    assert "needs.source.outputs.pins" in build["env"]["PINS"]
    assert build["run"].index("git -C src rev-parse HEAD") < build["run"].index("python -m pip install")


@pytest.mark.parametrize("annotated", [False, True])
def test_preflight_requires_the_seven_tags_and_candidate_receipt(tmp_path, monkeypatch, annotated):
    requested = []
    def local_tags(args, *, text):
        assert text and args[:4] == ["git", "ls-remote", "--exit-code", "--tags"]
        url, ref, peeled = args[4:]
        assert ref == "refs/tags/v0.8.0-beta" and peeled == ref + "^{}"
        repo = url.removeprefix("https://github.com/lshub2010/").removesuffix(".git")
        requested.append(repo)
        pin = PINS[beta.REPOS[repo]]
        if annotated:
            return f"{CLIENT}\t{ref}\n{pin}\t{peeled}\n"
        return f"{pin}\t{ref}\n"

    monkeypatch.setattr(beta.subprocess, "check_output", local_tags)
    with pytest.raises(ValueError):
        beta.preflight(tmp_path, CORE)
    (tmp_path / "module-shas.json").write_text(json.dumps({"core": CORE, "modules": PINS}))
    with pytest.raises(ValueError):
        beta.preflight(tmp_path, CLIENT)
    assert not requested
    assert beta.preflight(tmp_path, CORE) == PINS
    assert requested == sorted(beta.REPOS)


@pytest.mark.parametrize("response", [
    "", f"{CLIENT}\trefs/tags/{beta.TAG}\n", f"{CORE}\trefs/tags/{beta.TAG}^{{}}\n",
    f"{CLIENT}\trefs/tags/{beta.TAG}\n" * 2, f"{CORE}\trefs/heads/{beta.TAG}\n",
    f"{CLIENT}\trefs/tags/{beta.TAG}\n{CORE}\trefs/tags/{beta.TAG}^{{}}\n",
])
def test_preflight_rejects_missing_wrong_or_malformed_tag(tmp_path, monkeypatch, response):
    (tmp_path / "module-shas.json").write_text(json.dumps({"core": CORE, "modules": PINS}))
    monkeypatch.setattr(beta.subprocess, "check_output", lambda *args, **kwargs: response)
    with pytest.raises(ValueError):
        beta.preflight(tmp_path, CORE)


def test_beta_build_precedes_first_release_and_promotion_reproduces_only():
    build, promote = [yaml.safe_load((WORKFLOWS / (n + ".yml")).read_text())
                      for n in ("release", "promote-beta")]
    jobs = build["jobs"]
    assert jobs["client"]["if"] == jobs["publish"]["if"]
    assert jobs["stage"]["needs"] == ["core", "sdk", "modules"]
    assert "prepare parts server" in jobs["stage"]["steps"][-2]["run"]
    assert jobs["stage"]["steps"][-1]["with"]["name"] == beta.SERVER_NAME
    assert "release download" not in str(jobs["stage"])
    assert promote[True]["workflow_dispatch"]["inputs"]["server_receipt_sha256"]["required"] is True
    checks = promote["jobs"]["verify"]["steps"]
    assert ".run_attempt == 1" in checks[0]["run"]
    assert checks[2]["with"]["name"] == beta.SERVER_NAME
    assert checks[3]["with"]["ref"] == "refs/tags/" + beta.TAG
    assert checks[3]["with"]["persist-credentials"] is False
    assert 'reproduce server client client-source approved "$GITHUB_SHA" "$BUILD" "$SERVER" "$EXPECTED"' in checks[4]["run"]
    assert checks[-1]["with"]["path"] == "approved/*"
    assert "verify approved" in promote["jobs"]["publish"]["steps"][-1]["run"]


@pytest.mark.parametrize("target,ref,event,allowed", [
    ("v1.0.0", "refs/tags/v1.0.0", "push", True),
    ("v1.0.0", "refs/heads/main", "workflow_dispatch", True),
    ("v1.0.0", "refs/tags/v0.8.0-BETA", "workflow_dispatch", False),
    ("v1.0.0", "refs/tags/v1.0.1", "push", False),
    ("-bad", "refs/heads/main", "workflow_dispatch", False),
    ("v1..0", "refs/heads/main", "workflow_dispatch", False),
    ("v0.8.0-Beta", "refs/heads/main", "workflow_dispatch", False),
    ("refs/tags/v0.8.0-beta", "refs/heads/main", "workflow_dispatch", False),
    ("v0.8.0-beta.1", "refs/heads/main", "workflow_dispatch", False),
    ("v0.8.0-beta", "refs/heads/main", "workflow_dispatch", False),
    ("v0.8.0-beta", "refs/tags/v0.8.0-beta", "push", False),
])
def test_release_source_checks_before_checkout(target, ref, event, allowed):
    import os
    import subprocess

    step = yaml.safe_load((WORKFLOWS / "release.yml").read_text())["jobs"]["source"]["steps"][0]
    # Exercise only the shell guard, never the subsequent receipt fetch.
    guard, cutoff, _ = step["run"].partition('test "${{ github.workflow_sha }}"')
    assert cutoff and "gh api" not in guard
    result = subprocess.run(["bash", "-c", guard], capture_output=True, env={
        "PATH": os.environ["PATH"], "GITHUB_REF": ref, "GITHUB_EVENT_NAME": event,
        "RELEASE_TAG": target, "REQUESTED_TAG": target, "GITHUB_REPOSITORY": "lshub2010/Vade",
        "GITHUB_RUN_ATTEMPT": "1",
    })
    assert (result.returncode == 0) is allowed
