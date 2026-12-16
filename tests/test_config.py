"""Config loading: what a typo costs, and what a half-written fleet means."""

from __future__ import annotations

import re
import textwrap
from pathlib import Path

import pytest

from gateway.config import GatewayConfig, AliasSpec, ConfigError, load_config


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


def test_the_environment_wins_over_a_default(tmp_path, monkeypatch):
    """A default is a fallback, not a way to ignore a variable somebody set.

    The key file beside the config is usually shared with the upstream it
    belongs to. A stale ``:-`` fallback in the YAML silently outranking a
    rotated token is the worse failure: the gateway starts and the upstream
    answers 401.
    """
    monkeypatch.setenv("UP_URL", "http://fresh/mcp")
    cfg = load_config(
        write(
            tmp_path,
            """
            upstreams:
              a: {transport: http, url: "${UP_URL:-http://stale/mcp}"}
            """,
        )
    )
    assert cfg.upstreams["a"].url == "http://fresh/mcp"


def test_a_var_set_to_empty_is_reported_not_expanded_to_empty(tmp_path, monkeypatch):
    """``TOKEN=`` in a key file must fail here, not as a 401 in flight."""
    monkeypatch.setenv("UP_TOKEN", "")
    with pytest.raises(ConfigError, match=r"\$\{UP_TOKEN\}"):
        load_config(
            write(
                tmp_path,
                """
                upstreams:
                  a: {transport: http, url: "http://x/mcp", headers: {Authorization: "Bearer ${UP_TOKEN}"}}
                """,
            )
        )

    cfg = load_config(
        write(
            tmp_path,
            """
            upstreams:
              a: {transport: http, url: "http://x/mcp", headers: {Authorization: "Bearer ${UP_TOKEN:-}"}}
            """,
        )
    )
    assert cfg.upstreams["a"].headers["Authorization"] == "Bearer "


def test_an_unexpanded_variable_reference_is_a_config_error(tmp_path):
    """A near-miss like ``${TOKEN-}`` must not be sent as a literal token.

    Passed through silently, it reaches the upstream as a bearer token made of
    shell punctuation, and the logs read like an authentication problem.
    """
    for raw in ("${TOKEN-}", "${TOKEN:-", "${TOKEN", "${1NAME}"):
        with pytest.raises(ConfigError, match=r"\$\{"):
            load_config(
                write(
                    tmp_path,
                    'upstreams:\n'
                    '  a: {transport: http, url: "http://x/mcp", '
                    f'headers: {{Authorization: "Bearer {raw}"}}}}\n',
                )
            )


def test_a_value_from_the_environment_is_never_re_expanded(tmp_path, monkeypatch):
    """A token containing ``${`` is data, and a key file cannot inject config."""
    monkeypatch.setenv("UP_TOKEN", "abc${NOT_A_VAR}def")
    cfg = load_config(
        write(
            tmp_path,
            """
            upstreams:
              a: {transport: http, url: "http://x/mcp", headers: {Authorization: "Bearer ${UP_TOKEN}"}}
            """,
        )
    )
    assert cfg.upstreams["a"].headers["Authorization"] == "Bearer abc${NOT_A_VAR}def"


def test_the_host_guard_settings_reach_http_kwargs(tmp_path, monkeypatch):
    """The guard is only real if its settings reach the HTTP server."""
    monkeypatch.setenv("EXTRA_HOST", "god.tailnet.example")
    cfg = load_config(
        write(
            tmp_path,
            """
            listen:
              host: 127.0.0.1
              port: 8000
              host_origin_protection: on
              allowed_hosts: [mcp.tailnet.example, "${EXTRA_HOST}"]
            upstreams:
              a: {transport: http, url: "http://x/mcp"}
            """,
        )
    )
    assert cfg.host_origin_protection == "on"
    assert cfg.allowed_hosts == ("mcp.tailnet.example", "god.tailnet.example")
    assert cfg.http_guard_kwargs() == {
        "host_origin_protection": True,
        "allowed_hosts": ["mcp.tailnet.example", "god.tailnet.example"],
    }


def test_the_guard_defaults_to_auto(tmp_path):
    cfg = load_config(
        write(
            tmp_path,
            """
            upstreams:
              a: {transport: http, url: "http://x/mcp"}
            """,
        )
    )
    assert cfg.host_origin_protection == "auto"
    assert cfg.http_guard_kwargs() == {"host_origin_protection": "auto"}


def test_guard_modes_and_hostnames_are_checked_at_load(tmp_path):
    """A typo in the one line that protects a loopback gateway must not be quiet."""
    for bad in ("sometimes", "always", "deny"):
        with pytest.raises(ConfigError, match="host_origin_protection"):
            load_config(
                write(
                    tmp_path,
                    f"""
                    listen: {{port: 8000, host_origin_protection: {bad}}}
                    upstreams:
                      a: {{transport: http, url: "http://x/mcp"}}
                    """,
                )
            )

    with pytest.raises(ConfigError, match="allowed_hosts"):
        load_config(
            write(
                tmp_path,
                """
                listen: {port: 8000, allowed_hosts: ["https://mcp.example.com/"]}
                upstreams:
                  a: {transport: http, url: "http://x/mcp"}
                """,
            )
        )

    # YAML spells on/off as booleans, and that spelling has to mean the same thing.
    cfg = load_config(
        write(
            tmp_path,
            """
            listen: {port: 8000, host_origin_protection: false}
            upstreams:
              a: {transport: http, url: "http://x/mcp"}
            """,
        )
    )
    assert cfg.host_origin_protection == "off"
    assert cfg.http_guard_kwargs() == {"host_origin_protection": False}


def test_a_fleet_with_no_enabled_members_is_a_config_error(tmp_path):
    """A fleet that can run nowhere should not start."""
    with pytest.raises(ConfigError, match="every member is disabled"):
        load_config(
            write(
                tmp_path,
                """
                upstreams:
                  alpha: {transport: http, url: "http://a/mcp", enabled: false}
                  beta: {transport: http, url: "http://b/mcp", enabled: false}
                  fleet: {transport: alias, alias_of: {alpha: a, beta: b}}
                """,
            )
        )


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


ONE_HEADER = """
upstreams:
  a:
    transport: http
    url: http://x/mcp
    headers: {Authorization: "Bearer ${FILE_KEY}"}
"""


def test_a_dot_env_beside_the_config_fills_the_gaps(tmp_path, monkeypatch):
    """On the box that runs a watcher, its .env is already sitting next to the config."""
    monkeypatch.delenv("FILE_KEY", raising=False)
    (tmp_path / ".env").write_text("# the watcher keeps its key here\nFILE_KEY=abc#def\n", encoding="utf-8")

    cfg = load_config(write(tmp_path, ONE_HEADER))

    assert cfg.upstreams["a"].headers["Authorization"] == "Bearer abc#def", "a token keeps its punctuation"


def test_the_environment_beats_the_env_file(tmp_path, monkeypatch):
    """Whoever sets a variable on the command line means to win against a file."""
    monkeypatch.setenv("FILE_KEY", "from-the-environment")
    (tmp_path / ".env").write_text("FILE_KEY=from-the-file\n", encoding="utf-8")

    cfg = load_config(write(tmp_path, ONE_HEADER))

    assert cfg.upstreams["a"].headers["Authorization"] == "Bearer from-the-environment"


def test_the_env_file_belongs_to_the_config_not_to_the_current_directory(tmp_path, monkeypatch):
    """Reading whatever .env you happened to start in would be the surprise, not the feature."""
    monkeypatch.delenv("FILE_KEY", raising=False)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / ".env").write_text("FILE_KEY=not-mine\n", encoding="utf-8")
    monkeypatch.chdir(elsewhere)

    with pytest.raises(ConfigError, match=r"\$\{FILE_KEY\} is not set"):
        load_config(write(tmp_path, ONE_HEADER))


def test_an_env_file_can_be_named_and_a_missing_one_is_an_error(tmp_path, monkeypatch):
    monkeypatch.delenv("FILE_KEY", raising=False)
    keys = tmp_path / "keys.env"
    keys.write_text("FILE_KEY=shared-with-the-watcher\n", encoding="utf-8")
    config = write(tmp_path, ONE_HEADER)

    cfg = load_config(config, env_file=keys)
    assert cfg.upstreams["a"].headers["Authorization"] == "Bearer shared-with-the-watcher"

    with pytest.raises(ConfigError, match="env file not found"):
        load_config(config, env_file=tmp_path / "typo.env")


def test_env_file_syntax_is_dumb_on_purpose(tmp_path):
    """Junk lines are skipped: the file is often the upstream's own, full of keys we ignore."""
    from gateway.config import read_env_file

    (tmp_path / ".env").write_text(
        textwrap.dedent(
            """
            # comment
            export Q="quoted value"
            this is not an assignment
            9BAD=x
            RAW=${OTHER}
            EMPTY=
            """
        ),
        encoding="utf-8",
    )

    assert read_env_file(tmp_path / ".env") == {"Q": "quoted value", "RAW": "${OTHER}", "EMPTY": ""}


def test_an_env_file_value_is_never_expanded_again(tmp_path, monkeypatch):
    """A second pass would turn a token containing ${...} into a mystery error."""
    monkeypatch.delenv("OTHER", raising=False)
    (tmp_path / ".env").write_text("FILE_KEY=${OTHER}\n", encoding="utf-8")

    cfg = load_config(write(tmp_path, ONE_HEADER))

    assert cfg.upstreams["a"].headers["Authorization"] == "Bearer ${OTHER}"


def test_the_cli_passes_env_through_to_the_loader(monkeypatch, capsys):
    from gateway import __main__ as cli

    seen: dict[str, object] = {}

    def stop_here(path, *, env_file=None):
        seen["env_file"] = env_file
        raise ConfigError("stop here")

    monkeypatch.setattr(cli, "load_config", stop_here)

    assert cli.main(["-c", "gateway.yaml", "--env", "keys.env", "run"]) == 2
    assert seen["env_file"] == "keys.env"
    assert "config error: stop here" in capsys.readouterr().err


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
    assert fleet.expose["debian"] == ["read_file", "file_*", "system_snapshot", "git_status", "log_search", "ping"]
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


def test_listen_auth_token_expands_from_env(monkeypatch):
    monkeypatch.setenv("GATEWAY_TEST_TOKEN", "s3cret-test")
    cfg = GatewayConfig.from_document({
        "listen": {"auth_token": "${GATEWAY_TEST_TOKEN}"},
        "upstreams": {"echo": {"transport": "http", "url": "http://127.0.0.1:8100/mcp"}},
    })
    assert cfg.auth_token == "s3cret-test"


def test_no_auth_token_by_default():
    cfg = GatewayConfig.from_document({
        "upstreams": {"echo": {"transport": "http", "url": "http://127.0.0.1:8100/mcp"}},
    })
    assert cfg.auth_token == ""
