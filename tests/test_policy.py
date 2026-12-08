from __future__ import annotations

import pytest
from fastmcp import FastMCP
from fastmcp.server.providers.proxy import ProxyClient

from conftest import names, payload
from gateway.config import PolicySpec, UpstreamSpec
from gateway.policy import ToolPolicy
from gateway.upstreams import register_upstream


def test_deny_wins_over_default_allow():
    policy = ToolPolicy(default="allow", deny=("secret_*",))
    assert policy.exposes("add")
    assert not policy.exposes("secret_internal")


def test_default_deny_requires_an_allow_match():
    policy = ToolPolicy(default="deny", allow=("add", "mult*"))
    assert policy.exposes("add")
    assert policy.exposes("multiply")
    assert not policy.exposes("divide")


def test_deny_beats_a_matching_allow():
    policy = ToolPolicy(default="deny", allow=("*",), deny=("delete_*",))
    assert policy.exposes("read_file")
    assert not policy.exposes("delete_repo")


def gateway_in_front_of(inner: FastMCP, upstream: str, **policy_kwargs) -> FastMCP:
    """One gateway, one in-process upstream, policy applied by the real code path."""
    gateway = FastMCP("gw")
    spec = UpstreamSpec(
        name=upstream,
        transport="http",
        url="http://127.0.0.1:1/mcp",
        policy=PolicySpec(**policy_kwargs),
        ttl=None,
    )
    register_upstream(
        gateway,
        spec,
        factory=lambda _spec: ProxyClient(inner, forward_incoming_headers=False),
    )
    return gateway


def calc_upstream() -> FastMCP:
    inner = FastMCP("calc")

    @inner.tool
    def add(a: int, b: int) -> int:
        return a + b

    @inner.tool
    def secret_internal(note: str) -> str:
        return f"internal:{note}"

    return inner


async def test_hidden_tools_are_absent_and_uncallable():
    inner = calc_upstream()
    gateway = gateway_in_front_of(inner, "calc", default="deny", allow=["add"])

    assert names(await inner.list_tools()) == {"add", "secret_internal"}
    assert names(await gateway.list_tools()) == {"calc_add"}

    assert payload(await gateway.call_tool("calc_add", {"a": 2, "b": 3})) == 5

    with pytest.raises(Exception) as excinfo:
        await gateway.call_tool("calc_secret_internal", {"note": "x"})
    assert "unknown tool" in str(excinfo.value).lower()


async def test_default_allow_exposes_everything_it_does_not_deny():
    gateway = gateway_in_front_of(calc_upstream(), "calc", default="allow", deny=["nope_*"])
    assert names(await gateway.list_tools()) == {"calc_add", "calc_secret_internal"}


async def test_a_down_upstream_does_not_take_the_gateway_down():
    """One dead backend costs you its tools, not the whole endpoint."""
    gateway = FastMCP("gw")
    register_upstream(
        gateway,
        UpstreamSpec(name="dead", transport="http", url="http://127.0.0.1:1/mcp", ttl=None),
        factory=lambda _spec: ProxyClient("http://127.0.0.1:1/mcp", forward_incoming_headers=False),
    )
    register_upstream(
        gateway,
        UpstreamSpec(name="calc", transport="http", url="http://unused", ttl=None),
        factory=lambda _spec: ProxyClient(calc_upstream(), forward_incoming_headers=False),
    )

    assert names(await gateway.list_tools()) == {"calc_add", "calc_secret_internal"}


async def test_namespacing_is_what_routes_the_call():
    """Two upstreams both advertising `ping`; the prefix picks the backend."""
    left, right = FastMCP("left"), FastMCP("right")

    @left.tool
    def ping() -> str:
        return "left"

    @right.tool
    def ping() -> str:  # noqa: F811 - same tool name, different app: that is the point
        return "right"

    gateway = FastMCP("gw")
    for name, app in (("l", left), ("r", right)):
        register_upstream(
            gateway,
            UpstreamSpec(name=name, transport="http", url="http://unused", ttl=None),
            factory=lambda spec, app=app: ProxyClient(app, forward_incoming_headers=False),
        )

    assert names(await gateway.list_tools()) == {"l_ping", "r_ping"}
    assert payload(await gateway.call_tool("l_ping", {})) == "left"
    assert payload(await gateway.call_tool("r_ping", {})) == "right"
