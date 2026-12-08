from __future__ import annotations
import os
import re
from dataclasses import dataclass, field

import yaml

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand(v: str) -> str:
    def repl(m: re.Match[str]) -> str:
        name = m.group(1)
        if name not in os.environ:
            raise SystemExit(f"registry references unset env var {name}")
        return os.environ[name]

    return _ENV.sub(repl, v)


@dataclass
class ServiceSpec:
    name: str
    url: str
    bearer_token: str | None
    credential_header: str | None
    description: str
    declared_tiers: dict[str, int] = field(default_factory=dict)


def load_registry(path: str) -> dict[str, ServiceSpec]:
    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    services: dict[str, ServiceSpec] = {}
    for name, s in (raw.get("services") or {}).items():
        cred = s.get("credential") or {}
        declared = {
            tn: int(t.get("tier", 0)) for tn, t in (s.get("tools") or {}).items()
        }
        services[name] = ServiceSpec(
            name=name,
            url=_expand(s["url"]),
            bearer_token=_expand(s["bearer_token"]) if s.get("bearer_token") else None,
            credential_header=cred.get("header") if cred.get("kind") == "header" else None,
            description=(s.get("description") or "").strip(),
            declared_tiers=declared,
        )
    return services
