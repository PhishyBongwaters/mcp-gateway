from __future__ import annotations
import logging

from .db import Store
from .registry import ServiceSpec
from .upstream import Upstream

log = logging.getLogger(__name__)
SEP = "__"


class Aggregator:
    def __init__(self, services: dict[str, ServiceSpec], store: Store):
        self.services = services
        self.store = store
        self.upstreams = {
            n: Upstream(n, s.url, s.bearer_token) for n, s in services.items()
        }
        self._catalogue: dict[str, dict] = {}

    async def refresh(self):
        catalogue: dict[str, dict] = {}
        for name, svc in self.services.items():
            try:
                live = await self.upstreams[name].list_tools()
            except Exception as exc:
                log.warning("upstream %s unavailable: %s", name, exc)
                continue
            live_by_name = {t["name"]: t for t in live}
            for tool_name, tier in svc.declared_tiers.items():
                if tool_name not in live_by_name:
                    log.warning(
                        "declared tool %s/%s not advertised upstream", name, tool_name
                    )
                    continue
                t = live_by_name[tool_name]
                catalogue[f"{name}{SEP}{tool_name}"] = {
                    "service": name,
                    "tool": tool_name,
                    "tier": tier,
                    "description": t.get("description") or "",
                    "inputSchema": t.get("inputSchema") or {},
                }
            unlisted = set(live_by_name) - set(svc.declared_tiers)
            if unlisted:
                log.warning(
                    "upstream %s advertises undeclared tools %s (excluded)",
                    name, sorted(unlisted),
                )
        self._catalogue = catalogue
        log.info(
            "catalogue: %d tools across %d services",
            len(catalogue), len(self.services),
        )

    def visible(self, tier: int, connected: dict[str, bool]) -> list[dict]:
        out = []
        for ns_name, info in self._catalogue.items():
            if info["tier"] > tier:
                continue
            svc = self.services[info["service"]]
            if svc.credential_header and not connected.get(info["service"], False):
                if info["tier"] > 0:
                    continue
            out.append({**info, "name": ns_name})
        return out

    async def call(self, user_sub: str, namespaced: str, args: dict, tier: int):
        info = self._catalogue.get(namespaced)
        if not info:
            raise KeyError(f"unknown tool {namespaced}")
        if info["tier"] > tier:
            raise PermissionError(f"tier {tier} cannot call {namespaced}")

        svc = self.services[info["service"]]
        injected: dict[str, str] = {}
        if svc.credential_header:
            secret = await self.store.get_credential(user_sub, info["service"])
            if secret:
                injected[svc.credential_header] = secret
            elif info["tier"] > 0:
                raise PermissionError(
                    f"{info['service']} requires a connected credential for this tool"
                )

        try:
            result = await self.upstreams[info["service"]].call_tool(
                info["tool"], args, injected or None
            )
        except Exception as exc:
            log.warning("upstream call failed %s: %s", namespaced, exc)
            raise

        if _looks_like_401(result) and svc.credential_header:
            await self.store.mark_invalid(user_sub, info["service"])
            log.warning(
                "credential for %s/%s marked invalid (401)", user_sub, info["service"]
            )
        return result


def _looks_like_401(result) -> bool:
    try:
        content = getattr(result, "content", None) or []
        for c in content:
            text = getattr(c, "text", "") or ""
            if '"status": 401' in text or '"status":401' in text:
                return True
        if isinstance(result, dict) and result.get("status") == 401:
            return True
    except Exception:
        pass
    return False
