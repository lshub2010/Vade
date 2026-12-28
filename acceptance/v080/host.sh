#!/usr/bin/env bash
set -euo pipefail
umask 077
g=$GITHUB_WORKSPACE/acceptance/v080
cd "$GITHUB_WORKSPACE/subject"
[[ "$(git rev-parse HEAD)" == 1051a907bafe926eb377a0fcfbaf763f13d1e32e ]]
p=$RUNNER_TEMP/vade-posix
test "$(id -u)" -ne 0
case "$(uname -s):$(uname -m)" in
  Darwin:arm64)
    test "$RUNNER_OS:$RUNNER_ARCH" = macOS:ARM64
    test "$(sysctl -in sysctl.proc_translated 2>/dev/null || true)" != 1
    cargo build --locked --release --features uniffi --lib --manifest-path protocol/core/Cargo.toml
    cp protocol/core/target/release/libvade_protocol.dylib protocol/core/python/
    file protocol/core/python/libvade_protocol.dylib | grep -F arm64
    python -m venv "$PWD/.venv"
    PIP_CONFIG_FILE=/dev/null "$PWD/.venv/bin/python" -m pip --isolated install --only-binary=:all: --index-url https://pypi.org/simple -r requirements.txt
    export PYTHONPATH="$PWD/core:$PWD/protocol/core/python"
    py="$PWD/.venv/bin/python"
    new="$PWD"
    previous="$GITHUB_WORKSPACE/previous"
    test "$(git -C "$previous" rev-parse HEAD)" = e43c2330ef647afc92899df5be5b386a9721261e
    (cd "$previous"
     cargo build --locked --release --features uniffi --lib --manifest-path protocol/core/Cargo.toml
     cp protocol/core/target/release/libvade_protocol.dylib protocol/core/python/
     file protocol/core/python/libvade_protocol.dylib | grep -F arm64
     cmp requirements.txt "$new/requirements.txt"
     python -m venv .venv
     .venv/bin/python -m pip --isolated install --only-binary=:all: --index-url https://pypi.org/simple -r requirements.txt)
    ;;
  Linux:x86_64|Linux:aarch64)
    a=$(uname -m)
    if [[ $a = aarch64 ]]; then test "$RUNNER_ARCH" = ARM64; else test "$RUNNER_ARCH" = X64; fi
    source /etc/os-release
    test "$ID:$VERSION_ID" = ubuntu:24.04
    # A process inside a container is not the VM lane.
    test ! -e /.dockerenv
    systemd-detect-virt --vm --quiet
    test -z "${QEMU_LD_PREFIX:-}"
    pack="vade-core-0.8.0-beta-linux-$a"
    mkdir "$p/unpack"
    tar --no-same-owner -xzf "$p/assets/$pack.tar.gz" -C "$p/unpack"
    cd "$p/unpack/$pack"
    mkdir "$p/wheels"
    if [[ $a = x86_64 ]]; then
      python -m pip --isolated download --only-binary=:all: --no-deps --require-hashes --index-url https://pypi.org/simple -r deploy/local-cp312-x64.txt -d "$p/wheels"
    else
      python -m pip --isolated download --only-binary=:all: --index-url https://pypi.org/simple -r requirements.txt -d "$p/wheels"
    fi
    PIP_CONFIG_FILE=/dev/null PIP_NO_INDEX=1 PIP_FIND_LINKS="$p/wheels" PIP_DISABLE_PIP_VERSION_CHECK=1 ./install.sh
    .venv/bin/python -m pip check
    export PYTHONPATH="$PWD/core:$PWD/protocol/core/python"
    py="$PWD/.venv/bin/python"
    new="$PWD"
    legacy="vade-core-0.2.0-beta.1-linux-$a"
    previous="$p/unpack/$legacy"
    if [[ $a = x86_64 ]]; then
      oldsha=95098345685cd4f0eb6c0753120e9c7816a8d1968f1ff1d74fbfa0b52d637aa3
    else
      oldsha=724d89560d04a545d59de1341ba4c9651b4133573ed71f2d8d6b70066521547e
    fi
    oldbase=https://github.com/lshub2010/Vade/releases/download/v0.2.0-beta.1
    curl --proto '=https' --proto-redir '=https' -fsSL --max-time 90 "$oldbase/SHA256SUMS" -o "$p/legacy-sums"
    curl --proto '=https' --proto-redir '=https' -fsSL --max-time 90 "$oldbase/$legacy.tar.gz" -o "$p/$legacy.tar.gz"
    (cd "$p"
     echo 'b7f4277e05d97af2286a3e5f8d469ce8eb35f8e26eaaddf2870793d74d7e4c37  legacy-sums' | sha256sum -c -
     test "$(grep -F "$legacy.tar.gz" legacy-sums)" = "$oldsha  $legacy.tar.gz"
     echo "$oldsha  $legacy.tar.gz" | sha256sum -c -
     python - "$legacy.tar.gz" <<'PYOLD'
import pathlib,sys,tarfile
p=pathlib.Path(sys.argv[1])
with tarfile.open(p) as t:
    names = t.getmembers()
    root = p.name.removesuffix(".tar.gz")
    if (not 0<len(names)<=2048 or sum(i.size for i in names)>100*1024**2
        or len({i.name for i in names})!=len(names)
        or not all((i.isdir() or i.isfile()) and not i.mode&0o6000
                   and pathlib.PurePosixPath(i.name).parts[0]==root
                   and ".." not in pathlib.PurePosixPath(i.name).parts for i in names)):
        raise ValueError("old archive shape")
    t.extractall(path="unpack",filter="data")
PYOLD
    )
    (cd "$previous"
     cmp requirements.txt "$new/requirements.txt"
     PIP_CONFIG_FILE=/dev/null PIP_NO_INDEX=1 PIP_FIND_LINKS="$p/wheels" PIP_DISABLE_PIP_VERSION_CHECK=1 bash install.sh)
    ;;
  *) exit 1;;
esac
export PYTHONDONTWRITEBYTECODE=1
"$py" "$g/smoke.py"
"$py" "$g/rollback.py" run "$previous" "$new"
