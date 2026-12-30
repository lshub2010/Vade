#!/usr/bin/env bash
# Build only this checkout's locally generated package. Use disposable Docker
# objects, two distinct volumes, no published ports and an internal network.
set -euo pipefail
archive=${1:?local package path}
wheels=${2:?local wheel directory}
test -f "$archive"
test -d "$wheels"
work=$(mktemp -d)
name="vade-smoke-$(python -c 'import secrets;print(secrets.token_hex(8))')"
cleanup() {
  docker rm -f "$name-core" "$name-module" >/dev/null 2>&1 || true
  docker volume rm "$name-core" "$name-module" >/dev/null 2>&1 || true
  docker network rm "$name" >/dev/null 2>&1 || true
  docker image rm "$name" >/dev/null 2>&1 || true
  rm -rf -- "$work"
}
trap cleanup EXIT
mkdir -p "$work/dist/container/wheels" "$work/runtime/tls"
cp deploy/{docker-compose.yml,docker-compose.production.yml,docker-compose.modules.yml} "$work/"
cp deploy/{Dockerfile,.dockerignore,container_health.py,container_verify.py} "$work/"
cp "$archive" "$work/dist/container/vade-core.tar.gz"
cp "$wheels"/*.whl "$work/dist/container/wheels/"
digest=$(sha256sum "$archive" | cut -d' ' -f1)
export VADE_ARCHIVE_SHA256="$digest" VADE_RUNTIME_DIR="$work/runtime"
# Substitute only disposable resources and faster health timings. Keep the
# production command, mount restrictions and build policy from the overlay.
cat > "$work/isolated.yml" <<EOF
services:
  vade-core:
    image: $name
    ports: !reset []
    restart: "no"
    container_name: $name-core
    healthcheck:
      test: ["CMD", "/opt/vade/.venv/bin/python", "/usr/local/bin/vade_health.py"]
      interval: 2s
      start_period: 3s
volumes:
  vade-data:
    name: $name-core
    external: true
networks:
  default:
    name: $name
    external: true
EOF
: > "$work/empty.env"
stack=(docker compose -p "$name" --env-file "$work/empty.env" -f "$work/docker-compose.yml"
       -f "$work/docker-compose.production.yml" -f "$work/isolated.yml")
"${stack[@]}" config --format json | python -c '
import json,sys
service=json.load(sys.stdin)["services"]["vade-core"]
assert not service.get("ports") and service["read_only"]
assert service["build"]["args"]["VADE_WHEEL_POLICY"]=="locked"
assert "--production" in service["command"]
'
"${stack[@]}" build vade-core
docker network create --internal "$name" >/dev/null
docker volume create "$name-core" >/dev/null
docker volume create "$name-module" >/dev/null
common=(--read-only --tmpfs /tmp:rw,nosuid,nodev --user 10001:10001 --cap-drop ALL
        --security-opt no-new-privileges --workdir /opt/vade)
python=/opt/vade/.venv/bin/python
data=/var/lib/vade
# Exchange public inputs only. Do not mount the server's identity in the peer.
docker run --rm -i --network none "${common[@]}" -v "$name-module:$data" --entrypoint "$python" "$name" - > "$work/module.pub" <<'PY'
import sys
sys.path.insert(0, '/opt/vade/sdk/python')
from vade_sdk.transport import load_or_create_key
print(load_or_create_key('/var/lib/vade/module.key')[1].hex())
PY
grep -qxE '[0-9a-f]{64}' "$work/module.pub"
docker run --rm -i --network none "${common[@]}" -v "$name-core:$data" --entrypoint "$python" "$name" - "$(cat "$work/module.pub")" > "$work/public" <<'PY'
import sys
from pathlib import Path
from vade.identity.tls import ensure_certificates
from vade.identity.store import load_or_create
from vade.identity.whitelist import Whitelist
root=Path('/var/lib/vade/state')
root.mkdir(mode=0o700)
cert,_=ensure_certificates(None,None,root,san=['vade-core'])
identity=load_or_create(root)
Whitelist(root/'identity/whitelist.json').enroll_module('org.example.probe','main',bytes.fromhex(sys.argv[1]))
print(identity.public_key_hex)
print(Path(cert).read_text().strip())
PY
head -1 "$work/public" > "$work/core.pub"
grep -qxE '[0-9a-f]{64}' "$work/core.pub"
tail -n+2 "$work/public" > "$work/runtime/tls/ca.crt"
cat > "$work/runtime/core.toml" <<'TOML'
[core]
data_dir = "/var/lib/vade/state"
listen = "0.0.0.0:8443"
admin_host = "127.0.0.1:8444"
[tls]
cert = "/var/lib/vade/state/tls/server.crt"
key = "/var/lib/vade/state/tls/server.key"
TOML
cp "$work/runtime/core.toml" "$work/base.toml"
cat >> "$work/runtime/core.toml" <<'TOML'
[llm]
provider = "module"
fallback_to_builtin = true
model = "fixture"
base_url = "https://model.invalid/v1"
api_key_env = "VADE_LLM_API_KEY"
TOML
check=("${stack[@]}" run --rm --no-deps -T vade-core --config /etc/vade/core.toml --production --check-config)
# An ambient host export must not leak in. Only the Core-specific raw file
# supplies the fixture, and only at runtime. This check never calls a model.
status=0
VADE_LLM_API_KEY=host-only "${check[@]}" >"$work/missing.log" 2>&1 || status=$?
test "$status" = 2
grep -q 'llm.api_key_env' "$work/missing.log"
(umask 077; printf '%s\n' 'VADE_LLM_API_KEY=fixture$literal' > "$work/runtime/core-model.env")
"${check[@]}"
"${stack[@]}" run --rm --no-deps -T --entrypoint "$python" vade-core -c \
  'import os; assert os.environ["VADE_LLM_API_KEY"] == "fixture$literal"'
mkdir -p "$work/runtime/modules"
for module in echo fs shell web model memory mcp-bridge; do
  : > "$work/runtime/modules/$module.env"
done
# Public placeholders only. Resolve the full module overlay without starting
# another Core, building sibling repositories or printing resolved secrets.
(
  export VADE_MODULES_DIR="$work"
  for key in CORE_PUBLIC_KEY CORE_TLS_SHA256 SDK_SHA256 ECHO_SHA256 FS_SHA256 SHELL_SHA256 \
             WEB_SHA256 MODEL_SHA256 MEMORY_SHA256 MCP_BRIDGE_SHA256; do
    export "VADE_$key=$digest"
  done
  "${stack[@]}" -f "$work/docker-compose.modules.yml" config --format json | python -c '
import json, sys
config = json.load(sys.stdin)
core = config["services"].pop("vade-core")
assert "--production" in core["command"] and not core.get("ports")
assert "VADE_LLM_API_KEY" in core["environment"]
assert len(config["services"]) == 7
assert all("VADE_LLM_API_KEY" not in s.get("environment", {}) for s in config["services"].values())
assert config["volumes"]["vade-data"]["name"] == core["container_name"]
'
)
echo "Core key preflight passed: missing refused, fixture accepted, seven modules isolated"
rm "$work/runtime/core-model.env"
cp "$work/base.toml" "$work/runtime/core.toml"
cat >> "$work/runtime/core.toml" <<'TOML'
[llm]
provider = "module"
fallback_to_builtin = false
TOML
chmod 444 "$work/runtime/tls/ca.crt" "$work/runtime/core.toml"
for cycle in 1 2; do
  "${stack[@]}" up --no-build --pull never -d vade-core
  test -z "$(docker port "$name-core")"
  for attempt in {1..40}; do
    status=$(docker inspect -f '{{.State.Status}}/{{.State.Health.Status}}' "$name-core")
    if [[ "$status" == running/healthy ]]; then break; fi
    [[ "$status" == running/* ]] || { echo "Core exited during startup"; exit 1; }
    sleep 1
  done
  [[ "$status" == running/healthy ]] || { echo "Core readiness timeout"; exit 1; }
  docker exec "$name-core" "$python" -I deploy/check_service.py --ca-file /etc/vade/tls/ca.crt --json
  docker run --rm -i --name "$name-module" --network "$name" "${common[@]}" \
    -v "$name-module:$data" -v "$work/runtime/tls/ca.crt:/etc/vade/tls/ca.crt:ro" \
    -e CORE_TLS_CA_FILE=/etc/vade/tls/ca.crt --entrypoint "$python" "$name" - "$(cat "$work/core.pub")" <<'PY'
import asyncio, sys
sys.path.insert(0,'/opt/vade/sdk/python')
from vade_sdk import ModuleApp, ToolSpec
from vade_sdk.transport import Client,load_or_create_key
async def main():
    app=ModuleApp('org.example.probe','1.0.0')
    app.add_tool(ToolSpec('ping',lambda: {'ok': True},'Probe'))
    seed,_=load_or_create_key('/var/lib/vade/module.key')
    async with asyncio.timeout(15):
        peer=await Client.connect(app,'wss://vade-core:8443/ws',seed,bytes.fromhex(sys.argv[1]))
        try:
            registration=await peer.request('module/register',app.manifest(),timeout=5)
            if registration.get('accepted') is not True:
                raise RuntimeError('module registration refused')
            await peer.request('module/heartbeat',{'load':0,'inflight':0},timeout=5)
        finally:
            await peer.close()
asyncio.run(main())
PY
  docker stop -t 25 "$name-core" >/dev/null
  test "$(docker inspect -f '{{.State.ExitCode}}' "$name-core")" = 0
  docker rm "$name-core" >/dev/null
  echo "Cycle $cycle passed: readiness, WSS module registration, heartbeat and graceful stop"
done
