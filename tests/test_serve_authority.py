"""Replay Tailscale Serve's Unix socket proxy and check both layers of MCP."""

from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from scopeloop.shared.queue import Bench
from scopeloop.shared.web import make_app


@pytest.fixture
def proxy(tmp_path):
    bench = Bench(tmp_path, "user@example.com", SimpleNamespace(registry={}))
    with TestClient(
        make_app(bench, "bench.example"),
        base_url="http://localhost",
        headers={"Tailscale-User-Login": "user@example.com"},
    ) as client:
        yield client


def test_private_proxy(proxy):
    headers = {"X-Forwarded-Host": "bench.example", "Origin": "https://bench.example"}
    assert proxy.get("/status", headers=headers).status_code == 200
    reply = proxy.post(
        "/mcp",
        headers={**headers, "Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert reply.status_code == 200
    assert len(reply.json()["result"]["tools"]) == 5


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Forwarded-Host": "wrong.example"},
        {"X-Forwarded-Host": "bench.example", "Host": "wrong.example"},
        {"X-Forwarded-Host": "bench.example", "Origin": "https://wrong.example"},
        {"X-Forwarded-Host": "bench.example, wrong.example"},
        [("X-Forwarded-Host", "bench.example"), ("X-Forwarded-Host", "bench.example")],
    ],
)
def test_bad_proxy_authority(proxy, headers):
    assert proxy.get("/status", headers=headers).status_code == 403
