"""Pin the T3 and module jobs to the same seven reviewed commits, or a legacy tag."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

from stamp_sdk_version import BASELINE

REPOS = {
    ("Vade" if m in {"memory", "mcp-bridge"} else "vade") + "-module-" + m: m
    for m in BASELINE
}


def distinct(items):
    if len(items) != len(dict(items)):
        raise ValueError("duplicate JSON key")
    return dict(items)


def commit(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{40}", value):
        raise ValueError("expected a full reviewed lowercase commit ID")
    return value


def validate(pins):
    if not isinstance(pins, dict) or set(pins) != BASELINE:
        raise ValueError("expected exactly seven baseline module pins")
    return {key: commit(value) for key, value in pins.items()}


def parse(raw):
    return validate(json.loads(raw, object_pairs_hook=distinct))


def checkout(repo, output, raw, legacy):
    if repo not in REPOS:
        raise ValueError("unknown module repository")
    origin = f"https://github.com/lshub2010/{repo}.git"
    if not raw:
        if legacy != "v0.2.0-beta.1":
            raise ValueError("legacy compatibility tag changed")
        subprocess.run(["git", "clone", "--depth=1", "--branch", legacy, origin, output], check=True)
        expected = subprocess.check_output(
            ["git", "rev-parse", f"refs/tags/{legacy}^{{commit}}"], cwd=output, text=True,
        ).strip()
    else:
        expected = parse(raw)[REPOS[repo]]
        Path(output).mkdir()
        subprocess.run(["git", "init", "--quiet"], cwd=output, check=True)
        subprocess.run(["git", "fetch", "--no-tags", "--depth=1", origin, expected], cwd=output, check=True)
        subprocess.run(["git", "checkout", "--detach", "FETCH_HEAD"], cwd=output, check=True)
    actual = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=output, text=True).strip()
    if actual != expected:
        raise ValueError("module checkout disagrees with CI pin")


if __name__ == "__main__":
    raw = os.environ.get("MODULE_SHAS", "")
    if sys.argv[1:] == ["--receipt"]:
        print(json.dumps({"core": commit(os.environ["GITHUB_SHA"]), "modules": parse(raw)}, sort_keys=True))
    else:
        repo, dest = sys.argv[1:]
        checkout(repo, dest, raw, os.environ["MODULE_REF"])
