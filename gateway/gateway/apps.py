from __future__ import annotations
import asyncio
import logging

from fastmcp import FastMCP

from .aggregate import Aggregator
from .db import Store

log = logging.getLogger(__name__)


class AppCache:
    def __init__(self, agg: Aggregator, store: Store):
        self.agg = agg
        self.store = store
        self._apps: dict[tuple, FastMCP] = {}
        self._lock = asyncio.Lock()

    async def _connected(self, sub: str) -> dict[str, bool]:
        out: dict[str, bool] = {}
        for name, svc in self.agg.services.items():
            if not svc.credential_header:
                out[name] = True
            else:
                out[name] = (await self.store.get_credential(sub, name)) is not None
        return out

    async def get(self, sub: str, tier: int) -> FastMCP:
        connected = await self._connected(sub)
        revision = await self.store.get_revision(sub)
        key = (
            sub,
            tier,
            tuple(sorted(k for k, v in connected.items() if v)),
            revision,
        )

        async with self._lock:
            app = self._apps.get(key)
            if app is not None:
                return app
            app = self._build(sub, tier, connected)
            for old in [k for k in self._apps if k[0] == sub and k != key]:
                del self._apps[old]
            self._apps[key] = app
            log.info(
                "built app for %s tier=%d connected=%s rev=%d",
                sub[:8], tier,
                sorted(k for k, v in connected.items() if v), revision,
            )
            return app

    def _build(self, sub: str, tier: int, connected: dict[str, bool]) -> FastMCP:
        app = FastMCP(f"gw-{sub[:8]}-t{tier}")

        for info in self.agg.visible(tier, connected):
            ns_name = info["name"]
            description = info["description"]

            def make(ns_name: str = ns_name, description: str = description):
                async def _tool(**kwargs):
                    return await self.agg.call(sub, ns_name, kwargs, tier)

                _tool.__name__ = ns_name.replace(".", "_")
                _tool.__doc__ = description
                return _tool

            app.tool(name=ns_name, description=description)(make())

        return app
