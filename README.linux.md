# Vade Core · Linux archive

**English** · [简体中文](README.zh-CN.md)

This is a runtime bundle, not a source checkout. It includes the matching native
protocol library. You do not need Rust or Node.js to run this bundle. Install
the interactive client and any business modules separately.

## Try locally first (Linux x86-64)

After verifying the archive, use this **instead** of the manual install below.
Use glibc ≥ 2.34, Python 3.12 with pip and a dedicated non-root account on a
trusted single-user host. First setup trusts loopback. Do not forward these ports,
expose them behind a proxy or use this on a shared host.

Once: choose a new private folder outside the archive. Only this preparation
step needs PyPI. You may transfer the wheels from a trusted matching host.

```bash
S="$HOME/vade-trial"
umask 077
mkdir -m 700 "$S" && mkdir -m 700 "$S/tls" "$S/wheels"
PIP_CONFIG_FILE=/dev/null python3.12 -I -m pip --isolated download --disable-pip-version-check \
  --index-url https://pypi.org/simple \
  --only-binary=:all: --no-deps --require-hashes -r deploy/local-cp312-x64.txt -d "$S/wheels"
```

Have your operator provision PEM files in `$S/tls`: `ca.crt` (trusted root),
`server.crt` (chain with IP SAN 127.0.0.1) and `server.key` (matching unencrypted
private key). Each must be owned by the account, mode 0600, no links.
**Start with one command each time:**

```bash
python3.12 -ISB deploy/start_local.py "$HOME/vade-trial"
```

Wait for both listeners. Repeat the command with `--check` in another terminal.
This checks the CA, IP, both leaf certificates, matching versions, default
approval policy and health, not pairing. Compare the displayed TLS key pin;
the browser must independently trust the certificate and verify the address.
For first setup open `https://127.0.0.1:8444/#/setup`, not the JSON API
`/admin/setup`. Never bypass a certificate warning. Before setting or entering
a password, compare the 16 hex digits on the page with `Admin fp8` on the
trusted startup terminal after both listeners are ready. This is not the TLS
pin or data-plane identity. Redirected output omits it. Stop if either value
is missing or they differ. Same-host clients use
`https://127.0.0.1:8443`. For a one-time browser code only, restart with
`--browser-code` in a private, unrecorded terminal without redirection.
This is not an admin, native device or module credential.

Stop with Ctrl+C. Each start installs hash-locked temporary dependencies
offline; normal shutdown removes them. Keep `$S/trial-data` for identity,
sessions and settings. The setup token rotates on each uninitialized restart.
Do not erase data to pair again. This launcher ignores inherited service
settings, forces a mock model, installs no service and changes no trust store.
A phone cannot connect to the server's loopback address. For LAN, real model
or production use follow the separate manual flow. Do not expose trial ports.

### Update an existing local trial

Keep the old verified archive and its locked wheels. Extract the verified
replacement alongside it, never on top. Stop Core first; make a private
encrypted backup of the stopped state, including TLS inputs and settings.
If the lock changed, prepare the matching wheels separately, then swap the
whole wheels directory while stopped. In the **new** archive run:

```bash
python3.12 -ISB deploy/start_local.py "$HOME/vade-trial" --resume --preflight
python3.12 -ISB deploy/start_local.py "$HOME/vade-trial" --resume
# In another terminal, from the same archive:
python3.12 -ISB deploy/start_local.py "$HOME/vade-trial" --check
```

Stop on any failure. Preflight checks offline dependencies, the native
protocol, TLS and settings. It opens no listeners or database. Omit `--resume`
for first-time preflight only. Resume requires an existing trial marker and
private Core key file; it cannot verify key integrity or identify a different
valid trial. Confirm the trusted pin, both listeners and actual client history.
The version check cannot distinguish two builds with the same version.

To roll back, stop Core and use the previous verified archive and wheel set
with **current** state only if the release notes confirm backwards-compatible
data and settings. Use the same checks where supported. Otherwise leave Core
stopped for operator-assisted recovery. Never restore stale authorizations,
overwrite overrides, delete identity files or bypass TLS to get back online.

## Manual install and production deployment

For Linux x86-64 with CPython 3.12, use `./install.sh --offline /srv/vade-wheels` for a hash-checked install. See [Deployment §10](docs/DEPLOYMENT.md#10-systemd) for preflight, readiness and rollback.

1. **Verify first.** Match the archive to the intended release and CPU architecture.
   Check its SHA-256 against a trusted copy of the release checksums before running
   code. See [Deployment §3](docs/DEPLOYMENT.md) for the exact commands.
2. **Install as the service account.** `./install.sh` creates a Python virtual
   environment here and uses pip's configured package source. It does not activate
   a service, create credentials or change your system configuration. Use Python 3.12.
3. **Choose the model and network boundary.** Review [the host example](deploy/core.toml.example)
   before using it: it references an external model. Use `provider = "mock"` under
   `[llm]` for a local test. Keep secrets and persistent state outside this directory.
   Keep administration separate from the data listener. See the [container guide](deploy/README.md)
   for a different TLS configuration and offline wheel requirements.
4. **Start and verify** using [the deployment guide](docs/DEPLOYMENT.md).
   Pair clients using [the pairing guide](docs/PAIRING.md). Do not put pairing
   codes or administrative credentials in shared logs.

For source-only tools and development instructions, use the matching
[Core repository](https://github.com/lshub2010/Vade) revision, not a different branch.

[License](LICENSE) · [Notices](NOTICE)
