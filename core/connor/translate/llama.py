"""What the local translators share: llama-server, a child process Connor owns, and the Translator
around it. gemma.py and translategemma.py hold only what differs: prompt, language mapping, request.

llama-server runs hidden inside a kill-on-close job object (connor/winproc.py), the same supervision
stdio MCP servers get, so it ends with Connor even after a crash. It listens on 127.0.0.1 on a free
port and asks for a key only this process knows. closing kills the process at once, which is what
gives the GPU memory back. Neither model gets --mmproj: both files are text only.

Only one model holds the GPU at a time. The models share a `Slot`, and whoever loads ends the other's
process first. The slot lock is held for a whole line as well, so a switch waits for the line in
progress instead of killing it. close() never takes that lock, so it can always cancel a load.
"""
from __future__ import annotations

import collections
import json
import logging
import secrets as pysecrets
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from .. import winproc
from . import install
from .base import Support, Translation, TranslatorError

log = logging.getLogger(__name__)

HEALTH_EVERY_S = 0.1
LOAD_TIMEOUT_S = 60.0         # cold load reached 12.9 s with another job on the GPU
REQUEST_TIMEOUT_S = 30.0
STOP_WAIT_S = 3.0
MAX_TOKENS = 220
THREADS = 4
CONTEXT = 768                 # 60 s of speech is about 280 prompt tokens, plus MAX_TOKENS of answer
BATCH = 256                   # less GPU memory, same text. 128 saves a little more but changes long lines


class Unavailable(Exception):
    """The server didn't answer this request."""


class LlamaServer:
    """One llama-server process in its own job object. Blocking calls; any thread."""

    def __init__(self, exe: Path, model: Path, *, gpu: bool = True, threads: int = THREADS,
                 flags: tuple[str, ...] = ()) -> None:
        self.exe, self.model, self.gpu, self.threads, self.flags = Path(exe), Path(model), gpu, threads, flags
        self.proc: subprocess.Popen | None = None
        self.job: winproc.Job | None = None
        self.port = 0
        self.key = ""
        self.stderr_tail: collections.deque[str] = collections.deque(maxlen=20)
        # no proxy: the system's proxy settings must not see, or break, a call to 127.0.0.1
        self._http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def argv(self) -> list[str]:
        return [str(self.exe), "-m", str(self.model), "--host", "127.0.0.1", "--port", str(self.port),
                "-c", str(CONTEXT), "-b", str(BATCH), "-ub", str(BATCH), "-ngl", "99" if self.gpu else "0",
                "--no-webui", "-np", "1", "-t", str(self.threads), *self.flags]

    def start(self, cancelled: threading.Event, timeout: float = LOAD_TIMEOUT_S) -> None:
        """Launch and wait until the model is loaded. Raises TranslatorError."""
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.key = pysecrets.token_urlsafe(24)
        job = winproc.Job()
        try:
            proc = winproc.spawn(self.argv(), env=winproc.child_env({"LLAMA_API_KEY": self.key}), cwd=self.exe.parent,
                                 job=job, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        except (OSError, ValueError) as e:
            job.close()
            log.warning("llama-server didn't start: %s", e)
            raise TranslatorError("The local translator couldn't start.") from None
        self.proc, self.job = proc, job
        threading.Thread(target=self._drain, args=(proc,), daemon=True, name="llama-server-err").start()
        log.info("llama-server started (pid %s, %s)", proc.pid, "GPU" if self.gpu else "CPU")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancelled.is_set():
                self.stop()
                raise TranslatorError("Starting the local translator was cancelled.")
            if proc.poll() is not None:
                log.warning("llama-server exited with code %s: %s", proc.returncode, " | ".join(self.stderr_tail))
                self.stop()
                raise TranslatorError("The local translator stopped while it was loading.")
            if self._healthy():
                return
            cancelled.wait(HEALTH_EVERY_S)
        self.stop()
        raise TranslatorError("The local translator took too long to load.")

    def stop(self) -> None:
        """Kill it now. The job handle closes even if the kill fails, and that ends it too."""
        proc, self.proc = self.proc, None
        job, self.job = self.job, None
        try:
            if proc is not None and proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(STOP_WAIT_S)
                except subprocess.TimeoutExpired:
                    log.warning("llama-server (pid %s) didn't exit in time", proc.pid)
        except OSError as e:
            log.warning("stopping llama-server: %s", e)
        finally:
            if job is not None:
                job.close()
            if proc is not None:
                log.info("llama-server stopped (pid %s)", proc.pid)

    def _drain(self, proc: subprocess.Popen) -> None:
        """An unread pipe would stall the server once it fills. The tail only reaches the log when
        loading fails, and the server doesn't print prompts at this log level."""
        try:
            for raw in iter(proc.stderr.readline, b""):
                self.stderr_tail.append(raw.decode("utf-8", "replace").rstrip()[:300])
        except (OSError, ValueError):
            pass

    def _healthy(self) -> bool:
        try:
            with self._http.open(f"http://127.0.0.1:{self.port}/health", timeout=2) as r:
                return r.status == 200
        except (urllib.error.URLError, OSError):
            return False

    def post(self, path: str, body: dict, *, timeout: float = REQUEST_TIMEOUT_S) -> dict:
        """Raises Unavailable if the server can't be reached or answers with an error."""
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.key}"})
        try:
            with self._http.open(req, timeout=timeout) as r:
                return json.loads(r.read())
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise Unavailable(type(e).__name__) from None


class Slot:
    """The one llama-server the local models take turns on."""

    def __init__(self) -> None:
        self.lock = threading.RLock()         # a whole load, or a whole line
        self.holder: "LocalTranslator | None" = None


class LocalTranslator:
    """A Translator on LlamaServer. Loads on demand, so a process closed for being idle, or for the
    other model, comes back with the next line. Takes `make_server` so tests never start a model."""

    id = ""                                   # also the key in install.MODELS
    flags: tuple[str, ...] = ()               # the rest of llama-server's command line

    def __init__(self, *, gpu: bool = True, make_server=LlamaServer, slot: Slot | None = None) -> None:
        self.gpu = gpu
        self._make = make_server
        self._slot = slot or Slot()
        self._srv = None
        self._lock = threading.Lock()         # starting and stopping
        self._cancel = threading.Event()      # a close() is waiting on a load
        self._closes = 0
        self._busy = 0
        self._last_used = 0.0

    # ------------------------------------------------------------------ what each model provides
    def supports(self, src: str, tgt: str) -> Support:
        raise NotImplementedError

    def warm(self, srv) -> None:
        """A short request: the first one pages the model in. Raises Unavailable."""
        raise NotImplementedError

    def ask(self, srv, text: str, src: str, tgt: str, glossary: dict[str, str] | None) -> str:
        """Raises Unavailable."""
        raise NotImplementedError

    # ------------------------------------------------------------------ shared
    @property
    def needs_gpu(self) -> bool:
        return self.gpu

    @property
    def running(self) -> bool:
        s = self._srv
        return s is not None and s.alive

    @property
    def busy(self) -> bool:
        """Answering a line right now (resources.py refuses to unload it then)."""
        return self._busy > 0

    @property
    def pid(self) -> int | None:
        """The server's process, for resources.py (its own video memory)."""
        s = self._srv
        proc = getattr(s, "proc", None) if s is not None and s.alive else None
        return getattr(proc, "pid", None)

    def ready(self) -> tuple[bool, str]:
        if install.installed(self.id):
            return True, ""
        return False, f"{install.MODELS[self.id].name} isn't installed. Install it in the Translation engine box."

    def _start(self) -> None:
        """Hold the slot. Ends the other model's process, then starts this one if it isn't up."""
        other = self._slot.holder
        if other is not None and other is not self:
            other._stop()
        self._slot.holder = self
        with self._lock:
            if self.running:
                return
            if self._srv is not None:
                self._srv.stop()
                self._srv = None
            ok, why = self.ready()
            if not ok:
                raise TranslatorError(why)
            f = install.files(model=self.id)
            srv = self._make(f.server, f.model, gpu=self.gpu, flags=self.flags)
            srv.start(self._cancel)
            try:
                self.warm(srv)
            except Unavailable:
                srv.stop()
                raise TranslatorError("The local translator didn't answer.") from None
            self._srv = srv
            self._last_used = time.monotonic()

    def load(self) -> None:
        asked = self._closes
        with self._slot.lock:
            if asked != self._closes:         # closed while the other model held the slot
                raise TranslatorError("Starting the local translator was cancelled.")
            self._start()

    def translate(self, text: str, src: str, tgt: str, glossary: dict[str, str] | None = None) -> Translation:
        can = self.supports(src, tgt)
        if not can:
            raise TranslatorError(can.reason)
        t0 = time.perf_counter()
        for attempt in (1, 2):
            with self._slot.lock:
                self._start()
                srv = self._srv
                if srv is None:
                    continue                  # closed between the two lines
                with self._lock:
                    self._busy += 1
                try:
                    out = self.ask(srv, text, src, tgt, glossary)
                    self._last_used = time.monotonic()
                    return Translation(out, int((time.perf_counter() - t0) * 1000), self.id)
                except Unavailable as e:
                    log.warning("llama-server didn't answer (%s, try %d)", e, attempt)
                finally:
                    with self._lock:
                        self._busy -= 1
        raise TranslatorError("The local translator stopped responding.")

    def idle_s(self) -> float:
        """Seconds since the last line, 0 while it isn't loaded or is answering."""
        if not self.running or self._busy or not self._last_used:
            return 0.0
        return time.monotonic() - self._last_used

    def _stop(self) -> None:
        self._cancel.set()
        try:
            with self._lock:
                srv, self._srv = self._srv, None
                if srv is not None:
                    srv.stop()
        finally:
            self._cancel.clear()

    def close(self) -> None:
        """Back to holding no GPU memory. A load in progress gives up first."""
        self._closes += 1
        self._stop()
