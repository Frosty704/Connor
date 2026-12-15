"""Test helpers for modules (public API, for a module's tests/ only).

    from connor.modules.testing import harness

    async def test_start_and_tool():
        async with harness(__file__, settings={"minutes": 5}) as h:
            r = await h.call("focus_start", minutes=25)
            assert not r.is_error and "25" in r.text
            assert h.status()["led"] == "on"
            assert h.cards[-1][0] == "focus_timer"

`harness(path)` loads the module folder that contains `path` (a test file or the folder itself)
into a throwaway Connor core (temporary settings and data folder, a real hub, no network, no
voice), turns it on and stops it again afterwards. Confirmations are answered with
`h.answers` (default: yes), spoken text lands in `h.said`, cards in `h.cards`, hub events in
`h.events`.
"""
from __future__ import annotations

import asyncio
import contextlib
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class CallResult:
    text: str
    is_error: bool
    blocks: list = field(default_factory=list)


def module_folder(path: str | Path) -> Path:
    p = Path(path).resolve()
    for d in [p] + list(p.parents):
        if (d / "module.json").is_file():
            return d
    raise FileNotFoundError(f"no module.json at or above {path}")


def load(path: str | Path):
    """Import the module folder containing `path` -> its MODULE."""
    from .package import load as _load
    return _load(module_folder(path))[0]


class _Voice:
    name = "voice"

    def __init__(self, said: list) -> None:
        self._said = said

    async def say(self, text: str) -> None:
        self._said.append(text)


class _Core:
    def __init__(self, tmp: Path) -> None:
        from ..config import SettingsStore
        from ..hub import Hub
        self.hub = Hub()
        self.hub.core = self
        self.settings = SettingsStore(tmp / "settings.json")
        self.services: dict = {}
        self.service_errors: dict = {}
        self.http = None
        self.port = 0
        self.token = "test"
        self.modules = None

    def file_url(self, path) -> str:
        return f"http://127.0.0.1:0/files/{Path(path).name}?token=test"


class Harness:
    def __init__(self, core: _Core, module, manager) -> None:
        self.core, self.module, self.manager = core, module, manager
        self.events: list[tuple[str, dict]] = []
        self.cards: list[tuple[str, dict]] = []
        self.said: list[str] = []
        self.answers: list[bool] = []            # confirm answers, in order (default yes)

    @property
    def settings(self):
        return self.core.settings.s.modules.section(self.module.id)

    async def call(self, tool: str, **args) -> CallResult:
        from ..tools.base import registry
        r = await registry.call(self.core, tool, args, turn_id="test")
        text = "\n".join(b.get("text", "") for b in r.blocks if isinstance(b, dict) and b.get("type") == "text")
        return CallResult(text, r.is_error, list(r.blocks))

    async def command(self, name: str, data: dict | None = None) -> Any:
        r = self.core.hub.handlers[name](data or {}, None)
        return await r if asyncio.iscoroutine(r) else r

    def status(self) -> dict:
        return self.manager.status_of(self.module.id)

    def prompt(self) -> str:
        return "\n".join(self.manager.prompt_fragments())

    def tools(self) -> list[str]:
        from ..tools.base import registry
        return sorted(t.name for t in registry.of_module(self.module.id))

    async def update_settings(self, patch: dict) -> None:
        self.core.settings.update({"modules": {self.module.id: patch}})
        await asyncio.sleep(0.05)

    def service(self, name: str):
        return self.core.services.get(name)


@contextlib.asynccontextmanager
async def harness(path: str | Path, settings: dict | None = None, secrets: dict | None = None):
    """Run the module containing `path` in a throwaway core (see the module docstring)."""
    from .. import paths
    from .. import secrets as secret_store
    from . import ModuleManager
    with tempfile.TemporaryDirectory(prefix="connor-module-test-") as tmp:
        tmp = Path(tmp)
        saved = (paths.DATA, paths.CACHE)
        paths.DATA, paths.CACHE = tmp / "data", tmp / "data" / "cache"
        fake_secrets = dict(secrets or {})
        real_get = secret_store.get
        secret_store.get = lambda name: fake_secrets.get(name) or None
        try:
            module = load(path)
            core = _Core(tmp)
            core.hub.bind_loop(asyncio.get_running_loop())
            h = None
            mm = ModuleManager(core, [module])
            core.modules = mm
            core.settings.update({"modules": {"enabled": {module.id: True}, **({module.id: settings} if settings else {})}})
            said: list[str] = []
            core.services["voice"] = _Voice(said)

            async def confirm(title, detail="", kind="generic", timeout=None, auto_approve_s=None, spoken=None, extra=None,
                              **_kw):
                return "yes" if (h.answers.pop(0) if h.answers else True) else "no"
            core.hub.confirm_choice = confirm
            h = Harness(core, module, mm)
            h.said = said
            core.hub.on_event(lambda t, d: (h.events.append((t, d)),
                                            h.cards.append((d.get("kind"), d.get("data"))) if t == "card" else None))
            await mm.start()
            try:
                yield h
            finally:
                await mm.stop()
        finally:
            secret_store.get = real_get
            paths.DATA, paths.CACHE = saved
            try:
                from .package import purge
                purge(module_folder(path).name)
            except Exception:
                pass
