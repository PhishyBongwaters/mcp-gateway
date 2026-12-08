from __future__ import annotations
import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    public_url: str
    db_dsn: str
    credential_key: bytes
    issuer: str
    jwks_url: str
    audience: str
    oidc_client_id: str
    oidc_client_secret: str
    registry_path: str
    log_level: str


def load() -> Settings:
    def req(k: str) -> str:
        v = os.environ.get(k)
        if not v:
            raise SystemExit(f"missing required env var: {k}")
        return v

    return Settings(
        public_url=req("GATEWAY_PUBLIC_URL").rstrip("/"),
        db_dsn=req("GATEWAY_DB_DSN"),
        credential_key=req("CREDENTIAL_ENCRYPTION_KEY").encode(),
        issuer=req("AUTHENTIK_ISSUER"),
        jwks_url=req("AUTHENTIK_JWKS_URL"),
        audience=req("GATEWAY_AUDIENCE"),
        oidc_client_id=req("GATEWAY_OIDC_CLIENT_ID"),
        oidc_client_secret=req("GATEWAY_OIDC_CLIENT_SECRET"),
        registry_path=os.environ.get("REGISTRY_PATH", "/app/registry.yaml"),
        log_level=os.environ.get("LOG_LEVEL", "info"),
    )
