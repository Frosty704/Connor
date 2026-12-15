"""Module manager: optional features that can be switched on and off at runtime.

Every package under connor/modules/ with a `module.py` exporting `MODULE` (connor.modules.base.
Module) is a module. The manager

* discovers them (importing only the small `module.py` spec) and registers their settings
  models (`settings.modules.<id>`) and secret names (Keys tab);
* starts the enabled ones after the core services, and starts/stops them at runtime
  (`modules.enable` / `modules.disable`, or a change of `settings.modules.enabled`) without
  restarting Connor;
* checks requirements (python packages, secrets, other modules, platform): unmet -> the module
  does not start, its LED is "err" and the reason is shown; it starts by itself once the need
  is met (e.g. after the key is added);
* wires contributions into the core: tools (only offered while the module runs), system-prompt
  fragments, vocabulary, card kinds (VR pop-ups, history routing), history sources, hub
  commands and event listeners - all removed again when the module stops;
* isolates failures: a module that raises while starting/stopping goes to "err" and never takes
  the core down;
* publishes status: `modules.status` events (LED, text) and `modules.changed` (full list).

Core code never imports a module package; it talks to modules only through this manager and
the registries (enforced by tests/modules/test_import_direction.py). See docs/modules.md.
"""
from __future__ import annotations

import asyncio
import importlib
import importlib.util
import inspect
import json
import logging
import pkgutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import cards as card_registry
from . import package as pkg
from .base import CardKind, Module, ModuleContext, Requires, Status  # noqa: F401

log = logging.getLogger(__name__)

START_TIMEOUT_S = 20.0
STOP_TIMEOUT_S = 8.0
STATUS_POLL_S = 5.0

_discovered: dict[str, Module] | None = None
discovery_errors: dict[str, str] = {}


# --------------------------------------------------------------------------- discovery
def _order(m: Module) -> tuple:
    return (int((m.ui or {}).get("order", 100)), m.id)


def discover(refresh: bool = False) -> dict[str, Module]:
    """id -> Module for every installed module package (cached)."""
    global _discovered
    if _discovered is not None and not refresh:
        return _discovered
    found: dict[str, Module] = {}
    for info in pkgutil.iter_modules(__path__):
        if not info.ispkg or info.name.startswith("_"):
            continue
        try:
            spec_mod = importlib.import_module(f"{__name__}.{info.name}.module")
            m = getattr(spec_mod, "MODULE")
            if isinstance(m, type):
                m = m()
            if not isinstance(m, Module):
                raise TypeError("MODULE is not a connor.modules.base.Module")
            if m.id != info.name:
                raise ValueError(f"MODULE.id {m.id!r} must equal the package name {info.name!r}")
            found[m.id] = m
            discovery_errors.pop(info.name, None)
        except Exception as e:
            discovery_errors[info.name] = f"{type(e).__name__}: {e}"
            log.exception("module %s could not be loaded", info.name)
    _discovered = dict(sorted(found.items(), key=lambda kv: _order(kv[1])))
    return _discovered


def import_tools(*module_ids: str) -> None:
    """Import the tool files of the given modules (all when none given), registering their tools.
    The manager does this when a module starts; tests and tools/scripts can call it directly."""
    mods = discover()
    for mid in module_ids or tuple(mods):
        for dotted in mods[mid].tools or []:
            importlib.import_module(dotted)


def register_cards(*module_ids: str) -> list:
    """Register the card kinds of the given modules (all when none given) without starting them
    (tests of VR pop-ups / history). -> unregister functions."""
    mods = discover()
    out = []
    for mid in module_ids or tuple(mods):
        for spec in mods[mid].cards or []:
            spec.owner = mid
            out.append(card_registry.register(spec))
    return out


def register_settings_models(modules: list[Module] | None = None) -> None:
    """Settings models -> connor.config, secret labels -> connor.secrets."""
    from .. import config, secrets
    for m in (modules if modules is not None else list(discover().values())):
        config.register_module_settings(m.id, m.settings_model)
        for name, label in (m.secrets or {}).items():
            secrets.register(name, label, owner=m.id)


def missing_requirements(req: Requires | None, running: set[str] | None = None,
                         secret_get=None) -> list[str]:
    """Human-readable unmet requirements (empty = OK)."""
    out: list[str] = []
    if req is None:
        return out
    if req.platform and not sys.platform.startswith(req.platform):
        out.append(f"Only available on {req.platform}.")
    for name in req.python or []:
        try:
            ok = importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            ok = False
        if not ok:
            out.append(f"Missing Python package '{name}' (pip install {name}).")
    if secret_get is None:
        from .. import secrets
        secret_get = secrets.get
    for name in req.secrets or []:
        if not secret_get(name):
            from .. import secrets
            label = secrets.KNOWN.get(name, name)
            out.append(f"Needs the {label} (Keys tab).")
    for mid in req.modules or []:
        if running is not None and mid not in running:
            out.append(f"Needs the '{mid}' module to be on.")
    return out


# --------------------------------------------------------------------------- manager
@dataclass
class _Entry:
    module: Module
    ctx: ModuleContext | None = None
    running: bool = False
    error: str = ""
    missing: list[str] = field(default_factory=list)
    unregister: list[Any] = field(default_factory=list)
    started_at: float | None = None


class ModuleManager:
    def __init__(self, core, modules: list[Module] | None = None, user_root=None) -> None:
        """modules=None: every built-in module plus the user modules installed in `user_root`
        (default Connor/modules). An explicit list (tests, the module test harness, the check
        probe) means exactly those modules."""
        from .. import paths
        self.core = core
        self.hub = core.hub
        self.user_root = Path(user_root) if user_root is not None else paths.USER_MODULES
        self.trash_root = paths.MODULES_TRASH
        self.user_errors: dict[str, dict] = {}       # folder name -> {error, path, manifest?}
        mods = list(modules) if modules is not None else list(discover().values())
        if modules is None:
            mods += self._load_user_modules({m.id for m in mods})
        mods.sort(key=_order)
        self.entries: dict[str, _Entry] = {m.id: _Entry(m) for m in mods}
        register_settings_models(mods)
        self._installing = False
        self.last_create: dict | None = None         # the last module the coding agent wrote
        if modules is not None or any(m.package for m in mods):
            try:
                core.settings.revalidate()        # explicit (test) modules: give them their sections
            except Exception:
                log.exception("revalidating settings for modules failed")
        self._sections = self._section_dumps()
        self._enabled_seen = self._enabled_map()
        self._lock: asyncio.Lock | None = None
        self._poll: asyncio.Task | None = None
        self._last_status: dict[str, dict] = {}
        self._started = False
        self._pending: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ queries
    def ids(self) -> list[str]:
        return list(self.entries)

    def get(self, module_id: str) -> Module | None:
        e = self.entries.get(module_id)
        return e.module if e else None

    def context(self, module_id: str) -> ModuleContext | None:
        e = self.entries.get(module_id)
        return e.ctx if e and e.running else None

    def wanted(self, module_id: str) -> bool:
        """The user's choice (settings.modules.enabled, else the module's default)."""
        e = self.entries.get(module_id)
        if e is None:
            return False
        en = self.core.settings.s.modules.enabled
        return bool(en.get(module_id, e.module.default_enabled))

    is_enabled = wanted

    def is_running(self, module_id: str) -> bool:
        e = self.entries.get(module_id)
        return bool(e and e.running)

    def running_ids(self) -> list[str]:
        return [i for i, e in self.entries.items() if e.running]

    def _enabled_map(self) -> dict[str, bool]:
        return {i: self.wanted(i) for i in self.entries}

    def _section_dumps(self) -> dict[str, Any]:
        mods = self.core.settings.s.modules
        out = {}
        for i in list(self.entries):
            sec = mods.section(i)
            out[i] = sec.model_dump() if hasattr(sec, "model_dump") else sec
        return out

    # ------------------------------------------------------------------ lifecycle (core)
    async def start(self) -> None:
        self._lock = asyncio.Lock()
        self._register_commands()
        self.core.settings.on_change(self._on_settings)
        self._started = True
        for mid in list(self.entries):
            if self.wanted(mid):
                await self._start(mid)
        self._poll = asyncio.get_running_loop().create_task(self._poll_loop(), name="modules-status")

    async def stop(self) -> None:
        self._started = False
        self.core.settings.off_change(self._on_settings)
        if self._poll is not None:
            self._poll.cancel()
            self._poll = None
        for t in list(self._pending):
            t.cancel()
        for mid in reversed(list(self.entries)):
            if self.entries[mid].running:
                await self._stop(mid, "shutdown")

    # ------------------------------------------------------------------ enable / disable
    async def enable(self, module_id: str) -> dict:
        if module_id not in self.entries:
            raise KeyError(f"unknown module {module_id!r}")
        await self._set_enabled(module_id, True)
        async with self._guard():
            await self._start(module_id)
        await self._changed()
        return self.info(module_id)

    async def disable(self, module_id: str) -> dict:
        if module_id not in self.entries:
            raise KeyError(f"unknown module {module_id!r}")
        await self._set_enabled(module_id, False)
        async with self._guard():
            if self.entries[module_id].running:
                await self._stop(module_id, "disabled")
            for other, e in list(self.entries.items()):     # modules that needed this one
                if e.running and module_id in (e.module.requires.modules or []):
                    await self._stop(other, f"needs {module_id}")
        await self._changed()
        return self.info(module_id)

    async def _set_enabled(self, module_id: str, on: bool) -> None:
        new = self.core.settings.update({"modules": {"enabled": {module_id: bool(on)}}})
        self._enabled_seen = self._enabled_map()
        await self.hub.emit("settings", {"settings": new.model_dump()})

    def _guard(self):
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    # ------------------------------------------------------------------ start / stop one
    async def _start(self, module_id: str, _chain: tuple = ()) -> bool:
        e = self.entries[module_id]
        if e.running:
            return True
        m = e.module
        for dep in m.requires.modules or []:          # start what it needs first (if wanted)
            if dep in self.entries and dep not in _chain and self.wanted(dep) and not self.is_running(dep):
                await self._start(dep, _chain + (module_id,))
        e.missing = missing_requirements(m.requires, set(self.running_ids()))
        if e.missing:
            e.error = ""
            log.info("module %s not started: %s", module_id, "; ".join(e.missing))
            self.status_changed(module_id)
            return False
        ctx = ModuleContext(self, m)
        hub, store = self.hub, self.core.settings
        snap = (set(hub.handlers), list(hub._event_listeners), list(getattr(store, "_listeners", [])),
                list(hub.frame_handlers))
        try:
            for dotted in m.tools or []:
                self._import_tool_module(m, dotted)
            for spec in m.cards or []:
                spec.owner = module_id
                e.unregister.append(card_registry.register(spec))
            await asyncio.wait_for(m.start(ctx), START_TIMEOUT_S)
        except asyncio.CancelledError:
            self._adopt(ctx, snap)
            await self._safe_teardown(e, ctx)
            raise
        except Exception as ex:  # noqa: BLE001 - includes timeouts; never take the core down
            self._adopt(ctx, snap)
            await self._safe_teardown(e, ctx)
            e.error = (f"Took longer than {START_TIMEOUT_S:.0f}s to start." if isinstance(ex, asyncio.TimeoutError)
                       else f"{type(ex).__name__}: {ex}")
            log.exception("module %s failed to start", module_id)
            self.status_changed(module_id)
            return False
        self._adopt(ctx, snap)
        e.ctx, e.running, e.error, e.started_at = ctx, True, "", time.time()
        log.info("module %s started", module_id)
        self.status_changed(module_id)
        return True

    def _adopt(self, ctx: ModuleContext, snap) -> None:
        """Track what the module (or the services it started) registered directly on the hub /
        settings store, so stopping the module removes it too."""
        handlers, listeners, slisteners, frames = snap
        hub, store = self.hub, self.core.settings
        for name in hub.handlers:
            if name not in handlers and name not in ctx._commands:
                ctx._commands.append(name)
        for fn in hub._event_listeners:
            if fn not in listeners and fn not in ctx._listeners:
                ctx._listeners.append(fn)
        for fn in getattr(store, "_listeners", []):
            if fn not in slisteners and fn not in ctx._settings_listeners:
                ctx._settings_listeners.append(fn)
        for fn in hub.frame_handlers:
            if fn not in frames:
                ctx.add_cleanup(lambda fn=fn: hub.off_frame(fn))

    async def _safe_teardown(self, e: _Entry, ctx: ModuleContext) -> None:
        try:
            await ctx._teardown()
        except Exception:
            log.exception("module %s teardown failed", e.module.id)
        for unreg in e.unregister:
            try:
                unreg()
            except Exception:
                pass
        e.unregister.clear()

    async def _stop(self, module_id: str, reason: str = "") -> None:
        e = self.entries[module_id]
        ctx = e.ctx
        e.running = False
        if ctx is None:
            return
        try:
            await asyncio.wait_for(e.module.stop(ctx), STOP_TIMEOUT_S)
        except Exception:
            log.exception("module %s stop() failed", module_id)
        await self._safe_teardown(e, ctx)
        e.ctx = None
        e.started_at = None
        log.info("module %s stopped%s", module_id, f" ({reason})" if reason else "")
        self.status_changed(module_id)

    async def restart(self, module_id: str) -> dict:
        async with self._guard():
            if self.entries[module_id].running:
                await self._stop(module_id, "restart")
            if self.wanted(module_id):
                await self._start(module_id)
        await self._changed()
        return self.info(module_id)

    # ------------------------------------------------------------------ user modules (hot-swap)
    @staticmethod
    def _import_tool_module(m: Module, dotted: str):
        """Import one of MODULE.tools: absolute ("connor.modules.x.tools") or relative to the
        module's package (".tools" - what user modules use)."""
        if dotted.startswith("."):
            package = type(m).__module__.rsplit(".", 1)[0]
            return importlib.import_module(dotted, package=package)
        return importlib.import_module(dotted)

    def is_user(self, module_id: str) -> bool:
        e = self.entries.get(module_id)
        return bool(e and e.module.package)

    def _load_user_modules(self, taken: set[str]) -> list[Module]:
        out = []
        for folder in pkg.user_dirs(self.user_root):
            m = self._load_user(folder, taken | {x.id for x in out})
            if m is not None:
                out.append(m)
        return out

    def _load_user(self, folder: Path, taken: set[str]) -> Module | None:
        """Import one user module folder; a failure is recorded (shown as a broken module)."""
        name = folder.name
        try:
            man = pkg.read_manifest(folder)
        except pkg.PackageError as e:
            self.user_errors[name] = {"error": str(e), "path": str(folder)}
            return None
        if man.id in taken or man.id in discover():
            self.user_errors[name] = {"error": f"the id '{man.id}' is already used by another module",
                                      "path": str(folder), "manifest": man.model_dump()}
            return None
        try:
            m, _ = pkg.load(folder)
        except pkg.PackageError as e:
            log.warning("user module %s failed to load: %s", name, e)
            self.user_errors[name] = {"error": str(e), "path": str(folder), "manifest": man.model_dump()}
            return None
        self.user_errors.pop(name, None)
        log.info("user module %s %s loaded from %s", m.id, man.version, folder)
        return m

    def _register_user(self, m: Module) -> None:
        self.entries[m.id] = _Entry(m)
        self.entries = dict(sorted(self.entries.items(), key=lambda kv: _order(kv[1].module)))
        register_settings_models([m])
        try:
            self.core.settings.revalidate()
        except Exception:
            log.exception("revalidating settings for %s failed", m.id)
        self._sections = self._section_dumps()

    def _unload_user(self, module_id: str) -> None:
        """Forget a (stopped) user module: tools, settings model, secrets, imported code."""
        from .. import config, secrets
        from ..tools.base import registry
        self.entries.pop(module_id, None)
        for t in registry.of_module(module_id):
            registry.remove(t.name)
        config.register_module_settings(module_id, None)
        try:
            secrets.sync_owned(module_id, {})
        except Exception:
            log.debug("forgetting secrets of %s failed", module_id, exc_info=True)
        self._last_status.pop(module_id, None)
        gone = pkg.purge(module_id)
        log.info("user module %s unloaded (%d imports purged)", module_id, len(gone))

    def _user_folder(self, module_id: str) -> Path | None:
        e = self.entries.get(module_id)
        if e is not None and e.module.package:
            return Path(e.module.package["path"])
        info = self.user_errors.get(module_id)
        return Path(info["path"]) if info else None

    async def validate(self, source: str) -> dict:
        """Check a module folder or .zip (scripts/check_module.py in a subprocess)."""
        from .check import run_check
        src = Path(str(source or "")).expanduser()
        if not src.exists():
            return {"ok": False, "errors": [f"{src} doesn't exist"], "warnings": [], "notes": []}
        if src.is_dir():
            return await run_check(src)
        try:
            staged = await asyncio.to_thread(pkg.stage, src, self.user_root)
        except pkg.PackageError as e:
            return {"ok": False, "errors": [str(e)], "warnings": [], "notes": []}
        try:
            return await run_check(staged)
        finally:
            pkg.discard(staged)

    def _install_confirm_text(self, man, report: dict, files: int, replacing: str | None) -> tuple[str, str]:
        lines = [f"{man.name} {man.version}  (id {man.id})",
                 f"Made by: {man.author or 'unknown'}" + (" · created by the coding agent" if man.created_by == "coding_agent" else ""),
                 man.description or "",
                 f"Files: {files}",
                 "Python packages: " + (", ".join(man.requires.python) + " (pip, into its own .deps folder)"
                                        if man.requires.python else "none"),
                 "Keys it asks for: " + (", ".join(man.requires.secrets) if man.requires.secrets else "none")]
        if replacing:
            lines.append(f"Replaces the installed version {replacing} (its settings are kept).")
        if report.get("warnings"):
            lines.append("Check warnings:\n  " + "\n  ".join(report["warnings"][:8]))
        lines.append("A module runs with the same permissions as Connor: it can read and change your files and "
                     "use your keys. Install only modules you trust.")
        return f"Install the module {man.name}?", "\n".join(x for x in lines if x)

    async def install(self, source: str, enable: bool = True, confirm: bool = True,
                      created_by: str | None = None, deps_runner=None) -> dict:
        """validate -> confirm -> copy/extract into modules/<id>/ -> Python packages -> full check
        -> import -> settings model -> (enable). No restart."""
        from .check import run_check, static_check
        src = Path(str(source or "")).expanduser()
        if not src.exists():
            return {"ok": False, "error": f"{src} doesn't exist"}
        if self._installing:
            return {"ok": False, "error": "another module install is still running"}
        self._installing = True
        staged = None
        try:
            try:
                staged = await asyncio.to_thread(pkg.stage, src, self.user_root)
                man = pkg.read_manifest(staged)
            except (pkg.PackageError, OSError) as e:
                return {"ok": False, "error": str(e)}
            if created_by and not man.created_by:
                raw = json.loads((staged / pkg.MANIFEST).read_text(encoding="utf-8"))
                raw["created_by"] = created_by
                (staged / pkg.MANIFEST).write_text(json.dumps(raw, indent=2), encoding="utf-8")
                man = pkg.read_manifest(staged)
            if man.id in discover():
                return {"ok": False, "error": f"'{man.id}' is a built-in module's id - the module needs another id"}
            if man.id in self.entries and not self.is_user(man.id):
                return {"ok": False, "error": f"the id '{man.id}' is already used"}
            replacing = None
            if self.is_user(man.id):
                replacing = self.entries[man.id].module.version
                if Path(self.entries[man.id].module.package["path"]).resolve() == src.resolve():
                    return {"ok": False, "error": "that is the installed folder itself - use Reload"}
            report = (await asyncio.to_thread(static_check, staged)).to_dict()
            if report["errors"]:
                report["ok"] = False
                return {"ok": False, "id": man.id, "error": "the module didn't pass its check", "report": report}
            if confirm:
                title, detail = self._install_confirm_text(man, report, pkg.file_count(staged), replacing)
                ok = await self.hub.confirm(title, detail, kind="module_install", timeout=180,
                                            spoken=f"Install the module {man.name}? It runs with the same "
                                                   "permissions as Connor. Say yes or no.")
                if not ok:
                    return {"ok": False, "declined": True, "id": man.id, "error": "not installed - the user said no"}
            await self._install_event("installing", man.id, line=f"Installing {man.name} {man.version}")
            if man.requires.python:
                try:
                    await asyncio.to_thread(pkg.install_deps, staged, man.requires.python,
                                            lambda line: self.hub.emit_threadsafe(
                                                "modules.install", {"stage": "progress", "id": man.id, "line": line}),
                                            deps_runner)
                except pkg.PackageError as e:
                    return {"ok": False, "id": man.id, "error": str(e)}
            report = await run_check(staged)
            if not report.get("ok"):
                return {"ok": False, "id": man.id, "error": "the module didn't pass its check", "report": report}
            if replacing:
                await self.uninstall(man.id, keep_settings=True)
            folder = await asyncio.to_thread(pkg.commit, staged, self.user_root, man.id)
            staged = None
            m = self._load_user(folder, set(self.entries))
            if m is None:
                await self._changed()
                return {"ok": False, "id": man.id, "error": self.user_errors.get(man.id, {}).get("error", "load failed"),
                        "report": report}
            self._register_user(m)
            info = await self.enable(m.id) if enable else self.info(m.id)
            if not enable:
                await self._changed()
            await self._install_event("done", m.id, report=report)
            return {"ok": True, "id": m.id, "report": report, "module": info, "replaced": replacing}
        finally:
            self._installing = False
            if staged is not None:
                pkg.discard(staged)

    async def _install_event(self, stage: str, module_id: str, **kw) -> None:
        await self.hub.emit("modules.install", {"stage": stage, "id": module_id, **kw})

    async def uninstall(self, module_id: str, confirm: bool = False, keep_settings: bool = True) -> dict:
        """Stop a user module, unregister everything it added, purge its code and move its folder
        to data/modules_trash/<id>-<time>/ (settings section kept, plus a copy there)."""
        folder = self._user_folder(module_id)
        if folder is None:
            if module_id in self.entries:
                return {"ok": False, "error": f"'{module_id}' is built in - it can be turned off, not removed"}
            return {"ok": False, "error": f"no user module '{module_id}'"}
        e = self.entries.get(module_id)
        name = e.module.name if e else module_id
        if confirm:
            ok = await self.hub.confirm(f"Remove the module {name}?",
                                        f"Moves Connor/modules/{module_id} to the trash folder "
                                        f"({self.trash_root}); its settings are kept.", kind="module_uninstall",
                                        spoken=f"Remove the module {name}? Say yes or no.")
            if not ok:
                return {"ok": False, "declined": True, "error": "not removed - the user said no"}
        async with self._guard():
            if e is not None and e.running:
                await self._stop(module_id, "uninstall")
            if e is not None:
                self._unload_user(module_id)
            self.user_errors.pop(module_id, None)
        section = self.core.settings.s.modules.section(module_id)
        section = section.model_dump() if hasattr(section, "model_dump") else section
        if not keep_settings:
            self.core.settings.update({"modules": {module_id: {}}})
        out = await asyncio.to_thread(pkg.trash, folder, self.trash_root, module_id, section)
        await self._changed()
        return {"ok": True, "id": module_id, "trash": str(out)}

    async def reload(self, module_id: str) -> dict:
        """Stop, unload and import a user module again from its folder (picks up code edits)."""
        folder = self._user_folder(module_id)
        if folder is None:
            return {"ok": False, "error": f"no user module '{module_id}' (built-in modules need a Connor restart)"}
        wanted = self.wanted(module_id)
        async with self._guard():
            e = self.entries.get(module_id)
            if e is not None and e.running:
                await self._stop(module_id, "reload")
            if e is not None:
                self._unload_user(module_id)
            m = self._load_user(folder, set(self.entries))
            if m is not None:
                self._register_user(m)
                if wanted:
                    await self._start(m.id)
        await self._changed()
        if m is None:
            return {"ok": False, "id": module_id, "error": self.user_errors.get(folder.name, {}).get("error", "load failed")}
        return {"ok": True, "id": module_id, "module": self.info(module_id)}

    async def rescan(self) -> dict:
        """Load user module folders that appeared in Connor/modules (nothing is enabled)."""
        new = []
        for folder in pkg.user_dirs(self.user_root):
            if folder.name in self.entries or folder.name in self.user_errors:
                continue
            m = self._load_user(folder, set(self.entries))
            if m is not None:
                self._register_user(m)
                new.append(m.id)
        await self._changed()
        return {"ok": True, "new": new, "errors": dict(self.user_errors)}

    async def create(self, description: str, module_id: str | None = None) -> dict:
        """Have the coding agent write a new module in Connor/modules-dev/<id>/; when it finishes,
        check it and offer to install it (see workspace.py)."""
        from . import workspace
        return await workspace.create_with_agent(self, description, module_id)

    # ------------------------------------------------------------------ settings / secrets
    def _on_settings(self, new, changed: set[str]) -> None:
        if "modules" not in changed:
            return
        sections = self._section_dumps()
        old_sections, self._sections = self._sections, sections
        for mid, dump in sections.items():
            if dump == old_sections.get(mid):
                continue
            e = self.entries[mid]
            if e.running and e.ctx is not None:
                try:
                    old_obj = e.module.settings_model.model_validate(old_sections.get(mid) or {}) \
                        if e.module.settings_model else old_sections.get(mid)
                    e.module.on_settings(e.ctx, new.modules.section(mid), old_obj)
                except Exception:
                    log.exception("module %s on_settings failed", mid)
            self.status_changed(mid)
        enabled = self._enabled_map()
        if enabled != self._enabled_seen:            # settings.update({"modules": {"enabled": ...}})
            self._enabled_seen = enabled
            self._schedule(self._reconcile())

    async def _reconcile(self) -> None:
        async with self._guard():
            for mid in list(self.entries):
                want, run = self.wanted(mid), self.is_running(mid)
                if want and not run:
                    await self._start(mid)
                elif run and not want:
                    await self._stop(mid, "disabled")
        await self._changed()

    def _schedule(self, coro) -> None:
        loop = self.hub.loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and (loop is None or running is loop):
            t = running.create_task(coro)
            self._pending.add(t)
            t.add_done_callback(self._pending.discard)
        elif loop is not None and loop.is_running():
            asyncio.run_coroutine_threadsafe(coro, loop)
        else:
            coro.close()

    async def on_secrets_changed(self, name: str) -> None:
        retry = False
        for mid, e in list(self.entries.items()):
            if e.running and e.ctx is not None:
                try:
                    r = e.module.on_secrets_changed(e.ctx, name)
                    if inspect.isawaitable(r):
                        await r
                except Exception:
                    log.exception("module %s on_secrets_changed failed", mid)
            elif self.wanted(mid) and name in (e.module.requires.secrets or []):
                retry = True
        if retry and self._started:
            await self._reconcile()
        else:
            for mid in list(self.entries):
                self.status_changed(mid)

    # ------------------------------------------------------------------ contributions
    def prompt_fragments(self) -> list[str]:
        out = []
        for mid in sorted(self.running_ids()):
            e = self.entries[mid]
            try:
                t = e.module.prompt(e.ctx)
            except Exception:
                log.exception("module %s prompt() failed", mid)
                continue
            if t and str(t).strip():
                out.append(str(t).strip())
        return out

    def turn_hints(self, text: str) -> list[str]:
        out = []
        for mid in sorted(self.running_ids()):
            e = self.entries[mid]
            try:
                t = e.module.turn_hint(e.ctx, text)
            except Exception:
                log.exception("module %s turn_hint() failed", mid)
                continue
            if t and str(t).strip():
                out.append(str(t).strip()[:1500])
        return out

    def _words(self, attr: str) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for mid in self.running_ids():
            e = self.entries[mid]
            try:
                words = getattr(e.module, attr)(e.ctx) or []
            except Exception:
                log.debug("module %s %s() failed", mid, attr, exc_info=True)
                continue
            for w in words:
                w = str(w or "").strip()
                if w and w.casefold() not in seen:
                    seen.add(w.casefold())
                    out.append(w)
        return out

    def vocab_words(self) -> list[str]:
        return self._words("vocab_words")

    def vocab_bias(self) -> list[str]:
        return self._words("vocab_bias")

    # ------------------------------------------------------------------ status
    def status_of(self, module_id: str) -> dict:
        e = self.entries[module_id]
        if e.running and e.ctx is not None:
            st = None
            try:
                st = e.module.status(e.ctx)
            except Exception as ex:
                st = Status("err", "Status check failed", f"{type(ex).__name__}: {ex}")
            if st is None:
                st = e.ctx._pushed_status or Status("on", "Running")
            return Status.coerce(st).to_dict()
        if not self.wanted(module_id):
            return Status("off", "Off").to_dict()
        if e.missing:
            return Status("err", e.missing[0], "\n".join(e.missing)).to_dict()
        if e.error:
            return Status("err", "Failed to start", e.error).to_dict()
        return Status("warn", "Starting" if not self._started else "Not running").to_dict()

    def status_changed(self, module_id: str) -> None:
        """Re-read a module's status and emit `modules.status` if it changed (any thread)."""
        if module_id not in self.entries:
            return
        try:
            st = self.status_of(module_id)
        except Exception:
            return
        if self._last_status.get(module_id) == st:
            return
        self._last_status[module_id] = st
        if self.hub.loop is not None:
            self.hub.emit_threadsafe("modules.status", {"id": module_id, "status": st,
                                                        "running": self.is_running(module_id),
                                                        "enabled": self.wanted(module_id)})

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(STATUS_POLL_S)
            for mid in list(self.entries):
                if self.entries[mid].running:
                    self.status_changed(mid)

    # ------------------------------------------------------------------ info
    def info(self, module_id: str) -> dict:
        e = self.entries[module_id]
        m = e.module
        from .. import secrets
        from ..tools import registry
        model = m.settings_model
        try:
            schema = model.model_json_schema() if model is not None else None
        except Exception:
            schema = None
        missing = e.missing if not e.running else []
        if not e.running and not missing:
            missing = missing_requirements(m.requires, set(self.running_ids()))
        return {
            "id": m.id, "name": m.name or m.id, "description": m.description, "version": m.version,
            "default_enabled": m.default_enabled, "enabled": self.wanted(m.id), "running": e.running,
            "available": not missing, "missing": missing, "error": e.error,
            "status": self.status_of(m.id),
            "requires": {"python": list(m.requires.python or []), "secrets": list(m.requires.secrets or []),
                         "modules": list(m.requires.modules or []), "platform": m.requires.platform},
            "secrets": [{"name": n, "label": lbl, "set": bool(secrets.get(n))} for n, lbl in (m.secrets or {}).items()],
            "tools": sorted(t.name for t in registry.of_module(m.id)),
            "settings_schema": schema, "ui": dict(m.ui or {}),
            **self._package_info(m),
        }

    def _package_info(self, m: Module) -> dict:
        if not m.package:
            return {"builtin": True, "user": False, "removable": False}
        man = m.package["manifest"]
        folder = Path(m.package["path"])
        out = {"builtin": False, "user": True, "removable": True, "path": str(folder), "author": man.author,
               "created_by": man.created_by, "ui_url": None, "ui_version": None}
        ui = folder / man.ui if man.ui else None
        if ui is not None and ui.is_file():
            out["ui_url"] = f"/modules/{m.id}/ui.js"
            out["ui_version"] = f"{ui.stat().st_mtime_ns:x}"
        return out

    def ui_file(self, module_id: str) -> Path | None:
        """The ui.js of an installed user module (for the core's /modules/<id>/ui.js route)."""
        e = self.entries.get(module_id)
        if e is None or not e.module.package:
            return None
        man = e.module.package["manifest"]
        if not man.ui:
            return None
        folder = Path(e.module.package["path"])
        f = folder / man.ui
        return f if f.is_file() and pkg.is_inside(f, folder) else None

    def list(self) -> list[dict]:
        out = []
        for mid in list(self.entries):
            try:
                out.append(self.info(mid))
            except Exception as ex:
                log.exception("module info %s failed", mid)
                out.append({"id": mid, "name": mid, "enabled": self.wanted(mid), "running": False,
                            "status": Status("err", "Broken", repr(ex)).to_dict()})
        for name, err in discovery_errors.items():
            if name not in self.entries:
                out.append({"id": name, "name": name, "description": "This module failed to load.",
                            "enabled": False, "running": False, "available": False, "missing": [err],
                            "error": err, "status": Status("err", "Failed to load", err).to_dict(),
                            "broken": True, "ui": {}, "builtin": True, "user": False, "removable": False})
        for name, info in self.user_errors.items():
            if name in self.entries:
                continue
            man = info.get("manifest") or {}
            err = info["error"]
            out.append({"id": name, "name": man.get("name") or name, "version": man.get("version", ""),
                        "description": man.get("description") or "This module failed to load.",
                        "enabled": self.wanted_raw(name), "running": False, "available": False, "missing": [err],
                        "error": err, "status": Status("err", "Failed to load", err[:200]).to_dict(),
                        "broken": True, "ui": {}, "builtin": False, "user": True, "removable": True,
                        "path": info.get("path", ""), "author": man.get("author", ""),
                        "created_by": man.get("created_by", ""), "tools": [], "secrets": []})
        return out

    def wanted_raw(self, module_id: str) -> bool:
        return bool(self.core.settings.s.modules.enabled.get(module_id, False))

    async def _changed(self) -> None:
        await self.hub.emit("modules.changed", {"modules": self.list()})

    # ------------------------------------------------------------------ hub commands
    def _register_commands(self) -> None:
        hub = self.hub

        @hub.command("modules.list")
        def _list(data, client):
            return {"modules": self.list()}

        @hub.command("modules.enable")
        async def _enable(data, client):
            return await self.enable(str((data or {}).get("id") or ""))

        @hub.command("modules.disable")
        async def _disable(data, client):
            return await self.disable(str((data or {}).get("id") or ""))

        @hub.command("modules.restart")
        async def _restart(data, client):
            mid = str((data or {}).get("id") or "")
            if mid not in self.entries:
                raise KeyError(f"unknown module {mid!r}")
            return await self.restart(mid)

        def arg(data, key):
            return str((data or {}).get(key) or "").strip()

        @hub.command("modules.install")
        async def _install(data, client):
            return await self.install(arg(data, "path"), enable=bool((data or {}).get("enable", True)))

        @hub.command("modules.uninstall")
        async def _uninstall(data, client):
            return await self.uninstall(arg(data, "id"), confirm=bool((data or {}).get("confirm", False)))

        @hub.command("modules.reload")
        async def _reload(data, client):
            return await self.reload(arg(data, "id"))

        @hub.command("modules.validate")
        async def _validate(data, client):
            return await self.validate(arg(data, "path"))

        @hub.command("modules.rescan")
        async def _rescan(data, client):
            return await self.rescan()

        @hub.command("modules.create")
        async def _create(data, client):
            return await self.create(arg(data, "description"), arg(data, "id") or None)

        @hub.command("modules.workspace")
        def _workspace(data, client):
            from . import workspace
            ws = workspace.ensure_workspace()
            return {"path": str(ws), "modules_dir": str(self.user_root), "agents_md": str(ws / "AGENTS.md"),
                    "ready": workspace.agent_ready(self.core)}

        @hub.command("modules.status")
        def _status(data, client):
            mid = (data or {}).get("id")
            if mid:
                return {"id": mid, "status": self.status_of(str(mid)), "running": self.is_running(str(mid)),
                        "enabled": self.wanted(str(mid))}
            return {"statuses": {i: self.status_of(i) for i in self.entries}}
