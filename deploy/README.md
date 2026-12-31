# Deploying Core

These are operator templates for Linux, **not** a record of a production deployment or a
published image. Start with the [deployment guide](../docs/DEPLOYMENT.md)
([中文](../docs/DEPLOYMENT.zh-CN.md)). Use one data directory per running Core.
Keep actual configuration, credentials, TLS private keys and backups outside the checkout.

## Host process

- [core.toml.example](core.toml.example) and [env.example](env.example) illustrate the
  systemd layout. Review the model endpoint first: use `provider = "mock"` under `[llm]`
  for a local smoke test. The host template is **not** the container configuration.
- [systemd/vade-core.service](systemd/vade-core.service) expects the matching Linux
  archive installed at `/opt/vade/current` and configuration under `/etc/vade/`.
  Review the account, ownership, file modes and logging policy before enabling it.
  The unit runs offline preflight and starts with `--production`. Use the CLI
  without this option for mock trials. Keep setup and pairing credentials private.
  See [service checks](../docs/DEPLOYMENT.md#10-systemd) for the offline install and rollback.
- [Caddyfile](Caddyfile) and [nginx.conf](nginx.conf) proxy an **HTTP loopback**
  data listener. They neither serve the interactive Web client nor publish the admin
  listener. For Web, serve trusted static assets and route `/ui/*` and `/ws` through
  the same origin, preserving the host, Origin and WebSocket upgrade. For Web
  attachments, explicitly allow that HTTPS origin in `server.ui_origins` and its
  hostname in `server.listen_hosts`. An empty origin list can permit pairing
  while refusing browser uploads (403). See [Web client configuration](../docs/DEPLOYMENT.md#83-client-configuration).
  Do not reuse those HTTP upstreams against the HTTPS container below.

## Container: local Linux artifact only

[Dockerfile](Dockerfile) uses a local, reviewed Core archive. It checks the required
SHA-256 digest **before** extraction, installs from local wheels without a package
index, and loads the matching C-01 native binding. The base image still has to be
available. Use [docker-compose.yml](docker-compose.yml) with a recent Docker Compose
implementation supporting `bind.create_host_path`. Do not use an unreviewed archive
or a digest supplied only by the same untrusted download.

1. Start from the top of the source or unpacked release tree on a native Linux
   Docker host. Set `VADE_ARCHIVE` to the matching Linux tarball path, and
   `VADE_ARCHIVE_SHA256` to its **independently verified** 64-hex digest. Use
   the exact `requirements.txt` for that artifact. Start with a fresh staging
   directory. This preparation step can contact your configured package index;
   for an offline site, transfer the equivalent reviewed wheel set instead.

   ```bash
   set -eu
   : "${VADE_ARCHIVE:?}" "${VADE_ARCHIVE_SHA256:?}"
   export VADE_ARCHIVE_SHA256
   mkdir -p deploy/dist
   mkdir deploy/dist/container
   mkdir deploy/dist/container/wheels
   cp "$VADE_ARCHIVE" deploy/dist/container/vade-core.tar.gz
   docker run --rm --user "$(id -u):$(id -g)" \
     -v "$PWD/requirements.txt:/requirements.txt:ro" \
     -v "$PWD/deploy/dist/container/wheels:/wheels" \
     python:3.12-slim python -m pip download --no-cache-dir --only-binary=:all: \
     -d /wheels -r /requirements.txt
   ```

2. Export `VADE_RUNTIME_DIR` as an **absolute directory outside this tree**. Place a
   reviewed copy of [container.toml.example](container.toml.example) at
   `$VADE_RUNTIME_DIR/core.toml`. The model defaults to `mock`. Do not reuse the
   host template or put credentials in the image. Provide these files at runtime:

   | File under `$VADE_RUNTIME_DIR/tls/` | Requirement |
   |---|---|
   | `server.crt` | Current PEM chain for server authentication. Include **IP SAN `127.0.0.1`** for the local health probe and any actual service names. |
   | `server.key` | Matching unencrypted PEM private key, readable by uid/gid 10001, never world-readable. |
   | `ca.crt` | Trusted issuer PEM for the probe, or the explicitly trusted self-signed server certificate. |

   The data listener binds a non-loopback address **inside** the container, which
   requires TLS even though the host publishes only `127.0.0.1:8443`. The admin
   listener remains on container loopback, unpublished; the image suppresses the
   startup pairing banner. Do not remove certificate checks to make a probe pass.

3. Review the resolved bindings and build before starting a disposable instance.
   These commands are operator actions; a successful build is not a deployment test.

   ```bash
   docker compose -f deploy/docker-compose.yml config --quiet
   docker compose -f deploy/docker-compose.yml build vade-core
   docker compose -f deploy/docker-compose.yml up -d vade-core
   docker compose -f deploy/docker-compose.yml ps
   curl --noproxy 127.0.0.1 --cacert "$VADE_RUNTIME_DIR/tls/ca.crt" \
     -fsS https://127.0.0.1:8443/readyz
   ```

The trusted probe requires HTTP 200 and JSON `ok: true`, not just an open port.
Validate the admin CLI inside the container with the explicit data directory
`/var/lib/vade/data` (§7 of the deployment guide). Keep the named volume across
restarts and verify backup/restore before relying on it. Verify actual calls and
reconnection with a separately deployed module, as well as a real client, on every
target architecture. Successful source tests do **not** cover the container
runtime, host networking, ARM64, an update path, or third-party services.

## Production Compose on Linux x86-64

Use the matching reviewed Linux package, a trusted local base image, and native
CPython 3.12 wheels pinned by that package. Follow steps 1 and 2 above. For
production, populate the fresh wheels directory with the following download
command in place of the trial download. On an offline host, transfer these
wheels from a trusted connected machine with the same architecture.

```sh
docker run --rm --user "$(id -u):$(id -g)" \
  -v "$PWD/deploy/local-cp312-x64.txt:/lock.txt:ro" \
  -v "$PWD/deploy/dist/container/wheels:/wheels" python:3.12-slim \
  python -m pip download --no-cache-dir --only-binary=:all: --require-hashes -r /lock.txt -d /wheels
```

Replace the sample mock route with an approved production route in the external
configuration. For a separately enrolled model module set `provider = "module"`
and `fallback_to_builtin = false` under `[llm]`. Omit `model_module` or leave it
empty for automatic selection. To pin a module, use its exact ID. Verify a
first chat after registration. Stop any trial using port 8443 first. Select a stable,
dedicated Compose project name so an upgrade reuses its own volume. Never
switch a live stack to an empty volume. Back up state before replacing Core.

Use a Compose release supporting optional raw service env files. For a
credentialed built-in provider or fallback, set `api_key_env = "VADE_LLM_API_KEY"`
in `[llm]`. Have your secret manager write only that variable to
`$VADE_RUNTIME_DIR/core-model.env` outside the checkout (owner-only, mode 0600,
one `NAME=value` line, no quotes or `export`). Match the name if you use a
custom variable. An export on the host alone will not populate the container.
Omit the file for module-only or credential-free deployments. Never put this
key in the shared Compose interpolation file, build arguments or module files.
Use `config --quiet`. Rendered configuration and container inspection can expose
environment values. Recreate Core after rotation and repeat the preflight below.

```sh
production() {
  docker compose -p vade-production -f deploy/docker-compose.yml \
    -f deploy/docker-compose.production.yml "$@"
}
production config --quiet &&
production build vade-core &&
production run --rm --no-deps vade-core --config /etc/vade/core.toml --production --check-config &&
production up -d --no-build --pull never --wait --wait-timeout 90 vade-core &&
production exec -T vade-core .venv/bin/python -I deploy/check_service.py --ca-file /etc/vade/tls/ca.crt --json
```

The overlay builds the local image with the offline installer, uses the
reviewed archive digest as its tag, disables pulling a Core image, drops
capabilities and enables production validation. Docker must already have
the trusted base image for offline use. Preserve the project name and volume
on restart. If a check fails, keep traffic off and follow the restore
procedure in the deployment guide. Verify a real model turn before cutover.

## Optional seven-module overlay (0.8 coordinated pair)

The base file still starts Core only. The [overlay](docker-compose.modules.yml)
builds seven separate service images from seven sibling repositories; it does
not embed tool implementations in Core. Optional modules stay independent.

1. Follow the Core instructions above, including the local health probe. Include
   DNS SAN `vade-core` in the server certificate in addition to IP SAN
   `127.0.0.1`. Verify Core's Noise public key and TLS leaf certificate DER
   SHA-256 separately with the operator. Copy only the matching Linux binding
   (`vade_protocol.py`, `libvade_protocol.so`) to `$VADE_RUNTIME_DIR/protocol/`.
2. Copy [modules.env.example](modules.env.example) to a private location outside
   the repositories. Set the absolute runtime and sibling checkout directories,
   public pins and all reviewed SHA-256 values. Use the exact case of the seven
   checkout names in the overlay. Each repo's `dist/container/` must contain
   the one reviewed SDK wheel, that module's coordinated wheel and the offline
   dependencies described in its own README. Never supply credentials at build time.
3. Create seven separate, access-restricted files `$VADE_RUNTIME_DIR/modules/<name>.env`
   (empty files are fine for unconfigured modules). Supply only the specific
   module's options, such as credentials for a model provider. Do not set
   `CORE_FINGERPRINT` or replace the trust settings. Shell's default allowlist
   is empty; don't broaden it to test connectivity. Stage a reviewed bridge
   configuration in the bridge's own `/data/bridge.toml` before starting it.
4. Use a separate named volume per module. Enroll a distinct identity under
   `/data/module.key` (uid 10001, mode 0600) and authorize its exact public
   identity in Core using the pairing instructions in each repository.
   Prefer one-off `run --rm --no-deps` commands with that service's own
   interactive pairing options after Core is healthy. Never put a short code
   in source, shared shell history, image layers or the example file. A module
   with no matching authorization must not be treated as ready.

   For the running production project above, set `VADE_ENV_FILE` to the external
   copy of `modules.env.example`. Keep its archive digest and runtime directory
   identical to the running Core's. If the installation uses another project
   name, use that name in both commands. Confirm Core is healthy before pairing.
   After enrollment and policy review, run the entire block below. If any
   step fails, correct the problem and rerun the block from the start.

   ```sh
   production_modules() {
     docker compose -p vade-production --env-file "${VADE_ENV_FILE:?}" \
       -f deploy/docker-compose.yml -f deploy/docker-compose.production.yml \
       -f deploy/docker-compose.modules.yml "$@"
   }
   production_modules config --quiet &&
   production_modules exec -T vade-core .venv/bin/python -I deploy/check_service.py --ca-file /etc/vade/tls/ca.crt --json &&
   production_modules build vade-echo &&
   production_modules up -d --no-deps --no-build --pull never vade-echo &&
   production_modules ps
   ```

   For a trial stack keep the trial's original project name and base files.
   Do not run the production commands against the trial volume.

Inspect registration, actual calls, interruption, restart and recovery for
each service. A parsed Compose file and a successful offline image check do
not establish connectivity. Do not publish the resolved environment or use
`down -v` on a stack whose state you need to keep.
