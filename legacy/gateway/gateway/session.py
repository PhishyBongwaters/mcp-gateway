from __future__ import annotations
import time
import jwt
from fastapi import Request

from .config import Settings

COOKIE = "gw_session"
TTL = 8 * 3600


def issue(cfg: Settings, claims: dict) -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": claims["sub"],
            "tier": claims.get("mcp_tier", 0),
            "name": claims.get("preferred_username") or claims.get("email") or claims["sub"],
            "exp": now + TTL,
            "iat": now,
        },
        cfg.credential_key,
        algorithm="HS256",
    )


def read(cfg: Settings, request: Request) -> dict | None:
    raw = request.cookies.get(COOKIE)
    if not raw:
        return None
    try:
        claims = jwt.decode(raw, cfg.credential_key, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    if claims.get("exp", 0) < time.time():
        return None
    return claims


def clear(response):
    response.delete_cookie(COOKIE, path="/")
