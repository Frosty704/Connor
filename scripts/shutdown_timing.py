"""Dev check: how long does the core take to exit after its stdin closes?"""
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
env = dict(os.environ, CONNOR_WATCH_STDIN="1", CONNOR_NO_BG_INDEX="1", PYTHONUNBUFFERED="1")
p = subprocess.Popen([str(ROOT / "core/.venv/Scripts/python.exe"), "-m", "connor"], cwd=ROOT / "core",
                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, text=True)
t0 = time.time()
lines = []
for line in p.stdout:
    lines.append(line.rstrip())
    if "service vr started" in line:
        break
print(f"started in {time.time()-t0:.1f}s")
time.sleep(float(sys.argv[1]) if len(sys.argv) > 1 else 3)
t1 = time.time()
p.stdin.close()
try:
    rest, _ = p.communicate(timeout=30)
    lines += rest.splitlines()
    print(f"exited in {time.time()-t1:.2f}s code={p.returncode}")
except subprocess.TimeoutExpired:
    p.kill()
    print("did not exit within 30s")
for l in lines[-15:]:
    print("  ", l[:200])
