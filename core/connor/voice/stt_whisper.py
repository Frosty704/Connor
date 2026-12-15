"""Local speech-to-text with faster-whisper (CUDA int8_float16, CPU int8 fallback).

Audio already cut by Silero (continuous and wake modes, live translation) is decoded with
vad=False; raw push-to-talk audio keeps Whisper's own VAD. Measured figures and the reasons for
these settings are in data/research/whisper-translate.md."""
from __future__ import annotations

import logging
import os
import re
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import numpy as np

from .. import paths
from . import cuda_dlls, tuning

log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
MIN_SPEECH_S = 0.25
BEAM_SIZE = 1
DEFAULT_COMPUTE = tuning.WHISPER_COMPUTE_GPU      # what the GPU uses; the CPU can't, see tuning.whisper_compute_type
# stops a clip looping into repeated text, which fallback sampling sometimes starts
REPETITION_GUARD = {"repetition_penalty": 1.1, "no_repeat_ngram_size": 3}

# Whisper's classic hallucinations on silence / noise (YouTube outro training data).
_HALLUCINATIONS = {
    "thank you", "thank you very much", "thanks", "thanks for watching",
    "thank you for watching", "thanks for watching!", "please subscribe",
    "subscribe", "like and subscribe", "bye", "bye bye", "you", "so", "okay",
    "the end", "i'm sorry", "oh", "uh", "um", "hmm", "music", "applause",
    "subtitles by the amara.org community", "transcription by castingwords",
    "see you next time", "see you in the next video", "silence",
}
_QUIET_RMS = 0.006   # ~ -44 dBFS: below this, a lone stock phrase is almost surely hallucinated


def _norm(t: str) -> str:
    return re.sub(r"[^a-z' ]+", "", t.lower()).strip()


def is_hallucination(text: str, rms: float, speech_s: float) -> bool:
    n = _norm(text)
    if not n:                                  # the stock phrases are English; other scripts just have no match
        return not any(c.isalnum() for c in text)
    if n.strip("[]() ") in {"blank_audio", "music", "silence"}:
        return True
    if n in _HALLUCINATIONS and (rms < _QUIET_RMS or speech_s < 0.6):
        return True
    if "amaraorg" in n.replace(".", "").replace(" ", "") or "subtitles by" in n:
        return True
    return False


@dataclass
class Transcript:
    text: str
    ms: int                 # decode latency (incl. VAD), not audio length
    audio_s: float
    speech_s: float
    language: str
    device: str
    dropped: str = ""       # reason if text was discarded ("", "short", "hallucination", "empty")
    words: list | None = None   # [(word, start_s, end_s)] when requested; "".join(words) == raw text
    language_probs: dict[str, float] | None = None   # {code: probability}, only when Whisper detected the language


class WhisperEngine:
    """Thread-safe wrapper. `load()` blocks; call it from a worker thread."""

    def __init__(self, model: str = "large-v3-turbo", device: str = "cuda",
                 compute_type: str | None = None, download_root: Path | None = None):
        self.model_name = model
        self.want_device = device
        # None: what suits the device. On the CPU a GPU-only type can't load at all, so it is replaced
        self.compute_type = tuning.whisper_compute_type(device) if compute_type in (None, "") or (
            device == "cpu" and compute_type in tuning.GPU_ONLY_COMPUTE) else compute_type
        self.download_root = Path(download_root or (paths.MODELS / "whisper"))
        self.model = None
        self.device = ""
        self.error: str | None = None
        self._lock = threading.Lock()        # one decode at a time
        self._loaded = threading.Event()

    @property
    def ready(self) -> bool:
        return self.model is not None

    @property
    def busy(self) -> bool:
        """Decoding right now (resources.py refuses to unload it then)."""
        return self._lock.locked()

    def wait_ready(self, timeout: float | None = None) -> bool:
        return self._loaded.wait(timeout)

    # ------------------------------------------------------------------ load
    def load(self) -> None:
        if self.model is not None:
            return
        os.environ.setdefault("HF_HOME", str(paths.MODELS / "hf"))
        os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
        self.download_root.mkdir(parents=True, exist_ok=True)
        if self.want_device == "cuda":
            cuda_dlls.setup()
        from faster_whisper import WhisperModel

        t0 = time.perf_counter()
        attempts = [(self.want_device, self.compute_type)]
        if self.want_device != "cpu":
            attempts.append(("cpu", "int8"))
        last: Exception | None = None
        for dev, ct in attempts:
            try:
                try:   # no network round-trip when the model is already downloaded
                    m = WhisperModel(self.model_name, device=dev, compute_type=ct,
                                     download_root=str(self.download_root), local_files_only=True)
                except Exception as e:
                    if "cuda" in str(e).lower() or "cublas" in str(e).lower():
                        raise
                    log.info("downloading whisper model %s to %s", self.model_name, self.download_root)
                    m = WhisperModel(self.model_name, device=dev, compute_type=ct,
                                     download_root=str(self.download_root))
                self._warm(m)                # CUDA DLL problems surface here, not in __init__
                self.model, self.device = m, f"{dev}/{ct}"
                self.error = None
                break
            except Exception as e:
                last = e
                log.warning("whisper %s on %s/%s failed: %s", self.model_name, dev, ct, e)
        if self.model is None:
            self.error = f"{type(last).__name__}: {last}"
            self._loaded.set()
            raise RuntimeError(f"whisper failed to load: {self.error}")
        if self.device.startswith("cpu") and self.want_device != "cpu":
            self.error = "CUDA unavailable - running whisper on CPU (slow)"
        log.info("whisper %s ready on %s in %.1fs", self.model_name, self.device, time.perf_counter() - t0)
        self._loaded.set()

    @staticmethod
    def _warm(m) -> None:
        rng = np.random.default_rng(0)
        noise = (rng.standard_normal(SAMPLE_RATE) * 1e-3).astype(np.float32)
        segs, _ = m.transcribe(noise, beam_size=1, vad_filter=False, language="en",
                               condition_on_previous_text=False, without_timestamps=True)
        for _ in segs:
            pass
        try:   # load the silero VAD (onnxruntime) now rather than on the first utterance
            from faster_whisper.vad import get_speech_timestamps
            get_speech_timestamps(noise)
        except Exception as e:
            log.debug("VAD warm-up skipped: %s", e)

    def unload(self) -> None:
        with self._lock:
            self.model = None
            self._loaded.clear()

    # ------------------------------------------------------------------ decode
    def _pick_language(self, audio: np.ndarray, languages: Sequence[str], vad: bool) -> tuple[str, dict[str, float]]:
        """The likeliest of `languages`. Whisper's open guess is poor on noisy speech, but its
        ranking between the expected languages holds up."""
        allowed = list(dict.fromkeys(c for c in languages if c))
        if len(allowed) == 1:
            return allowed[0], {}
        _, _, ranked = self.model.detect_language(audio=audio, vad_filter=vad)
        probs = {str(c): float(p) for c, p in ranked}
        return max(allowed, key=lambda c: probs.get(c, 0.0)), probs

    def transcribe(self, audio: np.ndarray, language: str | None = None,
                   hotwords: str | None = None, private: bool = False,
                   words: bool = False, *, vad: bool = True, repetition_guard: bool = True,
                   languages: Sequence[str] | None = None, speech_s: float | None = None) -> Transcript:
        """audio: float32 mono 16 kHz. Blocking. hotwords: custom words (e.g. a friend's
        unusual name) that bias decoding toward their spelling. Hotwords are the static
        dictionary only - never earlier transcripts (no prompt carry-over between calls).
        private: never put the text into logs (wake-word mode: the caller gates it first).
        words: also return word timestamps (then `text` == "".join(w[0] for w in words)).
        vad: Whisper's own VAD. Turn it off for audio already cut by Silero.
        repetition_guard: stop a clip from looping into repeated text.
        languages: without `language`, choose among these codes instead of guessing freely.
        speech_s: the speech length the caller measured. With vad=False Whisper can't tell, and
        the hallucination check needs it."""
        if self.model is None:
            raise RuntimeError("whisper model not loaded")
        audio = np.asarray(audio, dtype=np.float32).reshape(-1)
        audio_s = len(audio) / SAMPLE_RATE
        rms = float(np.sqrt(np.mean(audio ** 2))) if len(audio) else 0.0
        t0 = time.perf_counter()
        if audio_s < MIN_SPEECH_S:
            return Transcript("", 0, audio_s, 0.0, language or "", self.device, "short")
        probs: dict[str, float] = {}
        with self._lock:
            if self.model is None:                    # unloaded while this call waited for the lock
                raise RuntimeError("whisper model not loaded")
            if not language and languages:
                language, probs = self._pick_language(audio, languages, vad)
            segs, info = self.model.transcribe(
                audio,
                language=language or None,
                beam_size=BEAM_SIZE,
                vad_filter=vad,
                vad_parameters={"min_silence_duration_ms": 500, "speech_pad_ms": 250} if vad else None,
                condition_on_previous_text=False,
                without_timestamps=not words,
                word_timestamps=bool(words),
                no_speech_threshold=0.6,
                log_prob_threshold=-1.0,
                compression_ratio_threshold=2.4,
                temperature=(0.0, 0.2, 0.4),
                hotwords=hotwords or None,
                **(REPETITION_GUARD if repetition_guard else {}),
            )
            kept = [s for s in segs if s.no_speech_prob < 0.8]
            parts = [s.text for s in kept]
            wlist = [(w.word, float(w.start), float(w.end)) for s in kept for w in (s.words or [])] if words else None
        ms = int((time.perf_counter() - t0) * 1000)
        heard_s = float(speech_s if speech_s is not None else getattr(info, "duration_after_vad", audio_s) or 0.0)
        if wlist:
            text = "".join(w[0] for w in wlist)
            lead = len(text) - len(text.lstrip())
            text = text.strip()
            wlist = _shift_words(wlist, lead)
        else:
            text = " ".join(p.strip() for p in parts).strip()
        lang = getattr(info, "language", language or "") or ""
        probs = probs or dict(getattr(info, "all_language_probs", None) or [])

        def result(kept_text: str, dropped: str = "") -> Transcript:
            return Transcript(kept_text, ms, audio_s, heard_s, lang, self.device, dropped,
                              words=wlist if kept_text else None, language_probs=probs or None)

        if heard_s < MIN_SPEECH_S:
            return result("", "short")
        if not text:
            return result("", "empty")
        if is_hallucination(text, rms, heard_s) or is_hotword_echo(text, hotwords, rms):
            if private:
                log.info("dropped likely hallucination (rms=%.4f speech=%.2fs)", rms, heard_s)
            else:
                log.info("dropped likely hallucination %r (rms=%.4f speech=%.2fs)", text, rms, heard_s)
            return result("", "hallucination")
        return result(text)

    def transcribe_file(self, path: str | Path, language: str | None = None,
                        hotwords: str | None = None, words: bool = False) -> Transcript:
        return self.transcribe(load_wav_16k(path), language, hotwords, words=words)


def _shift_words(wlist: list, lead: int) -> list:
    """Drop `lead` leading whitespace chars from the first word(s) so "".join(words) == text."""
    out, cut = [], lead
    for w, s, e in wlist:
        if cut:
            n = min(cut, len(w) - len(w.lstrip()))
            w, cut = w[n:], cut - n
        out.append((w, s, e))
    return out


def audio_cut_after(words: list, wake_end_char: int, sr: int = SAMPLE_RATE, pad_s: float = 0.03) -> int | None:
    """Sample index right after the word that contains text position `wake_end_char` (the end
    of the wake word), plus a tiny pad. None if the text is shorter.

    Used to hand only post-wake-word audio to another recognizer: the wake word (and everything
    before it) lies entirely before the returned sample."""
    pos = 0
    for w, _s, e in words:
        pos += len(w)
        if pos >= wake_end_char:
            return int(round((e + pad_s) * sr))
    return None


def is_hotword_echo(text: str, hotwords: str | None, rms: float) -> bool:
    """Prompted hotwords can leak into the output on near-silent audio: a quiet transcript made
    only of hotwords is dropped."""
    if not hotwords:
        return False
    words = set(_norm(text).split())
    vocab = set(_norm(hotwords.replace(",", " ")).split())
    return bool(words) and words <= vocab and rms < _QUIET_RMS * 3


def load_wav_16k(path: str | Path) -> np.ndarray:
    """Read a PCM WAV (any rate/channels, 8/16/32-bit) -> float32 mono 16 kHz."""
    from .audio import resample
    with wave.open(str(path), "rb") as w:
        sr, ch, sw, n = w.getframerate(), w.getnchannels(), w.getsampwidth(), w.getnframes()
        raw = w.readframes(n)
    if sw == 2:
        x = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sw == 4:
        x = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    elif sw == 1:
        x = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"unsupported sample width {sw}")
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return resample(x, sr, SAMPLE_RATE)
