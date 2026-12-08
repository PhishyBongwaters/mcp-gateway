from __future__ import annotations
import asyncpg
from cryptography.fernet import Fernet, InvalidToken

SCHEMA = """
CREATE TABLE IF NOT EXISTS credentials (
    user_sub      TEXT        NOT NULL,
    service       TEXT        NOT NULL,
    ciphertext    BYTEA       NOT NULL,
    status        TEXT        NOT NULL DEFAULT 'valid',
    last_verified TIMESTAMPTZ,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_sub, service)
);

CREATE TABLE IF NOT EXISTS user_tiers (
    user_sub   TEXT PRIMARY KEY,
    tier       INTEGER NOT NULL DEFAULT 0 CHECK (tier BETWEEN 0 AND 2),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS revisions (
    user_sub   TEXT PRIMARY KEY,
    revision   BIGINT NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


class Store:
    def __init__(self, dsn: str, key: bytes):
        self.dsn = dsn
        self.fernet = Fernet(key)
        self._pool: asyncpg.Pool | None = None

    async def start(self):
        self._pool = await asyncpg.create_pool(self.dsn, min_size=1, max_size=8)
        async with self._pool.acquire() as c:
            await c.execute(SCHEMA)

    async def stop(self):
        if self._pool:
            await self._pool.close()

    async def bump_revision(self, sub: str) -> int:
        async with self._pool.acquire() as c:
            row = await c.fetchrow(
                """INSERT INTO revisions (user_sub, revision, updated_at)
                   VALUES ($1, 1, now())
                   ON CONFLICT (user_sub) DO UPDATE
                     SET revision = revisions.revision + 1,
                         updated_at = now()
                   RETURNING revision""",
                sub,
            )
        return row["revision"]

    async def get_revision(self, sub: str) -> int:
        async with self._pool.acquire() as c:
            row = await c.fetchrow(
                "SELECT revision FROM revisions WHERE user_sub=$1", sub
            )
        return row["revision"] if row else 0

    async def put_credential(self, sub: str, service: str, secret: str):
        ct = self.fernet.encrypt(secret.encode())
        async with self._pool.acquire() as c:
            await c.execute(
                """INSERT INTO credentials (user_sub, service, ciphertext,
                                            status, last_verified, updated_at)
                   VALUES ($1, $2, $3, 'valid', now(), now())
                   ON CONFLICT (user_sub, service) DO UPDATE
                     SET ciphertext = EXCLUDED.ciphertext,
                         status = 'valid',
                         last_verified = now(),
                         updated_at = now()""",
                sub, service, ct,
            )
        await self.bump_revision(sub)

    async def get_credential(self, sub: str, service: str) -> str | None:
        async with self._pool.acquire() as c:
            row = await c.fetchrow(
                "SELECT ciphertext, status FROM credentials WHERE user_sub=$1 AND service=$2",
                sub, service,
            )
        if not row or row["status"] != "valid":
            return None
        try:
            return self.fernet.decrypt(bytes(row["ciphertext"])).decode()
        except InvalidToken:
            return None

    async def mark_invalid(self, sub: str, service: str):
        async with self._pool.acquire() as c:
            await c.execute(
                "UPDATE credentials SET status='invalid', updated_at=now() "
                "WHERE user_sub=$1 AND service=$2",
                sub, service,
            )
        await self.bump_revision(sub)

    async def delete_credential(self, sub: str, service: str):
        async with self._pool.acquire() as c:
            await c.execute(
                "DELETE FROM credentials WHERE user_sub=$1 AND service=$2", sub, service
            )
        await self.bump_revision(sub)

    async def get_tier(self, sub: str) -> int | None:
        async with self._pool.acquire() as c:
            row = await c.fetchrow("SELECT tier FROM user_tiers WHERE user_sub=$1", sub)
        return row["tier"] if row else None

    async def set_tier(self, sub: str, tier: int):
        async with self._pool.acquire() as c:
            await c.execute(
                """INSERT INTO user_tiers (user_sub, tier, updated_at)
                   VALUES ($1, $2, now())
                   ON CONFLICT (user_sub) DO UPDATE
                     SET tier = EXCLUDED.tier, updated_at = now()""",
                sub, int(tier),
            )
