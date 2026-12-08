"""Policy: which tools exist, and which argument values may reach them.

Two layers, because they answer different questions:

* :class:`ToolPolicy` / :class:`PolicyTransform` decide **visibility**. They
  attach to a provider, so a filtered tool is absent from ``tools/list`` *and*
  refused by name at ``tools/call``.
* :class:`ArgPolicy` decides **permitted input** for tools that are visible.
  It runs as middleware over every call, since it needs the arguments, which a
  provider-level transform never sees.
"""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fastmcp.server.transforms import Transform
from fastmcp.tools import Tool

from .config import ALL_ARGS, ArgRule


@dataclass(frozen=True)
class ToolPolicy:
    """Allow/deny by fnmatch pattern, evaluated against bare tool names."""

    default: str = "allow"
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()

    def exposes(self, tool_name: str) -> bool:
        """Whether ``tool_name`` may appear on the gateway at all."""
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
    return any(fnmatch.fnmatch(name, pattern) for pattern in patterns)


class PolicyTransform(Transform):
    """Attach to a provider to enforce a :class:`ToolPolicy` on that upstream."""

    def __init__(self, policy: ToolPolicy) -> None:
        self.policy = policy

    async def list_tools(self, tools: list[Tool]) -> list[Tool]:
        return [tool for tool in tools if self.policy.exposes(tool.name)]

    async def get_tool(self, name: str, call_next, *, version: str | None = None) -> Tool | None:
        tool = await call_next(name, version=version)
        if tool is None:
            return None
        return tool if self.policy.exposes(tool.name) else None


# --------------------------------------------------------------------------- #
# arguments
# --------------------------------------------------------------------------- #


class ArgPolicy:
    """Argument rules for tools that are already visible.

    A rule fires when the value at ``arg`` matches it; a ``deny`` rule refuses
    the call, and if any rule for that tool is an ``allow`` rule then at least
    one of them must fire. A missing argument never satisfies a rule.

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
        if rule.match is not None and fnmatch.fnmatch(value, rule.match):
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
