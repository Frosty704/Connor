"""Hands-free ("continuous") listening: open mic → streaming VAD → utterances.

Runs a worker thread that consumes 16 kHz mic chunks (from MicCapture's audio
callback, or `feed()` for offline simulation), computes the Silero probability per
32 ms window, segments utterances, and detects barge-in while Connor speaks.
All callbacks are invoked from the worker thread.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

import numpy as np

from . import tuning
from .vad import WINDOW, WINDOW_MS, BargeInDetector, Segment, Segmenter, SegmenterConfig, SileroStream, rms

log = logging.getLogger(__name__)

AUDIBLE_RMS = 0.003      # output louder than this counts as "Connor/earcon audible" (echo possible)
ECHO_LOOKBACK_S = 0.35   # device + acoustic latency window for the echo reference
FLUSH_JOIN_S = 5.0
# what stays before a request the wake detector opened, back from the moment it fires. At cutoff 0.9 on 164
# one-breath requests (tests/voice/wake_detector_check.py): 128 ms keeps the first word of 146 on Parakeet,
# 224 ms keeps 154 on Parakeet and on Whisper with no trace of the name, and at 320 ms the end of the name
# starts to come through as "honor", which authorized() can't strip.
REQUEST_KEEP_MS = 224.0
_FLUSH = object()


@dataclass
class UtteranceInfo:
    segment: Segment
    overlapped: bool         # began while TTS/earcons were audible
    barged: bool             # triggered a barge-in
    speech_after_ms: float   # speech detected after playback had stopped
    check_echo: bool         # run the transcript echo filter


@dataclass
class ListenerCallbacks:
    on_segment_start: Callable[[np.ndarray, bool], None] = lambda preroll, overlapped: None
    on_segment_audio: Callable[[np.ndarray], None] = lambda w: None
    on_utterance: Callable[[UtteranceInfo], None] = lambda info: None
    on_discard: Callable[[str], None] = lambda reason: None
    on_hearing: Callable[[bool], None] = lambda hearing: None
    on_barge_in: Callable[[], None] = lambda: None
    on_idle: Callable[[], None] = lambda: None
    on_error: Callable[[str], None] = lambda msg: None
    on_detected: Callable[[], bool] = lambda: False                  # the detector fired: take it?
    on_request_open: Callable[[bool], None] = lambda in_segment: None   # True: the open segment is the request now
    on_detector_failed: Callable[[], None] = lambda: None


class ContinuousListener:
    def __init__(self, stt_settings: Any, callbacks: ListenerCallbacks,
                 tts_speaking: Callable[[], bool] = lambda: False,
                 output_level: Callable[[float], float] = lambda lookback: 0.0,
                 vad_factory: Callable[[], Any] = SileroStream,
                 mic_factory: Callable[[Callable[[np.ndarray], None]], Any] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 one_shot: bool = False, idle_off_s: float | None = None,
                 deaf: Callable[[], bool] = lambda: False, detector: Any = None):
        st = stt_settings
        self.cb = callbacks
        self.detector = detector          # .feed(window) -> bool, a wake detector (wake_detector.py)
        self._open_wanted = False         # open_request()
        self._spoke_at = float("-inf")
        self.tts_speaking = tts_speaking
        self.output_level = output_level
        self.deaf = deaf                  # True: the mic counts as silent (it's reserved for something else)
        self.barge_enabled = bool(st.barge_in)
        self.min_speech_ms = tuning.MIN_SPEECH_MS
        self.idle_off_s = 0.0 if idle_off_s is None else float(idle_off_s)    # None: never closes by itself
        self.one_shot = one_shot          # stop processing after the first accepted utterance
        self.finished = False
        self.seg = Segmenter(SegmenterConfig(endpoint_silence_ms=float(st.endpoint_silence_ms),
                                             min_speech_ms=tuning.MIN_SPEECH_MS,
                                             max_utterance_s=tuning.MAX_UTTERANCE_S))
        self.barge = BargeInDetector(sensitivity=float(st.barge_in_sensitivity))
        self.vad = vad_factory()
        self._mic_factory = mic_factory
        self.clock = clock
        self.mic = None
        self._q: queue.Queue = queue.Queue()
        self._pending = np.zeros(0, np.float32)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ctx: dict | None = None        # current segment bookkeeping
        self._barge_armed_segment = False    # barge-in fired before the segment opened
        self._last_speech = clock()
        self._idle_fired = False
        self.hearing = False
        self.windows = 0

    # ------------------------------------------------------------------ lifecycle
    def start(self, open_mic: bool = True) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="connor-vad", daemon=True)
        self._thread.start()
        if open_mic and self._mic_factory is not None:
            self.mic = self._mic_factory(self.feed)
            self.mic.start()

    def stop(self, flush: bool = False) -> None:
        """flush: the speech is over, not abandoned. Audio still queued is processed and an open
        segment ends as an utterance, on the worker thread, before this returns."""
        mic, self.mic = self.mic, None
        if mic is not None:
            try:
                mic.stop()
            except Exception:
                log.exception("closing continuous mic")
        if flush:
            self._q.put(_FLUSH)
        else:
            self._stop.set()
        self._q.put(None)
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=FLUSH_JOIN_S if flush else 2)
        self._stop.set()
        if self.hearing:
            self.hearing = False
            self.cb.on_hearing(False)

    def feed(self, chunk: np.ndarray) -> None:
        """16 kHz float32 mono audio (any length). Thread-safe."""
        self._q.put(np.asarray(chunk, np.float32).reshape(-1))

    def open_request(self) -> None:
        """Thread-safe. What is said from now on is the request, even in a segment already open (the
        talk key, with a detector: nothing else tells that segment from speech before the wake)."""
        self._open_wanted = True

    def preview_audio(self, seconds: float) -> tuple[np.ndarray, float] | None:
        """For on_segment_audio, on the worker thread: the newest `seconds` of the open segment and the speech in it
        so far (s). None while it would be dropped as it stands, too short or Connor's own voice."""
        ctx, speech_ms = self._ctx, self.seg.speech_ms
        if ctx is None or speech_ms < self.min_speech_ms or self._only_overlap(ctx):
            return None
        return self.seg.recent_audio(seconds), speech_ms / 1000

    def _only_overlap(self, ctx: dict) -> bool:
        """It began during Connor's speech and never qualified as a barge-in: echo or crosstalk."""
        return ctx["overlapped"] and not ctx["barged"] and ctx["after_ms"] < self.min_speech_ms

    def drain(self, timeout: float = 5.0) -> None:
        """Wait until everything fed so far was processed (tests / offline runs)."""
        ev = threading.Event()
        self._q.put(ev)
        ev.wait(timeout)

    # ------------------------------------------------------------------ worker
    def _run(self) -> None:
        while not self._stop.is_set():
            item = self._q.get()
            if item is None:
                break
            if isinstance(item, threading.Event):
                item.set()
                continue
            try:
                if item is _FLUSH:
                    self._flush()
                else:
                    self._process(item)
            except Exception as e:
                log.exception("continuous listener failed")
                self.cb.on_error(str(e))

    def _flush(self) -> None:
        seg = self.seg.flush()
        if seg is not None:
            self._finish(seg)

    def _process(self, chunk: np.ndarray) -> None:
        buf = np.concatenate([self._pending, chunk]) if len(self._pending) else chunk
        n = len(buf) // WINDOW
        for i in range(n):
            self.process_window(buf[i * WINDOW:(i + 1) * WINDOW])
        self._pending = buf[n * WINDOW:].copy()

    def process_window(self, w: np.ndarray) -> None:
        if self.finished:
            return
        self.windows += 1
        if self.deaf():
            w = np.zeros_like(w)
        prob = self.vad.prob(w)
        mic_r = rms(w)
        speaking = bool(self.tts_speaking())
        out_r = float(self.output_level(ECHO_LOOKBACK_S))
        audible = speaking or out_r > AUDIBLE_RMS

        # --- barge-in (only while TTS is playing)
        barged_now = False
        if speaking and self.barge_enabled:
            if self.barge.update(prob, mic_r, out_r):
                barged_now = True
                log.info("barge-in: mic %.4f vs out %.4f (coupling %.3f)", mic_r, out_r, self.barge.coupling)
        elif not speaking:
            self.barge.reset()

        events = self.seg.feed(w, prob)
        for ev in events:
            if ev.kind == "start":
                self._ctx = {"overlapped": audible, "barged": self._barge_armed_segment,
                             "after_ms": 0.0 if audible else WINDOW_MS * 2}
                self._barge_armed_segment = False
                self.hearing = True
                self.cb.on_hearing(True)
                self.cb.on_segment_start(ev.preroll, audible)
            elif ev.kind == "end":
                self._finish(ev.segment)
        if self.seg.active and self._ctx is not None and not any(e.kind == "start" for e in events):
            self.cb.on_segment_audio(w)
            if not audible and prob >= self.seg.cfg.threshold:
                self._ctx["after_ms"] += WINDOW_MS
        if barged_now:
            if self._ctx is not None and self.seg.active:
                self._ctx["barged"] = True
            else:
                self._barge_armed_segment = True
            self.cb.on_barge_in()

        now = self.clock()
        if speaking:
            self._spoke_at = now
        if self.detector is not None:
            self._detect(w, now - self._spoke_at < ECHO_LOOKBACK_S, audible)
        if self._open_wanted:
            self._open_wanted = False
            self._open_request(audible)

        # --- idle auto-off
        if prob >= self.seg.cfg.threshold or self.seg.active:
            self._last_speech = now
            self._idle_fired = False
        elif self.idle_off_s > 0 and not self._idle_fired and now - self._last_speech >= self.idle_off_s:
            self._idle_fired = True
            if self.one_shot:
                self.finished = True
            self.cb.on_idle()

    def _detect(self, w: np.ndarray, speech_playing: bool, audible: bool) -> None:
        """Runs after the `deaf` check, so a reserved mic is silence here too."""
        try:
            fired = self.detector.feed(w)
        except Exception as e:
            log.warning("wake detector failed: %s", type(e).__name__)
            self.detector = None
            self.cb.on_detector_failed()
            return
        # Connor saying its own name mustn't wake it: over its speech only a real barge-in counts
        if fired and (not speech_playing or self.barge.triggered) and self.cb.on_detected():
            self._open_request(audible)

    def _open_request(self, audible: bool) -> None:
        """Everything before this point stays out of the request. Its own earcon must not make the
        request look like an overlap with Connor's speech."""
        self.seg.cut(REQUEST_KEEP_MS)
        if self.seg.active:
            self._ctx = {"overlapped": audible, "barged": audible, "after_ms": 0.0}
        else:
            self._barge_armed_segment = True
        self.cb.on_request_open(self.seg.active)

    def _finish(self, seg: Segment) -> None:
        ctx = self._ctx or {"overlapped": False, "barged": False, "after_ms": seg.speech_ms}
        self._ctx = None
        if self.hearing:
            self.hearing = False
            self.cb.on_hearing(False)
        if seg.speech_ms < self.min_speech_ms:
            self.cb.on_discard("short")
            return
        overlapped, barged = ctx["overlapped"], ctx["barged"]
        if self._only_overlap(ctx):
            self.cb.on_discard("overlap")
            return
        if self.one_shot:
            self.finished = True
        self.cb.on_utterance(UtteranceInfo(seg, overlapped, barged, ctx["after_ms"],
                                           check_echo=overlapped or barged))
