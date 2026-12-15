"""Single audio output: a FIFO speech buffer plus a mixed-in effects channel.

The output stream pulls samples in its callback, so `clear()` takes effect within
one device buffer (~10-20 ms) — this is what makes barge-in instant.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Callable, Protocol

import numpy as np

from .audio import StatefulResampler, audio_call, find_device, stream_closed, stream_opened

log = logging.getLogger(__name__)

FillFn = Callable[[int], np.ndarray]


class OutputBackend(Protocol):
    samplerate: int

    def start(self, fill: FillFn) -> None: ...
    def close(self) -> None: ...


class SoundDeviceBackend:
    def __init__(self, device_name: str | None):
        import sounddevice as sd
        self._sd = sd
        self.index = find_device(device_name, "output")
        info = sd.query_devices(self.index) if self.index is not None else sd.query_devices(kind="output")
        self.name = info["name"]
        self.samplerate = int(info["default_samplerate"])
        self.channels = max(1, min(2, int(info["max_output_channels"])))
        self._stream = None

    def start(self, fill: FillFn) -> None:
        ch = self.channels

        def cb(outdata, frames, time_info, status):
            mono = fill(frames)
            if ch == 1:
                outdata[:, 0] = mono
            else:
                outdata[:] = mono[:, None]

        st = self._sd.OutputStream(device=self.index, samplerate=self.samplerate,
                                   channels=ch, dtype="float32", latency="low",
                                   blocksize=int(self.samplerate * 0.01), callback=cb)
        try:
            st.start()
        except Exception:
            st.close()
            raise
        stream_opened()
        self._stream = st
        log.info("audio output open: %s @ %d Hz", self.name, self.samplerate)

    def close(self) -> None:
        st, self._stream = self._stream, None
        if st is not None:
            try:
                st.stop()
                st.close()
            except Exception:
                log.exception("closing output stream")
            finally:
                stream_closed()


def pcm16_to_float(pcm: bytes | np.ndarray) -> np.ndarray:
    if isinstance(pcm, np.ndarray):
        if pcm.dtype == np.int16:
            return pcm.astype(np.float32) / 32768.0
        return pcm.astype(np.float32, copy=False)
    n = len(pcm) - (len(pcm) % 2)
    return np.frombuffer(pcm[:n], dtype="<i2").astype(np.float32) / 32768.0


class Player:
    def __init__(self, backend_factory: Callable[[], OutputBackend],
                 on_drain: Callable[[], None] | None = None, volume: float = 1.0,
                 clock: Callable[[], float] = time.monotonic):
        self._factory = backend_factory
        self.on_drain = on_drain
        self.volume = float(volume)
        self._backend: OutputBackend | None = None
        self._lock = threading.RLock()
        self._open_lock = threading.Lock()
        self._speech: deque[np.ndarray] = deque()
        self._pos = 0                # read offset into _speech[0]
        self._queued = 0             # samples buffered in _speech (minus _pos)
        self._in_total = 0           # speech samples ever buffered (since the last clear)...
        self._out_total = 0          # ...and ever handed to the device, so the two say where playback is
        self._marks: list[tuple[int, Callable[[], None]]] = []   # (position in the stream, call when it starts playing)
        self._fx: deque[tuple[np.ndarray, str]] = deque()   # (samples, tag)
        self._fx_pos = 0
        self._resampler: StatefulResampler | None = None
        self._last_audio = 0.0
        self._had_speech = False
        self.error: str | None = None
        self.clock = clock
        # output loudness history for echo estimation: (time, rms) per device buffer
        self._env: deque[tuple[float, float]] = deque(maxlen=400)

    # ------------------------------------------------------------------ stream
    @property
    def rate(self) -> int:
        b = self._ensure()
        return b.samplerate if b else 48000

    def _ensure(self) -> OutputBackend | None:
        if self._backend is not None:
            return self._backend
        with self._open_lock:            # not self._lock: the audio callback needs that one
            if self._backend is not None:
                return self._backend

            def make():
                b = self._factory()
                b.start(self._fill)
                return b
            try:
                self._backend = audio_call(make)
                self.error = None
            except Exception as e:
                self.error = f"audio output unavailable: {e}"
                log.error(self.error)
                return None
            return self._backend

    def close(self) -> None:
        with self._open_lock:
            with self._lock:
                b, self._backend = self._backend, None
                self._resampler = None
            if b is not None:
                audio_call(b.close)

    def reopen(self) -> None:
        """Output device changed: drop the stream; the next sound reopens it."""
        self.clear()
        self.close()

    def close_if_idle(self, idle_s: float = 20.0) -> None:
        if self._backend is not None and not self.busy and not self._fx \
                and time.monotonic() - self._last_audio > idle_s:
            self.close()

    # ------------------------------------------------------------------ input
    def enqueue(self, pcm: bytes | np.ndarray, sample_rate: int) -> bool:
        """Append speech PCM (int16 bytes or float32 array). False if no output device."""
        b = self._ensure()
        if b is None:
            return False
        x = pcm16_to_float(pcm)
        with self._lock:
            if self._resampler is None or self._resampler.sr_in != sample_rate \
                    or self._resampler.sr_out != b.samplerate:
                self._resampler = StatefulResampler(sample_rate, b.samplerate)
            y = self._resampler.process(x)
            if len(y):
                self._speech.append(y)
                self._queued += len(y)
                self._in_total += len(y)
                self._had_speech = True
                self._last_audio = time.monotonic()
        return True

    def mark(self, fn: Callable[[], None]) -> None:
        """Call `fn` (from the audio thread: it must be quick, and hand off) when the speech enqueued
        after this point starts to play: the first sample of it reaching the device. Dropped by `clear`."""
        with self._lock:
            self._marks.append((self._in_total, fn))

    def play_effect(self, samples: np.ndarray, sample_rate: int, tag: str = "") -> None:
        b = self._ensure()
        if b is None:
            return
        from .audio import resample
        y = resample(samples, sample_rate, b.samplerate)
        with self._lock:
            self._fx.append((y.astype(np.float32), tag))
            self._last_audio = time.monotonic()

    def clear_effects(self, tag: str | None = None) -> None:
        """Drop queued/playing effects (all, or only those with `tag`)."""
        with self._lock:
            if tag is None:
                self._fx.clear()
                self._fx_pos = 0
                return
            if self._fx and self._fx[0][1] == tag:
                self._fx_pos = 0
            self._fx = deque(e for e in self._fx if e[1] != tag)

    def output_level(self, lookback_s: float = 0.35, now: float | None = None) -> float:
        """Loudest RMS the device was fed during the last `lookback_s` (after volume)."""
        now = self.clock() if now is None else now
        lo = now - lookback_s
        best = 0.0
        for t, r in reversed(list(self._env)):
            if t < lo:
                break
            if r > best:
                best = r
        return best

    def clear(self) -> bool:
        """Drop all queued speech immediately. Returns True if anything was dropped."""
        with self._lock:
            dropped = self._queued > 0
            self._speech.clear()
            self._pos = 0
            self._queued = 0
            self._in_total = self._out_total = 0
            self._marks.clear()
            self._resampler = None
            self._had_speech = False
        return dropped

    @property
    def busy(self) -> bool:
        return self._queued > 0

    @property
    def queued_seconds(self) -> float:
        b = self._backend
        return self._queued / b.samplerate if b else 0.0

    # ------------------------------------------------------------------ audio thread
    def _fill(self, frames: int) -> np.ndarray:
        out = np.zeros(frames, np.float32)
        drained = False
        reached: list[Callable[[], None]] = []
        with self._lock:
            i = 0
            while i < frames and self._speech:
                head = self._speech[0]
                take = min(frames - i, len(head) - self._pos)
                out[i:i + take] = head[self._pos:self._pos + take]
                i += take
                self._pos += take
                self._queued -= take
                self._out_total += take
                if self._pos >= len(head):
                    self._speech.popleft()
                    self._pos = 0
            if self._marks and self._marks[0][0] < self._out_total:
                reached = [fn for at, fn in self._marks if at < self._out_total]
                self._marks = [(at, fn) for at, fn in self._marks if at >= self._out_total]
            if self._had_speech and not self._speech:
                self._had_speech = False
                drained = True
            j = 0
            while j < frames and self._fx:
                head = self._fx[0][0]
                take = min(frames - j, len(head) - self._fx_pos)
                out[j:j + take] += head[self._fx_pos:self._fx_pos + take]
                j += take
                self._fx_pos += take
                if self._fx_pos >= len(head):
                    self._fx.popleft()
                    self._fx_pos = 0
            if i or j:
                self._last_audio = time.monotonic()
        out *= self.volume
        np.clip(out, -1.0, 1.0, out=out)
        self._env.append((self.clock(), float(np.sqrt(np.mean(out * out))) if frames else 0.0))
        for fn in reached:                       # outside the lock: it may call back into the player
            try:
                fn()
            except Exception:
                log.exception("playback mark failed")
        if drained and self.on_drain:
            try:
                self.on_drain()
            except Exception:
                log.exception("on_drain failed")
        return out
