# vade-sdk (Python)

Minimal module SDK for Vade: connect to core, register tools, answer calls.
The frozen interface is documented in [`../PYTHON_SDK.md`](../PYTHON_SDK.md) —
read that first; this file is only the packaging note.

```bash
pip install ./sdk/python                # standalone + manifest only
pip install './sdk/python[core]'        # + websockets + cryptography (connect to core)
pytest sdk/python/tests -q
```

Zero hard dependencies. `--standalone` runs on a bare Python 3.10+; connecting
additionally needs the `vade_protocol` binding (C-01) built with
`cargo build --features uniffi` in `protocol/core` and the resulting
`libvade_protocol.so` next to `vade_protocol.py`.

Layout: `app.py` (lifecycle + dispatch), `spec.py` (signature → JSON Schema),
`transport.py` (WS + Noise + reconnect), `standalone.py` (local CLI),
`logging.py` (JSON lines), `_pairing.py` (C-15 normalisation/PSK, KAT-verified).

`tests/e2e_real_core.py` is the G1 end-to-end check against a real core; it is
not collected by pytest (needs uvicorn, the binding and two ports):

```bash
PYTHONPATH=core VADE_PROTOCOL_PY=<dir with vade_protocol.py + .so> \
  python3 sdk/python/tests/e2e_real_core.py
```

### Independent liveness (FR-5.5)

Run a module with `--health` (default port 8766) or `--health --health-port 0`
for an automatically assigned port. It prints one JSON line with the probe URL
and waits for GET/HEAD on `http://127.0.0.1:<port>/healthz`. HTTP 200 means
the local module process responds and its SDK manifest checks pass. A draining
or invalid module reports 503. No tool is invoked and no Core, model or
upstream connectivity is claimed. This is independent of the one-shot
`--standalone TOOL` mode; no listener is added to normal launches.

### Disconnect and callback cleanup (FR-5.3)

Transient Core link loss retries a fresh Noise IK connection and registration
with bounded exponential backoff and jitter. It never retries the one-time
pairing exchange, an explicit trust or authorization refusal, or a business
request whose delivery is uncertain.

Closing a link closes its socket, joins the SDK reader and heartbeat, and
cancels its callbacks. Callback cleanup is given a short grace and remains
tracked until it finishes, but does not hold up a fresh registration. A
retired callback cannot send a late reply, reuse a call ID to affect another
link, or stop, drain, or change the fresh module's SDK state. Synchronous tool
callbacks preserve their connection origin in worker threads; their SDK
mutations are checked on the owning connection loop. Explicit owner stop
and a drain requested by the current Core are still supported. Tool
cancellation cleanup may still hold tool concurrency slots until completion.
Module code should keep cancellation cleanup short and avoid blocking the
event loop; the SDK cannot force an uncooperative Python callback or thread
to terminate.
