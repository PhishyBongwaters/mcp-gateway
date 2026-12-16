"""Aliased fleets: one tool surface, several machines, target by argument.

The fleet is three instances of the same upstream, which is exactly what makes
this worth building: prefixed, that is three times the tool list and a
human-named guess at which host a call reaches.

Every member here is an in-process ``FastMCP`` app, so the test exercises
routing and merging rather than transports; :func:`build_gateway`'s ``factory``
seam is what makes that possible.
"""

from __future__ import annotations

import logging
import socket
import time

import pytest
from fastmcp import Client, FastMCP

from conftest import names, payload
from gateway import upstreams
from gateway.aliasing import TARGET
from gateway.config import ConfigError, GatewayConfig, UpstreamSpec
from gateway.upstreams import build_gateway


def watcher(
    host: str,
    *,
    without: tuple[str, ...] = (),
    seeding: int = 3,
    answered: list | None = None,
):
    """Stand in for one watcher-mcp instance, tagged with the host that answered."""
    app = FastMCP(f"watcher-{host}")

    if "ping" not in without:

        @app.tool()
        def ping() -> dict:
            """Health check."""
            return {"host": host}

    if "run" not in without:

        @app.tool()
        def run(command: str, timeout: int = 30) -> dict:
            """Run one command on the host."""
            if answered is not None:
                answered.append({"host": host, "command": command, "timeout": timeout})
            return {"host": host, "exit_code": 0, "stdout": f"{host}:{command}"}

    if "read_text" not in without:

        @app.tool()
        def read_text(path: str, max_bytes: int = 4096) -> dict:
            """Read a small text file."""
            return {"host": host, "path": path}

    if "shell_start" not in without:

        @app.tool()
        def shell_start(command: str) -> dict:
            """Open an interactive shell."""
            return {"host": host, "shell_id": "s1"}

    if "torrent_status" not in without:

        @app.tool()
        def torrent_status() -> dict:
            """Torrent statistics."""
            return {"host": host, "seeding": seeding}

    return app


def fleet_document(members: list[str], policies: dict | None = None, **alias_kwargs) -> dict:
    """A gateway whose only upstream is an aliased fleet."""
    policies = policies or {}
    upstreams = {
        name: {"transport": "http", "url": f"http://{name}/mcp", "ttl": 0, **policies.get(name, {})}
        for name in members
    }
    upstreams["fleet"] = {
        "transport": "alias",
        "alias_of": {name: name for name in members},
        "ttl": 0,
        **alias_kwargs,
    }
    return {"name": "fleet-gw", "upstreams": upstreams}


def in_process(apps: dict[str, FastMCP]):
    """Serve the fleet in-process: this test is about routing, not transport."""

    def factory(spec: UpstreamSpec):
        return Client(apps[spec.name])

    return factory


def build(members: list[str], apps: dict[str, FastMCP], **alias_kwargs):
    return build_gateway(GatewayConfig.from_document(fleet_document(members, **alias_kwargs)), in_process(apps))


def schema_of(tools, name: str) -> dict:
    return next(tool for tool in tools if tool.name == name).input_schema


@pytest.fixture
def black_hole():
    """A port that accepts the connection and then never replies."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        yield listener.getsockname()[1]
    finally:
        listener.close()


async def test_the_fleet_appears_as_one_tool_per_upstream_tool():
    apps = {host: watcher(host) for host in ("alpha", "beta", "gamma")}
    gateway = build(["alpha", "beta", "gamma"], apps)

    async with Client(gateway) as client:
        tools = await client.list_tools()
        assert names(tools) == {
            "fleet_ping",
            "fleet_read_text",
            "fleet_run",
            "fleet_shell_start",
            "fleet_torrent_status",
        }

        run = schema_of(tools, "fleet_run")
        assert set(run["properties"]) == {TARGET, "command", "timeout"}
        assert run["properties"][TARGET]["enum"] == ["alpha", "beta", "gamma"]
        assert TARGET in run["required"]
        assert "alpha, beta, gamma" in next(t for t in tools if t.name == "fleet_run").description


async def test_the_target_picks_the_machine_and_never_reaches_it():
    answered: list[dict] = []
    apps = {host: watcher(host, answered=answered) for host in ("alpha", "beta")}
    gateway = build(["alpha", "beta"], apps)

    async with Client(gateway) as client:
        result = await client.call_tool("fleet_run", {TARGET: "beta", "command": "uptime"})

    assert payload(result) == {"host": "beta", "exit_code": 0, "stdout": "beta:uptime"}
    assert answered == [{"host": "beta", "command": "uptime", "timeout": 30}], (
        "only beta was touched, with the original arguments"
    )


async def test_each_target_can_see_a_different_set():
    """A hardened or half-upgraded machine can expose less without changing the surface."""
    apps = {host: watcher(host) for host in ("alpha", "beta")}
    gateway = build(["alpha", "beta"], apps, expose={"alpha": ["ping", "run"], "beta": ["ping"]})

    async with Client(gateway) as client:
        tools = await client.list_tools()

    assert schema_of(tools, "fleet_ping")["properties"][TARGET]["enum"] == ["alpha", "beta"]
    assert schema_of(tools, "fleet_run")["properties"][TARGET]["enum"] == ["alpha"]
    assert "fleet_shell_start" not in names(tools), "no target exposes it, so the tool is absent entirely"


async def test_an_unroutable_target_names_the_ones_that_exist():
    apps = {host: watcher(host) for host in ("alpha", "beta")}
    gateway = build(["alpha", "beta"], apps)

    async with Client(gateway) as client:
        with pytest.raises(Exception, match="alpha"):
            await client.call_tool("fleet_run", {TARGET: "delta", "command": "id"})


async def test_a_default_target_makes_the_argument_optional_and_says_so():
    apps = {host: watcher(host) for host in ("alpha", "beta")}
    gateway = build(["alpha", "beta"], apps, default_target="alpha")

    async with Client(gateway) as client:
        tools = await client.list_tools()
        assert TARGET not in schema_of(tools, "fleet_run")["required"]
        assert "Omit to use alpha" in schema_of(tools, "fleet_run")["properties"][TARGET]["description"]

        result = await client.call_tool("fleet_run", {"command": "id"})
    assert payload(result)["host"] == "alpha"


async def test_members_stay_behind_the_alias_unless_asked_for():
    apps = {host: watcher(host) for host in ("alpha", "beta")}
    gateway = build(["alpha", "beta"], apps, own_namespace=["beta"])

    async with Client(gateway) as client:
        exposed = names(await client.list_tools())

    assert "beta_run" in exposed, "own_namespace keeps the direct surface for power use"
    assert "alpha_run" not in exposed
    assert "fleet_run" in exposed


async def test_one_dead_watcher_narrows_the_enum_instead_of_breaking_the_endpoint():
    apps = {host: watcher(host) for host in ("alpha", "beta")}

    def factory(spec: UpstreamSpec):
        if spec.name == "gamma":
            raise ConnectionError("no route to host")
        return Client(apps[spec.name])

    gateway = build_gateway(GatewayConfig.from_document(fleet_document(["alpha", "beta", "gamma"])), factory)

    async with Client(gateway) as client:
        tools = await client.list_tools()
        assert schema_of(tools, "fleet_run")["properties"][TARGET]["enum"] == ["alpha", "beta"]
        result = await client.call_tool("fleet_run", {TARGET: "alpha", "command": "id"})
    assert payload(result)["host"] == "alpha"


async def test_a_member_that_hangs_is_cut_off_rather_than_holding_the_fleet_open(black_hole):
    """`timeout` on the alias bounds each member's read, connect included.

    A sleeping machine's tailnet address accepts the TCP connection and then says
    nothing, which is the case that would otherwise stall every tool listing and
    every call, since calls resolve through the same merged view.
    """
    apps = {host: watcher(host) for host in ("alpha", "beta")}
    document = fleet_document(["alpha", "beta", "ghost"], timeout=0.5)
    document["upstreams"]["ghost"]["url"] = f"http://127.0.0.1:{black_hole}/mcp"

    def factory(spec: UpstreamSpec):
        return Client(apps[spec.name]) if spec.name in apps else Client(spec.url)

    gateway = build_gateway(GatewayConfig.from_document(document), factory)

    started = time.monotonic()
    async with Client(gateway) as client:
        tools = await client.list_tools()
    elapsed = time.monotonic() - started

    assert elapsed < 5, f"the silent member decided how long the listing took ({elapsed:.1f}s)"
    assert schema_of(tools, "fleet_run")["properties"][TARGET]["enum"] == ["alpha", "beta"]


async def test_a_member_whose_tool_disappeared_keeps_the_other_targets():
    apps = {
        "alpha": watcher("alpha"),
        "beta": watcher("beta", without=("torrent_status",)),
    }
    gateway = build(["alpha", "beta"], apps)

    async with Client(gateway) as client:
        tools = await client.list_tools()
        assert schema_of(tools, "fleet_torrent_status")["properties"][TARGET]["enum"] == ["alpha"]
        assert schema_of(tools, "fleet_run")["properties"][TARGET]["enum"] == ["alpha", "beta"]

        result = await client.call_tool("fleet_torrent_status", {TARGET: "alpha"})
    assert payload(result) == {"host": "alpha", "seeding": 3}


async def test_fleet_drift_in_input_schema_is_logged_rather_than_silently_merged(caplog):
    apps = {
        "alpha": watcher("alpha", seeding=3),
        "beta": watcher("beta", seeding=0),
    }

    def factory(spec: UpstreamSpec):
        if spec.name == "beta":
            # Same tool name, different input schema: the classic rollout skew.
            skewed = FastMCP("watcher-beta")

            @skewed.tool()
            def torrent_status(limit: int = 10) -> dict:
                """Torrent statistics."""
                return {"host": "beta", "seeding": 0, "limit": limit}

            return Client(skewed)
        return Client(apps[spec.name])

    gateway = build_gateway(GatewayConfig.from_document(fleet_document(["alpha", "beta"])), factory)

    with caplog.at_level(logging.WARNING, logger="gateway.aliasing"):
        tools = await gateway.list_tools()

    assert any("different schema" in record.message for record in caplog.records)
    assert "fleet_torrent_status" in {tool.name for tool in tools}


async def test_the_tools_command_reports_both_layers_of_hiding(capsys, monkeypatch):
    """`mcp-gateway tools` is how you see why a machine cannot see a tool."""
    from gateway import __main__ as cli

    apps = {host: watcher(host) for host in ("alpha", "beta")}
    monkeypatch.setattr(upstreams, "client_factory", in_process(apps))
    monkeypatch.setattr(cli, "client_factory", in_process(apps))
    config = GatewayConfig.from_document(
        fleet_document(["alpha", "beta"], expose={"beta": ["ping"]}, own_namespace=["alpha"])
    )

    assert await cli._print_tools(config) == 0
    out = capsys.readouterr().out

    assert "fleet_run" in out, "the fleet surface is what the client sees"
    assert "alpha: 5 advertised, 5 past policy, 5 reachable on target" in out
    assert "beta: 5 advertised, 5 past policy, 1 reachable on target" in out
    assert "hidden by expose: read_text, run, shell_start, torrent_status" in out
    assert "5 on its own namespace" in out, "an own_namespace member also publishes alpha_*"


async def test_a_member_denied_a_tool_is_not_a_target_for_it():
    """A member's ``policy`` caps the fleet, not only its own namespace.

    ``expose`` decides what a client may see; ``policy`` decides what a box may
    do. A read-only member has to stay read-only when the call arrives as
    ``fleet_run``, which means it cannot be offered as a target for it at all.
    """
    apps = {host: watcher(host) for host in ("alpha", "beta")}
    gateway = build_gateway(
        GatewayConfig.from_document(
            fleet_document(["alpha", "beta"], policies={"beta": {"policy": {"default": "deny", "allow": ["ping"]}}})
        ),
        in_process(apps),
    )

    async with Client(gateway) as client:
        run = next(tool for tool in await client.list_tools() if tool.name == "fleet_run")
        assert run.input_schema["properties"]["target"]["enum"] == ["alpha"]
        assert "Runs on: alpha." in run.description

        called = await client.call_tool("fleet_run", {"command": "id", "target": "alpha"})
        assert payload(called)["host"] == "alpha"
        with pytest.raises(Exception, match="cannot run on beta"):
            await client.call_tool("fleet_run", {"command": "id", "target": "beta"})
        assert payload(await client.call_tool("fleet_ping", {"target": "beta"}))["host"] == "beta"


async def test_a_member_denied_everything_contributes_no_fleet_targets():
    """Policy-off means off: the box drops out of every fleet tool's enum."""
    apps = {host: watcher(host) for host in ("alpha", "beta")}
    gateway = build_gateway(
        GatewayConfig.from_document(
            fleet_document(["alpha", "beta"], policies={"beta": {"policy": {"default": "deny", "allow": []}}})
        ),
        in_process(apps),
    )

    async with Client(gateway) as client:
        for tool in await client.list_tools():
            enum = tool.input_schema.get("properties", {}).get(TARGET, {}).get("enum", [])
            assert "beta" not in enum, f"{tool.name} still offers the denied member"


async def test_a_disabled_member_is_not_offered_as_a_target():
    """``enabled: false`` takes a machine out of rotation, fleet included.

    A member that is still offered as a ``target`` undoes the switch: the agent
    picks the machine that was just turned off and the call fails somewhere it
    looks like a transport problem. The enum is the contract, so the disabled
    name has to be gone from it.
    """
    apps = {host: watcher(host) for host in ("alpha", "beta")}
    document = fleet_document(["alpha", "beta"])
    document["upstreams"]["beta"]["enabled"] = False

    gateway = build_gateway(GatewayConfig.from_document(document), in_process(apps))

    async with Client(gateway) as client:
        tools = await client.list_tools()
        assert schema_of(tools, "fleet_run")["properties"][TARGET]["enum"] == ["alpha"]
        assert "beta_run" not in names(tools)
        with pytest.raises(Exception, match="beta"):
            await client.call_tool("fleet_run", {TARGET: "beta", "command": "id"})


async def test_a_fleet_with_no_enabled_members_is_a_config_error():
    """A fleet that can run nowhere should not start."""
    document = fleet_document(["alpha", "beta"])
    for name in ("alpha", "beta"):
        document["upstreams"][name]["enabled"] = False

    with pytest.raises(ConfigError, match="every member is disabled"):
        GatewayConfig.from_document(document)


async def test_ttl_zero_asks_the_fleet_again_instead_of_keeping_the_first_answer():
    """While a fleet is rolling out, its tool lists move.

    ``ttl: 0`` is how the operator says "do not keep me looking at the old
    answer". A ``0`` ttl read as "fresh for zero seconds" is never fresh; read as
    "no bound" it is a cache that never expires, which is the opposite request.
    """
    apps = {"beta": watcher("beta", without=("run",))}
    stage = {"without": ("run",)}

    def factory(spec: UpstreamSpec):
        if spec.name == "alpha":
            return Client(watcher("alpha", without=stage["without"]))
        return Client(apps[spec.name])

    gateway = build_gateway(GatewayConfig.from_document(fleet_document(["alpha", "beta"])), factory)

    async with Client(gateway) as client:
        assert "fleet_run" not in names(await client.list_tools())
        stage["without"] = ()
        tools = await client.list_tools()

    assert schema_of(tools, "fleet_run")["properties"][TARGET]["enum"] == ["alpha"]


async def test_a_positive_ttl_is_what_keeps_the_previous_answer():
    """The other half of ``ttl: 0``: with a ttl, the listing really is cached."""
    apps = {"beta": watcher("beta", without=("run",))}
    stage = {"without": ("run",)}

    def factory(spec: UpstreamSpec):
        if spec.name == "alpha":
            return Client(watcher("alpha", without=stage["without"]))
        return Client(apps[spec.name])

    document = fleet_document(["alpha", "beta"], ttl=300)
    gateway = build_gateway(GatewayConfig.from_document(document), factory)

    async with Client(gateway) as client:
        assert "fleet_run" not in names(await client.list_tools())
        stage["without"] = ()
        tools = await client.list_tools()

    assert "fleet_run" not in names(tools), "a 300s fleet ttl should not have re-asked"


async def test_expose_globs_are_case_sensitive_like_every_other_pattern():
    """``expose: {alpha: [Run]}`` speaks about a tool called ``Run``.

    ``fnmatch.fnmatch`` folds case through ``normcase`` on Windows, so the same
    fleet file would route differently depending on which machine read it.
    """
    apps = {host: watcher(host) for host in ("alpha", "beta")}
    gateway = build(["alpha", "beta"], apps, expose={"alpha": ["Run"], "beta": ["*"]})

    async with Client(gateway) as client:
        tools = await client.list_tools()

    assert schema_of(tools, "fleet_run")["properties"][TARGET]["enum"] == ["beta"]


def member_that_takes_target(host: str) -> FastMCP:
    """An upstream whose own tool already has an argument called ``target``."""
    app = FastMCP(f"member-{host}")

    @app.tool()
    def probe(target: str) -> dict:
        """Probe something, where the upstream picks the thing itself."""
        return {"host": host, "probe": target}

    return app


async def test_a_member_already_using_target_is_left_out_of_that_tool(caplog):
    """The fleet's routing argument belongs to the fleet.

    A member with its own ``target`` would have its validation replaced by the
    gateway's, or its value eaten before the upstream saw it, and an agent
    filling the field in could not tell which meaning applied. There is no
    honest merge, so that member's copy is dropped and said out loud once.
    """

    def alpha() -> FastMCP:
        app = watcher("alpha")

        @app.tool()
        def probe(query: str) -> dict:
            """Probe something."""
            return {"host": "alpha", "probe": query}

        return app

    apps = {"alpha": alpha, "beta": lambda: member_that_takes_target("beta")}
    gateway = build_gateway(
        GatewayConfig.from_document(fleet_document(["alpha", "beta"])),
        lambda spec: Client(apps[spec.name]()),
    )

    with caplog.at_level(logging.WARNING, logger="gateway.aliasing"):
        async with Client(gateway) as client:
            tools = await client.list_tools()
            result = await client.call_tool("fleet_probe", {TARGET: "alpha", "query": "dns"})

    assert schema_of(tools, "fleet_probe")["properties"][TARGET]["enum"] == ["alpha"], (
        "beta's copy of probe cannot join a fleet that routes by target"
    )
    assert "already takes a 'target'" in caplog.text
    assert payload(result) == {"host": "alpha", "probe": "dns"}


def test_alias_config_is_checked_before_anything_connects():
    base = {"alpha": {"transport": "http", "url": "http://x/mcp"}}
    alias = {"transport": "alias", "alias_of": {"alpha": "alpha"}}

    with pytest.raises(ConfigError, match="not.*defined"):
        GatewayConfig.from_document({"upstreams": {**base, "fleet": {"transport": "alias", "alias_of": {"nope": "n"}}}})

    with pytest.raises(ConfigError, match="expose names"):
        GatewayConfig.from_document({"upstreams": {**base, "fleet": {**alias, "expose": {"ghost": ["*"]}}}})

    with pytest.raises(ConfigError, match="nest"):
        GatewayConfig.from_document(
            {"upstreams": {**base, "fleet": alias, "wider": {"transport": "alias", "alias_of": {"fleet": "f"}}}}
        )

    with pytest.raises(ConfigError, match="would both publish"):
        GatewayConfig.from_document({"upstreams": {**base, "fleet": {**alias, "prefix": "alpha"}}})

    with pytest.raises(ConfigError, match="at least one member"):
        GatewayConfig.from_document({"upstreams": {**base, "fleet": {"transport": "alias"}}})


async def test_aggregate_calls_every_member_in_one_call_and_caches():
    """fleet_snapshot shape: one call, one entry per target, then cached."""
    apps = {host: watcher(host, seeding=index) for index, host in enumerate(("alpha", "beta", "gamma"))}
    gateway = build(["alpha", "beta", "gamma"], apps, aggregate={"fleet_status": "torrent_status"})

    async with Client(gateway) as client:
        assert "fleet_fleet_status" in names(await client.list_tools())
        first = payload(await client.call_tool("fleet_fleet_status", {}))
        second = payload(await client.call_tool("fleet_fleet_status", {}))

    assert first["ok"] is True and first["cached"] is False
    assert {label: entry["result"]["seeding"] for label, entry in first["targets"].items()} == {
        "alpha": 0, "beta": 1, "gamma": 2,
    }
    assert second["cached"] is True
    assert second["targets"] == first["targets"]


async def test_aggregate_offline_and_unexposed_members_are_entries_not_failures():
    apps = {"alpha": watcher("alpha"), "beta": watcher("beta")}

    def factory(spec):
        if spec.name == "gamma":
            raise ConnectionError("gamma is asleep")
        return Client(apps[spec.name])

    document = fleet_document(
        ["alpha", "beta", "gamma"],
        policies={"beta": {"policy": {"default": "allow", "deny": ["torrent_status"]}}},
        aggregate={"fleet_status": "torrent_status"},
        aggregate_ttl=0,
    )
    gateway = build_gateway(GatewayConfig.from_document(document), factory)

    async with Client(gateway) as client:
        result = payload(await client.call_tool("fleet_fleet_status", {}))

    assert result["ok"] is True  # alpha answered; the call itself did not fail
    assert result["targets"]["alpha"]["ok"] is True
    assert result["targets"]["beta"] == {"ok": False, "error": "not exposed for this target"}
    assert result["targets"]["gamma"]["ok"] is False
    assert "asleep" in result["targets"]["gamma"]["error"]


def test_aggregate_config_names_are_checked():
    base = {"alpha": {"transport": "http", "url": "http://x/mcp"}}
    alias = {"transport": "alias", "alias_of": {"alpha": "alpha"}}
    with pytest.raises(ConfigError, match="aggregate name"):
        GatewayConfig.from_document({"upstreams": {**base, "fleet": {**alias, "aggregate": {"bad name": "ping"}}}})
    with pytest.raises(ConfigError, match="plain tool name"):
        GatewayConfig.from_document({"upstreams": {**base, "fleet": {**alias, "aggregate": {"snap": "a/b"}}}})
