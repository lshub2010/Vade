import json
from pathlib import Path

import pytest
import yaml

import stable_release as gate

CORE = "c" * 40
CLIENT = "a" * 40


def test_all_nine_repos_including_case_sensitive_names(monkeypatch):
    seen = {}
    monkeypatch.setattr(gate, "check_source", lambda repo, sha: seen.update({repo: sha}))
    gate.check_sources(CORE, CLIENT)
    assert len(seen) == 9
    assert seen["Vade"] == CORE and seen["vade-client"] == CLIENT
    assert seen["Vade-module-memory"] == gate.STABLE_MODULE_SHAS["memory"]


def test_tag_tree_and_ancestry_must_all_match(monkeypatch):
    tag = {"type": "commit", "sha": CORE}
    head = {"sha": CLIENT, "commit": {"tree": {"sha": "a"}}}
    merge = {"sha": CORE}
    responses = {
        "git/ref/tags/v0.10.0": {"object": tag},
        "commits/main": head,
        "git/commits/" + CORE: {"tree": {"sha": "a"}},
        f"compare/{CORE}...{CLIENT}": {"merge_base_commit": merge},
    }
    monkeypatch.setattr(gate, "api", lambda repo, key: responses[key])
    gate.check_source("Vade", CORE)
    for obj, key, value in ((tag, "sha", CLIENT), (merge, "sha", CLIENT),
                            (head["commit"]["tree"], "sha", "b")):
        with monkeypatch.context() as patch, pytest.raises(ValueError):
            patch.setitem(obj, key, value)
            gate.check_source("Vade", CORE)
    responses["git/ref/tags/v0.10.0"] = {"object": {"type": "tag", "sha": CLIENT}}
    responses["git/tags/" + CLIENT] = {"object": tag}
    head["sha"] = CORE
    gate.check_source("Vade", CORE)


def test_receipt_cannot_mix_module_commits(tmp_path):
    path = tmp_path / "module-shas.json"
    doc = {"core": CORE, "modules": gate.STABLE_MODULE_SHAS.copy()}
    path.write_text(json.dumps(doc))
    gate.check_receipt(path, CORE)
    doc["modules"]["fs"] = "b" * 40
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError):
        gate.check_receipt(path, CORE)


def test_bound_client_assets(tmp_path):
    for name in gate.ASSETS:
        (tmp_path / name).write_bytes(b"fixture")
    doc = dict(tag=gate.STABLE_TAG, core=CORE, client=CLIENT, run_id="7",
               files={p.name: gate.digest(p) for p in tmp_path.iterdir()})
    path = tmp_path / gate.MANIFEST
    path.write_text(json.dumps(doc))
    reviewed = gate.digest(path)
    assert gate.check_client(tmp_path, CORE, reviewed) == CLIENT
    with pytest.raises(ValueError):
        gate.check_client(tmp_path, CLIENT, reviewed)
    with pytest.raises(ValueError):
        gate.check_client(tmp_path, CORE, "0" * 64)
    (tmp_path / next(iter(gate.ASSETS))).write_bytes(b"changed")
    with pytest.raises(ValueError):
        gate.check_client(tmp_path, CORE, reviewed)
    (tmp_path / "manifest.json").write_bytes(b"extra")
    with pytest.raises(ValueError):
        gate.check_client(tmp_path, CORE, reviewed)


def test_stable_release_is_manual_and_checked_before_flatten():
    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/release.yml"
    config = yaml.safe_load(workflow.read_text())
    assert "!v0.10.0" in config[True]["push"]["tags"]
    steps = config["jobs"]["publish"]["steps"]
    guard = next(i for i, step in enumerate(steps) if "stable_release.py publish" in step.get("run", ""))
    assert steps[guard]["if"] == "env.RELEASE_TAG == 'v0.10.0'"
    assert guard < next(i for i, step in enumerate(steps) if "find dist" in step.get("run", ""))
