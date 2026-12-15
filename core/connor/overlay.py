"""Desktop overlay: cards drop down from the top of the screen, the way they pop up in VR.

The window itself is Electron's (app/main/overlay.js, app/overlay/): click-through, never focused,
hidden while nothing shows. Every decision lives here in the core:

* which cards show: the same rule as the VR pop-ups (`cards.eligible`), then the user's filter
  (`settings.overlay.hidden_kinds`);
* never while the owner is in VR: nothing is emitted, and whatever is showing is dismissed on
  entering VR. "In VR" = the VR service is connected. SteamVR running with the
  headset taken off counts as desktop (always): the runtime reports `hmd_worn` in
  `vr.status` from SteamVR's activity level (connor/vr/runtime.py);
* one card at a time: a newer card follows the current one, a short queue waits, the oldest
  waiting card is dropped when it fills up, and a card with others waiting only stays MIN_SHOW_S.

Events: `overlay.show {id, card:{card_id, kind, data}, seconds, test}`, `overlay.dismiss {reason}`.
`timer.ended` and `stopwatch.update` reach the card on screen through Electron main. No timer runs while nothing is showing. The transcription caption shares the window, not the queue
(connor/caption.py).
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable

from . import cards

log = logging.getLogger(__name__)

QUEUE_MAX = 3            # cards waiting behind the one on screen
MIN_SHOW_S = 3.0         # a card with others waiting stays at least this long
SAMPLE = {"kind": "text", "data": {"title": "Overlay test",
                                   "body": "Cards drop down here, then slide back up. Nothing here takes a click."}}
VR_TEXT = "Connor is in VR, so the desktop overlay stays quiet."


class CardQueue:
    """What is on screen and what waits. Pure: the caller passes the clock in."""

    def __init__(self, max_waiting: int = QUEUE_MAX, min_show_s: float = MIN_SHOW_S) -> None:
        self.max_waiting = max_waiting
        self.min_show_s = min_show_s
        self.current: dict | None = None
        self.waiting: list[dict] = []
        self.shown_at = 0.0
        self.until = 0.0

    def _take(self, item: dict, now: float) -> dict:
        self.current, self.shown_at = item, now
        self.until = now + float(item.get("seconds") or 0)
        return item

    def push(self, item: dict, now: float) -> dict | None:
        """Add a card -> the card to show now (None: it waits its turn)."""
        if self.current is None:
            return self._take(item, now)
        self.waiting.append(item)
        del self.waiting[:-self.max_waiting]
        self.until = min(self.until, max(now, self.shown_at + self.min_show_s))
        return None

    def replace(self, item: dict, now: float) -> dict:
        """Show this card now; nothing else stays (the Test button)."""
        self.waiting.clear()
        return self._take(item, now)

    def advance(self, now: float) -> dict | None:
        """The current card's time is up -> the next card, or None when none waits."""
        self.current = None
        if not self.waiting:
            return None
        item = self._take(self.waiting.pop(0), now)
        if self.waiting:                         # still a backlog: this one gets the short time too
            self.until = min(self.until, now + self.min_show_s)
        return item

    def clear(self) -> bool:
        """Drop everything -> something was on screen."""
        was = self.current is not None
        self.current = None
        self.waiting.clear()
        return was


class DesktopOverlay:
    name = "overlay"

    def __init__(self, core, clock: Callable[[], float] = time.monotonic) -> None:
        self.core = core
        self.hub = core.hub
        self._clock = clock
        self.queue = CardQueue()
        self._task: asyncio.Task | None = None
        self._wake: asyncio.Event | None = None
        self._ids = 0

    @property
    def s(self):
        return self.core.settings.s.overlay

    def _seconds(self) -> float:
        """How long a card stays: the one card time (vr.popup_seconds), in the headset and here."""
        return float(self.core.settings.s.vr.popup_seconds)

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        hub = self.hub
        hub.command("overlay.test")(self._cmd_test)
        hub.command("overlay.status")(lambda data, client: self.status())
        hub.command("overlay.kinds")(lambda data, client: {"kinds": cards.popup_kinds()})
        hub.command("overlay.clear")(self._cmd_clear)
        hub.on_event(self._on_event)
        self.core.settings.on_change(self._on_settings)

    async def stop(self) -> None:
        self.hub.off_event(self._on_event)
        self.core.settings.off_change(self._on_settings)
        self.queue.clear()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()

    # ------------------------------------------------------------------ gating
    def vr_active(self) -> bool:
        """Is the owner in VR? Decided here, never in the renderer."""
        st = self.hub.state.get("vr") or {}
        vr = self.core.services.get("vr")
        if not (st.get("connected") or getattr(vr, "connected", False)):
            return False
        return st.get("hmd_worn") is not False

    def status(self) -> dict:
        s = self.s
        return {"enabled": bool(s.enabled), "vr_active": self.vr_active(),
                "showing": self.queue.current is not None, "waiting": len(self.queue.waiting)}

    def wanted(self, kind: str, data: dict) -> bool:
        s = self.s
        return bool(s.enabled) and kind not in s.hidden_kinds and cards.eligible(kind, data) \
            and not self.vr_active()

    # ------------------------------------------------------------------ hub hooks
    async def _on_event(self, type: str, data: dict) -> None:
        if type == "card":
            kind, cdata = str(data.get("kind") or ""), data.get("data") or {}
            if self.wanted(kind, cdata):
                await self._offer({"card": {"card_id": data.get("card_id"), "kind": kind, "data": cdata},
                                   "seconds": cards.popup_seconds(kind, self._seconds()), "test": False,
                                   "turn": data.get("turn_id")})
        elif type == "state" and self.vr_active():
            await self._dismiss("vr")
        elif type == "chat.deleted":
            await self._deleted(data)
        elif type in cards.CHANGE_EVENTS:
            self._follow_change(type, data)

    async def _deleted(self, data: dict) -> None:
        """The owner deleted a reply from the chat: its cards leave the queue, and the one on screen goes
        now (the next card, if one waits, takes its place). Turn ids are this session's; `chat.deleted` says so."""
        turns = {t.get("turn_id") for t in data.get("turns") or [] if t.get("reply") and t.get("turn_id")}
        stray = set(data.get("cards") or [])
        q = self.queue

        def gone(item: dict) -> bool:
            return not item.get("test") and (item.get("turn") in turns or (item["card"].get("card_id") or None) in stray)
        q.waiting[:] = [i for i in q.waiting if not gone(i)]
        if q.current is not None and gone(q.current):
            nxt = q.advance(self._clock())
            if nxt is None:
                await self.hub.emit("overlay.dismiss", {"reason": "deleted"})
            else:
                await self._emit_show(nxt)
            self._schedule()

    def _follow_change(self, type: str, change: dict) -> None:
        """A timer ended or a stopwatch changed. The card on screen hears it from Electron main;
        this keeps a waiting card from coming down with old news."""
        q = self.queue
        for item in ([q.current] if q.current is not None else []) + q.waiting:
            card = item["card"]
            new = cards.updated_data(card.get("kind"), card.get("data") or {}, type, change)
            if new is not None:
                item["card"] = {**card, "data": new}

    def _on_settings(self, new, changed: set) -> None:
        if "overlay" not in changed and "vr" not in changed:
            return
        if self.queue.current is None and not self.queue.waiting:
            return
        if self.hub.loop is not None:
            self.hub.run_coro_threadsafe(self._recheck())

    async def _recheck(self) -> None:
        cur = self.queue.current
        if self.vr_active():
            await self._dismiss("vr")
        elif not self.s.enabled and cur is not None and not cur.get("test"):
            await self._dismiss("off")

    async def _cmd_test(self, data: dict, client) -> dict:
        """Show a sample card, even with the overlay off, replacing whatever shows."""
        if self.vr_active():
            return {"ok": False, "error": VR_TEXT}
        await self._emit_show(self.queue.replace(self._item({"card": {"card_id": "", **SAMPLE},
                                                             "seconds": self._seconds(), "test": True}),
                                                 self._clock()))
        self._schedule()
        return {"ok": True}

    async def _cmd_clear(self, data: dict, client) -> dict:
        reason = str(data.get("reason") or "clear")
        await self._dismiss(reason)
        caption = self.core.services.get("caption")       # sleep or lock: it goes with the cards
        if caption is not None:
            caption.clear(reason)
        return {"ok": True}

    # ------------------------------------------------------------------ showing
    def _item(self, item: dict) -> dict:
        self._ids += 1
        return {**item, "id": self._ids}

    async def _offer(self, item: dict) -> None:
        shown = self.queue.push(self._item(item), self._clock())
        if shown is not None:
            await self._emit_show(shown)
        self._schedule()

    async def _emit_show(self, item: dict) -> None:
        await self.hub.emit("overlay.show", {k: item[k] for k in ("id", "card", "seconds", "test")})

    async def _dismiss(self, reason: str) -> None:
        if self.queue.clear():
            await self.hub.emit("overlay.dismiss", {"reason": reason})
        self._schedule()

    def _schedule(self) -> None:
        """Wake the timer task; it exists only while something shows."""
        if self._wake is not None:
            self._wake.set()
        if self.queue.current is not None and (self._task is None or self._task.done()):
            self._wake = asyncio.Event()
            self._task = asyncio.create_task(self._run(self._wake), name="overlay-timer")

    async def _run(self, wake: asyncio.Event) -> None:
        q = self.queue
        while q.current is not None:
            delay = q.until - self._clock()
            if delay > 0:
                wake.clear()
                try:
                    await asyncio.wait_for(wake.wait(), delay)
                except asyncio.TimeoutError:
                    pass
                continue
            nxt = q.advance(self._clock())
            if nxt is None:
                await self.hub.emit("overlay.dismiss", {"reason": "done"})
            else:
                await self._emit_show(nxt)


def create(core: Any) -> DesktopOverlay:
    return DesktopOverlay(core)
