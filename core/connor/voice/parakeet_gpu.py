"""What VoiceService keeps for the GPU Parakeet engine (stt_parakeet_gpu.py): loading, who holds it, failure, going
idle, install, status. The CPU engine's versions of these live in service.py; this one has more to do, because
its server is a separate process that can die and can run out of GPU memory.

When it fails, the turn doesn't: decode() returns None and the caller carries on with the next engine, Parakeet on
the CPU if it's installed and otherwise Whisper. A notice says so, once. Every RETRY_S it tries the GPU again in
the background, so a game that gave its memory back gets the engine back without touching a setting.

Idle: the server gives its GPU and system memory back after IDLE_UNLOAD_S with no speech, unless a feature holds
it. Coming back costs about a second, and pressing the talk key already starts that, so a hold-to-talk user doesn't
wait. Voice activation pays it once, on the first sentence after a quiet spell.
"""
from __future__ import annotations

import asyncio
import functools
import logging
import time
from typing import TYPE_CHECKING

import numpy as np

from . import parakeet_gpu_install
from .stt_parakeet import is_english
from .stt_parakeet_gpu import ParakeetGpuEngine

if TYPE_CHECKING:  # pragma: no cover
    from .service import VoiceService

log = logging.getLogger(__name__)

NOT_INSTALLED = "Parakeet GPU isn't installed. Install it in Settings > Voice (Speech recognition)."
NOTICES = ("stt-parakeet-gpu-missing", "stt-parakeet-gpu-language", "stt-parakeet-gpu-fail")
IDLE_UNLOAD_S = 600.0         # ten minutes
RETRY_S = 300.0               # after a failure


class ParakeetGpu:
    def __init__(self, svc: "VoiceService") -> None:
        self.svc = svc
        self.make = ParakeetGpuEngine
        self.engine: ParakeetGpuEngine | None = None
        self.users: set[str] = set()              # features holding it loaded (ensure)
        self.task: asyncio.Task | None = None
        self.error = ""                           # it failed: another engine until retry_at, or a settings change
        self.retry_at = 0.0
        self.asleep = False                       # unloaded for being idle, comes back on its own
        self.install_task: asyncio.Task | None = None

    # ------------------------------------------------------------------ state
    @staticmethod
    def installed() -> bool:
        return parakeet_gpu_install.installed()

    def ready(self) -> tuple[bool, str]:
        """Can it run now? If not, a reason for the user. The language is the caller's check."""
        if not self.installed():
            return False, NOT_INSTALLED
        return (False, self.error) if self.error else (True, "")

    @property
    def loaded(self) -> bool:
        return bool(self.engine and self.engine.ready)

    def standing_by(self) -> bool:
        """Good for the stt_ready light: loaded, or asleep and able to come back by itself."""
        return self.loaded or (self.asleep and self.ready()[0])

    def _selected(self) -> bool:
        return self.svc.s.stt.engine == "parakeet_gpu"

    def fallback_name(self) -> str:
        """What hears instead, for the notices. Features also get Parakeet CPU for English audio, whatever
        language Connor's own speech is set to."""
        english = is_english(self.svc.s.stt.language) or not self._selected()
        return "Parakeet CPU" if english and self.svc.parakeet_ready()[0] else "Whisper"

    # ------------------------------------------------------------------ loading
    def start_load(self) -> None:
        if self.task and not self.task.done():
            return
        if self.engine is None:
            self.engine = self.make()
        eng = self.engine
        self.asleep = False
        if eng.ready:
            return

        async def load():
            try:
                await asyncio.get_running_loop().run_in_executor(None, eng.load)
            except Exception as e:
                log.warning("parakeet gpu failed to load: %s", type(e).__name__)
                if self.engine is eng:
                    await self.failed(str(e)[:200] or "It couldn't load.")
            await self.svc._update_ready()
            await self._emit_status()

        self.task = self.svc._spawn(load())

    async def _ensure(self) -> ParakeetGpuEngine | None:
        if self.error:
            return None
        self.start_load()
        if self.task is not None and not self.task.done():
            await asyncio.shield(self.task)
        return self.engine if self.loaded else None

    async def ensure(self, user: str | None = None) -> ParakeetGpuEngine | None:
        """As ensure_whisper: with `user` it stays loaded until release(user)."""
        if user:
            self.users.add(user)
        return await self._ensure()

    async def release(self, user: str) -> None:
        self.users.discard(user)
        if not self.users and self.svc._effective_engine() != "parakeet_gpu":
            await self.unload()

    async def unload(self) -> None:
        """The GPU is free again when this returns."""
        old, self.engine = self.engine, None
        self.asleep = False
        if old is not None:
            await asyncio.get_running_loop().run_in_executor(None, old.unload)

    # ------------------------------------------------------------------ decoding and failure
    async def decode(self, audio: np.ndarray, **kw):
        """A Transcript, or None when it can't do it: the caller goes on with the next engine."""
        p = await self._ensure()
        if p is None:
            return None
        try:
            return await asyncio.get_running_loop().run_in_executor(None, functools.partial(p.transcribe, audio, **kw))
        except Exception as e:
            log.warning("parakeet gpu failed: %s; falling back", type(e).__name__)
            if self.engine is p:
                await self.failed("It stopped responding.")
            return None

    def peek(self, audio: np.ndarray, **kw) -> str | None:
        """Blocking. A live preview's look (live_preview.py), only at an engine that's up. None: not now. It stays
        out of everything above: no load, and an exception here is the caller's to swallow, not a failure."""
        p = self.engine
        return p.preview(audio, **kw) if p is not None and p.ready and not self.error else None

    async def failed(self, why: str) -> None:
        """Another engine takes over, with one notice, and the GPU memory goes back."""
        self.error, self.retry_at = why, time.monotonic() + RETRY_S
        await self.unload()
        await self.svc._notify_once("stt-parakeet-gpu-fail", f"Parakeet GPU failed - using {self.fallback_name()}", why)
        if self.svc._effective_engine() not in ("azure", "webspeech"):
            self.svc._start_stt_load()
        await self._emit_status()

    def clear_error(self) -> None:
        """The settings changed: try again, and say so again."""
        self.error = ""
        self.svc._notified.difference_update(NOTICES)

    # ------------------------------------------------------------------ housekeeping, every few seconds
    async def tick(self) -> None:
        if self.error:
            await self._retry()
        elif self.loaded and not self.users and self.engine.idle_s() > IDLE_UNLOAD_S:
            await self._sleep()

    async def _sleep(self) -> None:
        log.info("parakeet gpu idle - giving the GPU memory back until it's needed")
        eng = self.engine
        await asyncio.get_running_loop().run_in_executor(None, eng.unload)
        self.asleep = True
        await self._emit_status()

    async def sleep_now(self) -> None:
        """The idle unload, on request (resources.py): the same state as after IDLE_UNLOAD_S, so it comes back by
        itself with the next use and the engine light stays on."""
        if self.loaded:
            await self._sleep()

    async def _retry(self) -> None:
        if time.monotonic() < self.retry_at or (self.task and not self.task.done()):
            return
        if not (self._selected() and is_english(self.svc.s.stt.language)):
            self.error = ""                       # nobody's waiting: the next feature to want it finds out
            self.svc._notified.discard("stt-parakeet-gpu-fail")
            return
        self.retry_at = time.monotonic() + RETRY_S
        eng = self.make()
        try:
            await asyncio.get_running_loop().run_in_executor(None, eng.load)
        except Exception as e:
            log.info("parakeet gpu still can't load: %s", type(e).__name__)
            return
        self.engine, self.error = eng, ""
        self.svc._notified.discard("stt-parakeet-gpu-fail")
        log.info("parakeet gpu is back")
        await self.svc._notify("Parakeet GPU is back", "Speech recognition is on the GPU again.", "info")
        await self.svc._apply_settings({"stt"})             # the engine that stood in lets go
        await self._emit_status()

    async def close(self) -> None:
        await self.unload()

    # ------------------------------------------------------------------ the Voice tab
    def status(self) -> dict:
        svc, st = self.svc, self.svc.s.stt
        return {"engine": "parakeet_gpu", "installed": self.installed(), "selected": self._selected(),
                "active": svc._effective_engine() == "parakeet_gpu", "loaded": self.loaded, "asleep": self.asleep,
                "english": is_english(st.language), "error": self.error,
                "fallback": self.fallback_name() if self._selected() else "",
                "installing": bool(self.install_task is not None and not self.install_task.done()),
                "download_mb": parakeet_gpu_install.DOWNLOAD_MB, "disk_mb": parakeet_gpu_install.DISK_MB,
                "gpu_mb": parakeet_gpu_install.GPU_MB, "system_gb": parakeet_gpu_install.SYSTEM_GB,
                "whisper_loaded": bool(svc.whisper and svc.whisper.ready), "whisper_users": len(svc._whisper_users)}

    async def _emit_status(self) -> None:
        await self.svc.hub.emit("parakeet_gpu.status", self.status())

    async def install(self) -> dict:
        """Download, convert and install, with progress events `parakeet_gpu.install` {stage, percent, message};
        one install at a time."""
        if self.install_task is not None and not self.install_task.done():
            return {"ok": True, "started": False, "running": True}

        def progress(d: dict) -> None:
            self.svc.hub.emit_threadsafe("parakeet_gpu.install", d)

        async def run():
            try:
                r = await self.svc._run_blocking(lambda: parakeet_gpu_install.install(progress=progress))
                log.info("parakeet gpu installed: %s", r)
                self.svc._notified.discard("stt-parakeet-gpu-missing")
                self.error = ""
            except Exception as e:
                log.exception("parakeet gpu install failed")
                progress({"stage": "error", "percent": 0, "message": str(e)})
            await self.svc._apply_settings({"stt"})     # if selected, it takes over now
            await self._emit_status()
        self.install_task = self.svc._spawn(run())
        return {"ok": True, "started": True, "running": True}
