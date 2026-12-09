"""Alias providers: one tool surface, several upstreams, explicit target.

Three instances of one server, prefixed, are three copies of the tool list with
names differing only by hostname, and the model has to read all of them to decide
where a call goes. An :class:`~gateway.config.AliasSpec` instead publishes each tool
once with an extra required ``target`` argument, then strips that argument and
forwards the rest to the chosen upstream. The enum for a tool is the members that
offer it and whose policy permits it, so members need not agree on the tool list: a
check only one box can perform has exactly one legal target.

Each published tool is an :class:`AliasTool`, a :class:`ProxyTool` whose backend
is chosen when the call arrives. That keeps every part of FastMCP's proxy path
that a gateway depends on: request ``_meta`` forwarding, upstream errors coming
back as MCP errors rather than tracebacks, and structured content passing
through untouched.
"""

from __future__ import annotations

import asyncio
import contextvars
import fnmatch
import inspect
import json
import logging
import time
from collections.abc import Callable, Mapping
from typing import Any

import mcp_types
from fastmcp.client import Client
from fastmcp.exceptions import ValidationError
from fastmcp.server.providers import Provider
from fastmcp.server.providers.proxy import ProxyTool
from fastmcp.tools import Tool
from fastmcp.tools.base import ToolResult

from .config import AliasSpec, UpstreamSpec
from .policy import ToolPolicy

logger = logging.getLogger(__name__)

#: Name of the routing argument the gateway adds and then removes.
TARGET = "target"

#: How long a fleet's merged tool list is trusted. Shorter than the proxy
#: provider's own cache, because a stale alias hides a machine that came back.
DEFAULT_TTL = 30.0

#: How long one member is given to answer a tools/list. A watcher whose tailnet
#: address is up but whose process is gone can sit in a half-open TCP connect,
#: and that must not be allowed to stall the endpoint's whole tool table.
DEFAULT_LIST_TIMEOUT = 10.0

#: The member chosen for the call in flight. A ContextVar, not an attribute:
#: one tool object serves every request, and two callers may aim at different
#: machines at the same time.
_active_factory: contextvars.ContextVar[Callable[[], Any] | None] = contextvars.ContextVar(
    "gateway_alias_target", default=None
)

#: A factory turning an upstream definition into a connected client.
ClientFactory = Callable[[UpstreamSpec], Any]


def _no_target() -> Any:
    raise ValidationError(f"alias tool was called without a {TARGET}")


def _takes_target(tool: mcp_types.Tool) -> bool:
    """Whether an upstream tool already declares the gateway's routing argument.

    ``target`` is the fleet's own: it is how the machine gets chosen, and the
    enum built from the members is the whole interface. A member with its own
    ``target`` argument would have its description and validation replaced by
    the gateway's, or its value eaten before the upstream saw it, and an agent
    filling that field in could not tell which meaning applied. There is no
    honest merge, so that member's copy of that tool is left out and reported.
    """
    schema = tool.input_schema or {}
    return TARGET in (schema.get("properties") or {})


class AliasTool(ProxyTool):
    """One upstream tool, any one of its members as backend, picked per call."""

    _targets: dict[str, Callable[[], Any]] = {}
    _default_target: str | None = None

    async def run(self, arguments: dict[str, Any], context: Any = None) -> ToolResult:
        args = dict(arguments or {})
        label = str(args.pop(TARGET, "") or self._default_target or "")
        factory = self._targets.get(label)
        if factory is None:
            raise ValidationError(
                f"{self.name} cannot run on {label or 'an unspecified'} {TARGET}; "
                f"known: {', '.join(sorted(self._targets)) or 'none'}"
            )
        token = _active_factory.set(factory)
        try:
            return await super().run(args, context)
        finally:
            _active_factory.reset(token)

    async def _get_client(self) -> Client:
        """The client for whichever member this call was addressed to."""
        client = (_active_factory.get() or _no_target)()
        if inspect.isawaitable(client):
            client = await client
        return client


class AliasProvider(Provider):
    """Publishes one tool per upstream tool name, addressed by ``target``."""

    def __init__(
        self,
        spec: AliasSpec,
        members: Mapping[str, UpstreamSpec],
        client_factory: ClientFactory,
        *,
        list_timeout: float | None = None,
    ) -> None:
        super().__init__()
        self.spec = spec
        # A disabled member is left out here as well as in
        # :func:`~gateway.upstreams.register_alias`, because the promise is about
        # this object: a machine that is out for maintenance is not a target the
        # fleet can name, whatever route the config took to get here.
        self.members = {name: member for name, member in members.items() if member.enabled}
        self.client_factory = client_factory
        # Without a bound, one member dialing a half-open address holds every
        # tools/list open for the OS TCP timeout, and calls resolve through
        # get_tool, so every call would wait for it too.
        self.list_timeout = list_timeout if list_timeout is not None else (spec.timeout or DEFAULT_LIST_TIMEOUT)
        self._by_label = {label: name for name, label in spec.alias_of.items()}
        self._ttl = spec.ttl if spec.ttl is not None else DEFAULT_TTL
        self._cached: dict[str, Tool] | None = None
        self._cached_at = 0.0
        #: Fleet tool names already reported as unwritable by this provider, so a
        #: refresh loop cannot turn one config mistake into one warning per call.
        self._reported: set[str] = set()

    def __repr__(self) -> str:
        return f"AliasProvider({self.spec.name} -> {', '.join(sorted(self._by_label))})"

    # ------------------------------------------------------------------ MCP
    async def list_tools(self) -> list[Tool]:
        return list((await self._clusters()).values())

    async def get_tool(self, name: str, version: Any = None) -> Tool | None:
        """Look one published tool up by its public name.

        ``version`` is accepted and ignored: a fleet publishes one copy of each
        tool, so there is nothing to choose between.
        """
        return (await self._clusters()).get(name)

    # -------------------------------------------------------------- internals
    async def _clusters(self) -> dict[str, Tool]:
        """Ask every member what it has, then collapse to one tool per name.

        Caching matters more here than elsewhere: a call resolves through
        ``get_tool``, so without a TTL cache every single call would fan a
        ``tools/list`` out to the whole fleet. ``ttl: 0`` disables the cache,
        which is what you want while a fleet is being rolled out and tool lists
        move. It does not mean "never expires": a ``0`` ttl is checked as
        "fresh for zero seconds", which is never.
        """
        now = time.monotonic()
        if self._cached is not None and self._ttl > 0 and now - self._cached_at < self._ttl:
            return self._cached

        # Fan out at the same time: three watchers on three links, read one
        # after another, makes every tool listing wait for the slowest boot.
        members = sorted(self.members.items())
        results = await asyncio.gather(
            *(self._advertised(spec) for _, spec in members), return_exceptions=True
        )

        clusters: dict[str, dict[str, mcp_types.Tool]] = {}
        refused: dict[str, list[str]] = {}
        for (name, _), advertised in zip(members, results, strict=True):
            label = self.spec.alias_of[name]
            if isinstance(advertised, BaseException):
                detail = str(advertised) or type(advertised).__name__
                logger.warning("alias %s: member %s (target %s) unavailable: %s", self.spec.name, name, label, detail)
                continue
            for tool in advertised:
                if not self._exposes(label, tool.name):
                    logger.debug("alias %s: %s hidden for target %s", self.spec.name, tool.name, label)
                    continue
                if _takes_target(tool):
                    refused.setdefault(tool.name, []).append(label)
                    continue
                clusters.setdefault(tool.name, {})[label] = tool
        self._report_refused(refused)

        # Keyed by the public name, because that is the key the server looks a
        # call up by; keying by the upstream name makes every call "unknown tool".
        merged = {f"{self.spec.prefix}_{base}": self._merge(base, copies) for base, copies in clusters.items()}
        self._cached, self._cached_at = merged, now
        return merged

    def invalidate(self) -> None:
        """Drop the cached view so the next lookup re-reads the fleet."""
        self._cached = None

    async def _advertised(self, spec: UpstreamSpec) -> list[mcp_types.Tool]:
        """What one member offers the fleet: what it advertises, minus its own policy.

        The member's ``policy`` has to be applied here as well as on its namespaced
        provider. It is the ceiling on that machine, so a box denied ``run`` stays
        denied when the call arrives through the alias: the tool drops out of that
        target's enum, and if no member offers it the tool is not published at all.
        ``expose`` then narrows what clients may see per target, which is a different
        question - what the fleet surface advertises, not what a box is allowed to do.

        The factory is called per operation on purpose: a FastMCP client owns a
        session, and reusing one across concurrent calls serializes or breaks
        them. A member that is asleep or on a bad link must not hold the whole
        fleet's view hostage, so the whole read - connecting included - is
        bounded by ``list_timeout``.
        """
        async with asyncio.timeout(self.list_timeout), self.client_factory(spec) as client:
            tools = await client.list_tools()
        policy = ToolPolicy.from_spec(spec.policy)
        return [tool for tool in tools if policy.exposes(tool.name)]

    def _exposes(self, label: str, tool_name: str) -> bool:
        """Per-target visibility, matched against the member's own tool names.

        Case-sensitive on purpose: ``expose: [Run]`` is a statement about a tool
        called ``Run``, and a fleet that routes by argument should not have its
        meaning changed by the casing of an unrelated name.
        """
        return any(fnmatch.fnmatchcase(tool_name, glob) for glob in self.spec.globs_for_label(label))

    def _report_refused(self, refused: dict[str, list[str]]) -> None:
        """Say once why a member's tool could not join the fleet surface."""
        for base, labels in sorted(refused.items()):
            if base in self._reported:
                continue
            self._reported.add(base)
            logger.warning(
                "alias %s: %s already takes a %r argument on %s, which is the fleet's own "
                "routing argument, so those machines are not offered as targets for it. Rename "
                "the upstream's argument, or reach them through their own namespace.",
                self.spec.name,
                base,
                TARGET,
                ", ".join(sorted(labels)),
            )

    def _merge(self, base: str, copies: dict[str, mcp_types.Tool]) -> Tool:
        """One advertised tool, whose ``target`` enum says where it can go."""
        targets = sorted(copies)
        first = copies[targets[0]]

        parameters = _shared_schema(base, copies)
        enum_note = f"Known: {', '.join(targets)}."
        if self.spec.default_target in targets:
            enum_note += f" Omit to use {self.spec.default_target}."
        parameters.setdefault("properties", {})[TARGET] = {
            "type": "string",
            "enum": targets,
            "description": f"Which {self.spec.name} to run this on. {enum_note}",
        }
        required = [name for name in parameters.get("required", []) if name != TARGET]
        if self.spec.default_target not in targets:
            required.append(TARGET)
        parameters["required"] = required

        description = first.description or f"Run {base} on one of your {self.spec.name} instances."
        description = f"{description}\n\nRuns on: {', '.join(targets)}."
        _note_drift(base, copies, published=targets[0])

        tool = AliasTool(
            _no_target,
            identity="proxy",
            name=base,
            title=first.title,
            description=description,
            parameters=parameters,
            output_schema=first.output_schema,
            annotations=first.annotations,
            icons=first.icons,
            meta=first.meta,
        )
        tool._targets = {
            label: _member_factory(self.client_factory, self.members[self._by_label[label]]) for label in targets
        }
        tool._default_target = self.spec.default_target
        # Renaming is what pins the upstream name: ProxyTool remembers it as
        # _backend_name and keeps calling `run` on the box while the gateway
        # advertises `watchers_run`.
        return tool.model_copy(update={"name": f"{self.spec.prefix}_{base}"})


def _member_factory(client_factory: ClientFactory, spec: UpstreamSpec) -> Callable[[], Any]:
    def factory() -> Any:
        return client_factory(spec)

    return factory


def _shared_schema(base: str, copies: dict[str, mcp_types.Tool]) -> dict[str, Any]:
    """Use one member's input schema, and say so out loud when the fleet drifts.

    Three watchers running three versions of the same server is a silent
    correctness problem: the client only ever sees one schema. Logging the
    disagreement is the difference between a confusing bug and an obvious one.
    """
    published = sorted(copies)[0]
    signature = json.dumps(copies[published].input_schema, sort_keys=True)
    for label, tool in sorted(copies.items()):
        if json.dumps(tool.input_schema, sort_keys=True) != signature:
            logger.warning(
                "tool %s: target %s advertises a different schema than %s; publishing %s's",
                base,
                label,
                published,
                published,
            )
    return dict(copies[published].input_schema or {"type": "object", "properties": {}})


def _note_drift(base: str, copies: dict[str, mcp_types.Tool], *, published: str) -> None:
    descriptions = {label: tool.description or "" for label, tool in copies.items()}
    odd = [label for label, text in descriptions.items() if text != descriptions[published]]
    if odd:
        logger.info("tool %s: description differs on %s", base, ", ".join(sorted(odd)))
