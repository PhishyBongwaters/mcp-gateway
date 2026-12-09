"""Cross-cutting behaviour applied to every tool call and prompt read."""

from __future__ import annotations

import logging

from fastmcp.exceptions import PromptError, ToolError
from fastmcp.server.middleware import Middleware, MiddlewareContext

from .policy import ArgPolicy

logger = logging.getLogger(__name__)


class ArgumentPolicy(Middleware):
    """Refuse calls whose arguments break a rule, before any backend is touched.

    Middleware rather than a provider transform because it needs the call's
    arguments, which ``Transform.get_tool`` never receives. Being server-wide
    also means one rule set covers namespaced upstreams and aliased fleets
    alike, and it matches on the public tool name the client actually sent.

    Prompts are gated too, and deliberately so: a prompt is an upstream-written
    template the client only fills in, so an argument rule that watched tools
    alone would leave the same dangerous shell one prompt template away.
    """

    def __init__(self, policy: ArgPolicy) -> None:
        self.policy = policy

    async def on_call_tool(self, context: MiddlewareContext, call_next) -> object:
        return await self._refuse_or_route(context, call_next, ToolError, "tool")

    async def on_get_prompt(self, context: MiddlewareContext, call_next) -> object:
        return await self._refuse_or_route(context, call_next, PromptError, "prompt")

    async def _refuse_or_route(self, context: MiddlewareContext, call_next, error: type, kind: str):
        params = context.message
        reason = self.policy.check(params.name, params.arguments or {})
        if reason:
            logger.warning("refused %s %s(%s): %s", kind, params.name, params.arguments, reason)
            raise error(f"refused by gateway policy: {reason}")
        return await call_next(context)
