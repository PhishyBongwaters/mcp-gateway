"""End-to-end: a gateway config pointing at a live HTTP upstream and a live stdio subprocess."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastmcp import FastMCP
from fastmcp.utilities.tests import find_available_port

from conftest import names, payload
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
        name="test-gateway",
        upstreams={
            "echo": UpstreamSpec(
                name="echo",
                transport="http",
                url=f"http://127.0.0.1:{port}/mcp",
                policy=PolicySpec(default="allow", deny=["rev*"]),
                ttl=None,
            ),
            "calc": UpstreamSpec(
                name="calc",
                transport="stdio",
                command=sys.executable,
                args=[str(REPO / "examples" / "calc_server.py")],
                policy=PolicySpec(default="deny", allow=["add"]),
                ttl=None,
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
    assert config.upstreams["calc"].policy.allow == ["add"]
    assert config.upstreams["echo"].policy.deny == ["rev*"]
    assert config.upstreams["calc"].ttl == 60
    assert [(rule.tool, rule.arg) for rule in config.upstreams["calc"].policy.args] == [("add", "a")]
    assert [rule.tool for rule in config.arg_rules] == ["echo_say"]
    assert (config.listen_host, config.listen_port) == ("127.0.0.1", 8000)


def test_the_fleet_example_config_is_valid():
    """examples/gateway.fleet.yaml is copy-paste material; it has to load."""
    from gateway.config import load_config

    config = load_config(REPO / "examples" / "gateway.fleet.yaml")
    fleet = config.upstreams["watchers"]
    assert fleet.transport == "alias"
    assert sorted(fleet.targets) == ["1070d", "debian", "god"]
    assert fleet.expose["debian"] == ["read_file", "file_*", "system_snapshot", "git_status", "log_search", "ping"]
    assert fleet.default_target is None, "every call has to name a machine"
    assert fleet.own_namespace == ("watcher_god",)
    for member in fleet.members:
        assert config.upstreams[member].policy.default == "deny"
    assert [rule.tool for rule in config.arg_rules if rule.tool == "watchers_run"]


def test_auth_token_wires_a_static_verifier():
    config = GatewayConfig(name="gw", auth_token="s3cret-test")
    server = build_gateway(config)
    assert server.auth is not None


def test_no_auth_token_leaves_server_open():
    server = build_gateway(GatewayConfig(name="gw"))
    assert server.auth is None
