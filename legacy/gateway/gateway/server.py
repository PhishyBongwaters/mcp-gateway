from __future__ import annotations
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import connect
from .aggregate import Aggregator
from .apps import AppCache
from .auth import AuthError, TokenValidator
from .config import load as load_settings
from .db import Store
from .registry import load_registry

logging.basicConfig(level="INFO")
log = logging.getLogger(__name__)

settings = load_settings()
validator = TokenValidator(settings)
store = Store(settings.db_dsn, settings.credential_key)
services = load_registry(settings.registry_path)
agg = Aggregator(services, store)
apps = AppCache(agg, store)

_mcp_apps: dict[tuple, object] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    await store.start()
    await agg.refresh()
    connect.wire(settings, store, validator)
    yield
    await store.stop()


app = FastAPI(lifespan=lifespan)
app.include_router(connect.router)


@app.get("/health")
async def health():
    return {"ok": True, "services": sorted(services), "tools": len(agg._catalogue)}


@app.get("/.well-known/oauth-protected-resource")
async def prm():
    return {
        "resource": settings.public_url,
        "authorization_servers": [settings.issuer.rstrip("/")],
        "bearer_methods_supported": ["header"],
        "scopes_supported": ["openid", "profile", "email", "offline_access", "mcp"],
    }


async def _get_mcp_asgi(sub: str, tier: int):
    uapp = await apps.get(sub, tier)
    key = (sub, tier, id(uapp))
    if key not in _mcp_apps:
        _mcp_apps[key] = uapp.http_app(path="/mcp", transport="streamable-http")
    return _mcp_apps[key]


async def dispatch_mcp(request: Request):
    authz = request.headers.get("authorization", "")
    prm_url = f"{settings.public_url}/.well-known/oauth-protected-resource"

    if not authz.lower().startswith("bearer "):
        return JSONResponse(
            {"error": "unauthorized"},
            status_code=401,
            headers={"WWW-Authenticate": f'Bearer resource_metadata="{prm_url}"'},
        )

    try:
        claims = validator.validate(authz[7:].strip())
    except AuthError as exc:
        return JSONResponse(
            {"error": "invalid_token", "detail": str(exc)},
            status_code=401,
            headers={
                "WWW-Authenticate": (
                    f'Bearer error="invalid_token", resource_metadata="{prm_url}"'
                )
            },
        )

    sub = claims["sub"]
    db_tier = await store.get_tier(sub)
    token_tier = TokenValidator.tier(claims)
    tier = token_tier if db_tier is None else min(token_tier, db_tier)

    asgi = await _get_mcp_asgi(sub, tier)
    return await asgi(request.scope, request.receive, request._send)


app.add_route("/mcp", dispatch_mcp, methods=["GET", "POST", "DELETE", "OPTIONS"])
