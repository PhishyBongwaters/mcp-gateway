"""Shared fixtures and helpers for talking to FastMCP 4 results."""

from __future__ import annotations

import os

import pytest

#: ``${VAR}`` without a default is a config error, so the example configs in this
#: repo only load when their secrets are present. Tests that read those files get
#: dummy values here; the point of the requirement is that a real run never starts
#: with a half-filled environment.
EXAMPLE_CONFIG_VARS = ("WATCHER_GOD_KEY", "WATCHER_1070D_KEY", "WATCHER_DEBIAN_KEY", "EASY_MCP_TOKEN")


@pytest.fixture(autouse=True)
def example_config_env(monkeypatch):
    for var in EXAMPLE_CONFIG_VARS:
        if var not in os.environ:
            monkeypatch.setenv(var, "test-value")


def payload(result):
    """The Python value a tool call returned.

    FastMCP wraps results as ``structured_content={"result": value}``; unwrap so
    assertions read as ``payload(...) == 42`` instead of poking at envelopes.
    """
    structured = result.structured_content
    if isinstance(structured, dict) and set(structured) == {"result"}:
        return structured["result"]
    return structured


def names(tools) -> set[str]:
    return {tool.name for tool in tools}
