import io
import struct
from pathlib import Path

import pytest
from PIL import Image

from connor.modules.mcp_servers.integrations.foobar2000 import art


@pytest.fixture(autouse=True)
def _art_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(art, "ART_DIR", tmp_path / "art")


def _png(color=(200, 30, 30), size=(600, 600)) -> bytes:
    b = io.BytesIO()
    Image.new("RGB", size, color).save(b, "PNG")
    return b.getvalue()


def _minimal_flac(path: Path):
    # fLaC + last-block STREAMINFO (34 bytes): 44.1 kHz, stereo, 16-bit, 0 samples
    info = struct.pack(">HH", 4096, 4096) + b"\x00\x00\x00" * 2
    sr, ch, bps = 44100, 2, 16
    packed = (sr << 44) | ((ch - 1) << 41) | ((bps - 1) << 36)
    info += packed.to_bytes(8, "big") + b"\x00" * 16
    path.write_bytes(b"fLaC" + bytes([0x80]) + len(info).to_bytes(3, "big") + info)


def test_local_path_forms():
    assert art.local_path(r"file://F:\songs\a.flac") == Path(r"F:\songs\a.flac")
    assert art.local_path("file:///F:/songs/a%20b.flac") == Path("F:/songs/a b.flac")
    assert art.local_path("http://radio.example/stream") is None
    assert art.local_path("") is None


def test_embedded_flac_front_cover(tmp_path):
    from mutagen.flac import FLAC, Picture
    f = tmp_path / "t.flac"
    _minimal_flac(f)
    fl = FLAC(f)
    for typ, col in ((4, (0, 0, 255)), (3, (255, 0, 0))):   # back cover, then front cover
        p = Picture()
        p.type, p.mime, p.data = typ, "image/png", _png(col)
        fl.add_picture(p)
    fl.save()
    out = art.find_art("file://" + str(f))
    assert out and out.is_file()
    im = Image.open(out)
    assert max(im.size) <= art.MAX_SIDE and im.getpixel((10, 10))[0] > 200   # front (red) chosen
    assert art.find_art("file://" + str(f)) == out                          # cached


def test_folder_cover(tmp_path):
    (tmp_path / "song.mp3").write_bytes(b"not really audio")
    (tmp_path / "Folder.jpg").write_bytes(_png((0, 200, 0)))
    out = art.find_art(str(tmp_path / "song.mp3"))
    assert out and Image.open(out).getpixel((5, 5))[1] > 150


def test_no_art(tmp_path):
    (tmp_path / "song.mp3").write_bytes(b"x")
    assert art.find_art(str(tmp_path / "song.mp3")) is None
    assert art.find_art(str(tmp_path / "missing.flac")) is None


def test_popup_wants_music_cover():
    from PIL import Image
    from connor.modules import register_cards
    from connor.vr import popup
    assert not popup.eligible("music_track", {})               # only while the module is registered
    from connor import cards
    from connor.modules.mcp_servers.integrations.foobar2000.integration import INTEGRATION
    unreg = [cards.register(s) for s in INTEGRATION.cards] + register_cards("song_id")
    try:
        assert popup.image_urls("music_track", {"cover_url": "http://x/c.jpg"}) == ["http://x/c.jpg"]
        assert popup.image_urls("song", {"cover_url": "http://x/s.jpg"}) == ["http://x/s.jpg"]
        assert popup.seconds_for("song", 8.0) == 12.0 and popup.seconds_for("music_track", 8.0) == 8.0
        for kind, data in (("music_track", {"title": "Track", "artist": "A", "state": "paused", "cover_url": "c"}),
                           ("song", {"title": "Song", "artist": "Artist", "album": "Album", "year": 2020,
                                     "cover_url": "c"})):
            img = popup.render_card(kind, data, {"c": Image.new("RGB", (300, 300), "blue")})
            assert img.width == popup.WIDTH and 150 < img.height < 600
    finally:
        for u in unreg:
            u()
