"""Shared helpers for talking to FastMCP 4 results."""

from __future__ import annotations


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
