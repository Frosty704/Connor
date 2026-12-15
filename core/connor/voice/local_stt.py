"""Speech-to-text for features that cut their own audio (live translation, and whatever else turns
speech into something other than a request to Connor).

`SpeechToText` is what they depend on, so another engine can replace Whisper by matching it:

    stt = open_stt(core, language="en")                   # Whisper, or Parakeet on the CPU or GPU, see open_stt
    stt.load()                                            # blocking, from a worker thread
    r = stt.transcribe(segment.audio, language="ja")      # blocking -> Transcript
    r = stt.transcribe(audio, languages=("en", "ja"))     # picks one of these, never an open guess
    stt.close()                                           # done

Audio is 16 kHz mono float32, already cut by Silero. Text stays out of the logs: it's other people's
speech.
"""
from __future__ import annotations

import logging
import uuid
from typing import Protocol, Sequence, runtime_checkable

import numpy as np

from .stt_parakeet import is_english
from .stt_whisper import Transcript

log = logging.getLogger(__name__)

LOAD_TIMEOUT_S = 120.0        # a first run may have to download the model
RELEASE_TIMEOUT_S = 4.0
WHISPER_CODES = {"nb": "no", "fil": "tl", "iw": "he", "jv": "jw"}


def whisper_code(lang: str) -> str:
    """A recognition locale or target code ("ja-JP", "zh-Hans", "nb") -> Whisper's code."""
    base = (lang or "").split("-")[0].lower()
    return WHISPER_CODES.get(base, base)


@runtime_checkable
class SpeechToText(Protocol):
    id: str

    def ready(self) -> tuple[bool, str]: ...          # usable now? if not, a reason for the user
    def load(self) -> None: ...
    def transcribe(self, audio: np.ndarray, *, language: str | None = None,
                   languages: Sequence[str] | None = None, speech_s: float | None = None) -> Transcript: ...
    def close(self) -> None: ...


class WhisperSTT:
    """Connor's Whisper engine, shared with its own STT. Holding it keeps it on the GPU while
    another STT engine is selected; close() lets it go again."""

    id = "whisper"

    def __init__(self, voice, run_coro) -> None:
        self._voice = voice
        self._run = run_coro                  # hub.run_coro_threadsafe
        self._user = f"stt-{uuid.uuid4().hex[:8]}"
        self._held = False

    def ready(self) -> tuple[bool, str]:
        if self._voice is None:
            return False, "Speech recognition isn't running."
        return True, ""

    def load(self) -> None:
        ok, why = self.ready()
        if not ok:
            raise RuntimeError(why)
        self._held = True
        if self._run(self._voice.ensure_whisper(self._user)).result(LOAD_TIMEOUT_S) is None:
            raise RuntimeError("Speech recognition couldn't load.")

    def transcribe(self, audio: np.ndarray, *, language: str | None = None,
                   languages: Sequence[str] | None = None, speech_s: float | None = None) -> Transcript:
        w = self._voice.whisper
        if w is None or not w.ready:          # a settings change is reloading it
            self.load()
            w = self._voice.whisper
        return w.transcribe(audio, language, None, private=True, vad=False, languages=languages, speech_s=speech_s)

    def close(self) -> None:
        if not self._held:
            return
        self._held = False
        try:
            self._run(self._voice.release_whisper(self._user)).result(RELEASE_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001 - shutting down: the core's exit frees it anyway
            log.warning("releasing whisper: %s", type(e).__name__)


class ParakeetSTT:
    """Connor's Parakeet engine, shared with its own STT. English only: open_stt hands it out for
    English audio and nothing else, because other speech comes out as confident English nonsense."""

    id = "parakeet"

    def __init__(self, voice, run_coro) -> None:
        self._voice = voice
        self._run = run_coro
        self._user = f"stt-{uuid.uuid4().hex[:8]}"
        self._held = False

    def ready(self) -> tuple[bool, str]:
        if self._voice is None:
            return False, "Speech recognition isn't running."
        return self._voice.parakeet_ready()

    def load(self) -> None:
        ok, why = self.ready()
        if not ok:
            raise RuntimeError(why)
        self._held = True
        if self._run(self._voice.ensure_parakeet(self._user)).result(LOAD_TIMEOUT_S) is None:
            raise RuntimeError("Speech recognition couldn't load.")

    def transcribe(self, audio: np.ndarray, *, language: str | None = None,
                   languages: Sequence[str] | None = None, speech_s: float | None = None) -> Transcript:
        if language and not is_english(language):
            raise RuntimeError("Parakeet only hears English.")
        p = self._voice.parakeet
        if p is None or not p.ready:          # a settings change is reloading it
            self.load()
            p = self._voice.parakeet
        return p.transcribe(audio, private=True, speech_s=speech_s)

    def close(self) -> None:
        if not self._held:
            return
        self._held = False
        try:
            self._run(self._voice.release_parakeet(self._user)).result(RELEASE_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001 - shutting down: the core's exit frees it anyway
            log.warning("releasing parakeet: %s", type(e).__name__)


class ParakeetGpuSTT:
    """Connor's GPU Parakeet engine, shared with its own STT. English only, as ParakeetSTT. Its server can
    die or run out of memory in the middle of a session, so when it fails the line isn't lost: `fallback()`
    gives the next engine, which hears this line and the rest of the session."""

    id = "parakeet_gpu"

    def __init__(self, voice, run_coro, fallback) -> None:
        self._voice = voice
        self._run = run_coro
        self._fallback = fallback             # () -> SpeechToText, the next engine for this language
        self._next: SpeechToText | None = None
        self._user = f"stt-{uuid.uuid4().hex[:8]}"
        self._held = False

    def ready(self) -> tuple[bool, str]:
        if self._voice is None:
            return False, "Speech recognition isn't running."
        return self._voice.parakeet_gpu_ready()

    def load(self) -> None:
        ok, why = self.ready()
        if not ok:
            raise RuntimeError(why)
        self._held = True
        if self._run(self._voice.ensure_parakeet_gpu(self._user)).result(LOAD_TIMEOUT_S) is None:
            raise RuntimeError("Speech recognition couldn't load.")

    def _hand_over(self) -> SpeechToText:
        """Worker thread."""
        self._next = self._fallback()
        self._next.load()
        return self._next

    def transcribe(self, audio: np.ndarray, *, language: str | None = None,
                   languages: Sequence[str] | None = None, speech_s: float | None = None) -> Transcript:
        if language and not is_english(language):
            raise RuntimeError("Parakeet only hears English.")
        if self._next is not None:
            return self._next.transcribe(audio, language=language, languages=languages, speech_s=speech_s)
        try:
            p = self._voice.pgpu.engine
            if p is None or not p.ready:      # gone idle, or a settings change is reloading it
                self.load()
                p = self._voice.pgpu.engine
            return p.transcribe(audio, private=True, speech_s=speech_s)
        except Exception as e:  # noqa: BLE001 - whatever it was, the next engine hears this line
            log.warning("parakeet gpu failed in a feature: %s", type(e).__name__)
            try:
                self._run(self._voice.parakeet_gpu_failed("It stopped responding.")).result(RELEASE_TIMEOUT_S)
            except Exception as e2:  # noqa: BLE001 - the notice is only a notice
                log.warning("reporting that: %s", type(e2).__name__)
            return self._hand_over().transcribe(audio, language=language, languages=languages, speech_s=speech_s)

    def close(self) -> None:
        nxt, self._next = self._next, None
        if nxt is not None:
            nxt.close()
        if not self._held:
            return
        self._held = False
        try:
            self._run(self._voice.release_parakeet_gpu(self._user)).result(RELEASE_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001 - shutting down: the core's exit frees it anyway
            log.warning("releasing parakeet gpu: %s", type(e).__name__)


def open_stt(core, *, engine: str = "", language: str = "") -> SpeechToText:
    """The local speech-to-text engine. Holds nothing until load().

    engine: "parakeet_gpu", "parakeet" or "whisper"; empty follows Connor's own stt.engine.
    language: what the audio is in; empty means not known. Parakeet comes back only for English that
    is known to be English and when it can run; the GPU engine falls to the CPU one. Everything else
    is Whisper, so a caller always gets an engine that fits its language. Check `.id` to tell the user
    which one they got."""
    voice = core.services.get("voice")
    run = core.hub.run_coro_threadsafe
    want = engine or str(core.settings.s.stt.engine)
    english = is_english(language) and voice is not None
    if want == "parakeet_gpu" and english and voice.parakeet_gpu_ready()[0]:
        return ParakeetGpuSTT(voice, run, lambda: open_stt(core, engine="parakeet", language=language))
    if want in ("parakeet", "parakeet_gpu") and english and voice.parakeet_ready()[0]:
        return ParakeetSTT(voice, run)
    return WhisperSTT(voice, run)
