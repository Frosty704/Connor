"""Live translation sessions: one shared state for every entry point (module section buttons,
the agent's start/stop_translation tools, VR), a "live_translation" card per session, and
the transcript persisted into that card when the session ends.

Events (see docs/protocol.md):
    interpreter.state     {running, session_id, from_lang, to_lang, from_name, to_name,
                           device, started_ts, card_id, origin, lines}   - on every start/stop/change
    interpreter.subtitle  {session_id, original, translated, final, from_lang, to_lang}
    interpreter.stopped   {session_id, reason}                           - after a stop; the vrchat
                           module, the VR subtitle bar and the panel's subtitle strip use it
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from ...translate import languages

log = logging.getLogger(__name__)

START_TIMEOUT_S = 20.0          # device open (own 6 s deadline) + Azure connect; an interpreter with
                                # models to load sets its own start_timeout_s
STOP_TIMEOUT_S = 5.0            # never wait longer on a stuck driver / SDK
MAX_LINES = 300                 # transcript lines kept (and persisted) per session
PERSIST_EVERY_S = 20.0          # checkpoint the transcript into the card while running


@dataclass
class Session:
    id: str
    from_lang: str              # short code or "auto"
    to_lang: str
    from_name: str
    to_name: str
    device: str = ""
    engine: str = "azure"       # settings.modules.live_translation.engine when it started
    started_ts: float = field(default_factory=time.time)
    card_id: str | None = None
    origin: str = "ui"          # "ui" | "voice" (agent tool) | "vr"
    lines: list[dict] = field(default_factory=list)
    dropped: int = 0            # lines beyond MAX_LINES (oldest dropped)
    dirty: bool = False
    last_persist: float = field(default_factory=time.monotonic)

    def card_data(self, running: bool, stopped_ts: float | None = None, reason: str = "") -> dict:
        d = {"session_id": self.id, "from_lang": self.from_lang, "to_lang": self.to_lang,
             "from_name": self.from_name, "to_name": self.to_name,
             "device": self.device, "started_ts": self.started_ts, "running": running,
             "lines": list(self.lines), "dropped": self.dropped}
        if stopped_ts:
            d.update(stopped_ts=stopped_ts, stop_reason=reason)
        return d


async def _default_persist(session_id: str, data: dict) -> bool:
    try:
        from ...agent import history
    except Exception:
        return False
    return await history.update_card_data("live_translation", "session_id", session_id, data)


class LiveTranslation:
    """Owns the running Interpreter (at most one). All public methods run on the event loop."""

    def __init__(self, hub, *, make_interpreter: Callable[..., Any],
                 resolve_target: Callable[[], Awaitable[tuple]],
                 backend_ready: Callable[[], tuple[bool, str]],
                 engine: Callable[[], str] = lambda: "azure",
                 notify: Callable[[str, str], Awaitable[None]] | None = None,
                 persist: Callable[[str, dict], Awaitable[bool]] = _default_persist):
        self.hub = hub
        self._make = make_interpreter          # (on_subtitle, on_error) -> Interpreter-like
        self._resolve = resolve_target         # async () -> (target, auto, note)
        self._backend_ready = backend_ready    # () -> (usable now?, reason for the user)
        self._engine = engine                  # () -> the engine a new session uses
        self._notify = notify
        self._persist = persist
        self.interp = None
        self._starting = None                  # the interpreter whose start() is under way
        self.session: Session | None = None
        self._lock = asyncio.Lock()
        self.loop: asyncio.AbstractEventLoop | None = None
        self._outq: asyncio.Queue | None = None
        self._out_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ state
    @property
    def running(self) -> bool:
        return self.session is not None

    def status(self) -> dict:
        s = self.session
        if s is None:
            return {"running": False, "session_id": None, "from_lang": None, "to_lang": None,
                    "from_name": None, "to_name": None, "device": None,
                    "started_ts": None, "card_id": None, "origin": None, "lines": 0, "engine": None}
        return {"running": True, "session_id": s.id, "from_lang": s.from_lang, "to_lang": s.to_lang,
                "from_name": s.from_name, "to_name": s.to_name, "device": s.device,
                "started_ts": s.started_ts, "card_id": s.card_id, "origin": s.origin,
                "lines": len(s.lines) + s.dropped, "engine": s.engine}

    async def _emit_state(self, extra: dict | None = None) -> None:
        await self.hub.emit("interpreter.state", {**self.status(), **(extra or {})})

    # ------------------------------------------------------------------ start / stop
    async def start(self, to_lang: str, from_lang: str = "auto",
                    origin: str = "ui", turn_id: str | None = None) -> dict:
        """Start (or switch) a session. Same languages and engine while running = no-op."""
        self.loop = asyncio.get_running_loop()
        to = languages.resolve(to_lang)
        if to is None:
            return {"ok": False, "error": f"unknown target language {to_lang!r}" if to_lang else
                    "no target language given", "need": "to_lang"}
        frm = languages.resolve(from_lang, allow_auto=True)
        if frm is None:
            return {"ok": False, "error": f"unknown source language {from_lang!r}", "need": "from_lang"}
        ok, why = self._backend_ready()
        if not ok:
            return {"ok": False, "error": why}
        engine = self._engine()
        async with self._lock:
            cur = self.session
            if cur and (cur.from_lang, cur.to_lang, cur.engine) == (frm.code, to.code, engine):
                return {"ok": True, "already": True, **self.status()}
            if cur is not None:
                await self._stop_locked("switched")
            sid = uuid.uuid4().hex[:12]
            holder: dict = {}

            def on_sub(d: dict) -> None:            # SDK thread
                if self.loop is not None:
                    self.loop.call_soon_threadsafe(self._on_subtitle, sid, d)

            def on_err(msg: str) -> None:           # SDK thread
                if self.loop is not None:
                    self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._on_error(sid, msg)))

            try:
                target, auto, note = await self._resolve()
                interp = self._make(on_sub, on_err)
                holder["interp"] = self._starting = interp
                info = await asyncio.wait_for(
                    self.loop.run_in_executor(None, interp.start, target, frm.locale, to.target),
                    getattr(interp, "start_timeout_s", START_TIMEOUT_S))
            except asyncio.CancelledError:
                if "interp" in holder:
                    self._stop_interp(holder["interp"].stop)
                raise
            except Exception as e:
                log.exception("live translation failed to start")
                if "interp" in holder:
                    self._stop_interp(holder["interp"].stop)             # don't wait on a stuck SDK
                msg = "starting timed out" if isinstance(e, asyncio.TimeoutError) else str(e)
                return {"ok": False, "error": msg}
            finally:
                self._starting = None
            self.interp = interp
            sess = Session(sid, frm.code, to.code, frm.name, to.name, device=str(info.get("device") or ""),
                           engine=engine, origin=origin)
            self.session = sess
            sess.card_id = await self.hub.card("live_translation", sess.card_data(True), turn_id=turn_id)
            log.info("live translation %s started (%s -> %s, %s)", sid, frm.code, to.code, origin)
            await self._emit_state()
            out = {"ok": True, **self.status()}
            if auto and note:
                out["note"] = note
            return out

    async def stop(self, reason: str = "user") -> dict:
        self.loop = asyncio.get_running_loop()
        cancel = getattr(self._starting, "cancel", None)     # loading models can take a while: don't wait for it
        if cancel is not None:
            self._stop_interp(cancel)
        async with self._lock:
            if self.session is None:
                return {"ok": True, "was_running": False, **self.status()}
            sess = self.session
            await self._stop_locked(reason)
            return {"ok": True, "was_running": True, "session_id": sess.id,
                    "lines": len(sess.lines) + sess.dropped, **{k: v for k, v in self.status().items()
                                                                if k not in ("session_id", "lines")}}

    @staticmethod
    def _stop_interp(stop: Callable[[], Any]) -> asyncio.Future:
        """stop() on its own thread, started before this returns. In the shared executor a call
        that's still queued disappears when its waiter is cancelled, and that would leave the
        capture open and the models on the GPU. Cancelling the future only stops the waiting."""
        loop = asyncio.get_running_loop()
        done = loop.create_future()

        def run() -> None:
            try:
                stop()
            except Exception:
                log.exception("stopping the interpreter failed")
            try:
                loop.call_soon_threadsafe(lambda: done.done() or done.set_result(None))
            except RuntimeError:                 # loop already closed
                pass
        threading.Thread(target=run, name="connor-lt-stop", daemon=True).start()
        return done

    async def _stop_locked(self, reason: str) -> None:
        sess, interp = self.session, self.interp
        self.session, self.interp = None, None
        if interp is not None:
            try:
                await asyncio.wait_for(self._stop_interp(interp.stop), STOP_TIMEOUT_S)
            except Exception as e:
                log.warning("interpreter stop: %s", e)
        if sess is None:
            return
        await self.flush()                            # last subtitles before the "stopped" state
        data = sess.card_data(False, stopped_ts=time.time(), reason=reason)
        try:
            await self._persist(sess.id, data)
        except Exception:
            log.exception("persisting the live translation card failed")
        log.info("live translation %s stopped (%s, %d lines)", sess.id, reason, len(sess.lines) + sess.dropped)
        await self._emit_state({"stopped_session_id": sess.id, "stop_reason": reason})
        await self.hub.emit("interpreter.stopped", {"session_id": sess.id, "reason": reason})

    # ------------------------------------------------------------------ live data
    def _on_subtitle(self, sid: str, d: dict) -> None:
        sess = self.session
        if sess is None or sess.id != sid:
            return                                   # late event from an old session
        # the interpreter's own `source` is the capture kind, nothing a listener needs
        ev = {**{k: v for k, v in d.items() if k != "source"}, "session_id": sid,
              "from_lang": sess.from_lang, "to_lang": sess.to_lang}
        if d.get("final") and (d.get("original") or d.get("translated")):
            sess.lines.append({"original": str(d.get("original") or ""),
                               "translated": str(d.get("translated") or ""), "ts": round(time.time(), 2)})
            if len(sess.lines) > MAX_LINES:
                sess.dropped += len(sess.lines) - MAX_LINES
                del sess.lines[:len(sess.lines) - MAX_LINES]
            sess.dirty = True
        self._emit_ordered("interpreter.subtitle", ev)
        if sess.dirty and time.monotonic() - sess.last_persist >= PERSIST_EVERY_S:
            sess.dirty, sess.last_persist = False, time.monotonic()
            asyncio.ensure_future(self._persist(sid, sess.card_data(True)))

    def _emit_ordered(self, type_: str, data: dict) -> None:
        """Subtitles go out strictly in arrival order (one consumer task)."""
        if self._outq is None:
            self._outq = asyncio.Queue()
        self._outq.put_nowait((type_, data))
        if self._out_task is None or self._out_task.done():
            self._out_task = asyncio.ensure_future(self._drain_out())

    async def _drain_out(self) -> None:
        q = self._outq
        while q is not None and not q.empty():
            type_, data = q.get_nowait()
            try:
                await self.hub.emit(type_, data)
            except Exception:
                log.exception("emitting %s failed", type_)

    async def flush(self) -> None:
        """Wait until queued subtitle events are out (tests, stop)."""
        t = self._out_task
        if t is not None and not t.done():
            await t

    async def _on_error(self, sid: str, msg: str) -> None:
        if self._notify:
            await self._notify("Translation error", msg)
        if self.session is not None and self.session.id == sid:
            await self.stop("error")

    def update_phrases(self, words: list[str]):
        return self.interp.update_phrases(words) if self.interp is not None else None
