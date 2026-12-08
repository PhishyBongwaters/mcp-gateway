"""Cross-cutting behaviour applied to every tool call, whatever its provider."""

from __future__ import annotations

import logging

from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext

from .policy import ArgPolicy

logger = logging.getLogger(__name__)


class ArgumentPolicy(Middleware):
    """Refuse calls whose arguments break a rule, before any backend is touched.

    Middleware rather than a provider transform because it needs the call's
    arguments, which ``Transform.get_tool`` never receives. Being server-wide
    also means one rule set covers namespaced upstreams and aliased fleets
    alike, and it matches on the public tool name the client actually sent.
    """

    def __init__(self, policy: ArgPolicy) -> None:
        self.policy = policy

    async def on_call_tool(self, context: MiddlewareContext, call_next) -> object:
        params = context.message
        reason = self.policy.check(params.name, params.arguments or {})
        if reason:
            logger.warning("refused %s(%s): %s", params.name, params.arguments, reason)
            raise ToolError(f"refused by gateway policy: {reason}")
        return await call_next(context)
