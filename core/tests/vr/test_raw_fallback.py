"""SteamVR refuses SetOverlayRaw for good after ~200 uploads in one process. The fake OpenVR has that budget
(`raw_budget`, over all overlays, never given back, an error with no message when it runs out): what is
left of Connor's overlays must keep showing, and the log must say what happened."""
from __future__ import annotations

import logging

import numpy as np
import pytest

from connor.vr import mathutil as mu
from connor.vr import render
from connor.vr.mock import FakeMirror, FakeOpenVR
from connor.vr.runtime import RAW_UPLOAD_KEYS, VRRuntime

from helpers import FakeSvc, head

CAP = 201                       # "201 blocks are already outstanding"
REFUSED = "SteamVR refused a raw upload; using textures for all overlays from now on"


class FakeTex:
    def update(self, arr):
        return 0x1234

    def close(self):
        pass


def make(tmp_path, textures=True, budget=CAP, caplog=None):
    if caplog is not None:
        caplog.set_level(logging.INFO, logger="connor.vr.runtime")
    vr = FakeOpenVR()
    vr.poses[0] = head()
    vr.poses[1] = mu.translation(-0.2, 1.2, -0.3)
    vr.poses[2] = mu.translation(0.2, 1.2, -0.3)
    vr.raw_budget = budget
    svc = FakeSvc(tmp_path, panel_mode="follow")
    kw = {"texture_factory": FakeTex} if textures else {}
    rt = VRRuntime(svc, vr, mirror_factory=lambda r: FakeMirror(np.zeros((200, 200, 4), np.uint8)),
                   fallback_grab=None, **kw)
    rt.system = vr.init(vr.VRApplication_Overlay)
    rt.setup()
    return vr, svc, rt


def px(i: int) -> np.ndarray:
    """A different tiny picture each time (an unchanged one is never uploaded)."""
    a = np.zeros((4, 4, 4), np.uint8)
    a[..., 0], a[..., 1], a[..., 3] = i % 256, i // 256, 255
    return a


def burn(vr, rt, key: str = "connor.polaroid") -> None:
    """Raw uploads until the budget is spent (setup's flash already took one)."""
    ov = rt.overlays[key]
    while vr.raw_used < vr.raw_budget:
        assert ov.set_rgba(px(vr.raw_used + 1), 4, 4)
    assert vr.raw_used == CAP


def warnings(caplog, text):
    return [r for r in caplog.records if r.levelno == logging.WARNING and text in r.getMessage()]


def test_the_fake_runs_out_the_way_steamvr_does(tmp_path):
    """The stand-in is the point of the other tests: shared budget, an error without a message, no refunds."""
    vr, svc, rt = make(tmp_path, textures=False)
    ov_a, ov_b = rt.overlays["connor.polaroid"], rt.overlays["connor.toast"]
    for i in range(CAP - vr.raw_used):
        assert (ov_a if i % 2 else ov_b).set_rgba(px(i), 4, 4)
    assert vr.raw_used == CAP
    with pytest.raises(Exception) as e:
        vr.VROverlay().setOverlayRaw(ov_a.h, (np.ctypeslib.ctypes.c_ubyte * 64)(), 4, 4, 4)
    assert str(e.value) == "" and type(e.value).__name__ == "OverlayError_RequestFailed"
    ov_a.destroy()
    assert vr.raw_used == CAP                                       # nothing is given back


def test_a_card_after_the_cap_falls_back_to_textures_and_still_shows(tmp_path, caplog):
    vr, svc, rt = make(tmp_path, caplog=caplog)
    burn(vr, rt)
    pop = vr.overlay_by_key("connor.popup")
    assert vr.raw_used == CAP and not pop.get("texture") and not rt.raw_refused
    assert rt.cmd_popup(render.toast("title", "after the cap"), 5.0) is True
    assert pop["visible"] and pop.get("texture") and pop["uploads"] == 1
    assert rt.raw_refused and rt.overlays["connor.popup"].failures == 0
    assert vr.raw_used == CAP and pop["raw_calls"] == 1             # the refused try, no more


def test_the_fallback_sticks_for_every_raw_overlay(tmp_path, caplog):
    vr, svc, rt = make(tmp_path, caplog=caplog)
    burn(vr, rt)
    rt.cmd_popup(render.toast("a", "b"), 5.0)                       # the first refusal
    refused = {k: vr.overlay_by_key(k).get("raw_calls", 0) for k in RAW_UPLOAD_KEYS}
    for i, key in enumerate(sorted(RAW_UPLOAD_KEYS)):
        assert rt.overlays[key].set_rgba(px(5000 + i), 4, 4), key
        o = vr.overlay_by_key(key)
        assert o.get("texture") and o.get("raw_calls", 0) == refused[key], key      # not even tried raw again
    rt.cmd_popup(render.toast("c", "d"), 5.0)
    assert vr.overlay_by_key("connor.popup").get("raw_calls") == 1                   # still only the first try


def test_the_fallback_is_logged_once_at_warning(tmp_path, caplog):
    vr, svc, rt = make(tmp_path, caplog=caplog)
    burn(vr, rt)
    for key in sorted(RAW_UPLOAD_KEYS):
        rt.overlays[key].set_rgba(px(7000 + len(key)), 4, 4)
    for i in range(5):
        rt.cmd_popup(render.toast("t", f"{i}"), 5.0)
    hits = warnings(caplog, REFUSED)
    assert len(hits) == 1 and "OverlayError_RequestFailed" in hits[0].getMessage()


def test_the_warning_names_the_error_class_not_empty_parentheses(tmp_path, caplog):
    """pyopenvr's OverlayError has no message: the log used to say `upload rejected ()`."""
    vr, svc, rt = make(tmp_path, textures=False, caplog=caplog)       # nothing to fall back to: it fails, loudly
    burn(vr, rt)
    assert rt.cmd_caption(render.transcript("x", "partial")) is False
    rejected = warnings(caplog, "upload rejected")
    assert rejected and "()" not in rejected[0].getMessage()
    assert "OverlayError_RequestFailed (error 23)" in rejected[0].getMessage(), rejected[0].getMessage()


def test_without_a_texture_path_it_says_so_at_the_start_and_when_raw_dies(tmp_path, caplog):
    vr, svc, rt = make(tmp_path, textures=False, caplog=caplog)
    assert not rt.use_textures
    assert warnings(caplog, "overlay uploads: no texture path")
    burn(vr, rt)
    assert rt.overlays["connor.polaroid"].set_rgba(px(1), 4, 4) is False         # nothing else to try
    rt.overlays["connor.toast"].set_rgba(px(2), 4, 4)
    assert len(warnings(caplog, "refused a raw upload and there is no texture path")) == 1
    assert not warnings(caplog, REFUSED)


def test_the_texture_path_is_logged_at_the_start(tmp_path, caplog):
    make(tmp_path, caplog=caplog)
    assert any("overlay uploads: textures" in r.getMessage() for r in caplog.records)
    assert not warnings(caplog, "no texture path")


def test_a_refusal_that_is_not_the_cap_also_falls_back(tmp_path, caplog):
    """Any raw refusal (SteamVR also did it under per-frame load), not only the 201st."""
    vr, svc, rt = make(tmp_path, budget=0, caplog=caplog)
    assert rt.cmd_popup(render.toast("t", "x"), 5.0) is True
    assert vr.overlay_by_key("connor.popup").get("texture") and rt.raw_refused


def test_the_status_still_says_which_path_overlays_use(tmp_path):
    vr, svc, rt = make(tmp_path)
    assert rt.build_status()["overlay_upload"] == "texture"
