#!/usr/bin/env bash
# CI only. Run the packaged unit on a disposable GitHub VM. Never start,
# enable, stop, reload or replace an existing Vade service or its state.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted &&
   ${RUNNER_OS:-} == Linux && $EUID != 0 && $(cat /proc/1/comm) == systemd ]] ||
  { echo "requires a disposable GitHub-hosted systemd VM" >&2; exit 2; }
archive=$(realpath -e "${1:?local package}")
wheels=$(realpath -e "${2:?wheelhouse}")
umask 077
work=$(sudo -n mktemp -d /run/vade-ci-XXXXXXXXXXXX)
[[ $work =~ ^/run/vade-ci-[a-zA-Z0-9]{12}$ ]]
name=${work##*/}
unit="$name.service"
state="/var/lib/$name"
file="/run/systemd/system/$unit"
test ! -e "$state"
test ! -e "$file"
installed=false
cleanup() {
  if $installed; then
    sudo -n systemctl stop "$unit" || true
    sudo -n systemctl clean --what=state "$unit" || true
    sudo -n unlink "$file"
    sudo -n systemctl daemon-reload
  fi
  # Only remove this run's temporary package as the unprivileged owner.
  find "$work" -mindepth 1 -delete
  sudo -n rmdir "$work"
}
trap cleanup EXIT
sudo -n chown "$(id -u):$(id -g)" "$work"
tar -xzf "$archive" --strip-components=1 -C "$work"
"$work/install.sh" --offline "$wheels"
# Keep the sandbox, ExecStartPre, ExecStart, SIGTERM and restart policy.
# Relocate this run's paths and select the ordinary hosted runner account.
PYTHONPATH="$work/core:$work/protocol/core/python" "$work/.venv/bin/python" -s -B - "$work" <<'PY'
import grp
import os
from pathlib import Path
import pwd
import socket
import sys
from vade.identity.tls import ensure_certificates

root = Path(sys.argv[1])
name = root.name
assert os.getuid() != 0
cert, key = ensure_certificates(None, None, root)
with socket.socket() as data, socket.socket() as admin:
    for sock in (data, admin):
        sock.bind(("127.0.0.1", 0))
    dp, ap = data.getsockname()[1], admin.getsockname()[1]
(root / "ports").write_text(f"{dp} {ap}\n")
(root / "core.toml").write_text(
    f'[core]\ndata_dir="/var/lib/{name}/data"\nlisten="127.0.0.1:{dp}"\nadmin_host="127.0.0.1:{ap}"\n'
    f'[tls]\ncert="{cert}"\nkey="{key}"\n[llm]\nprovider="module"\nfallback_to_builtin=false\n')
unit = (root / "deploy/systemd/vade-core.service").read_text()
for source, target in (
    ("/opt/vade/current", str(root)), ("/etc/vade/", str(root) + "/"),
    ("User=vade\n", f"User={pwd.getpwuid(os.getuid()).pw_name}\n"),
    ("Group=vade\n", f"Group={grp.getgrgid(os.getgid()).gr_name}\n"),
    ("StateDirectory=vade\n", f"StateDirectory={name}\n"),
    ("[Service]\n", f"[Service]\nEnvironment=LD_LIBRARY_PATH={sys.base_prefix}/lib\n"),
):
    assert source in unit
    unit = unit.replace(source, target)
(root / "trial.service").write_text(unit)
PY
read -r data admin < "$work/ports"
sudo -n install -m 0644 "$work/trial.service" "$file"
installed=true
sudo -n systemctl daemon-reload
check=("$work/.venv/bin/python" -I "$work/deploy/check_service.py"
       --ca-file "$work/tls/server.crt" --data-port "$data" --admin-port "$admin" --json)
for action in start restart; do
  sudo -n systemctl "$action" "$unit"
  for attempt in {1..30}; do
    if "${check[@]}" >"$work/status"; then break; fi
    sleep 1
  done
  "${check[@]}"
  systemctl is-active --quiet "$unit"
  [[ $(systemctl show "$unit" -p NRestarts --value) == 0 ]]
  [[ $(stat -c %a "$state") == 700 && $(stat -c %a "$state/data/core.key") == 600 ]]
  if [[ $action == start ]]; then
    first=$(sha256sum "$state/data/core.key")
  else
    [[ $(sha256sum "$state/data/core.key") == "$first" ]]
  fi
  echo "systemd $action passed: preflight, HTTPS listeners, state permissions and persistent identity"
done
sudo -n systemctl stop "$unit"
[[ $(systemctl show "$unit" -p Result --value) == success ]]
[[ $(systemctl show "$unit" -p ExecMainStatus --value) == 0 ]]
if "${check[@]}" >/dev/null; then echo "unexpected readiness after stop"; exit 1; fi
echo "systemd stop passed: process exited cleanly and readiness ended"
