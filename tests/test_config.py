"""Config loading: what a typo costs, and what a half-written fleet means."""

from __future__ import annotations

import re
import textwrap
from pathlib import Path

import pytest

from gateway.config import AliasSpec, ConfigError, load_config


def write(tmp_path, text: str):
    path = tmp_path / "gateway.yaml"
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


def test_loads_both_transports(tmp_path):
    cfg = load_config(
        write(
            tmp_path,
            """
            name: gw
            listen: {host: 0.0.0.0, port: 9000}
            upstreams:
              calc:
                transport: stdio
                command: python
                args: ["calc.py"]
                ttl: 30
              echo:
                transport: http
                url: http://127.0.0.1:8001/mcp
                headers: {Authorization: "Bearer x"}
            """,
        )
    )
    assert (cfg.name, cfg.listen_host, cfg.listen_port) == ("gw", "0.0.0.0", 9000)
    assert cfg.upstreams["calc"].command == "python"
    assert cfg.upstreams["calc"].args == ["calc.py"]
    assert cfg.upstreams["calc"].ttl == 30
    assert cfg.upstreams["echo"].url == "http://127.0.0.1:8001/mcp"
    assert cfg.upstreams["echo"].headers == {"Authorization": "Bearer x"}
    assert cfg.upstreams["calc"].policy.default == "allow"


def test_ttl_is_per_upstream_and_zero_means_no_caching(tmp_path):
    cfg = load_config(
        write(
            tmp_path,
            """
            upstreams:
              live: {transport: http, url: http://x/mcp, ttl: 0}
              stale: {transport: http, url: http://y/mcp, ttl: 600}
              default: {transport: http, url: http://z/mcp}
            """,
        )
    )
    assert cfg.upstreams["live"].ttl == 0
    assert cfg.upstreams["stale"].ttl == 600
    assert cfg.upstreams["default"].ttl is None, "unset means FastMCP's own default"

    with pytest.raises(ConfigError, match="zero or greater"):
        load_config(write(tmp_path, "upstreams:\n  a: {transport: http, url: http://x/mcp, ttl: -1}\n"))


def test_verify_controls_tls_checking_for_https_upstreams(tmp_path):
    cfg = load_config(
        write(
            tmp_path,
            """
            upstreams:
              plain: {transport: http, url: https://x/mcp}
              serve: {transport: http, url: https://x/mcp, verify: false}
              ca: {transport: http, url: https://x/mcp, verify: "${TAILSCALE_CA:-/etc/ssl/certs/tailscale.pem}"}
            """,
        )
    )
    assert cfg.upstreams["plain"].verify is None, "unset means the normal trust store"
    assert cfg.upstreams["serve"].verify is False
    assert cfg.upstreams["ca"].verify == "/etc/ssl/certs/tailscale.pem"

    with pytest.raises(ConfigError, match="unknown key"):
        load_config(write(tmp_path, "upstreams:\n  a: {transport: http, url: http://x, verfiy: false}\n"))


def test_policy_args_are_parsed(tmp_path):
    cfg = load_config(
        write(
            tmp_path,
            """
            upstreams:
              watcher:
                transport: http
                url: http://x/mcp
                policy:
                  default: deny
                  allow: [read_file]
                  args:
                    - tool: read_file
                      arg: path
                      match: "/var/log/*"
                    - tool: run
                      arg: command
                      contains: ["rm -rf", "mkfs"]
                      deny: true
                      reason: destructive
            arg_rules:
              - tool: "*"
                arg: $
                contains: ["</system>"]
            """,
        )
    )
    rules = cfg.upstreams["watcher"].policy.args
    assert [(rule.tool, rule.arg, rule.match) for rule in rules] == [("read_file", "path", "/var/log/*"), ("run", "command", None)]
    assert rules[1].contains == ("rm -rf", "mkfs")
    assert rules[1].explains() == "destructive"
    assert cfg.arg_rules[0].arg == "$", "the whole argument object"


def test_env_expansion(tmp_path, monkeypatch):
    monkeypatch.setenv("UP_URL", "http://example/mcp")
    cfg = load_config(
        write(
            tmp_path,
            """
            upstreams:
              a: {transport: http, url: "${UP_URL}"}
              b: {transport: http, url: "${MISSING:-http://localhost:1/mcp}"}
            """,
        )
    )
    assert cfg.upstreams["a"].url == "http://example/mcp"
    assert cfg.upstreams["b"].url == "http://localhost:1/mcp"


def test_unset_env_var_without_default_names_the_variable(tmp_path, monkeypatch):
    """A forgotten key must fail here, not later as a 401 from the upstream."""
    monkeypatch.delenv("NOPE", raising=False)
    with pytest.raises(ConfigError, match=r"\$\{NOPE\} is not set"):
        load_config(write(tmp_path, "upstreams:\n  a:\n    transport: http\n    url: ${NOPE}\n"))


def test_a_missing_key_in_a_header_is_an_error_too(tmp_path, monkeypatch):
    """The dangerous one: an empty bearer token still connects, and gets 401."""
    monkeypatch.delenv("WATCHER_KEY", raising=False)
    with pytest.raises(ConfigError, match=r"headers\.Authorization.*\$\{WATCHER_KEY\}"):
        load_config(
            write(
                tmp_path,
                """
                upstreams:
                  a:
                    transport: http
                    url: http://x/mcp
                    headers: {Authorization: "Bearer ${WATCHER_KEY}"}
                """,
            )
        )


def test_the_error_says_which_file(tmp_path, monkeypatch):
    monkeypatch.delenv("NOPE", raising=False)
    path = write(tmp_path, "upstreams:\n  a:\n    transport: http\n    url: ${NOPE}\n")
    with pytest.raises(ConfigError, match=re.escape(str(path))):
        load_config(path)


def test_an_empty_default_is_allowed(tmp_path, monkeypatch):
    """`${VAR:-}` is how you say empty really is the value."""
    monkeypatch.delenv("NOT_SET", raising=False)
    cfg = load_config(
        write(tmp_path, "upstreams:\n  a:\n    transport: http\n    url: http://x/mcp\n    cwd: ${NOT_SET:-}\n")
    )
    assert cfg.upstreams["a"].cwd == ""


def test_command_arguments_expand(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN", "s3cret")
    cfg = load_config(
        write(
            tmp_path,
            """
            upstreams:
              a:
                transport: stdio
                command: python
                args: ["-m", "server", "--token", "${TOKEN}"]
            """,
        )
    )
    assert cfg.upstreams["a"].args[-1] == "s3cret"


def test_an_alias_becomes_an_alias_spec(tmp_path):
    cfg = load_config(
        write(
            tmp_path,
            """
            upstreams:
              god: {transport: http, url: http://god/mcp}
              lab: {transport: http, url: http://lab/mcp}
              watchers:
                transport: alias
                alias_of: {god: god, lab: lab}
                expose: {lab: ["read_*"]}
                own_namespace: [lab]
                default_target: lab
                policy:
                  args: [{tool: run, arg: command, contains: ["rm -rf /"], reason: "not from a chat window"}]
            """,
        )
    )
    fleet = cfg.upstreams["watchers"]
    assert fleet.transport == "alias"
    assert fleet.targets == ("god", "lab")
    assert fleet.expose["lab"] == ["read_*"]
    assert fleet.expose_default is None, "not written means FastMCP-style expose everything"
    assert fleet.own_namespace == ("lab",)
    assert fleet.default_target == "lab"
    assert fleet.policy.args[0].tool == "run", "an alias may carry argument rules for its published names"


@pytest.mark.parametrize(
    "body, expect",
    [
        ("upstreams: {}", "no upstreams"),
        ("upstreams:\n  a: {transport: carrier-pigeon, url: http://x}", "must be one of"),
        ("upstreams:\n  a: {transport: http}", "needs a url"),
        ("upstreams:\n  a: {transport: stdio}", "needs a command"),
        ("upstreams:\n  a: {transport: http, url: http://x, policy: {default: bogus}}", "must be 'allow' or 'deny'"),
        ("upstreams:\n  a: {transport: http, url: http://x, policy: {allow: ['t']}}", "use default: deny"),
        ("upstreams:\n  a: {transport: http, url: http://x, polic: {}}", "unknown key"),
        ("upstreams:\n  a: {transport: http, url: http://x, policy: {args: [{tool: t}]}}", "needs one of match"),
        ("listen: {hosts: 127.0.0.1}", "listen: unknown key"),
        ("upstreams:\n  a: {transport: alias, alias_of: {ghost: g}}", "not defined upstreams"),
        ("upstreams:\n  a: {transport: http, url: http://x}\n  b: {transport: alias, alias_of: {a: a, a2: a}}", "reuses label"),
        (
            "upstreams:\n  a: {transport: http, url: http://x}\n  b: {transport: alias, alias_of: {a: a}, expose: {other: ['*']}}",
            "expose names other",
        ),
        (
            "upstreams:\n  a: {transport: http, url: http://x}\n  b: {transport: alias, alias_of: {a: a}}\n  c: {transport: alias, alias_of: {b: b}}",
            "cannot nest",
        ),
        (
            "upstreams:\n  a: {transport: http, url: http://x}\n  b: {transport: alias, alias_of: {a: a}, prefix: a}",
            "would both publish",
        ),
        (
            "upstreams:\n  a: {transport: http, url: http://x}\n  b: {transport: alias, alias_of: {a: a}, policy: {deny: [run]}}",
            "policy on an alias is only for",
        ),
        (
            "upstreams:\n  a: {transport: http, url: http://x}\n  b: {transport: alias, alias_of: {a: a}, policy: {default: deny}}",
            "no tool list of its own",
        ),
    ],
)
def test_config_errors_are_specific(tmp_path, body, expect):
    with pytest.raises(ConfigError, match=expect):
        load_config(write(tmp_path, body))


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yaml")


def test_the_fleet_example_is_valid_config():
    """examples/gateway.fleet.yaml is the user's real shape; it must keep loading."""
    from gateway.config import load_config

    repo = Path(__file__).resolve().parents[1]
    cfg = load_config(repo / "examples" / "gateway.fleet.yaml")

    fleet = cfg.upstreams["watchers"]
    assert isinstance(fleet, AliasSpec)
    assert sorted(fleet.targets) == ["1070d", "debian", "god"]
    assert fleet.expose["debian"] == ["read_file", "file_*", "system_snapshot", "ping"]
    assert fleet.expose_default is None, "a target with no entry keeps everything its policy allowed"
    assert fleet.default_target is None, "every call has to name a machine"
    assert fleet.own_namespace == ("watcher_god",)

    # every watcher is allow-listed at its own policy layer, and debian has no
    # run/write_file/shell_*: it is the box that is only ever read from
    for member in fleet.members:
        assert cfg.upstreams[member].policy.default == "deny"
    assert "run" in cfg.upstreams["watcher_god"].policy.allow
    assert cfg.upstreams["watcher_1070d"].policy.allow == ["*"], "1070-d is the open box"
    assert "run" not in cfg.upstreams["watcher_debian"].policy.allow

    denied = [rule.tool for rule in cfg.arg_rules if rule.deny]
    assert denied.count("watchers_run") == 2, "the rules that matter name the published tool"
    assert [rule.tool for rule in cfg.arg_rules if not rule.deny] == ["watchers_read_file"] * 2


def test_the_mixed_example_is_valid_config():
    """examples/gateway.mixed.yaml shows two different servers on one endpoint."""
    from gateway.config import load_config

    repo = Path(__file__).resolve().parents[1]
    cfg = load_config(repo / "examples" / "gateway.mixed.yaml")

    assert isinstance(cfg.upstreams["watchers"], AliasSpec)
    assert sorted(cfg.upstreams["watchers"].targets) == ["1070d", "god"]
    assert cfg.upstreams["easy"].url == "http://127.0.0.1:8100/mcp"
    assert [rule.tool for rule in cfg.arg_rules] == ["watchers_run", "easy_echo"], "both classes are guarded by name"
