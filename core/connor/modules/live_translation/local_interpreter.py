"""Local interpreter: the same contract as interpreter.Interpreter, built from Connor's own pieces.

    DeviceStream -> Silero + Segmenter (400 ms endpoint) -> SpeechToText -> Translator -> on_subtitle

Three threads: the capture calls _on_audio, the VAD thread cuts lines, and one worker recognizes and
translates them in order. Interims carry the source text only (translated=""); finals are translated.
When the worker falls behind, interims are dropped, never finals.

stop() is the one way everything gets released: capture, threads, the translator and Whisper. The
interpreter is used once. A stop during start() cancels it, which is also what cancel() is for.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Sequence

import numpy as np

from ...translate import TranslatorError
from ...voice.listen import DeviceStream
from ...voice.local_stt import whisper_code
from ...voice.vad import WINDOW, SegmenterConfig, Segmenter, SileroStream

log = logging.getLogger(__name__)

ENDPOINT_MS = 400.0           # 300 ms sooner than talking to Connor, at a small cost in accuracy
MAX_LINE_S = 12.0
MIN_SPEECH_MS = 250.0
INTERIM_S = 1.0               # more often only spends GPU time: finals don't change
MAX_FAILS = 3                 # lines in a row before the session ends with an error
GAP_S = 0.2                   # a loopback delivers nothing during silence: count that as silence
POLL_S = 0.1
JOIN_S = 2.0


@dataclass
class _Job:
    line: int
    audio: np.ndarray
    speech_s: float
    final: bool


class WorkQueue:
    """FIFO for one worker. At most one interim waits; a final pushes out any interim that waits."""

    def __init__(self) -> None:
        self._jobs: deque[_Job] = deque()
        self._cv = threading.Condition()
        self.dropped = 0

    def _drop_interims(self) -> None:
        kept = [j for j in self._jobs if j.final]
        self.dropped += len(self._jobs) - len(kept)
        self._jobs = deque(kept)

    def put(self, job: _Job) -> None:
        with self._cv:
            if not job.final and any(j.final for j in self._jobs):
                self.dropped += 1             # behind: a finished line is already waiting
                return
            self._drop_interims()
            self._jobs.append(job)
            self._cv.notify()

    def get(self, timeout: float) -> _Job | None:
        with self._cv:
            if not self._jobs:
                self._cv.wait(timeout)
            return self._jobs.popleft() if self._jobs else None

    def clear(self) -> None:
        with self._cv:
            self._jobs.clear()


class LocalInterpreter:
    start_timeout_s = 90.0        # Whisper and the translator may both have to load, on a busy GPU

    def __init__(self, on_subtitle: Callable[[dict], None], on_error: Callable[[str], None], *,
                 stt=None, make_stt: Callable[[str], object] | None = None, translator,
                 phrases: list[str] | None = None,
                 auto_languages: Sequence[str] = (), make_capture=DeviceStream, make_vad=SileroStream) -> None:
        self.on_subtitle = on_subtitle
        self.on_error = on_error
        self.stt = stt
        self._make_stt = make_stt             # source code ("" = unknown) -> SpeechToText, read at start()
        self.translator = translator
        self.phrases = list(phrases or [])    # kept for the contract: hotwords hurt short speech
        self.auto_languages = tuple(auto_languages)
        self._make_capture = make_capture
        self._make_vad = make_vad
        self.source = ""
        self.running = False
        self._from = ""                       # Whisper code, "" = choose among _allowed
        self._allowed: tuple[str, ...] = ()
        self._to = ""
        self._cap = None
        self._audio: queue.SimpleQueue = queue.SimpleQueue()
        self.jobs = WorkQueue()
        self._threads: list[threading.Thread] = []
        self._cancel = threading.Event()
        self._state = threading.Lock()
        self._fails = 0
        self._line_lang = (-1, "")            # (line, language found for it)
        self._interim = (-1, "")              # (line, text on screen)
        self._next_line = 0
        self._next_interim = 0.0

    # ------------------------------------------------------------------ contract
    def update_phrases(self, phrases: list[str]) -> None:
        self.phrases = list(phrases or [])

    def _check_cancel(self) -> None:
        if self._cancel.is_set():
            raise RuntimeError("Starting translation was cancelled.")

    def start(self, target: tuple[str, str | None], from_lang: str, to_lang: str) -> dict:
        """Blocking; call from a worker thread. Like Interpreter.start: the device opens first, so
        a dead device costs nothing. Audio is ignored until both models are ready."""
        self._check_cancel()
        self._from = whisper_code(from_lang)
        if self.stt is None:
            self.stt = self._make_stt(self._from)
        for part in (self.stt, self.translator):
            ok, why = part.ready()
            if not ok:
                raise RuntimeError(why)
        self._to = to_lang
        self._allowed = tuple(dict.fromkeys(c for c in (*map(whisper_code, self.auto_languages), whisper_code(to_lang)) if c))
        if len(self._allowed) < 2:            # nothing to go on: Whisper has to guess
            self._allowed = ()
        for src in (self._from,) if self._from else self._allowed:
            can = self.translator.supports(src, to_lang)
            if not can:
                raise RuntimeError(can.reason)
        try:
            cap = self._make_capture(tuple(target), self._on_audio, rate=16000)
            cap.start()
            self._cap = cap
            self.source = cap.kind or target[0]
            self._check_cancel()
            self.stt.load()
            self._check_cancel()
            self.translator.load()
            self._check_cancel()
            vad = self._make_vad()
            with self._state:
                self._check_cancel()
                self._threads = [threading.Thread(target=self._vad_loop, args=(vad,), name="connor-lt-vad", daemon=True),
                                 threading.Thread(target=self._work_loop, name="connor-lt-work", daemon=True)]
                for t in self._threads:
                    t.start()
                self.running = True
        except BaseException:
            self.stop()
            raise
        return {"source": self.source, "from_lang": from_lang or "auto", "to_lang": to_lang, "device": cap.device_label}

    def cancel(self) -> None:
        self.stop()

    def stop(self) -> None:
        self._cancel.set()
        with self._state:
            threads, self._threads = self._threads, []
            self.running = False
        cap, self._cap = self._cap, None
        if cap is not None:
            try:
                cap.stop()
            except Exception:
                log.exception("stopping interpreter capture")
        self.jobs.clear()
        for t in threads:
            if t is not threading.current_thread():
                t.join(JOIN_S)
        for part in (self.translator, self.stt):
            try:
                if part is not None:
                    part.close()
            except Exception:
                log.exception("releasing %s", getattr(part, "id", "a model"))

    # ------------------------------------------------------------------ audio -> lines
    def _on_audio(self, chunk: np.ndarray) -> None:        # capture thread
        if self.running:
            self._audio.put(chunk)

    def _vad_loop(self, vad) -> None:
        seg = Segmenter(SegmenterConfig(endpoint_silence_ms=ENDPOINT_MS, max_utterance_s=MAX_LINE_S))
        buf = np.zeros(0, np.float32)
        last = time.monotonic()
        silent = np.zeros(WINDOW, np.float32)
        while not self._cancel.is_set():
            try:
                chunk = self._audio.get(timeout=POLL_S)
            except queue.Empty:
                cap = self._cap
                if cap is not None and getattr(cap, "error", None):
                    self.on_error("Audio capture stopped.")
                    return
                if seg.active and time.monotonic() - last > GAP_S:
                    for _ in range(int(POLL_S * 16000 / WINDOW) + 1):
                        self._feed(seg, silent, 0.0)
                continue
            last = time.monotonic()
            buf = np.concatenate([buf, np.asarray(chunk, np.float32).reshape(-1)])
            n = 0
            while len(buf) - n >= WINDOW:
                w = buf[n:n + WINDOW]
                n += WINDOW
                self._feed(seg, w, vad.prob(w))
            buf = buf[n:]

    def _feed(self, seg: Segmenter, window: np.ndarray, prob: float) -> None:
        for ev in seg.feed(window, prob):
            if ev.kind == "start":
                self._next_line += 1
                self._next_interim = seg.t + INTERIM_S
            elif ev.segment.speech_ms >= MIN_SPEECH_MS:
                self.jobs.put(_Job(self._next_line, ev.segment.audio, ev.segment.speech_ms / 1000, True))
        if seg.active and seg.t >= self._next_interim:
            self._next_interim = seg.t + INTERIM_S
            audio = seg.current_audio()
            if audio is not None:
                self.jobs.put(_Job(self._next_line, audio, seg.speech_ms / 1000, False))

    # ------------------------------------------------------------------ lines -> subtitles
    def _work_loop(self) -> None:
        while not self._cancel.is_set():
            job = self.jobs.get(POLL_S)
            if job is None:
                continue
            try:
                (self._final if job.final else self._partial)(job)
                self._fails = 0
            except Exception as e:  # noqa: BLE001 - one bad line must not end the worker
                if self._cancel.is_set():
                    return
                self._fails += 1
                log.warning("live translation line failed (%d in a row): %s", self._fails, type(e).__name__)
                if self._fails >= MAX_FAILS:
                    self.on_error(str(e) if isinstance(e, TranslatorError) else "Speech recognition stopped working.")
                    return

    def _hear(self, job: _Job):
        """The transcript. An interim reuses the language its line already has."""
        known = self._line_lang[1] if self._line_lang[0] == job.line and not job.final else ""
        r = self.stt.transcribe(job.audio, language=self._from or known or None,
                                languages=None if self._from else self._allowed, speech_s=job.speech_s)
        self._line_lang = (job.line, r.language or self._from)
        return r

    def _emit(self, original: str, translated: str, final: bool) -> None:
        self.on_subtitle({"original": original, "translated": translated, "final": final, "source": self.source})

    def _partial(self, job: _Job) -> None:
        text = self._hear(job).text
        if text and not self._cancel.is_set():
            self._interim = (job.line, text)
            self._emit(text, "", False)

    def _final(self, job: _Job) -> None:
        r = self._hear(job)
        on_screen = self._interim[1] if self._interim[0] == job.line else ""
        if not r.text:
            if on_screen:
                self._emit(on_screen, "", True)   # closes the interim the viewers can see
            return
        try:
            t = self.translator.translate(r.text, r.language or self._from, self._to)
        except TranslatorError:
            self._emit(r.text, "", True)
            raise
        if t.dropped == "filler" and not on_screen:
            return
        self._emit(r.text, t.text, True)
