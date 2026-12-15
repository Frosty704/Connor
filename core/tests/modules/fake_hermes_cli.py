"""Stands in for hermes.exe in the tests. Its arguments go to $FAKE_CLI_LOG.

    chat ...      prints the banner line with $FAKE_SESSION (nothing when empty), then waits like
                  the real program does until it is stopped
    mcp add ...   reads the answer to "enable all tools?" and reports it saved
"""
from __future__ import annotations

import json
import os
import sys
import time

LOG = os.environ.get("FAKE_CLI_LOG")
if LOG:
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(sys.argv[1:]) + "\n")
args = sys.argv[3:] if sys.argv[1:2] == ["-p"] else sys.argv[1:]
if args[:1] == ["chat"]:
    sid = os.environ.get("FAKE_SESSION", "")
    if sid:
        print(f"Hermes Agent   Session: {sid}", flush=True)
    elif os.environ.get("FAKE_CLI_REFUSES"):
        sys.exit(1)
    time.sleep(30)
elif args[:2] == ["mcp", "add"]:
    print("Enable all tools?", flush=True)
    answer = sys.stdin.readline().strip()
    print(f"Saved 'connor' (answer {answer})" if answer == "y" else "Cancelled.", flush=True)
