"""The HTTP endpoint checks who it thinks it is being asked to be.

The gateway's README puts it on ``127.0.0.1`` with a TLS terminator or a
``tailscale serve`` in front. That is exactly the shape a DNS-rebinding attack
targets: a page in the user's browser resolves an attacker-controlled name to
``127.0.0.1`` and asks the loopback gateway to run things. The fix is to refuse a
``Host`` the gateway was not configured to answer, and this file drives the real
ASGI app with hand-built requests to prove the guard is installed and that the
``listen`` block's settings are what decide it.

``httpx`` is not a dependency of this repo, so the ASGI scope is written out by
hand. A request that passes the guard goes on to the MCP handler and comes back
``400`` for the meaningless JSON body -- which is the point: ``400`` means the
guard let it through, ``421`` and ``403`` mean it did not.
"""

from __future__ import annotations

import pytest

from gateway.__main__ import _guard_note
from gateway.config import GatewayConfig
from gateway.upstreams import build_gateway

#: What the MCP handler itself answers for ``{"}`` once the guard is out of the way.
REACHED_THE_SERVER = 400


def guarded_config(*, mode: str = "auto", hosts: list[str] | None = None) -> GatewayConfig:
    """A config whose ``listen`` block is the thing being exercised."""
    listen: dict = {"port": 8000, "host_origin_protection": mode}
    if hosts is not None:
        listen["allowed_hosts"] = hosts
    return GatewayConfig.from_document(
        {
            "listen": listen,
            "upstreams": {"wide": {"transport": "http", "url": "http://wide/mcp"}},
        }
    )


def app_for(config: GatewayConfig):
    """The HTTP app the gateway would really serve, guard included.

    The keyword arguments come from :meth:`GatewayConfig.http_guard_kwargs`, so a
    setting that stops reaching the transport fails here instead of quietly
    leaving the box open.
    """
    gateway = build_gateway(config, lambda _spec: None)
    return gateway.http_app(path="/mcp", **config.http_guard_kwargs())


async def status_of(
    app,
    *,
    host: str,
    origin: str | None = None,
    server: tuple = ("127.0.0.1", 8000),
) -> int:
    """The status code for one request, with the app's lifespan running."""
    headers = [
        (b"host", host.encode()),
        (b"content-type", b"application/json"),
        # What a real MCP client sends, so a passed request reaches the handler
        # proper and answers 400 about its body rather than 406 about its headers.
        (b"accept", b"application/json, text/event-stream"),
    ]
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/mcp",
        "raw_path": b"/mcp",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 54321),
        "server": server,
    }
    seen: dict[str, int] = {}

    async def receive() -> dict:
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message: dict) -> None:
        if message["type"] == "http.response.start":
            seen["status"] = message["status"]

    async with app.router.lifespan_context(app):
        await app(scope, receive, send)
    return seen["status"]


async def test_a_foreign_host_on_a_loopback_gateway_is_answered_421():
    """The rebinding case, with nothing configured at all.

    ``auto`` is the default precisely so an operator who never heard of this
    attack is not exposed by their own README-recommended setup.
    """
    app = app_for(guarded_config())

    assert await status_of(app, host="evil.example") == 421
    assert await status_of(app, host="127.0.0.1:8000") == REACHED_THE_SERVER
    assert await status_of(app, host="localhost:8000") == REACHED_THE_SERVER


async def test_the_names_a_front_end_presents_are_the_ones_allowed():
    """``tailscale serve`` sends the MagicDNS name, so that name must be listed."""
    app = app_for(guarded_config(mode="on", hosts=["mcp.tailnet.example", "god.tailnet.example"]))

    assert await status_of(app, host="mcp.tailnet.example") == REACHED_THE_SERVER
    assert await status_of(app, host="god.tailnet.example") == REACHED_THE_SERVER
    assert await status_of(app, host="attacker.tailnet.example") == 421
    assert await status_of(app, host="evil.example") == 421


async def test_a_glob_covers_a_tailnet_domain():
    app = app_for(guarded_config(mode="on", hosts=["*.tailnet.example"]))

    assert await status_of(app, host="mcp.tailnet.example") == REACHED_THE_SERVER
    assert await status_of(app, host="evil.example") == 421


async def test_a_foreign_origin_is_answered_403():
    """A browser from another site is stopped even when its ``Host`` is fine."""
    app = app_for(guarded_config(mode="on", hosts=["mcp.tailnet.example"]))

    assert await status_of(app, host="mcp.tailnet.example", origin="http://evil.example") == 403
    assert (
        await status_of(app, host="mcp.tailnet.example", origin="http://mcp.tailnet.example")
        == REACHED_THE_SERVER
    )


async def test_off_is_a_real_escape_hatch():
    """A front end that rewrites ``Host`` needs a way to say so, out loud."""
    app = app_for(guarded_config(mode="off"))

    assert await status_of(app, host="evil.example") == REACHED_THE_SERVER


async def test_a_public_bind_still_needs_no_exception_for_its_own_address():
    """The address the socket is bound to is always allowed; a foreign one is not."""
    app = app_for(guarded_config(mode="on", hosts=["mcp.tailnet.example"]))

    assert await status_of(app, host="100.101.102.103", server=("100.101.102.103", 8000)) == REACHED_THE_SERVER
    assert await status_of(app, host="evil.example", server=("100.101.102.103", 8000)) == 421


@pytest.mark.parametrize(("mode", "expected"), [("auto", "auto"), ("on", True), ("off", False)])
def test_every_documented_mode_reaches_the_transport(mode: str, expected):
    """Each mode has to survive ``listen`` -> kwargs -> FastMCP."""
    assert guarded_config(mode=mode).http_guard_kwargs()["host_origin_protection"] == expected
    app_for(guarded_config(mode=mode))


def test_the_startup_line_says_what_the_endpoint_will_accept():
    """An operator decides from that line, so it has to be the real rule.

    The failure it prevents is a gateway behind ``tailscale serve`` answering 421
    to everything: the name is missing from the list, and the operator is looking
    at TLS instead of at ``Host``.
    """
    note = _guard_note(guarded_config(hosts=["1070-d.tailnet.example"]), "127.0.0.1")
    assert "1070-d.tailnet.example" in note
    assert "127.0.0.1" in note and "localhost" in note

    # A bind to every interface is not a name a client sends, so it is not
    # presented as one, and auto is not checking that bind yet.
    public = _guard_note(guarded_config(), "0.0.0.0")
    assert "0.0.0.0" not in public
    assert "auto leaves a public bind unchecked" in public

    assert "off" in _guard_note(guarded_config(mode="off"), "127.0.0.1").lower()
