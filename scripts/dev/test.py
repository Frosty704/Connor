"""Pytest at low priority under a hard limit, killing only its own tree. Prints a count and the failures.

    core\\.venv\\Scripts\\python -I scripts\\dev\\test.py                     the full suite (about 12 to 17 minutes)
    core\\.venv\\Scripts\\python -I scripts\\dev\\test.py tests\\test_x.py     some files
"""
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import BELOW_NORMAL, PY, ROOT  # noqa: E402

LIMIT_S = 1500
args = sys.argv[1:] or ["tests"]
out = ROOT / "data" / "logs" / "suite.out"
out.parent.mkdir(parents=True, exist_ok=True)
env = {**os.environ, "CONNOR_NO_BG_INDEX": "1", "PYTHONPATH": str(ROOT / "core")}
with open(out, "w", encoding="utf-8") as f:
    p = subprocess.Popen([str(PY), "-m", "pytest", "-p", "no:cacheprovider", "-q", "--tb=short", "-o", "faulthandler_timeout=300", *args],
                         cwd=ROOT / "core", env=env, stdout=f, stderr=subprocess.STDOUT, creationflags=BELOW_NORMAL)
    try:
        code = p.wait(LIMIT_S)
    except subprocess.TimeoutExpired:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
        code = "timed out, killed"
print("exit", code)
text = out.read_text(encoding="utf-8", errors="replace").splitlines()
dots = "".join(l.split("[")[0].strip() for l in text if l and set(l.split("[")[0].strip()) <= set(".sxFE"))
print({c: dots.count(c) for c in ".sxFE" if dots.count(c)})
for l in [x for x in text if x.startswith(("FAILED", "ERROR"))][:12]:
    print(l[:170])
for l in [x for x in text if x.startswith("E   ")][:8]:
    print(l[:170])
