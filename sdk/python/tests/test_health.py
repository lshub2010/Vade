"""Isolated loopback probes; no network or optional SDK transport required."""

import http.client
import json
import threading

from vade_sdk import ModuleApp, ToolSpec
from vade_sdk.health import health_server


def _app():
    def never_call():
        raise AssertionError("a health endpoint must not invoke tools")

    return ModuleApp("com.example.probe", "1.0.0").add_tool(
        ToolSpec(name="probe", description="inert test fixture", fn=never_call))


def test_loopback_only_liveness_and_draining():
    app = _app()
    with health_server(app, 0) as server:
        assert server.server_address[0] == "127.0.0.1"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def request(method, url):
                client = http.client.HTTPConnection(*server.server_address, timeout=3)
                try:
                    client.request(method, url)
                    reply = client.getresponse()
                    return reply.status, reply.read()
                finally:
                    client.close()

            assert request("GET", "/healthz") == (200, b'{"ok":true}')
            assert request("HEAD", "/healthz") == (200, b"")
            assert request("GET", "/private")[0] == 404
            assert request("POST", "/healthz")[0] >= 400
            app.begin_drain(0)
            assert request("GET", "/healthz") == (503, b'{"ok":false}')
        finally:
            server.shutdown()
            thread.join(3)


def test_run_health_offline_even_with_environment(monkeypatch, capsys):
    from http.server import HTTPServer

    monkeypatch.setenv("VADE_CORE_URL", "not-used")
    monkeypatch.setattr(HTTPServer, "serve_forever", lambda self: None)
    assert _app().run(["--health", "--health-port", "0"]) == 0
    url = json.loads(capsys.readouterr().out)["url"]
    assert url.startswith("http://127.0.0.1:") and url.endswith("/healthz")
    for args in (["--health", "--standalone", "probe"], ["--health", "--core", "not-used"],
                 ["--health", "--health-port", "-1"], ["--health-port", "123"]):
        assert _app().run(args) == 2
