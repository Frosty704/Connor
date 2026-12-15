"""VRChat chatbox output over OSC (service "vrchat", started by the vrchat module).

When `settings.modules.vrchat.chatbox_enabled` is on, Connor's assistant replies (agent
`chat.done`) are written to the user's VRChat chatbox via `/chatbox/input`, with the
typing indicator (`/chatbox/typing`) on while Connor is thinking/generating.

* Long replies scroll: word-based sliding window (see chatbox.chatbox_windows), each
  message held `scroll_hold_s` before the next.
* One playback job at a time; a new question/reply cancels the old scroll.
* Every chatbox message passes the Pacer: >= MIN_INTERVAL_S apart and <= 5 per 5 s (VRChat's limits).
  Typing-indicator packets are deduplicated (only sent on change) and not counted
  against the chatbox message limit.
* chat.error and interrupted replies are never sent.

Live translation (`interpreter.subtitle` with final=true, when `chatbox_translations` is
on): each translated line is queued and played by its own worker through the same pacer.
Lines never cancel each other; if more than TRANSLATION_BACKLOG are waiting, the oldest
are dropped. An assistant reply that is scrolling takes precedence (the worker waits).

The user's own speech (speech.py) has its own queue and goes first: they're talking to someone now.
A scrolling reply and live-translation lines hold still until it's out, then carry on where they
were, so nothing is lost. Order: own speech, Connor's reply, live translation. All three go through
the same pacer.

Hub commands: `vrchat.test {text?}` (works even when disabled, to check OSC),
`vrchat.status`, `vrchat.speech.press {pressed}`. Event: `vrchat.speech`.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from typing import Any, Awaitable, Callable

from .chatbox import MAX_CHARS, MIN_INTERVAL_S, Pacer, chatbox_windows, collapse_text, truncate
from .osc import OscSender, chatbox_input, chatbox_typing
from .speech import ChatboxSpeech

log = logging.getLogger(__name__)

TEST_TEXT = "Connor test: the VRChat chatbox link works."
TRANSLATION_BACKLOG = 3       # translated lines allowed to wait; older ones are dropped
OWN_BACKLOG = 5               # the user's lines allowed to wait; older ones are dropped
_stopping: set[asyncio.Task] = set()      # shutdowns under way (the loop only keeps weak references)


class VRChatService:
    name = "vrchat"

    def __init__(self, core, sender: OscSender | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep, **speech: Any) -> None:
        self.core = core
        self.hub = core.hub
        self.sender = sender or OscSender()
        self._clock = clock
        self._sleep = sleep
        self._pacer = Pacer(min_interval=MIN_INTERVAL_S)
        self._job: asyncio.Task | None = None
        self._remaining = 0                 # chatbox messages not yet sent by the current job
        self._typing_want = False
        self._typing_sent = False
        self.last_sent: dict | None = None
        self.messages_sent = 0
        self._tq: deque[tuple[str, str]] = deque()   # (text, target language code)
        self._tjob: asyncio.Task | None = None
        self.translations_sent = 0
        self.translations_dropped = 0
        self._typing_speech = False
        self._own: deque[tuple[str, str]] = deque()   # the user's speech: (text, tag)
        self._ojob: asyncio.Task | None = None
        self._own_until = 0.0                         # the last line stays up this long before others go
        self.own_dropped = 0
        self.speech = ChatboxSpeech(core, self.send_own, self._speech_typing, **speech)

    # ------------------------------------------------------------------ lifecycle
    @property
    def cfg(self):
        return self.core.settings.s.modules.section("vrchat")

    async def start(self) -> None:
        self.hub.on_event(self._on_event)
        self.hub.command("vrchat.test")(self._cmd_test)
        self.hub.command("vrchat.status")(lambda data, client: self.status)
        self.hub.command("vrchat.speech.press")(self._cmd_press)
        self.core.settings.on_change(self._on_settings)
        await self.speech.start()

    async def stop(self) -> None:
        """Cancelling this only stops the waiting. A module's teardown limits how long it waits for a
        service; half a stop would leave the mic open with nothing left that knows about it."""
        work = asyncio.get_running_loop().create_task(self._shut_down(), name="vrchat-stop")
        _stopping.add(work)
        work.add_done_callback(_stopping.discard)
        await asyncio.shield(work)

    async def _shut_down(self) -> None:
        self.hub.off_event(self._on_event)
        self.core.settings.off_change(self._on_settings)
        try:
            await self.speech.stop()
        finally:
            self._cancel_job()
            self._cancel_translations()
            self._own.clear()
            if self._ojob and not self._ojob.done():
                self._ojob.cancel()
            self._set_typing(False)
            self.sender.close()

    def _on_settings(self, s, changed: set[str]) -> None:
        if not {"modules", "stt"} & changed:        # stt: Silence to end is what ends a chatbox message
            return
        self._on_loop(self.speech.settings_changed)
        if not s.modules.section("vrchat").chatbox_enabled:
            self._on_loop(self._disable)

    def _on_loop(self, fn: Callable[[], Any]) -> None:
        loop = self.hub.loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is not None and running is not loop and loop.is_running():
            loop.call_soon_threadsafe(fn)
        else:
            fn()

    def _disable(self) -> None:
        self._cancel_job()
        self._cancel_translations()
        self._set_typing(False)

    # ------------------------------------------------------------------ status
    @property
    def status(self) -> dict:
        c = self.cfg
        return {
            "enabled": c.chatbox_enabled,
            "host": c.host, "port": c.port,
            "last_sent": self.last_sent,
            "queue": self._remaining,
            "scrolling": bool(self._job and not self._job.done()),
            "typing": self._typing_sent,
            "messages_sent": self.messages_sent,
            "error": self.sender.last_error,
            "translations": {"enabled": c.chatbox_translations, "queued": len(self._tq),
                             "sent": self.translations_sent, "dropped": self.translations_dropped},
            "speech": {**self.speech.status, "queued": len(self._own), "dropped": self.own_dropped},
        }

    # ------------------------------------------------------------------ events
    def _on_event(self, type: str, data: dict) -> None:
        if type == "state":
            self.speech.on_state()
        c = self.cfg
        if not c.chatbox_enabled:
            return
        if type == "interpreter.subtitle":
            if c.chatbox_translations and data.get("final"):
                text = collapse_text(str(data.get("translated") or ""))
                if text:
                    self._enqueue_translation(text, str(data.get("to_lang") or ""))
            return
        if type == "interpreter.stopped":
            self._tq.clear()                 # don't keep sending a stopped session's backlog
            return
        if type == "chat.user":
            self._cancel_job()
            q = collapse_text(data.get("text") or "")
            if c.include_user and q:
                self._start_job([truncate("Q: " + q, MAX_CHARS)], clear_after=0)
            self._set_typing(c.show_typing)
        elif type == "state":
            if data.get("thinking") and c.show_typing:
                self._set_typing(True)
        elif type == "chat.delta":
            if c.show_typing:
                self._set_typing(True)
        elif type == "chat.error":
            self._set_typing(False)
        elif type == "chat.done":
            self._set_typing(False)
            if data.get("interrupted"):
                return
            windows = chatbox_windows(collapse_text(data.get("text") or ""), MAX_CHARS, c.prefix)
            if windows:
                self._start_job(windows, clear_after=c.clear_after_s)

    # ------------------------------------------------------------------ typing
    def _set_typing(self, on: bool) -> None:
        self._typing_want = bool(on)
        self._sync_typing()

    def _speech_typing(self, on: bool) -> None:
        self._typing_speech = bool(on and self.cfg.show_typing)
        self._sync_typing()

    def _sync_typing(self) -> None:
        want = self._typing_want or self._typing_speech
        if want != self._typing_sent:
            c = self.cfg
            self.sender.send(chatbox_typing(want), c.host, c.port)
            self._typing_sent = want

    # ------------------------------------------------------------------ playback
    def _cancel_job(self) -> None:
        if self._job and not self._job.done():
            self._job.cancel()
        self._job = None
        self._remaining = 0

    def _start_job(self, windows: list[str], clear_after: float = 0.0) -> asyncio.Task:
        self._cancel_job()
        self._remaining = len(windows)
        self._job = asyncio.get_running_loop().create_task(self._play(windows, clear_after))
        return self._job

    async def _play(self, windows: list[str], clear_after: float) -> None:
        try:
            for idx, text in enumerate(windows):
                await self._after_own()
                await self._send_chat(text)
                self._remaining = len(windows) - idx - 1
                if self._remaining:
                    await self._sleep(max(0.0, self.cfg.scroll_hold_s))
            if clear_after and clear_after > 0:
                await self._sleep(clear_after)
                await self._after_own()
                await self._send_chat("")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("vrchat chatbox playback failed")
        finally:
            if self._job is asyncio.current_task():
                self._remaining = 0

    # ------------------------------------------------------------------ the user's own speech
    def send_own(self, text: str, tag: str = "") -> None:
        """One thing the user said, already translated if it should be. `tag` ends every message."""
        text = " ".join(text.split())         # speech, not markdown: every character is meant
        if not text:
            return
        self._own.append((text, tag))
        while len(self._own) > OWN_BACKLOG:
            self._own.popleft()
            self.own_dropped += 1
        if self._ojob is None or self._ojob.done():
            self._ojob = asyncio.get_running_loop().create_task(self._play_own())

    async def _play_own(self) -> None:
        try:
            while self._own:
                text, tag = self._own.popleft()
                c = self.cfg
                windows = chatbox_windows(text, MAX_CHARS, suffix=f" {tag}" if tag else "")
                for idx, w in enumerate(windows):
                    if not await self._send_chat(w):
                        self.speech.send_failed()
                    if idx < len(windows) - 1:
                        await self._sleep(max(0.0, c.scroll_hold_s))
                self._own_until = self._clock() + max(0.0, c.scroll_hold_s)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("vrchat speech playback failed")

    async def _after_own(self) -> None:
        """Replies and live-translation lines wait here while the user's own line goes out and is read."""
        while self._own or (self._ojob and not self._ojob.done()) or self._clock() < self._own_until:
            await self._sleep(0.25)

    # ------------------------------------------------------------------ live translation lines
    def _enqueue_translation(self, text: str, lang: str) -> None:
        self._tq.append((text, lang))
        while len(self._tq) > TRANSLATION_BACKLOG:
            self._tq.popleft()
            self.translations_dropped += 1
        if self._tjob is None or self._tjob.done():
            self._tjob = asyncio.get_running_loop().create_task(self._play_translations())

    def _cancel_translations(self) -> None:
        self._tq.clear()
        if self._tjob and not self._tjob.done():
            self._tjob.cancel()
        self._tjob = None

    async def _play_translations(self) -> None:
        try:
            while self._tq:
                while self._job and not self._job.done():      # a reply is scrolling: let it finish
                    await self._sleep(0.25)
                if not self._tq:
                    break
                text, lang = self._tq.popleft()
                c = self.cfg
                tag = f"[{lang.split('-')[0].upper()}] " if lang and lang != "auto" else ""
                windows = chatbox_windows(text, MAX_CHARS, tag)
                for idx, w in enumerate(windows):
                    await self._after_own()
                    await self._send_chat(w)
                    if idx < len(windows) - 1:
                        await self._sleep(max(0.0, c.scroll_hold_s))
                self.translations_sent += 1
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("vrchat translation playback failed")

    async def _send_chat(self, text: str) -> bool:
        c = self.cfg
        while True:
            d = self._pacer.delay(self._clock())
            if d <= 0:
                break
            await self._sleep(d)
        self._pacer.record(self._clock())
        ok = self.sender.send(chatbox_input(text, True, False), c.host, c.port)
        self.messages_sent += 1
        self.last_sent = {"text": text, "ts": time.time(), "ok": ok}
        # a chatbox message ends VRChat's typing indicator: re-assert it if still wanted
        self._typing_sent = False
        self._sync_typing()
        return ok

    # ------------------------------------------------------------------ commands
    def _cmd_press(self, data: dict, client=None) -> dict:
        """The bind, for a button or a test: {pressed: true}, then {pressed: false}."""
        self.speech.pressed(bool((data or {}).get("pressed", True)))
        return {"ok": True}

    async def _cmd_test(self, data: dict, client=None) -> dict:
        c = self.cfg
        text = collapse_text(str((data or {}).get("text") or "")) or TEST_TEXT
        windows = chatbox_windows(text, MAX_CHARS, c.prefix)
        self._start_job(windows, clear_after=0)
        return {"ok": True, "messages": len(windows), "first": windows[0] if windows else "",
                "host": c.host, "port": c.port, "enabled": c.chatbox_enabled}

