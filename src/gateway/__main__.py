"""Gateway command line: `mcp-gateway run | tools`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from fnmatch import fnmatchcase
from ipaddress import ip_address
from pathlib import Path

from .aliasing import TARGET
from .config import AliasSpec, ConfigError, GatewayConfig, UpstreamSpec, load_config
from .diagnostics import explain_failure
from .policy import ToolPolicy
from .upstreams import build_gateway, client_factory

DEFAULT_CONFIG = "gateway.yaml"


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="mcp-gateway", description=__doc__)
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG, help="config file (default: %(default)s)")
    parser.add_argument(
        "--env",
        help="KEY=value file for ${VAR} references (default: .env next to the config; the environment wins)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="serve the gateway over streamable HTTP")
    run.add_argument("--host", help="override listen.host")
    run.add_argument("--port", type=int, help="override listen.port")

    sub.add_parser(
        "tools",
        help="connect to every upstream and print the tools the gateway would expose; exits nonzero if one is unreachable",
    )
    return parser.parse_args(argv)


async def _advertised(spec: UpstreamSpec) -> list[str]:
    """What one upstream really offers, or the exception that stopped us asking."""
    async with client_factory(spec) as client:
        return sorted(tool.name for tool in await client.list_tools())


async def _print_tools(config: GatewayConfig) -> int:
    """Report per-upstream visibility: exposed, hidden, and unreachable.

    The gap between "advertised" and "exposed" is the interesting number: it is
    exactly what policy hides. For a fleet it is two gaps, and they are different
    levers -- the member's own ``policy`` and the alias's ``expose`` per target.
    """
    server = build_gateway(config)
    exposed = sorted(tool.name for tool in await server.list_tools())

    print(f"{len(exposed)} tool{'' if len(exposed) == 1 else 's'} exposed by {config.name}\n")
    for name in exposed:
        print(f"  {name}")

    plain = {name: spec for name, spec in config.upstreams.items() if not isinstance(spec, AliasSpec)}
    aliases = {name: spec for name, spec in config.upstreams.items() if isinstance(spec, AliasSpec)}
    members = {member: alias for alias in aliases.values() for member in alias.members}

    failures = 0
    advertised: dict[str, list[str]] = {}
    print("\nper upstream:")
    for name, spec in plain.items():
        note = f" (member of {members[name].name}, target {members[name].alias_of[name]})" if name in members else ""
        if not spec.enabled:
            print(f"  {name}: disabled")
            continue
        try:
            names = await _advertised(spec)
        except Exception as exc:  # noqa: BLE001 - reporting is the whole point
            failures += 1
            print(f"  {name}: UNREACHABLE ({spec.transport}) {type(exc).__name__}: {exc}")
            # the MCP client gives one message for every transport failure, so ask
            # the transport itself: a wrong key and a sleeping machine look the same
            if why := explain_failure(spec):
                print(f"    probe says: {why}")
            continue
        advertised[name] = names

        policy = ToolPolicy.from_spec(spec.policy)
        kept = [tool for tool in names if policy.exposes(tool)]
        published = [tool for tool in kept if f"{name}_{tool}" in exposed]
        counts = f"{len(names)} advertised, {len(kept)} past policy"
        if name in members:
            # only an alias member can pass its own policy and still be hidden, by
            # the alias's expose; for a plain upstream the two counts are the same
            counts += f", {len(published)} on its own namespace"
        print(f"  {name}: {counts}{note}")
        if hidden := [tool for tool in names if tool not in kept]:
            print(f"    hidden by policy: {', '.join(hidden)}")

    for name, alias in aliases.items():
        by_label = sorted((label, member) for member, label in alias.alias_of.items())
        surface = [tool for tool in exposed if tool.startswith(f"{alias.prefix}_")]
        print(f"\n  {name}: alias over {', '.join(f'{label} ({member})' for label, member in by_label)}")
        print(f"    {len(surface)} tools published, each with a required {TARGET} argument")
        for label, member_name in by_label:
            names = advertised.get(member_name)
            if names is None:
                print(f"    {label}: not counted (member unavailable or disabled)")
                continue
            # both levers apply on this path: the member's own policy is the ceiling
            # on that box, the alias's expose is what the surface advertises per target
            policy = ToolPolicy.from_spec(config.upstreams[member_name].policy)
            kept = [tool for tool in names if policy.exposes(tool)]
            visible = [tool for tool in kept if any(fnmatchcase(tool, glob) for glob in alias.globs_for_label(label))]
            print(f"    {label}: {len(names)} advertised, {len(kept)} past policy, {len(visible)} reachable on target")
            if by_policy := [tool for tool in names if tool not in kept]:
                print(f"      hidden by policy: {', '.join(by_policy)}")
            if by_expose := [tool for tool in kept if tool not in visible]:
                print(f"      hidden by expose: {', '.join(by_expose)}")

    return failures


def _is_loopback(host: str) -> bool:
    """Whether ``host`` is the machine itself, as the transport's guard sees it.

    Mirrors the check FastMCP applies to the bound address, because the note is
    only useful if it describes the rule that is really in force.
    """
    try:
        return host == "localhost" or ip_address(host).is_loopback
    except ValueError:
        return False


def _is_unspecified(host: str) -> bool:
    """Whether ``host`` is a bind address like ``0.0.0.0``, not a name a client sends."""
    try:
        return ip_address(host).is_unspecified
    except ValueError:
        return False


def _guard_note(config: GatewayConfig, host: str) -> str:
    """One line about what the HTTP endpoint will accept in ``Host``.

    Worth printing because the failure it prevents is confusing: a TLS
    terminator or ``tailscale serve`` in front of a loopback bind presents the
    public name, and a gateway that only trusts loopback answers 421 to every
    request. Saying what is trusted, next to the URL, is what makes that a
    two-second fix instead of an afternoon.
    """
    guard = config.http_guard_kwargs()
    if guard["host_origin_protection"] is False:
        return "Host/Origin protection is off: any page that can resolve this host can call it"
    # ``0.0.0.0`` is a bind, not a name a client can put in ``Host``, so the
    # bound address only joins the list when it is a real address -- the same
    # rule the transport applies.
    accepted = ["127.0.0.1", "localhost", "::1", *config.allowed_hosts]
    if not _is_unspecified(host):
        accepted.insert(0, host)
    note = (
        f"Host/Origin protection on ({config.host_origin_protection}); "
        f"Host must be one of: {', '.join(dict.fromkeys(accepted))}"
    )
    if config.host_origin_protection == "auto" and not _is_loopback(host) and not config.allowed_hosts:
        note += " -- auto leaves a public bind unchecked unless allowed_hosts names the public names"
    return note


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        config = load_config(Path(args.config), env_file=args.env)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    if args.command == "tools":
        return asyncio.run(_print_tools(config))

    host = getattr(args, "host", None) or config.listen_host
    port = getattr(args, "port", None) or config.listen_port
    server = build_gateway(config)
    print(f"{config.name}: {len(config.upstreams)} upstreams -> http://{host}:{port}/mcp")
    print(f"  {_guard_note(config, host)}")
    server.run(transport="http", host=host, port=port, show_banner=False, **config.http_guard_kwargs())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
