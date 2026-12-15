"""Core context object + service lifecycle.

A *service* is a long-lived subsystem (voice, vr, agent, scheduler...). Each
service module exposes `create(core) -> Service`. Services register hub
commands in __init__/start and may look each other up via `core.services[name]`.

    class Service(Protocol):
        name: str
        async def start(self) -> None: ...
        async def stop(self) -> None: ...
"""
from __future__ import annotations

import importlib
import logging
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import aiohttp

from . import __version__, llm, paths, theme
from .config import SettingsStore
from .hub import Hub

log = logging.getLogger(__name__)


class Service(Protocol):
    name: str

    async def start(self) -> None: ...
    async def stop(self) -> None: ...


# Order matters: later services may depend on earlier ones in start().
SERVICE_MODULES = [
    "connor.db",               # sqlite (memory, notes, timers, history)
    "connor.voice.service",    # STT + TTS + hotkeys + audio
    "connor.agent.service",    # Claude orchestration
    "connor.personas.service", # persona profiles: who Connor and the Discord persona sound like
    "connor.tools.info.timers",  # scheduler for timers/reminders (also a tool module)
    "connor.vr.service",       # SteamVR overlay app (attach-only, never launches SteamVR)
    "connor.overlay",          # desktop overlay: which cards show, the queue, VR gating
    "connor.caption",          # transcription caption: what Connor heard, on the desktop or in VR
    "connor.card_images",      # card PNGs on demand, drawn by the Electron app
    "connor.translate.service",  # shared translators; a local one only runs while something uses it
    "connor.resources",        # what Connor costs this PC (status bar) and letting go of the models it holds
]
# Optional features (Discord, music, live translation, ...) are modules: connor/modules/.


class Core:
    def __init__(self, hub: Hub, settings: SettingsStore, port: int, token: str):
        self.hub = hub
        hub.core = self          # command handlers may reach the core via hub.core
        self.settings = settings
        llm.bind_settings(lambda: settings.s)     # a bare model id finds its provider, base_url its override
        theme.install(settings)                   # what VR's PIL images draw with
        self.port = port
        self.token = token
        self.http: aiohttp.ClientSession | None = None
        self.services: dict[str, Any] = {}
        self.service_errors: dict[str, str] = {}
        from .modules import ModuleManager
        self.modules = ModuleManager(self)    # optional features (connor/modules), started after services

    def file_url(self, path: Path) -> str:
        rel = Path(path).resolve().relative_to(paths.DATA.resolve()).as_posix()
        return f"http://127.0.0.1:{self.port}/files/{quote(rel)}?token={self.token}"

    async def start(self) -> None:
        self.http = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20),
            headers={"User-Agent": f"Connor/{__version__} (personal assistant)"},
        )
        from .tools import load_all
        load_all()
        for modname in SERVICE_MODULES:
            try:
                mod = importlib.import_module(modname)
            except ModuleNotFoundError as e:
                if e.name and modname.startswith(e.name):
                    log.info("service module %s not present yet - skipped", modname)
                else:
                    self.service_errors[modname] = repr(e)
                    log.exception("service module %s import failed", modname)
                continue
            except Exception as e:
                self.service_errors[modname] = repr(e)
                log.exception("service module %s import failed", modname)
                continue
            if not hasattr(mod, "create"):
                continue
            try:
                svc = mod.create(self)
                self.services[svc.name] = svc
                await svc.start()
                log.info("service %s started", svc.name)
            except Exception as e:
                self.service_errors[modname] = repr(e)
                log.exception("service %s failed to start", modname)
        try:
            await self.modules.start()
        except Exception as e:
            self.service_errors["modules"] = repr(e)
            log.exception("module manager failed to start")

    async def stop(self, per_service_timeout: float = 3.0) -> None:
        import asyncio
        import time
        try:
            await asyncio.wait_for(self.modules.stop(), 15.0)
        except Exception:
            log.exception("stopping modules failed")
        for name, svc in reversed(list(self.services.items())):
            t0 = time.perf_counter()
            try:
                await asyncio.wait_for(svc.stop(), per_service_timeout)
            except asyncio.TimeoutError:
                log.warning("service %s did not stop within %.0fs", name, per_service_timeout)
            except Exception:
                log.exception("service %s failed to stop", name)
            log.info("service %s stopped (%d ms)", name, (time.perf_counter() - t0) * 1000)
        if self.http:
            await self.http.close()
