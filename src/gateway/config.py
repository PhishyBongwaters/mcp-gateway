"""Gateway configuration: one YAML file describing upstreams, aliases and rules.

Loaded with :func:`load_config`. Values may contain ``${VAR}`` or
``${VAR:-default}`` references, expanded from the environment at load time so
credentials never have to live in the file. A ``.env`` beside the config (or the
file named by ``--env``) supplies what the process environment does not already
set, so one key file can serve both the gateway and an upstream on the same box.

The schema is deliberately small::

    name: mcp-gateway
    listen:
      host: 127.0.0.1
      port: 8000
      host_origin_protection: auto    # auto | on | off
      allowed_hosts: [mcp.tailnet.example]   # plus ${VAR}, for Host headers

    upstreams:
      calc:                     # reachable as calc_<tool>
        transport: stdio | http
        command/args/env/cwd    # stdio
        url/headers             # http
        policy: {...}           # which of its tools to expose

      watchers:                 # one tool surface, many machines
        transport: alias
        alias_of: {watcher-god: god, watcher-athena: athena}
        expose: {god: ["ping", "system_snapshot"]}
        default_target: god
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_PORT = 8000

#: Exactly two forms are references: ``${NAME}`` and ``${NAME:-fallback}``.
#: Anything else that opens with ``${`` is left unmatched on purpose, so
#: :func:`expand_env` can report it instead of inventing a value for it.
_ENV = re.compile(r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?::-(?P<default>[^}]*))?\}")
_ENV_OPEN = re.compile(r"\$\{")
_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

#: Sentinel ``arg`` path meaning "the tool's whole arguments object".
ALL_ARGS = "$"

#: Transports a gateway can speak to an upstream. ``alias`` is not a transport
#: at all: it is a tool surface shared by several already-defined upstreams.
TRANSPORTS = ("stdio", "http", "alias")

#: How strictly the HTTP endpoint checks the ``Host`` and ``Origin`` headers it
#: is handed. ``auto`` is the documented shape: a gateway listening on
#: ``127.0.0.1`` behind a TLS terminator is exactly what a browser, and so a
#: DNS-rebinding attack, can be pointed at, and the check is what stops it.
#: ``off`` is the escape hatch for a front end that rewrites ``Host``.
HOST_GUARD_MODES = ("auto", "on", "off")

_HOST_GUARD: dict[str, bool | str] = {
    "auto": "auto",
    "on": True,
    "true": True,
    "off": False,
    "false": False,
}

#: YAML spells ``on`` and ``off`` as booleans, so the boolean spellings are
#: folded back into the mode names the documentation uses.
_GUARD_SPELLING = {"true": "on", "false": "off"}


class ConfigError(ValueError):
    """The configuration file is malformed or refers to an undefined upstream."""


def expand_env(value: str, where: str = "") -> str:
    """Expand ``${VAR}`` and ``${VAR:-default}`` against the environment.

    **The environment wins, with or without a default.** A default is what the
    value is when nothing is set; it is not a way to ignore a variable somebody
    set on purpose. A key file beside the config is usually shared with the
    upstream it belongs to, and a stale fallback in the YAML silently outranking
    a rotated token is the worse failure of the two.

    An unset variable with no default is an error that names the variable.
    Expanding it to the empty string instead turns a forgotten key into a 401
    from an upstream, which reads like an authentication problem rather than the
    one line the environment is missing. Write ``${VAR:-}`` when empty is the
    value you want; a variable that is set to empty counts as unset, which is
    what makes ``TOKEN=`` in a key file fail here instead of in flight.

    A ``${`` that is not a whole, well-formed reference is an error too, since
    the alternative is sending ``${TOKEN-}`` to an upstream as a literal bearer
    token. Only the config text is checked: a value that came from the
    environment is never re-expanded, so a token containing ``${`` stays a token.
    """
    prefix = f"{where}: " if where else ""
    matched: list[tuple[int, int]] = []

    def replace(match: re.Match[str]) -> str:
        matched.append(match.span())
        name = match.group("name")
        value = os.environ.get(name)
        if value:
            return value
        default = match.group("default")
        if default is not None:
            return default
        if value is not None:
            raise ConfigError(
                f"{prefix}${{{name}}} is set to an empty value. Write ${{{name}:-}} if "
                "empty is what you mean; otherwise the line that sets it is the bug."
            )
        raise ConfigError(
            f"{prefix}${{{name}}} is not set. Set it, or give it a default as "
            f"${{{name}:-value}} (${{{name}:-}} for empty)."
        )

    expanded = _ENV.sub(replace, value)
    if typo := _dangling_reference(value, matched):
        raise ConfigError(
            f"{prefix}{typo!r} is not a reference this gateway can expand. Write "
            "${NAME} or ${NAME:-fallback}; a value that still contains ${...} "
            "would reach an upstream as those exact characters."
        )
    return expanded


def _dangling_reference(text: str, matched: Sequence[tuple[int, int]]) -> str | None:
    """The first ``${`` in the *original* text no reference covered, if any.

    Scanning the input rather than the result is the point: it catches the
    near-miss forms (``${TOKEN-}``, ``${1BAD}``, an unterminated ``${TOKEN``)
    without ever re-reading a substituted value. ``re.sub`` reports matches in
    ascending order and they never overlap, so one forward walk is enough.
    """
    position = 0
    for start, end in matched:
        if found := _ENV_OPEN.search(text, position, start):
            return _snippet(text, found.start())
        position = end
    if found := _ENV_OPEN.search(text, position):
        return _snippet(text, found.start())
    return None


def _snippet(text: str, start: int, width: int = 24) -> str:
    return text[start : start + width] + ("…" if start + width < len(text) else "")


#: Read for unset variables when a config is loaded, unless told otherwise.
DEFAULT_ENV_FILENAME = ".env"

_ENV_ASSIGNMENT = re.compile(r"^(?:export\s+)?(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<value>.*)$")


def read_env_file(path: str | Path) -> dict[str, str]:
    """Read a ``KEY=value`` file: the format every watcher already keeps its key in.

    Lines that are not an assignment are skipped rather than rejected, because
    the file in question is often the upstream's own ``.env`` and full of
    settings this gateway will never ask for. A value is everything after the
    first ``=``, with one layer of matching quotes removed. There are no inline
    comments and no ``${}`` inside values: an API key is a bearer token, and
    tokens are made of punctuation.
    """
    values: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read env file {path}: {exc}") from exc
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_ASSIGNMENT.match(stripped)
        if match is None:
            continue
        value = match.group("value").strip()
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[match.group("name")] = value
    return values


def _env_file_for(config_path: Path, env_file: str | Path | None) -> Path | None:
    """Which env file this config gets, if any. Naming one makes it mandatory."""
    if env_file is not None:
        path = Path(env_file)
        if not path.is_file():
            raise ConfigError(f"env file not found: {path}")
        return path
    sidecar = config_path.parent / DEFAULT_ENV_FILENAME
    return sidecar if sidecar.is_file() else None


@contextmanager
def _env_file_scope(values: Mapping[str, str]) -> Iterator[None]:
    """Make ``values`` visible to ``${VAR}`` expansion, without overriding the real environment.

    The environment wins: someone who sets a variable on the command line means
    to win against a file. Keys added here are removed again on the way out, so
    reading a config never changes what a later upstream subprocess inherits.
    """
    added = [name for name in values if name not in os.environ]
    for name in added:
        os.environ[name] = values[name]
    try:
        yield
    finally:
        for name in added:
            del os.environ[name]


def _as_mapping(value: Any, what: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigError(f"{what} must be a mapping, got {type(value).__name__}")
    return {str(k): v for k, v in value.items()}


def _as_str_list(value: Any, what: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ConfigError(f"{what} must be a list of strings, got {type(value).__name__}")
    return [str(item) for item in value]


def _as_verify(value: Any, what: str) -> bool | str | None:
    """TLS verification for an https upstream: false, or a CA file to trust.

    Tailnet addresses usually serve a certificate the gateway's trust store does
    not already hold, so both escape hatches belong in config rather than in an
    environment variable someone has to remember.
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if not isinstance(value, str):
        raise ConfigError(f"{what} must be true, false, or a path to a CA file, got {value!r}")
    text = _expand(value, what)
    return None if text is None or text.strip().lower() in ("", "default") else text


def _as_env_list(value: Any, what: str) -> list[str]:
    """A list of strings with ``${VAR}`` expanded, for values that reach a process."""
    return [_expand(item, what) for item in _as_str_list(value, what)]


def _as_guard(value: Any, what: str) -> str:
    """The Host/Origin protection mode, as a key of :data:`HOST_GUARD_MODES`.

    ``true`` and ``false`` are accepted because YAML turns an unquoted ``true``
    into a boolean, and a config error about a boolean in a place that wants
    ``on`` or ``off`` would be a needless insult.
    """
    if value is None or value == "":
        return "auto"
    mode = str(value).strip().lower()
    if mode not in _HOST_GUARD:
        raise ConfigError(f"{what} must be one of {', '.join(HOST_GUARD_MODES)}, got {str(value)!r}")
    return _GUARD_SPELLING.get(mode, mode)


def _as_float(value: Any, what: str, *, allow_zero: bool = False) -> float | None:
    if value is None or value == "":
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{what} must be a number of seconds, got {value!r}") from exc
    if seconds < 0 or (seconds == 0 and not allow_zero):
        qualifier = "zero or greater" if allow_zero else "greater than zero"
        raise ConfigError(f"{what} must be {qualifier}, got {seconds}")
    return seconds


# --------------------------------------------------------------------------- #
# argument rules
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ArgRule:
    """A rule about the *arguments* of a tool call, not the tool's name.

    Tool-name policy cannot express "``read_text`` may open ``/var/log/**`` but
    not ``~/.ssh``", and for a server whose ``run`` tool executes arbitrary
    commands on three machines that gap is the whole security question.

    ``arg`` is a dotted path into the arguments object (``path``,
    ``filter.kind``, ``targets.0.name``) or :data:`ALL_ARGS` for the whole
    object. The value found there is compared as a string: scalars via
    ``str()``, objects and lists via sorted, compact JSON, which is what makes
    one-line rules against an entire call possible.

    ``tool`` is matched case-sensitively against the **public** tool or prompt
    name, i.e. with the gateway's prefix applied (``calc_add``,
    ``watchers_run``, ``wide_triage``), because rules live next to the endpoint a
    client talks to, not next to a backend.
    """

    tool: str = "*"
    arg: str = ALL_ARGS
    match: str | None = None
    equals: str | None = None
    contains: tuple[str, ...] = ()
    deny: bool = True
    reason: str = ""

    def describes(self, tool_name: str) -> bool:
        """Whether this rule speaks for ``tool_name``, as a case-sensitive glob."""
        return fnmatch.fnmatchcase(tool_name, self.tool)

    def explains(self) -> str:
        return self.reason or f"{self.tool}({self.arg}) is {'denied' if self.deny else 'required'}"


def _arg_rule_from(raw: Any, where: str) -> ArgRule:
    """Parse one rule. Deliberately strict: a typo'd key is a silent policy hole."""
    data = _as_mapping(raw, f"{where}: rule")
    unknown = sorted(set(data) - {"tool", "arg", "match", "equals", "contains", "deny", "reason"})
    if unknown:
        raise ConfigError(f"{where}: unknown key(s) {', '.join(unknown)}; use tool/arg/match/equals/contains/deny/reason")

    contains = _as_str_list(data.get("contains"), f"{where}: contains")
    rule = ArgRule(
        tool=str(data.get("tool", "*")),
        arg=str(data.get("arg", ALL_ARGS)),
        match=_expand_str(data.get("match"), f"{where}: match"),
        equals=_expand_str(data.get("equals"), f"{where}: equals"),
        contains=tuple(_expand(item, f"{where}: contains") for item in contains),
        deny=bool(data.get("deny", True)),
        reason=str(data.get("reason", "")),
    )
    if not (rule.match or rule.equals or rule.contains):
        raise ConfigError(f"{where}: a rule needs one of match, equals or contains")
    return rule


def _expand_str(value: Any, where: str = "") -> str | None:
    return None if value is None else _expand(value, where)


def _expand(value: Any, where: str = "") -> str:
    return expand_env(str(value), where)


# --------------------------------------------------------------------------- #
# tool policy
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PolicySpec:
    """Which of an upstream's components the gateway exposes.

    One allow/deny set covers all four MCP surfaces an upstream can publish --
    tools, prompts, resources and resource templates -- because they are the
    same decision made about the same machine. A bare name matches a tool or
    prompt; a URI pattern like ``secrets://*`` matches resources and templates.

    ``default: deny`` is an allowlist, ``default: allow`` is a denylist, and
    patterns are case-sensitive. ``args`` holds :class:`ArgRule` entries, written
    against the upstream's own tool names; :func:`~gateway.upstreams.collect_arg_rules`
    adds the public prefix those rules are matched under at call time.
    """

    default: str = "allow"
    allow: list[str] = field(default_factory=list)
    deny: list[str] = field(default_factory=list)
    args: list[ArgRule] = field(default_factory=list)

    @classmethod
    def from_raw(cls, raw: Any, *, where: str) -> PolicySpec:
        data = _as_mapping(raw, f"{where}: policy")
        unknown = sorted(set(data) - {"default", "allow", "deny", "args"})
        if unknown:
            raise ConfigError(f"{where}: unknown key(s) {', '.join(unknown)}; policy accepts default, allow, deny, args")

        default = str(data.get("default", "allow")).strip().lower()
        if default not in ("allow", "deny"):
            raise ConfigError(f"{where}: policy.default must be 'allow' or 'deny', got {default!r}")

        allow = _as_str_list(data.get("allow"), f"{where}: policy.allow")
        if default == "allow" and allow:
            # Listing tools that are already allowed reads like a lockdown and is not one.
            raise ConfigError(f"{where}: policy.allow with policy.default: allow exposes everything; use default: deny")

        return cls(
            default=default,
            allow=allow,
            deny=_as_str_list(data.get("deny"), f"{where}: policy.deny"),
            args=[
                _arg_rule_from(rule, f"{where}: policy.args[{index}]")
                for index, rule in enumerate(data.get("args") or [])
            ],
        )


# --------------------------------------------------------------------------- #
# upstreams
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class UpstreamSpec:
    """How to reach one MCP server and which of its tools to expose."""

    name: str
    transport: str = "stdio"
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    verify: bool | str | None = None
    policy: PolicySpec = field(default_factory=PolicySpec)
    timeout: float | None = None
    ttl: float | None = None
    enabled: bool = True

    @classmethod
    def from_raw(cls, name: str, raw: Any) -> UpstreamSpec:
        data = _as_mapping(raw, f"upstream {name!r}")
        known = {
            "transport",
            "command",
            "args",
            "env",
            "cwd",
            "url",
            "headers",
            "verify",
            "policy",
            "timeout",
            "ttl",
            "enabled",
            "note",
        }
        unknown = sorted(set(data) - known)
        if unknown:
            raise ConfigError(f"upstream {name!r}: unknown key(s) {', '.join(unknown)}")

        transport = str(data.get("transport", "stdio")).strip().lower()
        if transport not in TRANSPORTS:
            raise ConfigError(f"upstream {name!r}: transport must be one of {', '.join(TRANSPORTS)}, got {transport!r}")

        spec = cls(
            name=name,
            transport=transport,
            command=_expand_str(data.get("command"), f"upstream {name!r}: command"),
            args=_as_env_list(data.get("args"), f"upstream {name!r}: args"),
            env={
                str(k): _expand(v, f"upstream {name!r}: env.{k}")
                for k, v in _as_mapping(data.get("env"), f"upstream {name!r}: env").items()
            },
            cwd=_expand_str(data.get("cwd"), f"upstream {name!r}: cwd"),
            url=_expand_str(data.get("url"), f"upstream {name!r}: url"),
            headers={
                str(k): _expand(v, f"upstream {name!r}: headers.{k}")
                for k, v in _as_mapping(data.get("headers"), f"upstream {name!r}: headers").items()
            },
            verify=_as_verify(data.get("verify"), f"upstream {name!r}: verify"),
            policy=PolicySpec.from_raw(data.get("policy"), where=f"upstream {name!r}"),
            timeout=_as_float(data.get("timeout"), f"upstream {name!r}: timeout"),
            ttl=_as_float(data.get("ttl"), f"upstream {name!r}: ttl", allow_zero=True),
            enabled=bool(data.get("enabled", True)),
        )
        spec._validate()
        return spec

    def _validate(self) -> None:
        if self.transport == "alias":
            raise ConfigError(f"upstream {self.name!r}: transport 'alias' needs alias_of; see AliasSpec")
        if self.transport == "stdio" and not self.command:
            raise ConfigError(f"upstream {self.name!r}: transport stdio needs a command")
        if self.transport == "http" and not self.url:
            raise ConfigError(f"upstream {self.name!r}: transport http needs a url")


@dataclass(frozen=True)
class AliasSpec:
    """Several upstreams, one tool surface, one routing argument.

    Three instances of the same server advertising the same tool list is not
    three tool surfaces: it is the same tools three times over, the names
    differing only by hostname,
    and the model has to read them all to decide where a call goes. An alias
    publishes each tool once with an extra required argument (``target``) whose
    enum is the fleet, and the gateway removes that argument before forwarding.

    ``alias_of`` maps each member upstream to the label clients type
    (``watcher-god: god`` means ``target: god``). Members are hidden behind the
    alias unless listed in ``own_namespace``, so the surface stays one row per
    tool while power users can still reach ``watcher_athena_run`` directly.

    ``aggregate`` maps a published suffix to one upstream tool the gateway
    calls on EVERY member at once (``{fleet_snapshot: system_snapshot}``
    publishes ``<prefix>_fleet_snapshot``): one call, one small result per
    target, an offline member as one error entry instead of a failed call.
    Results are cached for ``aggregate_ttl`` seconds (default 30, 0 = never).
    """

    name: str
    alias_of: dict[str, str] = field(default_factory=dict)
    expose: dict[str, list[str]] = field(default_factory=dict)
    expose_default: list[str] | None = None
    policy: PolicySpec = field(default_factory=PolicySpec)
    own_namespace: tuple[str, ...] = ()
    prefix: str = ""
    default_target: str | None = None
    timeout: float | None = None
    ttl: float | None = None
    aggregate: dict[str, str] = field(default_factory=dict)
    aggregate_ttl: float | None = None
    enabled: bool = True

    @property
    def members(self) -> tuple[str, ...]:
        return tuple(self.alias_of)

    @property
    def transport(self) -> str:
        """So callers can treat every upstream the same way when logging or validating."""
        return "alias"

    @property
    def labels(self) -> dict[str, str]:
        """member upstream name -> target label."""
        return dict(self.alias_of)

    @property
    def targets(self) -> tuple[str, ...]:
        return tuple(self.alias_of.values())

    def globs_for_label(self, label: str) -> list[str]:
        """Per-target allow globs, matched against the member's bare tool names.

        A target with no entry inherits ``default``, and no ``default`` either
        means everything is offered: writing an ``expose`` block to restrict one
        hardened machine should not silently hide the other two.
        """
        globs = self.expose.get(label)
        if globs is None:
            return self.expose_default if self.expose_default is not None else ["*"]
        return globs

    @classmethod
    def from_raw(cls, name: str, raw: Any) -> AliasSpec:
        data = _as_mapping(raw, f"upstream {name!r}")
        known = {"transport", "alias_of", "expose", "default", "policy", "own_namespace", "prefix", "default_target", "timeout", "ttl", "aggregate", "aggregate_ttl", "enabled", "note"}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ConfigError(f"upstream {name!r}: unknown key(s) {', '.join(unknown)}")

        alias_of = {str(k): str(v) for k, v in _as_mapping(data.get("alias_of"), f"upstream {name!r}: alias_of").items()}
        if not alias_of:
            raise ConfigError(f"upstream {name!r}: alias_of must name at least one member upstream")

        expose_raw = _as_mapping(data.get("expose"), f"upstream {name!r}: expose")
        expose = {
            str(label): _as_str_list(globs, f"upstream {name!r}: expose.{label}")
            for label, globs in expose_raw.items()
        }

        policy = PolicySpec.from_raw(data.get("policy"), where=f"upstream {name!r}")
        if policy.default != "allow" or policy.allow or policy.deny:
            raise ConfigError(
                f"upstream {name!r}: an alias has no tool list of its own to filter. "
                "Hide a tool on one machine with expose, on every machine with the member's own policy; "
                "policy on an alias is only for policy.args"
            )

        spec = cls(
            name=name,
            alias_of=alias_of,
            expose=expose,
            expose_default=None if "default" not in data else _as_str_list(data["default"], f"upstream {name!r}: default"),
            policy=policy,
            own_namespace=tuple(_as_str_list(data.get("own_namespace"), f"upstream {name!r}: own_namespace")),
            prefix=str(data.get("prefix") or name),
            default_target=_expand_str(data.get("default_target"), f"upstream {name!r}: default_target"),
            timeout=_as_float(data.get("timeout"), f"upstream {name!r}: timeout"),
            ttl=_as_float(data.get("ttl"), f"upstream {name!r}: ttl", allow_zero=True),
            aggregate={str(k): str(v) for k, v in _as_mapping(data.get("aggregate"), f"upstream {name!r}: aggregate").items()},
            aggregate_ttl=_as_float(data.get("aggregate_ttl"), f"upstream {name!r}: aggregate_ttl", allow_zero=True),
            enabled=bool(data.get("enabled", True)),
        )
        spec._validate()
        return spec

    def _validate(self) -> None:
        for member, label in self.alias_of.items():
            if not _LABEL.match(label):
                raise ConfigError(f"upstream {self.name!r}: alias_of.{member} label {label!r} must match [A-Za-z0-9][A-Za-z0-9_-]*")
        duplicates = sorted({label for label in self.alias_of.values() if list(self.alias_of.values()).count(label) > 1})
        if duplicates:
            raise ConfigError(f"upstream {self.name!r}: alias_of reuses label(s) {', '.join(duplicates)}")

        labels = set(self.alias_of.values())
        unknown_expose = sorted(set(self.expose) - labels)
        if unknown_expose:
            raise ConfigError(f"upstream {self.name!r}: expose names {', '.join(unknown_expose)}, which alias_of does not")
        unknown_owner = sorted(set(self.own_namespace) - set(self.alias_of))
        if unknown_owner:
            raise ConfigError(f"upstream {self.name!r}: own_namespace names {', '.join(unknown_owner)}, which are not members")
        if self.default_target is not None and self.default_target not in labels:
            raise ConfigError(f"upstream {self.name!r}: default_target {self.default_target!r} is not one of {', '.join(sorted(labels))}")
        for suffix, tool_name in self.aggregate.items():
            if not _LABEL.match(suffix):
                raise ConfigError(f"upstream {self.name!r}: aggregate name {suffix!r} must match [A-Za-z0-9][A-Za-z0-9_-]*")
            if not tool_name or not _LABEL.match(tool_name):
                raise ConfigError(f"upstream {self.name!r}: aggregate.{suffix} tool {tool_name!r} must be a plain tool name")


# --------------------------------------------------------------------------- #
# whole document
# --------------------------------------------------------------------------- #


#: Everything ``listen:`` accepts. A typo here would silently drop the setting.
_LISTEN_KEYS = {"host", "port", "host_origin_protection", "allowed_hosts", "allowed_origins", "auth_token"}


@dataclass(frozen=True)
class GatewayConfig:
    name: str = "mcp-gateway"
    upstreams: dict[str, UpstreamSpec | AliasSpec] = field(default_factory=dict)
    arg_rules: list[ArgRule] = field(default_factory=list)
    listen_host: str = "127.0.0.1"
    listen_port: int = DEFAULT_PORT
    host_origin_protection: str = "auto"
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    auth_token: str = ""

    def enabled_upstreams(self) -> list[UpstreamSpec | AliasSpec]:
        return [spec for spec in self.upstreams.values() if spec.enabled]

    def http_guard_kwargs(self) -> dict[str, Any]:
        """The HTTP transport's keyword arguments for this ``listen`` block.

        Kept separate from :meth:`run` so the interesting part -- what the
        gateway will accept in a ``Host`` header -- is testable without a socket.
        The bound host and loopback names are always allowed by the transport
        itself; these are the extra names a front end presents, and patterns are
        glob-matched (``*.tailnet.example``).
        """
        kwargs: dict[str, Any] = {"host_origin_protection": _HOST_GUARD[self.host_origin_protection]}
        if self.allowed_hosts:
            kwargs["allowed_hosts"] = list(self.allowed_hosts)
        if self.allowed_origins:
            kwargs["allowed_origins"] = list(self.allowed_origins)
        return kwargs

    @classmethod
    def from_document(cls, document: Any) -> GatewayConfig:
        data = _as_mapping(document, "gateway config")
        known = {"name", "upstreams", "arg_rules", "listen"}
        unknown = sorted(set(data) - known)
        if unknown:
            raise ConfigError(f"gateway config: unknown key(s) {', '.join(unknown)}")

        listen = _as_mapping(data.get("listen"), "listen")
        unknown_listen = sorted(set(listen) - _LISTEN_KEYS)
        if unknown_listen:
            raise ConfigError(f"listen: unknown key(s) {', '.join(unknown_listen)}")

        raw_upstreams = _as_mapping(data.get("upstreams"), "upstreams")
        if not raw_upstreams:
            raise ConfigError("gateway config: no upstreams defined")

        upstreams: dict[str, UpstreamSpec | AliasSpec] = {}
        for name, raw in raw_upstreams.items():
            transport = str(_as_mapping(raw, f"upstream {name!r}").get("transport", "stdio")).strip().lower()
            upstreams[name] = AliasSpec.from_raw(name, raw) if transport == "alias" else UpstreamSpec.from_raw(name, raw)

        raw_port = listen.get("port", DEFAULT_PORT)
        port_text = _expand(raw_port, "listen.port")
        try:
            port = int(port_text)
        except ValueError as exc:
            raise ConfigError(f"listen.port must be a port number, got {port_text!r}") from exc

        config = cls(
            name=str(data.get("name", "mcp-gateway")),
            upstreams=upstreams,
            arg_rules=[
                _arg_rule_from(rule, f"arg_rules[{index}]")
                for index, rule in enumerate(data.get("arg_rules") or [])
            ],
            listen_host=_expand(listen.get("host", "127.0.0.1"), "listen.host") or "127.0.0.1",
            listen_port=port,
            host_origin_protection=_as_guard(listen.get("host_origin_protection"), "listen.host_origin_protection"),
            allowed_hosts=tuple(_as_env_list(listen.get("allowed_hosts"), "listen.allowed_hosts")),
            allowed_origins=tuple(_as_env_list(listen.get("allowed_origins"), "listen.allowed_origins")),
            auth_token=_expand(listen.get("auth_token", ""), "listen.auth_token"),
        )
        config._validate()
        return config

    def _validate(self) -> None:
        """Catch collisions and dangling references before anything connects."""
        if self.host_origin_protection not in _HOST_GUARD:
            raise ConfigError(
                f"listen.host_origin_protection must be one of {', '.join(HOST_GUARD_MODES)}, "
                f"got {self.host_origin_protection!r}"
            )
        for entry in self.allowed_hosts:
            if not entry.strip() or any(bad in entry for bad in ("/", " ")):
                raise ConfigError(
                    f"listen.allowed_hosts entry {entry!r} is not a hostname. Give the name a "
                    "front end sends, with no scheme or port; * is a wildcard."
                )

        for spec in self.upstreams.values():
            if not isinstance(spec, AliasSpec):
                continue
            missing = [member for member in spec.members if member not in self.upstreams]
            if missing:
                raise ConfigError(f"upstream {spec.name!r}: alias_of names {', '.join(missing)}, which are not defined upstreams")
            nested = [
                member for member in spec.members if isinstance(self.upstreams[member], AliasSpec)
            ]
            if nested:
                raise ConfigError(f"upstream {spec.name!r}: member(s) {', '.join(nested)} are aliases themselves; aliases cannot nest")
            if spec.members and spec.enabled and all(
                not self.upstreams[member].enabled for member in spec.members
            ):
                raise ConfigError(
                    f"upstream {spec.name!r}: every member is disabled, so the fleet can run nowhere. "
                    "Re-enable a member or disable the alias too."
                )

        namespaces: dict[str, str] = {}
        for name in self.upstreams:
            _claim(namespaces, name, f"upstream {name!r}")
        for name, spec in self.upstreams.items():
            if isinstance(spec, AliasSpec) and spec.prefix != name:
                _claim(namespaces, spec.prefix, f"upstream {name!r} alias prefix")


def _claim(claimed: dict[str, str], namespace: str, owner: str) -> None:
    """Two upstreams cannot both own ``<namespace>_<tool>``."""
    if namespace in claimed:
        raise ConfigError(f"{owner} and {claimed[namespace]} would both publish {namespace!r} tool names")
    claimed[namespace] = owner


def load_config(path: str | Path, *, env_file: str | Path | None = None) -> GatewayConfig:
    """Read, expand and validate a gateway YAML file.

    ``${VAR}`` resolves against the process environment first and an env file
    second: the one named by ``env_file``, otherwise ``.env`` in the config's own
    directory. That is what lets a box keep one key file: put this config next to
    the watcher's ``.env`` and both read the same ``WATCHER_MCP_API_KEY``.
    """
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"config file not found: {path}")
    env_path = _env_file_for(path, env_file)
    with _env_file_scope(read_env_file(env_path) if env_path else {}):
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ConfigError(f"{path}: invalid YAML: {exc}") from exc
        try:
            return GatewayConfig.from_document(document)
        except ConfigError as exc:
            # name the file: a gateway may be started with -c, and the message should
            # say which document is wrong, not just what is wrong in it
            raise ConfigError(f"{path}: {exc}") from exc
