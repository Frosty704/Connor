"""send_image through the hidden client (fake UIA tree): paste path, upload-dialog fallback,
safety (DM checks, no leftover attachments), pacing/hub, clipboard restore."""
import asyncio
import random

import pytest

from connor.modules.discord.bridge import client as C
from connor.modules.discord.bridge import service, winapi
from bridge_fakes import settings_ns, T0, FakeBackend, FakeDiscord, Msg


def make(*msgs):
    f = FakeDiscord()
    f.add_dm("carol.k", "carol.k", list(msgs) or [Msg("carol.k", "send a pic", T0)])
    f.add_dm("tomfox", "tomfox")
    ui = C.DiscordUI(FakeBackend(f), typing_cps=1000, rng=random.Random(1))
    return f, ui


@pytest.fixture
def png(tmp_path):
    from PIL import Image
    p = tmp_path / "test-blue.png"
    Image.new("RGB", (64, 64), (40, 90, 200)).save(p)
    return p


def test_send_image_via_paste(png):
    f, ui = make()
    assert ui.send_image("carol.k", str(png)) is True, ui.last_error
    assert f.sent_images == [(["test-blue.png"], "")]
    m = f.dm("carol.k").msgs[-1]
    assert m.author == "Sammy" and m.media[0]["kind"] == "image"
    assert f.pending == [] and f.sent_enter() == 1
    assert ("activate",) in f.keys and not any(k[0] == "dialog" for k in f.keys)


def test_send_image_with_caption(png):
    f, ui = make()
    assert ui.send_image("carol.k", str(png), caption="look at\nthis") is True
    assert f.sent_images == [(["test-blue.png"], "look at this")]


@pytest.mark.parametrize("direct", [False, True])
def test_send_image_falls_back_to_upload_dialog(png, direct):
    f, ui = make()
    f.paste_works, f.plus_opens_dialog = False, direct
    assert ui.send_image("carol.k", str(png)) is True, ui.last_error
    assert f.sent_images == [(["test-blue.png"], "")]
    assert any(k[0] == "dialog" for k in f.keys) and not f.dialog_open and not f.upload_menu


def test_send_image_removes_leftover_and_failed_attachments(png):
    f, ui = make()
    f.pending = ["old-draft.png"]                       # leftover from before: never sent along
    f.enter_works = False                               # Enter does nothing -> failure
    assert ui.send_image("carol.k", str(png)) is False
    assert "pending" in ui.last_error
    assert f.pending == [] and f.sent_images == []      # nothing left attached for a later message
    f.enter_works = True
    assert ui.send_image("carol.k", str(png)) is True
    assert f.sent_images == [(["test-blue.png"], "")]


def test_send_image_attach_fails_cleanly(png):
    f, ui = make()
    f.paste_works = False
    orig = f._build

    def no_plus():
        root = orig()
        for n in root.walk():
            n.children = [c for c in n.children if c.name != "More message options"]
        return root
    f._build = no_plus
    assert ui.send_image("carol.k", str(png)) is False
    assert "Upload a File" in ui.last_error or "couldn't attach" in ui.last_error
    assert f.sent_enter() == 0 and f.pending == []


@pytest.mark.parametrize("friend,path,err", [
    ("nobody", None, "nobody"), ("#general", None, "only handles DMs"),
    ("carol.k", "missing.png", "not found"), ("carol.k", "notes.txt", "not an image"),
])
def test_send_image_refusals(png, tmp_path, friend, path, err):
    f, ui = make()
    if path == "notes.txt":
        (tmp_path / "notes.txt").write_text("x")
    p = str(png) if path is None else str(tmp_path / path)
    assert ui.send_image(friend, p) is False
    assert err in ui.last_error
    assert f.sent_enter() == 0 and not any(k[0] == "paste_image" for k in f.keys)


def test_send_image_refuses_slash_caption_and_huge_files(png, tmp_path):
    f, ui = make()
    assert ui.send_image("carol.k", str(png), caption="/shrug") is False and "slash" in ui.last_error
    big = tmp_path / "big.png"
    big.write_bytes(b"\x89PNG" + b"0" * (C.MAX_UPLOAD_BYTES + 1))
    assert ui.send_image("carol.k", str(big)) is False and "10 MB" in ui.last_error
    assert f.sent_enter() == 0


def test_send_image_aborts_if_compose_is_another_dm(png):
    f, ui = make()
    orig = f._build

    def wrong():
        root = orig()
        for n in root.walk():
            if n.role == "edit" and n.name.startswith("Message @"):
                n.name = "Message @someoneelse"
        return root
    f._build = wrong
    assert ui.send_image("carol.k", str(png)) is False
    assert f.sent_enter() == 0 and not any(k[0] == "paste_image" for k in f.keys)


# ------------------------------------------------------------------ verification: confirmed / unconfirmed / failed
def big_png(tmp_path, mb=3):
    p = tmp_path / "screenshot.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * int(mb * 1024 * 1024))
    return p


def test_slow_upload_with_progress_item_is_confirmed(png):
    f, ui = make()
    f.deliver_after = 40                     # ~20 s of polling at 0.5 s; an 'uploading' item meanwhile
    assert ui.send_image("carol.k", str(png)) is True
    assert ui.last_send_status == "confirmed" and f.sent_images


def test_window_scales_with_file_size(png, tmp_path, monkeypatch):
    f, ui = make()
    big = big_png(tmp_path, mb=6)
    monkeypatch.setattr(f, "paste_image", lambda path: f.pending.append("screenshot.png"))
    f.deliver_after = 26                     # > 8 s base window, < 8 + 6 s
    orig_up = C._uploading
    monkeypatch.setattr(C, "_uploading", lambda root, fn: False)     # no progress item visible
    assert ui.send_image("carol.k", str(big)) is True and ui.last_send_status == "confirmed"
    monkeypatch.setattr(C, "_uploading", orig_up)


def test_chat_scrolled_up_jumps_to_present(png):
    # live false negative: the chat sat scrolled up (after cropping an older image), so the new
    # message rendered below the viewport and never showed up in the UIA tree
    f, ui = make(*[Msg("carol.k", f"m{i}", T0 + i) for i in range(5)])
    f.scrolled_up_at = 3
    assert ui.send_image("carol.k", str(png)) is True
    assert ui.last_send_status == "confirmed" and f.scrolled_up_at is None


def test_left_the_box_but_never_seen_is_unconfirmed_true(png):
    f, ui = make()
    f.hide_new = True
    assert ui.send_image("carol.k", str(png)) is True            # never False once it went out
    assert ui.last_send_status == "unconfirmed" and "wasn't seen" in ui.last_error
    assert f.sent_images and f.pending == []


def test_still_pending_after_enter_is_failed(png):
    f, ui = make()
    f.enter_works = False
    assert ui.send_image("carol.k", str(png)) is False
    assert ui.last_send_status == "failed" and f.pending == []


def test_text_send_unconfirmed_and_scrolled_up():
    f, ui = make(*[Msg("carol.k", f"m{i}", T0 + i) for i in range(4)])
    f.scrolled_up_at = 2
    assert ui.send("carol.k", "hello there") is True and ui.last_send_status == "confirmed"
    f.hide_new = True
    assert ui.send("carol.k", "second one") is True and ui.last_send_status == "unconfirmed"
    f.enter_works = False
    assert ui.send("carol.k", "third") is False and ui.last_send_status == "failed"


def test_favorite_gif_picker_closed_but_unseen_is_unconfirmed():
    f, ui = make()
    f.favorites = [("hi-cat", ""), ("dance", "")]
    f.hide_new = True
    assert ui.send_favorite_gif("carol.k", "hi-cat") is True
    assert ui.last_send_status == "unconfirmed" and f.picked == ["hi-cat"]
    f.hide_new = False
    f.scrolled_up_at = 1
    assert ui.send_favorite_gif("carol.k", "dance") is True and ui.last_send_status == "confirmed"


# ------------------------------------------------------------------ service
def make_core(**kw):
    from types import SimpleNamespace
    from connor.hub import Hub
    disc = SimpleNamespace(bridge="off", friends=[SimpleNamespace(name="carol.k")], bridge_poll_s=0.05,
                           bridge_typing_cps=1000.0, bridge_park_after_s=120.0)
    for k, v in kw.items():
        setattr(disc, k, v)
    return SimpleNamespace(hub=Hub(), settings=settings_ns(disc))


def test_service_send_image_paced_capped_hub_and_debug(png, tmp_path):
    async def go():
        f, _ = make()
        core = make_core(bridge_max_sends_per_hour=2)
        core.hub.bind_loop(asyncio.get_running_loop())
        b = service.DiscordBridge(core, make_backend=lambda: FakeBackend(f), launcher=lambda d, fl: None)
        b.image_debug_path = tmp_path / "img_debug.txt"
        await b.start_bridge()
        try:
            b._last_send = 0.0
            assert await b.send_image("carol.k", str(png)) is True
            assert b.status["sends_last_hour"] == 1
            h = core.hub.handlers["discord_bridge.send_image"]
            b._last_send = 0.0
            f.paste_works = False
            orig = f._build

            def no_plus():
                root = orig()
                for n in root.walk():
                    n.children = [c for c in n.children if c.name != "More message options"]
                return root
            f._build = no_plus
            r = await h({"friend": "carol.k", "path": str(png), "caption": "hi"}, None)
            assert r["ok"] is False and r["error"].startswith("send_image to 'carol.k'")
            assert b.image_debug_path.exists()
            f._build, f.paste_works = orig, True
            b._last_send = 0.0
            r = await h({"friend": "carol.k", "path": str(png)}, None)
            assert r == {"ok": True, "status": "confirmed", "error": ""}
            assert b.last_send_status == "confirmed" and b.status["last_send_status"] == "confirmed"
            b._last_send = 0.0
            r = await h({"friend": "carol.k", "path": str(png)}, None)               # cap 2/h
            assert r["ok"] is False and "hourly send limit" in r["error"]
            assert (await h({"friend": "carol.k"}, None))["ok"] is False
            assert len(f.sent_images) == 2
        finally:
            await b.stop_bridge()
    asyncio.run(go())


# ------------------------------------------------------------------ clipboard helper (no real clipboard)
def test_clipboard_image_always_restores(monkeypatch, png):
    from connor.tools.pc import _win
    calls = []
    monkeypatch.setattr(_win, "clipboard_snapshot", lambda: [(13, "user text")])
    monkeypatch.setattr(_win, "set_clipboard_image", lambda p, exclude_from_history=True: calls.append(("set", p)))
    monkeypatch.setattr(_win, "clipboard_restore", lambda snap: calls.append(("restore", snap)))
    with _win.clipboard_image(png):
        pass
    with pytest.raises(RuntimeError):
        with _win.clipboard_image(png):
            raise RuntimeError("paste failed")
    assert calls == [("set", png), ("restore", [(13, "user text")])] * 2


def test_image_clipboard_payload(png):
    from connor.tools.pc import _win
    dib, pngb = _win.image_clipboard_payload(png)
    assert dib[:4] == (40).to_bytes(4, "little")                 # BITMAPINFOHEADER
    assert int.from_bytes(dib[4:8], "little", signed=True) == 64
    assert pngb[:8] == b"\x89PNG\r\n\x1a\n"


def test_post_ctrl_combo_and_dialog_helpers_exist():
    assert callable(winapi.post_ctrl_combo) and callable(winapi.submit_file_dialog)
    assert winapi.find_file_dialog([]) is None
