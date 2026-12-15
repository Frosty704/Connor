"""Fixtures for module-manager tests: a small real core (Hub + SettingsStore in a temp dir)."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import pytest_asyncio

from connor.config import SettingsStore
from connor.hub import Hub


class MiniCore:
    """Enough of connor.core.Core for the module manager: hub, settings, services, file_url."""

    def __init__(self, tmp: Path):
        self.hub = Hub()
        self.hub.core = self
        self.settings = SettingsStore(tmp / "settings.json")
        self.services: dict = {}
        self.service_errors: dict = {}
        self.http = None
        self.port = 0
        self.token = "t"
        self.modules = None

    def file_url(self, path):
        return f"http://127.0.0.1:0/files/{Path(path).name}?token=t"


@pytest_asyncio.fixture
async def mini_core(tmp_path, monkeypatch):
    from connor import paths
    monkeypatch.setattr(paths, "DATA", tmp_path / "data")
    monkeypatch.setattr(paths, "CACHE", tmp_path / "data" / "cache")
    c = MiniCore(tmp_path)
    c.hub.bind_loop(asyncio.get_running_loop())
    yield c
    if c.modules is not None:
        await c.modules.stop()


def make_manager(core, *modules):
    from connor.modules import ModuleManager
    core.modules = ModuleManager(core, list(modules))
    return core.modules


@pytest.fixture
def manager_factory():
    return make_manager
