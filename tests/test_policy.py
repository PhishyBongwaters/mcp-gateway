from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from fastmcp import FastMCP
from fastmcp.server.providers.proxy import ProxyClient

from conftest import names, payload
from gateway.config import PolicySpec, UpstreamSpec
from gateway.policy import PolicyTransform, ToolPolicy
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


# --------------------------------------------------------------------------- #
# the policy is about the upstream, not only about its tools
# --------------------------------------------------------------------------- #


def guarded_upstream() -> FastMCP:
    """One machine publishing all four surfaces: a tool, a prompt, a file, a pattern."""
    inner = FastMCP("wide")

    @inner.tool
    def run(command: str) -> str:
        return f"ran:{command}"

    @inner.tool
    def shred(path: str) -> str:
        return f"gone:{path}"

    @inner.prompt
    def triage(kind: str) -> str:
        return f"triage {kind}"

    @inner.resource("notes://one")
    def note() -> str:
        return "the one"

    @inner.resource("files://{path}")
    def file(path: str) -> str:
        return f"file {path}"

    return inner


async def advertised(gateway: FastMCP) -> tuple[set[str], set[str], set[str], set[str]]:
    """Everything one gateway would show a client, split by surface."""
    return (
        names(await gateway.list_tools()),
        {prompt.name for prompt in await gateway.list_prompts()},
        {resource.uri for resource in await gateway.list_resources()},
        {template.uri_template for template in await gateway.list_resource_templates()},
    )


async def test_a_policy_written_for_tools_gates_the_other_three_surfaces_too():
    """A deny-by-default upstream hides its prompts and files as well as its tools.

    ``default: deny, allow: [run]`` means "this machine offers run", not "offers
    run, plus its prompts and files, which happen to live on the same box".
    """
    gateway = gateway_in_front_of(guarded_upstream(), "wide", default="deny", allow=["run"])

    tools, prompts, resources, templates = await advertised(gateway)
    assert tools == {"wide_run"}
    assert prompts == set()
    assert resources == set()
    assert templates == set()


async def test_an_allowlist_may_name_a_uri_as_well_as_a_tool():
    open_wide = gateway_in_front_of(guarded_upstream(), "wide")
    _, _, readable, _ = await advertised(open_wide)
    assert readable  # the URI the gateway publishes for it, prefix included, whatever that is

    gateway = gateway_in_front_of(guarded_upstream(), "wide", default="deny", allow=["run", "notes://*"])
    tools, prompts, resources, templates = await advertised(gateway)
    assert tools == {"wide_run"}
    assert resources == readable
    assert prompts == set()
    assert templates == set()
    assert "the one" in (await gateway.read_resource(next(iter(resources)))).contents[0].content


async def test_a_gated_prompt_cannot_be_reached_by_name_either():
    """Hiding a prompt from ``prompts/list`` while leaving it readable is theatre."""
    gateway = gateway_in_front_of(guarded_upstream(), "wide", default="deny", allow=["run"])
    assert await gateway.get_prompt("wide_triage") is None


async def test_a_denied_resource_is_absent_and_unreadable():
    open_wide = gateway_in_front_of(guarded_upstream(), "wide")
    [note_uri] = [resource.uri for resource in await open_wide.list_resources()]

    gateway = gateway_in_front_of(guarded_upstream(), "wide", default="allow", deny=["notes://*", "files://*"])
    assert [resource.uri for resource in await gateway.list_resources()] == []
    assert [template.uri_template for template in await gateway.list_resource_templates()] == []

    with pytest.raises(Exception, match="[Uu]nknown resource|not found"):
        await gateway.read_resource(note_uri)


def test_patterns_are_case_sensitive_wherever_the_gateway_runs():
    """A pattern that differs from a name only in case does not match it.

    ``fnmatch.fnmatch`` folds case through ``normcase`` on Windows, so the same
    config would mean different things on the two platforms this gateway gets run
    from -- the wrong property for a rule whose whole job is naming what is
    reachable. A ``deny`` written with the wrong case is inert, not effective.
    """
    assert not ToolPolicy(default="deny", allow=("Run",)).exposes("run")
    assert ToolPolicy(default="allow", deny=("SECRET_*",)).exposes("secret_internal")


async def test_hiding_prompts_is_reported_once(caplog):
    """``default: deny`` covering a machine's files is right, and worth one warning."""
    policy = PolicyTransform(ToolPolicy(default="deny", allow=("run",)))
    hidden = [SimpleNamespace(name="triage"), SimpleNamespace(name="brief")]

    with caplog.at_level(logging.WARNING, logger="gateway.policy"):
        assert policy._visible("prompts", hidden, lambda item: item.name) == []
        assert policy._visible("prompts", hidden, lambda item: item.name) == []

    assert caplog.text.count("hid these prompts") == 1
    assert "brief, triage" in caplog.text
