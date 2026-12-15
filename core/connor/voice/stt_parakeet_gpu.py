"""Local speech-to-text on the GPU: NVIDIA Parakeet (parakeet-unified-en-0.6b, q8) through NeMo-Speech.cpp.

For when the CPU is the scarce thing, as in VRChat: about 10 ms and 8 ms of CPU for a short request, against
220 ms on five cores for the CPU engine (stt_parakeet.py), which uses the same model. English only. It costs
0.9 GB of GPU memory, 1.7 GB once it has heard a few hundred lines, and the server reserves 7 to 9 GB of system
memory. Measurements and the reasons for these choices: data/research/parakeet-gpu.md.

nemo-speech runs as a child process, as llama-server does (translate/llama.py): hidden, in a kill-on-close
job object so it ends with Connor even after a crash, on 127.0.0.1 on a free port, with a key only this process
knows. The audio goes to it over that loopback connection, in memory. Without a usable GPU the server exits
with an error rather than running on the CPU, which is what lets the fallback in parakeet_gpu.py take over.

Windows pages GPU memory, so a full card doesn't fail at once: with 300 MB free the server still started and a
120 s clip took 3.8 s instead of 1.4 s. REQUEST_TIMEOUT_S is what catches it if that ever gets out of hand.

No hotwords: greedy decoding here takes none, so custom words reach it only through PostCorrector. No padding
either: the empty results Parakeet v3 gives on clean clips through onnx-asr don't happen here, on any set but
speech babble at 0 dB, and padding doesn't help there.

VoiceService keeps it through parakeet_gpu.py, which also handles failure and going idle.
"""
from __future__ import annotations

import collections
import json
import logging
import secrets as pysecrets
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import numpy as np

from .. import winproc
from . import parakeet_gpu_install as install
from .stt_whisper import MIN_SPEECH_S, SAMPLE_RATE, Transcript

log = logging.getLogger(__name__)

HEALTH_EVERY_S = 0.05
LOAD_TIMEOUT_S = 60.0
REQUEST_TIMEOUT_S = 15.0      # 120 s of speech takes 1.4 s, so this much means it's hung
PREVIEW_TIMEOUT_S = 2.0       # a look at 12 s of speech, see preview(): a final never waits longer than this for one
QUICK_FAIL_S = 1.0
STOP_WAIT_S = 3.0
WORD_END_PAD_S = 0.08         # a word's end is when its last token came out, as on the CPU engine. See words_from_reply


class Unavailable(Exception):
    """The server didn't answer this request."""


def wav_bytes(audio: np.ndarray) -> bytes:
    """float32 mono 16 kHz as a WAV file in memory: as it is, so very quiet speech survives."""
    data = np.asarray(audio, dtype="<f4").tobytes()
    fmt = struct.pack("<HHIIHH", 3, 1, SAMPLE_RATE, SAMPLE_RATE * 4, 4, 32)
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt " + struct.pack("<I", 16) + fmt
            + b"data" + struct.pack("<I", len(data)) + data)


def multipart(audio: bytes, verbose: bool) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    body = bytearray(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="speech.wav"\r\n'
                     "Content-Type: audio/wav\r\n\r\n".encode())
    body += audio
    body += b"\r\n"
    if verbose:
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="response_format"\r\n\r\nverbose_json\r\n'.encode()
    body += f"--{boundary}--\r\n".encode()
    return bytes(body), f"multipart/form-data; boundary={boundary}"


def words_from_reply(items: list | None) -> list[tuple[str, float, float]] | None:
    """The server's words -> [(word, start_s, end_s)] as Whisper's words=True gives them, so that audio_cut_after
    works: "".join(words) is the text. Times are when tokens came out, on an 80 ms grid, a little after they were
    said. None without usable words: the caller then has no way to cut."""
    out: list[tuple[str, float, float]] = []
    try:
        for i, w in enumerate(items or ()):
            text = str(w["word"])
            out.append((text if i == 0 else " " + text, float(w["start"]), float(w["end"]) + WORD_END_PAD_S))
    except (KeyError, TypeError, ValueError):
        return None
    return out or None


class NemoServer:
    """One nemo-speech process in its own job object. Blocking calls; any thread."""

    def __init__(self, exe: Path, model: Path) -> None:
        self.exe, self.model = Path(exe), Path(model)
        self.proc: subprocess.Popen | None = None
        self.job: winproc.Job | None = None
        self.port = 0
        self.key = ""
        self.tail: collections.deque[str] = collections.deque(maxlen=20)
        # no proxy: the system's proxy settings must not see, or break, a call to 127.0.0.1
        self._http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def argv(self) -> list[str]:
        return [str(self.exe), "serve", "--asr-model", str(self.model), "--host", "127.0.0.1", "--port", str(self.port),
                "--no-ui", "--threads", "2", "--device", "cuda:0", "--asr.batching.enabled=false"]

    def start(self, cancelled: threading.Event, timeout: float = LOAD_TIMEOUT_S) -> None:
        """Launch and wait until the model is loaded. Raises RuntimeError with a sentence for the user."""
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.key = pysecrets.token_urlsafe(24)
        job = winproc.Job()
        try:
            proc = winproc.spawn(self.argv(), env=winproc.child_env({"NEMO_SPEECH_HTTP_API_KEY": self.key}),
                                 cwd=self.exe.parent, job=job, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.PIPE)
        except (OSError, ValueError) as e:
            job.close()
            log.warning("nemo-speech didn't start: %s", e)
            raise RuntimeError("The GPU speech server couldn't start.") from None
        self.proc, self.job = proc, job
        threading.Thread(target=self._drain, args=(proc,), daemon=True, name="nemo-speech-err").start()
        log.info("nemo-speech started (pid %s)", proc.pid)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancelled.is_set():
                self.stop()
                raise RuntimeError("Starting the GPU speech server was cancelled.")
            if proc.poll() is not None:
                log.warning("nemo-speech exited with code %s: %s", proc.returncode, " | ".join(self.tail))
                self.stop()
                raise RuntimeError("The GPU speech server stopped while it was loading. The GPU may be out of memory.")
            if self._ready():
                return
            cancelled.wait(HEALTH_EVERY_S)
        self.stop()
        raise RuntimeError("The GPU speech server took too long to load.")

    def stop(self) -> None:
        """Kill it now, which gives the GPU memory back. Closing the job ends it even if the kill fails."""
        proc, self.proc = self.proc, None
        job, self.job = self.job, None
        try:
            if proc is not None and proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(STOP_WAIT_S)
                except subprocess.TimeoutExpired:
                    log.warning("nemo-speech (pid %s) didn't exit in time", proc.pid)
        except OSError as e:
            log.warning("stopping nemo-speech: %s", e)
        finally:
            if job is not None:
                job.close()
            if proc is not None:
                log.info("nemo-speech stopped (pid %s)", proc.pid)

    def _drain(self, proc: subprocess.Popen) -> None:
        """An unread pipe would stall the server once it fills. The server prints no transcripts, and the
        tail only reaches the log when loading fails."""
        try:
            for raw in iter(proc.stderr.readline, b""):
                self.tail.append(raw.decode("utf-8", "replace").rstrip()[:300])
        except (OSError, ValueError):
            pass

    def _ready(self) -> bool:
        try:
            with self._http.open(f"http://127.0.0.1:{self.port}/ready", timeout=2) as r:
                return bool(json.loads(r.read()).get("ready"))
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def transcribe(self, audio: bytes, words: bool, timeout: float = REQUEST_TIMEOUT_S) -> dict:
        """Raises Unavailable if the server can't be reached or answers with an error."""
        body, kind = multipart(audio, words)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/v1/audio/transcriptions", data=body,
                                     headers={"Content-Type": kind, "Authorization": f"Bearer {self.key}"})
        try:
            with self._http.open(req, timeout=timeout) as r:
                reply = json.loads(r.read())
        except (urllib.error.URLError, OSError, ValueError) as e:
            why = getattr(e, "reason", e)                      # never the reply: it could hold the transcript
            raise Unavailable(f"{type(e).__name__}: {type(why).__name__} {getattr(why, 'winerror', '')}") from None
        if not isinstance(reply, dict):
            raise Unavailable("reply")
        return reply


class ParakeetGpuEngine:
    """Thread-safe wrapper, the same surface as ParakeetEngine. `load()` blocks; call it from a worker thread.
    Takes `make_server` so tests never start a model."""

    id = "parakeet_gpu"
    threads = 0

    def __init__(self, exe: Path | None = None, model: Path | None = None, make_server=NemoServer) -> None:
        self.exe = Path(exe or install.exe_path())
        self.model = Path(model or install.model_path())
        self._make = make_server
        self._srv = None
        self._lock = threading.Lock()         # one decode at a time, and starting and stopping
        self._cancel = threading.Event()      # an unload is waiting on a load
        self._last_used = 0.0

    @property
    def ready(self) -> bool:
        s = self._srv
        return s is not None and s.alive

    @property
    def busy(self) -> bool:
        """Decoding, starting or stopping right now (resources.py refuses to unload it then)."""
        return self._lock.locked()

    @property
    def pid(self) -> int | None:
        """The server's process, for resources.py (its own video memory)."""
        s = self._srv
        proc = getattr(s, "proc", None) if s is not None and s.alive else None
        return getattr(proc, "pid", None)

    def idle_s(self) -> float:
        """Seconds since the last decode, 0 while it isn't loaded."""
        return time.monotonic() - self._last_used if self.ready and self._last_used else 0.0

    def _start(self) -> None:
        srv = self._make(self.exe, self.model)
        srv.start(self._cancel)
        self._srv = srv
        self._last_used = time.monotonic()

    def _stop(self) -> None:
        srv, self._srv = self._srv, None
        if srv is not None:
            srv.stop()

    def load(self) -> None:
        with self._lock:
            if self.ready:
                return
            self._stop()                      # a process that died
            t0 = time.perf_counter()
            self._start()
            log.info("parakeet ready on the GPU in %.1fs", time.perf_counter() - t0)

    def unload(self) -> None:
        """Back to holding no GPU memory. A load in progress gives up first."""
        self._cancel.set()
        try:
            with self._lock:
                self._stop()
        finally:
            self._cancel.clear()

    def _ask(self, wav: bytes, words: bool) -> dict:
        """Lock held. A request can fail with the server unhurt, once in about 20,000 in a soak test, so a quick
        failure is simply tried again. A server that's gone or hung is replaced first. Two failures raise."""
        t0 = time.monotonic()
        try:
            return self._srv.transcribe(wav, words)
        except Unavailable as e:
            log.warning("nemo-speech didn't answer (%s)", e)
            if not (self._srv.alive and time.monotonic() - t0 < QUICK_FAIL_S):
                self._stop()
                self._start()
        try:
            return self._srv.transcribe(wav, words)
        except Unavailable as e:
            self._stop()
            raise RuntimeError(f"nemo-speech didn't answer ({e})") from None

    def transcribe(self, audio: np.ndarray, *, private: bool = False, words: bool = False,
                   speech_s: float | None = None) -> Transcript:
        """audio: float32 mono 16 kHz. Blocking. Raises RuntimeError when the server can't do it, even
        on a second try: the caller then goes on with another engine.
        private: as on WhisperEngine. This engine never logs text, so there's nothing to turn off.
        words: also return word timestamps (then `text` == "".join(w[0] for w in words)).
        speech_s: the speech length the caller measured, for audio Silero already cut."""
        audio = np.asarray(audio, dtype=np.float32).reshape(-1)
        audio_s = len(audio) / SAMPLE_RATE
        heard_s = float(audio_s if speech_s is None else speech_s)
        if audio_s < MIN_SPEECH_S or heard_s < MIN_SPEECH_S:
            return Transcript("", 0, audio_s, heard_s, "en", "cuda", "short")
        t0 = time.perf_counter()
        wav = wav_bytes(audio)
        with self._lock:
            if self._srv is None:             # unloaded while this call waited for the lock
                raise RuntimeError("parakeet model not loaded")
            reply = self._ask(wav, words)
            self._last_used = time.monotonic()
        ms = int((time.perf_counter() - t0) * 1000)
        text = str(reply.get("text") or "").strip()
        wlist = words_from_reply(reply.get("words")) if words and text else None
        if wlist is not None:
            text = "".join(w[0] for w in wlist)
        return Transcript(text, ms, audio_s, heard_s, "en", "cuda", "" if text else "empty", words=wlist)

    def preview(self, audio: np.ndarray, *, private: bool = True, speech_s: float | None = None) -> str | None:
        """A look at speech still going on (live_preview.py). Blocking. The text, or None when it can't be had now.
        Unlike transcribe it gives way: it runs only if the engine is free, on a server that's already up, once,
        for at most PREVIEW_TIMEOUT_S. It never starts or replaces a server, and it doesn't count as use, so the
        idle unload comes as if it hadn't run. Raises Unavailable if the server doesn't answer.
        private: as on transcribe. This engine never logs text."""
        audio = np.asarray(audio, dtype=np.float32).reshape(-1)
        audio_s = len(audio) / SAMPLE_RATE
        if audio_s < MIN_SPEECH_S or (speech_s is not None and speech_s < MIN_SPEECH_S):
            return None
        wav = wav_bytes(audio)
        if not self._lock.acquire(blocking=False):
            return None                       # a final, or the server starting or stopping
        try:
            srv = self._srv
            if srv is None or not srv.alive:
                return None
            reply = srv.transcribe(wav, False, PREVIEW_TIMEOUT_S)
        finally:
            self._lock.release()
        return str(reply.get("text") or "").strip()
