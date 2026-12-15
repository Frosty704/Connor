"""Entry point: `python -m connor [--port N]`.

Electron starts this with env CONNOR_TOKEN / CONNOR_PORT. Run standalone for
development; the port/token are then written to data/runtime.json.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import secrets as pysecrets
import signal
import sys

from aiohttp import web

from . import paths
from .builtin import register_builtin_commands
from .config import SettingsStore
from .core import Core
from .hub import hub
from .logsetup import setup_logging
from .server import build_app

log = logging.getLogger("connor")


async def amain(port: int, token: str) -> None:
    paths.ensure_dirs()
    settings = SettingsStore()
    loop = asyncio.get_running_loop()
    hub.bind_loop(loop)
    setup_logging(hub)

    core = Core(hub, settings, port, token)
    register_builtin_commands(core)
    app = build_app(hub, token, core)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    actual_port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    core.port = actual_port
    paths.RUNTIME_PATH.write_text(json.dumps({"port": actual_port, "token": token, "pid": os.getpid()}))
    # Electron reads this line from stdout to learn the port.
    print(f"CONNOR_READY port={actual_port}", flush=True)
    log.info("core listening on 127.0.0.1:%s", actual_port)

    await core.start()

    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))

    @hub.command("core.shutdown")
    def _shutdown(data, client):
        loop.call_soon(stop.set)
        return {"ok": True}

    # Exit when the parent (Electron) closes our stdin.
    if os.environ.get("CONNOR_WATCH_STDIN") == "1":
        def _watch():
            try:
                sys.stdin.read()
            finally:
                loop.call_soon_threadsafe(stop.set)
        import threading
        threading.Thread(target=_watch, daemon=True).start()

    await stop.wait()
    log.info("shutting down")
    _start_exit_watchdog(10.0)
    try:
        paths.RUNTIME_PATH.unlink()
    except FileNotFoundError:
        pass
    await core.stop()
    await runner.cleanup()


def _start_exit_watchdog(seconds: float) -> None:
    """If an orderly shutdown stalls (native threads, device handles), force exit."""
    import threading

    def _kill():
        logging.getLogger("connor").warning("shutdown watchdog fired after %.0fs - forcing exit", seconds)
        logging.shutdown()
        os._exit(0)

    t = threading.Timer(seconds, _kill)
    t.daemon = True
    t.start()


def main() -> None:
    ap = argparse.ArgumentParser(prog="connor")
    ap.add_argument("--port", type=int, default=int(os.environ.get("CONNOR_PORT", "0")))
    args = ap.parse_args()
    token = os.environ.get("CONNOR_TOKEN") or pysecrets.token_urlsafe(24)
    asyncio.run(amain(args.port, token))
    # Services are stopped and state is flushed. Skip interpreter finalization: native
    # libraries (CUDA/ctranslate2, keyboard hooks, audio) can hang or crash during it.
    logging.shutdown()
    sys.stdout.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
