"""Opt-in, loopback-only standalone liveness (FR-5.5). No tool RPCs here."""

from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any


def health_server(app: Any, port: int) -> HTTPServer:
    class Probe(BaseHTTPRequestHandler):
        timeout = 2.0

        def log_message(self, *args: Any) -> None:
            # Never print request URLs or headers, including invalid requests.
            pass

        def do_GET(self) -> None:
            if self.path != "/healthz":
                status, body = 404, b'{"ok":false}'
            elif app.draining or app.check():
                status, body = 503, b'{"ok":false}'
            else:
                status, body = 200, b'{"ok":true}'
            self.send_response_only(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(body)

        do_HEAD = do_GET

    return HTTPServer(("127.0.0.1", port), Probe)


def serve_health(app: Any, port: int) -> int:
    if not 0 <= port <= 65535:
        sys.stderr.write("--health-port must be between 0 and 65535\n")
        return 2
    try:
        with health_server(app, port) as server:
            print(json.dumps({"url": f"http://127.0.0.1:{server.server_port}/healthz"}), flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except OSError:
        sys.stderr.write("could not start the loopback health endpoint\n")
        return 2
    return 0
