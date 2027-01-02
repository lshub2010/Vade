"""Read-only source and client checks for the coordinated 0.10.0 release."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys

from checkout_ci_module import REPOS, commit, distinct, validate
from stamp_sdk_version import STABLE_MODULE_SHAS, STABLE_TAG

OWNER = "lshub2010"
CLIENT = "vade-client"
PREFIX = f"vade-ui-{STABLE_TAG[1:]}-"
ASSETS = {PREFIX + name for name in ("android.apk", "web.zip", "windows-x64.msi", "windows-x64.zip")}
MANIFEST = PREFIX + "manifest.json"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def api(repo, path):
    return json.loads(subprocess.check_output(
        ["gh", "api", f"repos/{OWNER}/{repo}/{path}"], timeout=45))


def check_source(repo, expected):
    """Allow a regular merge commit only if it keeps both history and all bytes."""
    expected = commit(expected)
    ref = api(repo, "git/ref/tags/" + STABLE_TAG)["object"]
    if ref["type"] == "tag":
        ref = api(repo, "git/tags/" + commit(ref["sha"]))["object"]
    require(ref["type"] == "commit" and ref["sha"] == expected, f"{repo}: tag moved")
    main = api(repo, "commits/main")
    head = commit(main["sha"])
    if head == expected:
        return
    target = api(repo, "git/commits/" + expected)
    require(main["commit"]["tree"]["sha"] == target["tree"]["sha"], f"{repo}: main tree differs")
    diff = api(repo, f"compare/{expected}...{head}")
    require(diff["merge_base_commit"]["sha"] == expected, f"{repo}: main lost release history")


def check_sources(core, client):
    check_source("Vade", core)
    check_source(CLIENT, client)
    for repo, key in sorted(REPOS.items()):
        check_source(repo, STABLE_MODULE_SHAS[key])


def check_receipt(path, core):
    receipt = json.loads(path.read_bytes(), object_pairs_hook=distinct)
    require(receipt == {"core": commit(core), "modules": validate(STABLE_MODULE_SHAS)},
            "manual CI did not cover these exact Core and module commits")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_client(root, core, reviewed):
    require({p.name for p in root.iterdir()} == ASSETS | {MANIFEST}, "unexpected client file set")
    require(all(p.is_file() and not p.is_symlink() and p.stat().st_size for p in root.iterdir()),
            "invalid client asset")
    path = root / MANIFEST
    require(path.stat().st_size <= 65536 and digest(path) == reviewed, "unreviewed manifest")
    doc = json.loads(path.read_bytes(), object_pairs_hook=distinct)
    client = commit(doc["client"])
    require(doc["tag"] == STABLE_TAG and doc["core"] == commit(core)
            and re.fullmatch("[1-9][0-9]*", doc["run_id"]), "client does not match Core or tag")
    require(doc["files"] == {name: digest(root / name) for name in ASSETS}, "client asset mismatch")
    return client


if __name__ == "__main__":
    match sys.argv[1:]:
        case ["sources", core, client]:
            check_sources(core, client)
        case ["ci", receipt, core]:
            check_receipt(Path(receipt), core)
        case ["publish", client_dir, core, reviewed]:
            client = check_client(Path(client_dir), core, reviewed)
            check_sources(core, client)
        case _:
            raise SystemExit("expected sources CORE CLIENT | ci RECEIPT CORE | publish DIR CORE DIGEST")
