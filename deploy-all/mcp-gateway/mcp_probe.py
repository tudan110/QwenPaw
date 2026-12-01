# -*- coding: utf-8 -*-
"""MCP 探针：用官方 mcp SDK 走 streamable HTTP，initialize → tools/list →（可选）tools/call。

python mcp_probe.py <url> '<headers-json>' [tool] ['<args-json>']
输出一行 JSON：{"tools": [...], "call": {...}} 或 {"error": "..."}
"""

import asyncio
import json
import sys

import httpx
from mcp import ClientSession

try:  # mcp >= 1.2x
    from mcp.client.streamable_http import streamable_http_client

    def _connect(url, headers):
        return streamable_http_client(url=url, http_client=httpx.AsyncClient(
            headers=headers, timeout=httpx.Timeout(20.0)))
except ImportError:  # older SDK
    from mcp.client.streamable_http import streamablehttp_client

    def _connect(url, headers):
        return streamablehttp_client(url, headers=headers)


async def main() -> None:
    url, headers = sys.argv[1], json.loads(sys.argv[2])
    tool = sys.argv[3] if len(sys.argv) > 3 else ""
    args = json.loads(sys.argv[4]) if len(sys.argv) > 4 else {}
    out = {}
    try:
        async with _connect(url, headers) as streams:
            read, write = streams[0], streams[1]
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                out["tools"] = [t.name for t in listed.tools]
                if tool:
                    result = await session.call_tool(tool, args)
                    texts = [getattr(c, "text", "") for c in result.content]
                    is_error = getattr(result, "isError", getattr(result, "is_error", None))
                    text = "\n".join(texts)
                    # 带 responseTemplate 字段说明时，平台原始 JSON 在说明之后：取 {"code" 开始的那段
                    start = text.find('{"code"')
                    out["call"] = {"isError": is_error,
                                   "text": (text[start:] if start >= 0 else text)[:1500]}
    except BaseException as exc:  # noqa: BLE001 - probe reports everything
        inner = exc
        while isinstance(inner, BaseExceptionGroup) and inner.exceptions:
            inner = inner.exceptions[0]
        out["error"] = f"{type(inner).__name__}: {inner}"[:600]
    print(json.dumps(out, ensure_ascii=False))


asyncio.run(main())
