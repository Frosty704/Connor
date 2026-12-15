"""A module's VR button: the runtime reports its edges, and only those of the actions it declares."""
from __future__ import annotations

import pytest

from connor.vr.mock import FakeOpenVR
from connor.vr.runtime import MODULE_ACTIONS, VRRuntime

from helpers import FakeSvc, head


@pytest.fixture
def rt(tmp_path):
    vr = FakeOpenVR()
    vr.poses[0] = head()
    svc = FakeSvc(tmp_path)
    r = VRRuntime(svc, vr, mirror_factory=None, fallback_grab=None)
    r.system = vr.init(vr.VRApplication_Overlay)
    r.setup()
    yield r, vr, svc


def test_edges_reach_the_service(rt):
    r, vr, svc = rt
    assert "chatbox_talk" in MODULE_ACTIONS and r.h["chatbox_talk"]
    r._update_input(0.0)
    assert svc.actions == []
    vr.digital["chatbox_talk"] = True
    r._update_input(0.1)
    r._update_input(0.2)                      # held: one edge, not one per tick
    vr.digital["chatbox_talk"] = False
    r._update_input(0.3)
    assert svc.actions == [("chatbox_talk", True), ("chatbox_talk", False)]


def test_it_never_touches_connors_talk(rt):
    r, vr, svc = rt
    vr.digital["chatbox_talk"] = True
    r._update_input(0.1)
    assert svc.talk == [] and svc.voice == []


def test_connors_talk_never_reaches_it(rt):
    r, vr, svc = rt
    vr.digital["talk"] = True
    r._update_input(0.1)
    assert svc.talk == [True] and svc.actions == []
