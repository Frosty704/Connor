"""Image sourcing + discord_send_image tool (no real Discord, no network)."""
import os
import time
from types import SimpleNamespace as NS

from PIL import Image

from connor.modules.discord.tools import image as DI


def test_latest_screenshot_picks_newest(tmp_path, monkeypatch):
    a, b = tmp_path / "a" / "old.png", tmp_path / "b" / "new.jpg"
    for p in (a, b):
        p.parent.mkdir()
        Image.new("RGB", (4, 4)).save(p)
    os.utime(a, (time.time() - 100, time.time() - 100))
    (tmp_path / "b" / "notes.txt").write_text("x")
    monkeypatch.setattr(DI, "screenshot_dirs", lambda: [str(tmp_path / "a" / "*"), str(tmp_path / "b" / "*")])
    assert DI.latest_screenshot() == b


class Ctx:
    def __init__(self, bridge, approve=True):
        self.settings = NS(modules=NS(discord=NS(send_enabled=True, friends=[])))
        self._bridge, self._approve, self.cards, self.confirms = bridge, approve, [], []

    def service(self, name):
        return self._bridge if name == "discord_bridge" else None

    async def card(self, kind, data):
        self.cards.append((kind, data))

    async def confirm(self, title, detail="", kind="generic", soft_title=None, soft_spoken=None):
        self.confirms.append(detail)
        return self._approve

    async def run_sync(self, fn, *a):
        return fn(*a)

    def file_url(self, p):
        return f"file:///{p}"


class Bridge:
    def __init__(self, state="ready"):
        self.status = {"running": True, "logged_in": True, "mode": "hidden", "last_error": "boom"}
        self.images, self.state, self.last_send_status = [], state, "confirmed"

    def readiness(self):
        return self.state

    async def ensure_ready(self, start=None, timeout=45.0):
        return self.state

    def not_ready_text(self, st):
        return f"not ready ({st}) - nothing was sent."

    async def send_image(self, friend, path, caption=""):
        self.images.append((friend, path, caption))
        return True


async def test_send_image_path_via_bridge(tmp_path):
    img = tmp_path / "pic.png"
    Image.new("RGB", (8, 8), (0, 200, 0)).save(img)
    b = Bridge()
    ctx = Ctx(b)
    res = await DI.discord_send_image(ctx, "@tomfox", "path", path=str(img), caption="look")
    assert not res.is_error and b.images == [("tomfox", str(img), "look")]
    assert "tomfox" in ctx.confirms[0] and ctx.cards and ctx.cards[0][0] == "capture"


async def test_send_image_declined(tmp_path):
    img = tmp_path / "pic.png"
    Image.new("RGB", (8, 8)).save(img)
    b = Bridge()
    res = await DI.discord_send_image(Ctx(b, approve=False), "tomfox", "path", path=str(img))
    assert b.images == [] and "Cancelled" in res.summary()


async def test_send_image_bad_source():
    res = await DI.discord_send_image(Ctx(Bridge()), "tomfox", "path", path="C:/nope/missing.png")
    assert res.is_error


class FakeCards:
    def __init__(self, path, error=None):
        self.path, self.error, self.asked = path, error, []

    async def image_for(self, ref="latest", shareable_only=False, copy=False):
        self.asked.append((ref, shareable_only))
        if self.error:
            raise ValueError(self.error)
        return {"kind": "weather", "label": "weather"}, self.path


class CardCtx(Ctx):
    def __init__(self, bridge, cards):
        super().__init__(bridge)
        self._cards = cards

    def service(self, name):
        return self._cards if name == "card_images" else super().service(name)


async def test_send_a_card_as_an_image_under_the_usual_confirm(tmp_path):
    img = tmp_path / "card.png"
    Image.new("RGB", (8, 8)).save(img)
    b, fc = Bridge(), FakeCards(img)
    ctx = CardCtx(b, fc)
    res = await DI.discord_send_image(ctx, "tomfox", "card", card="weather")
    assert not res.is_error and b.images == [("tomfox", str(img), "")]
    assert fc.asked == [("weather", False)]                 # the owner asked: any card may go
    assert "the weather card" in ctx.confirms[0] and "the weather card" in res.summary()
    assert str(img) not in res.summary()


async def test_send_a_card_declined_sends_nothing(tmp_path):
    img = tmp_path / "card.png"
    Image.new("RGB", (8, 8)).save(img)
    b = Bridge()
    ctx = CardCtx(b, FakeCards(img))
    ctx._approve = False
    res = await DI.discord_send_image(ctx, "tomfox", "card")
    assert b.images == [] and "Cancelled" in res.summary()


async def test_send_a_card_with_the_ui_down_says_so(tmp_path):
    b = Bridge()
    ctx = CardCtx(b, FakeCards(None, error="The Connor window isn't running, so I can't draw the card."))
    res = await DI.discord_send_image(ctx, "tomfox", "card")
    assert res.is_error and "window" in res.summary() and b.images == [] and ctx.confirms == []


async def test_send_a_card_without_the_service(tmp_path):
    res = await DI.discord_send_image(Ctx(Bridge()), "tomfox", "card")
    assert res.is_error


async def test_send_image_bridge_not_ready_never_falls_back(tmp_path):
    img = tmp_path / "pic.png"
    Image.new("RGB", (8, 8)).save(img)
    b = Bridge(state="not_logged_in")
    ctx = Ctx(b)
    ctx.run_sync = None                     # any desktop automation would crash here
    res = await DI.discord_send_image(ctx, "tomfox", "path", path=str(img))
    assert res.is_error and "nothing was sent" in res.summary() and b.images == []
