# Vade Python SDK · v0.1.0 (C-07, frozen)

`vade-sdk==0.1.x` is the only supported way to write a Vade module in Python.
It owns four public names — `ModuleApp`, `ToolSpec`, `ToolError`, `run` — plus
the CLI below. Everything else (`vade_sdk.transport`, `.standalone`, `.logging`,
`._pairing`) is internal and may change in a patch release.

Interface status: **frozen at G1 (2026-11-13)**. In 0.1.x only *optional*
keyword arguments may be added; existing fields keep their meaning.

---

## 1. Thirty-line module

```python
# src/hello_module/tools.py — no SDK import here
from typing import Any

def hello(name: str) -> dict[str, Any]:
    return {"hello": name}


# src/hello_module/server.py
from vade_sdk import ModuleApp, ToolSpec, ToolError

app = ModuleApp(
    module_id="com.example.hello",   # reverse DNS, lowercase
    version="1.0.0",
    concurrency="pooled",            # exclusive / pooled / mirrored
    display_name="Hello",            # optional
    priority=0,                      # optional, model-module selection (M6)
    capabilities=["tools"],          # only "tools" exists in 0.1
)

app.add_tool(ToolSpec(
    name="hello",
    fn=hello,
    description="Say hello to a name",
    risk="low",
    timeout_ms=5000,
    idempotent=True,
))

if __name__ == "__main__":
    raise SystemExit(app.run())
```

Run it:

```bash
python -m hello_module --print-manifest                       # registration payload
python -m hello_module --check                                # validate, exit 2 on error
python -m hello_module --standalone hello --args '{"name":"Ada"}'
python -m hello_module --core ws://127.0.0.1:8443             # serve
```

`app.run()` reads the CLI and the environment, and does exactly one thing:
picks `--standalone` **or** `--core`. Both at once is a usage error (exit 2).

| Flag | Meaning |
|---|---|
| `--print-manifest` | print the exact JSON sent as `module/register` and exit 0 |
| `--check` | validate module id, tool names, descriptions, risk, timeout, schema, ≤64 tools; exit 2 on any problem |
| `--standalone TOOL --args '{"k":1}'` | run one tool locally, print one JSON object to stdout |
| `--core URL` | connect (`ws://` or `wss://`); also `VADE_CORE_URL` |
| `--pair-code CODE` | one-time, trusted WSS first enrollment (RFC-0023 candidate; see §5) |
| `--instance-id ID` | override `VADE_INSTANCE_ID` (default `main`) |

Environment: `VADE_CORE_URL`, `VADE_INSTANCE_ID`, `MODULE_KEY_PATH`,
`VADE_DATA_DIR`, `CORE_PUBLIC_KEY`, `CORE_TLS_CA_FILE`, `CORE_TLS_FINGERPRINT`,
`CORE_NOISE_FINGERPRINT` and legacy `CORE_FINGERPRINT`.

## 2. `ToolSpec` fields

| Field | Type | Default | Meaning |
|---|---|---|---|
| `name` | `str` | required | `^[a-z][a-z0-9_]{0,63}$`; `module_id/name` is globally unique |
| `fn` | callable | required | plain sync or `async` function; its signature **is** the schema |
| `description` | `str` | required | non-blank, ≤512 chars; the model picks tools by this |
| `risk` | `str` | `"low"` | `low` / `medium` / `high`; core may only raise it |
| `timeout_ms` | `int` | `30000` | 100…600000; core also applies its own deadline |
| `idempotent` | `bool` | `True` | retry safety hint |
| `input_schema` | — | derived | read-only; computed from `fn`, not settable in 0.1 |

`ModuleApp(module_id, version, concurrency="exclusive", *, display_name=None,
priority=0, capabilities=("tools",), instance_id=None, role="tool",
max_concurrency=4, max_payload=65519, protocol="vade/v1", logger=None,
env_prefix=None, ui_pages=())`.

`ui_pages` declares C-19 module pages (RFC-0009 §9.2) — the `ui.pages[]` block
that gives a module an entry in `ui/modules`. The SDK checks only that every
entry is a mapping carrying `id`/`title`/`version`/`schema` and that `id`
matches `^[a-z][a-z0-9_-]{0,31}$`, and it raises `ValueError` naming the page.
The rest (icon enum, node tree, budgets, `navigate` targets) belongs to core's
`validate_ui()`, which **drops** a bad page into `Manifest.ui_warnings` instead
of failing registration. The manifest gains a `ui` key **only** when at least
one page is declared: `ui.pages` absent or empty means "no entry anywhere"
(FR-8.79), so an empty `ui_pages` leaves the payload byte-for-byte unchanged.

`add_tool` may only be called before the module is live. After registration use
`await app.replace_tools([...])`: it sends `module/capabilities.update` and
swaps the local table **only after core accepts**; a rejection raises
`ToolError("MANIFEST_INVALID", ...)` and the old tools stay routable.

### C-19 page readers (RFC-0009)

A static inline page with no `page.state` bindings or refresh interval answers
`state/get` with `{"rev":0,"state":{}}` unless you registered a reader. This
is not a fallback for failed reads, bound pages, refreshed pages or opaque
references. For those, use the existing private RPC interface. Both readers
receive **only** `{"page_id":"…"}` and may be synchronous (nonblocking) or
async. With multiple pages, route on the exact ID and handle each one.

```python
def read_state(params):
    if params["page_id"] != "summary":
        raise ToolError("NOT_FOUND", "unknown page")
    return {"rev": 1, "state": {"status": "ready", "count": 2}}

app.on_rpc("state/get", read_state)
```

Keep `rev` nonnegative and increase it whenever the public state changes.
Use at most 64 flat `[a-z0-9_]{1,32}` keys and 8 KiB compact UTF-8 JSON.
Values must be finite numbers, booleans, null or strings of at most 4096
characters. Expose only this module’s non-sensitive, page-visible state; the
SDK checks shape, not whether a string contains private data.

For a declared reference, `app.on_rpc("page/get", read_schema)` returns
`{"schema": tree}`. Pin its SHA-256 in `schema.ref.sha256` using the UTF-8
encoding of `json.dumps(tree, ensure_ascii=False, separators=(",", ":"),
sort_keys=True, allow_nan=False)` and set `schema.ref.page_id` to the same ID.
The complete RPC envelope must fit the module limit and the 65,519-byte
C-01 ceiling even when a tree meets the 64 KiB C-19 limit. Invalid or oversized
outputs are not truncated or logged back to the caller. Core independently
rechecks the digest, tree, visibility and caller access; readers do not add
tools, read session content or authorize any UI action.

## 3. Signature → JSON Schema

| Python annotation | JSON Schema | Required |
|---|---|---|
| `str` | `{"type":"string"}` | yes |
| `int` | `{"type":"integer"}` | yes |
| `float` | `{"type":"number"}` | yes |
| `bool` | `{"type":"boolean"}` | yes |
| `list` / `list[T]` | `{"type":"array"}` / with `items` | yes |
| `dict` / `dict[str, T]` | `{"type":"object"}` / with `additionalProperties` | yes |
| `Optional[T]` / `T \| None` | schema of `T` | no |
| parameter with a default | schema + `"default": value` | no |

The object always gets `"additionalProperties": false`: an argument that is not
in the signature is `INVALID_ARGUMENT`, never silently ignored.

**Rejected at startup** (a `SchemaError`, not a downgrade to `{}`): `bytes`,
`Any`, `tuple`, `set`, `Union[A, B]` (non-optional), `*args`, `**kwargs`, and
any parameter without an annotation. `bool` is not accepted where `int` is
expected (and vice versa) — both in the schema and at dispatch time.

Return values: `dict`, `list`, `str`, `int`, `float`, `bool`, `None`. Returning
`bytes` is rejected (`INTERNAL`, "base64-encode it"): the wire is JSON and a
silent `str(b"...")` would corrupt binary payloads.

## 4. Errors

`ToolError(code, message, retriable=None, data=None)`; `code` must exist in
`schema/errors.json` (C-04) or construction raises `ValueError`. The table in
`vade_sdk/errors.py` is checked against the schema file at import time when the
repository is reachable, so drift fails loudly.

Rules that matter in practice:

* `INVALID_ARGUMENT` — bad/unknown/missing argument (the SDK produces this
  before your function is even called).
* `PERMISSION_DENIED` — an authorization decision by *your* module (path outside
  a root, etc.). Never `FORBIDDEN`; it is not a C-04 code and core rewrites it.
* `TIMEOUT` — the SDK produces it when `timeout_ms` is exceeded.
* `CANCELLED` — `tools/cancel` arrived before the tool returned.
* `INTERNAL` — anything your tool raised that is not a `ToolError`. The
  traceback goes to the module log only; core and the model see a one-line
  message.
* `MODULE_DRAINING` — a call arrived after `module/drain`.

`message` is truncated to 300 characters. Never put secrets, pair codes or
absolute host paths you would not show an operator in it.

## 5. Pairing, keys, reconnects, containers

**Module key.** `MODULE_KEY_PATH` (default `data/module.key`) holds a 32-byte
X25519 seed as 64 hex chars, mode 0600. If the file exists it is **reused and
never overwritten** — a new key means a new fingerprint, and core's whitelist
will reject the module. Persist this file across container restarts: mount a
volume at `/data` and set `MODULE_KEY_PATH=/data/module.key` (AMEND-01). Losing
it is equivalent to re-pairing.

**Core public key.** IK needs core's static X25519 public key before the first
frame. Supply it as `CORE_PUBLIC_KEY` (64 hex) or let `data/core_pin.json`
(`{"core_public_key": "...", "fingerprint": "..."}`, 0600) provide it. Without
one the SDK exits 2 with `PERMISSION_DENIED` instead of guessing.

**First module pairing (RFC-0023 candidate).** Ask an authenticated admin
device to issue a module invitation for this exact `module_id` (one pending
invite, maximum 180 seconds). With a trusted CA and the ordinary direct
`--core wss://host:8443/ws` URL, provide `VADE_PAIR_CODE` once using your
secret manager. The existing `--pair-code` input is also accepted, but shell
history or process listings can expose arguments. Remove the code before
restart. Never copy it to a ticket, log, URL or committed configuration.

Only an explicit code selects the isolated `/ws/module-pair/v1` exchange.
The SDK validates TLS and existing pins before C-01 XXpsk3, verifies Core's
static key again before msg3, then accepts only a matching encrypted
`module/pair.complete` confirmation. It saves the pin in
`$VADE_DATA_DIR/core_pin.json` (default `data/core_pin.json`), closes this link
and makes a **new IK connection** to register. Persist both the module key
and pin. This is a module identity, not UI or admin access. There is no
automatic fallback, pin replacement or retry of a failed code. The SDK
returns 2 on failure. If interrupted after consumption, verify the keys
before retrying ordinary IK or asking for another invitation for the same
key. A Core restart invalidates pending module codes, not paired keys.
Older versions require the pre-enrolled IK flow above.

**TLS and Noise.** Use `wss://` with a certificate valid for the host.
The SDK checks the CA chain, expiration and hostname even when a fingerprint
is supplied. By default it uses the system roots. To trust a private CA or
the core's own self-signed certificate, supply the trusted PEM via
`CORE_TLS_CA_FILE`. Obtain the PEM, fingerprints and static key separately
from the administrator; do not trust an unverified first connection.

- `CORE_TLS_FINGERPRINT`: SHA-256 of the **whole TLS certificate DER** (not
  the SPKI value shown by `--print-tls-fingerprint`).
- `CORE_NOISE_FINGERPRINT`: SHA-256 of the raw static X25519 public key.
  This optional check **does not replace** `CORE_PUBLIC_KEY` or the pin file.
- Prefer 64 hex characters. A 16-hex prefix remains supported for compatibility.
  The legacy `CORE_FINGERPRINT` means the certificate DER on `wss://`, or
  the Noise key on `ws://`, never both. Conflicting settings fail closed.
  Explicit TLS trust settings require `wss://`.

**Reconnect.** Every disconnect restarts from IK + `module/register` (core may
have restarted and lost the table). Backoff is 0.5 s → 30 s, ×2 per attempt,
±20 % jitter, never gives up; repeated failures are logged at 1st/10th/… to
avoid a 30 s log flood. In-flight calls fail with `UNAVAILABLE`; core's router
is what retries them (a module must not retry on its own — that would double
side effects).

**Heartbeat / drain.** Every 10 s the SDK sends `module/heartbeat {load,
inflight}`; three failures in a row close the socket and trigger a reconnect.
A module may call `app.set_service_health("offline")` (also `"degraded"`,
`"unknown"` or `"ok"`). Only the latest enum is included in the next
heartbeat. Keep probes and recovery in the module. This signal downgrades
the instance's topology display only: it cannot change the registered tool
table, the connection's health, or any grant. Older modules need no change.
On `module/drain {grace_ms}` the module stops accepting calls, answers
`{accepted:true}`, waits up to `grace_ms` for in-flight work, then exits 0.


**Tool cancellation.** A known call waiting for a concurrency permit can be
cancelled before its handler runs. A running async handler is cancelled
cooperatively. A synchronous handler already submitted to the worker
executor cannot be interrupted; its result is discarded if cancellation was
accepted. Unknown or finished call IDs do nothing and create no pending
state. The SDK does not replay calls across connections.

**Subscriber provenance.** Only inside the active SDK event callback,
`vade_sdk.transport.in_live_event_grant(app, topic, payload)` can confirm the
exact payload came from the current authenticated receive task under the
complete requested grant. `live_event_core_fingerprint(app, topic, payload)`
returns the Core static key's full SHA-256 hex fingerprint in that scope and
`None` otherwise. Use the original payload object, not a copy or a child
task. A closed or changed connection, revocation, drain, synthetic local
dispatch or older SDK cannot provide this signal. This is a local dispatch
guard, **not** proof of content, a persistent credential or a new grant.

**Concurrency.** `max_concurrency` (default 4) is an `asyncio.Semaphore`; sync
tools run in worker threads so one blocking call cannot stall the heartbeat.
Core, not the module, decides `OVERLOADED`.

## 6. `--standalone` vs connected

| Capability | `--standalone` | `--core` |
|---|---|---|
| Run a tool, get its result | ✅ | ✅ |
| Argument validation / typed errors | ✅ | ✅ |
| Manifest generation | ✅ (`--print-manifest`) | ✅ (same function) |
| Approval (`turn.approval_required`) | ❌ — nothing to approve against | ✅ (core policy) |
| Event broadcast (`module/event`, `events/deliver`) | ❌ — `module/event` is declared but unimplemented (core has no handler; see `schema/rpc.json` notes) | ✅ (`events/subscribe` only) |
| Heartbeat, drain, `tools/cancel`, reconnect | ❌ | ✅ |
| `replace_tools` against a live table | local swap only | `capabilities.update`, core decides |

`--standalone` imports **no** transport module: on a machine without
`websockets` or the Noise binding it still works. Its stdout is one JSON object
(`{"ok":true,"result":...}` or `{"ok":false,"error":{...}}`); logs go to stderr
as JSON lines with `ts`, `level`, `module_id`, `instance_id`, `tool`,
`duration_ms`, `code`.

## 7. Freeze declaration

> **C-07 · `vade-sdk` 0.1.x is frozen as of 2026-11-13 (G1).**
>
> * The public names are `ModuleApp`, `ToolSpec`, `ToolError`, `run`.
> * No existing field, default, CLI flag, manifest field or error-envelope
>   shape may change meaning inside 0.1.x.
> * Only **new optional keyword arguments**, new CLI flags and new helper
>   methods may be added.
> * Removing a public name, changing a required `ToolSpec` field, or changing
>   the signature→schema mapping requires 0.2 and a migration note.
> * Any change to a wire-visible behaviour also requires a C-01/C-04/C-05 RFC
>   (`docs/agents/01-contracts.md` §七) — the SDK cannot lead the protocol.

Modules pin `vade-sdk==0.1.*` (SemVer 0.x: minor versions may break, so do not
use `>=0.1`).

---

## Appendix · what the SDK deliberately does not do

* No Noise implementation of its own: it calls the C-01 binding, so a byte-level
  mismatch is impossible by construction.
* No payload fragmentation (v1 has none): >65519-byte args/results are refused
  with `PAYLOAD_TOO_LARGE`.
* No retry of tool calls, no local approval, no logging of pair codes or keys.
* No module-specific knowledge: `fs`/`shell`/`memory` never appear in the SDK.
