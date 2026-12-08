import asyncio

import pytest

from gateway.aggregate import Aggregator
from gateway.registry import ServiceSpec


class FakeStore:
    def __init__(self, creds=None):
        self.creds = creds or {}
        self.invalidated = []

    async def get_credential(self, sub, svc):
        return self.creds.get((sub, svc))

    async def mark_invalid(self, sub, svc):
        self.invalidated.append((sub, svc))


def _agg(tier_map, has_cred=True):
    svc = ServiceSpec(
        name="github",
        url="http://x/mcp",
        bearer_token="t",
        credential_header="X-GitHub-Token",
        description="",
        declared_tiers=tier_map,
    )
    store = FakeStore({("u", "github"): "pat"} if has_cred else {})
    agg = Aggregator({"github": svc}, store)
    agg._catalogue = {
        f"github__{name}": {
            "service": "github",
            "tool": name,
            "tier": t,
            "description": "",
            "inputSchema": {},
        }
        for name, t in tier_map.items()
    }
    return agg


def test_visibility_ordinal():
    agg = _agg({"read": 0, "write": 1, "run": 2})
    conn = {"github": True}
    assert {t["name"] for t in agg.visible(0, conn)} == {"github__read"}
    assert {t["name"] for t in agg.visible(1, conn)} == {"github__read", "github__write"}
    assert len(agg.visible(2, conn)) == 3


def test_unconnected_hides_write_but_keeps_read():
    agg = _agg({"read": 0, "write": 1})
    conn = {"github": False}
    assert {t["name"] for t in agg.visible(2, conn)} == {"github__read"}


def test_call_rejects_above_tier():
    agg = _agg({"read": 0, "write": 1})
    with pytest.raises(PermissionError):
        asyncio.run(agg.call("u", "github__write", {}, tier=0))


def test_call_requires_credential_for_write():
    agg = _agg({"read": 0, "write": 1}, has_cred=False)
    with pytest.raises(PermissionError):
        asyncio.run(agg.call("u", "github__write", {}, tier=1))


def test_401_marks_credential_invalid():
    agg = _agg({"read": 0})

    class C:
        text = '{"ok":false,"status":401}'

    class R:
        content = [C()]

    async def fake_call(tool, args, injected):
        return R()

    agg.upstreams["github"].call_tool = fake_call
    asyncio.run(agg.call("u", "github__read", {}, tier=0))
    assert agg.store.invalidated == [("u", "github")]
