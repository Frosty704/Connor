"""The app in demo mode, with no core and no real data, at low priority. Always passes --demo.

    core\\.venv\\Scripts\\python -I scripts\\dev\\demo.py check              the control checks, prints passed and failed
    core\\.venv\\Scripts\\python -I scripts\\dev\\demo.py shot general       a screenshot of one tab, into data\\research\\shots
    core\\.venv\\Scripts\\python -I scripts\\dev\\demo.py shot chat --overlay-shots

Runs are drawn offscreen: no window appears and nothing takes the owner's focus. Add --show-window
(e.g. `demo.py shot general --show-window`) to watch one.
"""
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import BELOW_NORMAL, ELECTRON, ROOT  # noqa: E402

mode = sys.argv[1] if len(sys.argv) > 1 else "check"
out = ROOT / "data" / "research" / "shots"
out.mkdir(parents=True, exist_ok=True)
if mode == "check":
    args = ["--demo", "--demo-variant", "check", "--tab", "general", "--screenshot", str(out / "check.png")]
else:
    tab = sys.argv[2] if len(sys.argv) > 2 else "general"
    args = ["--demo", "--tab", tab, "--screenshot", str(out / f"{tab}.png"), *sys.argv[3:]]
r = subprocess.run([str(ELECTRON), "app", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                   timeout=170, creationflags=BELOW_NORMAL)
for line in r.stdout.splitlines():
    if re.search(r"DEMO CHECKS|SCREENSHOTS", line):
        print(line[:1200])
print("exit", r.returncode, (r.stderr or "")[-200:] if r.returncode else "")
