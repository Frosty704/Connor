"""A tiny MCP server on stdio for the tests (newline-delimited JSON-RPC on stdin/stdout).

    python fake_stdio_mcp.py [--crash-on-start] [--ignore-eof] [--echo-env NAME]...

Tools: echo {text}, env {name} (value of an environment variable), crash (exits with code 3),
child (starts a grandchild that sleeps; -> its pid), big {n} (n characters), spam (token-like
lines on stderr), slow {s}. On start it writes "fake stdio server ready" and, for every
--echo-env NAME, "NAME=<value>" to stderr (the client must redact secret values from logs).
Exits when stdin closes unless --ignore-eof (then only terminate() stops it).
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

TOOLS = [
    {"name": "echo", "description": "Echo text back", "annotations": {"readOnlyHint": True},
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}},
    {"name": "env", "description": "Value of an environment variable",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}}},
    {"name": "crash", "description": "Exit with code 3"},
    {"name": "child", "description": "Start a sleeping grandchild"},
    {"name": "big", "description": "Return n characters",
     "inputSchema": {"type": "object", "properties": {"n": {"type": "integer"}}}},
    {"name": "spam", "description": "Write token-like lines to stderr"},
    {"name": "slow", "description": "Sleep s seconds",
     "inputSchema": {"type": "object", "properties": {"s": {"type": "number"}}}},
]


def send(msg: dict) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def log(text: str) -> None:
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


def call(name: str, args: dict) -> list[dict]:
    if name == "echo":
        return [{"type": "text", "text": str(args.get("text", ""))}]
    if name == "env":
        return [{"type": "text", "text": os.environ.get(str(args.get("name")), "<unset>")}]
    if name == "crash":
        log("crashing on purpose")
        sys.stdout.flush()
        os._exit(3)
    if name == "child":
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return [{"type": "text", "text": str(p.pid)}]
    if name == "big":
        return [{"type": "text", "text": "x" * int(args.get("n", 1000))}]
    if name == "spam":
        for i in range(60):
            log(f"line {i} Authorization: Bearer abcdef0123456789abcdef api_key=zz99yy88xx77ww66")
        return [{"type": "text", "text": "spammed"}]
    if name == "slow":
        time.sleep(float(args.get("s", 1)))
        return [{"type": "text", "text": "slept"}]
    raise KeyError(name)


def main() -> None:
    argv = sys.argv[1:]
    if "--crash-on-start" in argv:
        log("fatal: missing configuration")
        sys.exit(2)
    ignore_eof = "--ignore-eof" in argv
    log("fake stdio server ready")
    for i, a in enumerate(argv):
        if a == "--echo-env" and i + 1 < len(argv):
            log(f"{argv[i + 1]}={os.environ.get(argv[i + 1], '')}")
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)
        mid, method = msg.get("id"), msg.get("method")
        if mid is None:
            continue                                   # notification
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-stdio", "version": "0.1"}}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            p = msg.get("params") or {}
            try:
                send({"jsonrpc": "2.0", "id": mid, "result": {"content": call(p.get("name"), p.get("arguments") or {})}})
            except KeyError:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool"}})
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
        else:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}})
    if ignore_eof:
        while True:
            time.sleep(1)


if __name__ == "__main__":
    main()
