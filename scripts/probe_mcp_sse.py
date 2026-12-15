"""Read-only probe of an MCP SSE server: initialize + tools/list. Usage: probe_mcp_sse.py [url]"""
import asyncio, json, sys, urllib.parse
import aiohttp

URL = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:9910/sse"


async def main():
    q: asyncio.Queue = asyncio.Queue()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None)) as s:
        resp = await s.get(URL, headers={"Accept": "text/event-stream"})
        print("SSE status", resp.status, resp.headers.get("content-type"))

        async def reader():
            ev, data = "message", []
            async for raw in resp.content:
                line = raw.decode("utf-8").rstrip("\r\n")
                if line == "":
                    if data:
                        await q.put((ev, "\n".join(data)))
                    ev, data = "message", []
                elif line.startswith("event:"):
                    ev = line[6:].strip()
                elif line.startswith("data:"):
                    data.append(line[5:].lstrip())

        task = asyncio.create_task(reader())
        ev, endpoint = await asyncio.wait_for(q.get(), 10)
        print("first event:", ev, endpoint)
        post_url = urllib.parse.urljoin(URL, endpoint)

        async def call(i, method, params=None, notify=False):
            msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
            if not notify:
                msg["id"] = i
            async with s.post(post_url, json=msg) as r:
                print(method, "->", r.status, (await r.text())[:200])
            if notify:
                return None
            while True:
                ev, d = await asyncio.wait_for(q.get(), 10)
                j = json.loads(d)
                if j.get("id") == i:
                    return j

        init = await call(1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                            "clientInfo": {"name": "connor-probe", "version": "0"}})
        print(json.dumps(init, indent=1)[:800])
        await call(0, "notifications/initialized", notify=True)
        tools = await call(2, "tools/list")
        for t in tools["result"]["tools"]:
            print("-", t["name"], ":", t.get("description", "")[:300])
            print("   ", json.dumps(t.get("inputSchema", {}))[:600])
        task.cancel()
        resp.close()


asyncio.run(main())
