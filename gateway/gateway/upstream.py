from __future__ import annotations
import logging
from fastmcp import Client

log = logging.getLogger(__name__)


class Upstream:
    def __init__(self, name: str, url: str, bearer: str | None):
        self.name = name
        self.url = url
        self.bearer = bearer

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h: dict[str, str] = {}
        if self.bearer:
            h["Authorization"] = f"Bearer {self.bearer}"
        if extra:
            h.update(extra)
        return h

    async def list_tools(self) -> list[dict]:
        async with Client(self.url, headers=self._headers()) as c:
            tools = await c.list_tools()
            return [t.model_dump() for t in tools]

    async def call_tool(self, tool: str, args: dict, injected: dict[str, str] | None = None):
        async with Client(self.url, headers=self._headers(injected)) as c:
            return await c.call_tool(tool, args)
