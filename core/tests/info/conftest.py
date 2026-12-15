"""Fixtures for the info-tool tests: a minimal fake Core, fake HTTP session, temp DB/captures.

Live (network) tests are marked `@pytest.mark.live`; run them with `pytest tests/info -m live -s`
(or CONNOR_LIVE=1). Otherwise they are deselected/skipped.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import pytest_asyncio

from connor.config import SettingsStore
from connor.tools import load_all, registry
from connor.tools.base import ToolContext

# Card kind -> required data keys (docs/protocol.md "Cards").
CARD_KEYS = {
    "text": {"title", "body"},
    "images": {"query", "images"},
    "price": {"symbol", "name", "price", "currency", "change_pct", "change_abs", "spark", "source", "asset"},
    "weather": {"location", "now", "days", "units"},
    "fact_check": {"claim", "verdict", "summary", "sources"},
    "sources": {"sources"},
    "qr": {"mode", "text", "image_url", "is_url"},
    "capture": {"capture_id", "url", "prompt"},
    "ocr": {"text", "image_url"},
    "translation": {"source_lang", "target_lang", "original", "translated"},
    "timer": {"timer_id", "label", "due_ts", "kind"},
    "stopwatch": {"stopwatch_id", "label", "status", "banked_s", "run_ts", "laps", "updated_ts"},
    "list": {"title", "items"},
    "system": {"cpu_pct", "ram_pct", "gpu"},
    "song": {"title", "artist", "album", "year", "cover_url", "shazam_url", "apple_music_url", "spotify_url",
             "youtube_url", "source"},
}


def pytest_configure(config):
    config.addinivalue_line("markers", "live: hits real network APIs (run with CONNOR_LIVE=1)")


def pytest_collection_modifyitems(config, items):
    expr = config.getoption("markexpr", "") or ""
    if os.environ.get("CONNOR_LIVE") == "1" or ("live" in expr and "not live" not in expr):
        return
    skip = pytest.mark.skip(reason="live test: set CONNOR_LIVE=1 to run")
    here = Path(__file__).parent
    for it in items:
        if "live" in it.keywords and here in Path(str(it.fspath)).parents:
            it.add_marker(skip)


# --------------------------------------------------------------------------- fakes
class FakeHub:
    def __init__(self):
        self.cards: list[tuple[str, dict]] = []
        self.notifies: list[dict] = []
        self.events: list[tuple[str, dict]] = []

    async def emit(self, type, data=None):
        json.dumps(data)  # must be JSON-serialisable
        self.events.append((type, data))

    def emitted(self, type):
        return [d for t, d in self.events if t == type]

    async def card(self, kind, data, turn_id=None):
        assert kind in CARD_KEYS, f"unknown card kind {kind}"
        missing = CARD_KEYS[kind] - set(data)
        assert not missing, f"{kind} card missing {missing}"
        json.dumps(data)  # must be JSON-serialisable
        self.cards.append((kind, data))
        return f"card{len(self.cards)}"

    async def notify(self, title, text="", level="info", haptic=False, speak=False):
        self.notifies.append({"title": title, "text": text, "level": level, "haptic": haptic, "speak": speak})

    def kinds(self):
        return [k for k, _ in self.cards]


class FakeResp:
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload

    async def __aenter__(self):
        if isinstance(self.payload, BaseException):
            raise self.payload
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self, content_type=None):
        return self.payload

    async def text(self):
        return json.dumps(self.payload)


class FakeHTTP:
    """routes: list of (url_substring, value). value = payload | (status, payload) | callable(url, params) | Exception."""

    def __init__(self, routes=None):
        self.routes = list(routes or [])
        self.calls: list[tuple[str, dict | None]] = []

    def add(self, key, value):
        self.routes.insert(0, (key, value))

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        for key, val in self.routes:
            if key in url:
                if callable(val) and not isinstance(val, BaseException):
                    val = val(url, params or {})
                if isinstance(val, tuple):
                    return FakeResp(*val)
                return FakeResp(200, val)
        return FakeResp(404, {"error": f"no fake route for {url}"})


class FakeVoice:
    def __init__(self):
        self.said: list[str] = []

    async def say(self, text):
        self.said.append(text)


class FakeCore:
    def __init__(self, tmp: Path, http=None):
        self.hub = FakeHub()
        self.settings = SettingsStore(tmp / "settings.json")
        self.http = http
        self.services: dict = {}
        self.port = 0
        self.token = "t"

    def file_url(self, path):
        return f"http://test/files/{Path(path).name}"


# --------------------------------------------------------------------------- fixtures
@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Temp DB, capture store and cache for every test."""
    from connor import paths
    from connor.capture.store import store
    from connor.db import db

    db._conn and db._conn.close()
    monkeypatch.setattr(db, "_conn", None)
    monkeypatch.setattr(db, "path", tmp_path / "test.sqlite3")
    monkeypatch.setattr(store, "root", tmp_path / "captures")
    monkeypatch.setattr(paths, "CACHE", tmp_path / "cache")
    load_all()
    from connor.modules import import_tools
    import_tools()                     # module tools too (FakeCore has no module manager: all allowed)
    yield
    if db._conn:
        db._conn.close()
        db._conn = None


@pytest.fixture
def http():
    return FakeHTTP()


@pytest.fixture
def core(tmp_path, http):
    return FakeCore(tmp_path, http)


@pytest.fixture
def ctx(core):
    return ToolContext(core, "turn1")


@pytest_asyncio.fixture
async def live_core(tmp_path):
    import aiohttp
    c = FakeCore(tmp_path)
    c.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20),
                                   headers={"User-Agent": "Connor/0.1 (personal assistant; test)"})
    yield c
    await c.http.close()


async def call(core, name, **args):
    """Invoke a tool exactly like the agent does."""
    return await registry.call(core, name, args, turn_id="turn1")


def text_of(res) -> str:
    return "\n".join(b["text"] for b in res.blocks if b.get("type") == "text")
