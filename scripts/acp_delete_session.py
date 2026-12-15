"""Dev helper: delete one saved ACP agent session (session/delete), then list what's left in its folder.

    python scripts/acp_delete_session.py <folder> <sessionId> <command> [args...]
"""
import json
import subprocess
import sys
import threading
import time

cwd, sid = sys.argv[1], sys.argv[2]
p = subprocess.Popen(sys.argv[3:], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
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
    init = req(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {"fs": {"readTextFile": False,
               "writeTextFile": False}, "terminal": False}, "clientInfo": {"name": "connor-probe", "version": "0"}})
    caps = ((init.get("result") or {}).get("agentCapabilities") or {}).get("sessionCapabilities") or {}
    if "delete" not in caps:
        sys.exit("this agent can't delete sessions")
    r = req(2, "session/delete", {"sessionId": sid})
    print("delete", sid, "->", "ok" if "result" in r else r.get("error"))
    left = req(3, "session/list", {"cwd": cwd})
    print("left in folder:", [s.get("title") for s in (left.get("result") or {}).get("sessions") or []])
finally:
    p.terminate()
