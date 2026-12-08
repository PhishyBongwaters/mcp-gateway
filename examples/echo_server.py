"""An HTTP upstream with two tools. Run with: python examples/echo_server.py"""

from fastmcp import FastMCP

mcp = FastMCP("echo", instructions="Echo service over streamable HTTP.")


@mcp.tool
def say(text: str) -> str:
    """Return the text unchanged."""
    return text


@mcp.tool
def reverse(text: str) -> str:
    """Return the text reversed."""
    return text[::-1]


if __name__ == "__main__":
    mcp.run(transport="http", host="127.0.0.1", port=8001, show_banner=False)
