"""Kokoro-82M text-to-speech through kokoro-onnx: free, on this PC, CPU only, no account.

* Optional (kokoro_install.py puts the packages in core\\.venv and the model in models\\kokoro\\). Nothing is
  imported or loaded until the first sentence, or the warm-up when Kokoro is the chosen voice. Not installed:
  available() is False and the speech engine uses the next voice in its fallback order (speech.py).
* One synthesis call per sentence: the speech engine hands this provider one sentence at a time, as the reply's
  text arrives, so playback starts after the first sentence and not after the whole reply.
* All model work runs on one worker thread of this provider, never on the event loop. One, because the
  phonemizer (espeak-ng) keeps global state and isn't thread-safe. Cancelling the consumer drops the audio of
  the sentence under way; the thread finishes that sentence first (about a second at most).
* The loaded model holds about 1.3 GB of memory (fp32). It is let go after IDLE_UNLOAD_S without speech.
* Speed comes from the Voice tab's Rate slider: +21 % is speed 1.21, kept within what the model takes (0.5 to 2).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import AsyncIterator, Callable

import numpy as np

from . import kokoro_install
from .tts_base import TTSError, TTSOptions, TTSProvider

log = logging.getLogger(__name__)

DEFAULT_VOICE = "af_heart"
IDLE_UNLOAD_S = 600.0
CHUNK_SECONDS = 0.2                    # what is handed to the player at a time
# A voice's first letter names its language (the model card's naming), and espeak-ng's code for it. Japanese and
# Chinese voices are left out: they need a separate phonemizer that Connor doesn't install.
LANGS = {"a": ("en-us", "en-US", "American English"), "b": ("en-gb", "en-GB", "British English"),
         "e": ("es", "es-ES", "Spanish"), "f": ("fr-fr", "fr-FR", "French"), "h": ("hi", "hi-IN", "Hindi"),
         "i": ("it", "it-IT", "Italian"), "p": ("pt-br", "pt-BR", "Portuguese")}
_RATE = re.compile(r"^\s*([+-]?\d{1,3}(?:\.\d+)?)\s*%\s*$")
NOT_INSTALLED = "Kokoro isn't installed. Install it in the Voice tab."


def speed_for(rate: str) -> float:
    """The Rate slider's '+21%' as a speed multiplier, within the model's 0.5 to 2."""
    m = _RATE.match(rate or "")
    return max(0.5, min(2.0, 1.0 + float(m.group(1)) / 100.0)) if m else 1.0


def voice_info(vid: str) -> dict | None:
    """{id, name, locale, gender, styles, provider} from a voice id like 'af_heart', or None for a language
    Connor doesn't offer."""
    lang = LANGS.get(vid[:1])
    if lang is None or len(vid) < 4 or vid[1] not in "fm" or vid[2] != "_":
        return None
    return {"id": vid, "name": vid[3:].replace("_", " ").title(), "locale": lang[1], "language": lang[2],
            "gender": "female" if vid[1] == "f" else "male", "styles": [], "provider": "kokoro"}


def to_pcm16(audio) -> bytes:
    x = np.clip(np.asarray(audio, dtype=np.float32).ravel(), -1.0, 1.0)
    return (x * 32767.0).astype("<i2").tobytes()


def _real_factory(model: str, voices: str):
    from kokoro_onnx import Kokoro
    return Kokoro(model, voices)


class KokoroTTS(TTSProvider):
    name = "kokoro"
    sample_rate = 24000

    def __init__(self, models: Path | None = None, factory: Callable[[str, str], object] | None = None,
                 idle_s: float = IDLE_UNLOAD_S):
        self.models = models
        self._factory = factory or _real_factory
        self._idle_s = idle_s
        self._k = None
        self._pool_: ThreadPoolExecutor | None = None
        self._disabled = ""
        self._last = 0.0
        self._timer: asyncio.TimerHandle | None = None
        self._making = 0                       # sentences being made right now

    @property
    def busy(self) -> bool:
        """Making a sentence right now (resources.py refuses to unload it then)."""
        return self._making > 0

    # ------------------------------------------------------------------ status
    def available(self) -> bool:
        return not self._disabled and kokoro_install.installed(self.models)

    @property
    def unavailable_reason(self) -> str:
        if self._disabled:
            return self._disabled
        if not kokoro_install.files_installed(self.models):
            return NOT_INSTALLED
        if not kokoro_install.package_installed():
            return "Kokoro's speech packages are missing. Install it again in the Voice tab."
        return ""

    @property
    def loaded(self) -> bool:
        return self._k is not None

    @property
    def error(self) -> str:
        return self._disabled

    def reset(self) -> None:
        """Start again: after an install or a removal, or a settings change that deserves another try."""
        self._disabled = ""
        self.unload()

    def unload(self) -> None:
        self._k = None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    async def close(self) -> None:
        self.unload()
        pool, self._pool_ = self._pool_, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------ loading
    def _pool(self) -> ThreadPoolExecutor:
        if self._pool_ is None:
            self._pool_ = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kokoro")
        return self._pool_

    def _engine(self):
        """Worker thread. Loads the model the first time."""
        if self._k is None:
            t0 = time.monotonic()
            try:
                self._k = self._factory(str(kokoro_install.model_path(self.models)),
                                        str(kokoro_install.voices_path(self.models)))
            except Exception as e:
                log.warning("kokoro failed to load: %s: %s", type(e).__name__, e)
                self._disabled = "Kokoro couldn't start. Remove it and install it again in the Voice tab."
                raise TTSError(self._disabled, "config") from e
            log.info("kokoro loaded in %.1f s", time.monotonic() - t0)
        return self._k

    async def warmup(self) -> None:
        if self.available() and self._k is None:
            try:
                await asyncio.get_running_loop().run_in_executor(self._pool(), self._engine)
            except Exception as e:
                log.info("kokoro warmup failed: %s", e)

    def _touch(self) -> None:
        """Remember the use, and look again for idleness later (event loop thread)."""
        self._last = time.monotonic()
        if self._timer is None and self._idle_s > 0:
            self._timer = asyncio.get_running_loop().call_later(self._idle_s, self._idle_check)

    def _idle_check(self) -> None:
        self._timer = None
        left = self._idle_s - (time.monotonic() - self._last)
        if left > 0:
            self._timer = asyncio.get_running_loop().call_later(left, self._idle_check)
        elif self._k is not None:
            log.info("kokoro unloaded after %.0f s without speech", self._idle_s)
            self._k = None

    # ------------------------------------------------------------------ speaking
    @staticmethod
    def _pick(k, voice: str) -> tuple[str, str]:
        """(voice id, espeak language) the model has: a voice it doesn't know becomes the default."""
        have = set(k.get_voices()) if hasattr(k, "get_voices") else {voice}
        if voice not in have or voice[:1] not in LANGS:
            log.warning("kokoro voice %r isn't there; using %s", voice, DEFAULT_VOICE)
            voice = DEFAULT_VOICE
        return voice, LANGS[voice[:1]][0]

    def _create(self, text: str, voice: str, speed: float):
        """Worker thread: one sentence -> (float samples, sample rate), or None when it has nothing to say."""
        k = self._engine()
        vid, lang = self._pick(k, voice or DEFAULT_VOICE)
        try:
            return k.create(text, voice=vid, speed=speed, lang=lang)
        except ValueError as e:        # only symbols or punctuation: no phonemes, nothing to say
            log.debug("kokoro had nothing to say for %r: %s", text[:40], e)
            return None

    async def synthesize_stream(self, text: str, voice: str, opts: TTSOptions) -> AsyncIterator[bytes]:
        if not self.available():
            raise TTSError(self.unavailable_reason or NOT_INSTALLED, "config")
        text = (text or "").strip()
        if not text:
            return
        loop = asyncio.get_running_loop()
        self._making += 1
        try:
            out = await loop.run_in_executor(self._pool(), self._create, text, voice, speed_for(opts.rate))
        except TTSError:
            raise
        except Exception as e:
            log.warning("kokoro failed on a sentence: %s: %s", type(e).__name__, e)
            raise TTSError("Kokoro stopped working on a sentence.", "other") from e
        finally:
            self._making -= 1
        self._touch()
        if out is None:
            return
        samples, rate = out
        self.sample_rate = int(rate)
        pcm = to_pcm16(samples)
        step = max(2, int(self.sample_rate * CHUNK_SECONDS) * 2)
        for i in range(0, len(pcm), step):
            yield pcm[i:i + step]

    # ------------------------------------------------------------------ voices
    def _names(self) -> list[str]:
        with np.load(str(kokoro_install.voices_path(self.models))) as z:
            return sorted(z.files)

    async def list_voices(self, refresh: bool = False) -> list[dict]:
        if not kokoro_install.files_installed(self.models):
            raise TTSError(NOT_INSTALLED, "config")
        try:
            names = await asyncio.get_running_loop().run_in_executor(None, self._names)
        except Exception as e:
            log.warning("kokoro voices file unreadable: %s: %s", type(e).__name__, e)
            raise TTSError("Kokoro's voices couldn't be read. Remove it and install it again.", "other") from e
        return [v for v in map(voice_info, names) if v]
