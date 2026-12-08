"""Why an upstream could not be reached, in words that name the fix.

The MCP client reports every transport failure the same way: an
``MCPError: Server returned an error response`` with no status, and a refused
port shows up as a timeout. So a wrong API key, a machine that is asleep and a
tunnel that routes to nothing all look identical in the log, which is exactly
the situation when you are wiring up a fleet and three boxes are down for three
different reasons.

This module asks the transport directly and translates what comes back. It is a
second opinion for a human, used by the CLI's ``tools`` listing; the serving
path never calls it, so a broken upstream costs no extra requests while running.

Only the standard library is used here on purpose: the probe has to work no
matter which HTTP client the MCP stack in this environment happens to depend on.
"""

from __future__ import annotations

import json
import shutil
import socket
import ssl
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .config import UpstreamSpec

#: Long enough for a tailnet round trip, short enough to keep a listing moving.
PROBE_TIMEOUT = 5.0

_HANDSHAKE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "mcp-gateway-diagnostic", "version": "0"},
    },
}

#: Status -> what to do about it, in the order a reader would want to see it.
_STATUS = {
    400: "it did not accept the MCP handshake: check the url is the MCP endpoint, not the host root",
    401: "it wants credentials the gateway did not present, or rejected the ones it did",
    403: "it refused the credentials the gateway presented",
    404: "nothing is mounted at that path: check the url ends at the server's MCP route",
    405: "the endpoint rejects POST, so it is not a streamable-HTTP MCP endpoint",
    421: "it rejected the Host header: the name you dial is not in its allowed hosts",
    502: "a proxy in front of it answered but the server behind it did not: it is probably not running",
    503: "it is not accepting requests right now",
}


def explain_failure(spec: UpstreamSpec, timeout: float | None = None) -> str:
    """One line about what is wrong with ``spec``, or empty if nothing is obvious."""
    budget = timeout if timeout is not None else PROBE_TIMEOUT
    if spec.transport == "stdio":
        return _explain_stdio(spec)
    if spec.transport == "http":
        return _explain_http(spec, budget)
    return ""


def _explain_stdio(spec: UpstreamSpec) -> str:
    command = spec.command or ""
    if shutil.which(command):
        return ""
    return f"{command!r} is not an executable on this machine"


def _explain_http(spec: UpstreamSpec, timeout: float) -> str:
    url = spec.url or ""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if not host:
        return f"{url!r} has no host to dial"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    address = f"{host}:{port}"

    # Dial it by hand first: urllib reports a refused port, a dropped packet and
    # a bad name with the same one-line URLError, and those three have different
    # fixes.
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
    except socket.gaierror:
        return f"{host!r} does not resolve from this machine"
    except TimeoutError:
        return f"{address} never answered: the machine is asleep, or a firewall is dropping the packets"
    except ConnectionRefusedError:
        return f"nothing listens on {address}: the server is not running on that port"
    except OSError as exc:
        return f"could not open a socket to {address}: {type(exc).__name__}: {exc}"

    request = urllib.request.Request(
        url,
        data=json.dumps(_HANDSHAKE).encode("utf-8"),
        headers=_headers(spec),
        method="POST",
    )
    kwargs: dict = {"timeout": timeout}
    if parts.scheme == "https":
        kwargs["context"] = _ssl_context(spec.verify)

    try:
        with urllib.request.urlopen(request, **kwargs) as response:
            status = response.status
    except urllib.error.HTTPError as exc:  # a real answer with a bad status: the useful case
        status = exc.code
    except TimeoutError:
        return f"{address} took the connection and then said nothing: the server is hung or the tunnel has nothing behind it"
    except urllib.error.URLError as exc:
        reason = str(exc.reason)
        if "certificate" in reason.lower():
            return f"{address} speaks TLS with a certificate this machine does not trust: use verify to point at its CA"
        return f"the connection to {address} broke mid-request: {reason}"
    except OSError as exc:
        return f"the request to {address} failed: {type(exc).__name__}: {exc}"

    hint = _STATUS.get(status)
    if hint:
        return f"HTTP {status} from {address} - {hint}"
    if status >= 400:
        return f"HTTP {status} from {address}"
    return f"{address} answers the MCP handshake, so the failure is above the transport"


def _headers(spec: UpstreamSpec) -> dict[str, str]:
    return {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
        **(spec.headers or {}),
    }


def _ssl_context(verify: bool | str | None) -> ssl.SSLContext:
    """Mirror the upstream's ``verify`` setting for the probe."""
    if verify is False:
        return ssl._create_unverified_context()
    if isinstance(verify, str) and verify:
        return ssl.create_default_context(cafile=verify)
    return ssl.create_default_context()
