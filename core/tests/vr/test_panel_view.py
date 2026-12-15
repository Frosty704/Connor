"""Is the wrist panel in view: the signal the VR panel page counts its clocks in seconds by.

A change of a clock's text is a whole 5.2 MB frame, so the page shows seconds only while the owner is
looking at the panel, and the core says so in `vr.status` (`panel_in_view`), at once on a change. Driven
tick by tick against the fake OpenVR layer; the page's side is in test_clock_cards.py and the demo checks.
"""
from __future__ import annotations

import numpy as np
import pytest

from connor.vr import mathutil as mu
from connor.vr import render
from connor.vr import runtime as R
from connor.vr.mock import FakeMirror, FakeOpenVR
from connor.vr.runtime import VRRuntime

from helpers import FakeSvc, cnrf, head

LOOK_DOWN = mu.translation(0, 1.6, 0) @ mu.rot_x(-50)      # head pitched down at the left wrist


class Ticker:
    def __init__(self, rt):
        self.rt, self.t = rt, 100.0

    def __call__(self, n=1, dt=1 / 60):
        for _ in range(n):
            self.t += dt
            self.rt.tick(self.t, dt)


def make(tmp_path, looking=True, **settings):
    vr = FakeOpenVR()
    vr.poses[0] = LOOK_DOWN if looking else head()
    vr.poses[1] = mu.translation(-0.1, 1.2, -0.35)         # the left controller, in front of the chest
    vr.poses[2] = mu.translation(0.2, 1.2, -0.3)
    settings.setdefault("panel_mode", "wrist")
    settings.setdefault("panel_hand", "left")
    svc = FakeSvc(tmp_path, **settings)
    rt = VRRuntime(svc, vr, mirror_factory=lambda r: FakeMirror(np.zeros((200, 200, 4), np.uint8)), fallback_grab=None)
    rt.system = vr.init(vr.VRApplication_Overlay)
    rt.setup()
    svc.frame_slot.put(cnrf(8, 8))
    return vr, svc, rt, Ticker(rt)


def seen(svc):
    """What the page was last told."""
    return svc.statuses[-1]["panel_in_view"] if svc.statuses else None


def test_looking_at_the_wrist_panel_is_in_view_and_published(tmp_path):
    vr, svc, rt, tick = make(tmp_path)
    tick(30)
    assert rt._wrist_gaze > R.WRIST_IN_VIEW_ALPHA and rt._panel_viewed is True
    assert seen(svc) is True and rt.build_status()["panel_in_view"] is True


def test_looking_away_takes_it_out_of_view_and_says_so(tmp_path):
    vr, svc, rt, tick = make(tmp_path)
    tick(30)
    vr.poses[0] = head()
    tick(60)
    assert rt._wrist_gaze < R.WRIST_AWAY_ALPHA and rt._panel_viewed is False
    assert seen(svc) is False


def test_a_panel_not_yet_looked_at_is_out_of_view(tmp_path):
    vr, svc, rt, tick = make(tmp_path, looking=False)
    tick(60)
    assert rt._panel_viewed is False and rt.build_status()["panel_in_view"] is False
    assert seen(svc) in (False, None)


def test_a_change_is_published_at_once_not_with_the_next_status(tmp_path):
    vr, svc, rt, tick = make(tmp_path, looking=False)
    tick(60)
    rt._maybe_status(tick.t)                                   # one just went out: the next is 5 s away
    n = len(svc.statuses)
    rt._maybe_status(tick.t + 0.1)
    assert len(svc.statuses) == n                              # nothing changed, so nothing goes
    vr.poses[0] = LOOK_DOWN
    tick(30)
    assert rt._panel_viewed is True and seen(svc) is True
    assert len(svc.statuses) > n                               # and it was sent within the 5 s


def test_a_wobble_at_the_edge_changes_nothing(tmp_path):
    """Above 0.85 in, under 0.70 out, and between them whichever it was: no repaint either way."""
    vr, svc, rt, tick = make(tmp_path)
    tick(30)
    assert rt._panel_viewed
    n = len(svc.statuses)
    for alpha in (0.80, 0.72, 0.84, 0.71):
        rt._wrist_gaze = alpha
        rt._track_panel_view()
        assert rt._panel_viewed is True
    rt._wrist_gaze = 0.65
    rt._track_panel_view()
    assert rt._panel_viewed is False and rt._status_at == 0.0
    for alpha in (0.72, 0.80, 0.84, 0.85):                      # coming back needs more than "between"
        rt._wrist_gaze = alpha
        rt._track_panel_view()
        assert rt._panel_viewed is False
    rt._wrist_gaze = 0.86
    rt._track_panel_view()
    assert rt._panel_viewed is True
    assert len(svc.statuses) == n                               # (only the status step publishes)


def test_the_same_state_again_asks_for_no_status(tmp_path):
    vr, svc, rt, tick = make(tmp_path)
    tick(30)
    rt._status_at = 123.0
    rt._track_panel_view()
    rt._track_panel_view()
    assert rt._status_at == 123.0


def test_a_hidden_panel_is_not_in_view(tmp_path):
    vr, svc, rt, tick = make(tmp_path)
    tick(30)
    assert rt._panel_viewed
    rt.cmd_panel_visible(False)                                # the owner turned it off on the controller
    tick(5)
    assert rt._panel_viewed is False and seen(svc) is False


def test_a_tracking_dropout_is_not_in_view(tmp_path):
    vr, svc, rt, tick = make(tmp_path)
    tick(30)
    rt.hmd = None                                              # the poses step would put it back: ask _update_panel as is
    rt._update_panel(1 / 60)
    assert not rt.overlays["connor.panel"].visible
    assert rt._panel_viewed is False and rt._status_at == 0.0


@pytest.mark.parametrize("settings", [
    {"wrist_fade": False},                                      # its alpha says nothing: always 1
    {"panel_mode": "follow"},                                   # nothing says where the owner looks
    {"panel_mode": "world"},
])
def test_where_nothing_says_the_owner_is_looking_the_clocks_stay_coarse(tmp_path, settings):
    vr, svc, rt, tick = make(tmp_path, **settings)
    tick(60)
    assert rt.overlays["connor.panel"].visible
    assert rt._panel_viewed is False and rt.build_status()["panel_in_view"] is False


# --- a panel that is visible but not placed by the gaze says nothing about where the owner looks ----------------
# Each case below has the head turned away from the wrist. The fade's own alpha (`_wrist_alpha`) is forced to 1.0
# in them (and starts there), which is not the owner looking: neither the clocks nor the caption may take it so.

def _no_controller(vr, svc, rt, tick):
    vr.roles.pop(1)                                            # no controller on panel_hand: it falls back to follow
    rt._devices_dirty = True


def _no_pose(vr, svc, rt, tick):
    vr.poses.pop(1)                                            # the controller's pose went invalid: no wrist world pose


def _toast(vr, svc, rt, tick):
    rt.cmd_toast("Timer", "done", "info", False)               # a toast shows the panel in full for 5 s


def _confirmation(vr, svc, rt, tick):
    rt.cmd_force_panel(True)                                   # a confirmation holds the panel visible


FORCED = {"a_no_controller": _no_controller, "b_no_pose": _no_pose, "c_toast": _toast, "d_confirmation": _confirmation}


def away_and(tmp_path, how):
    """Looked at the panel, then `how` makes it show without the gaze while the head looks away. With no
    controller it happens before the head turns: the fade then stops with its alpha wherever it was (full)."""
    vr, svc, rt, tick = make(tmp_path)
    tick(30)
    assert rt._panel_viewed is True
    first = how == "a_no_controller"
    if first:
        FORCED[how](vr, svc, rt, tick)
        tick(1)
    vr.poses[0] = head()
    tick(60)
    if not first:
        assert rt._panel_viewed is False                       # looking away was enough, until it was forced
        FORCED[how](vr, svc, rt, tick)
    tick(30)                                                   # half a second: inside every toast
    return vr, svc, rt, tick


@pytest.mark.parametrize("how", FORCED)
def test_a_panel_shown_without_the_gaze_is_not_in_view_while_the_head_looks_away(tmp_path, how):
    vr, svc, rt, tick = away_and(tmp_path, how)
    panel = rt.overlays["connor.panel"]
    assert panel.visible and rt._wrist_alpha > R.WRIST_IN_VIEW_ALPHA   # it does show, in full
    assert rt._wrist_gaze is None
    assert rt._panel_viewed is False and rt.build_status()["panel_in_view"] is False
    assert seen(svc) is False
    tick(300)                                                  # and not only for a moment: no time limit
    if how != "c_toast":                                       # (a toast ends on its own; the rest has no end)
        assert rt._panel_viewed is False and rt._wrist_gaze is None


def test_a_panel_with_no_controller_is_not_in_view_from_the_start(tmp_path):
    """The case that has no 'before': _wrist_alpha starts at 1.0 and nothing ever lowers it."""
    vr, svc, rt, tick = make(tmp_path, looking=False)
    _no_controller(vr, svc, rt, tick)
    tick(120)
    assert "left" not in rt.hand_index and rt._wrist_alpha == 1.0
    assert rt._wrist_gaze is None and rt._panel_viewed is False and seen(svc) in (False, None)


@pytest.mark.parametrize("how", FORCED)
def test_the_caption_and_a_card_show_unless_the_owner_is_really_looking_at_the_panel(tmp_path, how):
    vr, svc, rt, tick = away_and(tmp_path, how)
    assert rt.overlays["connor.panel"].visible
    assert rt.cmd_caption(render.transcript("hello", "final")) is True
    assert vr.overlay_by_key("connor.caption")["visible"] and rt._held_caption is None
    assert rt.cmd_popup(render.toast("t", "x"), 6.0) is True and rt._held_card is None


def test_the_caption_shows_from_the_start_with_no_controller_on_the_panels_hand(tmp_path):
    vr, svc, rt, tick = make(tmp_path, looking=False)
    _no_controller(vr, svc, rt, tick)
    tick(5)
    assert rt.cmd_caption(render.transcript("hello", "final")) is True
    assert vr.overlay_by_key("connor.caption")["visible"] and rt._held_caption is None


def test_a_held_caption_goes_up_when_a_toast_takes_the_gaze_out_of_the_panel(tmp_path):
    """What waited during a glance doesn't wait for a toast to end: it says nothing about where they look."""
    vr, svc, rt, tick = make(tmp_path)
    tick(30)
    assert rt.cmd_caption(render.transcript("hello", "final")) is False and rt._held_caption is not None
    _toast(vr, svc, rt, tick)
    tick(30)
    assert rt._held_caption is None and vr.overlay_by_key("connor.caption")["visible"]


def test_looking_at_the_panel_again_after_a_forced_spell_needs_the_real_gaze(tmp_path):
    vr, svc, rt, tick = away_and(tmp_path, "d_confirmation")
    rt.cmd_force_panel(False)
    tick(30)                                                   # back on the gaze, still looking away
    assert rt._wrist_gaze is not None and rt._wrist_gaze < R.WRIST_AWAY_ALPHA and rt._panel_viewed is False
    vr.poses[0] = LOOK_DOWN
    tick(30)
    assert rt._panel_viewed is True and rt._wrist_gaze > R.WRIST_IN_VIEW_ALPHA
