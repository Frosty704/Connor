"""stdio_proc: stopping a child process survives being cancelled, and nothing blocks a thread forever."""
from __future__ import annotations

import asyncio
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from connor import stdio_proc
from connor.stdio_proc import StdioProcess

WAITS_ON_STDIN = [sys.executable, "-c", "import sys; sys.stdin.read()"]


async def until(pred, n=300, dt=0.02) -> bool:
    for _ in range(n):
        if pred():
            return True
        await asyncio.sleep(dt)
    return pred()


async def started(loop) -> tuple[StdioProcess, object]:
    """With one worker thread, so a test can hold back what goes through asyncio.to_thread."""
    loop.set_default_executor(ThreadPoolExecutor(1))
    sp = StdioProcess(WAITS_ON_STDIN, label="child")
    await sp.start(on_message=lambda line: None)
    await asyncio.sleep(0.05)                 # the reader is running (a task cancelled before it runs skips its finally)
    return sp, sp.proc


async def test_a_cancelled_stop_still_stops_the_process():
    """Cancelled before the worker thread picks it up: the call used to vanish from the queue, with
    the process still running and StdioProcess no longer holding it."""
    loop = asyncio.get_running_loop()
    sp, child = await started(loop)
    release = threading.Event()
    busy = loop.run_in_executor(None, release.wait)
    try:
        stopping = asyncio.create_task(sp.stop(grace=5))
        await asyncio.sleep(0.05)
        stopping.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stopping
        release.set()
        await busy
        assert await until(lambda: child.poll() is not None), "the process was left running"
    finally:
        release.set()
        if child.poll() is None:
            child.kill()


async def test_reader_ending_early_leaves_no_thread_blocked(monkeypatch):
    """The reader asks for the exit code; a process that's still running must not hold the thread."""
    monkeypatch.setattr(stdio_proc, "EXIT_WAIT_S", 0.1)
    loop = asyncio.get_running_loop()
    sp, child = await started(loop)
    try:
        sp.reader.cancel()
        await asyncio.gather(sp.reader, return_exceptions=True)
        assert child.poll() is None
        assert await asyncio.wait_for(loop.run_in_executor(None, lambda: "free"), 3) == "free"
    finally:
        await sp.stop(grace=5)
    assert child.poll() is not None
