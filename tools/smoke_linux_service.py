"""Probe a trusted installed Linux tree with isolated, disposable state.

Run with its own .venv/bin/python, passing the installation directory. Never
opens an existing service config or talks to a model or production instance.
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def probe(context, port, path, expected=200):
    conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=4, context=context)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        require(response.status == expected, f"unexpected status on {path}: {response.status}")
        return json.loads(response.read(8192))
    finally:
        conn.close()


def cycle(root, work, state, cert, key):
    config = work / "service.toml"
    config.write_text(
        '[core]\nlisten="127.0.0.1:0"\nadmin_host="127.0.0.1:0"\n'
        f'data_dir={json.dumps(str(state))}\n[tls]\ncert={json.dumps(cert)}\nkey={json.dumps(key)}\n'
        '[llm]\nprovider="module"\nfallback_to_builtin=false\n', encoding="utf-8")
    cmd = [sys.executable, "-s", "-B", "-m", "vade", "--config", str(config), "--production"]
    env = {"PYTHONPATH": f"{root}/core:{root}/protocol/core/python", "HOME": str(work),
           "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
    existing = state.exists()
    check = subprocess.run([*cmd, "--check-config"], cwd=root, env=env, timeout=15, capture_output=True)
    require(check.returncode == 0 and state.exists() == existing, "configuration preflight failed")
    log = work / "output"
    with log.open("wb") as out:
        process = subprocess.Popen(cmd, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                   stdout=out, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and process.poll() is None:
                bound = re.search(rb"listeners up .*wss://127\.0\.0\.1:(\d+) admin https://127\.0\.0\.1:(\d+)",
                                  log.read_bytes())
                if bound:
                    break
                time.sleep(0.05)
            else:
                raise SystemExit("service failed to bind both listeners")
            data, admin = map(int, bound.groups())
            context = ssl.create_default_context(cafile=cert)
            require(probe(context, data, "/readyz") == {"ok": True}, "not ready")
            health = probe(context, data, "/healthz")
            require(health["policy_mode"] == "default", "unexpected policy")
            require(probe(context, admin, "/admin/api/health")["version"] == health["version"],
                    "listeners disagree on version")
            probe(context, data, "/admin/api/health", 404)
            inspector = [sys.executable, "-I", str(root / "deploy/check_service.py"), "--json",
                         "--ca-file", cert, "--data-port", str(data), "--admin-port", str(admin)]
            result = subprocess.run(inspector, capture_output=True, env=env, timeout=18)
            require(result.returncode == 0 and json.loads(result.stdout)["ok"] is True,
                    "packaged service check failed")
            swapped = inspector[:-4] + ["--data-port", str(admin), "--admin-port", str(data)]
            result = subprocess.run(swapped, capture_output=True, env=env, timeout=18)
            require(result.returncode == 1 and json.loads(result.stdout)["ok"] is False,
                    "packaged service check missed swapped listeners")
            blocked = subprocess.run(cmd, cwd=root, env=env, timeout=10, capture_output=True)
            require(blocked.returncode == 2 and b"already running" in blocked.stderr, "missing lease")
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise SystemExit("SIGTERM drain exceeded 15 s")
    require(process.returncode == 0, "unsuccessful shutdown")
    token = (state / "setup.token").read_bytes().strip()
    require(token and token not in log.read_bytes() and b"pair_code=" not in log.read_bytes(),
            "startup credential in output")
    identity = state / "core.key"
    require(identity.stat().st_mode & 0o077 == 0, "unexpected identity permissions")
    return identity.read_bytes(), token


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    root = parser.parse_args().root.resolve(strict=True)
    require(Path(sys.prefix).resolve() == root / ".venv", "run with the installed .venv/bin/python")
    sys.path[:0] = [str(root / "core"), str(root / "protocol/core/python")]
    from vade.identity.tls import ensure_certificates
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        state = work / "state"
        tls = ensure_certificates(None, None, work)
        identity, first = cycle(root, work, state, *tls)
        restored = work / "restored"
        shutil.copytree(state, restored)
        for path in (state, restored):
            key, token = cycle(root, work, path, *tls)
            require(key == identity and token != first, "identity changed or stale setup token")
    print("OK: offline preflight, TLS, both listeners, exclusive lease, SIGTERM, restart and cold data restore")


if __name__ == "__main__":
    main()
