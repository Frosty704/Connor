"""VR service: SteamVR overlay app, attach-only.

NEVER launches SteamVR. A background poller checks every few seconds whether
`vrserver.exe` is already running; only then is OpenVR initialised (as an
Overlay application) on a dedicated VR thread (connor/vr/runtime.py). When
SteamVR quits we acknowledge, shut down and go back to polling. Importing this
module does not import openvr.

Public API (docs/protocol.md):
    vr.connected -> bool
    await vr.show_image(url_or_path, caption="")
    await vr.haptic(hand="both", duration_ms=40, amplitude=0.5)
    vr.subtitle_show(img, width_m, distance_m) / vr.subtitle_hide()   # subtitle bar (modules)
    await vr.caption_show_confirmed(img) / vr.caption_hide()   # transcription caption (connor/caption.py)
Extra (for the agent / tools):
    vr.take_pending_capture(max_age_s=20) -> capture_id | None
    await vr.capture_view() -> Capture         # full current eye view
    await vr.set_panel(mode=None, visible=None)
    vr.status -> dict
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import mimetypes
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from .. import cards, paths
from .frames import MAGIC, LatestFrameSlot
from .pending import AUTOSUBMIT_S, CAPTURE_PENDING_S, PendingCapture

log = logging.getLogger(__name__)

POLL_INTERVAL_S = 3.0
INIT_RETRY_S = 10.0
QUIT_GRACE_S = 30.0          # after SteamVR quit: wait for vrserver to vanish (or this long)
PANEL_MODES = ("wrist", "follow", "world")
VR_PROCESS_NAMES = ("vrserver.exe",)


def vrserver_running() -> bool:
    """True if SteamVR's server process is running. Read-only process scan."""
    import psutil

    for p in psutil.process_iter(["name"]):
        try:
            if (p.info.get("name") or "").lower() in VR_PROCESS_NAMES:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


def _default_d3d_factory(rt):
    """One D3D11 device on SteamVR's adapter for overlay textures + mirror reads."""
    from .mirror import D3D11Device
    dev = D3D11Device(rt.system)
    dev.ensure()
    return dev


def _default_mirror_factory(rt):
    from .mirror import D3D11Mirror
    return D3D11Mirror(rt.system, rt.compositor, eye_aspect=rt.eye_aspect, dev=rt.d3d)


def _default_fallback_grab(eye: int):
    from .mirror_fallback import grab_vr_view
    return grab_vr_view(eye)


_SHUTTER = None


def shutter_samples(rate: int = 24000):
    """(rate, float32 mono) ~120 ms mechanical camera-shutter click: two filtered noise clacks."""
    global _SHUTTER
    if _SHUTTER is None:
        import numpy as np
        rng = np.random.default_rng(7)

        def clack(ms, level, decay):
            n = int(rate * ms / 1000)
            noise = rng.standard_normal(n)
            noise = np.convolve(noise, np.ones(6) / 6, mode="same")       # soften the hiss
            return noise * np.exp(-np.arange(n) / (rate * decay)) * level

        s = np.concatenate([clack(35, 0.35, 0.006), np.zeros(int(rate * 0.045)), clack(45, 0.25, 0.010)])
        _SHUTTER = (rate, s.astype(np.float32))
    return _SHUTTER


def _load_image(path: Path):
    from PIL import Image
    img = Image.open(path)
    img.load()
    img = img.convert("RGBA")
    img.thumbnail((1024, 1024))
    return img


class VRService:
    name = "vr"

    def __init__(self, core, ovr=None, process_probe: Callable[[], bool] | None = None,
                 mirror_factory: Callable | None = _default_mirror_factory,
                 fallback_grab: Callable | None = _default_fallback_grab,
                 capture_store=None, poll_interval: float = POLL_INTERVAL_S,
                 autosubmit_s: float = AUTOSUBMIT_S, runtime_cls=None,
                 d3d_factory: Callable | None = _default_d3d_factory, generated_dir: Path | None = None,
                 image_loader: Callable | None = None) -> None:
        self.core = core
        self.hub = core.hub
        self._ovr = ovr
        self._probe = process_probe or vrserver_running
        self._mirror_factory = mirror_factory
        self._fallback_grab = fallback_grab
        self._d3d_factory = d3d_factory
        self.generated_dir = generated_dir or paths.DATA
        self._image_loader = image_loader
        self._popup_seq = 0
        self._popup_now: dict | None = None      # the newest pop-up: {kind, data, posted, until}
        self._last_vr_capture_id: str | None = None
        self._store = capture_store
        self.poll_interval = poll_interval
        self.autosubmit_s = autosubmit_s
        self._runtime_cls = runtime_cls
        self.action_manifest_path = paths.VR_DIR / "actions.json"
        self.app_manifest_path = paths.VR_DIR / "connor.vrmanifest"
        self.frame_slot = LatestFrameSlot()
        self.pending = PendingCapture()
        self.runtime = None
        self.status: dict = {"connected": False}
        self._task: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._retry_at = 0.0
        self._await_exit_until = 0.0     # >0 while waiting for a quitting SteamVR to go away
        self._positive_probes = 0
        self._talk_down = False
        self._action_fns: dict[str, list[Callable[[bool], Any]]] = {}
        self._actions_down: set[str] = set()
        self._started = False

    # ------------------------------------------------------------------ properties
    @property
    def connected(self) -> bool:
        rt = self.runtime
        return bool(rt is not None and rt.connected)

    @property
    def store(self):
        if self._store is None:
            from ..capture.store import store
            self._store = store
        return self._store

    def vr_settings(self):
        return self.core.settings.s.vr

    def on_action(self, name: str, fn: Callable[[bool], Any]) -> Callable[[], None]:
        """A controller action from runtime.MODULE_ACTIONS: fn(pressed) on the event loop, on press
        and on release. A held action is released if SteamVR goes away. -> a function that undoes this."""
        self._action_fns.setdefault(name, []).append(fn)

        def off() -> None:
            fns = self._action_fns.get(name, [])
            if fn in fns:
                fns.remove(fn)
        return off

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        hub = self.hub
        hub.command("vr.panel.mode")(self._cmd_panel_mode)
        hub.command("vr.panel.visible")(self._cmd_panel_visible)
        hub.command("vr.recenter")(self._cmd_recenter)
        hub.command("vr.open_bindings")(self._cmd_open_bindings)
        hub.command("vr.capture.now")(self._cmd_capture_now)
        hub.command("vr.capture.delete")(self._cmd_capture_delete)
        hub.command("vr.capture.stats")(self._cmd_capture_stats)
        hub.command("vr.register_autolaunch")(self._cmd_register_autolaunch)
        hub.command("vr.status.get")(lambda data, client: self.status)
        hub.on_frame(self._on_frame)
        hub.on_event(self._on_event)
        self.core.settings.on_change(self._on_settings)
        self._started = True
        self._task = asyncio.create_task(self._attach_loop(), name="vr-attach")

    async def stop(self) -> None:
        self._started = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        for t in list(self._tasks):
            t.cancel()
        await self._stop_runtime()

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    # ------------------------------------------------------------------ attach-only poller
    async def _attach_loop(self) -> None:
        while True:
            try:
                await self.attach_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("VR attach tick failed")
            await asyncio.sleep(self.poll_interval)

    async def attach_tick(self) -> None:
        """One poll: attach if (and only if) SteamVR is already running."""
        rt = self.runtime
        if rt is not None and not rt.is_alive():
            self.runtime = rt = None
        if not self.vr_settings().enabled:
            self._positive_probes = 0
            if rt is not None:
                await self._stop_runtime()
            return
        if rt is not None:
            return
        running = bool(await asyncio.to_thread(self._probe))
        now = time.monotonic()
        if self._await_exit_until:
            if running and now < self._await_exit_until:
                return                     # SteamVR is still shutting down - don't re-attach to it
            self._await_exit_until = 0.0
            self._positive_probes = 0
        if not running:
            self._positive_probes = 0
            return
        if now < self._retry_at:
            return
        self._positive_probes += 1
        if self._positive_probes < 2:      # let a just-started SteamVR settle for one poll
            return
        self._start_runtime()

    def _load_ovr(self):
        if self._ovr is None:
            import openvr  # lazy: only after vrserver.exe was seen running
            self._ovr = openvr
        return self._ovr

    def _start_runtime(self) -> None:
        from .runtime import VRRuntime
        cls = self._runtime_cls or VRRuntime
        log.info("SteamVR detected - attaching as overlay app")
        self.runtime = cls(self, self._load_ovr(), mirror_factory=self._mirror_factory,
                           fallback_grab=self._fallback_grab, d3d_factory=self._d3d_factory)
        self.runtime.start()

    async def _stop_runtime(self) -> None:
        rt = self.runtime
        if rt is None:
            return
        rt.request_stop()
        if rt.is_alive():
            await asyncio.to_thread(rt.join, 5.0)
        self.runtime = None

    # called from the VR thread ---------------------------------------------------
    def _runtime_connected(self, rt) -> None:
        log.info("VR connected")

    def _runtime_finished(self, rt) -> None:
        now = time.monotonic()
        self._positive_probes = 0
        if rt.init_error is not None:
            self._retry_at = now + INIT_RETRY_S
        if rt.quit_by_runtime:
            self._await_exit_until = now + QUIT_GRACE_S
        if self._talk_down:
            self._talk_down = False
            self.voice_call("talk_released")
        for name in list(self._actions_down):
            self.action_edge(name, False)
        if self.status.get("connected") or rt.init_error is None:
            self.publish_status({"connected": False})

    def publish_status(self, status: dict) -> None:
        self.status = status
        self.hub.emit_threadsafe("vr.status", status)
        self.hub.set_state_threadsafe(vr=status)

    def emit(self, type: str, data: dict) -> None:
        self.hub.emit_threadsafe(type, data)

    def voice_call(self, method: str) -> None:
        if self.hub.loop is not None:
            self.hub.run_coro_threadsafe(self._voice(method))

    async def _voice(self, method: str) -> None:
        voice = self.core.services.get("voice")
        fn = getattr(voice, method, None) if voice is not None else None
        if fn is None:
            log.debug("voice.%s unavailable", method)
            return
        r = fn()
        if inspect.isawaitable(r):
            await r

    def on_talk(self, pressed: bool) -> None:
        """VR PTT edge (VR thread)."""
        self._talk_down = pressed
        if pressed:
            if self.pending.note_talk_pressed():
                log.info("voice utterance will carry the pending VR capture")
            self.voice_call("talk_pressed")
        else:
            self.voice_call("talk_released")

    def action_edge(self, name: str, pressed: bool) -> None:
        """A module action changed (VR thread)."""
        (self._actions_down.add if pressed else self._actions_down.discard)(name)
        if self.hub.loop is not None:
            self.hub.loop.call_soon_threadsafe(self._dispatch_action, name, pressed)

    def _dispatch_action(self, name: str, pressed: bool) -> None:
        for fn in list(self._action_fns.get(name, ())):
            try:
                fn(pressed)
            except Exception:
                log.exception("VR action %s failed", name)

    def shutter_sound(self) -> None:
        """Camera-shutter click through the voice service's audio player (VR thread safe)."""
        if self.hub.loop is not None:
            self.hub.loop.call_soon_threadsafe(self._play_shutter)

    def _play_shutter(self) -> None:
        try:
            if not self.core.settings.s.general.sound_effects:
                return
            voice = self.core.services.get("voice")
            player = getattr(voice, "player", None)
            if player is None:
                return
            rate, samples = shutter_samples()
            player.play_effect(samples, rate, tag="shutter")
        except Exception:
            log.debug("shutter sound failed", exc_info=True)

    def captured(self, img, source: str, meta: dict, talk_held: bool = False) -> None:
        """A hand-frame shot is ready (VR thread) -> save + hand off on the loop."""
        if self.hub.loop is not None:
            self.hub.run_coro_threadsafe(self._handle_frame_capture(img, source, meta, talk_held))

    # ------------------------------------------------------------------ hub hooks
    def _on_frame(self, payload: bytes) -> None:
        if not self.connected or len(payload) < 12 or bytes(payload[:4]) != MAGIC:
            return
        self.frame_slot.put(payload)

    def _on_event(self, type: str, data: dict) -> None:
        rt = self.runtime
        if rt is None or not rt.connected:
            return
        if type == "notify":
            rt.post(rt.cmd_toast, str(data.get("title") or ""), str(data.get("text") or ""),
                    str(data.get("level") or "info"), bool(data.get("haptic")))
        elif type == "confirm.request":
            rt.post(rt.cmd_force_panel, True)
        elif type == "confirm.resolved":
            if not self.hub.confirms:
                rt.post(rt.cmd_force_panel, False)
        elif type == "card":
            s = self.vr_settings()
            if s.popup_cards:
                from .popup import eligible
                kind, cdata = str(data.get("kind") or ""), data.get("data") or {}
                own_shot = kind == "capture" and cdata.get("capture_id") == self._last_vr_capture_id
                if eligible(kind, cdata) and not own_shot and self.hub.loop is not None:
                    self._popup_seq += 1
                    self._popup_now = {"kind": kind, "data": cdata, "posted": False, "until": None}
                    self._spawn(self._popup_card(kind, cdata, self._popup_seq))
        elif type in cards.CHANGE_EVENTS:
            self._popup_follow_change(type, data)

    def _popup_follow_change(self, type: str, change: dict) -> None:
        """The newest pop-up's timer ended or its stopwatch changed: it says so for the time it has
        left, and a held one floats up saying so. Nothing else on the way draws anything."""
        cur = self._popup_now
        if cur is None:
            return
        new = cards.updated_data(cur["kind"], cur["data"], type, change)
        if new is None or self.hub.loop is None:
            return
        if cur["until"] is not None and time.monotonic() >= cur["until"]:
            self._popup_now = None
            return
        cur["data"] = new
        self._popup_seq += 1
        self._spawn(self._popup_card(cur["kind"], new, self._popup_seq, replace=cur["posted"]))

    # ------------------------------------------------------------------ subtitle bar (overlay API)
    # A bar below the user's view for live text (the live_translation module renders the image;
    # any module may use it). Thread-safe; a no-op while VR isn't connected.
    def subtitle_show(self, img, width_m: float, distance_m: float) -> bool:
        """Show / replace the subtitle bar (an RGBA PIL image, width_m wide, distance_m away)."""
        rt = self.runtime
        if rt is None or not rt.connected:
            return False
        rt.post(rt.cmd_subtitle, img, float(width_m), float(distance_m))
        return True

    def subtitle_hide(self) -> None:
        """Hide the subtitle bar now."""
        rt = self.runtime
        if rt is not None and rt.connected:
            rt.post(rt.cmd_subtitle_stop)

    # ------------------------------------------------------------------ transcription caption
    # connor/caption.py decides; these only hand the image over. Thread-safe; no-ops without VR.
    async def caption_show_confirmed(self, img) -> bool:
        """Show or update the caption (an RGBA PIL image from render.transcript), waiting for the VR thread:
        True once the image is up (or kept for the wrist panel's look-away), False if SteamVR refused the
        upload, VR isn't there or the thread didn't answer in time."""
        rt = self.runtime
        if rt is None or not rt.connected:
            return False
        try:
            return bool(await asyncio.wait_for(asyncio.wrap_future(rt.call(rt.cmd_caption_sent, img)), 3.0))
        except Exception:
            return False

    def caption_hide(self) -> None:
        rt = self.runtime
        if rt is not None and rt.connected:
            rt.post(rt.cmd_caption_hide)

    async def _popup_card(self, kind: str, data: dict, seq: int, replace: bool = False) -> None:
        """Render a card as an answer pop-up in front of the user (newest wins). replace: it's the
        same card, changed, so it takes the picture's place and starts no new time."""
        from .popup import image_urls, render_card, seconds_for
        images: dict = {}
        for url in image_urls(kind, data):
            try:
                images[url] = await asyncio.wait_for(self._load_image_any(url), 6.0)
            except Exception as e:
                log.debug("popup image %s failed: %s", url, e)
        if seq != self._popup_seq:
            return                                   # a newer card arrived meanwhile
        try:
            img = await asyncio.to_thread(render_card, kind, data, images)
        except Exception:
            log.exception("rendering %s pop-up failed", kind)
            return
        rt = self.runtime
        if rt is not None and rt.connected and seq == self._popup_seq:
            if replace:
                rt.post(rt.cmd_popup_replace, img)
                return
            s = self.vr_settings()
            seconds = float(seconds_for(kind, float(s.popup_seconds)))
            rt.post(rt.cmd_popup, img, seconds)
            if self._popup_now is not None:
                self._popup_now.update(posted=True, until=time.monotonic() + seconds)

    async def _load_image_any(self, url: str):
        """Image from our own /files URL (read from disk), http(s) (cached) or a path."""
        if self._image_loader is not None:
            return await self._image_loader(url)
        u = urlparse(url)
        if u.scheme in ("http", "https") and u.hostname in ("127.0.0.1", "localhost") and u.path.startswith("/files/"):
            path = paths.DATA / unquote(u.path[len("/files/"):])
        else:
            path = await self._resolve_image(url)
        return await asyncio.to_thread(_load_image, path)

    def _on_settings(self, new, changed: set) -> None:
        if "vr" not in changed:
            return
        rt = self.runtime
        if rt is not None and rt.connected:
            rt.post(rt.cmd_apply_settings)

    # ------------------------------------------------------------------ helpers
    def _require(self):
        rt = self.runtime
        if rt is None or not rt.connected:
            raise RuntimeError("VR is not connected (SteamVR not running)")
        return rt

    async def _rt_call(self, fn_name: str, *args, timeout: float = 10.0):
        rt = self._require()
        fut = rt.call(getattr(rt, fn_name), *args)
        return await asyncio.wait_for(asyncio.wrap_future(fut), timeout)

    def take_pending_capture(self, max_age_s: float = 20.0) -> str | None:
        """For the agent: call when a voice utterance arrives; returns the id of a
        fresh hand-frame capture to attach (consumes it), else None. A hand-frame
        photo stays pending for CAPTURE_PENDING_S (120 s) - the caller's max_age_s can
        only extend that window, not shorten it."""
        return self.pending.take(max(float(max_age_s or 0), CAPTURE_PENDING_S))

    # ------------------------------------------------------------------ called from the VR thread
    def save_settings(self, patch: dict) -> None:
        """Persist a VR settings patch (e.g. wrist offset adjusted in VR) and broadcast it."""
        async def _do():
            new = self.core.settings.update({"vr": patch})
            await self.hub.emit("settings", {"settings": new.model_dump()})
        if self.hub.loop is not None:
            self.hub.run_coro_threadsafe(_do())

    def prepare_app_manifest(self) -> str | None:
        """Absolute app manifest for the runtime-only (temporary) registration."""
        try:
            return str(self._write_absolute_manifest())
        except Exception:
            log.warning("could not write the generated app manifest", exc_info=True)
            return None

    def dashboard_icon_path(self) -> str | None:
        icon = paths.APP / "assets" / "icon-256.png"
        if icon.exists():
            return str(icon.resolve())
        out = self.generated_dir / "cache" / "vr" / "connor-icon-256.png"
        try:
            if not out.exists():
                from .render import app_icon
                out.parent.mkdir(parents=True, exist_ok=True)
                app_icon(256).save(out)
            return str(out.resolve())
        except Exception:
            log.warning("could not create the dashboard icon", exc_info=True)
            return None

    # ------------------------------------------------------------------ public API
    async def show_image(self, url_or_path: str, caption: str = "") -> bool:
        if not self.connected:
            return False
        path = await self._resolve_image(str(url_or_path))
        img = await asyncio.to_thread(_load_image, path)
        await self._rt_call("cmd_show_image", img, caption or "", 20.0)
        return True

    async def haptic(self, hand: str = "both", duration_ms: float = 40, amplitude: float = 0.5) -> bool:
        rt = self.runtime
        if rt is None or not rt.connected:
            return False
        if hand not in ("left", "right", "both"):
            hand = "both"
        rt.post(rt.cmd_haptic, hand, max(1.0, float(duration_ms)) / 1000.0, float(amplitude))
        return True

    async def set_panel(self, mode: str | None = None, visible: bool | None = None) -> dict:
        out: dict[str, Any] = {}
        if mode is not None:
            if mode not in PANEL_MODES:
                raise ValueError(f"panel mode must be one of {PANEL_MODES}")
            new = self.core.settings.update({"vr": {"panel_mode": mode}})
            await self.hub.emit("settings", {"settings": new.model_dump()})
            out["mode"] = mode
            if self.connected:
                await self._rt_call("cmd_set_panel_mode", mode)
        if visible is not None:
            new = self.core.settings.update({"vr": {"panel_visible": bool(visible)}})
            await self.hub.emit("settings", {"settings": new.model_dump()})
            out["visible"] = bool(visible)
            if self.connected:
                await self._rt_call("cmd_panel_visible", bool(visible))
        return out

    async def recenter(self) -> bool:
        return bool(await self._rt_call("cmd_recenter"))

    async def capture_view(self):
        """Full current (left-eye) view -> Capture (source "vr_full")."""
        from PIL import Image
        img, meta = await self._rt_call("cmd_capture_full", timeout=15.0)
        pil = Image.fromarray(img, "RGBA").convert("RGB")
        cap = await asyncio.to_thread(self.store.save, pil, "vr_full", meta)
        await self.hub.emit("vr.capture", self._capture_payload(cap))
        return cap

    # ------------------------------------------------------------------ captures
    def _capture_payload(self, cap) -> dict:
        return {"capture_id": cap.id, "url": self.core.file_url(cap.path),
                "width": cap.width, "height": cap.height, "source": cap.source}

    async def delete_captures(self, ids: list | None = None, all: bool = False) -> dict:
        """Delete captures (their image and metadata files; only inside the captures folder). A capture still
        waiting for the owner's question is cancelled first, so nothing is asked about a picture that is gone.
        Then `vr.capture.deleted {ids, all, bytes, cancelled}` goes to every surface.
        -> {deleted, missing, refused, failed, bytes, cancelled}"""
        cancelled = self.pending.cancel(None if all else list(ids or []))
        res = await asyncio.to_thread(self.store.delete, None if all else list(ids or []), all)
        gone = res["deleted"]
        if self._last_vr_capture_id in gone:
            self._last_vr_capture_id = None
        res["cancelled"] = cancelled
        if gone or cancelled:
            await self.hub.emit("vr.capture.deleted", {"ids": gone, "all": bool(all), "bytes": res["bytes"],
                                                       "cancelled": cancelled})
        return res

    async def _cmd_capture_delete(self, data: dict, client) -> dict:
        """{ids: [capture_id]} or {all: true} -> {deleted, missing, refused, failed, bytes, cancelled}."""
        if data.get("all") is True:
            return await self.delete_captures(all=True)
        ids = data.get("ids")
        if not isinstance(ids, list) or not ids or len(ids) > 500:
            raise ValueError("name the captures to delete: ids (a list of capture ids), or all: true")
        return await self.delete_captures([str(i) for i in ids])

    async def _cmd_capture_stats(self, data: dict, client) -> dict:
        """-> {count, bytes}: how many captures are stored and how much disk they take."""
        return await asyncio.to_thread(self.store.stats)

    async def _handle_frame_capture(self, img, source: str, meta: dict, talk_held: bool) -> None:
        from PIL import Image
        try:
            pil = Image.fromarray(img, "RGBA").convert("RGB")
            cap = await asyncio.to_thread(self.store.save, pil, source, meta)
        except Exception:
            log.exception("saving VR capture failed")
            return
        s = self.vr_settings()
        self._last_vr_capture_id = cap.id                 # the polaroid already shows it: no pop-up
        self.pending.set(cap.id, talk_held=talk_held or self._talk_down)
        payload = self._capture_payload(cap)
        await self.hub.emit("vr.capture", payload)
        await self.hub.card("capture", {"capture_id": cap.id, "url": payload["url"],
                                        "prompt": s.capture_default_prompt if s.capture_auto_ask else ""})
        rt = self.runtime
        if rt is not None and rt.connected:
            rt.post(rt.cmd_polaroid, pil)
        if s.capture_auto_ask:
            self._spawn(self._autosubmit(cap.id))
        else:
            log.info("VR capture %s kept for the next voice question (%ss)", cap.id, CAPTURE_PENDING_S)

    async def _autosubmit(self, capture_id: str) -> None:
        await asyncio.sleep(self.autosubmit_s)
        busy = bool(self.hub.state.get("listening"))
        if not self.pending.autosubmit_due(capture_id, voice_busy=busy):
            return
        agent = self.core.services.get("agent")
        if agent is None:
            log.info("no agent service; VR capture %s not submitted", capture_id)
            return
        try:
            await agent.submit(self.vr_settings().capture_default_prompt, capture_ids=[capture_id], source="vr")
        except Exception:
            log.exception("agent.submit for VR capture failed")

    async def _resolve_image(self, src: str) -> Path:
        u = urlparse(src)
        if u.scheme in ("http", "https"):
            ext = Path(u.path).suffix.lower()
            cache = paths.CACHE / "vr"
            cache.mkdir(parents=True, exist_ok=True)
            key = hashlib.sha1(src.encode()).hexdigest()[:16]
            hits = list(cache.glob(key + ".*"))
            if hits:
                return hits[0]
            http = self.core.http
            if http is None:
                raise RuntimeError("no HTTP session")
            async with http.get(src) as r:
                r.raise_for_status()
                data = await r.read()
                if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
                    ext = mimetypes.guess_extension((r.headers.get("Content-Type") or "").split(";")[0]) or ".img"
            out = cache / f"{key}{ext}"
            await asyncio.to_thread(out.write_bytes, data)
            return out
        if u.scheme == "file":
            return Path(unquote(u.path.lstrip("/")))
        return Path(src)

    # ------------------------------------------------------------------ hub commands
    async def _cmd_panel_mode(self, data: dict, client) -> dict:
        return await self.set_panel(mode=str(data.get("mode") or ""))

    async def _cmd_panel_visible(self, data: dict, client) -> dict:
        """{visible: bool} sets (and persists) panel visibility; omitted = toggle."""
        v = data.get("visible")
        if v is None:
            return {"visible": await self._rt_call("cmd_panel_visible", None)}
        return await self.set_panel(visible=bool(v))

    async def _cmd_recenter(self, data: dict, client) -> dict:
        return {"ok": await self.recenter()}

    async def _cmd_open_bindings(self, data: dict, client) -> dict:
        self._require()
        return await self._rt_call("cmd_open_bindings", bool(data.get("desktop", True)))

    async def _cmd_capture_now(self, data: dict, client) -> dict:
        cap = await self.capture_view()
        return self._capture_payload(cap)

    def _write_absolute_manifest(self):
        """SteamVR's launch cwd is not guaranteed, so register a generated copy of
        vr/connor.vrmanifest whose paths are absolute and that launches Electron
        directly (SteamVR cannot reliably launch .cmd files)."""
        import json as _json
        src = _json.loads(self.app_manifest_path.read_text(encoding="utf-8"))
        app = src["applications"][0]
        electron = (paths.APP / "node_modules" / "electron" / "dist" / "electron.exe").resolve()
        app["binary_path_windows"] = str(electron)
        app["arguments"] = f'"{paths.APP.resolve()}"'
        app["action_manifest_path"] = str(Path(self.action_manifest_path).resolve())
        icon = self.dashboard_icon_path()
        if icon:
            app["image_path"] = icon
        out = Path(self.generated_dir) / "connor.vrmanifest"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(_json.dumps(src, indent=2), encoding="utf-8")
        return out.resolve()

    async def _cmd_register_autolaunch(self, data: dict, client) -> dict:
        """User-initiated only: registers vr/connor.vrmanifest with SteamVR and sets
        auto-launch. Requires a running (already attached) SteamVR."""
        enable = bool(data.get("enable", True))
        self._require()
        manifest = self._write_absolute_manifest()
        res = await self._rt_call("cmd_register_autolaunch", str(manifest), enable)
        new = self.core.settings.update({"vr": {"launch_with_steamvr": enable}})
        await self.hub.emit("settings", {"settings": new.model_dump()})
        return res


def create(core) -> VRService:
    return VRService(core)
