"""A child process Connor talks to over newline-delimited messages on stdin/stdout (MCP stdio
servers, ACP coding agents).

    proc = StdioProcess(argv, env=env, cwd=cwd, label="notes", redact_values=[secret])
    await proc.start(on_message=handle_line, on_exit=handle_exit)   # handle_line(bytes) may be async
    await proc.send(b'{"jsonrpc":"2.0",...}\\n')
    await proc.stop()                                               # stdin closed -> wait -> terminate -> kill

* Launch through connor/winproc.py: hidden (CREATE_NO_WINDOW), suspended until it is inside a
  kill-on-close job object - nothing it starts can outlive Connor, even after a crash.
* stdout is split into lines by a reader thread; each non-empty line goes to `on_message` in
  order, on the event loop. A line longer than `max_message_bytes` is dropped (with a warning).
* stderr goes to a rate-limited DEBUG log (STDERR_LINES_PER_WINDOW per STDERR_WINDOW_S) with
  secret values and token-like text redacted; the last lines are kept in `stderr_tail` for error
  messages.
* An exit that `stop()` didn't cause calls `on_exit(code, reason)` (reason includes the exit code
  and the last stderr line).
"""
from __future__ import annotations

import asyncio
import collections
import logging
import re
import subprocess
import threading
import time
from typing import Any, Awaitable, Callable

from . import winproc

log = logging.getLogger(__name__)

MAX_MESSAGE = 32 * 1024 * 1024
STDERR_LINES_PER_WINDOW = 20
STDERR_WINDOW_S = 10.0
STOP_GRACE_S = 3.0
EXIT_WAIT_S = 2.0
_TOO_BIG = object()
_stopping: set[asyncio.Task] = set()      # shutdowns under way (the loop only keeps weak references)


# --------------------------------------------------------------------------- redaction
_SCHEME = re.compile(r"(?i)\b(bearer|basic|token|password|passwd|secret)(\s+)[^\s\"',;\[]{6,}")
_KEYVAL = re.compile(r"(?i)\b(token|api[_-]?key|apikey|access[_-]?key|authorization|password|passwd|secret"
                     r"|client[_-]?secret)(\"?\s*[:=]\s*\"?)(?!(?:bearer|basic|token)\b)(?!\[)[^\s\"',;]{4,}")
_SHAPES = [
    re.compile(r"\b(sk|pk|rk|ghp|gho|ghs|github_pat|xox[abprs]|glpat|AKIA)[-_A-Za-z0-9]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"),     # JWT
    re.compile(r"\b[A-Za-z0-9+/_-]{40,}={0,2}"),                                        # long opaque blobs
]


def redact(text: str, values: list[str] | tuple[str, ...] = ()) -> str:
    """Strip known secret values and anything that looks like a credential from a log line."""
    s = str(text)
    for v in values or ():
        if v and len(v) >= 4:
            s = s.replace(v, "[secret]")
    s = _SCHEME.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", s)
    s = _KEYVAL.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", s)
    for rx in _SHAPES:
        s = rx.sub("[redacted]", s)
    return s


class ProcessGone(Exception):
    """The process isn't running (or closed its stdin)."""


# --------------------------------------------------------------------------- the process
class StdioProcess:
    def __init__(self, argv: list[str], *, env: dict[str, str] | None = None, cwd: str | None = None,
                 label: str = "", redact_values: list[str] | None = None,
                 max_message_bytes: int = MAX_MESSAGE, logger: logging.Logger | None = None) -> None:
        self.argv = list(argv)
        self.env = env
        self.cwd = cwd
        self.label = label or "process"
        self.redact_values = [v for v in (redact_values or []) if v]
        self.max_message_bytes = max_message_bytes
        self.log = logger or log
        self.stderr_tail: collections.deque[str] = collections.deque(maxlen=20)
        self.exit_code: int | None = None
        self.pid: int | None = None
        self.proc: subprocess.Popen | None = None
        self.job: winproc.Job | None = None
        self.reader: asyncio.Task | None = None
        self.closing = False
        self._wlock = asyncio.Lock()

    # ------------------------------------------------------------------ state
    @property
    def alive(self) -> bool:
        return (self.proc is not None and self.proc.poll() is None
                and self.reader is not None and not self.reader.done())

    def why(self) -> str:
        """" (exit code N): <last stderr line>" - for error messages."""
        code = self.exit_code if self.exit_code is not None else (self.proc.poll() if self.proc else None)
        last = self.stderr_tail[-1] if self.stderr_tail else ""
        return (f" (exit code {code})" if code is not None else "") + (f": {last[:200]}" if last else "")

    # ------------------------------------------------------------------ start / stop
    async def start(self, on_message: Callable[[bytes], Any],
                    on_exit: Callable[[int | None, str], Any] | None = None) -> None:
        """Launch. Raises OSError / ValueError when the program can't be started."""
        loop = asyncio.get_running_loop()
        self.exit_code = None
        self.stderr_tail.clear()
        self.closing = False
        job = winproc.Job()
        try:
            proc = await asyncio.to_thread(winproc.spawn, self.argv, env=self.env, cwd=self.cwd, job=job)
        except (OSError, ValueError):
            job.close()
            raise
        self.proc, self.job, self.pid = proc, job, proc.pid
        q: asyncio.Queue = asyncio.Queue()
        threading.Thread(target=self._pump_stdout, args=(proc, loop, q), daemon=True,
                         name=f"stdio-{self.label}-out").start()
        threading.Thread(target=self._pump_stderr, args=(proc,), daemon=True,
                         name=f"stdio-{self.label}-err").start()
        self.reader = asyncio.create_task(self._read(proc, q, on_message, on_exit), name=f"stdio-{self.label}")
        self.log.info("%s: started pid %s", self.label, proc.pid)

    async def stop(self, grace: float | None = None) -> int | None:
        """stdin closed -> wait `grace` -> terminate -> kill; then the job is closed (which ends
        anything the process started). -> exit code.

        Cancelling this only stops the waiting: the shutdown carries on. A module's teardown cancels
        its tasks, and one of them can be in here; half a stop would leave the process running with
        nothing left that knows about it."""
        proc, self.proc = self.proc, None
        job, self.job = self.job, None
        reader, self.reader = self.reader, None
        self.closing = True
        if reader is asyncio.current_task():      # stopped from its own reader: that one ends by itself
            reader = None
        work = asyncio.create_task(self._shut_down(proc, job, reader, STOP_GRACE_S if grace is None else grace),
                                   name=f"stdio-{self.label}-stop")
        _stopping.add(work)
        work.add_done_callback(_stopping.discard)
        return await asyncio.shield(work)

    async def _shut_down(self, proc: subprocess.Popen | None, job: winproc.Job | None,
                         reader: asyncio.Task | None, grace: float) -> int | None:
        code = None
        if proc is not None:
            code = await asyncio.to_thread(_stop_process, proc, grace)
            self.log.info("%s: stopped (pid %s, exit code %s)", self.label, proc.pid, code)
            for s in (proc.stdout, proc.stderr):
                try:
                    if s:
                        s.close()
                except OSError:
                    pass
        if job is not None:
            job.close()
        if reader is not None and not reader.done():
            reader.cancel()
            try:
                await reader
            except BaseException:
                pass
        return code

    # ------------------------------------------------------------------ I/O
    async def send(self, data: bytes, timeout: float = 30.0) -> None:
        """Write one message (data must end with b"\\n"). Raises ProcessGone / asyncio.TimeoutError."""
        proc = self.proc
        if proc is None or proc.poll() is not None:
            raise ProcessGone(f"{self.label} isn't running")
        if len(data) > self.max_message_bytes:
            raise ValueError("message too large")
        async with self._wlock:
            try:
                await asyncio.wait_for(asyncio.to_thread(_write, proc, data), timeout)
            except (OSError, ValueError) as e:
                raise ProcessGone(f"{self.label} closed its input ({type(e).__name__})") from None

    def _pump_stdout(self, proc: subprocess.Popen, loop: asyncio.AbstractEventLoop, q: asyncio.Queue) -> None:
        def put(item) -> None:
            try:
                loop.call_soon_threadsafe(q.put_nowait, item)
            except RuntimeError:                 # loop closed
                pass
        buf = bytearray()
        skipping = False
        out = proc.stdout
        try:
            while True:
                chunk = out.read1(65536) if hasattr(out, "read1") else out.read(65536)
                if not chunk:
                    break
                buf += chunk
                while True:
                    i = buf.find(b"\n")
                    if i < 0:
                        break
                    line = bytes(buf[:i])
                    del buf[:i + 1]
                    if skipping:
                        skipping = False
                        continue
                    if line.strip():
                        put(line)
                if len(buf) > self.max_message_bytes:
                    buf.clear()
                    skipping = True
                    put(_TOO_BIG)
        except (OSError, ValueError):
            pass
        finally:
            if buf.strip() and not skipping:
                put(bytes(buf))
            put(None)

    def _pump_stderr(self, proc: subprocess.Popen) -> None:
        window_start, shown, hidden = time.monotonic(), 0, 0
        try:
            for raw in iter(proc.stderr.readline, b""):
                line = redact(raw.decode("utf-8", "replace").rstrip()[:500], self.redact_values)
                if not line.strip():
                    continue
                self.stderr_tail.append(line)
                now = time.monotonic()
                if now - window_start >= STDERR_WINDOW_S:
                    if hidden:
                        self.log.debug("%s stderr: ... %d lines not shown", self.label, hidden)
                    window_start, shown, hidden = now, 0, 0
                if shown < STDERR_LINES_PER_WINDOW:
                    shown += 1
                    self.log.debug("%s stderr: %s", self.label, line)
                else:
                    hidden += 1
        except (OSError, ValueError):
            pass

    async def _read(self, proc: subprocess.Popen, q: asyncio.Queue, on_message, on_exit) -> None:
        try:
            while True:
                line = await q.get()
                if line is None:
                    break
                if line is _TOO_BIG:
                    self.log.warning("%s: dropped a message larger than %d MB", self.label,
                                     self.max_message_bytes // (1024 * 1024))
                    continue
                try:
                    r = on_message(line)
                    if asyncio.iscoroutine(r):
                        await r
                except Exception:
                    self.log.exception("%s: handling a message failed", self.label)
        except asyncio.CancelledError:
            raise
        finally:
            try:
                self.exit_code = await asyncio.to_thread(_exit_code, proc, EXIT_WAIT_S)
            except Exception:
                self.exit_code = proc.poll()
            if not self.closing and on_exit is not None:
                reason = f"{self.label} exited{self.why()}"
                try:
                    r = on_exit(self.exit_code, reason)
                    if asyncio.iscoroutine(r):
                        asyncio.get_running_loop().create_task(r)
                except Exception:
                    self.log.exception("%s: on_exit failed", self.label)


def _write(proc: subprocess.Popen, data: bytes) -> None:
    proc.stdin.write(data)
    proc.stdin.flush()


def _exit_code(proc: subprocess.Popen, wait: float) -> int | None:
    """Bounded, unlike wait_for(to_thread(proc.wait)): that gives up but leaves the thread blocked
    for as long as the process lives, and asyncio can't close its loop until the thread is free."""
    try:
        return proc.wait(wait)
    except subprocess.TimeoutExpired:
        return proc.poll()


def _stop_process(proc: subprocess.Popen, grace: float) -> int | None:
    try:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
    except OSError:
        pass
    for action, wait in ((None, grace), (proc.terminate, 2.0), (proc.kill, 2.0)):
        if action is not None:
            try:
                action()
            except OSError:
                pass
        try:
            return proc.wait(wait)
        except subprocess.TimeoutExpired:
            continue
    return proc.poll()
