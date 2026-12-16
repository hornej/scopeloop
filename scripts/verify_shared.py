"""Run an offline measurement through an installed private MCP service.

No API key, hardware operations, or identity headers. The HTTPS connection must
originate on a Tailscale device signed in as an authorized user.
"""

import argparse
import asyncio
import json
import uuid
from urllib.parse import urlsplit

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def verify(url):
    if urlsplit(url).scheme != "https" or urlsplit(url).path != "/mcp":
        raise ValueError("Use the private HTTPS /mcp URL")

    async def call(name, **args):
        response = await client.call_tool(name, args)
        if response.isError:
            raise RuntimeError(f"{name} refused")
        return response.structuredContent or json.loads(response.content[0].text)

    async with (
        streamable_http_client(url) as (read, write, _),
        ClientSession(read, write) as client,
    ):
        await client.initialize()
        tools = sorted(t.name for t in (await client.list_tools()).tools)
        assert tools == [
            "bench_cancel",
            "bench_job",
            "bench_reserve",
            "bench_status",
            "bench_submit",
        ]
        info = await call("bench_status")
        request = uuid.uuid4().hex
        job = await call("bench_submit", workflow="replay", request_id=request)
        assert (await call("bench_submit", workflow="replay", request_id=request))["id"] == job[
            "id"
        ]

    # The first agent disconnects. A fresh client retrieves the persisted result.
    async with (
        streamable_http_client(url) as (read, write, _),
        ClientSession(read, write) as client,
    ):
        await client.initialize()
        async with asyncio.timeout(30):
            while True:
                state = await call("bench_job", job_id=job["id"])
                if state["state"] not in ("queued", "running"):
                    break
                await asyncio.sleep(0.25)
        assert state["state"] == "complete" and state["result"]["hardware_access"] is False
        assert state["result"]["mean_v"] == 3.3
        print(
            json.dumps(
                {
                    "version": info["version"],
                    "role": info["role"],
                    "tools": tools,
                    "workflows": sorted(info["workflows"]),
                    "job_id": job["id"],
                    "replay": state["result"],
                }
            )
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    asyncio.run(verify(parser.parse_args().url))
