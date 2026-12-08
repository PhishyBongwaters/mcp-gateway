from __future__ import annotations

import logging
from collections.abc import Callable

from fastmcp.client import Client
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport
from fastmcp.server.providers.proxy import ProxyClient, ProxyProvider

from .config import GatewayConfig, UpstreamSpec
from .policy import PolicyTransform

log = logging.getLogger(__name__)


def client_factory(spec: UpstreamSpec) -> Callable[[], Client]:
    """Return a callable that builds a client for one upstream.

    The transport is constructed inside the closure: a stdio transport owns a
    subprocess and cannot be shared across sessions, so each session needs its
    own.

    ``forward_incoming_headers=False`` keeps the caller's own credentials (the
    token ChatGPT or any other client presents to *this* gateway) from being
    relayed upstream. Upstream credentials are the gateway's to inject, not the
    client's to supply.
    """

    def build() -> Client:
        if spec.transport == "http":
            transport = StreamableHttpTransport(spec.url, headers=spec.headers or None)
        else:
            transport = StdioTransport(
                spec.command, spec.args, env=spec.env or None, cwd=spec.cwd
            )
        return ProxyClient(transport, forward_incoming_headers=False)

    return build


def register_upstream(
    server,
    name: str,
    factory: Callable[[], Client],
    policy: PolicyTransform,
    cache_ttl: float | None,
) -> None:
    """Attach one upstream to the gateway, namespaced by its name.

    The policy transform is added to the provider, so it sees the upstream's
    bare tool names; the namespace is applied on the way out, which is why
    tools leave here as ``calc_add`` rather than ``add``.
    """
    provider = ProxyProvider(factory, cache_ttl=cache_ttl)
    provider.add_transform(policy)
    server.add_provider(provider, namespace=name)


def build_gateway(config: GatewayConfig):
    """One MCP server, one provider per registered upstream, routing by name."""
    from fastmcp import FastMCP

    server = FastMCP(
        config.name,
        instructions=(
            "Tools are namespaced by the upstream service they come from. "
            "Call a tool by its namespaced name."
        ),
    )
    for name, spec in config.upstreams.items():
        register_upstream(
            server,
            name,
            client_factory(spec),
            PolicyTransform(name, spec.policy),
            config.cache_ttl,
        )
        log.info(
            "registered upstream %s (%s, policy default=%s)",
            name,
            spec.transport,
            spec.policy.default,
        )
    return server
