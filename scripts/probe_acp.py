"""Dev probe: ACP agent handshake only (initialize). Never opens a session or sends a prompt.

    python scripts/probe_acp.py <command> [args...]
"""
import json
import subprocess
import sys
import threading
import time

p = subprocess.Popen(sys.argv[1:], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                     text=True, encoding="utf-8", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
out: list = []
threading.Thread(target=lambda: [out.append(ln) for ln in p.stdout], daemon=True).start()
threading.Thread(target=lambda: [None for _ in p.stderr], daemon=True).start()
p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": 1, "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                                 "terminal": False},
    "clientInfo": {"name": "connor-probe", "version": "0"}}}) + "\n")
p.stdin.flush()
t0 = time.time()
reply = None
while time.time() - t0 < 30 and reply is None:
    for ln in list(out):
        try:
            j = json.loads(ln)
        except ValueError:
            continue
        if j.get("id") == 1:
            reply = j
    time.sleep(0.1)
print(json.dumps(reply, indent=1)[:2500] if reply else "no reply in 30 s")
p.terminate()
