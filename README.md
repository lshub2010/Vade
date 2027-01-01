![Vade — Modular agent runtime](docs/assets/vade-banner.webp)

**English** · [简体中文](README.zh-CN.md)　 /　 [Downloads](https://github.com/lshub2010/Vade/releases) · [Clients](https://github.com/lshub2010/vade-client) · [Deployment](docs/DEPLOYMENT.md) · [Python SDK](sdk/python/)

# Vade

**Run your agent on your own machines. Bring the tools to the data.**

Ask from your phone which tests broke in a project on your workstation. A file module on the workstation can read the test report from an allowed directory. A model can suggest a fix. If the next step needs a shell command, Core can pause for approval before the shell module runs it.

Core keeps the conversation, routes requests and records decisions. You choose which machines run the model, tools and memory. Data sent to a remote model leaves your machine, so review the provider and each module’s permissions before connecting real files.

| Start here | What you need |
| --- | --- |
| [Try Core locally](#run-a-local-core) | A Linux machine and the built-in mock model. No API key required. |
| [Connect a client](docs/PAIRING.md) | Android, desktop or Web from the [client repository](https://github.com/lshub2010/vade-client). |
| [Add a tool](#modules) | Start with Echo, then select a module or build one with the SDK. |
| [Operate a server](docs/DEPLOYMENT.md) | Linux archives, TLS, private administration, backups and recovery. |

**0.10.0** · [Changes and migration notes](docs/release/v0.10.0.md). Check the [published releases](https://github.com/lshub2010/Vade/releases) for available downloads. Back up your data before opening an existing session database.

## Run a local Core

For a Linux x86-64 source checkout, use Python 3.12, a stable Rust toolchain (1.89 or newer)
compatible with `protocol/core/Cargo.lock`, and a native linker. Run these commands
from the root of the revision you intend to test. The Python binding needs its
matching native library next to it. A fresh clone does not include that library.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
(cd protocol/core && cargo build --locked --features uniffi-runtime --lib)
cp protocol/core/target/debug/libvade_protocol.so protocol/core/python/
export PYTHONPATH="core:protocol/core/python"
.venv/bin/python -c "import vade, vade_protocol; print(vade.__version__)"
```

To rebuild the bundled administration UI, use Node.js 22 and npm. Run
`(cd admin-ui && npm ci && npm run build)`. A missing bundle may leave only
the administration APIs and JSON discovery. This does not build or host the Web client.

Create a **new** `core.toml` for local testing. Do not overwrite an existing
configuration or point a test at a real data directory. Mock mode does not call a
model provider.

```toml
[core]
listen = "127.0.0.1:8443"
admin_host = "127.0.0.1:8444"
data_dir = "./data"

[llm]
provider = "mock"
```

```bash
PYTHONPATH="core:protocol/core/python" .venv/bin/python -m vade --config core.toml --strict
```

- Check `http://127.0.0.1:8443/healthz`. This checks the data listener, not an agent turn.
- Use the client’s connection form and a fresh `purpose=browser` code from stdout.
  The banner code is single-use and expires in **600 seconds**. Use `--no-pair-banner`
  if stdout is logged or shared. Never put a live code in a Web URL or issue.
- Admin uses a separate listener (default `127.0.0.1:8444`). A browser session may
  submit data-plane requests under Origin/CSRF rules. It does **not** authorize
  protected governance writes or high-risk approvals. See [pairing](docs/PAIRING.md).
- Non-loopback listeners require TLS. Use the [deployment guide](docs/DEPLOYMENT.md)
  for Linux host installs, trusted certificates and backup procedures. See the
  [container template](deploy/README.md) for the separate verified-archive path.

## Choose a model

Replace `provider = "mock"` in `[llm]`, rather than adding a second section.

| Provider | Configuration |
|---|---|
| `openai_compatible` | Set `base_url` to the provider's API base, `model` to its model ID and `api_key_env` to an environment variable **name**. The built-in compatibility adapter appends `/chat/completions`. |
| `module` | Run a separate model module. Use `model_module` to pin a specific provider, otherwise eligible instances are ordered by priority. Set `fallback_to_builtin = false` to prohibit fallback. |

## Modules

**One independent repository per module.** Keep new tools, provider integrations,
upstream-specific logic and storage out of Core. Register them through the SDK and
a generated manifest. If Core lacks a shared protocol capability, specify it in
a reviewed RFC, schema and tests rather than adding a special case for a module.
The existing built-in model adapter (FR-6.2) and generic `MemoryPort` are not
permission to import a module’s implementation.

| Repository | Capabilities and limits |
|---|---|
| [echo](https://github.com/lshub2010/vade-module-echo) | `echo`, `add`, `sleep`, `boom`; reference module page |
| [fs](https://github.com/lshub2010/vade-module-fs) | `fs_list`, `fs_stat`, `fs_read`, `fs_search`; high-risk `fs_write` and `fs_delete` under configured roots |
| [shell](https://github.com/lshub2010/vade-module-shell) | `shell_which` and high-risk `shell_exec`; directory and time limits do not constitute a sandbox |
| [web](https://github.com/lshub2010/vade-module-web) | `web_fetch`, `web_head` and opt-in `web_search` (requires a configured provider) |
| [model](https://github.com/lshub2010/vade-module-model) | OpenAI-compatible `chat` provider; does not execute tool calls |
| [memory](https://github.com/lshub2010/Vade-module-memory) | `remember`, `recall`, high-risk `forget`, private memory RPC and optional evolution |
| [mcp-bridge](https://github.com/lshub2010/Vade-module-mcp-bridge) | Dynamic tools from configured stdio or HTTP upstreams; unknown risk defaults to high |

1. Use the module’s own checkout, virtual environment and tests. Install a verified
   SDK wheel compatible with its `pyproject.toml`. The SDK’s source placeholder is
   not the release version. Check `--check` and the module's standalone examples
   before attempting a real connection. Standalone calls do not go through Core approval.
2. Connected modules require the C-01 binding, their own persistent identity, a
   matching Core allowlist entry and the verified Core Noise public key. The original
   `v0.2.0-beta.1` SDK requires prior registration. The optional module invitation
   path needs a matching Core and SDK; see [deployment §9](docs/DEPLOYMENT.md).
3. Memory evolution is off by default. It requires local opt-in and compatible,
   granted event subscriptions. Model-backed paths require module-side model settings.
   Skill proposals still go through human review. A bridge's local status, upstream
   service health and its registered tool list are distinct signals.

The [module index](modules/README.md) explains the boundaries and five acceptance
gates. Modules are independently supervised; do not infer restart or recovery from
a successful registration.

An opt-in [local installation path](docs/DEPLOYMENT.md#96-reviewed-local-modules)
lets a registered administrator select an offline, operator-pinned bundle.
It runs as the Core OS account, **not** in a security sandbox. External modules
and browser permissions are unchanged.

## Verify the checkout

```bash
.venv/bin/python docs/check_docs.py
.venv/bin/python tools/check_contracts.py
.venv/bin/python tools/check_ledger.py
PYTHONPATH="core:protocol/core/python" .venv/bin/python -m pytest core/tests -q -rs
PYTHONPATH="core:protocol/core/python:sdk/python" .venv/bin/python -m pytest sdk/python/tests -q -rs
```

Run the relevant integration suites with the actual matching modules and client.
Report skips separately. A Linux x86-64 loopback check does not validate Linux ARM64,
a container, remote connectivity, an Android device, Windows or macOS desktop,
or a Web browser. The Core process guard is Linux-specific with a limited macOS
fallback. **Native Windows Core startup is not supported by this revision**;
Windows desktop is a separate client target. Do not disable the process guard.
[REQ-001, NFR-7](docs/requirements.md) targets Linux/macOS, not native Windows
Core. A Windows development test can reveal portability issues without changing
that deployment scope. Run Core on a supported Linux host; a Linux VM or WSL2
still requires its own process-guard, filesystem and network checks. The macOS
fallback in the source is not macOS runtime acceptance.

| Reference | Scope |
|---|---|
| [Original requirements](docs/requirements.md) · [acceptance cases](docs/agents/60-F1-integration.md) | Read amendments and superseding decisions before evaluating a criterion. |
| [Schemas](schema/) · [RFC ledger](docs/rfc/LEDGER.md) | Per-revision [RPC methods](schema/rpc.json), [events](schema/events.json) and [errors](schema/errors.json). A proposal is not a deployed feature. |
| [Python SDK](sdk/python/) · [design](docs/design.md) | Implementing and connecting a module. |
| [Quickstart](docs/QUICKSTART.md) · [deployment in Chinese](docs/DEPLOYMENT.zh-CN.md) | Local development and operation. |
| [Release notes](docs/release/) · [alpha evidence](docs/ALPHA.md) | Historical snapshots, not a verdict on this checkout. |

## How Vade fits together

- **Core** owns sessions, identity, routing and policy. The data listener serves clients and modules. The separate administration listener serves the bundled React UI.
- **Clients** share a workspace across Android, desktop and Web. Use the administration UI to inspect nodes, manage invitations and check the audit service.
- **Modules** run as independent processes. Start only the capabilities you need and scope each process to the resources it needs.

Vade takes its name from the Latin *vade mecum*, “go with me”. The Chinese name 偕行 comes from 「与子偕行」 in the *Book of Songs*.

## Contributing

Day-to-day work lands on `dev_gingshan`; `debug` is the baseline branch and only receives stage merges. See [`CONTRIBUTING.md`](CONTRIBUTING.md) for the review and merge gates.

## License

**Apache License 2.0.** See [`LICENSE`](LICENSE) for the full text and [`NOTICE`](NOTICE) for attribution and third-party notices. If you modify and redistribute Vade, keep the license and notice files, mark modified files, and do not imply endorsement by the original authors.
