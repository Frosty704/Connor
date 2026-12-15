"""Azure Neural TTS with streamed raw PCM (playback starts before synthesis ends)."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import AsyncIterator
from xml.sax.saxutils import escape

from .. import paths
from . import azure_common
from .tts_base import TTSError, TTSOptions, TTSProvider

log = logging.getLogger(__name__)

VOICE_CACHE_TTL = 24 * 3600
_PROSODY_RE = re.compile(r"^(?:[+-]?\d{1,3}(?:\.\d+)?(?:%|st|Hz)?|x-slow|slow|medium|fast|x-fast|"
                         r"x-low|low|high|x-high|default)$")
_STYLE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,40}$")


def build_ssml(text: str, voice: str, opts: TTSOptions) -> str:
    lang = "-".join(voice.split("-")[:2]) if voice.count("-") >= 2 else "en-US"
    body = escape(text, {'"': "&quot;", "'": "&apos;"})
    rate = opts.rate if opts.rate and _PROSODY_RE.match(opts.rate) else "+0%"
    pitch = opts.pitch if opts.pitch and _PROSODY_RE.match(opts.pitch) else "+0%"
    if rate not in ("+0%", "0%", "default") or pitch not in ("+0%", "0%", "default"):
        body = f'<prosody rate="{rate}" pitch="{pitch}">{body}</prosody>'
    if opts.style and _STYLE_RE.match(opts.style):
        body = f'<mstts:express-as style="{opts.style}">{body}</mstts:express-as>'
    return ('<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" '
            'xmlns:mstts="https://www.w3.org/2001/mstts" '
            f'xml:lang="{lang}"><voice name="{escape(voice, {chr(34): "&quot;"})}">{body}</voice></speak>')


class AzureTTS(TTSProvider):
    name = "azure"
    sample_rate = 24000

    def __init__(self, cache_path: Path | None = None):
        self.cache_path = cache_path or (paths.CACHE / "azure_voices.json")
        self._synth = None
        self._conn = None
        self._lock = asyncio.Lock()
        self._current: tuple[asyncio.AbstractEventLoop, asyncio.Queue] | None = None
        self._disabled: str = ""

    # ------------------------------------------------------------------ status
    def available(self) -> bool:
        return azure_common.have_creds() and not self._disabled

    @property
    def unavailable_reason(self) -> str:
        if not azure_common.have_creds():
            return azure_common.NO_KEY_MSG
        return self._disabled

    def reset(self) -> None:
        self._synth = None
        self._conn = None
        self._disabled = ""

    # ------------------------------------------------------------------ synth
    def _get_synth(self):
        if self._synth is not None:
            return self._synth
        import azure.cognitiveservices.speech as speechsdk
        cfg = azure_common.speech_config()
        cfg.set_speech_synthesis_output_format(
            speechsdk.SpeechSynthesisOutputFormat.Raw24Khz16BitMonoPcm)
        synth = speechsdk.SpeechSynthesizer(speech_config=cfg, audio_config=None)

        def on_chunk(evt):
            cur = self._current
            data = evt.result.audio_data
            if cur and data:
                cur[0].call_soon_threadsafe(cur[1].put_nowait, bytes(data))

        synth.synthesizing.connect(on_chunk)
        try:   # pre-open the websocket so the first sentence doesn't pay the handshake
            self._conn = speechsdk.Connection.from_speech_synthesizer(synth)
            self._conn.open(True)
        except Exception as e:
            log.debug("azure tts pre-connect failed: %s", e)
        self._synth = synth
        return synth

    async def warmup(self) -> None:
        if self.available():
            try:
                await asyncio.get_running_loop().run_in_executor(None, self._get_synth)
            except Exception as e:
                log.info("azure tts warmup failed: %s", e)

    async def synthesize_stream(self, text: str, voice: str, opts: TTSOptions) -> AsyncIterator[bytes]:
        if not azure_common.have_creds():
            raise TTSError(azure_common.NO_KEY_MSG, "config")
        import azure.cognitiveservices.speech as speechsdk
        loop = asyncio.get_running_loop()
        ssml = build_ssml(text, voice, opts)
        async with self._lock:
            synth = await loop.run_in_executor(None, self._get_synth)
            q: asyncio.Queue = asyncio.Queue()
            self._current = (loop, q)
            done = object()
            fut = synth.speak_ssml_async(ssml)
            holder: dict = {}

            def wait():
                try:
                    holder["result"] = fut.get()
                finally:
                    loop.call_soon_threadsafe(q.put_nowait, done)

            waiter = loop.run_in_executor(None, wait)
            finished = False
            try:
                while True:
                    item = await q.get()
                    if item is done:
                        break
                    yield item
                finished = True
                res = holder.get("result")
                if res is None or res.reason != speechsdk.ResultReason.SynthesizingAudioCompleted:
                    det = getattr(res, "cancellation_details", None)
                    kind, msg = azure_common.cancellation_kind(det)
                    if kind == "auth":
                        self._disabled = msg
                        self._synth = None
                    raise TTSError(msg, kind)
            finally:
                if not finished:
                    try:
                        synth.stop_speaking_async()
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(asyncio.shield(waiter), 3.0)
                    except Exception:
                        pass
                self._current = None

    # ------------------------------------------------------------------ voices
    def _read_cache(self, max_age: float | None) -> list[dict] | None:
        try:
            d = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if max_age is None or time.time() - d["ts"] < max_age:
                return d["voices"]
        except Exception:
            pass
        return None

    async def list_voices(self, refresh: bool = False) -> list[dict]:
        if not refresh:
            cached = self._read_cache(VOICE_CACHE_TTL)
            if cached is not None:
                return cached
        if not azure_common.have_creds():
            cached = self._read_cache(None)
            if cached is not None:
                return cached
            raise TTSError(azure_common.NO_KEY_MSG, "config")
        import azure.cognitiveservices.speech as speechsdk
        loop = asyncio.get_running_loop()

        def fetch():
            synth = self._get_synth()
            return synth.get_voices_async("").get()

        res = await loop.run_in_executor(None, fetch)
        if res.reason != speechsdk.ResultReason.VoicesListRetrieved:
            msg = getattr(res, "error_details", "") or str(res.reason)
            cached = self._read_cache(None)
            if cached is not None:
                log.warning("azure voice list failed (%s); using stale cache", msg)
                return cached
            raise TTSError(f"Azure voice list failed: {msg}",
                           "auth" if "401" in msg or "auth" in msg.lower() else "network")
        voices = []
        for v in res.voices:
            voices.append({
                "id": v.short_name,
                "name": (v.local_name or v.short_name),
                "locale": v.locale,
                "gender": str(v.gender).split(".")[-1].lower(),
                "styles": [s for s in (v.style_list or []) if s],
                "provider": "azure",
                "type": str(getattr(v, "voice_type", "")).split(".")[-1],
            })
        voices.sort(key=lambda x: (x["locale"], x["id"]))
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps({"ts": time.time(), "voices": voices}), encoding="utf-8")
        return voices
