"""Dev probe: start a stdio MCP server, initialize, list tools and call only the read-only tools named.

    python scripts/probe_mcp_stdio.py --env KEY=VALUE ... --call tool_name[:json-args] ... -- <command> <args...>
"""
import argparse
import json
import os
import subprocess
import sys
import threading
import time

ap = argparse.ArgumentParser()
ap.add_argument("--env", action="append", default=[])
ap.add_argument("--call", action="append", default=[])
ap.add_argument("--timeout", type=float, default=60)
ap.add_argument("cmd", nargs=argparse.REMAINDER)
a = ap.parse_args()
cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
env = dict(os.environ)
for kv in a.env:
    k, v = kv.split("=", 1)
    env[k] = v
p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                     text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
threading.Thread(target=lambda: [print("  [stderr]", ln.rstrip()[:200]) for ln in p.stderr], daemon=True).start()
replies: dict = {}
threading.Thread(target=lambda: [replies.setdefault(j.get("id"), j) for j in
                                 (json.loads(ln) for ln in p.stdout if ln.strip().startswith("{"))], daemon=True).start()


def req(i, method, params=None):
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}}) + "\n")
    p.stdin.flush()
    t0 = time.time()
    while i not in replies:
        if time.time() - t0 > a.timeout:
            return {"error": "timeout"}
        time.sleep(0.05)
    return replies.pop(i)


try:
    r = req(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "connor-probe", "version": "0"}})
    print("server:", r.get("result", {}).get("serverInfo"))
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    p.stdin.flush()
    tools = req(2, "tools/list").get("result", {}).get("tools", [])
    print("tools:", len(tools))
    for n, c in enumerate(a.call, 3):
        name, _, args = c.partition(":")
        r = req(n, "tools/call", {"name": name, "arguments": json.loads(args) if args else {}})
        res = r.get("result") or r
        text = " ".join(b.get("text", "") for b in res.get("content", []) if isinstance(b, dict)) or json.dumps(res)
        print(f"== {name} (isError={res.get('isError')}):\n{text[:1500]}")
finally:
    p.terminate()
