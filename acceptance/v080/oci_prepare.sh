#!/usr/bin/env bash
# The separate host lanes passed. Prepare exactly the same x64 OCI inputs, not a second bare run.
set -euo pipefail
umask 077
test "$(uname -s):$(uname -m)" = Linux:x86_64
test "$(id -u)" -ne 0
source /etc/os-release
test "$ID:$VERSION_ID" = ubuntu:24.04
test "$RUNNER_ARCH" = X64
test ! -e /.dockerenv
systemd-detect-virt --vm --quiet
p=$RUNNER_TEMP/vade-posix
pack=vade-core-0.8.0-beta-linux-x86_64
mkdir "$p/unpack" "$p/wheels"
# stage.py has already independently verified the exact tar and all fixed static entries.
tar --no-same-owner -xzf "$p/assets/$pack.tar.gz" -C "$p/unpack"
PIP_CONFIG_FILE=/dev/null python -m pip --isolated download --only-binary=:all: --no-deps --require-hashes --index-url https://pypi.org/simple   -r "$p/unpack/$pack/deploy/local-cp312-x64.txt" -d "$p/wheels"
