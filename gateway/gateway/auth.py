from __future__ import annotations
import time
import jwt
from jwt import PyJWKClient

from .config import Settings


class AuthError(Exception):
    pass


class TokenValidator:
    def __init__(self, cfg: Settings):
        self.cfg = cfg
        self._jwks = PyJWKClient(cfg.jwks_url, cache_jwk_set=True, lifespan=300)

    def validate(self, token: str) -> dict:
        try:
            key = self._jwks.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256", "ES256"],
                issuer=self.cfg.issuer,
                audience=self.cfg.audience,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
                leeway=30,
            )
        except jwt.PyJWTError as exc:
            raise AuthError(str(exc)) from exc

        if claims["exp"] < time.time():
            raise AuthError("expired")
        if not claims.get("sub"):
            raise AuthError("no subject")
        return claims

    def validate_for_audience(self, token: str, audience: str) -> dict:
        key = self._jwks.get_signing_key_from_jwt(token).key
        return jwt.decode(
            token,
            key,
            algorithms=["RS256", "ES256"],
            issuer=self.cfg.issuer,
            audience=audience,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            leeway=30,
        )

    @staticmethod
    def tier(claims: dict) -> int:
        try:
            return max(0, min(2, int(claims.get("mcp_tier", 0))))
        except (TypeError, ValueError):
            return 0
