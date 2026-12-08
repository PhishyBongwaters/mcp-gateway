"""Single endpoint MCP gateway: register upstream MCP servers, route tool calls to them."""

from .config import ConfigError, GatewayConfig, load_config
from .upstreams import build_gateway, client_factory, register_upstream

__all__ = [
    "ConfigError",
    "GatewayConfig",
    "build_gateway",
    "client_factory",
    "load_config",
    "register_upstream",
]
