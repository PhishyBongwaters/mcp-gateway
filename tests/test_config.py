from __future__ import annotations

import textwrap

import pytest

from gateway.config import ConfigError, load_config


def write(tmp_path, text: str):
    path = tmp_path / "gateway.yaml"
    path.write_text(textwrap.dedent(text), encoding="utf-8")
    return path


def test_loads_both_transports(tmp_path):
    cfg = load_config(
        write(
            tmp_path,
            """
            gateway: {name: gw, host: 0.0.0.0, port: 9000, cache_ttl: null}
            upstreams:
              calc:
                transport: stdio
                command: python
                args: ["calc.py"]
              echo:
                transport: http
                url: http://127.0.0.1:8001/mcp
                headers: {Authorization: "Bearer x"}
            """,
        )
    )
    assert (cfg.name, cfg.host, cfg.port, cfg.cache_ttl) == ("gw", "0.0.0.0", 9000, None)
    assert cfg.upstreams["calc"].command == "python"
    assert cfg.upstreams["calc"].args == ["calc.py"]
    assert cfg.upstreams["echo"].url == "http://127.0.0.1:8001/mcp"
    assert cfg.upstreams["echo"].headers == {"Authorization": "Bearer x"}
    assert cfg.upstreams["calc"].policy.default == "allow"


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


def test_unset_env_var_without_default_is_an_error(tmp_path, monkeypatch):
    monkeypatch.delenv("NOPE", raising=False)
    with pytest.raises(ConfigError, match="NOPE"):
        load_config(write(tmp_path, "upstreams:\n  a: {transport: http, url: ${NOPE}}\n"))


@pytest.mark.parametrize(
    "body, expect",
    [
        ("upstreams: {}", "non-empty"),
        ("upstreams:\n  a: {transport: carrier-pigeon, url: http://x}", "must be one of"),
        ("upstreams:\n  a: {transport: http}", "missing required key 'url'"),
        ("upstreams:\n  a: {transport: stdio}", "missing required key 'command'"),
        (
            "upstreams:\n  a: {transport: http, url: http://x, policy: {default: bogus}}",
            "must be one of",
        ),
        (
            "upstreams:\n  a: {transport: http, url: http://x, policy: {allow: ['t']}}",
            "use default: deny",
        ),
    ],
)
def test_config_errors_are_specific(tmp_path, body, expect):
    with pytest.raises(ConfigError, match=expect):
        load_config(write(tmp_path, body))


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "nope.yaml")
