"""Fixtures for persona tests: temp DB + data dir, real Hub, fake bridge / Anthropic / voice,
and a synthetic Discord data package generator (csv + json variants)."""
from __future__ import annotations

import asyncio
import csv
import dataclasses
import io
import json
import os
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

os.environ.setdefault("CONNOR_NO_BG_INDEX", "1")

from connor import paths  # noqa: E402
from connor.config import SettingsStore  # noqa: E402
from connor.db import db  # noqa: E402
from connor.hub import Hub  # noqa: E402

ME_ID, TOM_ID, LU_ID, STRANGER_ID = "111111111111111111", "222222222222222222", "333333333333333333", \
    "555555555555555555"
CH_TOM, CH_LU, CH_STRANGER, CH_GUILD, CH_TOM_OTHER = ("900000000000000001", "900000000000000002",
                                                          "900000000000000003", "900000000000000004",
                                                          "900000000000000005")


# --------------------------------------------------------------------------- fakes
class FakeBridge:
    def __init__(self):
        self.cb = None
        self.sent: list[tuple[str, str]] = []
        self.convs: dict[str, list[dict]] = {}
        self.fail_send = False
        self.status = {"connected": True, "fake": True}

    def on_incoming(self, cb):
        self.cb = cb

    async def recent_messages(self, friend, limit=30):
        return list(self.convs.get(friend.lower(), []))[-limit:]

    async def send(self, friend, text):
        if self.fail_send:
            return False
        self.sent.append((friend, text))
        self.convs.setdefault(friend.lower(), []).append(
            {"author": "me", "name": "Dana", "text": text, "ts": self._now(friend), "id": f"s{len(self.sent)}"})
        return True

    def _now(self, friend):
        conv = self.convs.get(friend.lower()) or []
        return (conv[-1]["ts"] + 1) if conv else 1_800_000_000.0

    def add(self, friend, author, text, ts=None, mid=None):
        conv = self.convs.setdefault(friend.lower(), [])
        m = {"author": author, "name": friend if author == "them" else "Dana", "text": text,
             "ts": ts if ts is not None else self._now(friend), "id": mid or f"m{sum(map(len, self.convs.values()))}"}
        conv.append(m)
        return m

    async def incoming(self, friend, text, **kw):
        m = self.add(friend, "them", text, **kw)
        await self.cb(friend, dict(m))
        return m


class FakeMessages:
    """`responder(kwargs) -> str` or a list of strings consumed in order."""

    def __init__(self, responder):
        self.responder = responder
        self.calls: list[dict] = []

    async def create(self, **kw):
        self.calls.append(kw)
        if callable(self.responder):
            text = self.responder(kw)
        else:
            text = self.responder.pop(0)
        return NS(content=[NS(type="text", text=text)], usage=NS(input_tokens=100, output_tokens=20),
                  stop_reason="end_turn")


class FakeLLM:
    def __init__(self, responder):
        self.messages = FakeMessages(responder)


def reply_json(messages, confidence=0.9, escalate=False, reason="casual"):
    return json.dumps({"messages": messages, "confidence": confidence, "escalate": escalate, "reason": reason})


class FakeVoice:
    def __init__(self):
        self.said: list[str] = []

    async def say(self, text):
        self.said.append(text)


class FakeCore:
    def __init__(self, tmp: Path):
        self.hub = Hub()
        self.hub.bind_loop(asyncio.get_running_loop())
        self.hub.core = self
        self.settings = SettingsStore(tmp / "settings.json")
        self.services: dict = {}
        self.events: list[tuple[str, dict]] = []
        self.hub.on_event(lambda t, d: self.events.append((t, d)))
        # The Ask wait (settings.confirm.ask_timeout_s) is 15 s at the least: a draft that nobody answers would
        # keep a test waiting that long, so these tests shorten the wait the hub reports.
        self.ask_wait_s = 0.3
        ask_policy = self.hub.confirm_policy
        self.hub.confirm_policy = lambda kind: dataclasses.replace(ask_policy(kind), ask_s=self.ask_wait_s)
        self.http = None
        self.port, self.token = 0, "t"

    def file_url(self, p):
        return f"file:///{p}"

    def of(self, type_):
        return [d for t, d in self.events if t == type_]

    def cards(self, kind):
        return [d["data"] for t, d in self.events if t == "card" and d["kind"] == kind]


# --------------------------------------------------------------------------- fixtures
@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    if db._conn:
        db._conn.close()
    monkeypatch.setattr(db, "_conn", None)
    monkeypatch.setattr(db, "path", tmp_path / "test.sqlite3")
    monkeypatch.setattr(paths, "DATA", tmp_path / "data")
    from connor.modules.discord.persona import store
    store.ensure_schema()
    yield
    if db._conn:
        db._conn.close()
        db._conn = None


FRIENDS = [
    {"name": "tomfox", "user_id": TOM_ID, "auto_reply": True, "notes": "gaming buddy since school"},
    {"name": "lulu", "user_id": LU_ID, "auto_reply": False, "aliases": ["Lu"]},
]


@pytest.fixture
async def core(tmp_path):
    c = FakeCore(tmp_path)
    c.settings.update({"general": {"user_name": "Dana"},
                       "modules": {"discord": {"persona_enabled": True, "friends": FRIENDS, "reply_delay_s": [20, 90],
                                   "burst_wait_s": 0}}})
    return c


@pytest.fixture
def settings(core):
    return core.settings.s


# --------------------------------------------------------------------------- synthetic corpus
BASE = datetime(2025, 3, 1, 18, 0, tzinfo=timezone.utc)

TOM_CONV = [
    ("them", "yo you on tonight"), ("me", "ye"), ("me", "gimme like 10 min"),
    ("them", "did u see the patch notes"), ("me", "nah whats new"),
    ("them", "they nerfed the sniper again"), ("me", "lmao not again 😭"), ("me", "devs hate us fr"),
    ("them", "ranked later?"), ("me", "maybe idk"), ("me", "kinda tired ngl"),
    ("them", "bro that clutch last night"), ("me", "LMAO i was shaking"),
    ("them", "new skin is so ugly"), ("me", "nah its kinda clean"), ("me", "ur just mad u didnt get it"),
    ("them", "what u eating"), ("me", "pizza again lol"),
    ("them", "gg"), ("me", "gg wp"),
    ("them", "you seen the trailer"), ("me", "yeah it looks sick"), ("me", "hype fr"),
    ("them", "bro im so bad today"), ("me", "lmao same"), ("me", "we take those"),
]
LU_CONV = [
    ("them", "heyy how was ur week"), ("me", "it was ok lol"), ("me", "kinda busy"),
    ("them", "did u finish the book"), ("me", "almost!! like 2 chapters left"),
    ("them", "omg the ending tho"), ("me", "nooo dont spoil 😭"),
    ("them", "ok ok"), ("me", "ty lol"),
    ("them", "u watching the show tonight"), ("me", "probably yeah"),
    ("them", "the cat did the thing again"), ("me", "lmaooo"), ("me", "send pics"),
]


def conv_rows(conv, start: datetime, gap_s=40):
    t = start
    out = []
    for author, text in conv:
        out.append((author, text, t))
        t += timedelta(seconds=gap_s)
    return out


def _write_messages(folder: Path, rows, variant: str, id_base: int):
    folder.mkdir(parents=True, exist_ok=True)
    recs = [{"ID": str(id_base + i), "Timestamp": t.strftime("%Y-%m-%d %H:%M:%S.%f+00:00") if variant == "csv"
             else t.strftime("%Y-%m-%d %H:%M:%S"), "Contents": text, "Attachments": ""}
            for i, (text, t) in enumerate(rows)]
    if variant == "csv":
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=["ID", "Timestamp", "Contents", "Attachments"])
        w.writeheader()
        w.writerows(recs)
        (folder / "messages.csv").write_text(buf.getvalue(), encoding="utf-8")
    else:
        (folder / "messages.json").write_text(json.dumps(recs), encoding="utf-8")


def make_package(root: Path, variant: str = "csv", owner: str = "me") -> Path:
    """Synthetic Discord data package. csv variant = classic layout (messages/c<id>/messages.csv,
    numeric channel type); json variant = newer layout (Messages/<id>/messages.json, "DM" type)."""
    msgdir = root / ("messages" if variant == "csv" else "Messages")
    acc = root / ("account" if variant == "csv" else "Account")
    acc.mkdir(parents=True, exist_ok=True)
    pref = "c" if variant == "csv" else ""
    dm_type = 1 if variant == "csv" else "DM"
    tom = conv_rows(TOM_CONV, BASE)
    lu = conv_rows(LU_CONV, BASE + timedelta(days=3))
    if owner == "me":
        (acc / "user.json").write_text(json.dumps({"id": ME_ID, "username": "dana", "global_name": "Dana"}))
        index = {CH_TOM: "Direct Message with tomfox#0", CH_LU: "Direct Message with lulu",
                 CH_STRANGER: "Direct Message with randomguy", CH_GUILD: "general in Cool Server"}
        chans = [(CH_TOM, [ME_ID, TOM_ID], [(x, t) for a, x, t in tom if a == "me"], 10_000_000_000_000_000),
                 (CH_LU, [ME_ID, LU_ID], [(x, t) for a, x, t in lu if a == "me"], 20_000_000_000_000_000),
                 (CH_STRANGER, [ME_ID, STRANGER_ID], [("who is this", BASE)], 30_000_000_000_000_000)]
        guild = (CH_GUILD, [], [("hello server", BASE)], 40_000_000_000_000_000)
    else:   # tomfox's own package
        (acc / "user.json").write_text(json.dumps({"id": TOM_ID, "username": "tomfox"}))
        index = {CH_TOM: "Direct Message with dana", CH_TOM_OTHER: "Direct Message with someoneelse"}
        chans = [(CH_TOM, [TOM_ID, ME_ID], [(x, t) for a, x, t in tom if a == "them"], 50_000_000_000_000_000),
                 (CH_TOM_OTHER, [TOM_ID, STRANGER_ID], [("private stuff with someone else", BASE)],
                  60_000_000_000_000_000)]
        guild = None
    msgdir.mkdir(parents=True, exist_ok=True)
    (msgdir / "index.json").write_text(json.dumps(index))
    for cid, recips, rows, idb in chans:
        folder = msgdir / f"{pref}{cid}"
        _write_messages(folder, rows, variant, idb)
        (folder / "channel.json").write_text(json.dumps({"id": cid, "type": dm_type, "recipients": recips}))
    if guild:
        cid, _, rows, idb = guild
        folder = msgdir / f"{pref}{cid}"
        _write_messages(folder, rows, variant, idb)
        (folder / "channel.json").write_text(json.dumps({"id": cid, "type": 0 if variant == "csv" else "GUILD_TEXT",
                                                         "guild": {"id": "1", "name": "Cool Server"}}))
    return root


def zip_dir(src: Path, dest: Path) -> Path:
    with zipfile.ZipFile(dest, "w") as z:
        for p in src.rglob("*"):
            if p.is_file():
                z.write(p, p.relative_to(src).as_posix())
    return dest


async def make_service(core, bridge=None, llm=None):
    from connor.modules.discord.persona.service import PersonaService
    if bridge is not None:
        core.services["discord_bridge"] = bridge
    svc = PersonaService(core)
    await svc.start()
    core.services["persona"] = svc
    svc.llm_client = llm
    svc.sleeps = []

    async def fast_sleep(s):
        svc.sleeps.append(s)
        await asyncio.sleep(0)
    svc._sleep = fast_sleep
    return svc
