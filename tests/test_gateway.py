"""End-to-end: a gateway config pointing at a live HTTP upstream and a live stdio subprocess."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from conftest import names, payload
from fastmcp import FastMCP
from fastmcp.utilities.tests import find_available_port

from gateway.config import GatewayConfig, PolicySpec, UpstreamSpec
from gateway.upstreams import build_gateway

REPO = Path(__file__).resolve().parents[1]


def echo_server() -> FastMCP:
    echo = FastMCP("echo")

    @echo.tool
    def say(text: str) -> str:
        return text

    @echo.tool
    def reverse(text: str) -> str:
        return text[::-1]

    return echo


def serve_http(app) -> tuple[int, threading.Thread]:
    """Real uvicorn on a real socket, so the gateway's HTTP client is really tested."""
    port = find_available_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    )
    thread = threading.Thread(target=server.run, name="echo-http", daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started:
        if not thread.is_alive() or time.time() > deadline:
            raise RuntimeError("upstream HTTP server never started")
        time.sleep(0.05)
    return port, thread


@pytest.fixture
async def gateway():
    port, _thread = serve_http(echo_server().http_app(path="/mcp"))
    config = GatewayConfig(
        cache_ttl=None,
        upstreams={
            "echo": UpstreamSpec(
                name="echo",
                transport="http",
                url=f"http://127.0.0.1:{port}/mcp",
                policy=PolicySpec(default="allow", deny=["rev*"]),
            ),
            "calc": UpstreamSpec(
                name="calc",
                transport="stdio",
                command=sys.executable,
                args=[str(REPO / "examples" / "calc_server.py")],
                policy=PolicySpec(default="deny", allow=["add"]),
            ),
        },
    )
    yield build_gateway(config)


async def test_both_transports_appear_under_one_endpoint(gateway):
    assert names(await gateway.list_tools()) == {"echo_say", "calc_add"}


async def test_http_call_routes_to_the_http_upstream(gateway):
    assert payload(await gateway.call_tool("echo_say", {"text": "hi"})) == "hi"


async def test_stdio_call_routes_to_the_subprocess(gateway):
    assert payload(await gateway.call_tool("calc_add", {"a": 40, "b": 2})) == 42


async def test_denied_tools_are_blocked_on_both_transports(gateway):
    for hidden in ("echo_reverse", "calc_secret_internal"):
        with pytest.raises(Exception) as excinfo:
            await gateway.call_tool(hidden, {"text": "x", "note": "x"})
        assert "unknown tool" in str(excinfo.value).lower()


def test_the_shipped_config_file_parses():
    """gateway.yaml is the thing people actually edit; keep it valid."""
    from gateway.config import load_config

    config = load_config(REPO / "gateway.yaml")
    assert set(config.upstreams) == {"calc", "echo"}
    assert config.upstreams["calc"].policy.allow == ("add",)
    assert config.upstreams["echo"].policy.deny == ("rev*",)
