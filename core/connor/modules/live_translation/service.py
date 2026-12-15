"""Service "live_translation": the shared live-translation session + its hub commands, and the
VR subtitle controller.

* `translation` (session.LiveTranslation) - one session for every entry point (module section
  buttons, the start/stop_translation tools, VR). `modules.live_translation.engine` picks the
  interpreter: Azure (interpreter.py) or local recognition plus a shared translator
  (local_interpreter.py, core.services["translate"]). They are built from the core voice
  service's public pieces: Azure credentials (voice/azure_common.py), the profanity setting, the
  recognizer vocabulary (VoiceService.vocab_words) and the shared "Listen to" capture
  (voice/listen.py).
* `subs` (SubtitleController) - follows `interpreter.*` events and draws the subtitle bar
  through the VR core's overlay API (`vr.subtitle_show / subtitle_hide`), throttled to ~8/s.

Hub commands: interpreter.start {to_lang, from_lang?, origin?}, interpreter.stop, interpreter.status. Events: interpreter.state / .subtitle / .stopped (session.py).
"""
from __future__ import annotations

import asyncio
import logging
import time

from ...translate import TRANSLATORS
from ...voice import azure_common
from .session import LiveTranslation
from .subtitles import SubtitleThrottle, layout, overlay_width_m

log = logging.getLogger(__name__)

WHISPER_INSTEAD = "Parakeet hears English only, or isn't available, so Whisper does the listening for this translation."
NOT_READY = {"azure": "Needs Azure Speech", "gemma": "Needs Gemma 4", "translategemma": "Needs TranslateGemma",
             "whisper_claude": "Needs an API key"}


class SubtitleController:
    """Live subtitles in VR (moved here from the VR service; VR only exposes the overlay)."""

    def __init__(self, core, settings, is_running=None) -> None:
        self.core = core
        self.hub = core.hub
        self._settings = settings                     # () -> LiveTranslationSettings
        self._is_running = is_running                 # () -> bool | None (fallback stop detection)
        self._subs = SubtitleThrottle(max_rate=8.0)
        self._interp: dict = {"running": None}
        self._timer = None
        self._seq = 0
        self._watch: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self.renders = 0

    @property
    def vr(self):
        v = self.core.services.get("vr")
        return v if v is not None and hasattr(v, "subtitle_show") else None

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    def close(self) -> None:
        self.stop_subs()
        for t in list(self._tasks):
            t.cancel()

    # ------------------------------------------------------------------ hub events (loop thread)
    def on_event(self, type: str, data: dict) -> None:
        if type == "interpreter.state":
            d = data or {}
            running = bool(d.get("running"))
            self._interp = {"running": running, "session_id": d.get("session_id"),
                            "from_lang": d.get("from_lang"), "to_lang": d.get("to_lang")}
            if not running:
                self.stop_subs()
        elif type == "interpreter.stopped":
            self.stop_subs()
        elif type == "interpreter.subtitle":
            vr = self.vr
            if vr is not None and vr.connected:
                self._on_subtitle(data or {})

    def settings_changed(self) -> None:
        if not self._settings().vr_subtitles:
            self.stop_subs()

    def _on_subtitle(self, d: dict) -> None:
        if not self._settings().vr_subtitles or self.hub.loop is None:
            return
        st = self._interp
        sid = d.get("session_id")
        if st.get("session_id") and sid and sid != st["session_id"]:
            return                                    # a subtitle from an older session
        if st.get("running") is False and (sid is None or sid == st.get("session_id")):
            return                                    # late subtitle after the stop
        state = {"original": str(d.get("original") or ""), "translated": str(d.get("translated") or ""),
                 "final": d.get("final") is not False,
                 "from_lang": d.get("from_lang") or st.get("from_lang"),
                 "to_lang": d.get("to_lang") or st.get("to_lang")}
        if not state["original"] and not state["translated"]:
            return
        self._subs.offer(state, time.monotonic())
        self._schedule()
        if self._watch is None or self._watch.done():
            self._watch = self._spawn(self._watch_interpreter())

    def _schedule(self) -> None:
        if self._timer is not None:
            return
        due = self._subs.next_due(time.monotonic())
        if due is None:
            return
        self._timer = self.hub.loop.call_later(due, self._flush)

    def _flush(self) -> None:
        self._timer = None
        st = self._subs.take(time.monotonic())
        if st is not None:
            self._seq += 1
            self._spawn(self._render(st, self._seq))
        self._schedule()

    async def _render(self, st: dict, seq: int) -> None:
        s = self._settings()
        try:
            img = await asyncio.to_thread(layout, st["original"], st["translated"], st["final"],
                                          st.get("from_lang"), st.get("to_lang"), s.vr_subtitle_size)
        except Exception:
            log.exception("subtitle render failed")
            return
        vr = self.vr
        if seq != self._seq or vr is None or not vr.connected:
            return                                    # superseded or stopped meanwhile
        if vr.subtitle_show(img, overlay_width_m(s.vr_subtitle_size), float(s.vr_subtitle_distance_m)):
            self.renders += 1

    def stop_subs(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._subs.reset()
        self._seq += 1
        vr = self.vr
        if vr is not None and vr.connected:
            vr.subtitle_hide()

    async def _watch_interpreter(self) -> None:
        """Fallback stop detection for emitters without `interpreter.state`."""
        while True:
            await asyncio.sleep(1.0)
            if self._interp.get("running") is not None:
                return                                # state events exist: they handle stopping
            if self._is_running is not None and not self._is_running():
                self.stop_subs()
                return


class TranslationService:
    name = "live_translation"

    def __init__(self, core) -> None:
        self.core = core
        self.hub = core.hub
        self.translation = LiveTranslation(
            self.hub, make_interpreter=self._make_interpreter, resolve_target=self._target,
            backend_ready=self.backend_ready, engine=self.engine,
            notify=lambda title, text: self.hub.notify(title, text, level="error"))
        self.subs = SubtitleController(core, self.cfg, is_running=lambda: self.translation.running)
        self._phrase_task: asyncio.Task | None = None

    def cfg(self):
        return self.core.settings.s.modules.section("live_translation")

    def engine(self) -> str:
        return self.cfg().engine

    def backend_ready(self) -> tuple[bool, str]:
        """Can the selected engine start right now? If not, the reason for the user. Cheap."""
        engine = self.engine()
        if engine == "azure":
            return (True, "") if azure_common.have_creds() else (False, azure_common.NO_KEY_MSG)
        tr = self.core.services.get("translate")
        if tr is None:
            return False, "Translation isn't available."
        return tr.ready(TRANSLATORS[engine])

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        hub = self.hub
        hub.on_event(self.subs.on_event)
        self.core.settings.on_change(self._on_settings)

        @hub.command("interpreter.start")
        async def _start(data, client):
            data = data or {}
            return await self.translation.start(
                to_lang=data.get("to_lang") or "en", from_lang=data.get("from_lang") or "auto",
                origin=data.get("origin") or "ui")

        @hub.command("interpreter.stop")
        async def _stop(data, client):
            return await self.translation.stop("user")

        @hub.command("interpreter.status")
        def _status(data, client):
            return self.translation.status()

    async def stop(self) -> None:
        self.hub.off_event(self.subs.on_event)
        self.core.settings.off_change(self._on_settings)
        if self.translation.running:
            await self.translation.stop("shutdown")
        self.subs.close()

    # ------------------------------------------------------------------ interpreter plumbing
    def _voice(self):
        return self.core.services.get("voice")

    def _make_interpreter(self, on_subtitle, on_error):
        s = self.core.settings.s
        voice = self._voice()
        phrases = voice.vocab_words() if voice is not None and hasattr(voice, "vocab_words") else []
        engine = self.engine()
        if engine == "azure":
            from .interpreter import Interpreter
            return Interpreter(on_subtitle, on_error, phrases=phrases, profanity=s.stt.profanity)
        from .local_interpreter import LocalInterpreter
        return LocalInterpreter(on_subtitle, on_error, make_stt=self._stt_for,
                                translator=self.core.services["translate"].lease(TRANSLATORS[engine]),
                                phrases=phrases, auto_languages=self.cfg().auto_languages)

    def _stt_for(self, language: str):
        """Worker thread. Parakeet only takes English that's known to be English."""
        from ...voice.local_stt import open_stt
        stt = open_stt(self.core, language=language)
        if self.core.settings.s.stt.engine in ("parakeet", "parakeet_gpu") and stt.id == "whisper":
            self.hub.run_coro_threadsafe(self.hub.notify("Live translation", WHISPER_INSTEAD, level="info", silent=True))
        return stt

    async def _target(self):
        """The shared "Listen to" device (Automatic = the playback device carrying audio, found by
        a deadlined probe). -> (target, auto, note)"""
        from ...voice import listen
        target, auto, active = await listen.resolve_target(self.core.settings.s)
        note = f"Automatic: listening to '{target[1]}' (it is playing audio)." if auto and active else ""
        return target, auto, note

    def _on_settings(self, new, changed: set[str]) -> None:
        if "modules" in changed:
            loop = self.hub.loop
            if loop is not None:
                loop.call_soon_threadsafe(self.subs.settings_changed)
        if changed & {"stt", "general", "modules"} and self.translation.interp is not None:
            self._refresh_phrases()

    def _refresh_phrases(self) -> None:
        voice = self._voice()
        loop = self.hub.loop
        if voice is None or loop is None:
            return
        words = voice.vocab_words()
        loop.call_soon_threadsafe(lambda: loop.run_in_executor(None, self.translation.update_phrases, words))
