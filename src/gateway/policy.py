from __future__ import annotations

from fnmatch import fnmatch
from typing import Sequence

from fastmcp.server.transforms import Transform

from .config import PolicySpec


class PolicyTransform(Transform):
    """Hides an upstream's tools from the gateway's tool surface.

    Attached to a single upstream's provider, so names are matched against the
    upstream's own tool names, before the gateway's namespace prefix is applied.

    Both hooks matter. Filtering ``list_tools`` keeps the client from being
    offered a tool; filtering ``get_tool`` is what actually refuses a call,
    because a client can always name a tool it never saw.
    """

    def __init__(self, upstream: str, policy: PolicySpec):
        self.upstream = upstream
        self.policy = policy

    def __repr__(self) -> str:
        return (
            f"PolicyTransform({self.upstream!r}, default={self.policy.default!r}, "
            f"allow={list(self.policy.allow)}, deny={list(self.policy.deny)})"
        )

    def exposes(self, tool_name: str) -> bool:
        if any(fnmatch(tool_name, pattern) for pattern in self.policy.deny):
            return False
        if self.policy.default == "deny":
            return any(fnmatch(tool_name, pattern) for pattern in self.policy.allow)
        return True

    async def list_tools(self, tools: Sequence) -> Sequence:
        return [tool for tool in tools if self.exposes(tool.name)]

    async def get_tool(self, name: str, call_next, *, version=None):
        if not self.exposes(name):
            return None
        return await call_next(name, version=version)
