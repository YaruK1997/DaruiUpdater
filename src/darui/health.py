"""Lightweight HTTP health probe endpoint for DaruiUpdater containers."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from darui import __version__

SERVICE_NAME = "darui-updater"


def build_health_payload() -> dict[str, Any]:
    """Return deterministic JSON payload for ``GET /healthz``."""
    return {
        "status": "ok",
        "service": SERVICE_NAME,
        "version": __version__,
    }


class HealthRequestHandler(BaseHTTPRequestHandler):
    """Minimal read-only handler serving ``GET /healthz``."""

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] != "/healthz":
            body = json.dumps({"status": "not_found"}).encode("utf-8")
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        body = json.dumps(build_health_payload()).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Suppress noisy default HTTP access logs."""
        return


def create_health_server(host: str = "127.0.0.1", port: int = 8080) -> ThreadingHTTPServer:
    """Create a configured ``ThreadingHTTPServer`` serving ``/healthz``."""
    return ThreadingHTTPServer((host, port), HealthRequestHandler)


def serve_health(host: str = "127.0.0.1", port: int = 8080) -> None:
    """Run the health probe HTTP server until interrupted."""
    server = create_health_server(host=host, port=port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
