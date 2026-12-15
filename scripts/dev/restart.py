"""Restart the owner's Connor at a quiet moment. It only restarts a Connor that's running: if the owner
closed it, it stays closed unless --start is given. Check the result with status.py afterwards.

    core\\.venv\\Scripts\\python -I scripts\\dev\\restart.py          wait for 3 quiet minutes in the persona and an idle Hermes
    core\\.venv\\Scripts\\python -I scripts\\dev\\restart.py --now    the owner asked: don't wait
    core\\.venv\\Scripts\\python -I scripts\\dev\\restart.py --start  also start it if it isn't running
    core\\.venv\\Scripts\\python -I scripts\\dev\\restart.py --dry    say what it would do, and do nothing

Run it with no pipes on Connor: a child that inherits them keeps the caller waiting for ever.
"""
import os
import sqlite3
import subprocess
import sys
import time

import psutil

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import PY, ROOT  # noqa: E402

QUIET_S, GIVE_UP_S = 180, 1800
now, start, dry = "--now" in sys.argv, "--start" in sys.argv, "--dry" in sys.argv


def mains() -> list[psutil.Process]:
    """Connor's Electron main process: started by start-connor.cmd, so not a demo run."""
    out = []
    for p in psutil.process_iter(["name", "cmdline"]):
        c = " ".join(p.info["cmdline"] or [])
        if (p.info["name"] or "").lower() == "electron.exe" and "scripts\\..\\app" in c and "--type=" not in c:
            out.append(p)
    return out


def last_persona() -> float:
    d = sqlite3.connect(f"file:{ROOT / 'data' / 'connor.sqlite3'}?mode=ro", uri=True)
    try:
        return float((d.execute("select max(ts) from persona_log").fetchone() or (0,))[0] or 0)
    finally:
        d.close()


def hermes_busy() -> bool:
    r = subprocess.run([str(PY), "scripts\\devclient.py", "hermes.status"], cwd=ROOT, capture_output=True, text=True, timeout=30)
    return '"running": true' in r.stdout


running = mains()
if not running and not start:
    print("Connor isn't running, so nothing was restarted. The owner may have closed it: --start starts it.")
    raise SystemExit
print(f"Connor running: {len(running)}")
if dry:
    print(f"would {'restart' if running else 'start'} it, {'now' if now else 'after 3 quiet minutes'}")
    raise SystemExit
t0 = time.time()
while running and not now:
    idle = time.time() - last_persona()
    if idle >= QUIET_S and not hermes_busy():
        print(f"quiet for {idle:.0f} s after waiting {time.time() - t0:.0f} s")
        break
    if time.time() - t0 > GIVE_UP_S:
        print(f"gave up after {GIVE_UP_S} s: the persona was active {idle:.0f} s ago. Not restarted.")
        raise SystemExit
    time.sleep(15)
for p in mains():
    p.terminate()
    print("stopped", p.pid)
time.sleep(6)
subprocess.run(["cmd", "/c", "scripts\\start-connor.cmd"], cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
               stderr=subprocess.DEVNULL, timeout=60)
time.sleep(25)
after = mains()
print("Connor running after:", len(after), "since", [time.strftime("%H:%M:%S", time.localtime(p.create_time())) for p in after])
