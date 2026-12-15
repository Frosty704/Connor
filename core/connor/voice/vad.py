"""Streaming voice-activity detection, utterance segmentation and barge-in logic.

* SileroStream   - Silero VAD v6 (the ONNX model bundled with faster-whisper) run
                   window-by-window (512 samples @ 16 kHz + 64-sample context, LSTM
                   state carried) on CPU. ~0.1-0.3 ms per 32 ms window.
* Segmenter      - turns per-window speech probabilities into utterances with
                   pre-roll and silence endpointing. Pure (time = sample count).
* BargeInDetector- decides when mic speech during TTS playback is the *user*
                   (not echo): stricter VAD threshold + sustained speech + an
                   energy gate against the level the player is currently emitting.
* is_echo_text   - transcript-level echo filter (fuzzy match against recent TTS).
"""
from __future__ import annotations

import difflib
import math
import re
from collections import deque
from dataclasses import dataclass, field

import numpy as np

SR = 16000
WINDOW = 512                       # samples per VAD window (32 ms)
WINDOW_MS = WINDOW * 1000 / SR     # 32.0
CONTEXT = 64


class SileroStream:
    """Stateful single-stream wrapper around faster-whisper's Silero ONNX session."""

    def __init__(self):
        from faster_whisper.vad import get_vad_model
        self._session = get_vad_model().session    # shared, lru-cached; run() is thread-safe
        self.reset()

    def reset(self) -> None:
        self._h = np.zeros((1, 1, 128), np.float32)
        self._c = np.zeros((1, 1, 128), np.float32)
        self._ctx = np.zeros(CONTEXT, np.float32)

    def prob(self, window: np.ndarray) -> float:
        w = np.asarray(window, np.float32).reshape(-1)
        if len(w) != WINDOW:
            raise ValueError(f"window must be {WINDOW} samples")
        x = np.concatenate([self._ctx, w])[None, :]
        out, self._h, self._c = self._session.run(None, {"input": x, "h": self._h, "c": self._c})
        self._ctx = w[-CONTEXT:].copy()
        return float(np.asarray(out).reshape(-1)[0])


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64)))) if len(x) else 0.0


# ---------------------------------------------------------------- segmentation
@dataclass
class SegmenterConfig:
    threshold: float = 0.5           # speech if prob >= threshold
    neg_threshold: float = 0.35      # silence if prob < neg_threshold (hysteresis)
    start_ms: float = 64.0           # consecutive speech needed to open a segment
    endpoint_silence_ms: float = 700.0
    min_speech_ms: float = 250.0
    preroll_ms: float = 300.0
    tail_keep_ms: float = 200.0      # trailing silence kept in the segment
    max_utterance_s: float = 60.0


@dataclass
class Segment:
    audio: np.ndarray                # float32 16 kHz incl. pre-roll
    start_s: float                   # stream time where speech started (pre-roll excluded)
    end_s: float                     # stream time of the last speech window
    speech_ms: float
    closed_s: float = 0.0            # stream time when the endpoint fired
    forced: bool = False             # ended by max length


@dataclass
class SegEvent:
    kind: str                        # "start" | "end"
    t: float
    segment: Segment | None = None
    preroll: np.ndarray | None = None


class Segmenter:
    """Feed 512-sample windows with their speech probability; returns events."""

    def __init__(self, cfg: SegmenterConfig | None = None):
        self.cfg = cfg or SegmenterConfig()
        self.reset()

    def reset(self) -> None:
        self.n = 0                                   # windows seen
        self._pre: deque[np.ndarray] = deque(maxlen=max(1, int(self.cfg.preroll_ms / WINDOW_MS)))
        self._run: list[np.ndarray] = []            # candidate speech run (not yet a segment)
        self.active = False
        self._buf: list[np.ndarray] = []
        self._silence_ms = 0.0
        self._speech_ms = 0.0
        self._start_t = 0.0
        self._last_speech_t = 0.0

    @property
    def t(self) -> float:
        return self.n * WINDOW / SR

    @property
    def speech_ms(self) -> float:
        """Speech so far in the open segment."""
        return self._speech_ms if self.active else 0.0

    def current_audio(self) -> np.ndarray | None:
        """The open segment so far, or None when no segment is open."""
        return np.concatenate(self._buf) if self.active and self._buf else None

    def recent_audio(self, seconds: float) -> np.ndarray | None:
        """The newest `seconds` of the open segment, a copy, or None when no segment is open."""
        keep = max(1, int(seconds * SR / WINDOW))
        return np.concatenate(self._buf[-keep:]) if self.active and self._buf else None

    def feed(self, window: np.ndarray, prob: float) -> list[SegEvent]:
        c = self.cfg
        self.n += 1
        now = self.t
        ev: list[SegEvent] = []
        if not self.active:
            if prob >= c.threshold:
                self._run.append(window)
                if len(self._run) * WINDOW_MS >= c.start_ms:
                    self.active = True
                    pre = list(self._pre)
                    self._buf = pre + self._run
                    self._speech_ms = len(self._run) * WINDOW_MS
                    self._start_t = now - len(self._run) * WINDOW / SR
                    self._last_speech_t = now
                    self._silence_ms = 0.0
                    preroll = np.concatenate(self._buf)
                    self._run = []
                    self._pre.clear()
                    ev.append(SegEvent("start", self._start_t, preroll=preroll))
            else:
                for w in self._run:
                    self._pre.append(w)
                self._run = []
                self._pre.append(window)
            return ev
        # inside a segment
        self._buf.append(window)
        if prob >= c.threshold:
            self._speech_ms += WINDOW_MS
            self._silence_ms = 0.0
            self._last_speech_t = now
        elif prob < c.neg_threshold:
            self._silence_ms += WINDOW_MS
        else:                       # in the hysteresis band: neither speech nor full silence
            self._silence_ms += WINDOW_MS / 2
        too_long = (now - self._start_t) >= c.max_utterance_s
        if self._silence_ms >= c.endpoint_silence_ms or too_long:
            ev.append(SegEvent("end", now, segment=self._close(too_long and self._silence_ms < c.endpoint_silence_ms)))
        return ev

    def _close(self, forced: bool) -> Segment:
        keep_extra = int(max(0.0, self._silence_ms - self.cfg.tail_keep_ms) / WINDOW_MS)
        buf = self._buf[:len(self._buf) - keep_extra] if keep_extra else self._buf
        seg = Segment(np.concatenate(buf), self._start_t, self._last_speech_t, self._speech_ms,
                      closed_s=self.t, forced=forced)
        self.active = False
        self._buf = []
        self._silence_ms = 0.0
        return seg

    def flush(self) -> Segment | None:
        """Close the open segment now, for a caller who knows the speech is over (a released key)."""
        return self._close(False) if self.active else None

    def cut(self, keep_ms: float) -> None:
        """Forget all audio but the last keep_ms: what comes next starts here (a wake word just ended).
        An open segment stays open, from this point on, with no speech counted yet: the tail is the end
        of the wake word, so a wake with nothing after it is too short to reach an engine. With no
        segment open, the pre-roll shrinks to this."""
        keep = max(1, round(keep_ms / WINDOW_MS))
        if self.active:
            self._buf = self._buf[-keep:]
            self._speech_ms = 0.0
            self._start_t = self.t - len(self._buf) * WINDOW / SR
            self._last_speech_t = self.t
            self._silence_ms = 0.0
            return
        self._run = self._run[-keep:]
        room = keep - len(self._run)
        tail = list(self._pre)[-room:] if room else []
        self._pre.clear()
        self._pre.extend(tail)


# ---------------------------------------------------------------- barge-in
@dataclass
class BargeInDetector:
    """Decides whether mic speech during playback is the user talking over Connor.

    update() is called once per 32 ms window while TTS is playing.
      prob     - Silero speech probability of the mic window
      mic_rms  - RMS of the mic window
      out_rms  - loudest output RMS the player emitted in the recent echo-latency
                 window (covers ~50-300 ms device + acoustic delay)
    The echo coupling (mic level per unit of output level) is learned while
    playing and no user speech is suspected, so the gate adapts to speakers vs.
    headset and to the volume."""

    sensitivity: float = 0.5
    coupling: float = 0.3            # initial guess: echo ≈ -10 dB of the digital output level
    min_coupling: float = 0.002
    max_coupling: float = 2.0
    floor_rms: float = 0.004         # absolute minimum mic level for a barge-in (~ -48 dBFS)
    _acc_ms: float = 0.0
    _miss: int = 0
    triggered: bool = False

    @property
    def prob_threshold(self) -> float:
        s = min(1.0, max(0.0, self.sensitivity))
        return 0.85 - 0.25 * s                 # 0.85 (strict) .. 0.60 (easy); 0.725 @ 0.5

    @property
    def required_ms(self) -> float:
        s = min(1.0, max(0.0, self.sensitivity))
        return 400.0 - 150.0 * s               # 400 .. 250 ms; 325 @ 0.5

    @property
    def margin(self) -> float:
        s = min(1.0, max(0.0, self.sensitivity))
        return 10 ** ((12.0 - 8.0 * s) / 20)   # mic must exceed expected echo by 12..4 dB (8 dB @ 0.5)

    def reset(self) -> None:
        self._acc_ms = 0.0
        self._miss = 0
        self.triggered = False

    def expected_echo(self, out_rms: float) -> float:
        return self.coupling * out_rms

    def update(self, prob: float, mic_rms: float, out_rms: float) -> bool:
        if self.triggered:
            return False
        loud_enough = mic_rms >= self.floor_rms and mic_rms > self.margin * self.expected_echo(out_rms)
        candidate = prob >= self.prob_threshold and loud_enough
        if candidate:
            self._acc_ms += WINDOW_MS
            self._miss = 0
            if self._acc_ms >= self.required_ms:
                self.triggered = True
                return True
            return False
        self._miss += 1
        if self._miss >= 3:                    # allow ~2 short dips (plosives, breaths)
            self._acc_ms = 0.0
        # learn coupling only from windows that are clearly not a user-speech candidate
        if self._acc_ms == 0.0 and out_rms > 0.01 and mic_rms > 0:
            ratio = min(self.max_coupling, max(self.min_coupling, mic_rms / out_rms))
            # fast attack (echo louder than assumed), slow release
            a = 0.3 if ratio > self.coupling else 0.02
            self.coupling = math.exp((1 - a) * math.log(self.coupling) + a * math.log(ratio))
        return False


# ---------------------------------------------------------------- transcript echo filter
def _norm_words(t: str) -> str:
    t = re.sub(r"[^a-z0-9' ]+", " ", t.lower())
    return re.sub(r"\s+", " ", t).strip()


def is_echo_text(transcript: str, recent_spoken: list[str], threshold: float = 0.6) -> bool:
    """True if `transcript` looks like Connor's own recent speech picked up by the mic."""
    t = _norm_words(transcript)
    if not t or not recent_spoken:
        return False
    sents = [_norm_words(s) for s in recent_spoken if _norm_words(s)]
    cands = list(sents)
    cands += [f"{a} {b}" for a, b in zip(sents, sents[1:])]
    for c in cands:
        if difflib.SequenceMatcher(None, t, c).ratio() > threshold:
            return True
    # partial pickup: most of the transcript appears inside the recent speech
    if len(t.split()) >= 3:
        joined = " ".join(sents)
        sm = difflib.SequenceMatcher(None, t, joined, autojunk=False)
        covered = sum(b.size for b in sm.get_matching_blocks() if b.size >= 4)
        if covered / len(t) > 0.8:
            return True
    return False
