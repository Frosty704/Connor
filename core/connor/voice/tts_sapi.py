"""The Windows voices (SAPI 5), through comtypes: the last voice, there on every Windows PC with no key, no download
and no install. Plainer than Kokoro, but Connor can always speak.

* Speaks into a memory stream, not to the speakers, and hands the audio to Connor's own player like every other
  voice (so volume, the output device, barge-in and the echo filter all work the same). 22 kHz, 16 bit, mono.
* COM objects belong to the thread that made them, so this provider owns one worker thread that makes them and
  does all the calling; nothing touches COM on the event loop.
* The Rate slider is a percent of speed; SAPI's own -10..10 scale is exponential (+5 is about 1.7 times as fast),
  so the percent is converted by that curve.
* The voice setting is the id of an installed voice ("" = the Windows default). Only the classic SAPI 5 voices
  show up here (David, Zira and any others installed), not the newer Narrator voices.
"""
from __future__ import annotations

import asyncio
import locale
import logging
import math
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from typing import AsyncIterator

from .tts_base import TTSError, TTSOptions, TTSProvider

log = logging.getLogger(__name__)

SAFT22kHz16BitMono = 22
SVSF_IS_NOT_XML = 16                    # speak the text as written: "<" in a reply isn't markup
RATE = 22050
CHUNK_SECONDS = 0.2
_PERCENT = re.compile(r"^\s*([+-]?\d{1,3}(?:\.\d+)?)\s*%\s*$")


def sapi_rate(rate: str) -> int:
    """'+21%' (speed 1.21) -> SAPI's -10..10, where each +10 triples the speed."""
    m = _PERCENT.match(rate or "")
    if not m:
        return 0
    speed = max(0.05, 1.0 + float(m.group(1)) / 100.0)
    return max(-10, min(10, round(10 * math.log(speed) / math.log(3))))


def _locale(lcid_text: str) -> str:
    """'409' or '409;9' (hex language ids) -> 'en-US'; '' when unknown."""
    try:
        name = locale.windows_locale.get(int(str(lcid_text).split(";")[0], 16), "")
    except ValueError:
        name = ""
    return name.replace("_", "-")


class SapiTTS(TTSProvider):
    name = "sapi"
    sample_rate = RATE

    def __init__(self):
        self._pool_: ThreadPoolExecutor | None = None
        self._voice = None                 # SpVoice: only touched on the worker thread
        self._voice_id: str | None = None  # the token set on it
        self._fmt = None
        self._disabled = ""

    # ------------------------------------------------------------------ status
    def available(self) -> bool:
        if self._disabled or sys.platform != "win32":
            return False
        import importlib.util
        return importlib.util.find_spec("comtypes") is not None

    @property
    def unavailable_reason(self) -> str:
        if sys.platform != "win32":
            return "The Windows voices need Windows."
        return self._disabled

    def reset(self) -> None:
        self._disabled = ""

    async def close(self) -> None:
        pool, self._pool_ = self._pool_, None
        if pool is not None:
            done = asyncio.wrap_future(pool.submit(self._com_down))
            pool.shutdown(wait=False)
            try:
                await asyncio.wait_for(done, 3)
            except Exception:
                pass

    # ------------------------------------------------------------------ COM, on the worker thread
    def _pool(self) -> ThreadPoolExecutor:
        if self._pool_ is None:
            self._pool_ = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sapi", initializer=self._com_up)
        return self._pool_

    @staticmethod
    def _com_up() -> None:
        import comtypes
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
        except OSError:                    # this thread already has COM in another mode: use it as it is
            pass

    def _com_down(self) -> None:
        self._voice = self._fmt = self._voice_id = None
        try:
            import comtypes
            comtypes.CoUninitialize()
        except Exception:
            pass

    def _sp(self):
        if self._voice is None:
            import comtypes.client
            try:
                self._voice = comtypes.client.CreateObject("SAPI.SpVoice")
                self._fmt = comtypes.client.CreateObject("SAPI.SpAudioFormat")
                self._fmt.Type = SAFT22kHz16BitMono
            except Exception as e:
                log.warning("the Windows voice failed to start: %s: %s", type(e).__name__, e)
                self._voice = None
                self._disabled = "The Windows voice couldn't start."
                raise TTSError(self._disabled, "config") from e
        return self._voice

    def _speak(self, text: str, voice_id: str, rate: int) -> bytes:
        import comtypes.client
        v = self._sp()
        try:
            if (voice_id or "") != (self._voice_id or ""):
                if voice_id:
                    toks = v.GetVoices()
                    tok = next((toks.Item(i) for i in range(toks.Count) if toks.Item(i).Id == voice_id), None)
                    if tok is None:
                        log.warning("the Windows voice %r isn't installed; using the default", voice_id)
                    else:
                        v.Voice = tok
                self._voice_id = voice_id
            v.Rate = rate
            stream = comtypes.client.CreateObject("SAPI.SpMemoryStream")
            stream.Format = self._fmt
            v.AudioOutputStream = stream
            v.Speak(text, SVSF_IS_NOT_XML)
            return bytes(stream.GetData())
        except TTSError:
            raise
        except Exception as e:
            log.warning("the Windows voice failed on a sentence: %s: %s", type(e).__name__, e)
            raise TTSError("The Windows voice stopped working on a sentence.", "other") from e

    def _voices(self) -> list[dict]:
        v = self._sp()
        toks = v.GetVoices()
        out = []
        for i in range(toks.Count):
            t = toks.Item(i)
            try:
                lang = t.GetAttribute("Language") or ""
                gender = (t.GetAttribute("Gender") or "").lower()
            except Exception:
                lang, gender = "", ""
            out.append({"id": t.Id, "name": t.GetDescription(), "locale": _locale(lang), "gender": gender,
                        "styles": [], "provider": "sapi"})
        return out

    # ------------------------------------------------------------------ the provider contract
    async def synthesize_stream(self, text: str, voice: str, opts: TTSOptions) -> AsyncIterator[bytes]:
        if not self.available():
            raise TTSError(self.unavailable_reason or "The Windows voices aren't available.", "config")
        text = (text or "").strip()
        if not text:
            return
        pcm = await asyncio.get_running_loop().run_in_executor(self._pool(), self._speak, text, voice or "",
                                                               sapi_rate(opts.rate))
        step = int(RATE * CHUNK_SECONDS) * 2
        for i in range(0, len(pcm), step):
            yield pcm[i:i + step]

    async def list_voices(self, refresh: bool = False) -> list[dict]:
        if not self.available():
            raise TTSError(self.unavailable_reason or "The Windows voices aren't available.", "config")
        try:
            return await asyncio.get_running_loop().run_in_executor(self._pool(), self._voices)
        except TTSError:
            raise
        except Exception as e:
            log.warning("listing the Windows voices failed: %s: %s", type(e).__name__, e)
            raise TTSError("The Windows voices couldn't be listed.", "other") from e
