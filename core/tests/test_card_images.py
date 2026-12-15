"""Card PNGs: drawn only on request, through the UI over the hub, with clear errors."""
from __future__ import annotations

import asyncio
import base64
import os
import time

import pytest
from PIL import Image

from connor import cards, paths
from connor.agent import history
from connor.agent.service import SCHEMA
from connor.builtin import register_builtin_commands
from connor.card_images import MAX_FILES, NO_CARD, NO_UI, TOO_SLOW, CardImageError, CardImages, prune
from connor.db import db
from connor.hub import Client, Hub
from connor.tools.base import ToolContext
from connor.tools.info import card_image as tool


def png_bytes() -> bytes:
    import io
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), (0, 200, 0)).save(buf, "PNG")
    return buf.getvalue()


class FakeWS:
    closed = False

    def __init__(self):
        self.sent = []

    async def send_str(self, s):
        self.sent.append(s)


class Renderer:
    """Electron main on the other end of a hub socket."""

    def __init__(self, svc, answer=True, ok=True):
        self.svc, self.answer, self.ok = svc, answer, ok
        self.requests = []
        self.caps = {"card_render"}
        self.role = "devtool"

    async def send(self, msg):
        if msg["type"] != "card.render":          # every broadcast reaches a devtool client
            return
        self.requests.append(msg["data"])
        if not self.answer:
            return
        d = {"request_id": msg["data"]["request_id"], "ok": self.ok}
        d.update({"png_b64": base64.b64encode(png_bytes()).decode()} if self.ok else {"error": "boom"})
        self.svc._cmd_result(d, None)


class Core:
    def __init__(self, tmp):
        self.hub = Hub()
        self.hub.bind_loop(asyncio.get_running_loop())
        self.services = {}
        self.port, self.token = 1234, "tok"
        self.events = []
        self.hub.on_event(lambda t, d: self.events.append((t, d)))

    def file_url(self, p):
        return f"http://127.0.0.1:1234/files/{p.name}?token=tok"


@pytest.fixture
async def env(tmp_path, monkeypatch):
    if db._conn:
        db._conn.close()
    monkeypatch.setattr(db, "_conn", None)
    monkeypatch.setattr(db, "path", tmp_path / "t.sqlite3")
    monkeypatch.setattr(paths, "DATA", tmp_path / "data")
    db.ensure_schema(SCHEMA)
    history.migrate()
    core = Core(tmp_path)
    core.hub.on_event(history.record_event)
    svc = CardImages(core, folder=tmp_path / "cards")
    await svc.start()
    core.services["card_images"] = svc
    yield core, svc
    await svc.stop()
    if db._conn:
        db._conn.close()
        db._conn = None


WEATHER = {"location": "Springfield", "now": {"temp": 20}}


# --------------------------------------------------------------------------- never at creation
async def test_a_new_card_draws_nothing(env, tmp_path):
    core, svc = env
    r = Renderer(svc)
    core.hub.clients.add(r)
    await core.hub.card("weather", WEATHER)
    await core.hub.card("text", {"title": "t", "body": "b"})
    await asyncio.sleep(0.02)
    assert r.requests == [] and not (tmp_path / "cards").exists()


async def test_listing_recent_cards_draws_nothing(env):
    core, svc = env
    r = Renderer(svc)
    core.hub.clients.add(r)
    await core.hub.card("weather", WEATHER)
    assert (await svc.recent())[0]["kind"] == "weather" and r.requests == []


# --------------------------------------------------------------------------- rendering
async def test_no_ui_connected_is_a_clear_error_not_a_hang(env):
    core, svc = env
    t0 = time.monotonic()
    with pytest.raises(CardImageError) as e:
        await svc.render("weather", WEATHER)
    assert str(e.value) == NO_UI and time.monotonic() - t0 < 1
    assert await svc._cmd_image({"kind": "weather", "data": WEATHER}, None) == {"ok": False, "error": NO_UI}


async def test_a_client_that_cannot_draw_does_not_count(env):
    core, svc = env
    core.hub.clients.add(Client(ws=FakeWS(), role="devtool"))
    with pytest.raises(CardImageError):
        await svc.render("weather", WEATHER)


async def test_a_renderer_that_never_answers_times_out(env):
    core, svc = env
    core.hub.clients.add(Renderer(svc, answer=False))
    with pytest.raises(CardImageError) as e:
        await svc.render("weather", WEATHER, timeout=0.05)
    assert str(e.value) == TOO_SLOW and not svc._pending


async def test_a_renderer_that_goes_away_fails_at_once(env):
    core, svc = env
    r = Renderer(svc, answer=False)
    core.hub.clients.add(r)
    task = asyncio.create_task(svc.render("weather", WEATHER, timeout=15))
    await asyncio.sleep(0.02)
    core.hub.clients.discard(r)
    t0 = time.monotonic()
    with pytest.raises(CardImageError) as e:
        await task
    assert str(e.value) == NO_UI and time.monotonic() - t0 < 2


async def test_a_failed_render_is_reported_in_words(env):
    core, svc = env
    core.hub.clients.add(Renderer(svc, ok=False))
    with pytest.raises(CardImageError) as e:
        await svc.render("weather", WEATHER)
    assert "boom" not in str(e.value)


async def test_a_reply_that_is_not_a_png_is_refused(env):
    core, svc = env
    r = Renderer(svc, answer=False)
    core.hub.clients.add(r)
    task = asyncio.create_task(svc.render("weather", WEATHER))
    await asyncio.sleep(0.02)
    svc._cmd_result({"request_id": r.requests[0]["request_id"], "ok": True,
                     "png_b64": base64.b64encode(b"nope").decode()}, None)
    with pytest.raises(CardImageError):
        await task


async def test_render_writes_a_png_and_reuses_it(env, tmp_path):
    core, svc = env
    r = Renderer(svc)
    core.hub.clients.add(r)
    p = await svc.render("weather", WEATHER)
    assert p.parent == tmp_path / "cards" and p.read_bytes().startswith(b"\x89PNG")
    assert (await svc.render("weather", WEATHER)) == p and len(r.requests) == 1
    assert (await svc.render("weather", {**WEATHER, "location": "Shelbyville"})) != p


async def test_copy_always_goes_through_electron(env):
    core, svc = env
    r = Renderer(svc)
    core.hub.clients.add(r)
    await svc.render("weather", WEATHER)
    await svc.render("weather", WEATHER, copy=True)
    assert [q["copy"] for q in r.requests] == [False, True]


async def test_the_session_port_and_token_do_not_change_the_file(env):
    core, svc = env
    a = svc._path_for("capture", {"url": "http://127.0.0.1:1111/files/x.png?token=aaa"})
    b = svc._path_for("capture", {"url": "http://127.0.0.1:2222/files/x.png?token=bbb"})
    assert a == b


async def test_the_command_takes_a_card_or_the_newest_one(env):
    core, svc = env
    core.hub.clients.add(Renderer(svc))
    assert (await svc._cmd_image({"kind": "text", "data": {"body": "b"}}, None))["kind"] == "text"
    assert await svc._cmd_image({}, None) == {"ok": False, "error": NO_CARD}
    await core.hub.card("weather", WEATHER)
    r = await svc._cmd_image({}, None)
    assert r["ok"] and r["kind"] == "weather" and r["url"].startswith("http://127.0.0.1")


async def test_client_register_records_what_a_client_can_do(env):
    core, svc = env
    core.settings = None
    register_builtin_commands(core)
    c = Client(ws=FakeWS(), role="devtool")
    core.hub.clients.add(c)
    assert svc.renderer() is None
    await core.hub.dispatch(c, {"type": "client.register", "data": {"caps": ["card_render"]}})
    assert svc.renderer() is c


# --------------------------------------------------------------------------- pruning
def test_prune_by_age_and_count(tmp_path):
    now = time.time()
    for i in range(MAX_FILES + 5):
        p = tmp_path / f"card-{i}.png"
        p.write_bytes(b"x")
        os.utime(p, (now - i, now - i))
    old = tmp_path / "card-old.png"
    old.write_bytes(b"x")
    os.utime(old, (now - 7200, now - 7200))
    other = tmp_path / "keep.txt"
    other.write_text("x")
    assert prune(tmp_path, now=now) == 6
    left = list(tmp_path.glob("card-*.png"))
    assert len(left) == MAX_FILES and not old.exists() and other.exists()
    assert (tmp_path / "card-0.png").exists() and not (tmp_path / f"card-{MAX_FILES + 4}.png").exists()


async def test_start_prunes_and_a_write_prunes(env, tmp_path):
    core, svc = env
    (tmp_path / "cards").mkdir()
    stale = tmp_path / "cards" / "card-stale.png"
    stale.write_bytes(b"x")
    os.utime(stale, (time.time() - 7200, time.time() - 7200))
    core.hub.clients.add(Renderer(svc))
    await svc.render("weather", WEATHER)
    assert not stale.exists()


# --------------------------------------------------------------------------- recent cards
async def test_find_by_ref_kind_and_title(env):
    core, svc = env
    await core.hub.card("weather", WEATHER)
    cid = await core.hub.card("text", {"title": "Shopping plan", "body": "b"})
    newest = await svc.find("latest")
    assert newest["kind"] == "text" and newest["brief"] == "Shopping plan" and newest["card_id"] == cid
    assert (await svc.find("weather"))["kind"] == "weather"
    assert (await svc.find("note"))["kind"] == "text"              # the label works too
    assert (await svc.find("springfield"))["kind"] == "weather"
    assert (await svc.find(cid))["kind"] == "text"
    assert (await svc.find(newest["ref"]))["kind"] == "text"
    assert await svc.find("nothing like this") is None


async def test_recent_skips_kinds_kept_out_of_replay_and_outgoing_previews(env):
    core, svc = env
    off = cards.register(cards.CardKind("private_kind", "x", replay=False))
    try:
        await core.hub.card("private_kind", {"title": "t"})
        await core.hub.card("capture", {"capture_id": "", "url": "u", "prompt": "To a friend"})
        await core.hub.card("capture", {"capture_id": "cap1", "url": "u"})
        assert [c["kind"] for c in await svc.recent()] == ["capture"]
    finally:
        off()


async def test_shareable_only_keeps_private_kinds_out(env):
    core, svc = env
    for kind, data in (("system", {"cpu_pct": 1}), ("list", {"title": "Todo", "items": ["a"]}),
                       ("capture", {"capture_id": "c", "url": "u"}), ("weather", WEATHER)):
        await core.hub.card(kind, data)
    assert [c["kind"] for c in await svc.recent(shareable_only=True)] == ["weather"]
    assert await svc.find("todo", shareable_only=True) is None


async def test_max_age(env):
    core, svc = env
    await core.hub.card("weather", WEATHER)
    await asyncio.sleep(0.02)
    assert await svc.recent(max_age_s=0.001) == []
    assert await svc.recent(max_age_s=60)


async def test_refs_survive_because_they_are_row_ids(env):
    core, svc = env
    await core.hub.card("weather", WEATHER)
    ref = (await svc.recent())[0]["ref"]
    other = CardImages(core, folder=svc.folder)            # a new session
    assert (await other.find(ref))["kind"] == "weather"


async def test_stored_file_urls_come_back_for_this_session(env):
    core, svc = env
    await core.hub.card("capture", {"capture_id": "c1", "url": "http://127.0.0.1:9999/files/a.png?token=old"})
    assert (await svc.recent())[0]["data"]["url"] == "http://127.0.0.1:1234/files/a.png?token=tok"


# --------------------------------------------------------------------------- the tool
def ctx(core):
    return ToolContext(core)


async def test_tool_copy_is_short_and_names_no_file(env):
    core, svc = env
    r = Renderer(svc)
    core.hub.clients.add(r)
    await core.hub.card("weather", WEATHER)
    res = await tool.card_image(ctx(core), "copy", "weather")
    text = res.blocks[0]["text"]
    assert not res.is_error and text == "Copied the weather card to the clipboard."
    assert r.requests[-1]["copy"] is True


async def test_tool_save_goes_to_pictures_and_names_no_path(env, tmp_path, monkeypatch):
    core, svc = env
    core.hub.clients.add(Renderer(svc))
    monkeypatch.setattr(tool, "save_dir", lambda: tmp_path / "pics")
    await core.hub.card("weather", WEATHER)
    res = await tool.card_image(ctx(core), "save")
    text = res.blocks[0]["text"]
    assert not res.is_error and ".png" not in text and "\\" not in text and "/" not in text
    saved = list((tmp_path / "pics").glob("connor-weather-*.png"))
    assert len(saved) == 1 and saved[0].read_bytes().startswith(b"\x89PNG")


async def test_tool_without_a_ui_says_so(env):
    core, svc = env
    await core.hub.card("weather", WEATHER)
    res = await tool.card_image(ctx(core), "copy")
    assert res.is_error and res.blocks[0]["text"] == NO_UI


async def test_tool_with_no_such_card(env):
    core, svc = env
    res = await tool.card_image(ctx(core), "copy", "weather")
    assert res.is_error and res.blocks[0]["text"] == NO_CARD


async def test_tool_rejects_a_bad_action(env):
    core, svc = env
    assert (await tool.card_image(ctx(core), "delete")).is_error


async def test_tool_is_registered_and_deferred():
    from connor.tools.base import registry
    spec = registry.tools["card_image"]
    assert spec.eager is False and spec.module is None
