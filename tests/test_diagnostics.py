"""
The unreachable-upstream report: does it name the failure a human can fix?

Status codes, DNS and a healthy endpoint all go through a real socket, because
what the diagnostic is *for* is what the transport says. The two cases that take
a firewall or a certificate to produce - a dropped packet and an untrusted
certificate - are driven through the socket layer directly instead of being
skipped, so they stay tested on a machine that cannot produce them.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest
import uvicorn
from fastmcp.utilities.tests import find_available_port
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from gateway.config import UpstreamSpec
from gateway.diagnostics import explain_failure
from test_gateway import echo_server, serve_http


def statuses_app() -> Starlette:
    """One server, one path per interesting answer an upstream can give."""

    async def unauthorized(request):
        if request.headers.get("authorization") == "Bearer right-key":
            return JSONResponse({"ok": True})
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    async def gone(request):
        return JSONResponse({"error": "not found"}, status_code=404)

    async def host_rejected(request):
        return JSONResponse({"error": "wrong host"}, status_code=421)

    async def bad_gateway(request):
        return JSONResponse({"error": "upstream down"}, status_code=502)

    async def teapot(request):
        return JSONResponse({"error": "interesting"}, status_code=418)

    async def silent(request):
        await asyncio.sleep(1.5)
        return JSONResponse({"ok": True})

    return Starlette(
        routes=[
            Route("/auth", unauthorized, methods=["GET", "POST"]),
            Route("/gone", gone, methods=["GET", "POST"]),
            Route("/host", host_rejected, methods=["GET", "POST"]),
            Route("/proxy", bad_gateway, methods=["GET", "POST"]),
            Route("/teapot", teapot, methods=["GET", "POST"]),
            Route("/silent", silent, methods=["GET", "POST"]),
        ]
    )


def _serve(app, name: str) -> tuple[int, threading.Thread]:
    port = find_available_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, name=name, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started:
        if not thread.is_alive() or time.time() > deadline:
            raise RuntimeError("stub server never started")
        time.sleep(0.05)
    return port, thread


@pytest.fixture(scope="module")
def stub_base_url() -> str:
    port, _thread = _serve(statuses_app(), "diagnostics-stub")
    return f"http://127.0.0.1:{port}"


def http_upstream(url: str, **kwargs) -> UpstreamSpec:
    return UpstreamSpec(name="probe", transport="http", url=url, timeout=1.0, **kwargs)


@pytest.mark.parametrize(
    ("path", "expect"),
    [
        ("/gone", "nothing is mounted at that path"),
        ("/host", "rejected the Host header"),
        ("/proxy", "a proxy in front of it answered"),
        ("/teapot", "HTTP 418"),
    ],
)
def test_a_status_code_becomes_the_thing_to_fix(stub_base_url, path, expect):
    assert expect in explain_failure(http_upstream(stub_base_url + path), timeout=2.0)


def test_a_rejected_key_says_so_without_blaming_the_network(stub_base_url):
    why = explain_failure(http_upstream(stub_base_url + "/auth", headers={"Authorization": "Bearer wrong"}))
    assert "credentials" in why


def test_the_probe_sends_the_upstreams_headers(stub_base_url):
    """With the right key the transport is fine, so the message has to point above it."""
    why = explain_failure(http_upstream(stub_base_url + "/auth", headers={"Authorization": "Bearer right-key"}))
    assert "above the transport" in why


def test_an_address_that_goes_quiet_after_connecting_says_so(stub_base_url):
    why = explain_failure(http_upstream(stub_base_url + "/silent"), timeout=0.2)
    assert "said nothing" in why


def test_a_name_that_does_not_resolve_says_the_name():
    why = explain_failure(http_upstream("http://watcher-that-is-not-here.invalid/mcp"), timeout=2.0)
    assert "does not resolve" in why
    assert "watcher-that-is-not-here.invalid" in why


def fail_connect(monkeypatch, error: BaseException) -> None:
    """Make every dial by the diagnostic raise, without waiting for a real network."""

    def create_connection(address, **kwargs):
        raise error

    monkeypatch.setattr(socket, "create_connection", create_connection)


def test_a_refused_port_is_reported_as_an_unused_port(monkeypatch):
    """The machine is up and the port is empty: start the server, not the machine."""
    fail_connect(monkeypatch, ConnectionRefusedError())
    why = explain_failure(http_upstream("http://192.168.2.20:8000/mcp"), timeout=0.5)
    assert "nothing listens on 192.168.2.20:8000" in why


def test_dropped_packets_are_not_reported_as_an_unused_port(monkeypatch):
    """The LAN case: no RST comes back, so say it was never answered, not unused."""
    fail_connect(monkeypatch, TimeoutError())
    why = explain_failure(http_upstream("http://192.168.2.20:9999/mcp"), timeout=0.5)
    assert "192.168.2.20:9999 never answered" in why
    assert "nothing listens" not in why


def test_an_untrusted_certificate_says_how_to_trust_it(monkeypatch):
    """A tailnet box with its own CA fails here, and verify is the fix."""

    @contextlib.contextmanager
    def reachable(address, **kwargs):
        with socket.socket() as unused:
            yield unused

    def urlopen(request, **kwargs):
        raise urllib.error.URLError(ssl.SSLCertVerificationError(18, "certificate verify failed"))

    monkeypatch.setattr(socket, "create_connection", reachable)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    why = explain_failure(http_upstream("https://god.tail8977ff.ts.net/mcp"), timeout=0.5)
    assert "certificate" in why
    assert "verify" in why


def test_a_live_mcp_endpoint_is_not_called_broken():
    """The probe must not invent a problem where the transport is healthy."""
    port, _thread = serve_http(echo_server().http_app(path="/mcp"))
    why = explain_failure(http_upstream(f"http://127.0.0.1:{port}/mcp"), timeout=5.0)
    assert "answers the MCP handshake" in why


def test_a_stdio_command_that_is_not_there_says_the_command():
    spec = UpstreamSpec(name="probe", transport="stdio", command="definitely-not-an-executable")
    assert "not an executable" in explain_failure(spec)


def test_a_real_stdio_command_gets_no_diagnostic():
    spec = UpstreamSpec(name="probe", transport="stdio", command=sys.executable)
    assert explain_failure(spec) == ""
