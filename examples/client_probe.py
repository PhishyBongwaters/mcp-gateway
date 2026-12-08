"""Talk to a running gateway the way any MCP client would: one URL, tools from everywhere.

    python examples/client_probe.py [http://127.0.0.1:8000/mcp]
"""

import asyncio
import sys

from fastmcp import Client


async def main(url: str) -> int:
    async with Client(url) as client:
        tools = await client.list_tools()
        print(f"{url} exposes {len(tools)} tools:")
        for tool in tools:
            schema = getattr(tool, "input_schema", None) or {}
            print(f"  {tool.name}({', '.join(schema.get('properties', {}))})")

        for name, args in (("echo_say", {"text": "hello"}), ("calc_add", {"a": 40, "b": 2})):
            result = await client.call_tool(name, args)
            print(f"  {name} -> {result.structured_content}")

        try:
            await client.call_tool("calc_secret_internal", {"note": "x"})
        except Exception as exc:
            print(f"  calc_secret_internal -> refused: {type(exc).__name__}: {exc}")
        else:
            print("  calc_secret_internal -> ALLOWED (policy is not working)")
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000/mcp")))
