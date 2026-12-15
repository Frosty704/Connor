import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("CONNOR_NO_BG_INDEX", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest  # noqa: E402

from connor.config import Settings  # noqa: E402


class FakeCtx:
    """Stands in for ToolContext: scripted confirm answer, records cards/confirms."""

    def __init__(self, approve: bool = True, settings: Settings | None = None):
        self.approve = approve
        self.confirms: list[tuple[str, str, str]] = []
        self.cards: list[tuple[str, dict]] = []
        self._settings = settings or Settings()
        self.core = SimpleNamespace(file_url=lambda p: f"http://x/files/{Path(p).name}",
                                    settings=SimpleNamespace(s=self._settings))
        self.turn_id = "t1"

    @property
    def settings(self):
        return self._settings

    async def confirm(self, title, detail="", kind="generic"):
        self.confirms.append((title, detail, kind))
        return self.approve

    async def card(self, kind, data):
        self.cards.append((kind, data))
        return "card1"

    async def notify(self, *a, **k):
        pass

    async def run_sync(self, fn, *a, **kw):
        return await asyncio.to_thread(fn, *a, **kw)

    def file_url(self, path):
        return self.core.file_url(path)


@pytest.fixture
def ctx():
    return FakeCtx()


@pytest.fixture(autouse=True)
def _app_usage_tmp(tmp_path, monkeypatch):
    """open_app records launches; never write the real data/app_usage.json from tests."""
    from connor import app_usage
    monkeypatch.setattr(app_usage, "PATH", tmp_path / "app_usage.json")
    return app_usage.PATH


def run(coro):
    return asyncio.run(coro)
