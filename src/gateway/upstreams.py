"""Turn configured upstreams into providers on one gateway server.

Each upstream becomes a :class:`ProxyProvider`, which opens a session per
operation and forwards tool calls to the backend. Providers are mounted with a
namespace, so an upstream called ``calc`` advertising ``add`` is served as
``calc_add``.

An alias upstream (:class:`AliasSpec`) instead contributes an
:class:`~gateway.aliasing.AliasProvider`: one tool surface shared by several
members, with the machine chosen by argument.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.client import Client
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport
from fastmcp.server.providers.proxy import ProxyClient, ProxyProvider

from .aliasing import AliasProvider
from .config import AliasSpec, ConfigError, GatewayConfig, UpstreamSpec
from .middleware import ArgumentPolicy
from .policy import ArgPolicy, ArgRule, PolicyTransform, ToolPolicy

logger = logging.getLogger(__name__)

Factory = Callable[[UpstreamSpec], Any]


def client_factory(spec: UpstreamSpec) -> Client:
    """Build a client for one upstream, transport and session included.

    Called once per operation, not once per upstream: a ``Client`` owns a single
    MCP session, so sharing one between concurrent calls would serialize them or
    interleave their messages.

    ``headers`` carries the credentials this gateway presents *to the upstream*.
    Incoming caller headers are deliberately not relayed
    (``forward_incoming_headers=False``): an upstream must never see a token
    meant for the gateway, and a client must never be able to aim the gateway at
    a backend with a token of its choosing.
    """
    if spec.transport == "http":
        if not spec.url:
            raise ConfigError(f"upstream {spec.name!r}: transport http needs a url")
        transport = StreamableHttpTransport(
            spec.url,
            headers=spec.headers or None,
            **({"verify": spec.verify} if spec.verify is not None else {}),
        )
    elif spec.transport == "stdio":
        if not spec.command:
            raise ConfigError(f"upstream {spec.name!r}: transport stdio needs a command")
        transport = StdioTransport(
            command=spec.command,
            args=list(spec.args),
            env=spec.env or None,
            cwd=spec.cwd,
        )
    else:
        raise ConfigError(f"upstream {spec.name!r}: transport {spec.transport!r} cannot be proxied directly")

    kwargs: dict[str, Any] = {"forward_incoming_headers": False}
    if spec.timeout is not None:
        kwargs["timeout"] = spec.timeout
    return ProxyClient(transport, **kwargs)


def register_upstream(
    server: FastMCP,
    spec: UpstreamSpec,
    policy: ToolPolicy | None = None,
    factory: Factory | None = None,
) -> ProxyProvider:
    """Register one upstream with its namespace and policy.

    ``factory`` is the seam for tests and for per-user credentials: it decides
    how an :class:`UpstreamSpec` becomes a client.

    ``ttl`` is passed straight to FastMCP's proxy cache, which is what makes the
    gateway's two cache defaults worth knowing: an unset ``ttl`` on a plain
    upstream means the proxy default of 300s, while a fleet's unset ``ttl`` means
    :const:`~gateway.aliasing.DEFAULT_TTL`, 30s, because a fleet's member list is
    the thing that changes. ``ttl: 0`` means never cache on both paths.
    """
    provider_kwargs = {} if spec.ttl is None else {"cache_ttl": spec.ttl}
    build = factory or client_factory
    # A callable, not a Client: ProxyProvider resolves it per operation.
    provider = ProxyProvider(lambda: build(spec), **provider_kwargs)
    provider.add_transform(PolicyTransform(policy or _tool_policy(spec)))
    server.add_provider(provider, namespace=spec.name)
    logger.info("registered upstream %r (%s), namespace %r", spec.name, spec.transport, spec.name)
    return provider


def register_alias(
    server: FastMCP,
    spec: AliasSpec,
    plain: dict[str, UpstreamSpec],
    factory: Factory | None = None,
) -> AliasProvider:
    """Register one aliased fleet as a single provider.

    A member that is disabled is left out of the fleet rather than routed to:
    ``enabled: false`` is how an operator takes one machine out of rotation, and a
    fleet that still offered it as a ``target`` would quietly undo that. Leaving
    every member out is a configuration error, because the tool it would publish
    could run nowhere.
    """
    members: dict[str, UpstreamSpec] = {}
    for name in spec.members:
        member = plain.get(name)
        if member is None:
            raise ConfigError(f"upstream {spec.name!r}: member {name!r} is not a defined upstream")
        if not member.enabled:
            logger.info("upstream %r is disabled, leaving it out of alias %r", name, spec.name)
            continue
        members[name] = member
    if not members:
        raise ConfigError(f"upstream {spec.name!r}: every member is disabled, so the fleet can run nowhere")

    provider = AliasProvider(spec, members, factory or client_factory)
    server.add_provider(provider)
    labels = ", ".join(f"{label}<-{name}" for name, label in sorted(spec.alias_of.items()))
    logger.info("registered alias %r over %s", spec.name, labels)
    return provider


def build_gateway(config: GatewayConfig, factory: Factory | None = None) -> FastMCP:
    """Assemble a runnable gateway from validated configuration."""
    auth = None
    if config.auth_token:
        auth = StaticTokenVerifier(tokens={config.auth_token: {"client_id": "gateway-client", "scopes": []}})
        logger.info("bearer auth active: one static token required")
    server = FastMCP(name=config.name, auth=auth)

    plain = {name: spec for name, spec in config.upstreams.items() if not isinstance(spec, AliasSpec)}
    aliases = {name: spec for name, spec in config.upstreams.items() if isinstance(spec, AliasSpec) and spec.enabled}

    # A member of an alias is reachable through the alias; only members listed in
    # own_namespace also keep their plain <name>_<tool> surface.
    hidden = {name for alias in aliases.values() for name in alias.members if name not in alias.own_namespace}

    for name, spec in plain.items():
        if not spec.enabled:
            logger.info("upstream %r is disabled, skipping", name)
            continue
        if name in hidden:
            logger.info("upstream %r is reachable only through its alias", name)
            continue
        register_upstream(server, spec, _tool_policy(spec), factory)

    for alias in aliases.values():
        register_alias(server, alias, plain, factory)

    rules = collect_arg_rules(config, plain, aliases, hidden)
    if rules:
        server.add_middleware(ArgumentPolicy(ArgPolicy(rules)))
        logger.info("argument policy active: %d rule(s)", len(rules))

    return server


def _tool_policy(spec: UpstreamSpec) -> ToolPolicy:
    return ToolPolicy(default=spec.policy.default, allow=tuple(spec.policy.allow), deny=tuple(spec.policy.deny))


def collect_arg_rules(
    config: GatewayConfig,
    plain: dict[str, UpstreamSpec],
    aliases: dict[str, AliasSpec],
    hidden: set[str] | None = None,
) -> list[ArgRule]:
    """Flatten every rule to match **public** tool names.

    Rules written under ``upstreams.<name>.policy.args`` talk about the
    upstream's own tool names, so they gain that upstream's prefix here: a plain
    upstream publishes ``<name>_<tool>``, and a fleet member publishes
    ``<alias>_<tool>``. Rules in the top-level ``arg_rules`` section already name
    the public tool. One namespace, no ambiguity about what a pattern matches.

    A member hidden behind an alias publishes nothing of its own, so its plain
    rules are not carried a second time, and neither are a disabled member's:
    ``enabled: false`` removes it from the fleet's ``target`` enum, so there is no
    call its rules could describe.
    """
    unreachable = hidden if hidden is not None else {
        name for alias in aliases.values() for name in alias.members if name not in alias.own_namespace
    }
    rules = list(config.arg_rules)

    for name, spec in plain.items():
        if spec.enabled and name not in unreachable:
            rules.extend(_prefixed(spec.policy.args, name))

    for alias in aliases.values():
        rules.extend(_prefixed(alias.policy.args, alias.prefix))
        for member_name in alias.members:
            member = plain.get(member_name)
            # A disabled member is not in the fleet's target enum either, so a
            # rule for it would speak about a machine no call can name.
            if member is not None and member.enabled:
                rules.extend(_prefixed(member.policy.args, alias.prefix))

    return rules


def _prefixed(rules: list[ArgRule], namespace: str) -> list[ArgRule]:
    return [replace(rule, tool=f"{namespace}_{rule.tool}") for rule in rules]
