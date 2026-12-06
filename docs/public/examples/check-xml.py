"""Run from a corpora-api checkout with its locked environment and Core checker."""

import asyncio
import json

from fastmcp import Client

from corpora_api.app import mcp


async def main():
    async with Client(mcp) as client:
        result = await client.call_tool(
            "check_xml_structure",
            {"text": "<p>In the gap and out.</p>", "source_id": "example.xml"},
        )
        print(json.dumps(result.data, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
