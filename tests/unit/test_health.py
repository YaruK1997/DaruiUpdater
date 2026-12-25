"""Unit tests for the DaruiUpdater /healthz probe endpoint."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

from darui import __version__
from darui.cli import _build_parser
from darui.health import build_health_payload, create_health_server


def test_build_health_payload() -> None:
    payload = build_health_payload()
    assert payload == {
        "status": "ok",
        "service": "darui-updater",
        "version": __version__,
    }


def test_healthz_endpoint_200_x3_and_404() -> None:
    server = create_health_server(host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for _ in range(3):
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:  # noqa: S310
                assert resp.status == 200
                data = json.loads(resp.read().decode("utf-8"))
                assert data["status"] == "ok"
                assert data["service"] == "darui-updater"
                assert data["version"] == __version__

        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/unknown", timeout=3)  # noqa: S310
        assert exc_info.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_cli_health_serve_parser_defaults() -> None:
    parser = _build_parser()
    args = parser.parse_args(["health-serve"])
    assert args.command == "health-serve"
    assert args.host == "127.0.0.1"
    assert args.port == 8080
