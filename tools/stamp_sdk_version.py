"""Stamp the SDK in the current release checkout, before either packaging job."""
from __future__ import annotations

import re
import sys
from pathlib import Path


def sdk_version(tag: str, module_pin: str) -> str:
    """Match the release workflow's stable/beta convention; Core needs no pip install."""
    base, _, suffix = tag.removeprefix("v").partition("-")
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", base):
        raise ValueError("expected a release tag with a numeric major.minor.patch")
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
        literal = f'{key} = "0.1.0"'
        if matches != [literal]:
            raise ValueError(f"expected exactly one {literal} in {path.name}")
        updates[path] = re.sub(rf"^{re.escape(literal)}$", f'{key} = "{version}"',
                               source, flags=re.MULTILINE)
    # Check both inputs before writing either; a stale placeholder must fail CI.
    for path, data in updates.items():
        path.write_text(data, encoding="utf-8")
        if path.read_text(encoding="utf-8") != data:
            raise ValueError(f"could not verify version in {path.name}")
    return version


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: stamp_sdk_version.py RELEASE_TAG MODULE_PIN")
    print(stamp(Path.cwd(), sys.argv[1], sys.argv[2]))
