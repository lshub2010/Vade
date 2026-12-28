"""Local HTTPS readiness probe for the Core deployment template."""
from __future__ import annotations

import http.client
import json
import ssl
import sys

CA_CERT = "/etc/vade/tls/ca.crt"


def ready(cafile: str = CA_CERT, port: int = 8443) -> bool:
    # No environment proxies, redirects, unverified TLS, or remote fallback.
    try:
        context = ssl.create_default_context(cafile=cafile)
        conn = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=3)
        try:
            conn.request("GET", "/healthz")
            response = conn.getresponse()
            if response.status != 200:
                return False
            body = response.read(8193)
            if len(body) > 8192:
                return False
            data = json.loads(body)
            return isinstance(data, dict) and data.get("ok") is True
        finally:
            conn.close()
    except (OSError, http.client.HTTPException, ValueError):
        return False


if __name__ == "__main__":
    sys.exit(0 if ready() else 1)
