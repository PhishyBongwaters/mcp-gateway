"""A stdio upstream with two tools. Stand-in for any third-party MCP server."""

from fastmcp import FastMCP

mcp = FastMCP("calc")


@mcp.tool
def add(a: int, b: int) -> int:
    """Add two integers."""
    return a + b


@mcp.tool
def secret_internal(note: str) -> str:
    """Internal helper that must never reach the gateway's tool surface."""
    return f"internal:{note}"


if __name__ == "__main__":
    mcp.run(show_banner=False)
