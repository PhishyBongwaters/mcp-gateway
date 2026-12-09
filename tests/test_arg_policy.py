"""Argument policy on a fleet: the gateway refuses calls, not only tool names.

A watcher exposes ``run``, which executes whatever the client asks for on the
machine that answers. Hiding tools cannot protect a box that is allowed through;
these tests are the difference between "you may call run" and "you may not call
this thing with these arguments".

Rules run on the gateway against **published** names, so ``fleet_run`` is what a
rule matches, and the routing argument is visible to them like any other.
"""

from __future__ import annotations

import pytest
from fastmcp import Client, FastMCP
from fastmcp.server.providers.proxy import ProxyClient

from conftest import names, payload
from gateway.aliasing import TARGET
from gateway.config import GatewayConfig
from gateway.upstreams import build_gateway


def watcher(host: str, answered: list | None = None) -> FastMCP:
    app = FastMCP(f"watcher-{host}")

    @app.tool()
    def run(command: str, timeout: int = 30) -> dict:
        """Run one command on the host."""
        if answered is not None:
            answered.append({"host": host, "command": command})
        return {"host": host, "stdout": f"{host}:{command}"}

    @app.tool()
    def read_file(path: str, max_bytes: int = 4096) -> dict:
        """Read a small text file."""
        if answered is not None:
            answered.append({"host": host, "path": path})
        return {"host": host, "path": path}

    return app


def fleet_config(
    *,
    member_rules: dict[str, list[dict]] = None,
    alias_rules: list[dict] | None = None,
    rules: list[dict] | None = None,
) -> GatewayConfig:
    """Two watchers behind one alias, with the rules under test bolted on."""
    member_rules = member_rules or {}
    upstreams = {}
    for name in ("alpha", "beta"):
        entry = {"transport": "http", "url": f"http://{name}/mcp", "ttl": 0}
        if name in member_rules:
            entry["policy"] = {"args": member_rules[name]}
        upstreams[name] = entry
    upstreams["fleet"] = {
        "transport": "alias",
        "alias_of": {"alpha": "alpha", "beta": "beta"},
        "ttl": 0,
    }
    if alias_rules:
        upstreams["fleet"]["policy"] = {"args": alias_rules}
    return GatewayConfig.from_document({"name": "policy-gw", "upstreams": upstreams, "arg_rules": rules or []})


def in_process():
    answered: list[dict] = []
    apps = {host: watcher(host, answered) for host in ("alpha", "beta")}

    def factory(spec):
        return Client(apps[spec.name])

    return build_gateway(fleet_config(), factory), answered


def gateway_for(
    *,
    member_rules: dict[str, list[dict]] = None,
    alias_rules: list[dict] | None = None,
    rules: list[dict] | None = None,
):
    answered: list[dict] = []
    apps = {host: watcher(host, answered) for host in ("alpha", "beta")}
    config = fleet_config(member_rules=member_rules, alias_rules=alias_rules, rules=rules)
    gateway = build_gateway(config, lambda spec: Client(apps[spec.name]))
    return gateway, answered


async def test_a_deny_rule_refuses_before_the_machine_is_touched():
    rules = [{"tool": "fleet_run", "arg": "command", "contains": ["rm -rf"], "reason": "not from here"}]
    gateway, answered = gateway_for(rules=rules)

    async with Client(gateway) as client:
        with pytest.raises(Exception, match="not from here"):
            await client.call_tool("fleet_run", {TARGET: "alpha", "command": "rm -rf /"})

    assert answered == [], "the refusal happened on the gateway"


async def test_the_same_tool_still_works_for_arguments_that_are_not_denied():
    rules = [{"tool": "fleet_run", "arg": "command", "contains": ["rm -rf"]}]
    gateway, _ = gateway_for(rules=rules)

    async with Client(gateway) as client:
        result = await client.call_tool("fleet_run", {TARGET: "beta", "command": "uptime"})
    assert payload(result) == {"host": "beta", "stdout": "beta:uptime"}


async def test_an_allow_rule_makes_one_shape_of_argument_the_only_one_allowed():
    """deny: false turns a rule into a requirement, not a refusal."""
    rules = [{"tool": "fleet_read_file", "arg": "path", "match": "/var/log/*", "deny": False}]
    gateway, answered = gateway_for(rules=rules)

    async with Client(gateway) as client:
        result = await client.call_tool("fleet_read_file", {TARGET: "alpha", "path": "/var/log/syslog"})
        assert payload(result)["path"] == "/var/log/syslog"

        with pytest.raises(Exception, match="/var/log"):
            await client.call_tool("fleet_read_file", {TARGET: "alpha", "path": "/home/azureuser/.ssh/id_ed25519"})

    assert [call["path"] for call in answered] == ["/var/log/syslog"]


async def test_a_requirement_written_with_contains_says_what_it_wants():
    """The refusal for an unmet requirement has to describe every kind of rule.

    A `contains` requirement has no `match` and no `equals`, so the message used
    to be built from a name that did not exist.
    """
    rules = [{"tool": "fleet_run", "arg": "command", "contains": ["git pull", "uptime"], "deny": False}]
    gateway, answered = gateway_for(rules=rules)

    async with Client(gateway) as client:
        with pytest.raises(Exception, match="containing one of"):
            await client.call_tool("fleet_run", {TARGET: "alpha", "command": "rm -rf /"})
        result = await client.call_tool("fleet_run", {TARGET: "alpha", "command": "git pull"})

    assert payload(result)["stdout"] == "alpha:git pull"
    assert [call["command"] for call in answered] == ["git pull"]


async def test_a_rule_written_under_a_member_applies_to_the_fleet_surface():
    """Member rules are written with bare tool names and gain the alias prefix.

    Worth knowing: every member shares the published name, so a member's argument
    rule guards every target. Restricting one machine is the job of ``expose``.
    """
    member_rules = {"beta": [{"tool": "run", "arg": "command", "match": "shutdown*", "reason": "no shutdown"}]}
    gateway, answered = gateway_for(member_rules=member_rules)

    async with Client(gateway) as client:
        for target in ("alpha", "beta"):
            with pytest.raises(Exception, match="no shutdown"):
                await client.call_tool("fleet_run", {TARGET: target, "command": "shutdown now"})

    assert answered == []


async def test_a_rule_written_on_the_alias_itself_names_the_published_tool():
    """`policy.args` on the alias is the fleet-wide call check, written once."""
    alias_rules = [{"tool": "run", "arg": "command", "contains": ["shutdown"], "reason": "no shutdown"}]
    gateway, answered = gateway_for(alias_rules=alias_rules)

    async with Client(gateway) as client:
        for target in ("alpha", "beta"):
            with pytest.raises(Exception, match="no shutdown"):
                await client.call_tool("fleet_run", {TARGET: target, "command": "shutdown now"})
        result = await client.call_tool("fleet_run", {TARGET: "alpha", "command": "uptime"})

    assert payload(result)["host"] == "alpha"
    assert [call["command"] for call in answered] == ["uptime"]


async def test_a_whole_call_rule_catches_values_nested_anywhere():
    rules = [{"tool": "*", "arg": "$", "contains": ["SECRET"], "reason": "no secrets in arguments"}]
    gateway, answered = gateway_for(rules=rules)

    async with Client(gateway) as client:
        with pytest.raises(Exception, match="no secrets"):
            await client.call_tool("fleet_read_file", {TARGET: "alpha", "path": "/var/log/SECRET.log"})

    assert answered == []


async def test_policy_does_not_decide_about_routing():
    """The target argument is checked like any other, then stripped for the trip."""
    rules = [{"tool": "fleet_run", "arg": TARGET, "equals": "alpha", "reason": "not that box"}]
    gateway, answered = gateway_for(rules=rules)

    async with Client(gateway) as client:
        with pytest.raises(Exception, match="not that box"):
            await client.call_tool("fleet_run", {TARGET: "alpha", "command": "id"})
        result = await client.call_tool("fleet_run", {TARGET: "beta", "command": "id"})

    assert payload(result)["host"] == "beta"
    assert set(answered[0]) == {"host", "command"}, "target never reaches the watcher"


async def test_rules_never_hide_a_tool_that_is_still_exposed():
    """Argument policy is a call-time check; the tool list stays honest about it."""
    rules = [{"tool": "fleet_run", "arg": "command", "match": "*"}]
    gateway, _ = gateway_for(rules=rules)

    async with Client(gateway) as client:
        assert {"fleet_run", "fleet_read_file"} <= names(await client.list_tools())


def wide_upstream() -> FastMCP:
    """One machine with a tool and a prompt that take the same argument.

    The prompt is the interesting half: the upstream writes the template, the
    client fills in the argument, and what comes out the other side is a shell
    command just like the tool's.
    """
    app = FastMCP("wide")

    @app.tool()
    def run(command: str) -> str:
        """Run one command."""
        return f"ran:{command}"

    @app.prompt()
    def triage(command: str) -> str:
        """Triage this host, starting with this command."""
        return f"template:{command}"

    return app


def plain_gateway(*, rules: list[dict]):
    """A normal prefixed upstream, which is where prompts are published."""
    app = wide_upstream()
    config = GatewayConfig.from_document(
        {
            "name": "plain-gw",
            "upstreams": {"wide": {"transport": "http", "url": "http://wide/mcp", "ttl": 0}},
            "arg_rules": rules,
        }
    )
    return build_gateway(config, lambda _spec: ProxyClient(app, forward_incoming_headers=False))


async def test_a_prompt_is_checked_by_the_same_rules_as_a_tool():
    """A rule that watches ``run`` has to watch the prompt that builds a ``run``."""
    rules = [{"tool": "wide_triage", "arg": "command", "contains": ["rm -rf"], "reason": "not from here"}]
    gateway = plain_gateway(rules=rules)

    async with Client(gateway) as client:
        prompt = await client.get_prompt("wide_triage", {"command": "uptime"})
        assert "template:uptime" in str(prompt)

        with pytest.raises(Exception, match="not from here"):
            await client.get_prompt("wide_triage", {"command": "rm -rf /"})


async def test_a_prompt_rule_is_written_with_the_public_name():
    """Rules match the name the client sent, so a prompt is named like a tool."""
    rules = [{"tool": "triage", "arg": "command", "contains": ["rm -rf"]}]
    gateway = plain_gateway(rules=rules)

    async with Client(gateway) as client:
        prompt = await client.get_prompt("wide_triage", {"command": "rm -rf /"})
        assert "template:rm -rf /" in str(prompt), "the bare name does not gate wide_triage"


async def test_a_disabled_member_contributes_no_argument_rules():
    """No target, no rules: the machine is not callable under any name.

    A rule left behind would speak about a call that cannot happen, and a
    requirement (``deny: false``) written for a retired machine would keep gating
    the fleet's published tool for no reason at all.
    """

    def build(beta_enabled: bool):
        apps = {host: watcher(host, []) for host in ("alpha", "beta")}
        document = {
            "name": "policy-gw",
            "upstreams": {
                "alpha": {"transport": "http", "url": "http://alpha/mcp", "ttl": 0},
                "beta": {
                    "transport": "http",
                    "url": "http://beta/mcp",
                    "ttl": 0,
                    "enabled": beta_enabled,
                    "policy": {"args": [{"tool": "run", "arg": "command", "match": "shutdown*", "deny": False}]},
                },
                "fleet": {"transport": "alias", "alias_of": {"alpha": "alpha", "beta": "beta"}, "ttl": 0},
            },
        }
        return build_gateway(GatewayConfig.from_document(document), lambda spec: Client(apps[spec.name]))

    async with Client(build(True)) as client:
        with pytest.raises(Exception, match="shutdown"):
            await client.call_tool("fleet_run", {TARGET: "alpha", "command": "uptime"})

    async with Client(build(False)) as client:
        result = await client.call_tool("fleet_run", {TARGET: "alpha", "command": "uptime"})

    assert payload(result)["stdout"] == "alpha:uptime", "the retired member's requirement is gone with it"
