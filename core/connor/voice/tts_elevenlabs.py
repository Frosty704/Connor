"""ElevenLabs TTS over the HTTP streaming endpoint (MP3 → PCM with miniaudio).

Free tier: MP3 only, <= 2,500 chars/request, ~10k credits/month
(Flash/Turbo models cost 0.5 credit per character)."""
from __future__ import annotations

import asyncio
import logging
import queue
import threading
import time
from typing import AsyncIterator, Callable

import aiohttp

from .. import secrets
from .tts_base import TTSError, TTSOptions, TTSProvider

log = logging.getLogger(__name__)

BASE = "https://api.elevenlabs.io"
OUTPUT_FORMAT = "mp3_44100_128"
MAX_CHARS = 2500
DEFAULT_MODEL = "eleven_flash_v2_5"
NO_KEY_MSG = "ElevenLabs API key not set (Settings > Keys)"


def credit_cost(text: str, model: str) -> float:
    m = (model or "").lower()
    return len(text) * (0.5 if ("flash" in m or "turbo" in m) else 1.0)


FREE_TIER_CREDITS = 10_000


class LocalUsage:
    """Credits spent this calendar month, counted locally. Used for the quota meter
    when the API key lacks the `user_read` permission (restricted keys)."""

    def __init__(self):
        from .. import paths
        self.path = paths.CACHE / "elevenlabs_usage.json"

    @staticmethod
    def _month() -> str:
        return time.strftime("%Y-%m")

    def _load(self) -> dict:
        import json
        try:
            d = json.loads(self.path.read_text())
            if d.get("month") == self._month():
                return d
        except Exception:
            pass
        return {"month": self._month(), "credits": 0.0}

    def add(self, credits: float) -> None:
        import json
        d = self._load()
        d["credits"] = float(d.get("credits", 0.0)) + credits
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(d))
        except OSError:
            log.debug("could not persist elevenlabs usage", exc_info=True)

    def used(self) -> float:
        return float(self._load().get("credits", 0.0))

    @staticmethod
    def next_reset() -> float:
        import datetime as dt
        now = dt.datetime.now()
        first = (now.replace(day=1) + dt.timedelta(days=32)).replace(day=1, hour=0, minute=0, second=0,
                                                                       microsecond=0)
        return first.timestamp()


# ---------------------------------------------------------------- MP3 decoding
class _QueueSource:
    """miniaudio StreamableSource fed from another thread. read() blocks until
    enough bytes arrive (short reads look like EOF to some decoders)."""

    def __init__(self):
        import miniaudio

        class Src(miniaudio.StreamableSource):
            def read(inner, n):  # noqa: N805
                return self._read(n)
        self.src = Src()
        self.q: queue.Queue = queue.Queue()
        self.buf = bytearray()
        self.eof = False

    def feed(self, b: bytes | None) -> None:
        self.q.put(b)

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n and not self.eof:
            item = self.q.get()
            if item is None:
                self.eof = True
            else:
                self.buf += item
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out


class Mp3StreamDecoder:
    """feed(mp3 bytes) / end(); decoded int16 mono PCM chunks arrive on `out` (asyncio.Queue).
    Items: bytes, or an Exception, then None at the end."""

    def __init__(self, loop: asyncio.AbstractEventLoop, sample_rate: int = 44100):
        self.loop = loop
        self.rate = sample_rate
        self.out: asyncio.Queue = asyncio.Queue()
        self._qs = _QueueSource()
        self._raw = bytearray()
        self._cancel = False
        self._produced = 0
        self._t = threading.Thread(target=self._run, name="mp3-decode", daemon=True)
        self._t.start()

    def feed(self, b: bytes) -> None:
        self._raw += b
        self._qs.feed(b)

    def end(self) -> None:
        self._qs.feed(None)

    def cancel(self) -> None:
        self._cancel = True
        self._qs.feed(None)

    def _put(self, item) -> None:
        self.loop.call_soon_threadsafe(self.out.put_nowait, item)

    def _run(self) -> None:
        import miniaudio
        try:
            gen = miniaudio.stream_any(self._qs.src, source_format=miniaudio.FileFormat.MP3,
                                       output_format=miniaudio.SampleFormat.SIGNED16,
                                       nchannels=1, sample_rate=self.rate, frames_to_read=4096)
            for frames in gen:
                if self._cancel:
                    break
                b = frames.tobytes()
                if b:
                    self._produced += len(b)
                    self._put(b)
        except Exception as e:
            if not self._cancel and self._produced == 0:
                # streaming decode failed before any output: decode the whole thing at once
                try:
                    while not self._qs.eof:
                        self._qs._read(1 << 20)
                    snd = miniaudio.decode(bytes(self._raw), output_format=miniaudio.SampleFormat.SIGNED16,
                                           nchannels=1, sample_rate=self.rate)
                    self._put(snd.samples.tobytes())
                except Exception as e2:
                    self._put(TTSError(f"MP3 decode failed: {e2}", "other"))
            elif not self._cancel:
                log.warning("mp3 stream decode ended early: %s", e)
        finally:
            self._put(None)


# ---------------------------------------------------------------- provider
class ElevenLabsTTS(TTSProvider):
    name = "elevenlabs"
    sample_rate = 44100

    def __init__(self, session_getter: Callable[[], aiohttp.ClientSession | None] | None = None):
        self._session_getter = session_getter or (lambda: None)
        self._own_session: aiohttp.ClientSession | None = None
        self._disabled = ""
        self._disabled_until = 0.0
        self.quota: dict | None = None      # {used, limit, resets_at}
        self.local_usage = LocalUsage()
        self._warned_perm = False
        self.models: list[dict] = []
        self._voices_cache: tuple[float, list[dict]] | None = None

    # ------------------------------------------------------------------ status
    @staticmethod
    def key() -> str | None:
        return secrets.get("elevenlabs_api_key")

    def available(self) -> bool:
        if not self.key():
            return False
        if self._disabled and (self._disabled_until == 0 or time.time() < self._disabled_until):
            return False
        return True

    @property
    def unavailable_reason(self) -> str:
        if not self.key():
            return NO_KEY_MSG
        return self._disabled if not self.available() else ""

    def disable(self, reason: str, until: float = 0.0) -> None:
        self._disabled, self._disabled_until = reason, until

    def reset(self) -> None:
        self._disabled, self._disabled_until = "", 0.0
        self.quota = None
        self._voices_cache = None

    def remaining_credits(self) -> float | None:
        if not self.quota or self.quota.get("limit") is None:
            return None
        return max(0.0, float(self.quota["limit"]) - float(self.quota.get("used") or 0))

    async def close(self) -> None:
        if self._own_session:
            await self._own_session.close()
            self._own_session = None

    def _session(self) -> aiohttp.ClientSession:
        s = self._session_getter()
        if s is not None and not s.closed:
            return s
        if self._own_session is None or self._own_session.closed:
            self._own_session = aiohttp.ClientSession()
        return self._own_session

    def _headers(self, accept: str = "application/json") -> dict:
        k = self.key()
        if not k:
            raise TTSError(NO_KEY_MSG, "config")
        return {"xi-api-key": k, "Accept": accept}

    @staticmethod
    async def _error(resp: aiohttp.ClientResponse) -> TTSError:
        try:
            body = await resp.json(content_type=None)
            det = body.get("detail", body) if isinstance(body, dict) else body
            status = det.get("status", "") if isinstance(det, dict) else ""
            msg = det.get("message", str(det)) if isinstance(det, dict) else str(det)
        except Exception:
            status, msg = "", (await resp.text())[:300]
        s = resp.status
        if status in ("quota_exceeded", "insufficient_credits") or "quota" in status:
            return TTSError(f"ElevenLabs quota exceeded: {msg}", "quota")
        if s == 401:
            return TTSError(f"ElevenLabs auth failed ({status or s}): {msg}", "auth")
        if s == 402:
            return TTSError(f"ElevenLabs requires a paid plan for this ({status or s}): {msg}", "quota")
        if s == 429:
            return TTSError(f"ElevenLabs rate limited: {msg}", "rate")
        if s in (400, 404, 422):
            return TTSError(f"ElevenLabs request rejected ({status or s}): {msg}", "config")
        return TTSError(f"ElevenLabs HTTP {s}: {msg}", "network" if s >= 500 else "other")

    def _note_error(self, err: TTSError) -> None:
        if err.kind == "quota":
            until = (self.quota or {}).get("resets_at") or (time.time() + 3600)
            self.disable(str(err), float(until))
        elif err.kind == "auth":
            self.disable(str(err))

    # ------------------------------------------------------------------ synth
    async def synthesize_stream(self, text: str, voice: str, opts: TTSOptions) -> AsyncIterator[bytes]:
        if not voice:
            raise TTSError("no ElevenLabs voice selected (settings.tts.elevenlabs_voice_id)", "config")
        model = opts.model or DEFAULT_MODEL
        pieces = _split_for_limit(text, MAX_CHARS)
        for piece in pieces:
            async for chunk in self._stream_one(piece, voice, model):
                yield chunk

    async def _stream_one(self, text: str, voice: str, model: str) -> AsyncIterator[bytes]:
        loop = asyncio.get_running_loop()
        url = f"{BASE}/v1/text-to-speech/{voice}/stream?output_format={OUTPUT_FORMAT}"
        payload = {"text": text, "model_id": model}
        dec: Mp3StreamDecoder | None = None
        feeder: asyncio.Task | None = None
        try:
            try:
                resp_cm = self._session().post(url, json=payload, headers=self._headers("audio/mpeg"),
                                               timeout=aiohttp.ClientTimeout(total=90, sock_connect=10, sock_read=20))
                resp = await resp_cm.__aenter__()
            except aiohttp.ClientError as e:
                raise TTSError(f"ElevenLabs connection failed: {e}", "network") from e
            except asyncio.TimeoutError as e:
                raise TTSError("ElevenLabs connection timed out", "network") from e
            try:
                if resp.status != 200:
                    err = await self._error(resp)
                    self._note_error(err)
                    raise err
                self.local_usage.add(credit_cost(text, model))
                dec = Mp3StreamDecoder(loop, self.sample_rate)

                async def feed():
                    try:
                        async for b in resp.content.iter_chunked(8192):
                            dec.feed(b)
                    finally:
                        dec.end()
                feeder = asyncio.create_task(feed())
                while True:
                    item = await dec.out.get()
                    if item is None:
                        break
                    if isinstance(item, Exception):
                        raise item
                    yield item
                if feeder.done() and feeder.exception():
                    e = feeder.exception()
                    raise TTSError(f"ElevenLabs stream interrupted: {e}", "network")
            finally:
                await resp_cm.__aexit__(None, None, None)
        finally:
            if feeder and not feeder.done():
                feeder.cancel()
            if dec:
                dec.cancel()

    # ------------------------------------------------------------------ account
    async def refresh_quota(self) -> dict | None:
        if not self.key():
            return None
        try:
            async with self._session().get(f"{BASE}/v1/user/subscription", headers=self._headers(),
                                           timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status != 200:
                    err = await self._error(r)
                    if "missing_permissions" in str(err):
                        # Restricted key without user_read: show a local estimate instead.
                        self.quota = {"used": round(self.local_usage.used()), "limit": FREE_TIER_CREDITS,
                                      "resets_at": self.local_usage.next_reset(), "tier": "free (estimated)",
                                      "estimated": True}
                        if not self._warned_perm:
                            self._warned_perm = True
                            log.info("ElevenLabs key lacks user_read; quota meter shows a local estimate. "
                                     "Enable 'User: Read' on the key for exact numbers.")
                        return self.quota
                    if err.kind == "auth":
                        self._note_error(err)
                    log.info("elevenlabs subscription query failed: %s", err)
                    return None
                d = await r.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            log.info("elevenlabs subscription query failed: %s", e)
            return None
        self.quota = {"used": d.get("character_count"), "limit": d.get("character_limit"),
                      "resets_at": d.get("next_character_count_reset_unix"),
                      "tier": d.get("tier")}
        rem = self.remaining_credits()
        if rem is not None and rem <= 0:
            self.disable("ElevenLabs monthly quota used up", float(self.quota.get("resets_at") or 0) or time.time() + 3600)
        elif self._disabled.startswith("ElevenLabs quota") or self._disabled.startswith("ElevenLabs monthly"):
            if rem:
                self.disable("", 0.0)
        return self.quota

    async def list_models(self) -> list[dict]:
        async with self._session().get(f"{BASE}/v1/models", headers=self._headers(),
                                       timeout=aiohttp.ClientTimeout(total=15)) as r:
            if r.status != 200:
                raise await self._error(r)
            data = await r.json()
        self.models = [{"id": m.get("model_id"), "name": m.get("name"),
                        "cost_factor": (m.get("model_rates") or {}).get("character_cost_multiplier"),
                        "languages": [x.get("language_id") for x in m.get("languages") or []]}
                       for m in data if m.get("can_do_text_to_speech", True)]
        return self.models

    async def list_voices(self, refresh: bool = False) -> list[dict]:
        if not self.key():
            raise TTSError(NO_KEY_MSG, "config")
        if not refresh and self._voices_cache and time.time() - self._voices_cache[0] < 3600:
            return self._voices_cache[1]
        raw: list[dict] = []
        try:
            token = None
            for _ in range(5):
                params = {"page_size": "100"}
                if token:
                    params["next_page_token"] = token
                async with self._session().get(f"{BASE}/v2/voices", headers=self._headers(), params=params,
                                               timeout=aiohttp.ClientTimeout(total=15)) as r:
                    if r.status != 200:
                        raise await self._error(r)
                    d = await r.json()
                raw += d.get("voices") or []
                token = d.get("next_page_token")
                if not d.get("has_more") or not token:
                    break
        except TTSError as e:
            if e.kind == "auth":
                self._note_error(e)
                raise
            log.info("GET /v2/voices failed (%s); trying /v1/voices", e)
            async with self._session().get(f"{BASE}/v1/voices", headers=self._headers(),
                                           timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status != 200:
                    raise await self._error(r)
                raw = (await r.json()).get("voices") or []
        voices = []
        for v in raw:
            labels = v.get("labels") or {}
            langs = v.get("verified_languages") or []
            voices.append({
                "id": v.get("voice_id"), "name": v.get("name"),
                "locale": (langs[0].get("locale") if langs and langs[0].get("locale") else labels.get("accent", "")),
                "gender": labels.get("gender", ""), "styles": [],
                "preview_url": v.get("preview_url"), "provider": "elevenlabs",
                "category": v.get("category", ""), "description": labels.get("description") or labels.get("descriptive", ""),
            })
        voices.sort(key=lambda x: (x["category"] != "premade", (x["name"] or "").lower()))
        self._voices_cache = (time.time(), voices)
        return voices

    async def fetch_preview(self, url: str) -> bytes:
        """Download a voice preview MP3 (free; no credits)."""
        async with self._session().get(url, timeout=aiohttp.ClientTimeout(total=20)) as r:
            r.raise_for_status()
            return await r.read()


def _split_for_limit(text: str, limit: int) -> list[str]:
    if len(text) <= limit:
        return [text]
    out, cur = [], ""
    import re
    for sent in re.split(r"(?<=[.!?])\s+", text):
        while len(sent) > limit:
            cut = sent.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            if cur:
                out.append(cur)
                cur = ""
            out.append(sent[:cut])
            sent = sent[cut:].lstrip()
        if len(cur) + len(sent) + 1 > limit:
            out.append(cur)
            cur = sent
        else:
            cur = f"{cur} {sent}".strip()
    if cur:
        out.append(cur)
    return [p for p in out if p.strip()]
