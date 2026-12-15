"""screenshot_window tool with a fake window + capture."""
from types import SimpleNamespace as NS

from PIL import Image

from connor.tools.pc import screen


class Ctx:
    def __init__(self):
        self.cards = []

    async def run_sync(self, fn, *a):
        return fn(*a)

    async def card(self, kind, data):
        self.cards.append((kind, data))

    def file_url(self, p):
        return f"file:///{p}"


async def test_screenshot_window(monkeypatch, tmp_path):
    from connor.capture import store as store_mod
    monkeypatch.setattr(store_mod.store, "root", tmp_path)
    monkeypatch.setattr("connor.tools.pc.windows.find_window",
                        lambda q: (0.9, NS(hwnd=1, title="Spotify Premium", exe="Spotify.exe")))
    monkeypatch.setattr(screen, "capture_window", lambda hwnd: Image.new("RGB", (64, 48), (10, 200, 10)))
    ctx = Ctx()
    res = await screen.screenshot_window(ctx, "spotify")
    assert not res.is_error and res.blocks[0]["type"] == "image"
    assert ctx.cards[0][0] == "capture" and "Spotify" in res.summary()


async def test_screenshot_window_not_found(monkeypatch):
    monkeypatch.setattr("connor.tools.pc.windows.find_window", lambda q: None)
    res = await screen.screenshot_window(Ctx(), "nope")
    assert res.is_error
