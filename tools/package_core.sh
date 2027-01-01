#!/usr/bin/env bash
# Package a relocatable Vade core tree for one Linux architecture.
# usage: tools/package_core.sh <version> <arch> <path-to-libvade_protocol.so> <out-dir>
set -euo pipefail

VERSION="${1:?version, e.g. 0.0.2-alpha}"
ARCH="${2:?arch, e.g. x86_64 or aarch64}"
SO="${3:?path to libvade_protocol.so}"
OUT="${4:?output directory}"

# Validate path components before constructing or clearing a staging tree.
[[ "$VERSION" =~ ^[A-Za-z0-9][A-Za-z0-9._+-]*$ ]] || { echo "invalid version" >&2; exit 1; }
[[ "$ARCH" == x86_64 || "$ARCH" == aarch64 ]] || { echo "unsupported architecture" >&2; exit 1; }
case "$VERSION" in
  0.8.0-beta) sdk_version=0.8.0+b00 ;;
  0.8.0-beta.1) sdk_version=0.8.0+b01 ;;
  0.8.*) echo "package_core: unreviewed 0.8 release" >&2; exit 1 ;;
  0.10.0) sdk_version=0.10.0 ;;
  0.10.*) echo "package_core: unreviewed 0.10 release" >&2; exit 1 ;;
  *) sdk_version= ;;
esac

ROOT="vade-core-${VERSION}-linux-${ARCH}"
STAGE="${OUT}/${ROOT}"

rm -rf "${STAGE}"
mkdir -p "${STAGE}/protocol/core/python" "${STAGE}/sdk" "${STAGE}/admin-ui"
mkdir -p "${OUT}"

# Runtime Python package, without caches or test trees.
cp -a core "${STAGE}/core"
find "${STAGE}/core" -type d -name __pycache__ -prune -exec rm -rf {} +
rm -rf "${STAGE}/core/tests"

# Protocol: generated Python bindings plus the architecture-specific native lib.
cp -a protocol/core/python/vade_protocol.py "${STAGE}/protocol/core/python/"
cp -a protocol/core/python/README.md "${STAGE}/protocol/core/python/" 2>/dev/null || true
install -m 0755 "${SO}" "${STAGE}/protocol/core/python/libvade_protocol.so"

# Contracts and Python SDK are runtime inputs for modules and tooling.
cp -a schema "${STAGE}/schema"
cp -a sdk/python "${STAGE}/sdk/python"
find "${STAGE}/sdk" -type d -name __pycache__ -prune -exec rm -rf {} +

# Release staging only: do not change a source checkout or a legacy tarball.
if [[ -n "$sdk_version" ]]; then
  python3 - "$STAGE" "$VERSION" "$sdk_version" <<'PYTHON'
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
for rel, before, after in (
    ("core/vade/__init__.py", "0.10.0" if sys.argv[2] == "0.10.0" else "0.2.0-beta.1", sys.argv[2]),
    ("sdk/python/vade_sdk/__init__.py", sys.argv[3], sys.argv[3]),
):
    path = root / rel
    if not path.is_file() or path.resolve() != root.resolve() / rel:
        raise SystemExit(f"Missing or symlinked runtime version source: {rel}")
    content = path.read_text(encoding="utf-8")
    marker = f'__version__ = "{before}"'
    if re.findall(r"^__version__\s*=.*$", content, re.M) != [marker]:
        raise SystemExit(f"Unexpected runtime version in {rel}")
    if before != after:
        path.write_text(content.replace(marker, f'__version__ = "{after}"'), encoding="utf-8")
PYTHON
fi

# The admin plane serves this prebuilt bundle; no Node.js on the target.
if [[ -n "$sdk_version" ]] && [ ! -s admin-ui/dist/index.html ]; then
  echo "package_core: $VERSION requires a built admin UI" >&2
  exit 1
fi
if [ -d admin-ui/dist ]; then
  cp -a admin-ui/dist "${STAGE}/admin-ui/dist"
else
  echo "package_core: admin-ui/dist missing; admin UI will be unavailable" >&2
fi

# Archive readers need runtime instructions, not source-only links or build commands.
# A missing legal notice, dependency list or linked guide makes this bundle incomplete.
copy_public() {
  local src="$1" dest="${2:-$1}"
  if [ ! -f "$src" ] || [ -L "$src" ] || [[ "$src" == docs/* && -L docs ]] ||
     [[ "$src" == docs/rfc/* && -L docs/rfc ]]; then
    echo "package_core: missing or symlinked required file: $src" >&2
    exit 1
  fi
  install -D -m 0644 "$src" "${STAGE}/$dest"
}
for f in requirements.txt LICENSE NOTICE docs/DEPLOYMENT.md docs/DEPLOYMENT.zh-CN.md \
         docs/PAIRING.md docs/QUICKSTART.md docs/rfc/RFC-0031-local-module-install.md; do
  copy_public "$f"
done
copy_public README.linux.md README.md
copy_public README.linux.zh-CN.md README.zh-CN.md
# Never copy deploy/ recursively: local archives, env files and TLS keys may
# exist next to the templates. Only ship reviewed, regular source files.
if [ -L deploy ] || [ -L deploy/systemd ]; then
  echo "package_core: refused symlinked deployment directory" >&2
  exit 1
fi
for sample in .dockerignore Caddyfile Dockerfile README.md container.toml.example \
              container_health.py container_verify.py check_service.py start_local.py local-cp312-x64.txt core.toml.example docker-compose.yml env.example \
              docker-compose.production.yml docker-compose.modules.yml modules.env.example nginx.conf systemd/vade-core.service; do
  copy_public "deploy/${sample}"
done

cat > "${STAGE}/install.sh" <<'INSTALL'
#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [[ $# == 0 ]]; then
  python3 -m venv .venv
  .venv/bin/python -m pip install -r requirements.txt
elif [[ $# == 2 && "$1" == --offline && "$2" == /* && -d "$2" ]]; then
  # Only the reviewed platform has a complete wheel digest set.
  python3 -I -c 'import platform, sys
if (sys.platform, platform.machine(), sys.implementation.name, sys.version_info[:2]) != ("linux", "x86_64", "cpython", (3, 12)):
    sys.exit("offline install requires Linux x86_64 and CPython 3.12")'
  if [[ -e .venv || -L .venv ]]; then
    echo "offline install needs a fresh release directory without .venv" >&2
    exit 1
  fi
  python3 -I -m venv .venv
  PIP_CONFIG_FILE=/dev/null .venv/bin/python -I -m pip --isolated --disable-pip-version-check \
    --no-input install --no-index --no-cache-dir --only-binary=:all: --require-hashes \
    --find-links "$2" -r deploy/local-cp312-x64.txt
else
  echo "usage: ./install.sh [--offline /absolute/wheelhouse]" >&2
  exit 2
fi
.venv/bin/python -I -m pip check
PYTHONPATH=core:protocol/core/python .venv/bin/python -s -c 'import vade, vade_protocol
if vade_protocol.protocol_version() != 1:
    raise SystemExit("incompatible protocol library")'
cat <<'EOF'
Python environment installed; Core has not started.
  PYTHONPATH="core:protocol/core/python" .venv/bin/python -m vade --help
Review README.md or README.zh-CN.md before choosing a model and starting Core.
EOF
INSTALL
chmod +x "${STAGE}/install.sh"

# Refuse to ship caches or local virtualenvs.
if find "${STAGE}" \( -name __pycache__ -o -name '*.pyc' -o -name '.venv' \) -print -quit | grep -q .; then
  echo "package_core: refused to package caches/venv" >&2
  exit 1
fi

tar -C "${OUT}" -czf "${OUT}/${ROOT}.tar.gz" "${ROOT}"
echo "${OUT}/${ROOT}.tar.gz"
