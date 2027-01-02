"""Stamp the SDK in the current release checkout, before either packaging job."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path


# This is a release policy, not a dependency solver. Unknown series fail closed
# in sdk_version(); a tag alone never authorizes widening an existing pin.
COORDINATED_BETA = "v0.8.0-beta"
BETA_SDK = "0.8.0+b00"
BETA_MODULE = "1.0.0+sdk080b00"
NUMBERED_BETA = "v0.8.0-beta.1"
# Exact reviewed pairs only; no prerelease regex may opt into this lane.
COORDINATED = {
    COORDINATED_BETA: (BETA_SDK, BETA_MODULE),
    NUMBERED_BETA: ("0.8.0+b01", "1.0.0+sdk080b01"),
}
BASELINE = frozenset({"echo", "fs", "shell", "web", "model", "memory", "mcp-bridge"})
# Keep the stable pair out of COORDINATED, which grants beta promotion access.
# The release workflow checks out only this file alongside each source clone.
STABLE_TAG = "v0.10.0"
RELEASE_PAIRS = {**COORDINATED, STABLE_TAG: ("0.10.0", "1.0.0+sdk0100")}
STABLE_MODULE_SHAS = {
    "echo": "3e319c42648bf921283477b0da7923847596afc1",
    "fs": "1f9f01a874f03867a2a37b28cf807573be45be13",
    "mcp-bridge": "7b0da4d39a2d3eb439323e2b6a6b53f8937749ff",
    "memory": "f01763e8f5e53eb3d67b4bdf026b2a93fe8e8981",
    "model": "5666fde7d203060357e20890c96c679fe476808a",
    "shell": "3ae1510efbba26ce345bba4f8d217dad2d804563",
    "web": "910f9119c27583835a1dfecef56e3b60f280b6ea",
}


def verify_stable_source(root: Path, module: str) -> None:
    """Check the exact input before changing metadata in a disposable clone."""
    if module not in BASELINE or STABLE_MODULE_SHAS.keys() != BASELINE:
        raise ValueError("unexpected stable module set")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    if head != STABLE_MODULE_SHAS[module]:
        raise ValueError(f"unreviewed {module} commit for {STABLE_TAG}")
    if subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all",
                                "--ignored"], cwd=root):
        raise ValueError(f"dirty {module} source for {STABLE_TAG}")


def release_pin(tag: str) -> str:
    pin = "==0.2.*"
    if tag in RELEASE_PAIRS:
        pin = f"=={RELEASE_PAIRS[tag][0].rsplit('.', 1)[0]}.*"
    sdk_version(tag, pin)
    return pin


def sdk_version(tag: str, module_pin: str) -> str:
    """Match the release workflow's stable/beta convention; Core needs no pip install."""
    base, _, suffix = tag.removeprefix("v").partition("-")
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", base):
        raise ValueError("expected a release tag with a numeric major.minor.patch")
    if base.startswith("0.8.") and tag not in COORDINATED:
        raise ValueError("unreviewed coordinated SDK tag")
    if base.startswith("0.10.") and tag != STABLE_TAG:
        raise ValueError("unreviewed stable SDK tag")
    if module_pin != f"=={base.rsplit('.', 1)[0]}.*":
        raise ValueError(f"{base} does not match the module pin {module_pin}")
    # A PEP 440 local version, not a prerelease, satisfies the modules' ==0.2.*.
    if suffix == "beta":
        return base + "+b00"
    if suffix.startswith("beta."):
        number = suffix[5:]
        if not re.fullmatch(r"[0-9]+", number):
            raise ValueError("beta number must be decimal digits")
        return f"{base}+b{int(number):02d}"
    # Preserve the existing non-beta mapping; no new pre-release scheme here.
    return base


def stamp(root: Path, tag: str, module_pin: str) -> str:
    version = sdk_version(tag, module_pin)
    sdk = root / "sdk" / "python"
    updates = {}
    for path, key in ((sdk / "pyproject.toml", "version"),
                      (sdk / "vade_sdk" / "__init__.py", "__version__")):
        source = path.read_text(encoding="utf-8")
        matches = re.findall(rf"^{key}\s*=.*$", source, flags=re.MULTILINE)
        before = version if tag == STABLE_TAG else "0.1.0"
        literal = f'{key} = "{before}"'
        if matches != [literal]:
            raise ValueError(f"expected exactly one {literal} in {path.name}")
        updates[path] = re.sub(rf"^{re.escape(literal)}$", f'{key} = "{version}"',
                               source, flags=re.MULTILINE)
    # Check both inputs before writing either; a stale placeholder must fail CI.
    if tag == STABLE_TAG:
        return version  # Stable source and installed SDK must be identical.
    for path, data in updates.items():
        path.write_text(data, encoding="utf-8")
        if path.read_text(encoding="utf-8") != data:
            raise ValueError(f"could not verify version in {path.name}")
    return version


def stage_module(root: Path, tag: str, module: str, installed_sdk: str) -> None:
    """Verify and stamp only the disposable matching-tag clone, never a source repo.

    The seven aggregate modules have one known source shape. Changing either
    the source policy or release pairing requires an explicit review. Older
    releases keep their historical metadata and must still install offline.
    """
    expected = sdk_version(tag, release_pin(tag))
    if module not in BASELINE or installed_sdk != expected:
        raise ValueError("unexpected module or SDK artifact")
    if tag not in RELEASE_PAIRS:
        return
    sdk, module_version = RELEASE_PAIRS[tag]
    import tomllib  # release runner uses Python 3.12
    path = root / "pyproject.toml"
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing regular module metadata file")
    source = path.read_text(encoding="utf-8")
    config = tomllib.loads(source)
    project = config.get("project", {})
    stable = tag == STABLE_TAG
    source_version = module_version if stable else "1.0.0"
    source_pin = expected if stable else "0.2.*"
    if (expected != sdk or project.get("name") != module + "-module"
            or project.get("version") != source_version
            or project.get("dependencies") != [f"vade-sdk=={source_pin}"]
            or project.get("optional-dependencies", {}).get("core") != ["vade-sdk[core]"]):
        raise ValueError("unexpected module metadata, review source before staging")
    if stable:
        return
    staged = source
    for key, old, new in (("version", '"1.0.0"', f'"{module_version}"'),
                          ("dependencies", '["vade-sdk==0.2.*"]', f'["vade-sdk=={expected}"]')):
        staged, count = re.subn(rf"^{key} = {re.escape(old)}$", f"{key} = {new}",
                                staged, flags=re.MULTILINE)
        if count != 1:
            raise ValueError(f"expected one module {key} placeholder")
    project["version"] = module_version
    project["dependencies"] = [f"vade-sdk=={expected}"]
    if tomllib.loads(staged) != config:
        raise ValueError("unrelated metadata changed while staging")
    path.write_text(staged, encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--pin":
        print(release_pin(sys.argv[2]))
    elif len(sys.argv) == 3 and sys.argv[1] == "--module-shas":
        if sys.argv[2] != STABLE_TAG:
            raise SystemExit("no stable module lock for this tag")
        print(json.dumps(STABLE_MODULE_SHAS, sort_keys=True, separators=(",", ":")))
    elif len(sys.argv) == 5 and sys.argv[1] == "--stage-module":
        import importlib.metadata
        if sys.argv[4] != "--disposable-clone":
            raise SystemExit("module staging requires a disposable clone")
        if sys.argv[2] == STABLE_TAG:
            verify_stable_source(Path.cwd(), sys.argv[3])
        stage_module(Path.cwd(), sys.argv[2], sys.argv[3], importlib.metadata.version("vade-sdk"))
    elif len(sys.argv) == 3:
        print(stamp(Path.cwd(), sys.argv[1], sys.argv[2]))
    else:
        raise SystemExit("usage: stamp_sdk_version.py RELEASE_TAG MODULE_PIN | "
                         "--pin RELEASE_TAG | --module-shas RELEASE_TAG | "
                         "--stage-module RELEASE_TAG MODULE --disposable-clone")
