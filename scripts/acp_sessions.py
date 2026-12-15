"""Dev helper: list an ACP agent's saved sessions for a folder (read-only; session/list).

    python scripts/acp_sessions.py <folder> <command> [args...]
"""
import json
import subprocess
import sys
import threading
import time

cwd = sys.argv[1]
p = subprocess.Popen(sys.argv[2:], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                     text=True, encoding="utf-8", cwd=cwd, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
got: dict = {}
threading.Thread(target=lambda: [got.setdefault(j.get("id"), j) for j in
                                 (json.loads(ln) for ln in p.stdout if ln.strip().startswith("{")) if "id" in j],
                 daemon=True).start()


def req(i, method, params):
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n")
    p.stdin.flush()
    t0 = time.time()
    while i not in got and time.time() - t0 < 60:
        time.sleep(0.05)
    return got.pop(i, {})


try:
    req(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {"fs": {"readTextFile": False,
        "writeTextFile": False}, "terminal": False}, "clientInfo": {"name": "connor-probe", "version": "0"}})
    r = req(2, "session/list", {"cwd": cwd})
    for s in (r.get("result") or {}).get("sessions") or []:
        print(json.dumps({k: s.get(k) for k in ("sessionId", "title", "updatedAt", "cwd")}, ensure_ascii=False))
    if "error" in r:
        print("error:", r["error"])
finally:
    p.terminate()
