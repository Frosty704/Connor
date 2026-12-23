"""Demo mode is sample data only: it must never start the real core or use the real app's profile, lock or exit log.
main.js can't run without Electron, so its own args block runs here in Node with a stub app, and the rest is read."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

MAIN = Path(__file__).resolve().parents[2] / "app" / "main" / "main.js"
SRC = MAIN.read_text(encoding="utf-8")

needs_node = pytest.mark.skipif(not shutil.which("node"), reason="needs node")


def args_block(*argv: str) -> dict:
    """What main.js decides from its arguments, up to and including the single-instance lock."""
    block = SRC[SRC.index("function argValue"):SRC.index("// ------------------------------------------------------------------ prefs")]
    js = f"""
const path = require('path');
process.argv = {json.dumps(["electron", ".", *argv])};
const seen = {{ profile: null, locked: null }};
const app = {{ setPath: (k, v) => {{ seen.profile = path.basename(v); }},
  requestSingleInstanceLock: () => {{ seen.locked = seen.profile || 'the real one'; return true; }} }};
{block}
console.log(JSON.stringify({{ ...seen, demoOnly: DEMO_ONLY }}));
"""
    r = subprocess.run(["node", "-"], input=js, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


@needs_node
@pytest.mark.parametrize("argv, profile, locked, demo_only", [
    ((), None, "the real one", False),
    (("--attach",), None, "the real one", False),
    (("--demo",), "connor-demo-profile", "connor-demo-profile", True),
    (("--demo-variant", "nokey"), "connor-demo-profile", "connor-demo-profile", True),
    (("--demo", "--attach"), None, "the real one", False),
    (("--demo", "--screenshot", "x.png"), "connor-screenshot-profile", None, True),
])
def test_only_demo_and_screenshot_runs_leave_the_real_profile(argv, profile, locked, demo_only):
    assert args_block(*argv) == {"profile": profile, "locked": locked, "demoOnly": demo_only}


def test_demo_mode_cant_start_the_core_and_stays_out_of_the_exit_log():
    guard = SRC.index("if (DEMO_ONLY) core.start = async () => {};")
    assert SRC.index("const core = new CoreProcess(") < guard < SRC.index("core.start();")
    log = SRC[SRC.index("function exitLog("):]
    assert log.index("if (ARGS.screenshot || DEMO_ONLY) return;") < log.index("appendFileSync")
