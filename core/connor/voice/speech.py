"""TTS orchestration: provider policy, streaming replies, ordered synthesis → player.

One worker synthesizes sentences strictly in order and pushes PCM into the player
as it arrives. Synthesis runs faster than real time, so sentence N+1 is being
synthesized while N is still playing (prefetch) and playback is gapless.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Awaitable, Callable

from . import voicepack
from .player import Player
from .textproc import SentenceChunker, split_sentences
from .tts_base import TTSError, TTSOptions, TTSProvider
from .tts_elevenlabs import credit_cost

log = logging.getLogger(__name__)


# ---------------------------------------------------------------- policy
# Who speaks when the one chosen can't, in order; only those that can speak are tried. ElevenLabs hands
# over to Azure first (it was always so), and every cloud voice to the free ones on this PC: Kokoro, then the
# Windows voices, so there is always a voice. A free choice never falls back to a paid one: the two character
# engines (Pocket on the CPU, GPT-SoVITS on the GPU) are free and local, so neither ever hands over to Azure or
# ElevenLabs, and a cloud voice never hands over to a character voice (a neutral voice turning into a character
# mid-conversation would surprise).
FALLBACKS: dict[str, tuple[str, ...]] = {
    "azure": ("kokoro", "sapi"),
    "elevenlabs": ("azure", "kokoro", "sapi"),
    "gptsovits": ("pocket", "kokoro", "sapi"),
    "pocket": ("kokoro", "sapi"),
    "kokoro": ("sapi",),
    "sapi": ("kokoro",),
}
NAMES = {"azure": "Azure", "elevenlabs": "ElevenLabs", "kokoro": "Kokoro", "sapi": "Windows", "pocket": "Pocket",
         "gptsovits": "GPT-SoVITS"}


def first_available(provider: str, avail: dict[str, bool], skip: set[str] | frozenset = frozenset()) -> str | None:
    """The first provider after `provider` in its fallback order that can speak."""
    return next((p for p in FALLBACKS.get(provider, ("kokoro", "sapi")) if avail.get(p) and p not in skip), None)


def choose_provider(tts: Any, avail: dict[str, bool], reply_chars: int | None = None,
                    el_remaining: float | None = None) -> tuple[str | None, str]:
    """Pure provider decision. `tts` is the settings.tts section.

    Returns (provider name or None for text-only, reason)."""
    az = avail.get("azure", False)
    el = avail.get("elevenlabs", False)
    chosen = tts.provider
    later = first_available(chosen, avail)      # what speaks when the chosen one can't
    if chosen == "elevenlabs":
        if not el:
            return later, "elevenlabs unavailable"
        if reply_chars is not None:
            if tts.elevenlabs_max_chars and reply_chars > tts.elevenlabs_max_chars and az:
                return "azure", "long reply (elevenlabs_max_chars)"
            if el_remaining is not None and credit_cost("x" * reply_chars, tts.elevenlabs_model) > el_remaining:
                if later:
                    return later, "elevenlabs quota too low for reply"
        return "elevenlabs", ""
    if avail.get(chosen, False):
        return chosen, ""
    return later, f"{chosen} unavailable"


@dataclass
class ReplyState:
    turn_id: str | None
    gen: int
    provider: str | None = None        # decided provider for the whole reply
    decided: bool = False
    forced: str | None = None          # set when the worker falls back mid-reply
    voice_announced: bool = False
    items_pending: int = 0
    closed: bool = False
    chars: int = 0                     # non-blank characters of the sentences queued so far


@dataclass
class SpeechItem:
    text: str
    reply: ReplyState
    provider: str | None
    voice: str = ""
    opts: TTSOptions = field(default_factory=TTSOptions)
    allow_fallback: bool = True
    offset: int | None = None          # non-blank characters of the reply before this sentence (None: not part of a reply)


class Reply:
    """Streaming TTS sink for one assistant answer (see protocol.md `voice.open_reply`)."""

    def __init__(self, engine: "SpeechEngine", turn_id: str | None):
        self.engine = engine
        self.state = ReplyState(turn_id, engine.gen)
        self._chunker = SentenceChunker()
        self._pending: list[str] = []     # held while deciding (short_only buffering)
        self._chars = 0
        self.text = ""

    @property
    def cancelled(self) -> bool:
        return self.state.gen != self.engine.gen

    def feed(self, delta: str) -> None:
        if not delta or self.cancelled or self.state.closed:
            return
        self.text += delta
        for s in self._chunker.feed(delta):
            self._route(s, final=False)

    async def close(self) -> None:
        if self.state.closed:
            return
        if not self.cancelled:
            for s in self._chunker.flush():
                self._route(s, final=False)
            self._decide(final=True)
            self._flush_pending()
        self.state.closed = True
        self.engine._maybe_reply_done(self.state)

    def _route(self, sentence: str, final: bool) -> None:
        self._pending.append(sentence)
        self._chars += len(sentence)
        self._decide(final)
        self._flush_pending()

    def _decide(self, final: bool) -> None:
        st = self.state
        if st.decided:
            return
        tts = self.engine.settings().tts
        if not tts.enabled:
            st.decided, st.provider = True, None
            return
        buffering = tts.provider == "elevenlabs" and tts.elevenlabs_max_chars \
            and self.engine.available().get("elevenlabs")
        if buffering and not final and self._chars <= tts.elevenlabs_max_chars:
            return                      # keep buffering: no mid-reply voice switching
        known = self._chars if (final or buffering) else None
        st.provider, reason = self.engine.decide(known)
        st.decided = True
        if reason:
            log.info("reply %s -> %s (%s)", st.turn_id, st.provider, reason)

    def _flush_pending(self) -> None:
        if not self.state.decided:
            return
        items, self._pending = self._pending, []
        for s in items:
            self.engine.enqueue_text(s, self.state)


class SpeechEngine:
    def __init__(self, providers: dict[str, TTSProvider], player: Player,
                 settings: Callable[[], Any],
                 notify: Callable[[str, str, str], Awaitable[None]] | None = None,
                 on_voice: Callable[[str, str], Awaitable[None]] | None = None,
                 on_speaking: Callable[[bool], Awaitable[None]] | None = None,
                 on_provider_used: Callable[[str], Awaitable[None]] | None = None,
                 on_sentence: Callable[[str | None, int], None] | None = None):
        self.providers = providers
        self.player = player
        self.settings = settings
        self._notify = notify
        self._on_voice = on_voice
        self._on_speaking = on_speaking
        self._on_sentence = on_sentence      # (turn_id, offset): a sentence of a reply starts playing; audio thread
        self._on_provider_used = on_provider_used
        self.gen = 0
        self._queue: asyncio.Queue[SpeechItem] = asyncio.Queue()
        self._worker: asyncio.Task | None = None
        self._current: asyncio.Task | None = None
        self._busy = False
        self._speaking = False
        self._notified: set[str] = set()
        self._last_voice: tuple[str, str] | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        # (estimated time the sentence finishes playing, text) - for the transcript echo filter
        self._spoken: deque[tuple[float, str]] = deque(maxlen=64)
        player.on_drain = self._on_player_drain

    def recent_spoken(self, within_s: float = 10.0) -> list[str]:
        """Sentences Connor played (or was playing) during the last `within_s` seconds."""
        lo = time.monotonic() - within_s
        return [t for end, t in list(self._spoken) if end >= lo]

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self._worker = asyncio.create_task(self._run(), name="tts-worker")

    async def stop(self) -> None:
        self.stop_now()
        if self._worker:
            self._worker.cancel()
            try:
                await self._worker
            except (asyncio.CancelledError, Exception):
                pass

    def reset_notices(self) -> None:
        self._notified.clear()

    # ------------------------------------------------------------------ policy
    def available(self) -> dict[str, bool]:
        tts = self.settings().tts
        out = {}
        for name, p in self.providers.items():
            ok = p.available()
            if name == "elevenlabs" and not tts.elevenlabs_voice_id:
                ok = False
            if name == "azure" and not tts.azure_voice:
                ok = False
            if ok and name == "pocket":         # installed is the engine's word; the chosen voice has to be there and pass its checks
                ok = not voicepack.unusable_reason(tts.pocket_voice, "pocket")
            if ok and name == "gptsovits":
                ok = not voicepack.unusable_reason(tts.gptsovits_voice, "gptsovits")
            out[name] = ok
        return out

    def el_remaining(self) -> float | None:
        p = self.providers.get("elevenlabs")
        return p.remaining_credits() if p is not None and hasattr(p, "remaining_credits") else None

    def decide(self, reply_chars: int | None) -> tuple[str | None, str]:
        return choose_provider(self.settings().tts, self.available(), reply_chars, self.el_remaining())

    @property
    def any_available(self) -> bool:
        return any(self.available().values())

    # ------------------------------------------------------------------ public
    @property
    def speaking(self) -> bool:
        return self._busy or not self._queue.empty() or self.player.busy

    def open_reply(self, turn_id: str | None) -> Reply:
        return Reply(self, turn_id)

    async def say(self, text: str) -> Reply:
        r = self.open_reply(None)
        r.feed(text)
        await r.close()
        return r

    async def preview(self, provider: str, voice: str, text: str, style: str = "") -> None:
        """Speak with an explicit provider/voice (no policy, no fallback). Interrupts speech."""
        self.stop_now()
        st = ReplyState(None, self.gen, provider=provider, decided=True)
        tts = self.settings().tts
        for s in split_sentences(text):
            opts = TTSOptions(style=style, rate=tts.rate, pitch=tts.pitch, model=tts.elevenlabs_model)
            self._put(SpeechItem(s, st, provider, voice, opts, allow_fallback=False))
        st.closed = True

    def stop_now(self) -> bool:
        """Barge-in: invalidate queued/streaming speech and silence the player. Sync."""
        self.gen += 1
        dropped = self.player.clear()
        while True:
            try:
                self._queue.get_nowait()
                dropped = True
            except asyncio.QueueEmpty:
                break
        cur = self._current
        if cur is not None and not cur.done():
            cur.cancel()
            dropped = True
        self._update_speaking()
        return dropped

    # ------------------------------------------------------------------ internals
    def _put(self, item: SpeechItem) -> None:
        item.reply.items_pending += 1
        self._queue.put_nowait(item)
        self._update_speaking()

    def enqueue_text(self, text: str, st: ReplyState) -> None:
        if st.gen != self.gen or st.provider is None:
            return
        item = SpeechItem(text, st, st.provider, offset=st.chars)
        st.chars += sum(1 for c in text if not c.isspace())
        self._put(item)

    def _maybe_reply_done(self, st: ReplyState) -> None:
        if st.closed and st.items_pending <= 0:
            self._update_speaking()

    @staticmethod
    def _voice_for(prov: str | None, tts: Any) -> tuple[str, TTSOptions]:
        """The voice and options settings.tts names for one provider."""
        if prov == "elevenlabs":
            return tts.elevenlabs_voice_id, TTSOptions(model=tts.elevenlabs_model)
        if prov == "kokoro":
            return tts.kokoro_voice, TTSOptions(rate=tts.rate)
        if prov == "sapi":
            return tts.sapi_voice, TTSOptions(rate=tts.rate)
        if prov == "pocket":                    # no rate or pitch: the library has no speed control
            return tts.pocket_voice or voicepack.DEFAULT_POCKET_VOICE, TTSOptions()
        if prov == "gptsovits":
            return tts.gptsovits_voice, TTSOptions()
        return tts.azure_voice, TTSOptions(style=tts.azure_style, rate=tts.rate, pitch=tts.pitch)

    def _resolve(self, item: SpeechItem) -> tuple[str | None, str, TTSOptions]:
        prov = item.reply.forced or item.provider
        if item.voice:
            return prov, item.voice, item.opts
        voice, opts = self._voice_for(prov, self.settings().tts)
        return prov, voice, opts

    async def notify_once(self, key: str, title: str, text: str, level: str = "warn") -> None:
        if key in self._notified:
            return
        self._notified.add(key)
        log.warning("%s: %s", title, text)
        if self._notify:
            try:
                await self._notify(title, text, level)
            except Exception:
                log.exception("notify failed")

    async def _run(self) -> None:
        while True:
            item = await self._queue.get()
            if item.reply.gen != self.gen:
                item.reply.items_pending -= 1
                continue
            self._busy = True
            self._update_speaking()
            self._current = asyncio.create_task(self._speak_item(item))
            try:
                await self._current
            except asyncio.CancelledError:
                if self._worker is not None and self._worker.cancelling():
                    raise
            except Exception:
                log.exception("tts item failed")
            finally:
                self._current = None
                item.reply.items_pending -= 1
                self._busy = False
                self._update_speaking()
                if self._queue.empty() and self._on_provider_used and self._last_used:
                    used, self._last_used = self._last_used, None
                    asyncio.create_task(self._on_provider_used(used))

    _last_used: str | None = None

    async def _speak_item(self, item: SpeechItem) -> None:
        prov_name, voice, opts = self._resolve(item)
        tried: set[str] = set()
        while prov_name:
            tried.add(prov_name)
            provider = self.providers.get(prov_name)
            produced = 0
            try:
                if provider is None or not provider.available():
                    reason = provider.unavailable_reason if provider else "unknown provider"
                    raise TTSError(reason or f"{prov_name} unavailable", "config")
                if self.player._backend is None:
                    await asyncio.get_running_loop().run_in_executor(None, self.player._ensure)
                announced = marked = False
                async for chunk in provider.synthesize_stream(item.text, voice, opts):
                    if item.reply.gen != self.gen:
                        return
                    if not announced:
                        announced = True
                        await self._announce(prov_name, voice)
                    if not marked and item.offset is not None and self._on_sentence is not None:
                        marked = True        # the player says when the first sample of it reaches the device
                        self.player.mark(partial(self._on_sentence, item.reply.turn_id, item.offset))
                    if not self.player.enqueue(chunk, provider.sample_rate):
                        await self.notify_once("no-output", "No audio output",
                                               self.player.error or "audio output unavailable", "error")
                        return
                    if not produced:   # remember it as soon as it becomes audible (echo filter)
                        self._spoken.append((time.monotonic() + self.player.queued_seconds
                                             + len(item.text) * 0.08, item.text))
                    produced += len(chunk)
                self._last_used = prov_name
                return
            except asyncio.CancelledError:
                raise
            except TTSError as e:
                log.warning("tts %s failed (%s): %s", prov_name, e.kind, e)
                nxt = (first_available(prov_name, self.available(), tried)
                       if item.allow_fallback and produced == 0 else None)
                if nxt:         # the rest of the reply goes to the same one: no voice switching mid-reply
                    item.reply.forced = nxt
                    key = "el-fallback" if (prov_name, nxt) == ("elevenlabs", "azure") else f"fallback-{prov_name}"
                    await self.notify_once(key, f"{NAMES.get(prov_name, prov_name)} unavailable - "
                                                f"using {NAMES.get(nxt, nxt)} voice", str(e))
                    prov_name = nxt
                    voice, opts = self._voice_for(nxt, self.settings().tts)
                    continue
                if e.kind in ("auth", "quota", "config"):
                    await self.notify_once(f"tts-dead-{prov_name}", "Speech output unavailable",
                                           f"{e} - replies will be text-only.", "error")
                elif not item.allow_fallback:
                    await self.notify_once(f"preview-{prov_name}-{e.kind}", "Voice preview failed", str(e))
                return

    async def _announce(self, provider: str, voice: str) -> None:
        if self._last_voice != (provider, voice):
            self._last_voice = (provider, voice)
            if self._on_voice:
                await self._on_voice(provider, voice)

    def _on_player_drain(self) -> None:  # audio thread
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._update_speaking)

    def _update_speaking(self) -> None:
        now = self.speaking
        if now != self._speaking:
            self._speaking = now
            if self._on_speaking and self.loop is not None:
                self.loop.create_task(self._on_speaking(now))
