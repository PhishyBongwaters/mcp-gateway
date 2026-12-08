"""Gateway command line: `mcp-gateway run | tools`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from .config import ConfigError, load_config
from .upstreams import build_gateway

DEFAULT_CONFIG = "gateway.yaml"


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="mcp-gateway", description=__doc__)
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG, help="config file (default: %(default)s)")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="serve the gateway over streamable HTTP")
    run.add_argument("--host", help="override gateway.host")
    run.add_argument("--port", type=int, help="override gateway.port")

    sub.add_parser("tools", help="connect to every upstream and print the tools the gateway would expose")
    return parser.parse_args(argv)


async def _print_tools(config) -> int:
    """Report per-upstream visibility: exposed, hidden, and unregistered upstreams."""
    server = build_gateway(config)
    tools = await server.list_tools()
    exposed = sorted(tool.name for tool in tools)

    print(f"{len(exposed)} tools exposed by {config.name}\n")
    for name in exposed:
        print(f"  {name}")

    # Ask each upstream directly so hidden tools are visible in the output: the
    # difference between these two numbers is exactly what the policy hides.
    print("\nper upstream:")
    failures = 0
    for name, spec in config.upstreams.items():
        from .upstreams import client_factory

        try:
            async with client_factory(spec)() as client:
                upstream_tools = await client.list_tools()
        except Exception as exc:  # noqa: BLE001 - reporting is the whole point
            failures += 1
            print(f"  {name}: UNREACHABLE ({spec.transport}) {type(exc).__name__}: {exc}")
            continue
        visible = {tool.name for tool in upstream_tools}
        hidden = sorted(tool.name for tool in upstream_tools if f"{name}_{tool.name}" not in exposed)
        print(f"  {name}: {len(visible)} advertised, {len(visible) - len(hidden)} exposed")
        if hidden:
            print(f"    hidden by policy: {', '.join(hidden)}")
    return failures


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    try:
        config = load_config(Path(args.config))
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    if args.command == "tools":
        return asyncio.run(_print_tools(config))

    host = getattr(args, "host", None) or config.host
    port = getattr(args, "port", None) or config.port
    server = build_gateway(config)
    print(f"{config.name}: {len(config.upstreams)} upstreams -> http://{host}:{port}/mcp")
    server.run(transport="http", host=host, port=port, show_banner=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
