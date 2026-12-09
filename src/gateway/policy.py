"""Policy: which components exist, and which argument values may reach them.

Two layers, because they answer different questions:

* :class:`ToolPolicy` / :class:`PolicyTransform` decide **visibility**. They
  attach to a provider, so a filtered component is absent from ``*/list`` *and*
  refused by name at ``*/get``. One pattern set covers all four surfaces an
  upstream can publish -- tools, prompts, resources and resource templates --
  because an upstream is one machine, and deciding what an agent may reach on it
  is one decision. Names and URIs here are the upstream's own, before the
  gateway applies its prefix, which is why the policy lives next to the upstream.
* :class:`ArgPolicy` decides **permitted input** for components that are visible.
  It runs as middleware over every tool call and prompt read, since it needs the
  arguments, which a provider-level transform never sees. Rules there are written
  against the *public* name, because that is the string the client sends.

Keeping the two layers apart is not decoration: visibility is enforced per
upstream, where the bare names are known, and argument rules are enforced across
the whole gateway, where only the public names exist.
"""

from __future__ import annotations

import fnmatch
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fastmcp.prompts import Prompt
from fastmcp.resources import Resource, ResourceTemplate
from fastmcp.server.transforms import Transform
from fastmcp.tools import Tool

from .config import ALL_ARGS, ArgRule

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolPolicy:
    """Allow/deny by fnmatch pattern, evaluated against an upstream's bare names.

    The same patterns decide tools, prompts, resources and resource templates:
    ``exec`` matches a tool or prompt called ``exec``, and ``secrets://*`` matches
    any URI or URI template starting with ``secrets://``. Patterns are
    case-sensitive, which is what makes ``allow: [exec]`` a statement about
    ``exec`` and not about ``EXEC``.
    """

    default: str = "allow"
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()

    def exposes(self, tool_name: str) -> bool:
        """Whether a tool or prompt name, or a URI or template pattern, may appear."""
        if _matches_any(tool_name, self.deny):
            return False
        if self.default == "allow":
            return True
        return _matches_any(tool_name, self.allow)

    @classmethod
    def from_spec(cls, spec) -> ToolPolicy:
        """The config layer's ``PolicySpec`` as a policy; names stay bare."""
        return cls(default=spec.default, allow=tuple(spec.allow), deny=tuple(spec.deny))


def _matches_any(name: str, patterns: Sequence[str]) -> bool:
    """fnmatch, case-sensitively. ``fnmatch.fnmatch`` would apply ``normcase``.

    On Windows that folds case *and* rewrites ``/`` as a backslash, so the same
    config would mean something different depending on the machine reading it:
    ``allow: [exec]`` would also admit ``EXEC``, and a URI pattern would be
    compared in a back-slashed form of itself. ``fnmatchcase`` is the same
    matcher with the platform-dependent surprises taken out.
    """
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


class PolicyTransform(Transform):
    """Attach to a provider to enforce a :class:`ToolPolicy` on that upstream.

    Every kind is filtered in both places it can be reached: the list, so the
    agent cannot discover it, and the per-name lookup, so the agent cannot use a
    name it already knows. Filtering only the list is theatre -- a resource URI
    an agent saw once is enough.
    """

    def __init__(self, policy: ToolPolicy) -> None:
        self.policy = policy
        self._reported: set[str] = set()

    async def list_tools(self, tools: list[Tool]) -> list[Tool]:
        return self._visible("tools", tools, lambda tool: tool.name)

    async def get_tool(self, name: str, call_next, *, version: str | None = None) -> Tool | None:
        tool = await call_next(name, version=version)
        if tool is None:
            return None
        return tool if self.policy.exposes(tool.name) else None

    async def list_prompts(self, prompts: list[Prompt]) -> list[Prompt]:
        return self._visible("prompts", prompts, lambda prompt: prompt.name)

    async def get_prompt(self, name: str, call_next, *, version: str | None = None) -> Prompt | None:
        return await self._by_name(name, call_next, version)

    async def list_resources(self, resources: list[Resource]) -> list[Resource]:
        # ``Resource.uri`` is a pydantic AnyUrl, not a str: fnmatch would hand a
        # non-string to ``re`` and FastMCP would swallow the TypeError and publish
        # no resources at all. ``str()`` is what the pattern has to be matched on.
        return self._visible("resources", resources, lambda resource: str(resource.uri))

    async def get_resource(self, uri: str, call_next, *, version: str | None = None) -> Resource | None:
        return await self._by_name(uri, call_next, version)

    async def list_resource_templates(self, templates: list[ResourceTemplate]) -> list[ResourceTemplate]:
        return self._visible("templates", templates, lambda template: template.uri_template)

    async def get_resource_template(self, uri: str, call_next, *, version: str | None = None):
        return await self._by_name(uri, call_next, version)

    async def _by_name(self, name: str, call_next, version: str | None):
        """One lookup, refused before it happens if the policy forbids the name."""
        if not self.policy.exposes(str(name)):
            return None
        return await call_next(name, version=version)

    def _visible(self, kind: str, items: list[Any], key: Callable[[Any], str]) -> list[Any]:
        """The items that pass, with one warning per kind when something did not.

        The warning is the point of the ``kind`` argument. An allowlist written
        for tools also hides a machine's prompts and files, which is the correct
        reading of ``default: deny`` and also the kind of thing an operator should
        be told about once rather than discover from a silent gap.
        """
        kept = [item for item in items if self.policy.exposes(key(item))]
        if len(kept) != len(items) and kind not in self._reported:
            self._reported.add(kind)
            hidden = [key(item) for item in items if not self.policy.exposes(key(item))]
            log.warning(
                "policy %s hid these %s: %s. A gateway policy covers tools, prompts, "
                "resources and templates, not tools alone.",
                self.policy.default,
                kind,
                ", ".join(sorted(hidden)),
            )
        return kept


# --------------------------------------------------------------------------- #
# arguments
# --------------------------------------------------------------------------- #


class ArgPolicy:
    """Argument rules for tools and prompts that are already visible.

    A rule fires when the value at ``arg`` matches it; a ``deny`` rule refuses
    the call, and if any rule for that tool is an ``allow`` rule then at least
    one of them must fire. A missing argument never satisfies a rule. Prompts
    are checked by the same rules as tools: a prompt is a template the upstream
    fills in, so an upstream that buries a shell in a prompt template is only
    one argument away from the tool this policy already guards.

    **This is a speed bump, not a wall.** Patterns are case-sensitive and any
    tool whose argument is a free-form command can be evaded
    (``r""m -rf``), so treat argument rules as defence against the careless
    rather than the determined. The boundary that actually holds is which tool
    is exposed at all.
    """

    def __init__(self, rules: Sequence[ArgRule] = ()) -> None:
        self.rules: list[ArgRule] = list(rules)

    def __bool__(self) -> bool:
        return bool(self.rules)

    def check(self, tool_name: str, arguments: Mapping[str, Any] | None) -> str | None:
        """Return a human-readable refusal reason, or ``None`` to allow."""
        applicable = [rule for rule in self.rules if rule.describes(tool_name)]
        if not applicable:
            return None

        payload = arguments or {}
        for rule in applicable:
            if rule.deny and _fires(rule, payload):
                return rule.explains()

        required = [rule for rule in applicable if not rule.deny]
        if required and not any(_fires(rule, payload) for rule in required):
            wanted = " or ".join(_shape(rule) for rule in required)
            return f"{tool_name} requires {rule_path(required[0])} to satisfy {wanted}"
        return None


def _shape(rule: ArgRule) -> str:
    """How a non-deny rule is described back to the client."""
    if rule.match:
        return f"like {rule.match!r}"
    if rule.contains:
        return "containing one of " + ", ".join(repr(part) for part in rule.contains)
    return f"exactly {rule.equals!r}"


def rule_path(rule: ArgRule) -> str:
    return "arguments" if rule.arg == ALL_ARGS else rule.arg


def _fires(rule: ArgRule, arguments: Mapping[str, Any]) -> bool:
    for value in _values_at(arguments, rule.arg):
        if rule.equals is not None and value == rule.equals:
            return True
        if rule.match is not None and fnmatch.fnmatchcase(value, rule.match):
            return True
        if any(needle in value for needle in rule.contains):
            return True
    return False


def _values_at(arguments: Mapping[str, Any], path: str) -> list[str]:
    """Read the dotted ``path`` out of ``arguments`` and stringify what is there."""
    if path == ALL_ARGS:
        return [_as_text(arguments)]

    current: Any = arguments
    for part in path.split("."):
        if isinstance(current, Mapping):
            if part not in current:
                return []
            current = current[part]
        elif isinstance(current, Sequence) and not isinstance(current, str) and part.isdigit():
            index = int(part)
            if index >= len(current):
                return []
            current = current[index]
        else:
            return []
    return [_as_text(current)]


def _as_text(value: Any) -> str:
    """Scalars as ``str()``, objects as sorted compact JSON, so ``$`` rules work."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (Mapping, Sequence)):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    return str(value)
