"""Dev probe: ACP initialize + session/new in a scratch folder, print the session's model/mode/config
options, then delete the session. Never sends a prompt.

    python scripts/probe_acp_session.py <scratch-dir> <command> [args...]
"""
import json
import os
import subprocess
import sys
import threading
import time

cwd = os.path.abspath(sys.argv[1])
os.makedirs(cwd, exist_ok=True)
p = subprocess.Popen(sys.argv[2:], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                     text=True, encoding="utf-8", cwd=cwd, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
msgs: list = []
threading.Thread(target=lambda: [msgs.append(ln) for ln in p.stdout], daemon=True).start()


def req(i, method, params, wait=60):
    p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n")
    p.stdin.flush()
    t0 = time.time()
    while time.time() - t0 < wait:
        for ln in list(msgs):
            try:
                j = json.loads(ln)
            except ValueError:
                continue
            if j.get("id") == i:
                return j
        time.sleep(0.1)
    return {"error": "timeout"}


try:
    init = req(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {"fs": {"readTextFile": False,
               "writeTextFile": False}, "terminal": False}, "clientInfo": {"name": "connor-probe", "version": "0"}})
    caps = init.get("result", {}).get("agentCapabilities", {})
    s = req(2, "session/new", {"cwd": cwd, "mcpServers": []})
    res = s.get("result") or s
    sid = res.get("sessionId")
    out = {k: v for k, v in res.items() if k != "sessionId"}
    txt = json.dumps(out, indent=1)
    print(txt[:9000])
    notes = [json.loads(m) for m in msgs if '"session/update"' in m]
    print("updates:", [n["params"]["update"].get("sessionUpdate") for n in notes][:10])
    if sid and "delete" in (caps.get("sessionCapabilities") or {}):
        d = req(3, "session/delete", {"sessionId": sid})
        print("deleted:", "error" not in d, d.get("error"))
finally:
    p.terminate()
