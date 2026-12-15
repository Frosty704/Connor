"""Where the subtitles and the answer cards float in the headset is the owner's: six sliders in the VR tab
(vr.caption_* and vr.popup_*). Against the fake OpenVR: the defaults are exactly where they were before the
sliders, a changed setting moves what is up now with no restart, and a value out of range is pulled back."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from connor.config import VR, VR_PLACEMENT, Settings, SettingsStore
from connor.vr import mathutil as mu
from connor.vr import render
from connor.vr.mock import FakeMirror, FakeOpenVR
from connor.vr.runtime import CAPTION_DISTANCE_M, CAPTION_TOP_M, CAPTION_WIDTH_M, POPUP_WIDTH_M, VRRuntime

from helpers import FakeSvc, head

VR_TAB = Path(__file__).resolve().parents[3] / "app" / "renderer" / "tabs" / "vr.js"
HEAD_PLACE = dict(caption_height_m=0.25, caption_distance_m=0.85, caption_size_pct=100.0,
                  popup_height_m=-0.18, popup_distance_m=0.8, popup_size_pct=100.0)       # what the code said before the sliders


def make(tmp_path, **settings):
    vr = FakeOpenVR()
    vr.poses[0] = head()
    vr.poses[1] = mu.translation(-0.2, 1.2, -0.3)
    vr.poses[2] = mu.translation(0.2, 1.2, -0.3)
    svc = FakeSvc(tmp_path, **{"panel_mode": "follow", **settings})
    rt = VRRuntime(svc, vr, mirror_factory=lambda r: FakeMirror(np.zeros((200, 200, 4), np.uint8)), fallback_grab=None)
    rt.system = vr.init(vr.VRApplication_Overlay)
    rt.setup()
    return vr, svc, rt


def ticks(rt, n=1, t=100.0):
    for i in range(n):
        rt.tick(t + i / 60, 1 / 60)


def caption_images():
    return [render.transcript("hello", "partial"), render.transcript("hello", "final", "a reply"),
            render.transcript("", "", "alone"), render.transcript("word " * 90, "final", "word " * 300)]


def f32(M):
    """OpenVR's 3x4 matrix is single precision, and the fake keeps what it was given: compare after that cast."""
    return np.asarray(M, np.float32).astype(float)


def caption_before(img):
    """The caption's transform as the code before the sliders wrote it (CAPTION_* were constants)."""
    up = 0.25 - 0.36 * img.height / img.width / 2
    return f32(mu.translation(0, up, -0.85))


# --------------------------------------------------------------------------- the defaults
def test_the_defaults_are_where_they_always_were():
    v = VR()
    assert {k: getattr(v, k) for k in HEAD_PLACE} == HEAD_PLACE
    assert (CAPTION_WIDTH_M, CAPTION_TOP_M, CAPTION_DISTANCE_M, POPUP_WIDTH_M) == (0.36, 0.25, 0.85, 0.40)
    assert set(VR_PLACEMENT) == set(HEAD_PLACE)
    for k, (lo, hi) in VR_PLACEMENT.items():
        assert lo < HEAD_PLACE[k] < hi, k


def test_the_caption_is_placed_exactly_as_before_at_the_defaults(tmp_path):
    vr, svc, rt = make(tmp_path)
    o = vr.overlay_by_key("connor.caption")
    for img in caption_images():
        assert rt.cmd_caption(img) is True
        dev, M = o["rel"]
        assert dev == vr.k_unTrackedDeviceIndex_Hmd
        assert np.array_equal(M, caption_before(img)), (img.size, M)
        assert o["width"] == 0.36


def test_the_card_is_placed_exactly_as_before_at_the_defaults(tmp_path):
    vr, svc, rt = make(tmp_path)
    o = vr.overlay_by_key("connor.popup")
    assert rt.cmd_popup(render.toast("t", "x"), 6.0) is True            # no head pose yet: relative to the headset
    assert o["rel"][0] == vr.k_unTrackedDeviceIndex_Hmd and np.array_equal(o["rel"][1], f32(mu.translation(0, -0.18, -0.8)))
    assert o["width"] == 0.40
    ticks(rt, 3)                                                         # the head is known
    rt.cmd_popup(render.toast("t", "y"), 6.0)
    want = f32(mu.FollowState(distance=0.8, drop=0.18).reset(rt.hmd))
    assert np.array_equal(o["abs"], want) and o["width"] == 0.40


def test_the_defaults_make_no_extra_call_on_the_overlay_api(tmp_path):
    """A caption page or a card at the defaults sends the width nowhere: it is the one the overlay was made with."""
    vr, svc, rt = make(tmp_path)
    o = vr.overlay_by_key("connor.caption")
    calls = []
    real = rt.overlay.setOverlayWidthInMeters
    rt.overlay.setOverlayWidthInMeters = lambda h, w: (calls.append(w), real(h, w))
    for img in caption_images():
        rt.cmd_caption(img)
    rt.cmd_popup(render.toast("t", "x"), 6.0)
    assert calls == [] and o["width"] == 0.36


# --------------------------------------------------------------------------- a changed setting, no restart
def test_a_changed_caption_setting_moves_the_block_that_is_up(tmp_path):
    vr, svc, rt = make(tmp_path)
    o = vr.overlay_by_key("connor.caption")
    img = render.transcript("hello", "final", "a reply")
    rt.cmd_caption(img)
    uploads = o["uploads"]
    svc.settings.update({"vr": {"caption_height_m": 0.40, "caption_distance_m": 1.2, "caption_size_pct": 150}})
    rt.post(rt.cmd_apply_settings)
    ticks(rt)                                                            # the next tick, as the service does it
    width = 0.36 * 1.5
    up = 0.40 - width * img.height / img.width / 2
    assert o["width"] == pytest.approx(width) and np.array_equal(o["rel"][1], f32(mu.translation(0, up, -1.2)))
    assert o["visible"] and o["uploads"] == uploads                      # moved, not redrawn
    rt.cmd_caption(render.transcript("hello", "final", "next page"))     # the next image is placed the same way
    assert np.array_equal(o["rel"][1], f32(mu.translation(0, up, -1.2)))
    svc.settings.update({"vr": {"caption_height_m": 0.25, "caption_distance_m": 0.85, "caption_size_pct": 100}})
    rt.cmd_apply_settings()
    assert np.array_equal(o["rel"][1], caption_before(img)) and o["width"] == 0.36   # and back to where it was


def test_a_caption_that_is_not_showing_is_not_touched_and_shows_in_the_new_place(tmp_path):
    vr, svc, rt = make(tmp_path)
    o = vr.overlay_by_key("connor.caption")
    svc.settings.update({"vr": {"caption_height_m": 0.1}})
    rt.cmd_apply_settings()
    assert not o["visible"] and o["rel"] is None
    img = render.transcript("hello", "final")
    rt.cmd_caption(img)
    assert o["rel"][1][1, 3] + 0.36 * img.height / img.width / 2 == pytest.approx(0.1)


def test_a_caption_held_for_the_wrist_panel_goes_up_in_the_new_place(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="wrist", wrist_fade=True)
    o = vr.overlay_by_key("connor.caption")
    ticks(rt, 3)                                                         # the head is known
    rt.overlays["connor.panel"].visible, rt._wrist_gaze = True, 1.0
    img = render.transcript("hello", "final")
    assert rt.cmd_caption(img) is False                                  # kept: they are looking at the wrist
    svc.settings.update({"vr": {"caption_distance_m": 1.5}})
    rt.cmd_apply_settings()
    assert not o["visible"] and o["uploads"] == 0                        # the placement sliders don't pull it up
    rt._wrist_gaze = 0.0
    rt._float_held()
    assert o["visible"] and o["rel"][1][2, 3] == pytest.approx(-1.5)


def test_a_changed_card_setting_moves_the_card_that_floats(tmp_path):
    vr, svc, rt = make(tmp_path)
    ticks(rt, 3)
    o = vr.overlay_by_key("connor.popup")
    rt.cmd_popup(render.toast("t", "x"), 6.0)
    uploads, shown, alpha = o["uploads"], rt._popup, rt.overlays["connor.popup"].alpha
    svc.settings.update({"vr": {"popup_height_m": 0.1, "popup_distance_m": 1.1, "popup_size_pct": 70}})
    rt.cmd_apply_settings()
    want = f32(mu.FollowState(distance=1.1, drop=-0.1).reset(rt.hmd))
    assert np.array_equal(o["abs"], want) and o["width"] == pytest.approx(0.40 * 0.7)
    assert o["uploads"] == uploads and rt._popup == shown and rt.overlays["connor.popup"].alpha == alpha
    assert rt.popup_follow.distance == 1.1 and rt.popup_follow.drop == pytest.approx(-0.1)    # the follow keeps it there
    ticks(rt, 30, t=101.0)
    assert np.array_equal(o["abs"], want)


def test_a_card_that_comes_later_floats_in_the_new_place(tmp_path):
    vr, svc, rt = make(tmp_path, popup_height_m=0.0, popup_distance_m=1.3, popup_size_pct=120)
    ticks(rt, 3)
    o = vr.overlay_by_key("connor.popup")
    rt.cmd_popup(render.toast("t", "x"), 6.0)
    assert np.array_equal(o["abs"], f32(mu.FollowState(distance=1.3, drop=-0.0).reset(rt.hmd))) and o["width"] == pytest.approx(0.48)


def test_another_vr_setting_does_not_snap_a_floating_card_to_where_you_look(tmp_path):
    """The card keeps its place until the head turns far enough; a change to the wrist panel's setting is
    not a reason to move it, and a change to its own is."""
    vr, svc, rt = make(tmp_path)
    ticks(rt, 3)
    o = vr.overlay_by_key("connor.popup")
    rt.cmd_popup(render.toast("t", "x"), 6.0)
    placed = o["abs"].copy()
    vr.poses[0] = head(yaw=15.0)                                         # under the follow's trigger: it stays
    ticks(rt, 10, t=101.0)
    assert np.array_equal(o["abs"], placed)
    svc.settings.update({"vr": {"wrist_x_cm": 3.0}})
    rt.cmd_apply_settings()
    assert np.array_equal(o["abs"], placed)
    svc.settings.update({"vr": {"popup_distance_m": 1.0}})
    rt.cmd_apply_settings()
    assert not np.array_equal(o["abs"], placed)


def test_a_card_that_is_not_up_is_not_touched_by_a_setting(tmp_path):
    vr, svc, rt = make(tmp_path)
    o = vr.overlay_by_key("connor.popup")
    svc.settings.update({"vr": {"popup_height_m": 0.2}})
    rt.cmd_apply_settings()
    assert not o["visible"] and o["abs"] is None and o["rel"] is None


# --------------------------------------------------------------------------- ranges
def test_every_range_clamps_when_the_value_is_read():
    for k, (lo, hi) in VR_PLACEMENT.items():
        assert getattr(VR(**{k: lo - 100}), k) == lo and getattr(VR(**{k: hi + 100}), k) == hi, k
        assert getattr(VR(**{k: (lo + hi) / 2}), k) == (lo + hi) / 2                  # inside: left alone
        for junk in ("far", None, float("nan"), [], {}):
            assert getattr(VR(**{k: junk}), k) == getattr(VR(), k), (k, junk)
        assert getattr(VR(**{k: float("inf")}), k) == hi and getattr(VR(**{k: float("-inf")}), k) == lo


def test_a_saved_value_out_of_range_loads_pulled_back_and_never_fails_the_file(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"vr": {"caption_height_m": 9, "caption_distance_m": 0, "caption_size_pct": "big",
                                    "popup_height_m": -5, "popup_distance_m": 9.0, "popup_size_pct": 5,
                                    "wrist_x_cm": 3.0}, "general": {"user_name": "Sam"}}), encoding="utf-8")
    s = SettingsStore(p).s
    assert not (tmp_path / "settings.bad.json").exists() and s.general.user_name == "Sam" and s.vr.wrist_x_cm == 3.0
    assert (s.vr.caption_height_m, s.vr.caption_distance_m, s.vr.caption_size_pct) == (0.60, 0.4, 100.0)
    assert (s.vr.popup_height_m, s.vr.popup_distance_m, s.vr.popup_size_pct) == (-0.60, 2.0, 50.0)


def test_a_saved_value_inside_the_range_is_never_rewritten(tmp_path):
    """popup_distance_m kept its key and its metres: a saved value, odd as it is, loads as it is."""
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"vr": {"popup_distance_m": 1.37, "caption_height_m": 0.333}}), encoding="utf-8")
    s = SettingsStore(p).s
    assert (s.vr.popup_distance_m, s.vr.caption_height_m) == (1.37, 0.333)
    assert (Settings().vr.popup_distance_m, Settings().vr.caption_size_pct) == (0.8, 100.0)


def test_the_runtime_is_never_given_an_out_of_range_value(tmp_path):
    vr, svc, rt = make(tmp_path)
    o = vr.overlay_by_key("connor.caption")
    svc.settings.update({"vr": {"caption_distance_m": 0.0, "caption_size_pct": 5000, "caption_height_m": -50}})
    img = render.transcript("hello", "final")
    rt.cmd_caption(img)
    width = 0.36 * 2.0
    assert o["width"] == pytest.approx(width)
    assert np.allclose(o["rel"][1], mu.translation(0, -0.20 - width * img.height / img.width / 2, -0.4))


# --------------------------------------------------------------------------- the tab and the model agree
def test_the_vr_tab_sliders_cover_the_ranges_and_defaults_of_the_model():
    js = VR_TAB.read_text(encoding="utf-8")
    found = {m.group(1): tuple(float(x) for x in m.groups()[1:])
             for m in re.finditer(r"\b((?:caption|popup)_(?:height_m|distance_m|size_pct)): \[(-?[\d.]+), (-?[\d.]+), (-?[\d.]+)\]", js)}
    assert set(found) == set(VR_PLACEMENT)
    for k, (dflt, lo, hi) in found.items():
        assert (lo, hi) == VR_PLACEMENT[k] and dflt == getattr(VR(), k), k


# --------------------------------------------------------------------------- the drawing (app/renderer/vrplace.js)
@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_the_preview_numbers_match_the_core_and_follow_the_sliders(tmp_path):
    """The drawing's own sizes are the overlays' (a box that is not the size of the real one misleads), closer
    is bigger, higher is higher, and the size slider scales the width."""
    from connor.vr import render as r
    src = VR_TAB.parent.parent / "vrplace.js"
    (tmp_path / "vrplace.mjs").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "run.mjs").write_text("""
import * as p from './vrplace.mjs';
const d = p.previewBoxes();
const cap = p.previewBoxes({ caption_height_m: 0.4, caption_distance_m: 0.5, caption_size_pct: 150 });
const card = p.previewBoxes({ popup_height_m: 0.1, popup_distance_m: 1.6, popup_size_pct: 50 });
console.log(JSON.stringify({ d, cap, card, words: [25, -18, 0].map(p.heightWords),
  consts: [p.CAPTION_WIDTH_M, p.CARD_WIDTH_M, p.CAPTION_ASPECT, p.SAID_SHARE],
  junk: p.previewBoxes({ caption_height_m: 'x', popup_distance_m: null, popup_size_pct: NaN }) }));
""", encoding="utf-8")
    run = subprocess.run(["node", str(tmp_path / "run.mjs")], capture_output=True, text=True, timeout=60,
                         creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
    assert run.returncode == 0, run.stderr
    out = json.loads(run.stdout)
    cw, pw, aspect, said = out["consts"]
    assert (cw, pw) == (CAPTION_WIDTH_M, POPUP_WIDTH_M)
    assert aspect == pytest.approx(r.TRANSCRIPT_REPLY_H / r.TRANSCRIPT_W) and said == pytest.approx(r.TRANSCRIPT_H / r.TRANSCRIPT_REPLY_H)
    d, cap, card = out["d"], out["cap"], out["card"]
    assert out["junk"] == d                                                  # a missing or unreadable value is the default
    assert d["subtitles"]["top"] + d["subtitles"]["height"] < d["eye"] < d["card"]["top"] + d["card"]["height"] / 2    # subtitles above the eye line, the card's middle below it
    assert cap["subtitles"]["top"] < d["subtitles"]["top"]                   # higher
    assert cap["subtitles"]["width"] > d["subtitles"]["width"] * 1.5 * 1.7   # 150% and 0.5 m instead of 0.85 m
    assert card["card"]["width"] == pytest.approx(d["card"]["width"] * 0.5 * 0.8 / 1.6)
    assert card["card"]["top"] + card["card"]["height"] / 2 < d["card"]["top"] + d["card"]["height"] / 2
    assert out["words"] == ["25 cm up", "18 cm down", "at eye level"]
