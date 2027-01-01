"""Post-install probes never echo the server body or follow a redirect."""
import http.server
import json
import threading
from contextlib import contextmanager

import pytest

from deploy import check_service


@contextmanager
def listener(routes):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            status, body = routes.get(self.path, (404, {}))
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/readyz")
            self.end_headers()
            self.wfile.write(body if isinstance(body, bytes) else json.dumps(body).encode())

        def log_message(self, *args):
            pass

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def test_packaged_service_checks_fail_closed_and_do_not_echo(capsys):
    data = {"ok": True, "version": "a", "policy_mode": "default"}
    audit = dict(installed=True, degraded=False, deadletter_path="private-record", total_failures=1,
                 dead_letters=0, overflow_dropped=0)
    admin = {"ok": True, "version": "a", "audit": audit}
    routes = {"/healthz": (200, data), "/readyz": (200, {"ok": True})}
    with listener(routes) as dp, listener({"/admin/api/health": (200, admin)}) as ap:
        args = ["--http-loopback", "--json", "--data-port", str(dp), "--admin-port", str(ap)]

        def run(expected):
            assert check_service.main(args) == expected
            out = capsys.readouterr().out
            assert "private-record" not in out
            result = json.loads(out)
            assert result["ok"] is (expected == 0)
            return result

        assert run(0)["audit_incidents_since_start"] is True
        audit["degraded"] = True
        assert not run(1)["checks"]["audit_writable"]
        audit["degraded"] = False
        admin["version"] = "b"
        assert not run(1)["checks"]["versions_match"]
        admin["version"] = "a"
        data["policy_mode"] = "allow_all"
        assert not run(1)["checks"]["default_policy"]
        data["policy_mode"] = "default"
        routes["/admin/api/health"] = (200, admin)
        assert not run(1)["checks"]["separate_listeners"]
        del routes["/admin/api/health"]
        for response in [(503, {"ok": True}), (302, {}), (200, b"{"), (200, ["private-record"]),
                         (200, {"ok": 1}), (200, {"ok": True, "pad": "x" * 8192})]:
            routes["/readyz"] = response
            assert not run(1)["checks"]["ready"]


@pytest.mark.parametrize("opts", [[], ["--http-loopback", "--data-port", "8444"],
                                  ["--http-loopback", "--admin-port", "0"],
                                  ["--ca-file", "missing-file"], ["--ca-file", "x", "--http-loopback"]])
def test_no_implicit_plaintext_or_invalid_ports(opts):
    with pytest.raises(SystemExit) as exc:
        check_service.main(opts)
    assert exc.value.code == 2
