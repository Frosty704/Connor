"""Dev probe: list every tool a stdio MCP server offers (name + readOnlyHint), nothing else.

    python scripts/probe_mcp_tools.py [--schema=<tool>] -- <command> <args...>
--schema=<tool> prints that one tool's full definition instead of the list.
"""
import json
import subprocess
import sys
import threading
import time

args = [a for a in sys.argv[1:] if not a.startswith("--schema=")]
cmd = args[1:] if args[:1] == ["--"] else args
p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                     encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
got: dict = {}
threading.Thread(target=lambda: [got.setdefault(j.get("id"), j) for j in
                                 (json.loads(ln) for ln in p.stdout if ln.strip().startswith("{"))], daemon=True).start()


def req(i, method, params=None):
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}}) + "\n")
    p.stdin.flush()
    t0 = time.time()
    while i not in got and time.time() - t0 < 60:
        time.sleep(0.05)
    return got.pop(i, {})


try:
    req(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                          "clientInfo": {"name": "connor-probe", "version": "0"}})
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    p.stdin.flush()
    tools, cursor, n = [], None, 2
    while True:
        r = req(n, "tools/list", {"cursor": cursor} if cursor else {}).get("result") or {}
        tools += r.get("tools") or []
        cursor, n = r.get("nextCursor"), n + 1
        if not cursor:
            break
    show = [a for a in sys.argv if a.startswith('--schema=')]
    for t in tools:
        if show and t['name'] == show[0][9:]:
            print(json.dumps(t, indent=1)[:6000]); sys.exit(0)
    print('tools:', len(tools))
    for t in tools:
        ro = (t.get("annotations") or {}).get("readOnlyHint")
        print(f"  {'RO ' if ro else 'RW ' if ro is False else '?  '}{t['name']}")
finally:
    p.terminate()
