"""Local speech-to-text with NVIDIA Parakeet (parakeet-unified-en-0.6b) through sherpa-onnx, on the CPU.

English only, no GPU memory, about 0.7 GB of RAM and 220 ms for a short request on 4 threads. It makes
up nothing on non-speech sounds, so is_hallucination isn't needed. Measurements and the reasons for
these settings: data/research/parakeet.md.

The model is optional (parakeet_install.py). Without it, or for any language but English, Connor's
own STT stays on Whisper: VoiceService._effective_engine decides, and open_stt does for features.

Greedy search on purpose. Beam search with hotwords is left out of this version: it needs a hotword
score of 1.0 or below (sherpa's default of 1.5 already makes results worse, 5.0 returns only the word
list) and gained little in the tests. Custom words therefore reach this engine only through
PostCorrector, after decoding. If it's added later: vocab.py gets a parakeet_hotwords(), score clamped.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import numpy as np

from . import parakeet_install
from .stt_whisper import MIN_SPEECH_S, SAMPLE_RATE, Transcript

log = logging.getLogger(__name__)

DEFAULT_THREADS = 4
DECODING = "greedy_search"
MODEL_TYPE = "nemo_transducer"
# Token times are when a token was emitted, a little after it was said, and punctuation comes late.
# Measured on 30 wake-word clips: 0.08-0.16 s after the last letter removed the wake word from all
# of them and kept the most of what followed. audio_cut_after adds its own 0.03.
WORD_END_PAD_S = 0.08


def is_english(language: str | None) -> bool:
    """"en", "en-GB". An empty language is an open guess, which this engine can't make."""
    return (language or "").split("-")[0].lower() == "en"


def words_from_tokens(tokens: list[str], times: list[float]) -> list[tuple[str, float, float]] | None:
    """sherpa's tokens -> [(word, start_s, end_s)] as Whisper's words=True gives them, so that
    audio_cut_after works: "".join(words) is the text. A new word starts at a token with a leading
    space. A word ends at its last token with a letter or digit, not at trailing punctuation.
    None when the lists don't match: the caller then has no timing, and no way to cut."""
    if not tokens or len(tokens) != len(times):
        return None
    words: list[tuple[str, float, float]] = []
    text, start, last = "", 0.0, None

    def flush() -> None:
        end = (start if last is None else last) + WORD_END_PAD_S
        words.append((text, float(start), float(end)))

    for tok, t in zip(tokens, times):
        if text.strip() and tok.startswith(" "):
            flush()
            text, last = "", None
        if not text.strip():
            start = t
        text += tok
        if any(c.isalnum() for c in tok):
            last = t
    if text.strip():
        flush()
    if not words:
        return None
    words[0] = (words[0][0].lstrip(), words[0][1], words[0][2])
    return words


class ParakeetEngine:
    """Thread-safe wrapper. `load()` blocks; call it from a worker thread."""

    id = "parakeet"

    def __init__(self, threads: int = DEFAULT_THREADS, folder: Path | None = None) -> None:
        self.threads = int(threads)
        self.folder = Path(folder or parakeet_install.model_dir())
        self.recognizer = None
        self._lock = threading.Lock()        # one decode at a time

    @property
    def ready(self) -> bool:
        return self.recognizer is not None

    @property
    def busy(self) -> bool:
        """Decoding right now (resources.py refuses to unload it then)."""
        return self._lock.locked()

    def load(self) -> None:
        if self.recognizer is not None:
            return
        try:
            import sherpa_onnx
        except ImportError as e:
            raise RuntimeError("The Parakeet package is missing. Run scripts\\setup.cmd again.") from e
        t0 = time.perf_counter()
        f = self.folder
        self.recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(f / parakeet_install.ENCODER), decoder=str(f / parakeet_install.DECODER),
            joiner=str(f / parakeet_install.JOINER), tokens=str(f / parakeet_install.TOKENS),
            num_threads=self.threads, decoding_method=DECODING, model_type=MODEL_TYPE, provider="cpu")
        log.info("parakeet ready on cpu (%d threads) in %.1fs", self.threads, time.perf_counter() - t0)

    def unload(self) -> None:
        with self._lock:
            self.recognizer = None

    def transcribe(self, audio: np.ndarray, *, private: bool = False, words: bool = False,
                   speech_s: float | None = None) -> Transcript:
        """audio: float32 mono 16 kHz. Blocking.
        private: as on WhisperEngine. This engine never logs text, so there's nothing to turn off.
        words: also return word timestamps (then `text` == "".join(w[0] for w in words)).
        speech_s: the speech length the caller measured, for audio Silero already cut."""
        audio = np.asarray(audio, dtype=np.float32).reshape(-1)
        audio_s = len(audio) / SAMPLE_RATE
        heard_s = float(audio_s if speech_s is None else speech_s)
        device = f"cpu/{self.threads}"
        if audio_s < MIN_SPEECH_S or heard_s < MIN_SPEECH_S:
            return Transcript("", 0, audio_s, heard_s, "en", device, "short")
        t0 = time.perf_counter()
        with self._lock:
            r = self.recognizer
            if r is None:                             # unloaded while this call waited for the lock
                raise RuntimeError("parakeet model not loaded")
            stream = r.create_stream()
            stream.accept_waveform(SAMPLE_RATE, audio)
            r.decode_stream(stream)
            res = stream.result
            text, tokens, times = res.text, list(res.tokens), [float(t) for t in res.timestamps]
        ms = int((time.perf_counter() - t0) * 1000)
        text = (text or "").strip()
        wlist = words_from_tokens(tokens, times) if words and text else None
        if wlist is not None:
            text = "".join(w[0] for w in wlist)
        return Transcript(text, ms, audio_s, heard_s, "en", device, "" if text else "empty", words=wlist)
