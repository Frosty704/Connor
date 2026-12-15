"""Dev check: which tools the per-message hint picks for some sample requests, using the real tool
lists of the configured stdio MCP servers (lists tools only; calls nothing).

    python scripts/mcp_hint_check.py "request one" "request two" ...
"""
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))
from connor.modules.mcp_servers import directory as D  # noqa: E402
from connor.modules.mcp_servers import service as S  # noqa: E402


def tools_of(cmd: list[str], env: dict) -> list[dict]:
    import os
    e = {**os.environ, **env}
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                         encoding="utf-8", env=e, creationflags=0x08000000)
    got: dict = {}
    threading.Thread(target=lambda: [got.setdefault(j.get("id"), j) for j in
                                     (json.loads(ln) for ln in p.stdout if ln.strip().startswith("{")) if "id" in j],
                     daemon=True).start()

    def req(i, m, params=None):
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": m, "params": params or {}}) + "\n")
        p.stdin.flush()
        t0 = time.time()
        while i not in got and time.time() - t0 < 60:
            time.sleep(0.05)
        return got.pop(i, {})
    try:
        init = req(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "probe", "version": "0"}})
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        p.stdin.flush()
        return (req(2, "tools/list").get("result") or {}).get("tools") or [], \
            str((init.get("result") or {}).get("instructions") or "")
    finally:
        p.terminate()


def main() -> None:
    s = json.loads((ROOT / "data" / "settings.json").read_text(encoding="utf-8"))
    entries = []
    for sv in s["modules"]["mcp_servers"]["servers"]:
        if sv.get("transport") != "stdio" or not (sv.get("enabled") or "--all" in sys.argv):
            continue
        env = {k: v for k, v in (sv.get("env") or {}).items() if not str(v).startswith("secret:")}
        tools, instr = tools_of([sv["command"], *sv.get("args", [])], env)
        tools = tools[: sv.get("max_tools", 100)]
        summary = sv.get("summary") or D.basic_summary(sv["name"], instr, tools)
        taken: set[str] = set()
        pairs = []
        for t in tools:                     # the names Connor registers (service.tool_name)
            name = S.tool_name(sv["name"], t["name"], taken)
            taken.add(name)
            pairs.append((name, t))
        entries.append(D.build_entry(sv["name"], summary, pairs))
        print(f"{sv['name']}: {len(tools)} tools | basic summary: {summary}")
    for q in [a for a in sys.argv[1:] if a != "--all"]:
        print(f"\n> {q}\n  {D.hint(q, entries)}")


if __name__ == "__main__":
    main()
