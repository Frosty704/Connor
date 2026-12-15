"""The transcription caption in the headset, tick by tick against the fake OpenVR layer. Frame cost
is the point here: what each update uploads, and that nothing at all happens per frame."""
from __future__ import annotations

import asyncio
import inspect

import numpy as np
import pytest

from connor.voice.player import Player
from connor.voice.speech import SpeechEngine
from connor.voice.tts_base import TTSProvider
from connor.vr import mathutil as mu
from connor.vr import render
from connor.vr.mock import FakeMirror, FakeOpenVR
from connor.vr.runtime import RAW_UPLOAD_KEYS, VRRuntime

from helpers import FakeSvc, cnrf, head


class FakeTex:
    """Stands in for OverlayTexture: counts what would be created."""
    made = 0

    def __init__(self):
        type(self).made += 1
        self.size = None
        self.created = 0

    def update(self, arr):
        size = arr.shape[:2]
        if size != self.size:
            self.size = size
            self.created += 1
        return 0x1234

    def close(self):
        pass


def make(tmp_path, textures=False, **settings):
    vr = FakeOpenVR()
    vr.poses[0] = head()
    vr.poses[1] = mu.translation(-0.2, 1.2, -0.3)
    vr.poses[2] = mu.translation(0.2, 1.2, -0.3)
    svc = FakeSvc(tmp_path, **settings)
    kw = {"texture_factory": FakeTex} if textures else {}
    rt = VRRuntime(svc, vr, mirror_factory=lambda r: FakeMirror(np.zeros((200, 200, 4), np.uint8)),
                   fallback_grab=None, **kw)
    rt.system = vr.init(vr.VRApplication_Overlay)
    rt.setup()
    return vr, svc, rt


def ticks(rt, n=1, t=100.0):
    for i in range(n):
        rt.tick(t + i / 60, 1 / 60)


class Counting:
    """Every call on the overlay API that names the caption's handle."""

    def __init__(self, rt, handle):
        self.calls = []
        api = rt.overlay
        for name, fn in inspect.getmembers(api, inspect.ismethod):
            if name.startswith("_") or name in ("createOverlay", "createDashboardOverlay"):
                continue

            def wrap(name=name, fn=fn):
                def call(*a, **k):
                    if a and a[0] == handle:
                        self.calls.append(name)
                    return fn(*a, **k)
                return call
            setattr(api, name, wrap())


# --------------------------------------------------------------------------- the picture
def test_every_caption_is_the_same_size_so_a_texture_is_reused():
    sizes = {render.transcript(t, s).size for t, s in (("Listening", "listening"), ("a", "partial"),
                                                       ("word " * 200, "final"))}
    assert sizes == {(render.TRANSCRIPT_W, render.TRANSCRIPT_H)}
    assert render.TRANSCRIPT_W * render.TRANSCRIPT_H * 4 < 256 * 1024       # the panel's frame is 5.2 MB


def test_long_text_keeps_the_newest_two_lines():
    f = render.font(26)
    text = " ".join(f"w{i}" for i in range(120))
    lines = render.newest_lines(text, f, 600)
    assert len(lines) == 2 and lines[0].startswith("…") and lines[-1].endswith("w119")
    assert render.newest_lines("short", f, 600) == ["short"]


def test_one_line_leaves_the_rest_of_the_canvas_clear():
    img = render.transcript("one line", "partial")
    assert img.getpixel((0, render.TRANSCRIPT_H - 1))[3] == 0 and img.getpixel((5, 5))[3] == 255
    two = render.transcript("word " * 60, "partial")
    assert two.getpixel((5, render.TRANSCRIPT_H - 6))[3] == 255


def test_final_text_is_brighter_than_the_marker():
    def colors(state):
        return {tuple(p) for p in np.asarray(render.transcript("Listening", state)).reshape(-1, 4).tolist()}
    assert render.TEXT_HI in colors("final") and render.TEXT_DIM in colors("listening")
    assert render.TEXT_HI not in colors("listening")


def test_there_are_two_sizes_and_live_text_stays_on_the_small_one():
    tall = {render.transcript(t, s, r).size for t, s, r in (("a", "final", "b"), ("word " * 90, "final", "word " * 300),
                                                            ("", "", "alone"))}
    assert tall == {(render.TRANSCRIPT_W, render.TRANSCRIPT_REPLY_H)}
    assert render.TRANSCRIPT_W * render.TRANSCRIPT_REPLY_H * 4 < 750 * 1024
    assert render.transcript("a", "partial").size == (render.TRANSCRIPT_W, render.TRANSCRIPT_H)


def test_the_reply_sits_under_the_caption_with_a_gap():
    img = render.transcript("one line", "final", "one line")
    one = 2 * render.TRANSCRIPT_PAD + render.TRANSCRIPT_LINE
    assert img.getpixel((5, one - 3))[3] == 255 and img.getpixel((5, one + 2))[3] == 0
    assert img.getpixel((5, one + render.REPLY_GAP + 3))[3] == 255
    assert img.getpixel((5, render.TRANSCRIPT_REPLY_H - 1))[3] == 0


def test_a_turn_connor_started_has_no_empty_caption_above_it():
    img = render.transcript("", "", "said by itself")
    box = 2 * render.REPLY_PAD + render.REPLY_LINE
    assert img.getpixel((5, box - 3))[3] == 255 and img.getpixel((5, box + 2))[3] == 0


def test_a_long_reply_keeps_six_lines_from_its_start():
    f = render.font(render.REPLY_FONT)
    text = " ".join(f"w{i}" for i in range(400))
    lines = render._wrap(text, f, render.TRANSCRIPT_W - 2 * render.TRANSCRIPT_PAD - 10, render.REPLY_LINES)
    assert len(lines) == render.REPLY_LINES and lines[0].startswith("w0 w1 ") and lines[-1].endswith("…")
    # every line fits the box: the last pixel column inside the bevel holds no text
    img = np.asarray(render.transcript("", "", text))
    assert (img[:, render.TRANSCRIPT_W - 3:] == np.array(render.BG)).all(axis=2).sum() > 0


# --------------------------------------------------------------------------- staying out of the way
def test_it_exists_hidden_under_everything_of_ours(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    o = vr.overlay_by_key("connor.caption")
    assert not o["visible"] and o["uploads"] == 0
    for key in ("connor.panel", "connor.popup", "connor.subtitles", "connor.toast", "connor.image"):
        assert vr.overlay_by_key(key)["sort"] > o["sort"], key
    assert not o.get("input_method")                              # the laser goes straight through it


def top_and_bottom(o, img):
    from connor.vr.runtime import CAPTION_WIDTH_M
    half = CAPTION_WIDTH_M * img.height / img.width / 2
    return o["rel"][1][1, 3] + half, o["rel"][1][1, 3] - half


def test_the_tallest_block_hangs_clear_of_the_card_toast_subtitles_and_panel(tmp_path):
    """All in view angle, from the head: below the eye line for them, above it for the block. A
    reply can be up while a card pops up, a notice comes in or subtitles run."""
    from connor.modules.live_translation.subtitles import layout, overlay_width_m
    from connor.vr.popup import WIDTH as POPUP_PX
    from connor.vr.popup import render_card
    from connor.vr.runtime import CAPTION_DISTANCE_M, POPUP_WIDTH_M
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    img = render.transcript("word " * 90, "final", "word " * 300)
    rt.cmd_caption(img)
    o = vr.overlay_by_key("connor.caption")
    assert o["rel"][0] == vr.k_unTrackedDeviceIndex_Hmd
    top, low = top_and_bottom(o, img)
    assert low / CAPTION_DISTANCE_M > 0.1
    assert top / CAPTION_DISTANCE_M < 0.31                        # about 17 degrees: looked at, not looked up to
    pop = rt.popup_follow
    assert (-pop.drop + POPUP_WIDTH_M / 2) / pop.distance < 0.1   # a card as tall as it's wide stays under it
    note = {"title": "A title that wraps " * 4, "body": "word " * 400}
    card = render_card("text", note)
    assert (-pop.drop + POPUP_WIDTH_M * card.height / POPUP_PX / 2) / pop.distance < 0.0   # a real long one: under the eye line
    toast = render.toast("Title", "word " * 200)
    assert -0.13 + 0.30 * toast.height / toast.width / 2 < 0.0    # head-locked, 0.13 below at 0.75 m
    sub = layout("word " * 40, "word " * 40, size="large")
    assert -rt.sub_follow.drop + overlay_width_m("large") * sub.height / sub.width / 2 < 0.0
    panel = rt.follow
    tall = svc.vr_settings().panel_width_m * 1280 / 1024
    assert (-panel.drop + tall / 2) / panel.distance < low / CAPTION_DISTANCE_M


def test_nothing_else_had_to_move():
    """The caption rose to make room. Cards pop up where they always did (tests/vr/test_placement.py compares
    the matrices; here, that the numbers they start from are still the old ones)."""
    from connor.vr.runtime import POPUP_DISTANCE_M, POPUP_DROP_M
    assert (POPUP_DISTANCE_M, POPUP_DROP_M) == (0.8, 0.18)
    assert "FollowState(distance=POPUP_DISTANCE_M, drop=POPUP_DROP_M" in inspect.getsource(VRRuntime.__init__)
    assert "translation(0.0, -0.13, -0.75)" in inspect.getsource(VRRuntime._update_transients)


def test_the_top_edge_stays_put_whatever_shows(tmp_path):
    from connor.vr.runtime import CAPTION_TOP_M
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    o = vr.overlay_by_key("connor.caption")
    for img in (render.transcript("hello", "partial"), render.transcript("hello", "final", "reply"),
                render.transcript("", "", "alone"), render.transcript("hello", "final")):
        rt.cmd_caption(img)
        assert top_and_bottom(o, img)[0] == pytest.approx(CAPTION_TOP_M)


def test_caption_and_reply_are_one_overlay_and_one_upload(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    before = len(rt.overlays)
    rt.cmd_caption(render.transcript("hello", "final"))
    rt.cmd_caption(render.transcript("hello", "final", "a reply"))
    o = vr.overlay_by_key("connor.caption")
    assert o["uploads"] == 2 and len(rt.overlays) == before and o.get("raw")      # no textures here: raw
    rt.cmd_caption(render.transcript("hello", "final", "a reply"))
    assert o["uploads"] == 2


def test_a_wrist_panel_in_view_shows_it_already(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="wrist", wrist_fade=True)
    panel = rt.overlays["connor.panel"]
    panel.visible, rt._wrist_gaze = True, 1.0
    assert rt.cmd_caption(render.transcript("hello", "final")) is False
    o = vr.overlay_by_key("connor.caption")
    assert not o["visible"] and o["uploads"] == 0
    rt._wrist_gaze = 0.2                                           # looked away
    assert rt.cmd_caption(render.transcript("hello", "final")) is True and o["visible"]


def test_a_wrist_panel_that_never_fades_does_not_swallow_it(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="wrist", wrist_fade=False)
    rt.overlays["connor.panel"].visible, rt._wrist_gaze = True, 1.0
    assert rt.cmd_caption(render.transcript("hello", "final")) is True


LOOK_DOWN = mu.translation(0, 1.6, 0) @ mu.rot_x(-50)


def at_the_wrist(tmp_path, **settings):
    """The owner looking at the wrist panel, with the panel live."""
    vr, svc, rt = make(tmp_path, panel_mode="wrist", panel_hand="left", **settings)
    vr.poses[1] = mu.translation(-0.1, 1.2, -0.35)
    vr.poses[0] = LOOK_DOWN
    svc.frame_slot.put(cnrf(8, 8))
    ticks(rt, 30)
    assert vr.overlay_by_key("connor.panel")["visible"] and rt._wrist_alpha > 0.85
    assert (rt._wrist_gaze or 0) > 0.85 or not rt.svc.vr_settings().wrist_fade     # looked at, as the gaze says
    return vr, svc, rt


def look_away(vr, rt, t=110.0):
    vr.poses[0] = head()
    ticks(rt, 30, t=t)


def pixels(img):
    return np.asarray(img.convert("RGBA")).tobytes()


def test_it_catches_up_to_the_latest_image_when_they_look_away(tmp_path):
    vr, svc, rt = at_the_wrist(tmp_path)
    o = vr.overlay_by_key("connor.caption")
    final = render.transcript("hello", "final")
    reply = render.transcript("hello", "final", "the end of a reply")
    rt.post(rt.cmd_caption, render.transcript("hel", "partial"))
    rt.post(rt.cmd_caption, final)
    rt.post(rt.cmd_caption, reply)
    ticks(rt, 60, t=101.0)
    assert not o["visible"] and o["uploads"] == 0                  # nothing goes up during the glance
    look_away(vr, rt)
    assert o["visible"] and o["uploads"] == 1                      # one upload, the newest
    assert bytes(o["raw"][3]) == pixels(reply)
    assert rt._held_caption is None
    assert top_and_bottom(o, reply)[0] == pytest.approx(0.25)      # placed as any other update


def test_a_hide_clears_what_is_held(tmp_path):
    vr, svc, rt = at_the_wrist(tmp_path)
    o = vr.overlay_by_key("connor.caption")
    rt.post(rt.cmd_caption, render.transcript("hello", "final"))
    ticks(rt, 2, t=101.0)
    assert rt._held_caption is not None
    rt.post(rt.cmd_caption_hide)
    ticks(rt, 1, t=102.0)
    assert rt._held_caption is None
    look_away(vr, rt)
    assert not o["visible"] and o["uploads"] == 0


def test_an_update_that_shows_at_once_ends_what_was_held(tmp_path):
    vr, svc, rt = at_the_wrist(tmp_path)
    o = vr.overlay_by_key("connor.caption")
    rt.cmd_caption(render.transcript("older", "partial"))
    rt._wrist_gaze = 0.75                                           # past "in view", not yet "looked away"
    newest = render.transcript("newest", "final")
    assert rt.cmd_caption(newest) is True and rt._held_caption is None
    assert bytes(o["raw"][3]) == pixels(newest)


def test_a_panel_that_never_fades_holds_nothing(tmp_path):
    vr, svc, rt = at_the_wrist(tmp_path, wrist_fade=False)
    assert rt.cmd_caption(render.transcript("hello", "final")) is True and rt._held_caption is None


def test_a_held_card_and_caption_go_up_one_a_frame(tmp_path):
    vr, svc, rt = at_the_wrist(tmp_path)
    rt.cmd_popup(render.toast("t", "x"), 6.0)
    rt.cmd_caption(render.transcript("hello", "final"))
    pop, cap = vr.overlay_by_key("connor.popup"), vr.overlay_by_key("connor.caption")
    rt._wrist_gaze = 0.1
    rt._float_held()
    assert pop["uploads"] + cap["uploads"] == 1
    rt._float_held()
    assert pop["uploads"] == 1 and cap["uploads"] == 1 and pop["visible"] and cap["visible"]


def test_a_changed_card_replaces_a_held_one_and_keeps_its_time(tmp_path):
    """A timer cancelled while its pop-up waits must not float up still saying when it's due."""
    vr, svc, rt = at_the_wrist(tmp_path)
    old, new = render.toast("t", "old"), render.toast("t", "new")
    rt.cmd_popup(old, 6.0)
    until = rt._held_card[1]
    pop = vr.overlay_by_key("connor.popup")
    assert rt.cmd_popup_replace(new) is False and pop["uploads"] == 0
    assert rt._held_card == (new, until)


def test_a_changed_card_replaces_a_floating_one_with_one_upload(tmp_path):
    vr, svc, rt = make(tmp_path)
    ticks(rt)
    rt.cmd_popup(render.toast("t", "old"), 6.0)
    pop = vr.overlay_by_key("connor.popup")
    shown = rt._popup
    assert pop["uploads"] == 1
    assert rt.cmd_popup_replace(render.toast("t", "new")) is True
    assert pop["uploads"] == 2 and rt._popup == shown       # the same time left, nothing starts over


def test_a_changed_card_that_has_gone_uploads_nothing(tmp_path):
    vr, svc, rt = make(tmp_path)
    assert rt.cmd_popup_replace(render.toast("t", "new")) is False
    assert vr.overlay_by_key("connor.popup")["uploads"] == 0 and rt._held_card is None


def test_turning_cards_off_leaves_a_held_caption_alone(tmp_path):
    """It has its own switches, which reach here as a hide."""
    vr, svc, rt = at_the_wrist(tmp_path)
    rt.cmd_caption(render.transcript("hello", "final"))
    svc.settings.update({"vr": {"popup_cards": False}})
    rt.cmd_apply_settings()
    assert rt._held_caption is not None


def test_a_photo_leaves_a_held_caption_out(tmp_path):
    vr, svc, rt = at_the_wrist(tmp_path)
    o = vr.overlay_by_key("connor.caption")
    rt.cmd_caption(render.transcript("hello", "final"))
    seen = []

    def read_eye():
        seen.append(o["visible"])
        return np.zeros((10, 10, 4), np.uint8)
    rt._read_eye = read_eye
    fut = rt.call(rt.cmd_capture_full)
    ticks(rt, 3, t=101.0)
    fut.result(timeout=1)
    assert seen == [False] and not o["visible"] and rt._held_caption is not None


def test_a_photo_leaves_it_out(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    rt.cmd_caption(render.transcript("hello", "final"))
    seen = []
    rt._read_eye = lambda: seen.append(vr.overlay_by_key("connor.caption")["visible"])
    rt._grab_eye(hide=True)
    assert seen == [False] and vr.overlay_by_key("connor.caption")["visible"]


# --------------------------------------------------------------------------- frame cost
def test_it_takes_the_texture_path_because_it_updates_every_few_seconds(tmp_path):
    """SteamVR refuses SetOverlayRaw for good after ~200 uploads in a process, and a voice turn makes ~7 of
    them (marker, partials, final, reply): raw is for what changes now and then, not for this."""
    assert "connor.caption" not in RAW_UPLOAD_KEYS
    FakeTex.made = 0
    vr, svc, rt = make(tmp_path, textures=True, panel_mode="follow")
    made_before, raw_before = FakeTex.made, vr.raw_used        # (setup sends the flash flat through raw)
    for i in range(20):
        rt.cmd_caption(render.transcript(f"line {i}" * (i % 3 + 1), "partial"))
    o = vr.overlay_by_key("connor.caption")
    assert o.get("texture") and not o.get("raw") and o["uploads"] == 20 and vr.raw_used == raw_before
    tex = rt.overlays["connor.caption"]._tex
    assert FakeTex.made == made_before + 1 and tex.created == 1     # one texture pair, kept


def test_300_captions_never_touch_the_raw_budget(tmp_path):
    """With SteamVR's cap at 201 raw uploads in the fake, a session of caption updates (two sizes, the
    short marker and the tall one with a reply) all arrive, on the texture path."""
    vr, svc, rt = make(tmp_path, textures=True, panel_mode="follow")
    vr.raw_budget = 201
    raw_before = vr.raw_used
    o = vr.overlay_by_key("connor.caption")
    for i in range(300):
        img = render.transcript(f"turn {i}", "final", f"reply {i}") if i % 2 else render.transcript(f"turn {i}", "partial")
        assert rt.cmd_caption(img) is True, i
    assert o["uploads"] == 300 and vr.raw_used == raw_before and not o.get("raw_calls") and o["visible"]
    assert rt.overlays["connor.caption"].failures == 0 and not rt.raw_refused


def test_a_texture_is_sent_again_once_it_has_settled(tmp_path):
    """The raw upload could not show the buffer's previous image; a texture can if the compositor reads it
    early, and a final or a reply has no next update to put that right: it is sent once more."""
    from connor.vr.runtime import SETTLE_S
    vr, svc, rt = make(tmp_path, textures=True, panel_mode="follow")
    o = vr.overlay_by_key("connor.caption")
    t0 = rt._now = 100.0
    rt.cmd_caption(render.transcript("hello", "final"))
    assert o["tex_calls"] == 1
    ticks(rt, 3, t=t0 + 0.001)
    assert o["tex_calls"] == 1                                    # not yet
    ticks(rt, 3, t=t0 + SETTLE_S + 0.1)
    assert o["tex_calls"] == 2                                    # once
    ticks(rt, 30, t=t0 + 10.0)
    assert o["tex_calls"] == 2 and o["uploads"] == 2
    rt.cmd_caption(render.transcript("hello", "final", "a reply"))   # the other size: new texture, sent twice too
    ticks(rt, 3, t=t0 + 20.0)
    assert o["tex_calls"] == 4


def test_a_refused_upload_hides_the_stale_stage_and_the_next_one_shows(tmp_path):
    import time
    vr, svc, rt = make(tmp_path, textures=True, panel_mode="follow")
    o = vr.overlay_by_key("connor.caption")
    assert rt.cmd_caption(render.transcript("", "listening")) is True and o["visible"]
    vr.fail_uploads.add("connor.caption")
    assert rt.cmd_caption(render.transcript("turn it", "partial")) is False
    assert not o["visible"]                                        # not an old "Listening" with the words missing
    vr.fail_uploads.clear()
    rt._now = time.monotonic() + 5.0                               # past the overlay's back-off
    final = render.transcript("turn it down", "final")
    assert rt.cmd_caption(final) is True and o["visible"]
    assert rt.cmd_caption_sent(render.transcript("turn it down", "final", "ok")) is True


def test_a_caption_kept_for_the_wrist_panel_is_not_a_failure(tmp_path):
    vr, svc, rt = at_the_wrist(tmp_path)
    assert rt.cmd_caption(render.transcript("hello", "final")) is False     # not showing: kept
    assert rt.cmd_caption_sent(render.transcript("hello", "final", "r")) is True
    vr.fail_uploads.add("connor.caption")
    rt._wrist_gaze = 0.0
    rt.cmd_caption_hide()
    assert rt.cmd_caption_sent(render.transcript("other", "final")) is False


def test_the_same_picture_is_not_uploaded_twice(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    img = render.transcript("hello", "partial")
    for _ in range(10):
        rt.cmd_caption(img)
    assert vr.overlay_by_key("connor.caption")["uploads"] == 1


def test_nothing_runs_per_frame_hidden_or_shown(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    o = rt.overlays["connor.caption"]
    seen = Counting(rt, o.h)
    ticks(rt, 300)
    assert seen.calls == []                                         # hidden
    rt.post(rt.cmd_caption, render.transcript("hello", "final"))
    ticks(rt, 1)
    assert "showOverlay" in seen.calls
    seen.calls.clear()
    ticks(rt, 300, t=200.0)
    assert seen.calls == []                                         # showing: SteamVR carries it
    rt.post(rt.cmd_caption_hide)
    ticks(rt, 1, t=300.0)
    assert seen.calls == ["hideOverlay"]
    assert vr.overlay_by_key("connor.caption")["uploads"] == 1


def test_the_tick_does_not_know_about_it():
    src = inspect.getsource(VRRuntime.tick) + inspect.getsource(VRRuntime._update_transients)
    assert "caption" not in src


# --------------------------------------------------------------------------- a long reply, paged with the speech
class VrSide:
    """What connor/vr/service.py hands the caption, on the runtime directly (the real one calls it on the VR
    thread), keeping every image the headset was given."""

    def __init__(self, rt):
        self.rt, self.images, self.hides = rt, [], 0

    async def caption_show_confirmed(self, img):
        self.images.append(img)
        return self.rt.cmd_caption_sent(img)

    def caption_hide(self):
        self.hides += 1
        self.rt.cmd_caption_hide()


class Voice(TTSProvider):
    """Every sentence is 0.2 s of sound in two chunks."""
    sample_rate = 24000

    def available(self):
        return True

    @property
    def unavailable_reason(self):
        return ""

    async def synthesize_stream(self, text, voice, opts):
        for _ in range(2):
            yield b"\x10\x00" * 2400

    async def list_voices(self, refresh=False):
        return []


SENTENCE_SAMPLES = 4800


class Headset:
    """The whole chain but the sound card: a caption service in the headset, a real speech engine and
    player whose output buffer the test drains (the audio thread's part), the voice service's own
    `_on_sentence`, and the fake OpenVR."""

    def __init__(self, tmp_path, **overlay):
        from types import SimpleNamespace as NS

        from connor import caption as cap
        from connor.config import Settings, SettingsStore
        from connor.hub import Hub
        from connor.voice.service import VoiceService
        self.cap, self.NS = cap, NS
        (tmp_path / "vr").mkdir()
        self.vr, self.svc, self.rt = make(tmp_path / "vr", panel_mode="follow")
        self.hub = Hub()
        self.hub.bind_loop(asyncio.get_running_loop())
        (tmp_path / "caption").mkdir()
        self.settings = SettingsStore(tmp_path / "caption" / "settings.json")
        self.settings.update({"overlay": {"transcription_seconds": 30, **overlay}})
        self.side = VrSide(self.rt)
        self.core = NS(hub=self.hub, settings=self.settings,
                       services={"overlay": NS(vr_active=lambda: True), "vr": self.side})
        self.events = []
        self.hub.on_event(lambda t, d: self.events.append((t, d)))
        self.caption = cap.TranscriptCaption(self.core)
        s = Settings()
        s.tts.provider = "kokoro"
        self.backend = NS(samplerate=24000, start=lambda fill: setattr(self.backend, "fill", fill), close=lambda: None)
        self.player = Player(lambda: self.backend)
        voice = NS(hub=self.hub)
        self.engine = SpeechEngine({"kokoro": Voice()}, self.player, lambda: s,
                                   on_sentence=lambda t, o: VoiceService._on_sentence(voice, t, o))
        self.overlay = self.vr.overlay_by_key("connor.caption")

    async def start(self):
        await self.caption.start()
        self.engine.start()
        return self

    async def stop(self):
        await self.caption.stop()
        await self.engine.stop()

    async def asked(self, spoken=True):
        await self.hub.emit("stt.final", {"text": "tell me a story", "engine": "azure", "ms": 1})
        await self.hub.emit("chat.user", {"turn_id": "t1", "text": "tell me a story", "source": "continuous",
                                          "spoken": spoken, "images": []})
        if spoken:
            await self.hub.set_state(speaking=True)

    async def replied(self, text, speak=True):
        """The agent's turn: the same text to the caption and the voice, then done."""
        await self.hub.emit("chat.delta", {"turn_id": "t1", "text": text})
        if speak:
            reply = self.engine.open_reply("t1")
            reply.feed(text)
            await reply.close()
            for _ in range(400):                          # synthesis runs ahead of the sound
                if not self.engine._busy and self.engine._queue.empty():
                    break
                await asyncio.sleep(0.005)
        await self.hub.emit("chat.done", {"turn_id": "t1", "text": text})
        await settle_loop()

    async def play(self, samples):
        """The device taking `samples` of speech, in 10 ms buffers; the loop gets time after each."""
        for _ in range(0, samples, 240):
            self.backend.fill(240)
            await asyncio.sleep(0)
        await settle_loop()

    def shown(self):
        """The page index each image the headset got shows, or None for one that is none of the pages."""
        pages = self.caption.reply.pages
        out = []
        for img in self.side.images:
            for i, (t, _, _) in enumerate(pages):
                marker = f"{i + 1} / {len(pages)}" if len(pages) > 1 else ""
                if len(pages) and pixels(img) == pixels(render.transcript("tell me a story", "final", t, marker)):
                    out.append(i)
                    break
            else:
                out.append(None)
        return out


async def settle_loop(n=12):
    for _ in range(n):
        await asyncio.sleep(0.005)


@pytest.fixture
async def headset(tmp_path, monkeypatch):
    from connor import caption as cap
    monkeypatch.setattr(cap, "THROTTLE_S", 0.0)
    h = await Headset(tmp_path).start()
    yield h
    await h.stop()


def long_text(n=1200):
    sents = ["The quick brown fox jumps over the lazy dog near the riverbank.",
             "Meanwhile the owl watches from a tall pine tree, thinking about breakfast!",
             "Is anybody going to wake the sleepy badger up before noon?",
             "Nobody answers, so the badger sleeps on through the whole bright morning."]
    out, i = [], 0
    while len(" ".join(out)) < n:
        out.append(sents[i % 4])
        i += 1
    return " ".join(out)


async def test_a_1200_character_reply_shows_every_page_in_order_as_the_speech_plays(headset):
    h = headset
    text = long_text(1200)
    assert len(text) >= 1200
    await h.asked()
    await h.replied(text)
    pages = h.caption.reply.pages
    n = len(pages)
    assert n >= 4 and h.shown()[-1] == 0                                # the first page is up as soon as the reply is
    first = len(h.side.images)
    sentences = len(__import__("connor.voice.textproc", fromlist=["x"]).split_sentences(text))
    assert h.player._queued == sentences * SENTENCE_SAMPLES
    for _ in range(sentences):
        await h.play(SENTENCE_SAMPLES)
    await h.play(240)
    shown = h.shown()
    assert shown == sorted(shown) and shown[first - 1:] == list(range(n)), shown   # every page, in order, none twice
    assert h.overlay["uploads"] == len(h.side.images)                    # an upload for each image, and no more
    assert all(img.size == (render.TRANSCRIPT_W, render.TRANSCRIPT_REPLY_H) for img in h.side.images[first - 1:])
    assert "".join("".join(t.split()) for t, _, _ in pages) == "".join(text.split())     # nothing cut
    await h.hub.set_state(speaking=False)
    assert h.caption.reply.page == n - 1


async def test_the_page_turns_when_its_sentence_starts_not_before(headset):
    h = headset
    await h.asked()
    await h.replied(long_text(1200))
    pages = h.caption.reply.pages
    from connor.voice.textproc import split_sentences
    spoken = 0
    for k, sentence in enumerate(split_sentences(long_text(1200))):
        offset = spoken                                                # non-blank characters before this sentence
        spoken += len("".join(sentence.split()))
        want = max(i for i, (_, start, _) in enumerate(pages) if start <= offset)
        if k:
            await h.play(SENTENCE_SAMPLES - 240)                       # all but the last 10 ms of the one before
            await h.play(240)                                          # its end: the new sentence has not played yet
            await h.play(1)                                            # its first sample reaches the device
        else:
            await h.play(1)
        assert h.caption.reply.page == want, (k, offset)
        assert h.shown()[-1] == want


async def test_one_upload_for_a_page_and_none_while_it_stays_up(headset):
    h = headset
    await h.asked()
    await h.replied(long_text(1200))
    n_pages = len(h.caption.reply.pages)
    before = h.overlay["uploads"]
    # a whole second of speech inside the first page's sentences, with a lot of state traffic
    for i in range(30):
        await h.hub.set_state(thinking=bool(i % 2))
        await h.hub.emit("chat.delta", {"turn_id": "other", "text": "noise"})
    await h.play(240)
    assert h.overlay["uploads"] == before
    for _ in range(200):
        await h.play(SENTENCE_SAMPLES)
        if h.caption.reply.page == n_pages - 1:
            break
    assert h.overlay["uploads"] - before == n_pages - 1                  # one for each page turn
    await h.hub.set_state(speaking=False)


async def test_nothing_goes_up_per_frame_while_a_page_shows(headset):
    h = headset
    await h.asked()
    await h.replied(long_text(1200))
    seen = Counting(h.rt, h.rt.overlays["connor.caption"].h)
    ticks(h.rt, 300, t=200.0)
    assert seen.calls == [] and h.overlay["uploads"] == len(h.side.images)
    await h.hub.set_state(speaking=False)


async def test_a_short_reply_is_one_card_with_no_marker_and_the_speech_changes_nothing(headset):
    h = headset
    await h.asked()
    await h.replied("It is ten past three in the afternoon.")
    before = len(h.side.images)
    await h.play(SENTENCE_SAMPLES + 240)
    assert len(h.side.images) == before and h.caption.reply.marker is None
    want = render.transcript("tell me a story", "final", "It is ten past three in the afternoon.")
    assert pixels(h.side.images[-1]) == pixels(want)
    await h.hub.set_state(speaking=False)


async def test_without_speech_the_pages_go_by_the_clock_in_the_headset(tmp_path, monkeypatch):
    from connor import caption as cap
    monkeypatch.setattr(cap, "THROTTLE_S", 0.0)
    monkeypatch.setattr(cap, "MIN_PAGE_S", 0.05)
    monkeypatch.setattr(cap, "READ_CPS", 1e9)
    h = await Headset(tmp_path, transcription_seconds=0.6).start()
    await h.asked(spoken=False)
    await h.replied(long_text(1200), speak=False)
    n = len(h.caption.reply.pages)
    await asyncio.sleep(0.05 * n + 0.2)                                   # the last page has been up for a while
    shown = h.shown()
    assert n >= 4 and shown[shown.index(0):] == list(range(n)), shown     # every page, in order, with no voice
    assert h.overlay["uploads"] == len(h.side.images)
    await asyncio.sleep(0.8)
    assert h.side.hides >= 1 and h.caption.idle                          # the last page stayed its time, then went
    await h.stop()


async def test_talking_over_it_stops_the_pages_in_the_headset(headset):
    h = headset
    await h.asked()
    await h.replied(long_text(1200))
    await h.play(SENTENCE_SAMPLES * 5)
    await h.play(SENTENCE_SAMPLES * 5)
    page = h.caption.reply.page
    assert page >= 1
    uploads, hides = h.overlay["uploads"], h.side.hides
    h.engine.stop_now()                                                  # the owner spoke: speech is cut...
    await h.hub.set_state(listening=True, continuous=True, speaking=False)
    await settle_loop()
    assert h.side.hides == hides or h.caption.reply.turn is None         # ...and the reply card is gone
    after = h.overlay["uploads"]
    await h.play(SENTENCE_SAMPLES * 10)                                  # nothing more to play: nothing more to page
    assert h.overlay["uploads"] == after and h.caption.reply.turn is None and h.caption.reply.due() is None
    assert after - uploads <= 1                                          # at most the "Listening" marker


async def test_every_page_fits_the_card_when_drawn(headset):
    h = headset
    for t, _, _ in h.cap.paginate(long_text(3000)):
        img = render.transcript("tell me a story", "final", t, "9 / 9")
        arr = np.asarray(img)
        # the right edge inside the bevel is the box's own color on every row: no text runs into it
        top = 2 * render.TRANSCRIPT_PAD + render.TRANSCRIPT_LINE + render.REPLY_GAP          # under a one-line caption
        bottom = top + 2 * render.REPLY_PAD + render.REPLY_LINES * render.REPLY_LINE         # the box is six rows tall
        assert bottom <= render.TRANSCRIPT_REPLY_H
        edge = arr[top + 4: bottom - 4, render.TRANSCRIPT_W - 5]
        assert (edge == np.array(render.BG)).all(axis=1).all()
        lines = render._wrap(t, render.font(render.REPLY_FONT), render.TRANSCRIPT_W - 2 * render.TRANSCRIPT_PAD - 10, 99)
        assert len(lines) <= 5 and not lines[-1].endswith("…")


def test_a_rejected_upload_backs_off_without_touching_the_cards(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    vr.fail_uploads.add("connor.caption")
    assert rt.cmd_caption(render.transcript("a", "partial")) is False
    assert rt.cmd_popup(render.toast("t", "x"), 5.0) is True
    assert vr.overlay_by_key("connor.popup")["uploads"] == 1
