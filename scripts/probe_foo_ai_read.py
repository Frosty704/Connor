"""Read-only probe of foo_ai: full tools/list + a few read-only calls, printing raw results."""
import asyncio, json, sys, urllib.parse
import aiohttp

URL = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1].startswith("http") else "http://localhost:9910/sse"
SAFE = {"list_library", "list_playlists", "list_playlist", "list_current_track", "get_volume"}
READ_ONLY = [
    ("list_playlists", {}),
    ("list_current_track", {"fields": ["artist", "title", "album", "path"]}),
    ("get_volume", {}),
    ("list_library", {"query": "", "limit": 3, "offset": 0}),
    ("list_library", {"query": "* HAS daft", "limit": 3, "offset": 0}),
    ("list_library", {"query": "%artist% HAS queen", "limit": 2, "offset": 0, "fields": ["artist", "title", "album", "genre", "date", "path"]}),
    ("list_library", {"query": "garbage (((", "limit": 2, "offset": 0}),
]
_queries = [a for a in sys.argv[1:] if a.startswith("q:")]
for _a in sys.argv[1:]:
    if _a.startswith("f:"):     # one query per line from a file
        _queries += ["q:" + ln for ln in open(_a[2:], encoding="utf-8").read().splitlines() if ln.strip()]
if _queries:      # custom read-only list_library queries: q:<query>
    READ_ONLY = [("list_library", {"query": a[2:], "limit": 3, "offset": 0,
                                   "fields": ["artist", "title", "album", "genre", "date"]}) for a in _queries]
assert all(n in SAFE for n, _ in READ_ONLY)


async def main():
    q: asyncio.Queue = asyncio.Queue()
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None)) as s:
        resp = await s.get(URL, headers={"Accept": "text/event-stream"})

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
        post_url = urllib.parse.urljoin(URL, endpoint)

        async def call(i, method, params=None, notify=False):
            msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
            if not notify:
                msg["id"] = i
            async with s.post(post_url, json=msg) as r:
                await r.text()
            if notify:
                return None
            while True:
                ev, d = await asyncio.wait_for(q.get(), 10)
                j = json.loads(d)
                if j.get("id") == i:
                    return j
                print("  (other event)", ev, d[:300])

        await call(1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                     "clientInfo": {"name": "connor-probe", "version": "0"}})
        await call(0, "notifications/initialized", notify=True)
        tools = await call(2, "tools/list")
        if "--tools" in sys.argv:
            for t in tools["result"]["tools"]:
                print("-", t["name"], ":", t.get("description", ""))
                print("   ", json.dumps(t.get("inputSchema", {})))
        i = 10
        for name, args in READ_ONLY:
            i += 1
            r = await call(i, "tools/call", {"name": name, "arguments": args})
            print("=====", name, json.dumps(args))
            print(json.dumps(r, ensure_ascii=False)[:1500])
        task.cancel()
        resp.close()


asyncio.run(main())
