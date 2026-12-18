#!/usr/bin/env bash
set -euo pipefail
umask 077
source_sha=ce0676fb2103a685df4e880e655e8f2d823cac17
subject="$GITHUB_WORKSPACE/subject"
[[ "$(git -C "$subject" rev-parse HEAD)" = "$source_sha" ]]
test -z "$(git -C "$subject" status --porcelain)"
test "$(id -u)" -ne 0
case "$(uname -s):$(uname -m)" in
  Darwin:arm64)
    test "$RUNNER_OS:$RUNNER_ARCH" = macOS:ARM64
    test "$(sysctl -in sysctl.proc_translated 2>/dev/null || true)" != 1
    native=libvade_protocol.dylib; platform=macos-arm64
    ;;
  Linux:aarch64)
    test "$RUNNER_OS:$RUNNER_ARCH" = Linux:ARM64
    source /etc/os-release
    test "$ID:$VERSION_ID" = ubuntu:24.04
    test ! -e /.dockerenv && systemd-detect-virt --vm --quiet
    test -z "${QEMU_LD_PREFIX:-}"
    native=libvade_protocol.so; platform=ubuntu-24.04-arm64
    ;;
  *) exit 1;;
esac
mkdir "$RUNNER_TEMP/vade-posix-source"
scratch="$RUNNER_TEMP/vade-posix-source"
export CARGO_TARGET_DIR="$scratch/cargo"
export PYTHONDONTWRITEBYTECODE=1
cd "$subject"
python -c 'import platform,struct,sys; assert sys.version_info[:2] == (3,12) and struct.calcsize("P")==8 and platform.machine() in ("arm64","aarch64")'
rustc -vV | grep -E '^(release|host|commit-hash): '
cargo build --locked --release --features uniffi --lib -j 2 --manifest-path protocol/core/Cargo.toml
case "$platform" in
  macos-arm64) file "$CARGO_TARGET_DIR/release/$native" | grep -F arm64 ;;
  ubuntu-24.04-arm64) file "$CARGO_TARGET_DIR/release/$native" | grep -F 'ARM aarch64' ;;
esac
cp "$CARGO_TARGET_DIR/release/$native" "protocol/core/python/$native"
python -m venv "$scratch/venv"
py="$scratch/venv/bin/python"
PIP_CONFIG_FILE=/dev/null "$py" -m pip --isolated install --disable-pip-version-check \
  --no-cache-dir --only-binary=:all: --index-url https://pypi.org/simple -r requirements.txt
"$py" -m pip check
"$py" -m pip list --format=freeze
export VADE_TEST_SUBJECT="$subject" PYTHONPATH="$subject/core:$subject/protocol/core/python"
"$py" -B "$GITHUB_WORKSPACE/acceptance/v080-source/smoke.py"
test "$(git rev-parse HEAD)" = "$source_sha"
git diff --exit-code "$source_sha"
printf 'PASS NATIVE SOURCE ONLY: %s source=%s; no release artifacts, install archive, historical upgrade, OCI or publication tested.\n' "$platform" "$source_sha"
