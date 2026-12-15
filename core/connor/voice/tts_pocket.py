"""Pocket TTS (Kyutai): free character voices on this PC, on the CPU, through a worker process of its own.

* Optional (pocket_install.py puts a Python folder in tools\\pocket-tts\\ and the weights in models\\pocket-tts\\).
  Nothing is started until the first sentence, or the warm-up when Pocket is the chosen voice. Not installed:
  available() is False and the speech engine uses the next voice in its fallback order (speech.py).
* The model runs in pocket_worker.py, a child of this process: hidden, in a kill-on-close job object (it ends with
  Connor even after a crash), below normal priority, one thread for the maths, no network. Connor talks to it over
  its stdin and stdout pipes, so there is no port and no firewall prompt, and a crash of it takes Connor down with
  it never: the sentence goes to the next voice. Its protocol is in pocket_worker.py.
* Streaming: the worker sends each 80 ms of audio as it is made, and this provider yields it as it comes
  (first audio 0.10 to 0.14 s after the request in the benchmark).
* Stopping mid-sentence: cancelling the consumer sends `stop`; the worker's library checks it every frame, so the
  sentence ends within about 80 ms. The worker is only asked for the next sentence after it has said `done` for the
  stopped one; if it hasn't within STOP_WAIT_S it is killed and started again.
* A voice is a state file (a voice package's, or the built-in Alba). The worker keeps up to six loaded.
* Memory: about 1.25 GB while it is loaded. The worker is ended after IDLE_UNLOAD_S without speech, which gives all
  of it back. Rate and pitch don't apply: the library has no speed control.
* Never says a file name or an error code: a failure is one plain sentence (the details go to Connor's log).
"""
from __future__ import annotations

import asyncio
import collections
import itertools
import json
import logging
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from . import pocket_install
from .tts_base import TTSError, TTSOptions, TTSProvider

log = logging.getLogger(__name__)

BUILTIN = {"builtin:alba": ("Alba", "alba.safetensors")}      # id -> (name, file in models\\pocket-tts\\)
DEFAULT_VOICE = "builtin:alba"
IDLE_UNLOAD_S = float(pocket_install.IDLE_UNLOAD_S)
LOAD_TIMEOUT_S = 120.0       # a cold start: Python, torch and the weights from a slow disk or a scanner
VOICE_TIMEOUT_S = 20.0       # one voice state, under 0.1 s normally
CHUNK_TIMEOUT_S = 15.0       # no audio and no answer from the worker for this long: it is hung
STOP_WAIT_S = 2.0            # the worker has this long to say `done` for a sentence that was stopped
MAX_FRAME = 16 << 20
CRASHES_BEFORE_OFF = 3
NOT_INSTALLED = "Pocket isn't installed. Install it in the Voice tab."
BROKEN = "Pocket couldn't start. Remove it and install it again in the Voice tab."
LOADING = "Pocket is loading."
LOCALE = "en-US"


class _Tick:
    """Put in a queue by a timer: the wait for the next item has run out."""


async def _get(q: asyncio.Queue, timeout: float):
    """q.get() that raises TimeoutError after `timeout`, and that never swallows a cancellation.

    Not asyncio.wait_for: before Python 3.12 it can swallow the cancel when its inner wait finishes in the same
    instant, and audio arrives every 80 ms, so a barge-in (SpeechEngine.stop_now cancels the task) could
    be lost and the old sentence carry on playing."""
    mine = _Tick()
    handle = asyncio.get_running_loop().call_later(timeout, q.put_nowait, mine)
    try:
        while True:
            item = await q.get()
            if not isinstance(item, _Tick):
                return item
            if item is mine:
                raise asyncio.TimeoutError
            # another call's timer that fired just after its item arrived: not ours, go on waiting
    finally:
        handle.cancel()


async def _wait_set(ev: asyncio.Event, timeout: float) -> bool:
    """True when `ev` is set within `timeout`. Cancellation passes through (see _get)."""
    if ev.is_set():
        return True
    waiter = asyncio.ensure_future(ev.wait())
    try:
        await asyncio.wait({waiter}, timeout=timeout)
    finally:
        waiter.cancel()
    return ev.is_set()


def _read_exact(fp, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        b = fp.read(n - len(buf))
        if not b:
            return None
        buf += b
    return bytes(buf)


def _spawn_hidden(argv: list[str], env: dict, cwd: Path):
    """The worker: no window, in a kill-on-close job. -> (Popen, Job)."""
    from .. import winproc
    job = winproc.Job()
    try:
        proc = winproc.spawn(argv, env=winproc.child_env(env), cwd=cwd, job=job, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except BaseException:
        job.close()
        raise
    return proc, job


class _Worker:
    """One worker process and what it has said. Created and used on the event loop; two threads of its own read
    the pipes and hand each frame over with call_soon_threadsafe."""

    def __init__(self, loop: asyncio.AbstractEventLoop, proc: subprocess.Popen, job) -> None:
        self.loop, self.proc, self.job = loop, proc, job
        self.alive = True
        self.ctl: asyncio.Queue = asyncio.Queue()          # ready, voice_ok, and errors that belong to no say
        self.say_q: asyncio.Queue | None = None            # the consumer of the say under way, None once it left
        self.open_n: int | None = None                     # a say the worker hasn't answered with done or error
        self.idle = asyncio.Event()
        self.idle.set()
        self.voices: dict[str, tuple] = {}                 # id -> the file's (size, mtime) the worker loaded
        self.sample_rate = 24000
        self.tail: collections.deque[str] = collections.deque(maxlen=20)
        self.pid = proc.pid
        threading.Thread(target=self._read_frames, daemon=True, name="pocket-out").start()
        threading.Thread(target=self._drain, daemon=True, name="pocket-err").start()

    # ---- threads
    def _post(self, fn, *a) -> None:
        try:
            self.loop.call_soon_threadsafe(fn, *a)
        except RuntimeError:                                # the loop is closed: Connor is ending
            pass

    def _read_frames(self) -> None:
        out = self.proc.stdout
        try:
            while out is not None:
                head = _read_exact(out, 5)
                if head is None:
                    break
                size = struct.unpack("<I", head[1:])[0]
                if size > MAX_FRAME:
                    log.warning("pocket worker sent a frame of %d bytes; ending it", size)
                    break
                payload = _read_exact(out, size) if size else b""
                if payload is None:
                    break
                self._post(self._on_frame, head[:1], payload)
        except (OSError, ValueError):
            pass
        finally:
            self._post(self._on_eof)

    def _drain(self) -> None:
        """An unread pipe would stall the worker once it filled. These lines are the library's and the worker's own
        notes; none holds the text being spoken."""
        try:
            for raw in iter(self.proc.stderr.readline, b""):          # type: ignore[union-attr]
                line = raw.decode("utf-8", "replace").rstrip()[:300]
                if line:
                    self.tail.append(line)
                    log.debug("pocket: %s", line)
        except (OSError, ValueError):
            pass

    # ---- on the loop
    def _on_frame(self, kind: bytes, payload: bytes) -> None:
        if kind == b"A":
            if self.say_q is not None and self.open_n is not None:
                self.say_q.put_nowait(("audio", payload[: len(payload) & ~1]))
            return
        if kind != b"J":
            return
        try:
            msg = json.loads(payload)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        t, n = msg.get("type"), msg.get("n")
        if t in ("done", "error") and isinstance(n, int):
            if n == self.open_n:
                self.open_n = None
                self.idle.set()
                if self.say_q is not None:
                    self.say_q.put_nowait((t, msg))
            return
        self.ctl.put_nowait(msg)

    def _on_eof(self) -> None:
        self.alive = False
        self.idle.set()
        self.ctl.put_nowait({"type": "eof"})
        if self.say_q is not None:
            self.say_q.put_nowait(("eof", {}))

    # ---- commands
    def send(self, obj: dict) -> bool:
        try:
            assert self.proc.stdin is not None
            self.proc.stdin.write(json.dumps(obj, ensure_ascii=True).encode("ascii") + b"\n")
            self.proc.stdin.flush()
            return True
        except (OSError, ValueError):
            return False

    async def expect(self, kind: str, timeout: float) -> dict:
        """The next control message, which must be `kind`. Raises TTSError on an error, a death or a silence."""
        try:
            msg = await _get(self.ctl, timeout)
        except asyncio.TimeoutError:
            raise TTSError("Pocket took too long to answer.", "other") from None
        if msg.get("type") == kind:
            return msg
        if msg.get("type") == "eof":
            raise TTSError("Pocket stopped working.", "other")
        raise TTSError(str(msg.get("message") or "Pocket hit a problem."), "other")

    def kill(self) -> None:
        """At once. Closing the job ends the process even if the kill fails. Never waits."""
        if not self.alive and self.proc.poll() is not None:
            return
        self.alive = False
        try:
            self.proc.kill()
        except OSError:
            pass
        try:
            if self.job is not None:
                self.job.close()
        except Exception:
            pass
        threading.Thread(target=self._reap, daemon=True, name="pocket-reap").start()

    def _reap(self) -> None:
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            log.warning("pocket worker (pid %s) didn't exit in time", self.pid)
        for fp in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if fp is not None:
                    fp.close()
            except OSError:
                pass

    def wait_exit(self, timeout: float = 5.0) -> bool:
        try:
            self.proc.wait(timeout)
            return True
        except subprocess.TimeoutExpired:
            return False


class PocketTTS(TTSProvider):
    name = "pocket"
    sample_rate = 24000

    def __init__(self, models: Path | None = None, tools: Path | None = None, command: list[str] | None = None,
                 lookup: Callable[[str], object | None] | None = None, idle_s: float = IDLE_UNLOAD_S,
                 spawn: Callable[[list[str], dict, Path], tuple] | None = None,
                 on_change: Callable[[], None] | None = None):
        self._on_change = on_change             # it started or finished loading: who speaks (the status bar) follows
        self.models, self.tools = models, tools
        self._command = command
        self._lookup = lookup or self._real_lookup
        self._idle_s = idle_s
        self._spawn = spawn or _spawn_hidden
        self._w: _Worker | None = None
        self._lock: asyncio.Lock | None = None
        self._n = itertools.count(1)
        self._disabled = ""
        self._crashes = 0
        self._last = 0.0
        self._timer: asyncio.TimerHandle | None = None
        self._starting = False
        self._warm: asyncio.Task | None = None

    # ------------------------------------------------------------------ status
    def available(self) -> bool:
        """False while the worker loads (about a minute, maybe more on a slow PC): a reply must not wait that long
        in silence, so the speech engine hands it to the next voice (Kokoro, then Windows) until Pocket is ready."""
        return not self._starting and self._usable()

    def _usable(self) -> bool:
        return not self._disabled and pocket_install.installed(self.models, self.tools)

    @property
    def unavailable_reason(self) -> str:
        if self._disabled:
            return self._disabled
        if self._starting:
            return LOADING
        if not pocket_install.files_installed(self.models):
            return NOT_INSTALLED
        if not pocket_install.package_installed(self.tools):
            return "Pocket's Python folder is missing. Install it again in the Voice tab."
        return ""

    @property
    def loaded(self) -> bool:
        return self._w is not None and self._w.alive

    @property
    def starting(self) -> bool:
        return self._starting

    @property
    def error(self) -> str:
        return self._disabled

    @property
    def pid(self) -> int | None:
        return self._w.pid if self.loaded and self._w is not None else None

    @property
    def busy(self) -> bool:
        """Loading, or speaking a sentence, right now (resources.py refuses to unload it then)."""
        return self._starting or (self._w is not None and self._w.open_n is not None)

    def reset(self) -> None:
        """Start again: after an install or a removal, or a settings change that deserves another try."""
        self._disabled = ""
        self._crashes = 0
        self.unload()

    def unload(self) -> None:
        w, self._w = self._w, None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if w is not None:
            w.kill()

    async def stop_worker(self) -> None:
        """Unload, and return only once the process has really ended (a remove deletes the files it uses)."""
        w = self._w
        self.unload()
        if w is not None:
            await asyncio.get_running_loop().run_in_executor(None, w.wait_exit)

    async def close(self) -> None:
        t, self._warm = self._warm, None
        if t is not None and not t.done():
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
        await self.stop_worker()

    # ------------------------------------------------------------------ the worker
    def _guard(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _argv(self) -> list[str]:
        if self._command is not None:
            return list(self._command)
        return [str(pocket_install.venv_python(self.tools)), "-I", "-X", "utf8", str(pocket_install.WORKER)]

    def _env(self) -> dict:
        root = pocket_install.root_dir(self.tools)
        tmp = root / "tmp"
        try:
            tmp.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        return {"OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1", "HF_HUB_OFFLINE": "1", "HF_HOME": str(root / "hf"),
                "HF_HUB_DISABLE_TELEMETRY": "1", "PYTHONUTF8": "1", "PYTHONNOUSERSITE": "1",
                "TEMP": str(tmp), "TMP": str(tmp)}

    def _disable(self, why: str) -> None:
        self._disabled = why

    async def _worker(self) -> _Worker:
        """A loaded worker, started if there isn't one. Called with the lock held."""
        w = self._w
        if w is not None and w.alive:
            return w
        if w is not None:
            self.unload()
        if not self.available():
            raise TTSError(self.unavailable_reason or NOT_INSTALLED, "config")
        loop = asyncio.get_running_loop()
        self._starting = True
        self._changed()
        t0 = time.monotonic()
        try:
            root = pocket_install.root_dir(self.tools)
            try:
                proc, job = await loop.run_in_executor(None, self._spawn, self._argv(), self._env(), root)
            except (OSError, ValueError) as e:
                log.warning("pocket worker didn't start: %s", e)
                self._disable(BROKEN)
                raise TTSError(BROKEN, "config") from e
            w = _Worker(loop, proc, job)
            self._w = w
            log.info("pocket worker started (pid %s)", w.pid)
            if not w.send({"op": "load", "model_dir": str(pocket_install.model_dir(self.models))}):
                raise TTSError("Pocket stopped working.", "other")
            try:
                ready = await w.expect("ready", LOAD_TIMEOUT_S)
            except TTSError as e:
                log.warning("pocket worker failed to load: %s | %s", e, " | ".join(w.tail))
                self.unload()
                self._disable(BROKEN)
                raise TTSError(BROKEN, "config") from e
            w.sample_rate = int(ready.get("sample_rate") or 24000)
            self.sample_rate = w.sample_rate
            log.info("pocket loaded in %.1f s (worker says %s s)", time.monotonic() - t0, ready.get("load_s"))
            return w
        finally:
            self._starting = False
            self._changed()

    def _changed(self) -> None:
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception:
                log.exception("pocket change callback failed")

    async def warmup(self) -> None:
        """Load the worker if it isn't; returns when it is (or can't be). A load already under way is waited for."""
        if (self.loaded and not self._starting) or not self._usable():   # `loaded` is true from the spawn, not from "ready"
            return
        try:
            async with self._guard():               # the load in progress holds it
                if (not self._starting and self.loaded) or not self.available():
                    return
                await self._worker()
            self._touch()
        except Exception as e:
            log.info("pocket warmup failed: %s", e)

    def _warm_in_background(self) -> None:
        """Load the worker without making anyone wait for it (one load at a time)."""
        if self._warm is None or self._warm.done():
            self._warm = asyncio.get_running_loop().create_task(self.warmup())

    def _touch(self) -> None:
        """Remember the use, and look again for idleness later (event loop thread)."""
        self._last = time.monotonic()
        if self._timer is None and self._idle_s > 0:
            self._timer = asyncio.get_running_loop().call_later(self._idle_s, self._idle_check)

    def _idle_check(self) -> None:
        self._timer = None
        w = self._w
        if w is None:
            return
        left = self._idle_s - (time.monotonic() - self._last)
        if left > 0 or w.open_n is not None or self._starting:
            self._timer = asyncio.get_running_loop().call_later(max(left, 1.0), self._idle_check)
        else:
            log.info("pocket unloaded after %.0f s without speech", self._idle_s)
            self.unload()

    # ------------------------------------------------------------------ voices
    @staticmethod
    def _real_lookup(vid: str):
        from . import voicepack
        return voicepack.get(vid)

    @staticmethod
    def _state_of(pack: Any) -> Path | None:
        fn: Any = getattr(pack, "pocket_state", None)
        if callable(fn):
            got = fn()
            return Path(got) if got else None
        blk = (getattr(pack, "manifest", None) or {}).get("pocket")
        if isinstance(blk, dict) and isinstance(blk.get("state"), str):
            return Path(pack.path) / blk["state"]
        return None

    def voice_file(self, voice: str) -> tuple[str, Path]:
        """(the id the worker keeps it under, the state file) for a voice id from the settings."""
        vid = (voice or "").strip() or DEFAULT_VOICE
        if vid.startswith("builtin:"):
            if vid not in BUILTIN:
                raise TTSError("That built-in voice doesn't exist.", "other")
            return vid, pocket_install.model_dir(self.models) / BUILTIN[vid][1]
        pack = self._lookup(vid)
        if pack is None:
            raise TTSError("That voice isn't imported on this PC.", "other")
        if getattr(pack, "engine", "pocket") != "pocket":
            raise TTSError("That voice isn't a Pocket voice.", "other")
        problem = str(getattr(pack, "problem", "") or "")
        if problem:
            raise TTSError(problem, "other")
        state = self._state_of(pack)
        if state is None:
            raise TTSError("That voice's file is missing.", "other")
        return vid, state

    async def _ensure_voice(self, w: _Worker, vid: str, path: Path) -> None:
        try:
            st = path.stat()
        except OSError:
            raise TTSError("That voice's file is missing.", "other") from None
        sig = (st.st_size, st.st_mtime_ns)
        if w.voices.get(vid) == sig:
            return
        if not w.send({"op": "voice", "id": vid, "path": str(path)}):
            raise TTSError("Pocket stopped working.", "other")
        await w.expect("voice_ok", VOICE_TIMEOUT_S)
        w.voices[vid] = sig

    # ------------------------------------------------------------------ speaking
    async def synthesize_stream(self, text: str, voice: str, opts: TTSOptions) -> AsyncIterator[bytes]:
        if not self.available():
            raise TTSError(self.unavailable_reason or NOT_INSTALLED, "config")
        text = (text or "").strip()
        if not text:
            return
        vid, path = self.voice_file(voice)
        if not self.loaded:                         # no worker yet (first reply, or after the idle unload):
            self._warm_in_background()              # load it now, and let the fallback voice speak this reply
            raise TTSError(LOADING, "config")
        async with self._guard():
            w = await self._worker()
            if not await _wait_set(w.idle, STOP_WAIT_S):     # the sentence before it was stopped: it must have ended
                log.warning("pocket worker didn't stop in %.0f s; starting it again", STOP_WAIT_S)
                self.unload()
                w = await self._worker()
            try:
                await self._ensure_voice(w, vid, path)
            except TTSError:
                if not w.alive:
                    self._crashed()
                raise
            n = next(self._n)
            q: asyncio.Queue = asyncio.Queue()
            w.say_q, w.open_n = q, n
            w.idle.clear()
            if not w.send({"op": "say", "n": n, "voice": vid, "text": text}):
                w.say_q = None
                self._crashed()
                raise TTSError("Pocket stopped working.", "other")
            finished = False
            try:
                while True:
                    try:
                        kind, payload = await _get(q, CHUNK_TIMEOUT_S)
                    except asyncio.TimeoutError:
                        log.warning("pocket worker went quiet for %.0f s; ending it", CHUNK_TIMEOUT_S)
                        self.unload()
                        raise TTSError("Pocket stopped responding.", "other") from None
                    if kind == "audio":
                        if payload:
                            yield payload
                    elif kind == "done":
                        finished = True
                        self._crashes = 0
                        break
                    elif kind == "error":
                        finished = True
                        raise TTSError(str(payload.get("message") or "Pocket stopped working on a sentence."), "other")
                    else:                           # eof: the process ended under us
                        finished = True
                        self._crashed()
                        raise TTSError("Pocket stopped working.", "other")
            finally:
                w.say_q = None                      # nobody is listening any more
                if not finished and w.open_n == n:
                    w.send({"op": "stop", "n": n})  # barge-in: the worker ends the sentence and says done
            self._touch()

    def _crashed(self) -> None:
        self._crashes += 1
        log.warning("pocket worker ended unexpectedly (%d in a row): %s", self._crashes,
                    " | ".join(self._w.tail) if self._w is not None else "")
        self.unload()
        if self._crashes >= CRASHES_BEFORE_OFF:
            self._disable("Pocket keeps stopping. Remove it and install it again in the Voice tab.")

    # ------------------------------------------------------------------ voices list
    @staticmethod
    def voice_info(vid: str, name: str) -> dict:
        return {"id": vid, "name": name, "locale": LOCALE, "language": "English", "gender": "", "styles": [],
                "provider": "pocket"}

    async def list_voices(self, refresh: bool = False) -> list[dict]:
        """The built-in voice, then the imported Pocket voices that pass their checks."""
        if not pocket_install.files_installed(self.models):
            raise TTSError(NOT_INSTALLED, "config")
        out = [self.voice_info(k, v[0]) for k, v in BUILTIN.items()]
        try:
            from . import voicepack
            packs = await asyncio.get_running_loop().run_in_executor(None, voicepack.scan)
        except Exception as e:                      # the voice packages are someone else's: never fail the list
            log.info("pocket voices: voicepack.scan failed: %s", type(e).__name__)
            packs = []
        out += [self.voice_info(p.id, p.name) for p in packs if p.engine == "pocket" and not p.problem]
        return out
