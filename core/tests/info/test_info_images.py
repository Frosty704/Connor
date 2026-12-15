"""qr / ocr / vision / display (offline: real zxing, qrcode and Windows OCR)."""
import sys

import pytest
from PIL import Image, ImageDraw, ImageFont

from connor.capture.store import store
from connor.tools.info import _common, qr

from .conftest import call, text_of

pytestmark = pytest.mark.asyncio


def text_image(text="Hello Connor 12345", size=(900, 220)):
    img = Image.new("RGB", size, "white")
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 48)
    except OSError:
        font = ImageFont.load_default()
    d.text((30, max(10, (size[1] - 60) // 2)), text, fill="black", font=font)
    return img


def qr_image(payload):
    import qrcode
    return qrcode.make(payload).get_image().convert("RGB")


# --------------------------------------------------------------------------- qr
async def test_make_then_read_qr(core, tmp_path):
    r = await call(core, "make_qr", text="https://example.com/hello")
    assert not r.is_error and "Link" in text_of(r)
    kind, card = core.hub.cards[-1]
    assert kind == "qr" and card["mode"] == "generated" and card["is_url"] is True
    png = list((tmp_path / "cache" / "qr").glob("*.png"))
    assert len(png) == 1
    cap = store.save(Image.open(png[0]), "vr_frame")
    r = await call(core, "read_qr", capture_id=cap.id)
    assert "[QR Code] https://example.com/hello" in text_of(r)
    kind, card = core.hub.cards[-1]
    assert card["mode"] == "read" and card["is_url"] and card["image_url"].endswith(f"{cap.id}.png")


async def test_read_qr_latest_and_wifi(core):
    canvas = Image.new("RGB", (1400, 900), (40, 40, 60))   # small code in a larger scene
    canvas.paste(qr_image("WIFI:S:HomeNet;T:WPA;P:hunter2;;").resize((260, 260)), (900, 500))
    store.save(canvas, "vr_frame")
    r = await call(core, "read_qr")
    assert "Wi-Fi network 'HomeNet' (WPA), password 'hunter2'" in text_of(r)


async def test_read_qr_none_and_errors(core, monkeypatch):
    store.save(text_image(), "desktop")
    r = await call(core, "read_qr", source="latest_capture")
    assert not r.is_error and "No QR code" in text_of(r)
    r = await call(core, "read_qr", capture_id="nope")
    assert r.is_error and "not found" in text_of(r)
    monkeypatch.setattr(_common, "_grab_clipboard", lambda: None)
    r = await call(core, "read_qr", source="clipboard")
    assert r.is_error and "clipboard" in text_of(r)
    r = await call(core, "read_qr", source="bogus")
    assert r.is_error


async def test_read_qr_clipboard_saves_capture(core, monkeypatch):
    monkeypatch.setattr(_common, "_grab_clipboard", lambda: qr_image("plain text 42"))
    r = await call(core, "read_qr", source="clipboard")
    assert "plain text 42" in text_of(r) and "(clipboard)" in text_of(r)
    assert store.latest().source == "clipboard"
    assert core.hub.cards[-1][1]["is_url"] is False


async def test_describe():
    assert qr.describe("mailto:a@b.c?subject=x") == "Email address a@b.c"
    assert qr.describe("BEGIN:VCARD\nFN:Ada Lovelace\nEND:VCARD") == "Contact card for Ada Lovelace"
    assert qr.is_url("www.example.com") and not qr.is_url("hello world")


# --------------------------------------------------------------------------- ocr
needs_ocr = pytest.mark.skipif(sys.platform != "win32", reason="Windows OCR")


@needs_ocr
async def test_read_text_capture(core):
    from connor.tools.info.ocr import installed_languages
    if not installed_languages():
        pytest.skip("no OCR languages installed")
    store.save(text_image(), "vr_frame")
    r = await call(core, "read_text")
    assert not r.is_error, text_of(r)
    assert "Hello Connor 12345" in text_of(r)
    kind, card = core.hub.cards[-1]
    assert kind == "ocr" and "Hello Connor" in card["text"]


@needs_ocr
async def test_read_text_small_crop_and_missing_language(core):
    from connor.tools.info.ocr import installed_languages
    if not installed_languages():
        pytest.skip("no OCR languages installed")
    cap = store.save(text_image("EXIT 42", size=(260, 120)), "vr_frame")
    r = await call(core, "read_text", capture_id=cap.id, language="xx-NOPE")
    t = text_of(r)
    assert "not installed" in t and "EXIT 42" in t


@needs_ocr
async def test_read_text_blank(core):
    store.save(Image.new("RGB", (400, 300), "white"), "desktop")
    r = await call(core, "read_text")
    assert not r.is_error and "No text found" in text_of(r)


# --------------------------------------------------------------------------- vision
async def test_look_at_capture(core):
    r = await call(core, "look_at_capture")
    assert r.is_error and "no capture" in text_of(r)
    cap = store.save(text_image(), "vr_frame")
    r = await call(core, "look_at_capture")
    assert r.blocks[0]["type"] == "image" and r.blocks[0]["source"]["media_type"] == "image/jpeg"
    assert cap.id in text_of(r) and "vr_frame" in text_of(r)
    r = await call(core, "list_captures", limit=5)
    assert cap.id in text_of(r)


async def test_vision_tools_say_a_deleted_capture_was_deleted(core):
    cap = store.save(text_image(), "vr_frame")
    assert store.delete([cap.id])["deleted"] == [cap.id]
    for tool_name in ("look_at_capture", "read_qr", "read_text"):
        r = await call(core, tool_name, capture_id=cap.id)
        assert r.is_error and text_of(r) == "that capture was deleted", tool_name
    r = await call(core, "look_at_capture", capture_id="20200101-000000-000")     # never existed: still plain "not found"
    assert r.is_error and "not found" in text_of(r) and "deleted" not in text_of(r)
    r = await call(core, "look_at_capture")                                       # the latest one is not the deleted one
    assert r.is_error and "no capture" in text_of(r)


async def test_look_at_desktop(core, monkeypatch):
    monkeypatch.setattr(_common, "_grab_desktop", lambda: text_image())
    r = await call(core, "look_at_capture", source="desktop")
    assert r.blocks[0]["type"] == "image" and "desktop" in text_of(r)
    assert core.hub.kinds() == ["capture"]


async def test_desktop_grab_real():
    img = _common._grab_desktop()
    assert img.width > 100 and img.height > 100


# --------------------------------------------------------------------------- display
async def test_display_cards(core):
    assert text_of(await call(core, "show_text", title="Recipe", body="Mix.")) == "Shown."
    r = await call(core, "show_translation", original="ありがとう", translated="Thank you", source_lang="Japanese",
                   target_lang="English", romanized="arigatou")
    assert not r.is_error
    r = await call(core, "show_fact_check", claim="The moon is cheese", verdict="FALSE", summary="It is rock.",
                   sources=[{"title": "NASA", "url": "https://nasa.gov"}, {"title": "no url"}, "https://x.org"])
    assert not r.is_error
    r = await call(core, "show_fact_check", claim="c", verdict="maybe", summary="s")
    assert r.is_error
    r = await call(core, "show_sources", sources=[{"url": "https://a.b"}])
    assert text_of(r) == "1 sources shown."
    r = await call(core, "show_list", title="Groceries", items=["eggs", "", "milk"])
    assert text_of(r) == "List of 2 shown."
    assert core.hub.kinds() == ["text", "translation", "fact_check", "sources", "list"]
    fc = core.hub.cards[2][1]
    assert fc["verdict"] == "false" and [s["url"] for s in fc["sources"]] == ["https://nasa.gov", "https://x.org"]
    assert core.hub.cards[1][1]["romanized"] == "arigatou"
    r = await call(core, "show_list", title="x")  # missing required arg
    assert r.is_error and "Bad arguments" in text_of(r)
