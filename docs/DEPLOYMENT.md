# Deploying Vade core in production

**English** | [简体中文](DEPLOYMENT.zh-CN.md)

This guide covers a Linux Core host process. It is not an attestation of a deployment
or an architecture test. Check examples against your revision's `schema/config.schema.json`,
`python -m vade --help`, release notes and checksums. The
[container template](../deploy/README.md) has separate archive, TLS and volume
requirements. A plaintext loopback configuration cannot be reused for a container bridge.

| Item | Value |
|---|---|
| Release layout | `vade-core-<version>-linux-{x86_64,aarch64}.tar.gz` |
| Python | 3.11+ (CI and this guide use 3.12) |
| Rust | stable — **only** if you rebuild `libvade_protocol.so`; the release ships it |
| Init system | systemd (samples in `deploy/systemd/`) |
| Listener 1 | data plane `127.0.0.1:8443` — `/healthz`, `/readyz`, `/ui/session`, `/ws`, `/ui/blob*` |
| Listener 2 | admin plane `127.0.0.1:8444` — `/admin/*`, `/login` |
| State | one `data_dir` per process, guarded by `data/core.lock` |

Two rules shape every deployment decision:

1. **The two planes are separate listeners with separate trust models.** The
   data plane never serves `/admin` (it answers `404`, not `403` on purpose).
   The admin plane is loopback-only by default and its `Host` allow-list is
   built from `[core].admin_host` — see §11.3 before you point a reverse proxy
   at it.
2. **Browser sessions are `Secure` cookies.** `POST /ui/session` always sets
   `__Host-ac_ui=…; Secure`. Over plain HTTP a real browser will discard it, so
   production needs TLS somewhere — at the proxy or on the core — unless you
   only ever use `http://127.0.0.1`.

---

## 1. What you are deploying

| Process | Port (default) | Protocol | Serves |
|---|---|---|---|
| core data plane | 8443 | HTTP + WebSocket | `/healthz`, `/readyz`, `POST/DELETE /ui/session`, `/ws`, `/ui/blob*` |
| core admin plane | 8444 | HTTP (loopback) or HTTPS | `/admin/setup`, `/admin/bind`, `/admin/api/*`, `/login` |
| modules | outbound only | `ws://` / `wss://` to 8443 | connect to core, declare a manifest, serve RPC |
| clients | outbound only | `wss://…/ws` | pair once, then attach |

There is **one process** with **two listeners** and one event loop. `SIGTERM`
stops both (verified: the process logs `Application shutdown complete` and exits
0). Exactly one core may use a given `data_dir`; a second one refuses to start
with `another core is already running with data dir … (held: …/core.lock)`.

Configure persistent state and a model route. Run the production preflight in §10 as the service user.

---

## 2. System requirements

| Resource | Minimum | Notes |
|---|---|---|
| OS | Linux x86_64 or aarch64, glibc | The release `.so` is architecture-specific |
| Python | 3.11+ | `tomllib` is imported unconditionally, so 3.10 and older cannot load the config |
| RAM | 1 GiB | Argon2id hashes at 64 MiB per operation; SQLite page cache; WS buffers |
| Disk | ~250 MiB for the app + venv, plus data | default blob quota is 2 GiB **per device** |
| Ports | 8443/8444 loopback, or one public 443 at the proxy | never expose 8444 to the internet |
| Time | NTP-synced clock | pair codes expire and the default setup token rotates on restart until initialization |

Install the OS packages the wheel set needs on a slim image:

```bash
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip curl ca-certificates tar
```

`cryptography`, `argon2-cffi`, `uvicorn`, `starlette` and `httpx` all ship
manylinux wheels, so no compiler is needed for a normal install. You only need
Rust (`rustup`, stable 1.89 or newer) plus `cargo` if you rebuild the protocol binding:

```bash
cd protocol/core
cargo build --locked --release --features uniffi-runtime --lib
cp target/release/libvade_protocol.so python/
```

---

## 3. Install from a matching Linux release tarball

### 3.1 Download and verify

```bash
set -eu
: "${VADE_VERSION:?set the exact published version without the leading v}"
ARCH=x86_64                     # or aarch64
BASE="https://github.com/lshub2010/Vade/releases/download/v${VADE_VERSION}"

curl -fLO "${BASE}/vade-core-${VADE_VERSION}-linux-${ARCH}.tar.gz"
curl -fLO "${BASE}/SHA256SUMS"

# Verify this exact archive, not just another artifact in the same directory.
archive="vade-core-${VADE_VERSION}-linux-${ARCH}.tar.gz"
awk -v name="$archive" '$2 == name || $2 == "./" name' SHA256SUMS | sha256sum -c -
```

Do not skip the checksum: the tarball contains a native library that the core
loads in-process.

### 3.2 Unpack and install the Python environment

```bash
sudo install -d -m 0755 /opt/vade/releases
sudo tar -C /opt/vade/releases -xzf "vade-core-${VADE_VERSION}-linux-${ARCH}.tar.gz"

sudo useradd --system --home /var/lib/vade --shell /usr/sbin/nologin vade
sudo chown -R vade:vade "/opt/vade/releases/vade-core-${VADE_VERSION}-linux-${ARCH}"

# install.sh creates .venv/ and pip-installs requirements.txt as the invoking user
sudo -u vade "/opt/vade/releases/vade-core-${VADE_VERSION}-linux-${ARCH}/install.sh"

sudo ln -sfn "/opt/vade/releases/vade-core-${VADE_VERSION}-linux-${ARCH}" /opt/vade/current
```

`install.sh` installs dependencies from the configured pip index, then prints a help command. It does not start Core:

```text
Python environment installed; Core has not started.
  PYTHONPATH="core:protocol/core/python" .venv/bin/python -m vade --help
Review README.md or README.zh-CN.md before choosing a model and starting Core.
```

### 3.3 What is inside the tree

```text
/opt/vade/current/
├── .venv/                     # created by install.sh
├── core/vade/                 # the `vade` package
├── protocol/core/python/      # vade_protocol.py + libvade_protocol.so
├── schema/                    # config.schema.json, manifest, UI/API contracts
├── sdk/python/                # module-side SDK
├── admin-ui/dist/             # prebuilt admin assets, mounted at /login and /assets (§7.4)
├── deploy/                    # the samples shipped with this document
├── docs/                      # DEPLOYMENT(+zh-CN), PAIRING, QUICKSTART
├── requirements.txt
└── install.sh
```

Both `PYTHONPATH` entries are required:

| Path | Provides | Missing → |
|---|---|---|
| `core` | the `vade` package | `No module named vade` |
| `protocol/core/python` | `vade_protocol` + `.so` | `protocol core python binding is not importable` |

Use absolute paths in the unit file so a wrong `WorkingDirectory` cannot break
the import.

---

## 4. Service account, directories, permissions

| Path | Owner | Mode | Contents |
|---|---|---|---|
| `/opt/vade/current` | `vade:vade` | 0755 (symlink) | code, read-only at runtime |
| `/etc/vade` | `root:vade` | 0750 | `core.toml`, `vade.env`, `tls/` |
| `/etc/vade/core.toml` | `root:vade` | 0640 | config (contains no secrets — enforced) |
| `/etc/vade/vade.env` | `root:vade` | 0640 | `VADE_LLM_API_KEY=…` and friends |
| `/etc/vade/tls/server.key` | `root:vade` | 0640 | only if core terminates TLS |
| `/var/lib/vade` | `vade:vade` | 0700 | parent of `data_dir` |
| `/var/lib/vade/data` | `vade:vade` | 0700 | created by core on first start |

```bash
sudo install -d -m 0750 -o root -g vade /etc/vade
sudo install -d -m 0700 -o vade -g vade /var/lib/vade
sudo install -d -m 0750 -o root -g vade /etc/vade/tls
```

The core creates `data_dir` with mode `0700` and its own key files with `0600`
(`core.key`, `setup.token`, `admin/admin.json`, `identity/whitelist.json`,
`ui_sessions.json`). It does **not** chmod everything it writes: SQLite files
(`pairing.sqlite3`, `sessions.db`, `blob.sqlite3`, `audit/audit.db`) and
`blobs/` inherit the process umask. Setting `UMask=0077` in the unit (the
sample does) keeps them at `0600`/`0700`.

Run everything as the dedicated user. Never run the core as root: it binds no
privileged port, and the admin plane treats loopback as already trusted.

---

## 5. `core.toml`

### 5.1 Minimal production config

`/etc/vade/core.toml` (mode 0640):

```toml
[core]
listen     = "127.0.0.1:8443"
admin_host = "127.0.0.1:8444"
data_dir   = "/var/lib/vade/data"
log_level  = "info"

# TLS: leave BOTH keys unset when Caddy/Nginx terminates TLS in front of the
# core. Setting only one now prevents startup (see §6.3).
# [tls]
# cert = "/etc/vade/tls/server.crt"
# key  = "/etc/vade/tls/server.key"

[llm]
provider    = "openai_compatible"            # default; may be omitted
base_url    = "https://api.deepseek.com/v1"  # MUST include /v1; core appends /chat/completions
model       = "deepseek-chat"
api_key_env = "VADE_LLM_API_KEY"             # an env var NAME, never the key itself
```

### 5.2 What each key does

| Key | Default | Apply | Meaning |
|---|---|---|---|
| `core.listen` | `127.0.0.1:8443` | restart | data-plane bind. Pattern `^[^:]+:[0-9]{1,5}$` — **no IPv6 literal** |
| `core.admin_host` | `127.0.0.1:8444` | restart | admin-plane bind **and** the `Host`/`Origin` it accepts (§11.3) |
| `core.data_dir` | `./data` | restart | state directory, resolved against the **process CWD**, not this file |
| `core.log_level` | `info` | hot | `debug`/`info`/`warning`/`error`; JSON lines on stdout |
| `tls.cert` / `tls.key` | unset | restart | PEM paths. Both or neither; both must exist or startup fails |
| `tls.spki_pin` | unset | restart | accepted by the schema, **not consumed** by this build |
| `tls.san` | `[]` | restart | accepted, **not consumed** (no certificate is generated — §6.4) |
| `server.ui_origins` | `[]` | restart | exact origin list for UI session CORS and browser blob requests; unlisted blob `Origin` gets 403; `*` is refused at load |
| `server.listen_hosts` | `["127.0.0.1","localhost"]` | restart | only used to validate `ui_origins` hosts; an origin whose host is absent aborts startup |
| `audit.retention_days` | `30` | restart | day tables older than this are dropped; `< 1` is refused |
| `audit.path` | `data/audit.sqlite3` | restart | the literal default means “use `<data_dir>/audit/audit.db`” |
| `attach.max_bytes` | `104857600` (100 MiB) | restart | per-upload ceiling — size your proxy body limit against it |
| `attach.quota_bytes` | `2147483648` (2 GiB) | hot | per-device blob quota |
| `llm.provider` | `openai_compatible` | restart | `openai_compatible`, `module`, or `mock` |
| `llm.base_url` | `""` | restart | endpoint root **including** `/v1` |
| `llm.model` | `""` | hot | default model name |
| `llm.api_key_env` | `""` | restart | Key variable name. Empty disables credentials for discovery and chat |
| `llm.default_model` | `""` | hot | global `<provider>/<model>` id when a session has no choice |
| `llm.model_module` | `""` | restart | with `provider="module"`, restrict to one module id |
| `llm.fallback_to_builtin` | `true` | restart | fall back to the builtin adapter when the module is offline |
| `llm.capabilities` | `{}` | restart | `display_name`, `supports_tools`, `context_window`, … |

The root has `additionalProperties: false`. **A typo aborts startup** with
`UNKNOWN_CONFIG_KEY: <dotted.key>` — it never silently falls back to a default.
The exhaustive list with ranges is `schema/config.schema.json`.

### 5.3 Secrets

`core.toml` must not contain credentials. Two checks run at load time:

* a value under a key named `api_key`, `secret`, `password`, `token`, … is
  refused;
* any string starting with `sk-`, `sk_`, `ghp_`, `xoxb-` or `AKIA` is refused.

Put the value in the environment and reference the **name**:

```bash
# /etc/vade/vade.env  (root:vade 0640)
VADE_LLM_API_KEY=[REDACTED]
```

### 5.4 Environment overrides

Every key can be overridden with `VADE_<SECTION>__<KEY>` (double underscore,
upper-case). Values are coerced to the schema type; arrays are JSON.

```bash
VADE_CORE__LOG_LEVEL=debug
VADE_TLS__CERT=/etc/vade/tls/server.crt
VADE_SERVER__UI_ORIGINS='["https://vade.example.com"]'
```

Precedence: **CLI > env > `<data_dir>/config.overrides.json` > `core.toml` >
defaults**. The admin page writes only `config.overrides.json`; nothing ever
rewrites your `core.toml`.

**Changing the default model:** In an authorized device admin session, open
Settings → Default model and runtime policies, choose an available model on
this Core and confirm. Sessions following the default pick it up on the next
turn. Choose automatic priority to set `llm.default_model` to the empty string.
Browser sessions and environment/CLI overrides are read-only for this setting.
On a conflict, refresh and check the current value before choosing again.

### 5.5 Confirm paths before startup

* An explicit `--config` file must exist and be readable and valid. If preflight
  or startup fails, check the absolute path with `systemctl show -p ExecStart vade-core`
  and verify file permissions as the service account.
* Both `--production` and `--check-config` require a configuration file. Production
  requires an absolute `core.data_dir` so a change of working directory cannot select
  a different state directory.
* If a port differs from the file, check `--bind`, `--admin-bind` and environment overrides.

---

## 6. TLS

### 6.1 Three supported models

| Model | Config | Use when |
|---|---|---|
| Proxy terminates TLS | core on `127.0.0.1`, no `[tls]` | recommended: Caddy/Nginx owns certificates, renewal and HSTS |
| Core terminates TLS | `[tls].cert` + `[tls].key` on both planes | no proxy, or admin bound to a LAN address |
| Loopback only | no `[tls]`, no proxy | development only; use trusted HTTPS when testing browser cookies |

The same certificate is used for both listeners; there is no per-plane TLS
setting.

### 6.2 Proxy-terminated (recommended)

```toml
[core]
listen     = "127.0.0.1:8443"
admin_host = "127.0.0.1:8444"
```

Leave `[tls]` out entirely. Caddy/Nginx listens on 443, forwards to 8443 and
preserves the `Host` header (both samples do). See §11.

### 6.3 Core-terminated

```toml
[tls]
cert = "/etc/vade/tls/server.crt"
key  = "/etc/vade/tls/server.key"
```

* **Upgrade check:** a non-loopback bind on either listener now requires both
  paths. This includes wildcards, LAN addresses and DNS names, even with a
  proxy or development mode. For a local TLS-terminating proxy, bind both
  planes to `127.0.0.1` and omit both TLS fields. On the data plane,
  `localhost` is pinned to `127.0.0.1`, not resolved through DNS.
* Partial or blank paths are refused even on loopback. Before creating the
  data directory or listening, Core checks that the PEM certificate chain
  loads, the leaf is currently valid for server use and the unencrypted key
  matches. Client trust, hostname verification and pinning are still required.
  Correct failures before restarting; there is no plaintext override.
* With TLS on, the data plane is `https`/`wss` and the setup banner prints
  `https://…` for the admin plane.
* Binding the admin plane to a non-loopback host **requires** cert+key:
  `refusing to start the admin plane on non-loopback host … without TLS`.

Fingerprints:

```bash
# SPKI pin, SHA-256(SubjectPublicKeyInfo)[:16] — what clients store as `tls=`
python -m vade --print-tls-fingerprint          # uses [tls].cert from the config
python -m vade admin print-tls-fingerprint --cert /etc/vade/tls/server.crt
```

For direct TLS with a self-signed leaf, the unlocked native admin invitation
includes `tls=` derived from that leaf, not the Noise key or an issuer. Compare
it independently using the command above, and verify the separate Core identity
fingerprint `fp` and the exact admin host and port. Use an address reachable by
the device and listed in the certificate SAN. Do not rewrite a wildcard or a
server-only loopback address in the invitation. A CA-issued leaf uses normal
system trust; this invitation does not change browser or data-plane trust.

**Process protection.** Before loading private keys the Linux service sets
and verifies `PR_SET_DUMPABLE=0` for its own process. A sandbox denying this
operation prevents startup. This can limit ordinary debugger attachment.
macOS uses and verifies a zero soft `RLIMIT_CORE` and warns that this fallback
does not cover OS crash reports. Other platforms report `UNSUPPORTED`.
Neither path changes host-wide settings. These guards do not establish
zeroization, swap exclusion or application-level redaction.

### 6.4 Self-signed certificates are **not** generated

`schema/config.schema.json` notes “null = auto-generated self-signed”, and
`vade.identity.tls.ensure_certificates()` implements such a generator — but
**`python -m vade` never calls it**. With `[tls]` empty, plain HTTP is
allowed only when both planes bind to loopback. Treat certificate provisioning as your
job:

```bash
# internal CA or public CA either way; core only reads PEM files
sudo openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
  -keyout /etc/vade/tls/server.key -out /etc/vade/tls/server.crt \
  -days 825 -nodes -subj "/CN=vade.internal" \
  -addext "subjectAltName=DNS:vade.internal,IP:192.0.2.10"
sudo chown root:vade /etc/vade/tls/server.{crt,key}
sudo chmod 0640 /etc/vade/tls/server.key
```

`ensure_certificates()` is exercised by tests only; there is no CLI flag for
it. This is a documented gap, not a supported path.

---

## 7. First-run initialisation

Before initialisation the admin plane has no password. State lives in
`<data_dir>`:

| File | Before setup | After setup |
|---|---|---|
| `setup.token` | present, `acs_` + 43 chars, 0600 | deleted |
| `admin/admin.json` | absent | present, 0600 — **its existence is the only “initialised” flag** |
| `admin/core_identity.key` | maybe absent | present (admin-plane identity) |

On every start of an **uninitialised** core a new token is minted; the banner
prints only a mask:

```text
setup_token=acs_9f3c… setup_path=/var/lib/vade/data/setup.token
vade: first-run admin setup — open http://127.0.0.1:8444/#/setup in the bundled UI. JSON API: http://127.0.0.1:8444/admin/setup. A loopback request is already authorised; a remote browser needs the full token from the file above (`python -m vade admin print-setup-token`). The token rotates on every restart until setup completes.
```

Rules that matter operationally:

* the token is **regenerated on every restart** until setup completes;
* `VADE_SETUP_TOKEN` pins it instead (persisted to the file verbatim) — note it
  is visible in `/proc/<pid>/environ` and `docker inspect`, so the file is the
  better path;
* when the core is already initialised, any leftover `setup.token` is deleted
  at startup;
* a successful setup writes `admin.json` **first**, then unlinks the token.

### 7.1 Headless (recommended for servers)

Stop the core first — the CLI refuses to touch a `data_dir` whose `core.lock`
is held:

```bash
sudo systemctl stop vade-core

# 12+ chars, not in the weak list, more than 3 distinct characters
sudo -v
read -r -s -p 'New admin password: ' VADE_INIT_PASSWORD
printf '\n'
printf '%s\n' "$VADE_INIT_PASSWORD" \
  | sudo -u vade env PYTHONPATH=/opt/vade/current/core:/opt/vade/current/protocol/core/python \
      /opt/vade/current/.venv/bin/python -m vade admin init \
      --password-stdin --data-dir /var/lib/vade/data
unset VADE_INIT_PASSWORD

sudo systemctl start vade-core
```

Verified output: `initialised`, `admin/admin.json` at 0600, `setup.token`
removed. Add `--pubkey-file device.pub` to enrol the first device key at the
same time.

### 7.2 JSON API, loopback

With the core running and uninitialised, a loopback request needs no token:

```bash
curl -s http://127.0.0.1:8444/admin/setup
# {"setup_required":true,"requires_token":false,
#  "bind_url":"vade://bind?h=127.0.0.1:8444&fp=<fp8>&t=<ticket>&v=1",
#  "fp8":"<fp8>","expires_at":1795441520}

python3 -c 'import getpass, json; print(json.dumps({"password": getpass.getpass()}))' | \
  curl -fsS -X POST http://127.0.0.1:8444/admin/setup \
  -H 'content-type: application/json' \
  --data-binary @-
# 200, empty body; admin.json written, setup.token deleted
```

Password policy (`vade.admin.auth.validate_password`): at least 12 characters,
at most 256, not in the common-password list, more than 3 distinct characters.
Hashes are Argon2id `m=64 MiB, t=3, p=1`.

### 7.3 Remote setup with the token

A non-loopback `GET /admin/setup` returns only
`{"setup_required":true,"requires_token":true}` — no `bind_url`, no `fp8`, no
`acs_` string. To proceed:

```bash
# 1) read the token on the server (full value only lives in the file)
sudo -u vade env PYTHONPATH=… /opt/vade/current/.venv/bin/python -m vade \
  admin print-setup-token --data-dir /var/lib/vade/data

# 2) exchange it for a short-lived unlock cookie (sets __Host-ac_setup)
curl -s -X POST http://<admin-host>:8444/admin/setup/unlock \
  -H 'content-type: application/json' \
  -d '{"setup_token":"acs_…"}'

# 3) then POST /admin/setup as in §7.2, carrying that cookie
```

Failed unlocks share the pair-code ledger: 5 wrong attempts per IP per 5
minutes → `ADMIN_LOCKED`. But remember §11.3: binding the admin plane to a
non-loopback address requires TLS, and proxying it under a public name is not
supported in this build.

### 7.4 The admin UI in the release tree

The release tarball contains a prebuilt `admin-ui/dist` (no Node.js on the
target). `python -m vade` resolves it as
`Path(__file__).parents[2] / "admin-ui" / "dist"` — i.e.
`/opt/vade/current/admin-ui/dist` — and passes it to
`create_admin_app(..., static_dist=…)`, so `GET /login` and `GET /` serve the
built `index.html`.

| Request | This build |
|---|---|
| `GET /login`, `GET /` | `200 text/html` (the SPA shell) |
| `GET /admin` | `404 {"code":"NOT_FOUND"}` — there is no `/admin` route; the entry point is `/login` |
| `GET /admin/setup` (uninitialised) | JSON state (`setup_required`, `bind_url`, `fp8`), not HTML |
| `GET /admin/setup` (initialised) | `302` → `/login` |
| `GET /assets/index-*.js` | `200` (the mounted SPA bundle) |

`create_admin_app` mounts the bundle through `vade.admin.static.mount_static`
when `admin-ui/dist/index.html` exists, so the release tree serves a working
SPA at `/login`. For first setup, open the admin root with the `#/setup` fragment,
for example `https://127.0.0.1:8444/#/setup`. The wizard reads JSON from
`GET /admin/setup`; that API is not a web page. The local CLI (§7.5) remains
the recovery path if the UI cannot be reached.

If `admin-ui/dist` is missing from the selected checkout or package,
`static_dist` is `None` and `/login` falls back to the JSON discovery response
`{"login":"POST /admin/api/login","setup_required":…}`. That fallback is also
what a trimmed install without the directory will show.

### 7.5 Recovery commands

| Goal | Command (always pass `--data-dir`) |
|---|---|
| print the identity fp8 | `python -m vade admin print-fingerprint --data-dir …` |
| print the setup token (pre-init only) | `python -m vade admin print-setup-token --data-dir …` |
| rotate the setup token (core stopped) | `python -m vade admin rotate-setup-token --data-dir …` |
| change the password (TTY, core stopped) | `python -m vade admin reset-password --data-dir …` |
| back to setup mode (wipes `data/admin`) | `python -m vade admin reset --data-dir …` (types `RESET`) |
| add a device key (rescue) | `python -m vade admin trust-key --pubkey-file … --label …` |
| revoke a device | `python -m vade admin revoke-device --id …` |

`admin --data-dir` defaults to `./data`, **not** to `[core].data_dir` (the CLI
calls `load_config()` without your `--config`). Always pass it explicitly.

---

## 8. Pairing a client

### 8.1 Obtain a single-use browser code

Production mode and the supplied systemd service disable startup codes.
From an authorized admin device, send `{"purpose":"browser","ttl":180}`
to `POST /admin/api/invites`. Share the code privately. If it expires or has
already been used, issue a new one while Core stays online. Read-only browser
sessions cannot issue codes.

For interactive local trials only, Core started without `--production` or
`--no-pair-banner` prints `pair_code=… purpose=browser expires_in=600s` to stdout
once both listeners are ready. Restrict terminal and log access. Keep codes out
of support tickets.

### 8.2 Redeem it

Use the connection form. On a successful `POST /ui/session`, Core sets
`__Host-ac_ui` and `__Host-ac_csrf`. Keep codes out of URLs, shell history,
shared logs and traces. Test browser cookies over trusted same-origin HTTPS;
the WebSocket endpoint is `/ws`. The server retains session digests for 30 days.
Request a new code if one was consumed or expired. Avoid repeated guesses.

### 8.3 Client configuration

- **Desktop:** use the connection form. Remote endpoints require trusted HTTPS;
  enter `http://127.0.0.1:8443` explicitly only for a loopback test on the same machine.
- **Android:** enter the endpoint and code in the app. The launcher does not
  switch servers based on external Intent extras.
- **Web:** serve the separate Web build, `/ui/*` and `/ws` on one trusted origin
  (scheme, host and port), preserving Host, Origin and WebSocket upgrades.
  Pairing can succeed with `server.ui_origins = []`, but a browser upload with
  an unlisted `Origin` gets 403 `ORIGIN_MISMATCH`, even behind the same proxy.
  To enable attachments, set `server.ui_origins` to the exact trusted HTTPS
  origin (e.g. `["https://vade.example.com:9443"]`; omit the default port 443,
  paths and trailing slash). Include its hostname (`vade.example.com`, no port)
  in `server.listen_hosts` and restart Core. This does not replace same-origin
  routing or configure the separate admin UI.

Pre-authorized devices, module identities and admin binding use separate
credentials. See [pairing](PAIRING.md).

### 8.4 Revoke

```bash
curl -s -i -X DELETE https://vade.example.com/ui/session \
  -H 'Cookie: __Host-ac_ui=<token>; __Host-ac_csrf=<csrf>'
```

`204` means the row is gone and its `/ws` socket is closed. To log **every**
browser out, stop the core and delete `<data_dir>/ui_sessions.json`; that file
is the whole browser-session table.

---

## 9. Modules

A module is a separate process that connects **out** to the data plane,
performs a Noise IK handshake with its own X25519 key, and calls
`module/register` with a manifest. core has no module names in it.

### 9.1 Install

Use an independent checkout, service and virtual environment for every module.
The echo example assumes exactly one verified SDK wheel and one matching module
wheel in the current directory, plus a trusted dependency index. Connected mode
needs the SDK's `core` extras and the matching Linux C-01 binding. Never share the
Core venv, a working directory or a private identity across modules.

```bash
sudo install -d -m 0755 /srv/vade-modules/echo
sudo python3 -m venv /srv/vade-modules/echo/venv
sudo /srv/vade-modules/echo/venv/bin/python -m pip install \
  ./vade_sdk-*.whl ./echo_module-*.whl 'vade-sdk[core]'
sudo /srv/vade-modules/echo/venv/bin/python -m pip check
sudo -u vade /srv/vade-modules/echo/venv/bin/python -m echo_module --check
```

### 9.2 Create the module key and read its public half

The SDK reads `MODULE_KEY_PATH` (default `data/module.key`): 32 random bytes as
64 hex characters, mode 0600, and it **never overwrites** an existing file. A
new key is a new fingerprint and core will reject it, so back this file up.

```bash
sudo install -d -m 0700 -o vade -g vade /srv/vade-modules/echo/data
sudo -u vade /srv/vade-modules/echo/venv/bin/python - <<'EOF'
from vade_sdk.transport import fingerprint_of, load_or_create_key
_, public_key = load_or_create_key("/srv/vade-modules/echo/data/module.key")
print("public_key:", public_key.hex())
print("fp8:", fingerprint_of(public_key))
EOF
```

### 9.3 Enroll the module identity

**Existing deployments.** The original `v0.2.0-beta.1` SDK cannot complete
`--pair-code`. Use the manual allowlist procedure below on that SDK or when
the Core does not support first enrollment. Keep an existing trusted identity;
a fresh code is not permission to replace it.

**Optional first enrollment (RFC-0023 candidate).** This requires matching
Core and SDK implementations. It is for a new **business module**, never a
client device, browser or administrator.

1. Have a write-authorized operator create a one-use module invitation via
   `POST /admin/api/invites`, e.g. `{"purpose":"module","module_id":"com.example.echo","ttl":180}`.
   Use the exact manifest ID. There is at most one current invitation per
   module ID; validity is at most 180 seconds. Request a new invitation
   after a Core restart or expiration. Do not put a code in logs or URLs.
2. Use a **direct, trusted WSS** data endpoint such as `wss://core.example.com:8443/ws`.
   The SDK checks the CA and hostname. For private trust set `CORE_TLS_CA_FILE`
   to the approved CA PEM. Keep optional certificate and Noise pins separate
   (§9.4). A proxy that forwards plain WS to Core is not this enrollment path.
3. Provision `MODULE_KEY_PATH` and a private, persistent `VADE_DATA_DIR` for
   this instance. Provide `VADE_PAIR_CODE` for **one launch only** through a
   protected process environment. The SDK also accepts `--pair-code`; avoid
   exposing a real code in process arguments or shell history. Use the normal
   `--core` URL, not the bootstrap path. The SDK performs an isolated
   `/ws/module-pair/v1` exchange and then opens a fresh IK connection to register.
4. Remove the code from the launcher. Preserve the module key and
   `VADE_DATA_DIR/core_pin.json` for reconnects. Never replace an existing pin
   or `CORE_PUBLIC_KEY` on mismatch. Verify registration separately. If the first
   exchange is interrupted, check the actual allowlist and pin before asking
   for another code. Module identity grants no UI, approval or admin authority.

**Manual allowlist path.** `vade admin trust-key` concerns administrator devices,
not module keys. Preserve the other entries and verify the public key before
modifying the allowlist.

The core public key the module must pin:

```bash
sudo -u vade test -f /var/lib/vade/data/core.key && \
sudo -u vade env PYTHONPATH=/opt/vade/current/core:/opt/vade/current/protocol/core/python \
  /opt/vade/current/.venv/bin/python -c \
  "from vade.identity import load_or_create; print(load_or_create('/var/lib/vade/data').public_key_hex)"
```

Add the entry to `<data_dir>/identity/whitelist.json` **while the core is
stopped** (it is read once at startup and rewritten atomically):

```json
{
  "version": 1,
  "entries": [
    {
      "module_id": "com.example.echo",
      "instance_id": "main",
      "fingerprint": "09c6d95ef0df9891",
      "public_key": "b53744df66b49d57…",
      "added_at": 1795441520
    }
  ]
}
```

`fingerprint` must equal `hashlib.sha256(bytes.fromhex(public_key)).hexdigest()[:16]`, or the loader
drops the entry (fail closed) and `candidate_keys()` will never authenticate
it. `instance_id` defaults to `main` on the module side
(`--instance-id` / `VADE_INSTANCE_ID`). Restart the core after editing.

### 9.4 Run

```bash
sudo -u vade env \
  PYTHONPATH=/opt/vade/current/protocol/core/python \
  MODULE_KEY_PATH=/srv/vade-modules/echo/data/module.key \
  VADE_DATA_DIR=/srv/vade-modules/echo/data \
  CORE_PUBLIC_KEY="${CORE_PUBLIC_KEY:?set verified Core Noise public key}" \
  /srv/vade-modules/echo/venv/bin/python -m echo_module \
  --core ws://127.0.0.1:8443
```

* `--core` also reads `VADE_CORE_URL`; `ws://` only if the core is plaintext on
  loopback, otherwise `wss://vade.example.com`.
* With the matching SDK, `wss://` verifies the certificate chain and hostname.
  Use `CORE_TLS_CA_FILE` for a trusted private CA PEM if necessary. Optional
  `CORE_TLS_FINGERPRINT` and `CORE_NOISE_FINGERPRINT` pin the certificate DER and
  Noise static public key respectively. Prefer full SHA-256 hex digests. Neither
  is the SPKI prefix printed by `--print-tls-fingerprint` or a replacement for
  `CORE_PUBLIC_KEY`. Verify your installed SDK before using older variables.
  Do not disable certificate checks.

* The module logs `module identity loaded` with its fingerprint, then
  `registered`. Reconnects are automatic (0.5 s → 30 s, jittered, forever).

### 9.5 Inspect and revoke

The registry shows one row per whitelisted key (`GET /admin/api/nodes`,
authenticated). Revoking removes the whitelist record and closes live
connections; the module then loops on handshake failure until you re-pair.

---

### 9.6 Reviewed local modules

Optional, off by default. Use a non-root Core account with a private persistent data
directory and direct loopback WSS. **A module runs with the Core OS account's
privileges and can access same-user files.** Only use code you trust as much as
Core. Use separate operating-system accounts or containers for anything else.

Provision the [RFC-0031 catalogue](rfc/RFC-0031-local-module-install.md) and all
its reviewed wheels, SDK, protocol binding and native library in a read-only
directory. Set `VADE_LOCAL_MODULE_CATALOG` to the absolute catalogue filename and
`VADE_LOCAL_MODULE_CATALOG_SHA256` to its independently approved byte digest in
the Core service configuration. Keep these files on the host. Never derive the
trust anchor automatically from the downloaded catalogue at service startup.

Format 1 does not pass provider settings. The opt-in format 2 candidate also
requires an independent review of each public profile and its allowed values.
Pin `VADE_LOCAL_MODULE_PUBLIC_PROFILES_SHA256` separately as described in
[RFC-0031](rfc/RFC-0031-local-module-install.md). Never include secrets.
For the matching Model candidate, first verify exclusive control of the local
service and authorization to process conversation data. Loopback HTTP does
not prove who operates that service. Otherwise leave the profile off.

Restart Core. In the native device administration view select the package, verify
the host, version, provenance and digest and confirm with your password. Wait for
`ready`, not merely `installing`. A disabled or revoked identity cannot restart.
An enabled, previously ready installation reconnects with its existing key on
Core restart. `ready` verifies a connection, not a working provider. Check a
benign operation with no fallback before use.
A disconnected installation may be retried with a new review when offered.
A profile interrupted after first enrollment but before `ready` stays blocked;
investigate offline instead of overwriting its receipt or re-enrolling.

Existing manual modules stay externally managed. To roll back, disable the node,
revoke its identity if removing trust, stop Core, back up the data directory,
unset both catalogue variables and any public profile pin, then restart.
Removing the catalogue is **not** revocation.


## 10. systemd

### Service preflight and traffic checks

Use a build containing these options. Verify the archive and prepare the account, configuration and persistent directory in sections 3–5. Stop writers and take a consistent backup of configuration, Core and module data. Install in a fresh directory and retain the previous release.

Core adds a nullable `messages.tool_calls` column when it opens an older session database. New messages retain call IDs, function names and original arguments so results stay paired across turns and restarts. Arguments can contain sensitive data. Restrict access to the database and backups. When older records lack matching calls, Core omits unpaired tool records from model requests, preserves the UI history and never replays those tools.

For Linux x86-64 with glibc 2.34+ and CPython 3.12, prepare the wheels on a connected machine with the same platform. Transfer the directory to the host. The offline installer requires a fresh virtual environment and verifies all wheel hashes.

```bash
python3.12 -m pip download --require-hashes --only-binary=:all: \
  -r deploy/local-cp312-x64.txt -d /tmp/vade-wheels
# On the host, in the new archive directory, with python3 pointing to CPython 3.12
./install.sh --offline /srv/vade-wheels
```

Run the following under the service account with its environment. The sample unit runs this automatically in `ExecStartPre` after reading the environment file.

```bash
export PYTHONPATH="$PWD/core:$PWD/protocol/core/python"
.venv/bin/python -m vade --config /etc/vade/core.toml --production --check-config
```

Exit 0 confirms effective settings, listener addresses, process protection and any configured TLS pair. This check does not bind sockets, initialize storage, rotate credentials or contact the model. Check port availability, remote admin enrollment and an actual model turn at runtime. An explicit missing or unreadable configuration stops startup.

- An admin listener on `localhost` may bind both `127.0.0.1` and `::1`. Use a different admin port if the data plane listens on either address or the corresponding wildcard. Preflight exits with code 2 on overlap.
- `--production` enables strict assembly, requires an absolute data directory, rejects `dev.allow_all` and mock providers, suppresses startup pairing and rejects setup token printing.
- Builtin routing or fallback requires an HTTPS URL without user information, query or fragment, a model and any named key variable. An empty key name selects an unauthenticated endpoint. With `provider = "module"` and `fallback_to_builtin = false`, modules may register later.
- An authorized admin device can request a browser code with `POST /admin/api/invites` and `{"purpose":"browser","ttl":180}`. Deliver the response privately. A read-only browser cannot do this.

After starting the unit in section 10, check both endpoints. For Core-terminated TLS use HTTPS with the right SAN and trusted CA.

```bash
curl --fail --silent --show-error http://127.0.0.1:8443/healthz
curl --fail --silent --show-error http://127.0.0.1:8443/readyz
```

Readiness returns 200 when all configured listeners accept traffic and 503 during startup or drain while reachable. It does not test a model. Pair a matching client, complete a conversation and verify a denied high-risk call has no effect before enabling traffic. On failure stop the new service, restore the previous release and matching backup, and repeat the checks.


Copy [`deploy/systemd/vade-core.service`](../deploy/systemd/vade-core.service)
to `/etc/systemd/system/vade-core.service`, then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now vade-core
sudo systemctl status vade-core
sudo journalctl -u vade-core -f
```

The unit assumes:

* `User=vade`, `Group=vade`, `WorkingDirectory=/opt/vade/current`;
* `EnvironmentFile=-/etc/vade/vade.env` (optional file, hence the `-`);
* `PYTHONPATH` as absolute paths to `core` and `protocol/core/python`;
* `ExecStart=… -m vade --config /etc/vade/core.toml --production --strict --no-pair-banner`;
* `UMask=0077`, `StateDirectory=vade` (mode 0700), `ProtectSystem=strict`,
  `ProtectHome=true`, `PrivateTmp=true`, `NoNewPrivileges=true`;
* `Restart=on-failure`, `RestartSec=3`, `TimeoutStopSec=30`.

`--strict` makes a missing `session`/`policy`/`audit` component abort startup
instead of logging “dev mode only”. The release contains all of them, so this
is a safety net, not a risk. `SIGTERM` is handled: both listeners stop and the
process exits 0.

`StateDirectory=vade` creates `/var/lib/vade` (0700) and keeps it writable
under `ProtectSystem=strict`; `data_dir` inside it is still created by the
core.

---

## 11. Reverse proxy

Publish **only** the data plane. Keep the admin listener on loopback (§11.3).

### 11.1 Caddy

```caddyfile
vade.example.com {
	encode zstd gzip
	reverse_proxy 127.0.0.1:8443 {
		# Caddy preserves the original Host by default, which is what the
		# core's same-origin WebSocket check compares against.
		flush_interval -1
	}
	# Uploads: attach.max_bytes defaults to 100 MiB. Caddy has no default
	# body limit; uncomment to cap it.
	# request_body {
	# 	max_size 110MB
	# }
}
```

Full sample: [`deploy/Caddyfile`](../deploy/Caddyfile). Caddy handles the
WebSocket upgrade automatically and renews certificates itself.

### 11.2 Nginx

```nginx
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    listen 443 ssl;
    http2 on;
    server_name vade.example.com;

    ssl_certificate     /etc/letsencrypt/live/vade.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/vade.example.com/privkey.pem;

    client_max_body_size 110m;      # >= attach.max_bytes (100 MiB)

    location / {
        proxy_pass http://127.0.0.1:8443;
        proxy_http_version 1.1;
        proxy_set_header Host $host;              # keep the public Host
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_read_timeout 3600s;                 # long-lived /ws
        proxy_send_timeout 3600s;
        proxy_buffering off;                      # no batching for events
    }
}
```

Full sample: [`deploy/nginx.conf`](../deploy/nginx.conf) (drop-in for
`/etc/nginx/conf.d/`; it contains the `map`, which must live in `http{}`).

### 11.3 Why the admin plane is not proxied

`AdminConfig.allowed_hosts` is built from `[core].admin_host` plus
`127.0.0.1:8444` and `localhost:8444`; there is **no `[admin]` section** in the
schema and `admin.allowed_hosts` is not settable. Every `/admin` request whose
`Host` is not in that set gets `403 ORIGIN_MISMATCH`, and every request with an
`Origin` other than `http(s)://<admin_host>` is rejected the same way. Keep the default loopback binding and access it from the same machine (§7).

For direct access from a trusted private network, use a dedicated management
address, a valid TLS certificate and key for that address, firewall restrictions,
and the required initialisation credential or registered device. The URL, Host
and Origin must match. Do not publish the management port to the Internet.

This revision accepts repeated or comma-separated `--admin-allow-cidr` networks
as an extra admin-only restriction on the **direct peer**. Forwarded headers
are not evidence of client identity. Configure end-user policy at a proxy if
one exists. Older binaries may parse this option without enforcement: verify
the installed version. It is not a replacement for TLS, login or a firewall.

### 11.4 Proxy side effects you must know

* **The pair-code rate limit becomes global.** `uvicorn` runs with
  `proxy_headers=False` and `CoreApp` is constructed without
  `trust_forwarded_for`, so every proxied client is `127.0.0.1`. Five wrong
  codes lock pairing for everybody for 5 minutes. There is no config switch in
  this build.
* `client_max_body_size` must be at least `attach.max_bytes` or large uploads
  fail at the proxy with an HTML error instead of the core's JSON `413`.
* `X-Forwarded-For` is not trusted; do not build audit expectations on it.

---

## 12. Health checks

These are HTTP loopback examples. For Core TLS, use HTTPS with a trusted certificate. See the [separate container probe](../deploy/README.md).

| Check | Command | Expected |
|---|---|---|
| data plane | `curl -fsS http://127.0.0.1:8443/healthz` | `{"ok": true, "version": "<build-version>", "policy_mode": "default"}` |
| admin plane | `curl -fsS http://127.0.0.1:8444/admin/api/health` | `{"ok":true,"version":"1.0.0","e2e_enabled":false,"audit":{…}}` |
| port bound | `ss -ltnp \| grep -E '8443\|8444'` | two listeners on the configured addresses |
| process | `systemctl is-active vade-core` | `active` |

`/healthz` is unauthenticated and deliberately returns no config, fingerprints
or module list. `version` is `vade.__version__` (for example `<build-version>`),
so compare it with the build under test.

`policy_mode` is `allow_all` only when `[dev].allow_all = true`; production
must leave it `false` (the default).

Treat a non-200 or missing `"ok": true` as down. Check `/healthz` for liveness
and `/readyz` before sending traffic. Draining can return 503 before the listener
closes. There is no metrics endpoint.

### 12.1 Check both local listeners

Run one command in the extracted tree, inside the Core container when using Docker.
The TLS certificate must cover `127.0.0.1`. Use the second command only for an
explicitly configured plaintext loopback deployment.

```bash
.venv/bin/python -I deploy/check_service.py --ca-file /etc/vade/tls/ca.crt --json
.venv/bin/python -I deploy/check_service.py --http-loopback
```

Override 8443 and 8444 with `--data-port` and `--admin-port`. The probe contacts
only 127.0.0.1, uses no credentials or proxies, follows no redirects and calls no model.
Exit 0 requires both health endpoints, readiness, matching versions, a 404 for admin
health on the data listener, default approval policy and an installed audit writer
reporting no degradation. Exit 1 means a failed check. Exit 2 means invalid arguments
or a bad trust file. Independently verify the trusted fingerprint to confirm identity.
The JSON contains only named checks, booleans and null. Review logs if
`audit_incidents_since_start` is true. Null indicates incomplete counters.
Historical incidents alone do not fail the probe.

### 12.2 Production containers

Follow the [production Compose steps](../deploy/README.md#production-compose-on-linux-x86-64)
for the Linux x86-64 locked installer, production preflight and the post-start
dual-listener check. Keep the same project and volume when upgrading.
When a built-in provider or fallback needs a key, provision only the variable
named by `llm.api_key_env` in the optional raw file `$VADE_RUNTIME_DIR/core-model.env`
(0600, unquoted). A host export alone is insufficient. Omit the file for pure
module routing. An empty `llm.model_module` allows automatic selection.
To [add modules](../deploy/README.md#optional-seven-module-overlay-08-coordinated-pair),
keep the same project, archive and production overlay, add the module overlay
and start only the selected service with `--no-deps`.

### 12.3 Routine administration

- The node view groups instances by state and searches tool names. It reconciles
  every 30 seconds even when event streaming is unavailable. Updates pause in
  hidden tabs and while an instance control or confirmation is open. Browser
  exports include only the snapshot time, counts and online tool registrations.
- Device sessions can issue one-time, three-minute chat codes in Settings.
  Leaving the page hides the code. Reopen the inventory to revoke an unused
  browser or module invitation by ID. Only new admin-issued invitations appear.
  Revoke any outstanding legacy codes before upgrade. Browser invitations survive
  restart, while module invitations need reissue. Revocation does not log out
  existing sessions.
- Filter read-only configuration by name or source. The local admin view shows
  audit write counters. Remote liveness alone cannot establish audit health.

---

## 13. Backup and restore

Take a **single stopped recovery point**. Drain user writes, stop the Core
(`sudo systemctl stop vade-core` for the sample unit), stop every independent
module and verify all writers have exited. Keep them stopped through the
snapshot and any cutover. Don't restart between the backup and the upgrade.

With the site's encrypted backup tooling, save the exact old binaries and
dependency sets, service definitions, configuration, TLS/key material and the
**whole** state of Core **and each module**. Include `/etc/vade`,
`/var/lib/vade` and any other configured volumes, including external audit,
skill, attachment and module paths. Exclude Core's transient `setup.token`.
Preserve owners, permissions, SQLite sidecars and the matching blob files.
Record the version, architecture, verified archive digests, public identity
fingerprints and snapshot time separately. Restrict access and verify a
restore in isolation before proceeding; don't attach state or keys to an issue.

What is inside `data_dir` (all of it is state):

| Path | Holds | Restore impact |
|---|---|---|
| `core.key` | core X25519 identity seed (0600) | losing it changes `fp8`; every module pin breaks |
| `pairing.sqlite3` / `pairing.pepper` | hashed pair codes + pepper | losing it only invalidates outstanding codes |
| `identity/whitelist.json` | trusted module keys | losing it forces re-pairing every module |
| `admin/admin.json` | Argon2id password hash | losing it forces `admin reset` |
| `admin/core_identity.key` | admin bind identity | losing it invalidates bind tickets |
| `admin/devices.json` | device public keys | losing it revokes every device |
| `admin/sessions.json` | admin refresh sessions | losing it logs admins out |
| `ui_sessions.json` | browser sessions (`sha256(token)` only) | losing it logs browsers out |
| `sessions.db`, `blob.sqlite3`, `blobs/` | conversations, attachment metadata and bytes | losing it loses history/attachments |
| `audit/audit.db` | audit trail (daily tables) | losing it loses the trail |
| `skills/` | installed skills | losing it loses skills |
| `setup.token` | pre-init only | **do not restore**: it rotates on start |

### Restore without mixing snapshots

1. Stop every writer. Retain the failed deployment separately for diagnosis;
   **never unpack over it**. Restore to clean, isolated paths from one verified
   recovery point. Keep traffic, external credentials and automatic module
   launches blocked. Check mounts, ownership, permissions, TLS trust and all
   effective data paths before starting anything. Don't reuse a setup token.
2. A snapshot can predate a revocation. Reconcile the current trusted record
   of revoked devices, module approvals, sessions, pairing codes and rotated
   secrets **before reconnecting clients or modules**. If necessary, expire
   old grants and pair again through supported controls. If you cannot
   establish current authority or isolate startup, keep the service offline.
3. While isolated, check data integrity and identity, then start only the
   matching Core. Check §14 before bringing back reviewed modules and clients.
   A live copy of a WAL database, or independent per-file backups, is not
   evidence of a consistent restore across databases and files.

---

## 14. Upgrade and rollback

**Do not start an older Core against state a newer Core has opened.**
For `v0.2.0-beta.1` → `v0.8.0-beta`, treat first startup as a possible
storage change. The local mock trial is not a production migration tool.

1. Verify the exact build and architecture against trusted release checksums
   (§3.1). Prepare the new tree and matching dependencies **alongside** the old
   tree (§3.2); keep the existing account and defer switching `current`.
   Check that both `core.toml` and `config.overrides.json` are compatible;
   unknown keys can block startup. Do not erase settings to get past a failure.
2. Freeze writes and verify the stopped backup (§13). Rehearse on a disposable
   copy, not the only copy. Keep the system isolated during cutover. Switch
   to the reviewed new stack and start Core first.
3. At the configured endpoints, verify TLS trust and the expected identities.
   Check the data plane's `/healthz` for the expected build and approval mode,
   then `/admin/api/health` for management health. The old Linux x86_64
   `0.2.0-beta.1` package can report `1.0.0` on the **admin** endpoint;
   this is not its release version. Never bypass certificate verification.
4. Recheck settings, a known session and an existing attachment. Verify
   data pairing separately from administrator access. Reintroduce matching
   modules and clients individually, check their actual workflows, then
   resume normal writes.

**Rollback loses changes since the snapshot.** Stop writes again and account
for that loss first. Restore the matching old software, settings, Core state
and all module data together using §13. Recheck authority and identity in
isolation and repeat the health and workflow checks. Switching only the
release symlink does not roll back data.

---

## 15. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `No module named vade` | `PYTHONPATH` missing `core` | export both paths (absolute) |
| `protocol core python binding is not importable` | `PYTHONPATH` missing `protocol/core/python`, wrong arch, or missing `.so` | install the matching `ARCH` release |
| Configuration preflight fails | Missing, unreadable or invalid settings | Check §5.5 and repeat §10 as the service user |
| `UNKNOWN_CONFIG_KEY: llm.xxx` | typo or extra key | only the schema keys are accepted |
| `refusing to start the admin plane on non-loopback host` | remote `admin_host` without TLS | set `[tls].cert`+`key`, or bind to loopback |
| `refusing to start the data plane` | non-local `core.listen` without TLS | provide a complete TLS pair or move the local proxy upstream to loopback |
| `invalid TLS configuration` | unreadable, mismatched or invalid PEM files | check paths, permissions, server certificate dates and matching unencrypted key |
| `cannot verify process core-dump protection` | process guard unavailable | check OS support and service sandbox settings; no insecure bypass |
| `another core is already running with data dir` | `core.lock` held | stop the other process; never delete a held lock |
| Admin returns `403 ORIGIN_MISMATCH` | `Host`/`Origin` ≠ `core.admin_host` | use the tunnel; do not proxy `/admin` by name |
| `/admin` on 8443 returns `404` | by design | use 8444 |
| Browser drops the session after pairing | `Secure` cookie over plain HTTP | use HTTPS, or `http://127.0.0.1` |
| `POST /ui/session` → `400 INVALID_ARGUMENT: pair_code is required` | body not valid UTF-8 JSON (often a shell/encoding issue with the Chinese characters) | write the body to a UTF-8 file and use `--data-binary @body.json` |
| `CODE_INVALID` | expired, wrong purpose or already redeemed | Issue a fresh browser code from an authorized device per §8.1 |
| `CODE_EXPIRED` | older than 600 s | restart for a new code |
| `ADMIN_LOCKED` on setup | 5 wrong tokens from this IP in 5 min | wait 5 minutes |
| Pairing locks for everyone behind a proxy | all clients are `127.0.0.1` (§11.4) | wait; do not spray codes |
| Module: `core public key unknown` | `CORE_PUBLIC_KEY` unset and no `core_pin.json` | copy the 64-hex key from §9.3 |
| Module: `core only accepts IK responders today` | legacy SDK or Core | omit the code; enroll the key manually (§9.3) |
| Module: handshake closes with 1011 | whitelist pool empty/unreadable | check `identity/whitelist.json` + fingerprint |
| Module: `PERMISSION_DENIED` TLS fingerprint mismatch | certificate and key pins mixed up | check the certificate DER, Noise key and CA; do not disable verification |
| Uploads fail with an HTML `413` | proxy `client_max_body_size` | raise it above `attach.max_bytes` |
| `admin print-setup-token` says “already initialised” | `admin/admin.json` exists | expected; the token is not used |
| `admin …` says “core appears to be running” | the CLI refuses to write a live `data_dir` | stop the service first |

---

## 16. Security checklist

Before you call it production:

- [ ] Dedicated `vade` user, no shell, no root, no sudo.
- [ ] `/var/lib/vade` 0700, `data_dir` 0700, `core.key` / `setup.token` /
      `whitelist.json` / `admin.json` 0600, `UMask=0077` in the unit.
- [ ] `/etc/vade/core.toml` 0640 `root:vade`; no secret literals (the loader
      enforces this, but check anyway).
- [ ] LLM key only in `/etc/vade/vade.env` (access restricted per §4) or an orchestrator secret;
      `api_key_env` names it, never contains it.
- [ ] Both planes bind loopback in proxy mode; only the data proxy is public.
- [ ] TLS terminates at the proxy with a real certificate; HTTP redirects to
      HTTPS.
- [ ] The admin plane is **not** published by the proxy. Keep it on loopback or a restricted LAN with Core TLS and a firewall.
- [ ] `[dev].allow_all = false`, `--production` in the unit and preflight passes.
- [ ] Setup completed (`admin/admin.json` exists, `setup.token` gone); the
      password is ≥12 chars and stored only as Argon2id.
- [ ] Admin devices can issue codes on demand. Startup logs contain no plaintext credentials. Access to logs is restricted.
- [ ] Audit retention (`audit.retention_days`, default 30) matches your policy,
      and `audit/audit.db` is on a volume with room.
- [ ] Backups are encrypted, off-box, and a restore has been tested.
- [ ] Release tarballs verified against `SHA256SUMS`.
- [ ] Firewall: 8443/8444 closed from untrusted networks; module keys
      whitelisted one by one.
- [ ] `ui_sessions.json` deletion documented as “log out all browsers”.
- [ ] Monitor `/healthz`, `/readyz` and `/admin/api/health`; alert on process restart
      loops (`Restart=on-failure` will hide a crash loop from a human).

---

## Appendix A — `data_dir` map

```text
data/
├── core.key                  0600  core X25519 seed
├── core.lock                 0600  single-instance lock (held while running)
├── pairing.sqlite3           0600  hashed pair codes
├── pairing.pepper            0600  pair-code lookup secret
├── sessions.db               0600  conversations (SQLite, WAL)
├── blob.sqlite3              0600  attachment metadata
├── blobs/                    0700  attachment bytes (+ tmp/, orphan/)
├── audit/
│   ├── audit.db              0600  daily audit tables
│   └── audit.deadletter.jsonl      failed audit rows
├── identity/
│   └── whitelist.json        0600  trusted module keys
├── admin/
│   ├── admin.json            0600  password hash, created_at
│   ├── core_identity.key     0600  admin-plane identity
│   ├── devices.json          0600  device public keys
│   └── sessions.json         0600  admin refresh sessions
├── ui_sessions.json          0600  browser sessions (sha256(token) only)
├── setup.token               0600  pre-init only, deleted on success
├── skills/                         installed skills
└── config.overrides.json           written by the admin page, read at startup
```

## Appendix B — commands verified for this guide

Run on Linux x86_64, Python 3.12.3, `dev_gingshan`:

| Check | Result |
|---|---|
| `python -m vade --help` / `admin --help` | lists available flags and admin subcommands |
| start with a minimal `core.toml` | `vade: listeners up — data ws://127.0.0.1:18443 admin http://127.0.0.1:18444` |
| interactive banner (production flag off) | `pair_code=… purpose=browser expires_in=600s` + `setup_token=acs_…` |
| `GET /healthz` | `{"ok": true, "version": "<build-version>", "policy_mode": "default"}` |
| `GET /admin/api/health` | `200` with audit counters |
| `GET /login`, `GET /` | `200 text/html` (built `admin-ui/dist/index.html`) |
| `GET /assets/index-*.js` | `200` — mounted SPA bundle (§7.4) |
| `GET /admin` | `404` JSON — the UI entry point is `/login`, not `/admin` |
| `GET /admin/setup` (loopback) | `setup_required:true`, `requires_token:false`, `bind_url`, `fp8` |
| `POST /admin/setup` | `200`, `admin/admin.json` 0600, `setup.token` removed |
| `admin init --password-stdin` | `initialised`, same files |
| `admin print-setup-token` / `print-fingerprint` | `acs_…` / `982d2236708d425b` |
| `POST /ui/session` | `200`, both `Set-Cookie` headers, `{"device_id":"ui-…"}` |
| second redeem | `400 CODE_INVALID` |
| `--strict`, `--no-pair-banner`, `--bind`, `--admin-bind` | honoured; no banner with `--no-pair-banner` |
| `SIGTERM` | `Application shutdown complete`, exit 0 |
| `ufw`-style port check | data and admin on the configured loopback ports |

Not executed in this environment: the systemd unit (no systemd PID 1 here),
Caddy/Nginx reloads, and a second-architecture tarball. The unit and proxy
files are checked for syntax only where a binary was available.
