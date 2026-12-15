"""The Hub is the single message switchboard of the core process.

* `hub.emit(type, data)`            broadcast an event to every UI client (desktop UI, VR panel)
* `hub.emit_threadsafe(type, data)` same, callable from worker threads
* `@hub.command("name")`            register a handler for a UI -> core command
* `await hub.confirm(...)`          ask the user yes/no (UI button or spoken yes/no); False on timeout
* `hub.card(kind, data)`            show a rich card in chat + VR panel; returns card id
* `hub.notify(title, text)`         toast in desktop + VR, optional haptic
* `hub.on_frame(fn)`                receive raw VR-panel frames (bytes) from the Electron renderer

See docs/protocol.md for message shapes.
"""
from __future__ import annotations

import asyncio
import inspect
import itertools
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from . import confirm_policy

log = logging.getLogger(__name__)

Handler = Callable[[dict, "Client"], Awaitable[Any] | Any]


@dataclass(eq=False)
class Client:
    ws: Any                     # aiohttp WebSocketResponse
    role: str = "ui"            # "ui" | "vrpanel" | "vrframes" | "devtool"
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    caps: set[str] = field(default_factory=set)   # what it offers (`client.register`), e.g. "card_render"

    async def send(self, msg: dict) -> None:
        if not self.ws.closed:
            await self.ws.send_str(json.dumps(msg, default=str))


@dataclass
class PendingConfirm:
    id: str
    title: str
    detail: str
    kind: str
    future: asyncio.Future
    created: float = field(default_factory=time.time)
    extra_id: str | None = None          # id of the optional third button (confirm_choice)
    choice: str | None = None


class Hub:
    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.core: Any = None        # set by Core.__init__
        self.clients: set[Client] = set()
        self.handlers: dict[str, Handler] = {}
        self.frame_handlers: list[Callable[[bytes], Any]] = []
        self.confirms: dict[str, PendingConfirm] = {}
        self._event_listeners: list[Callable[[str, dict], Any]] = []
        self._ids = itertools.count(1)
        self.state: dict[str, Any] = {
            "listening": False, "thinking": False, "speaking": False,
            "vr": {"connected": False}, "stt_ready": False, "tts_ready": False,
        }

    # ------------------------------------------------------------------ setup
    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop

    def command(self, name: str):
        def deco(fn: Handler):
            if name in self.handlers:
                log.warning("command %s re-registered", name)
            self.handlers[name] = fn
            return fn
        return deco

    def on_event(self, fn: Callable[[str, dict], Any]) -> None:
        """Observe every emitted event in-process (e.g. VR module mirrors cards)."""
        self._event_listeners.append(fn)

    def off_event(self, fn: Callable[[str, dict], Any]) -> None:
        try:
            self._event_listeners.remove(fn)
        except ValueError:
            pass

    def on_frame(self, fn: Callable[[bytes], Any]) -> None:
        self.frame_handlers.append(fn)

    def off_frame(self, fn: Callable[[bytes], Any]) -> None:
        try:
            self.frame_handlers.remove(fn)
        except ValueError:
            pass

    # ------------------------------------------------------------------ events
    async def emit(self, type: str, data: dict | None = None) -> None:
        msg = {"type": type, "data": data or {}}
        for fn in list(self._event_listeners):
            try:
                r = fn(type, msg["data"])
                if inspect.isawaitable(r):
                    await r
            except Exception:
                log.exception("event listener failed for %s", type)
        dead = []
        for c in list(self.clients):
            if c.role == "vrframes":
                continue
            try:
                await c.send(msg)
            except Exception:
                dead.append(c)
        for c in dead:
            self.clients.discard(c)

    def emit_threadsafe(self, type: str, data: dict | None = None) -> None:
        if self.loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self.loop.create_task(self.emit(type, data))
        else:
            asyncio.run_coroutine_threadsafe(self.emit(type, data), self.loop)

    def run_coro_threadsafe(self, coro) -> "asyncio.Future":
        assert self.loop is not None
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    async def set_state(self, **kw) -> None:
        changed = False
        for k, v in kw.items():
            if self.state.get(k) != v:
                self.state[k] = v
                changed = True
        if changed:
            await self.emit("state", self.state)

    def set_state_threadsafe(self, **kw) -> None:
        if self.loop:
            asyncio.run_coroutine_threadsafe(self.set_state(**kw), self.loop)

    # ------------------------------------------------------------------ helpers
    def new_id(self, prefix: str) -> str:
        return f"{prefix}{next(self._ids)}"

    async def card(self, kind: str, data: dict, turn_id: str | None = None) -> str:
        cid = self.new_id("card")
        await self.emit("card", {"card_id": cid, "kind": kind, "data": data, "turn_id": turn_id})
        return cid

    async def notify(self, title: str, text: str = "", level: str = "info",
                     haptic: bool = False, speak: bool = False, silent: bool = False) -> None:
        """silent: no notification sound, for a caller that plays its own."""
        await self.emit("notify", {"level": level, "title": title, "text": text,
                                   "haptic": haptic, "speak": speak, "ts": time.time(),
                                   **({"silent": True} if silent else {})})

    async def confirm(self, title: str, detail: str = "", kind: str = "generic",
                      timeout: float | None = None, auto_approve_s: float | None = None,
                      spoken: str | None = None, soft_title: str | None = None,
                      soft_spoken: str | None = None) -> bool:
        """Ask the user to approve an action. Resolved by `confirm.respond` command
        (button) or by `resolve_confirm` (the voice pipeline hearing yes/no).

        How it asks is decided by `kind` (connor/confirm_policy.py, settings.confirm): Ask waits
        for a yes and gives up after `timeout` (None = the Ask wait setting, 90 s by default);
        soft goes ahead by itself after the Go ahead wait unless the user interrupts (button,
        "stop"/"no", or saying anything else). It never fires while the user is mid-sentence -
        it waits until they've finished. Don't ask (never) answers yes at once, shows nothing and
        only logs the kind. soft_title / soft_spoken replace the title and the
        spoken line when it is soft ("{seconds}" in soft_spoken becomes the wait).

        auto_approve_s: a caller's own soft confirmation of that many seconds, whatever the
        setting (`spoken` is then read as given)."""
        return (await self.confirm_choice(title, detail, kind, timeout=timeout,
                                          auto_approve_s=auto_approve_s, spoken=spoken,
                                          soft_title=soft_title, soft_spoken=soft_spoken)) != "no"

    def confirm_policy(self, kind: str) -> "confirm_policy.Policy":
        """How a confirmation of this kind asks right now (soft seconds or Ask, and the Ask wait)."""
        return confirm_policy.policy(confirm_policy.section(self.core), kind)

    async def confirm_choice(self, title: str, detail: str = "", kind: str = "generic",
                             timeout: float | None = None, auto_approve_s: float | None = None,
                             spoken: str | None = None, extra: dict | None = None,
                             soft_title: str | None = None, soft_spoken: str | None = None) -> str:
        """Like confirm(), with an optional third button `extra = {"id", "label"}` (e.g. "Always
        allow this session"). -> "yes" | "no" | extra["id"]. Voice yes/no and timeouts give
        "yes" / "no"; only the button gives the extra choice."""
        assert self.loop is not None
        pol = self.confirm_policy(kind)
        if pol.never:                                   # Don't ask: it just runs (kind only in the log)
            log.info("confirm (%s) not asked: set to Don't ask", kind)
            return "yes"
        if timeout is None:
            timeout = pol.ask_s
        by_setting = not (auto_approve_s and auto_approve_s > 0) and pol.soft
        if by_setting:
            auto_approve_s = pol.soft_s
            spoken = confirm_policy.soft_spoken(title, detail, spoken, soft_spoken, pol.soft_s)
            title = soft_title or title
        cid = self.new_id("confirm")
        fut = self.loop.create_future()
        extra_id = str(extra["id"]) if extra and extra.get("id") else None
        self.confirms[cid] = PendingConfirm(cid, title, detail, kind, fut, extra_id=extra_id)
        soft = bool(auto_approve_s and auto_approve_s > 0)
        wait_s = float(auto_approve_s) if soft else float(timeout)
        ev = {"confirm_id": cid, "title": title, "detail": detail, "kind": kind,
              "timeout": wait_s, "auto_approve": soft}
        if spoken:
            ev["spoken"] = spoken
        if extra_id:
            ev["extra"] = {"id": extra_id, "label": str(extra.get("label") or extra_id)}
        await self.emit("confirm.request", ev)
        auto = False
        try:
            if soft:
                approved, auto = await self._soft_wait(fut, wait_s)
            else:
                approved = bool(await asyncio.wait_for(fut, wait_s))
        except asyncio.TimeoutError:
            approved = False
            log.info("confirm %s (%s) gave up after %.0f s with no answer", cid, kind, wait_s)
        finally:
            pending = self.confirms.pop(cid, None)
        if auto:
            log.info("confirm %s (%s) went ahead by timeout after %.0f s", cid, kind, wait_s)
        choice = ((pending.choice if pending is not None else None) or "yes") if approved else "no"
        await self.emit("confirm.resolved", {"confirm_id": cid, "approved": approved, "auto": auto,
                                             "choice": choice})
        return choice

    SOFT_SPEECH_GRACE_S = 1.5      # after the user stops talking, time for the transcript to arrive
    SOFT_MAX_EXTRA_S = 20.0

    def user_talking(self) -> bool:
        st = self.state
        return bool(st.get("hearing") or (st.get("listening") and not st.get("continuous")))

    async def _soft_wait(self, fut: asyncio.Future, seconds: float) -> tuple[bool, bool]:
        """(approved, auto) - auto=True when it went ahead because nobody interrupted."""
        loop = self.loop
        deadline = loop.time() + seconds
        hard = deadline + self.SOFT_MAX_EXTRA_S
        last_talk: float | None = None
        while True:
            now = loop.time()
            try:
                return bool(await asyncio.wait_for(asyncio.shield(fut), max(0.05, min(0.25, deadline - now)))), False
            except asyncio.TimeoutError:
                pass
            now = loop.time()
            if self.user_talking():
                last_talk = now
            if now < deadline:
                continue
            if now < hard and last_talk is not None and now - last_talk < self.SOFT_SPEECH_GRACE_S:
                continue                     # they're answering: let the utterance land first
            if not fut.done():
                fut.set_result(True)
            return bool(fut.result()), True

    def pending_confirm(self) -> PendingConfirm | None:
        """Most recent unresolved confirmation (for voice yes/no)."""
        if not self.confirms:
            return None
        return max(self.confirms.values(), key=lambda p: p.created)

    def resolve_confirm(self, cid: str, approved: bool, choice: str | None = None) -> bool:
        p = self.confirms.get(cid)
        if p and not p.future.done():
            p.choice = choice if approved and choice and choice == p.extra_id else None
            p.future.set_result(approved)
            return True
        return False

    # ------------------------------------------------------------------ dispatch
    async def dispatch(self, client: Client, msg: dict) -> None:
        mtype = msg.get("type", "")
        mid = msg.get("id")
        data = msg.get("data") or {}
        handler = self.handlers.get(mtype)
        if handler is None:
            if mid:
                await client.send({"type": "reply", "id": mid, "error": f"unknown command {mtype}"})
            return
        try:
            result = handler(data, client)
            if inspect.isawaitable(result):
                result = await result
            if mid:
                await client.send({"type": "reply", "id": mid, "data": result})
        except Exception as e:
            log.exception("command %s failed", mtype)
            if mid:
                await client.send({"type": "reply", "id": mid, "error": f"{type(e).__name__}: {e}"})

    async def dispatch_frame(self, payload: bytes) -> None:
        for fn in self.frame_handlers:
            try:
                r = fn(payload)
                if inspect.isawaitable(r):
                    await r
            except Exception:
                log.exception("frame handler failed")


hub = Hub()


# Built-in commands --------------------------------------------------------------
@hub.command("confirm.respond")
def _confirm_respond(data: dict, client: Client):
    return {"ok": hub.resolve_confirm(data["confirm_id"], bool(data.get("approved")), data.get("choice"))}


@hub.command("ping")
def _ping(data: dict, client: Client):
    return {"pong": time.time()}
