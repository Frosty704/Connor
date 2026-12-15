"""Module API: what an optional Connor feature ("module") implements, and the context it gets.

A module is a package `connor/modules/<id>/` whose `module.py` exports `MODULE`, an instance of
a `Module` subclass. Everything else (services, tools, helpers) lives next to it in the package.
The manager (connor/modules/__init__.py) discovers it, keeps its settings in
`settings.modules.<id>`, starts/stops it at runtime and wires its contributions into the core
registries (tools, prompt, vocabulary, cards, VR pop-ups, chat history, hub commands/events).

Full guide: docs/modules.md.

    class PomodoroModule(Module):
        id = "pomodoro"
        name = "Pomodoro timer"
        description = "Focus sessions with short breaks."
        settings_model = PomodoroSettings
        tools = ["connor.modules.pomodoro.tools"]

        async def start(self, ctx):
            await ctx.add_service(PomodoroService(ctx))

    MODULE = PomodoroModule()
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal

from pydantic import BaseModel

if TYPE_CHECKING:  # pragma: no cover
    from ..core import Core

LED = Literal["on", "warn", "err", "off"]
LEDS = ("on", "warn", "err", "off")


# --------------------------------------------------------------------------- small value types
@dataclass
class Requires:
    """What a module needs before it can run. Unmet -> the module can't start, its LED is
    "err" and the reason is shown in its section (it starts by itself once the need is met,
    e.g. when the missing key is added)."""
    python: list[str] = field(default_factory=list)    # importable top-level names ("yfinance")
    secrets: list[str] = field(default_factory=list)   # keyring names that must be set
    modules: list[str] = field(default_factory=list)   # other modules that must be running
    platform: str | None = None                        # sys.platform prefix, e.g. "win32"


@dataclass
class Status:
    """LED + short text for the module's section heading (and a longer tooltip `detail`)."""
    led: LED = "off"
    text: str = ""
    detail: str = ""

    def to_dict(self) -> dict:
        return {"led": self.led if self.led in LEDS else "off", "text": str(self.text or ""),
                "detail": str(self.detail or "")}

    @classmethod
    def coerce(cls, v: Any) -> "Status":
        if isinstance(v, Status):
            return v
        if isinstance(v, dict):
            return cls(str(v.get("led") or "off"), str(v.get("text") or ""), str(v.get("detail") or ""))  # type: ignore[arg-type]
        if isinstance(v, (tuple, list)) and v:
            return cls(*[str(x) for x in v[:3]])  # type: ignore[arg-type]
        return cls("on", "Running")


# A card kind a module emits (`ctx.card(kind, data)`) with its core-side hooks (VR pop-up,
# history conversation, replay). See connor/cards.py. The UI renderer for it lives in the
# module's renderer file (app/renderer/modules/<id>.js).
from ..cards import CardKind  # noqa: E402,F401  (re-exported for module authors)


# --------------------------------------------------------------------------- the module
class Module:
    """Subclass and override. Class attributes describe the module; methods are hooks.
    Every hook gets the module's `ModuleContext` (ctx.core is the Core)."""

    id: str = ""                                  # [a-z0-9_]+, unique; = package name
    name: str = ""                                # shown in the Modules tab
    description: str = ""                         # one or two sentences
    version: str = "1.0"
    default_enabled: bool = False                 # fresh installs (migrations may decide otherwise)
    requires: Requires = Requires()
    settings_model: type[BaseModel] | None = None # stored at settings.modules.<id>
    secrets: dict[str, str] = {}                  # keyring name -> label (listed in the Keys tab)
    tools: list[str] = []                         # dotted module paths with @tool functions
    cards: list[CardKind] = []
    ui: dict = {}                                 # {"order": int, "tab": {"id","label"}, "chat_subtabs": bool}
    # set by the loader for user modules (Connor/modules/<id>/): {"path", "manifest"}; None = built-in
    package: dict | None = None

    # ---- lifecycle
    async def start(self, ctx: "ModuleContext") -> None:
        """Bring the module up: create services (ctx.add_service), register hub commands
        (ctx.command), event listeners (ctx.on_event), history sources... Raise to fail."""

    async def stop(self, ctx: "ModuleContext") -> None:
        """Tear down what start() did that the context doesn't track itself (services, commands,
        listeners, tasks and history sources registered through ctx are removed automatically)."""

    # ---- contributions (only called while the module is running)
    def prompt(self, ctx: "ModuleContext") -> str | None:
        """Text added to the system prompt's Tools section. Keep it STATIC for a given settings
        state (it is part of the cached prompt prefix): no times, counters or live state."""
        return None

    def turn_hint(self, ctx: "ModuleContext", text: str) -> str | None:
        """A short note added to THIS user message only (not to the cached system prompt, not to
        the stored history) - e.g. which of the module's tools look relevant to what was asked.
        Called on every message: fast, in-memory work only; return None when nothing fits."""
        return None

    def vocab_words(self, ctx: "ModuleContext") -> list[str]:
        """Names speech recognition should know AND may correct near-misses to (friends,
        contacts). Called often: return cached data, never do I/O here."""
        return []

    def vocab_bias(self, ctx: "ModuleContext") -> list[str]:
        """Words that only bias the recognizers (never used for post-correction): artists,
        titles, product names. Capped by the core. Cached data only."""
        return []

    def status(self, ctx: "ModuleContext") -> Status | dict | None:
        """Current LED/status (polled every few seconds while running; or push with
        ctx.set_status). None = "on, Running"."""
        return None

    def on_settings(self, ctx: "ModuleContext", new: Any, old: Any) -> None:
        """settings.modules.<id> changed (new/old are the module's settings objects)."""

    def on_secrets_changed(self, ctx: "ModuleContext", name: str) -> None:
        """A keyring secret was set or cleared (any name)."""


# --------------------------------------------------------------------------- the context
class ModuleContext:
    """A module's handle on the core. Everything registered through it is undone when the
    module stops (disabled, failed or Connor exits)."""

    def __init__(self, manager, module: Module) -> None:
        self.manager = manager
        self.module = module
        self.module_id = module.id
        self.core: "Core" = manager.core
        self.hub = manager.core.hub
        self.log = logging.getLogger(f"connor.modules.{module.id}")
        self._commands: list[str] = []
        self._listeners: list[Callable] = []
        self._settings_listeners: list[Callable] = []
        self._services: list[Any] = []
        self._tasks: set[asyncio.Task] = set()
        self._cleanups: list[Callable[[], Any]] = []
        self._hotkeys: set[str] = set()
        self._pushed_status: Status | None = None

    # ------------------------------------------------------------------ settings / secrets
    @property
    def settings(self) -> Any:
        """This module's settings (instance of Module.settings_model), or None."""
        return self.core.settings.s.modules.section(self.module_id)

    @property
    def app_settings(self) -> Any:
        """The whole Settings object (general, llm, stt, tts, vr, ...). Read-only use."""
        return self.core.settings.s

    async def update_settings(self, patch: dict) -> Any:
        """Patch settings.modules.<id> (validated), save, broadcast `settings`. -> new section."""
        new = self.core.settings.update({"modules": {self.module_id: patch}})
        await self.hub.emit("settings", {"settings": new.model_dump()})
        return new.modules.section(self.module_id)

    def secret(self, name: str) -> str | None:
        from .. import secrets
        return secrets.get(name)

    # ------------------------------------------------------------------ paths
    @property
    def data_dir(self) -> Path:
        """data/modules/<id>/ (created on first use) for the module's own files."""
        from .. import paths
        p = paths.DATA / "modules" / self.module_id
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def cache_dir(self) -> Path:
        """data/cache/<id>/ (created on first use): safe to delete any time."""
        from .. import paths
        p = paths.CACHE / self.module_id
        p.mkdir(parents=True, exist_ok=True)
        return p

    def file_url(self, path: Path) -> str:
        """URL the UI / VR panel can load for a file under data/."""
        return self.core.file_url(path)

    # ------------------------------------------------------------------ hub
    def command(self, name: str):
        """Decorator: register a hub command (UI -> core), removed when the module stops.
        Name it "<module id>.<verb>" (e.g. "pomodoro.start")."""
        def deco(fn):
            self.hub.command(name)(fn)
            self._commands.append(name)
            return fn
        return deco

    def on_event(self, fn: Callable[[str, dict], Any]) -> Callable:
        """Observe every hub event in-process (sync or async fn(type, data))."""
        self.hub.on_event(fn)
        self._listeners.append(fn)
        return fn

    def on_app_settings(self, fn: Callable[[Any, set[str]], Any]) -> Callable:
        """Listen to ANY settings change (fn(settings, changed_top_level_sections)); called on the
        thread that saved. Module-own changes arrive via Module.on_settings instead."""
        self.core.settings.on_change(fn)
        self._settings_listeners.append(fn)
        return fn

    async def emit(self, type: str, data: dict | None = None) -> None:
        await self.hub.emit(type, data)

    def emit_threadsafe(self, type: str, data: dict | None = None) -> None:
        self.hub.emit_threadsafe(type, data)

    async def card(self, kind: str, data: dict, turn_id: str | None = None) -> str:
        return await self.hub.card(kind, data, turn_id=turn_id)

    async def notify(self, title: str, text: str = "", level: str = "info", **kw) -> None:
        await self.hub.notify(title, text, level=level, **kw)

    async def confirm(self, title: str, detail: str = "", kind: str = "generic",
                      auto_approve_s: float | None = None, spoken: str | None = None,
                      timeout: float | None = None, soft_title: str | None = None,
                      soft_spoken: str | None = None) -> bool:
        """How it asks follows `kind` and the user's Confirmations settings (hub.confirm).
        timeout None = the user's Ask wait (90 s by default)."""
        soft = {k: v for k, v in (("soft_title", soft_title), ("soft_spoken", soft_spoken)) if v}
        return await self.hub.confirm(title, detail, kind, timeout=timeout,
                                      auto_approve_s=auto_approve_s, spoken=spoken, **soft)

    async def say(self, text: str) -> None:
        """Speak a short sentence (no-op when TTS is off or the voice service is missing)."""
        voice = self.core.services.get("voice")
        if voice is not None and self.core.settings.s.tts.enabled:
            await voice.say(text)

    # ------------------------------------------------------------------ services / tasks
    def service(self, name: str) -> Any:
        return self.core.services.get(name)

    async def add_service(self, svc: Any, start: bool = True) -> Any:
        """Register a service object (needs `.name`, async start()/stop()) in core.services and
        start it. Stopped and removed (in reverse order) when the module stops."""
        if start and hasattr(svc, "start"):
            r = svc.start()
            if inspect.isawaitable(r):
                await r
        self.core.services[svc.name] = svc
        self._services.append(svc)
        return svc

    def spawn(self, coro: Awaitable, name: str | None = None) -> asyncio.Task:
        """A background task cancelled when the module stops."""
        t = asyncio.get_running_loop().create_task(coro, name=name or f"module-{self.module_id}")
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    def add_cleanup(self, fn: Callable[[], Any]) -> None:
        """Run fn() (sync or async) when the module stops."""
        self._cleanups.append(fn)

    # ------------------------------------------------------------------ input
    def on_hotkey(self, name: str, combo: str, fn: Callable[[bool], Any]) -> str:
        """A global hotkey that exists while the module runs. fn(pressed) runs on the event loop, on
        press and on release. Call again with the same name to change the keys; "" = no keys.
        -> "" or why these keys can't be used (they're someone else's, or not valid)."""
        voice = self.service("voice")
        if voice is None:
            return "Hotkeys aren't available."
        key = f"{self.module_id}.{name}"
        if key not in self._hotkeys:
            self._hotkeys.add(key)
            self._cleanups.append(lambda: voice.remove_hotkey(key))
        return voice.set_hotkey(key, combo, fn)

    def on_vr_action(self, action: str, fn: Callable[[bool], Any]) -> None:
        """A controller button that works while the module runs: an action listed in
        connor/vr/runtime.py MODULE_ACTIONS. fn(pressed) runs on the event loop."""
        vr = self.service("vr")
        if vr is not None:
            self._cleanups.append(vr.on_action(action, fn))

    # ------------------------------------------------------------------ registries
    def add_history_source(self, name: str, source: Any) -> None:
        """Extra chat-history items/conversations (see connor/agent/history.py HistorySource)."""
        from ..agent import history
        history.register_source(name, source)
        self._cleanups.append(lambda: history.unregister_source(name))

    # ------------------------------------------------------------------ status
    def set_status(self, led: LED, text: str = "", detail: str = "") -> None:
        """Push a status now (thread-safe). The polled Module.status() wins when it returns one."""
        self._pushed_status = Status(led, text, detail)
        self.manager.status_changed(self.module_id)

    # ------------------------------------------------------------------ teardown (manager)
    async def _teardown(self, timeout: float = 5.0) -> None:
        for t in list(self._tasks):
            t.cancel()
        for svc in reversed(self._services):
            try:
                r = svc.stop() if hasattr(svc, "stop") else None
                if inspect.isawaitable(r):
                    await asyncio.wait_for(r, timeout)
            except Exception:
                self.log.exception("stopping service %s failed", getattr(svc, "name", svc))
            if self.core.services.get(getattr(svc, "name", None)) is svc:
                self.core.services.pop(svc.name, None)
        self._services.clear()
        for fn in reversed(self._cleanups):
            try:
                r = fn()
                if inspect.isawaitable(r):
                    await asyncio.wait_for(r, timeout)
            except Exception:
                self.log.exception("module cleanup failed")
        self._cleanups.clear()
        self._hotkeys.clear()
        for name in self._commands:
            self.hub.handlers.pop(name, None)
        self._commands.clear()
        for fn in self._listeners:
            self.hub.off_event(fn)
        self._listeners.clear()
        for fn in self._settings_listeners:
            self.core.settings.off_change(fn)
        self._settings_listeners.clear()
        self._pushed_status = None
