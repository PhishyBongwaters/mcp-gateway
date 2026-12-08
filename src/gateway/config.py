from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")

TRANSPORTS = ("http", "stdio")
POLICY_DEFAULTS = ("allow", "deny")


class ConfigError(ValueError):
    """The config file is unreadable, incomplete, or malformed."""


def _expand(value: str) -> str:
    """Substitute ${NAME} and ${NAME:-default} from the environment."""

    def repl(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        found = os.environ.get(name)
        if found is None:
            if default is None:
                raise ConfigError(f"${{{name}}} is set in neither the config nor the environment")
            return default
        return found

    return _ENV.sub(repl, value)


def _expand_deep(node: Any) -> Any:
    if isinstance(node, str):
        return _expand(node)
    if isinstance(node, list):
        return [_expand_deep(item) for item in node]
    if isinstance(node, dict):
        return {key: _expand_deep(value) for key, value in node.items()}
    return node


@dataclass
class PolicySpec:
    """Which of an upstream's tools the gateway exposes.

    ``default`` is what happens to a tool matched by neither list. ``deny`` wins
    over ``allow`` when a tool matches both. Globs are fnmatch patterns matched
    against the upstream's own tool names, before the gateway's namespace
    prefix is applied.
    """

    default: str = "allow"
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()


@dataclass
class UpstreamSpec:
    name: str
    transport: str
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    policy: PolicySpec = field(default_factory=PolicySpec)


@dataclass
class GatewayConfig:
    name: str = "mcp-gateway"
    host: str = "127.0.0.1"
    port: int = 8000
    cache_ttl: float | None = 60.0
    upstreams: dict[str, UpstreamSpec] = field(default_factory=dict)


def _require(mapping: dict[str, Any], key: str, where: str) -> Any:
    if key not in mapping or mapping[key] in (None, ""):
        raise ConfigError(f"{where} is missing required key '{key}'")
    return mapping[key]


def _parse_policy(raw: Any, where: str) -> PolicySpec:
    if raw is None:
        return PolicySpec()
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}.policy must be a mapping")
    default = raw.get("default", "allow")
    if default not in POLICY_DEFAULTS:
        raise ConfigError(f"{where}.policy.default must be one of {POLICY_DEFAULTS}")
    policy = PolicySpec(
        default=default,
        allow=tuple(raw.get("allow") or ()),
        deny=tuple(raw.get("deny") or ()),
    )
    if default == "allow" and not policy.deny and policy.allow:
        # allow-listing under a default-allow policy exposes everything anyway.
        raise ConfigError(
            f"{where}.policy sets 'allow' but defaults to allow; use default: deny to allow-list"
        )
    return policy


def _parse_upstream(name: str, raw: Any) -> UpstreamSpec:
    where = f"upstreams.{name}"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a mapping")

    transport = raw.get("transport")
    if transport not in TRANSPORTS:
        raise ConfigError(f"{where}.transport must be one of {TRANSPORTS}")

    spec = UpstreamSpec(
        name=name,
        transport=transport,
        headers=dict(raw.get("headers") or {}),
        args=list(raw.get("args") or []),
        env=dict(raw.get("env") or {}),
        cwd=raw.get("cwd"),
        policy=_parse_policy(raw.get("policy"), where),
    )

    if transport == "http":
        spec.url = str(_require(raw, "url", where))
    else:
        spec.command = str(_require(raw, "command", where))

    return spec


def load_config(path: str | Path) -> GatewayConfig:
    """Read and validate a gateway config file."""
    path = Path(path)
    if not path.is_file():
        raise ConfigError(f"config file not found: {path}")

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} is not valid YAML: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a mapping at the top level")

    raw = _expand_deep(raw)
    gateway = raw.get("gateway") or {}
    if not isinstance(gateway, dict):
        raise ConfigError("gateway must be a mapping")

    upstreams_raw = raw.get("upstreams") or {}
    if not isinstance(upstreams_raw, dict) or not upstreams_raw:
        raise ConfigError("upstreams must be a non-empty mapping of name -> upstream")

    upstreams = {name: _parse_upstream(name, entry) for name, entry in upstreams_raw.items()}

    cache_ttl = gateway.get("cache_ttl", 60.0)
    return GatewayConfig(
        name=str(gateway.get("name") or "mcp-gateway"),
        host=str(gateway.get("host") or "127.0.0.1"),
        port=int(gateway["port"]) if gateway.get("port") is not None else 8000,
        cache_ttl=None if cache_ttl is None else float(cache_ttl),
        upstreams=upstreams,
    )
