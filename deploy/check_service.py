"""Read-only post-install checks for a local Vade service. No credentials needed."""
from __future__ import annotations

import argparse
import http.client
import json
import ssl


def _get(context, port, path, expected=200):
    if context is None:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    else:
        conn = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=3)
    try:
        conn.request("GET", path, headers={"Accept": "application/json"})
        response = conn.getresponse()
        if response.status != expected:
            return None
        if expected == 404:
            return {}
        raw = response.read(8193)
        if len(raw) > 8192:
            return None
        result = json.loads(raw)
        return result if isinstance(result, dict) and result.get("ok") is True else None
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def inspect(context, data_port, admin_port):
    health = _get(context, data_port, "/healthz")
    ready = _get(context, data_port, "/readyz")
    admin = _get(context, admin_port, "/admin/api/health")
    isolated = _get(context, data_port, "/admin/api/health", 404)
    version = (health or {}).get("version")
    audit = (admin or {}).get("audit")
    counters = ("total_failures", "dead_letters", "overflow_dropped")
    checks = {
        "data": health is not None,
        "ready": ready is not None,
        "admin": admin is not None,
        "separate_listeners": health is not None and admin is not None and isolated is not None,
        "versions_match": isinstance(version, str) and bool(version) and version == (admin or {}).get("version"),
        "default_policy": (health or {}).get("policy_mode") == "default",
        "audit_writable": isinstance(audit, dict) and audit.get("installed") is True
                          and audit.get("degraded") is False,
    }
    # A recovered incident is worth reporting without making a liveness
    # monitor restart a healthy process. Never print paths or response bodies.
    history = None
    if isinstance(audit, dict) and all(type(audit.get(k)) is int and audit[k] >= 0 for k in counters):
        history = any(audit[k] for k in counters)
    return {"ok": all(checks.values()), "checks": checks, "audit_incidents_since_start": history}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--ca-file", help="Trusted certificate for both HTTPS listeners on 127.0.0.1")
    mode.add_argument("--http-loopback", action="store_true", help="Explicit plaintext loopback deployment")
    parser.add_argument("--data-port", type=int, default=8443)
    parser.add_argument("--admin-port", type=int, default=8444)
    parser.add_argument("--json", action="store_true", help="Emit fixed check names and boolean results")
    args = parser.parse_args(argv)
    if args.data_port == args.admin_port or not all(1 <= p <= 65535 for p in (args.data_port, args.admin_port)):
        parser.error("expected distinct ports between 1 and 65535")
    try:
        context = None if args.http_loopback else ssl.create_default_context(cafile=args.ca_file)
    except (OSError, ValueError):
        parser.error("could not load trust file")
    result = inspect(context, args.data_port, args.admin_port)
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        for key, passed in result["checks"].items():
            print(key, "OK" if passed else "FAILED")
        if result["audit_incidents_since_start"] is True:
            print("Review the audit log for earlier write, overflow or recovery incidents.")
        elif result["audit_incidents_since_start"] is None:
            print("Audit history unavailable.")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
