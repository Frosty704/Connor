"""VR thread logic driven tick-by-tick against the fake OpenVR layer."""
from __future__ import annotations

import inspect

import numpy as np
import pytest

from connor.vr import mathutil as mu
from connor.vr.mock import FakeMirror, FakeOpenVR
from connor.vr.runtime import VRRuntime, panel_input_event

from helpers import FakeSvc, cnrf, head

L = [0.05, 0.05, 0.95, 0.95, 0.95]
FIST = [0.9] * 5


def make(tmp_path, mirror_img=None, **settings):
    vr = FakeOpenVR()
    vr.poses[0] = head()
    vr.poses[1] = mu.translation(-0.2, 1.2, -0.3)
    vr.poses[2] = mu.translation(0.2, 1.2, -0.3)
    svc = FakeSvc(tmp_path, **settings)
    img = mirror_img if mirror_img is not None else np.zeros((200, 200, 4), np.uint8)
    rt = VRRuntime(svc, vr, mirror_factory=lambda r: FakeMirror(img), fallback_grab=None)
    rt.system = vr.init(vr.VRApplication_Overlay)
    rt.setup()
    return vr, svc, rt


class Ticker:
    def __init__(self, rt):
        self.rt, self.t = rt, 100.0

    def __call__(self, n=1, dt=1 / 60):
        ok = True
        for _ in range(n):
            self.t += dt
            ok = self.rt.tick(self.t, dt)
        return ok


def test_setup_creates_overlays_and_input(tmp_path):
    vr, svc, rt = make(tmp_path)
    assert vr.app_type == vr.VRApplication_Overlay
    assert vr.manifest_path and vr.manifest_path.endswith("actions.json")
    keys = {o["key"] for o in vr.overlays.values()}
    assert {"connor.panel", "connor.toast", "connor.image", "connor.popup", "connor.dashboard",
            "connor.vf.tl", "connor.vf.br"} <= keys
    for k in ("connor.vf.tl", "connor.vf.tr", "connor.vf.bl", "connor.vf.br", "connor.flash"):
        assert vr.overlay_by_key(k)["uploads"] == 1          # static textures uploaded exactly once
    dash = vr.overlay_by_key("connor.dashboard")
    assert dash["dashboard"] and dash["input_method"] == vr.VROverlayInputMethod_Mouse
    assert vr.overlay_by_key("connor.dashboard.thumb")["file"].endswith(".png")
    panel = vr.overlay_by_key("connor.panel")
    assert panel["input_method"] == vr.VROverlayInputMethod_Mouse
    assert abs(panel["width"] - svc.vr_settings().panel_width_m) < 1e-6


def test_panel_frame_upload_converts_and_throttles(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    tick = Ticker(rt)
    svc.frame_slot.put(cnrf(4, 3, bgra=(1, 2, 3, 200)))
    tick()
    panel = vr.overlay_by_key("connor.panel")
    w, h, bpp, data = panel["raw"]
    assert (w, h, bpp) == (4, 3, 4)
    assert data[:4] == bytes([3, 2, 1, 200])          # BGRA -> RGBA
    assert panel["mouse_scale"] == (4.0, 3.0)
    assert panel["visible"]
    # a second frame right away is held back (<=30 fps), newest wins later
    svc.frame_slot.put(cnrf(4, 3, bgra=(9, 9, 9, 9)))
    svc.frame_slot.put(cnrf(4, 3, bgra=(5, 6, 7, 8)))
    tick(1, dt=0.005)
    assert panel["uploads"] == 1
    tick(1, dt=0.04)
    assert panel["uploads"] == 2 and panel["raw"][3][:4] == bytes([7, 6, 5, 8])


def test_panel_input_y_flip_and_scroll(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    tick = Ticker(rt)
    svc.frame_slot.put(cnrf(200, 100))
    tick()
    vr.push_overlay_event("connor.panel", "MouseMove", x=10, y=30)
    vr.push_overlay_event("connor.panel", "MouseButtonDown", x=10, y=30, button=1)
    vr.push_overlay_event("connor.panel", "ScrollDiscrete", xdelta=0, ydelta=1.0)
    tick()
    inputs = [d for t, d in svc.emitted if t == "vr.panel.input"]
    assert inputs[0] == {"kind": "move", "x": 10, "y": 70, "button": "left", "dx": 0, "dy": 0}
    assert inputs[1]["kind"] == "down"
    assert inputs[2]["kind"] == "scroll" and inputs[2]["dy"] == -100 and (inputs[2]["x"], inputs[2]["y"]) == (10, 70)


def test_panel_input_event_ignores_other_events():
    vr = FakeOpenVR()
    ev = vr.VREvent_t()
    ev.eventType = vr.VREvent_ButtonPress
    assert panel_input_event(vr, ev, (10, 10), (0, 0)) is None


def test_follow_mode_places_panel_in_front(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    tick = Ticker(rt)
    svc.frame_slot.put(cnrf(8, 8))
    tick()
    M = vr.overlay_by_key("connor.panel")["abs"]
    assert M is not None and M[2, 3] < -0.5 and abs(M[0, 3]) < 1e-6
    assert mu.facing_cos(M, (0, 1.6, 0)) > 0.95


LOOK_DOWN = mu.translation(0, 1.6, 0) @ mu.rot_x(-50)      # head pitched down at the left wrist


def test_wrist_mode_relative_and_fade(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="wrist", panel_hand="left")
    tick = Ticker(rt)
    svc.frame_slot.put(cnrf(8, 8))
    vr.poses[1] = mu.translation(-0.1, 1.2, -0.35)         # controller in front of the chest
    vr.poses[0] = LOOK_DOWN                                   # looking at it
    tick(30)
    panel = vr.overlay_by_key("connor.panel")
    dev, off = panel["rel"]
    assert dev == 1 and np.allclose(off, mu.wrist_transform("left", svc.vr_settings()))
    assert abs(panel["width"] - svc.vr_settings().wrist_width_m) < 1e-6
    assert panel["visible"] and panel.get("alpha", 1.0) > 0.95
    vr.poses[0] = head()                                      # looking straight ahead -> fades, smoothly
    tick(1)
    assert panel["alpha"] > 0.5                               # no popping
    tick(60)
    assert abs(panel["alpha"] - svc.vr_settings().wrist_fade_min) < 0.02
    assert panel["visible"]                                   # faded, still there and clickable
    rt.post(rt.cmd_force_panel, True)                         # a confirmation is pending -> full
    tick(60)
    assert panel["alpha"] > 0.95
    rt.post(rt.cmd_force_panel, False)
    svc.settings.update({"vr": {"wrist_fade": False}})
    tick(60)
    assert panel["alpha"] > 0.95


def test_wrist_settings_offset_applies(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="wrist", panel_hand="right")
    svc.settings.update({"vr": {"wrist_x_cm": 3, "wrist_pitch_deg": -30, "wrist_roll_deg": 10, "wrist_width_m": 0.3}})
    svc.frame_slot.put(cnrf(8, 8))
    Ticker(rt)()
    panel = vr.overlay_by_key("connor.panel")
    dev, off = panel["rel"]
    assert dev == 2 and abs(off[0, 3] + 0.03) < 1e-6          # mirrored for the right hand
    assert abs(panel["width"] - 0.3) < 1e-6


def test_wrist_adjust_in_vr_saves_offset(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="wrist", panel_hand="left")
    tick = Ticker(rt)
    svc.frame_slot.put(cnrf(8, 8))
    ctrl = mu.translation(-0.1, 1.2, -0.35)
    vr.poses[1] = ctrl
    vr.poses[0] = LOOK_DOWN
    tick()
    panel_world = ctrl @ mu.wrist_transform("left", svc.vr_settings())
    grab = mu.translation(*panel_world[:3, 3]) @ mu.translation(0.05, 0, 0)
    vr.action_poses["pose_right"] = grab
    vr.digital["grab_panel@right"] = True
    tick()
    vr.action_poses["pose_right"] = mu.translation(0, 0.05, 0) @ grab   # move the panel 5 cm up
    tick()
    dev, off = vr.overlay_by_key("connor.panel")["rel"]
    assert abs(off[1, 3] - 0.11) < 1e-6                       # live while held
    assert not svc.saved_settings
    vr.digital["grab_panel@right"] = False
    tick()
    assert svc.saved_settings == [{"wrist_x_cm": 0.0, "wrist_y_cm": 11.0, "wrist_z_cm": 8.0,
                                   "wrist_pitch_deg": -50.0, "wrist_yaw_deg": 0.0, "wrist_roll_deg": 0.0}]
    rt.post(rt.cmd_apply_settings)
    tick()
    assert rt._wrist_override is None
    assert abs(vr.overlay_by_key("connor.panel")["rel"][1][1, 3] - 0.11) < 1e-6


def test_wrist_adjust_ignores_far_grabs_and_panel_hand(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="wrist", panel_hand="left")
    tick = Ticker(rt)
    svc.frame_slot.put(cnrf(8, 8))
    tick()
    vr.action_poses["pose_right"] = mu.translation(1, 1, 1)
    vr.action_poses["pose_left"] = mu.translation(-0.1, 1.2, -0.35)
    vr.digital["grab_panel"] = True
    tick(3)
    vr.digital["grab_panel"] = False
    tick()
    assert not svc.saved_settings and rt._wrist_override is None


def test_wrist_falls_back_to_follow_without_controller(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="wrist")
    vr.roles.clear()
    rt._refresh_devices()
    svc.frame_slot.put(cnrf(8, 8))
    Ticker(rt)()
    assert vr.overlay_by_key("connor.panel")["abs"] is not None


def test_toggle_panel_and_talk_edges(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    tick = Ticker(rt)
    svc.frame_slot.put(cnrf(8, 8))
    tick()
    vr.digital["talk"] = True
    tick(3)
    vr.digital["talk"] = False
    tick()
    assert svc.talk == [True, False]
    vr.digital["toggle_panel"] = True
    tick()
    assert not vr.overlay_by_key("connor.panel")["visible"]
    vr.digital["stop_speaking"] = True
    tick()
    assert svc.voice == ["stop_speaking"]


def _frame_scene(vr):
    """Both hands in front of the face, about 30 cm apart, in L pose."""
    vr.action_poses["pose_left"] = mu.translation(-0.15, 1.5, -0.5)
    vr.action_poses["pose_right"] = mu.translation(0.15, 1.7, -0.5)
    vr.curls["skeleton_left"] = L
    vr.curls["skeleton_right"] = L


def test_hand_frame_hold_to_snap(tmp_path):
    img = np.zeros((1000, 1000, 4), np.uint8)
    img[..., 0] = (np.arange(1000) // 4)[None, :]    # red = column index / 4
    vr, svc, rt = make(tmp_path, mirror_img=img, gesture_hold_ms=500)
    tick = Ticker(rt)
    _frame_scene(vr)
    tick(15)                                          # 0.25 s: armed, viewfinder up, no shot yet
    vf = vr.overlay_by_key("connor.vf.tl")
    assert vf["visible"] and not svc.captures
    assert all(vr.overlay_by_key(f"connor.vf.{c}")["visible"] for c in ("tr", "bl", "br"))
    assert any(("/actions/connor_frame", vr.k_nActionSetOverlayGlobalPriorityMin) in s
               for s in vr.action_sets_log)
    tick(30)                                          # > 0.5 s steady -> shutter
    assert len(svc.captures) == 1
    crop, source, meta, talk_held = svc.captures[0]
    assert source == "vr_frame" and meta["via"] == "d3d11_mirror"
    x0, y0, x1, y1 = meta["px_box"]
    assert 0 < x0 < 500 < x1 < 1000 and crop.shape == (y1 - y0, x1 - x0, 4)
    assert crop[0, 0, 0] == x0 // 4                   # crop came from the right columns
    assert abs(crop.shape[1] / crop.shape[0] - meta["aspect"]) < 0.05   # photo aspect = hands' rect
    assert ("vr.shutter", {"source": "vr_frame", "auto_ask": False}) in svc.emitted
    assert {h[0] for h in vr.haptics} >= {"haptic_left", "haptic_right"}
    assert not vf["visible"]
    assert vf["uploads"] == 1                         # brackets never re-uploaded (no flicker)
    assert rt.capture_via == "d3d11_mirror"
    tick(60)                                          # still posed -> no second shot
    assert len(svc.captures) == 1


def test_trigger_shutter_and_frame_layer_off_when_not_framing(tmp_path):
    vr, svc, rt = make(tmp_path, gesture_hold_ms=0)
    tick = Ticker(rt)
    tick(3)
    assert all(len(s) == 1 for s in vr.action_sets_log)    # no frame layer -> trigger untouched
    _frame_scene(vr)
    tick(15)
    assert not svc.captures
    vr.digital["capture"] = True
    tick(2)
    assert len(svc.captures) == 1


def test_frame_requires_hands_in_view(tmp_path):
    vr, svc, rt = make(tmp_path, gesture_hold_ms=100)
    tick = Ticker(rt)
    vr.action_poses["pose_left"] = mu.translation(-0.3, 0.9, 0.0)   # hands down by the hips
    vr.action_poses["pose_right"] = mu.translation(0.3, 0.9, 0.0)
    vr.curls["skeleton_left"] = L
    vr.curls["skeleton_right"] = L
    tick(60)
    assert not svc.captures and not vr.overlay_by_key("connor.vf.tl")["visible"]


def test_frame_mode_button_without_gesture(tmp_path):
    vr, svc, rt = make(tmp_path, gesture_capture=False, gesture_hold_ms=0)
    tick = Ticker(rt)
    _frame_scene(vr)
    vr.digital["frame_mode"] = True
    tick(3)
    assert vr.overlay_by_key("connor.vf.tl")["visible"]


def test_quit_event_acknowledged(tmp_path):
    vr, svc, rt = make(tmp_path)
    tick = Ticker(rt)
    assert tick()
    vr.push_event("Quit")
    assert tick() is False and vr.quit_acknowledged


def test_toast_shows_and_expires(tmp_path, monkeypatch):
    vr, svc, rt = make(tmp_path)
    tick = Ticker(rt)
    rt.post(rt.cmd_toast, "Timer", "Pasta", "info", True)
    import connor.vr.runtime as rmod
    t0 = rmod.time.monotonic()
    tick.t = t0
    tick()
    toast = vr.overlay_by_key("connor.toast")
    assert toast["visible"] and toast["rel"][0] == 0
    assert vr.haptics
    tick.t = t0 + 10
    tick()
    assert not toast["visible"]


def test_status_reports_controllers(tmp_path):
    vr, svc, rt = make(tmp_path)
    Ticker(rt)()
    st = svc.statuses[-1]
    assert st["connected"] and st["hmd"] == "Steam Frame"
    roles = {c["role"]: c for c in st["controllers"]}
    assert roles["left"]["battery"] == 80 and roles["left"]["type"] == "frame_controller"
    assert roles["right"]["battery"] == 55


def test_capture_full_and_register_autolaunch(tmp_path):
    vr, svc, rt = make(tmp_path)
    fut = rt.call(rt.cmd_capture_full)
    Ticker(rt)()
    img, meta = fut.result(timeout=1)
    assert img.shape == (200, 200, 4) and meta["eye"] == "left"
    manifest = svc.prepare_app_manifest()
    fut = rt.call(rt.cmd_register_autolaunch, manifest, True)
    Ticker(rt)()
    assert fut.result(timeout=1) == {"installed": True, "autolaunch": True}
    assert vr.autolaunch["connor.assistant"] is True and vr.app_manifests[-1][1] is False


def test_world_mode_grab(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="world")
    tick = Ticker(rt)
    svc.frame_slot.put(cnrf(8, 8))
    tick()
    M0 = vr.overlay_by_key("connor.panel")["abs"].copy()
    hand = mu.translation(*M0[:3, 3])
    vr.action_poses["pose_right"] = hand
    vr.digital["grab_panel@right"] = True
    tick()
    vr.action_poses["pose_right"] = mu.translation(0.3, 0, 0) @ hand
    tick()
    M1 = vr.overlay_by_key("connor.panel")["abs"]
    assert np.allclose(M1[:3, 3], M0[:3, 3] + (0.3, 0, 0), atol=1e-5)


# --------------------------------------------------------------------------- app identity / bindings
def test_app_identity_registered_temporarily_before_action_manifest(tmp_path):
    import json
    from pathlib import Path
    vr, svc, rt = make(tmp_path)
    names = [c[0] for c in vr.call_log]
    assert names.index("addApplicationManifest") < names.index("identifyApplication") \
        < names.index("setActionManifestPath")
    add = next(c for c in vr.call_log if c[0] == "addApplicationManifest")
    assert add[2] is True                                     # temporary: nothing persistent
    assert vr.autolaunch == {}                                # never auto-launch on attach
    assert ("identifyApplication", "connor.assistant") in vr.call_log
    m = json.loads(Path(add[1]).read_text(encoding="utf-8"))["applications"][0]
    assert Path(m["action_manifest_path"]).is_absolute()
    assert Path(m["action_manifest_path"]).resolve() == Path(vr.manifest_path).resolve()
    am = json.loads(Path(m["action_manifest_path"]).read_text(encoding="utf-8"))
    ctypes_ = {b["controller_type"] for b in am["default_bindings"]}
    assert "frame_controller" in ctypes_
    for b in am["default_bindings"]:                          # every default binding file is valid JSON
        json.loads((Path(m["action_manifest_path"]).parent / b["binding_url"]).read_text(encoding="utf-8"))
    assert rt.build_status()["app_identified"] is True


# --------------------------------------------------------------------------- upload robustness
def test_failing_overlay_backs_off_and_is_recreated_others_unaffected(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    tick = Ticker(rt)
    vr.fail_uploads.add("connor.panel")
    old_handle = vr.overlay_by_key("connor.panel")["handle"]
    for i in range(400):                                      # ~6.7 s of frames at 60 Hz
        if i % 2 == 0:
            svc.frame_slot.put(cnrf(8, 8, bgra=(i % 255, 0, 0, 255)))
        tick()
    panel = vr.overlay_by_key("connor.panel")
    assert panel["raw_calls"] < 20                            # backed off, not hammered every frame
    assert panel["handle"] != old_handle                      # re-created after repeated failures
    assert rt.overlays["connor.panel"].recreated >= 1
    rt.post(rt.cmd_toast, "Still", "works", "info", False)   # other overlays keep working
    tick()
    assert vr.overlay_by_key("connor.toast")["visible"] and vr.overlay_by_key("connor.toast")["uploads"] == 1
    vr.fail_uploads.clear()
    for _ in range(40 * 60):
        svc.frame_slot.put(cnrf(8, 8, bgra=(7, 7, 7, 255)))
        tick()
        if vr.overlay_by_key("connor.panel").get("raw"):
            break
    assert vr.overlay_by_key("connor.panel")["raw"][3][:4] == bytes([7, 7, 7, 255])
    assert vr.overlay_by_key("connor.panel")["visible"]


def test_unchanged_pixels_are_not_reuploaded(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    tick = Ticker(rt)
    for _ in range(10):
        svc.frame_slot.put(cnrf(8, 8))
        tick(3)
    assert vr.overlay_by_key("connor.panel")["uploads"] == 1


def test_panel_watchdog_recreates_when_uploads_never_succeed(tmp_path, monkeypatch):
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    tick = Ticker(rt)
    monkeypatch.setattr(type(rt.overlays["connor.panel"]), "RECREATE_AFTER", 10 ** 6)  # only the watchdog
    vr.fail_uploads.add("connor.panel")
    for i in range(12 * 60):
        svc.frame_slot.put(cnrf(8, 8, bgra=(i % 255, 1, 1, 255)))
        tick()
    assert rt.overlays["connor.panel"].recreated >= 1


def test_texture_path_used_when_available(tmp_path):
    class FakeTex:
        n = 0

        def update(self, arr):
            FakeTex.n += 1
            return 0xABC0 + FakeTex.n

        def close(self):
            pass

    vr = FakeOpenVR()
    vr.poses[0] = head()
    svc = FakeSvc(tmp_path, panel_mode="follow")
    rt = VRRuntime(svc, vr, texture_factory=FakeTex)
    rt.system = vr.init(vr.VRApplication_Overlay)
    rt.setup()
    svc.frame_slot.put(cnrf(8, 8))
    Ticker(rt)()
    panel = vr.overlay_by_key("connor.panel")
    assert panel.get("texture") and panel["texture"][1] == vr.TextureType_DirectX and not panel.get("raw")
    assert rt.build_status()["overlay_upload"] == "texture"


# --------------------------------------------------------------------------- dashboard
def test_dashboard_overlay_mirrors_panel_and_forwards_input(tmp_path):
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    tick = Ticker(rt)
    dash = vr.overlay_by_key("connor.dashboard")
    svc.frame_slot.put(cnrf(20, 10, bgra=(1, 2, 3, 255)))
    tick()
    assert dash["uploads"] == 0                               # dashboard closed: no extra uploads
    dash["dashboard_shown"] = True
    tick(20)
    assert dash["uploads"] == 1 and dash["raw"][3][:4] == bytes([3, 2, 1, 255])
    assert dash["mouse_scale"] == (20.0, 10.0)
    vr.push_overlay_event("connor.dashboard", "MouseButtonDown", x=5, y=2, button=1)
    tick()
    assert ("vr.panel.input", {"kind": "down", "x": 5, "y": 8, "button": "left", "dx": 0, "dy": 0}) in svc.emitted


# --------------------------------------------------------------------------- pop-ups
def test_popup_fades_in_follows_and_expires_and_is_replaced(tmp_path):
    from PIL import Image
    vr, svc, rt = make(tmp_path, panel_mode="follow")
    tick = Ticker(rt)
    tick()
    rt.post(rt.cmd_popup, Image.new("RGBA", (720, 300), "green"), 2.0)
    tick()
    ov = vr.overlay_by_key("connor.popup")
    assert ov["visible"] and ov["alpha"] < 0.3 and ov["abs"] is not None
    assert ov["abs"][2, 3] < -0.6                             # in front of the user
    tick(30)
    assert ov["alpha"] > 0.99
    rt.post(rt.cmd_popup, Image.new("RGBA", (720, 200), "red"), 2.0)   # newer card replaces
    tick()
    assert ov["raw"][1] == 200 and ov["uploads"] == 2
    tick(150)
    assert not ov["visible"]


def at_the_wrist(tmp_path, **settings):
    """Everything set up, and the owner looking at the wrist panel."""
    vr, svc, rt = make(tmp_path, panel_mode="wrist", panel_hand="left", **settings)
    tick = Ticker(rt)
    vr.poses[1] = mu.translation(-0.1, 1.2, -0.35)
    vr.poses[0] = LOOK_DOWN
    svc.frame_slot.put(cnrf(8, 8))
    tick(30)
    assert vr.overlay_by_key("connor.panel")["visible"] and rt._wrist_alpha > 0.85
    assert (rt._wrist_gaze or 0) > 0.85 or not rt.svc.vr_settings().wrist_fade     # looked at, as the gaze says
    return vr, svc, rt, tick


def card(h=50, color="green"):
    from PIL import Image
    return Image.new("RGBA", (100, h), color)


def record_openvr(rt):
    """Every call made on the OpenVR interfaces, by name, from here on."""
    calls = []
    for api in {id(a): a for a in (rt.overlay, rt.system, rt.input, rt.compositor)}.values():
        for name, fn in inspect.getmembers(api, inspect.ismethod):
            if not name.startswith("_"):
                def wrap(name=name, fn=fn):
                    def call(*a, **k):
                        calls.append(name)
                        return fn(*a, **k)
                    return call
                setattr(api, name, wrap())
    return calls


def test_a_card_waits_while_looking_at_the_wrist_panel(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    fut = rt.call(rt.cmd_popup, card(), 3.0)
    tick()
    ov = vr.overlay_by_key("connor.popup")
    assert fut.result(timeout=1) is False and not ov["visible"] and ov["uploads"] == 0


def test_a_panel_that_never_fades_does_not_swallow_cards(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path, wrist_fade=False)
    assert rt._wrist_alpha == pytest.approx(1.0)
    fut = rt.call(rt.cmd_popup, card(), 3.0)
    tick()
    assert fut.result(timeout=1) is True and vr.overlay_by_key("connor.popup")["visible"]
    assert rt._held_card is None


def test_a_held_card_floats_on_look_away_for_what_is_left_of_its_time(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    ov = vr.overlay_by_key("connor.popup")
    rt.post(rt.cmd_popup, card(), 6.0)
    tick()
    arrived = tick.t
    tick(120)                                                 # a 2 s glance
    assert not ov["visible"] and ov["uploads"] == 0
    vr.poses[0] = head()
    for _ in range(60):
        tick()
        if ov["visible"]:
            break
    assert ov["visible"] and ov["uploads"] == 1 and ov["alpha"] < 0.3   # it fades in, in front of them
    assert ov["abs"][2, 3] < -0.6 and rt._held_card is None
    assert rt._popup[1] == pytest.approx(arrived + 6.0)       # no extra time for being late
    assert rt._popup[0] >= arrived + 2.0
    tick(int((arrived + 6.0 - 0.1 - tick.t) * 60))
    assert ov["visible"]
    tick(12)
    assert not ov["visible"] and ov["uploads"] == 1


def test_a_held_card_that_expired_never_appears(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    ov = vr.overlay_by_key("connor.popup")
    rt.post(rt.cmd_popup, card(), 3.0)
    tick(200)                                                 # past its time, still looking
    assert rt._held_card is None
    vr.poses[0] = head()
    tick(60)
    assert not ov["visible"] and ov["uploads"] == 0


def test_a_card_with_too_little_left_to_be_seen_never_appears(tmp_path):
    from connor.vr.runtime import HELD_CARD_MIN_S
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    ov = vr.overlay_by_key("connor.popup")
    rt.post(rt.cmd_popup, card(), 3.0)
    tick()
    tick(int((3.0 - HELD_CARD_MIN_S + 0.05) * 60))            # not expired yet, but a flicker at best
    vr.poses[0] = head()
    tick(60)
    assert not ov["visible"] and ov["uploads"] == 0


def test_a_newer_card_replaces_a_held_one(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    ov = vr.overlay_by_key("connor.popup")
    rt.post(rt.cmd_popup, card(50, "red"), 2.0)
    tick(30)
    rt.post(rt.cmd_popup, card(80, "green"), 6.0)
    tick()
    arrived = tick.t
    tick(90)                                                  # the older card's time has passed
    vr.poses[0] = head()
    tick(30)
    assert ov["visible"] and ov["uploads"] == 1 and ov["raw"][1] == 80
    assert rt._popup[1] == pytest.approx(arrived + 6.0)


def test_a_wobble_lets_nothing_go(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    ov = vr.overlay_by_key("connor.popup")
    rt.post(rt.cmd_popup, card(), 6.0)
    tick()
    rt._wrist_gaze = 0.75                                     # under "in view", not yet "looked away"
    rt._float_held()
    assert not ov["visible"] and rt._held_card is not None
    rt._wrist_gaze = 0.65
    rt._float_held()
    assert ov["visible"] and rt._held_card is None


def test_a_tracking_dropout_is_not_looking_away(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    ov = vr.overlay_by_key("connor.popup")
    rt.post(rt.cmd_popup, card(), 6.0)
    tick()
    rt.hmd = None                                             # as _update_panel sees it: the panel goes too
    rt.overlays["connor.panel"].hide()
    rt._float_held()
    assert not ov["visible"] and rt._held_card is not None


def test_a_card_that_floats_at_once_ends_an_older_held_one(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    ov = vr.overlay_by_key("connor.popup")
    rt.post(rt.cmd_popup, card(50), 6.0)
    tick()
    rt._wrist_gaze = 0.75
    assert rt.cmd_popup(card(80), 6.0) is True and ov["raw"][1] == 80
    assert rt._held_card is None


def test_a_card_already_floating_behaves_as_it_did(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    ov = vr.overlay_by_key("connor.popup")
    vr.poses[0] = head()
    tick(60)
    rt.post(rt.cmd_popup, card(), 3.0)
    tick()
    until = rt._popup[1]
    vr.poses[0] = LOOK_DOWN
    tick(60)
    assert rt._wrist_gaze > 0.85 and ov["visible"] and rt._popup[1] == until and ov["uploads"] == 1
    tick(int((until - tick.t) * 60) + 2)
    assert not ov["visible"]


def test_turning_cards_off_clears_a_held_card_and_stops_one_being_drawn(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    ov = vr.overlay_by_key("connor.popup")
    rt.post(rt.cmd_popup, card(), 6.0)
    tick()
    svc.settings.update({"vr": {"popup_cards": False}})
    rt.post(rt.cmd_apply_settings)
    tick()
    assert rt._held_card is None
    rt.post(rt.cmd_popup, card(), 6.0)                        # its render finished after the switch
    tick()
    vr.poses[0] = head()
    tick(60)
    assert rt._held_card is None and not ov["visible"] and ov["uploads"] == 0


def test_settings_that_leave_cards_on_keep_the_held_card(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    rt.post(rt.cmd_popup, card(), 6.0)
    tick()
    svc.settings.update({"vr": {"popup_seconds": 9.0}})
    rt.post(rt.cmd_apply_settings)
    tick()
    assert rt._held_card is not None


def test_disconnect_clears_what_is_held(tmp_path):
    from PIL import Image
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    rt.post(rt.cmd_popup, card(), 6.0)
    rt.post(rt.cmd_caption, Image.new("RGBA", (64, 8)))
    tick()
    assert rt._held_card is not None and rt._held_caption is not None
    rt.teardown()
    assert rt._held_card is None and rt._held_caption is None


def test_a_photo_leaves_out_what_is_held_and_does_not_let_it_go(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    ov = vr.overlay_by_key("connor.popup")
    rt.post(rt.cmd_popup, card(), 6.0)
    tick()
    seen = []

    def read_eye():
        seen.append((ov["visible"], vr.overlay_by_key("connor.panel")["visible"]))
        return np.zeros((10, 10, 4), np.uint8)
    rt._read_eye = read_eye
    fut = rt.call(rt.cmd_capture_full)                        # the panel is hidden for the shot, then restored
    tick(3)
    fut.result(timeout=1)
    assert seen == [(False, False)]
    assert not ov["visible"] and ov["uploads"] == 0 and rt._held_card is not None


def test_a_photo_as_they_look_away_is_taken_before_it_floats_and_hides_it_after(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    ov = vr.overlay_by_key("connor.popup")
    rt.post(rt.cmd_popup, card(), 6.0)
    tick()
    seen = []

    def read_eye():
        seen.append(ov["visible"])
        return np.zeros((10, 10, 4), np.uint8)
    rt._read_eye = read_eye
    vr.poses[0] = head()
    fut = rt.call(rt.cmd_capture_full)
    tick()
    fut.result(timeout=1)
    assert seen == [False]
    tick(30)
    assert ov["visible"]                                      # it has floated now
    fut = rt.call(rt.cmd_capture_full)
    tick()
    fut.result(timeout=1)
    assert seen == [False, False] and ov["visible"]           # hidden for the shot, like every overlay


def test_nothing_held_adds_nothing_to_a_frame(tmp_path):
    """The same frames with and without the check make the same OpenVR calls, in the same order."""
    def frames(sub, check):
        sub.mkdir()
        vr, svc, rt, tick = at_the_wrist(sub)
        if not check:
            rt._float_held = lambda: None
        calls = record_openvr(rt)
        tick(120)
        return calls
    with_check, without = frames(tmp_path / "a", True), frames(tmp_path / "b", False)
    assert with_check and with_check == without


def test_the_check_is_only_two_comparisons_when_nothing_is_held(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    calls = record_openvr(rt)
    reads = []
    real = svc.vr_settings
    svc.vr_settings = lambda: (reads.append(1), real())[1]
    for _ in range(1000):
        rt._float_held()
    assert calls == [] and reads == []


def test_holding_makes_no_openvr_call_and_the_image_goes_up_once_as_it_came(tmp_path):
    vr, svc, rt, tick = at_the_wrist(tmp_path)
    img = card()
    rt.cmd_popup(img, 6.0)
    calls = record_openvr(rt)
    for _ in range(300):
        rt._float_held()
    assert calls == [] and rt._held_card[0] is img            # kept, not copied or drawn again
    sent = []
    ov = rt.overlays["connor.popup"]
    real = ov.set_image
    ov.set_image = lambda i: (sent.append(i), real(i))[1]
    rt._wrist_gaze = 0.1
    rt._float_held()
    assert len(sent) == 1 and sent[0] is img and vr.overlay_by_key("connor.popup")["uploads"] == 1


# --------------------------------------------------------------------------- frame aspect / mirror diagnostics
def test_square_frame_mode(tmp_path, monkeypatch):
    """The photo is the rectangle the hands span (runtime.FRAME_ASPECT): the square mode stays in the code, for a later
    choice, and isn't a setting. Switched on here to keep it working."""
    from connor.vr import runtime as rtmod
    assert rtmod.FRAME_ASPECT == "hands"
    monkeypatch.setattr(rtmod, "FRAME_ASPECT", "square")
    vr, svc, rt = make(tmp_path, mirror_img=np.zeros((1000, 1000, 4), np.uint8), gesture_hold_ms=200)
    tick = Ticker(rt)
    _frame_scene(vr)
    tick(40)
    meta = svc.captures[0][2]
    crop = svc.captures[0][0]
    assert abs(meta["aspect"] - 1.0) < 1e-6 and abs(crop.shape[1] - crop.shape[0]) <= 2


def test_mirror_probe_reports_status(tmp_path):
    vr, svc, rt = make(tmp_path)
    tick = Ticker(rt)
    tick(1)
    assert rt.mirror_status == "not probed"
    tick(200)                                                 # > 3 s
    st = rt.build_status()
    assert st["mirror"].startswith("ok") and "capture_via" in st


def test_capture_fails_cleanly_without_any_eye_source(tmp_path):
    vr = FakeOpenVR()
    vr.poses[0] = head()
    svc = FakeSvc(tmp_path, gesture_hold_ms=0)
    rt = VRRuntime(svc, vr, mirror_factory=None, fallback_grab=lambda eye: None)
    rt.system = vr.init(vr.VRApplication_Overlay)
    rt.setup()
    fut = rt.call(rt.cmd_capture_full)
    Ticker(rt)()
    with pytest.raises(RuntimeError, match="couldn't read the headset view"):
        fut.result(timeout=1)
    assert rt.capture_via == "failed"


# --------------------------------------------------------------------------- live subtitles
def test_subtitle_bar_shows_follows_fades_and_stops(tmp_path):
    from PIL import Image
    from connor.vr.runtime import RAW_UPLOAD_KEYS, SUB_IDLE_S
    vr, svc, rt = make(tmp_path)
    tick = Ticker(rt)
    tick()
    assert "connor.subtitles" not in RAW_UPLOAD_KEYS          # frequent updates -> texture path
    rt.post(rt.cmd_subtitle, Image.new("RGBA", (1000, 160), "black"), 0.7, 0.9)
    tick()
    ov = vr.overlay_by_key("connor.subtitles")
    assert ov["visible"] and ov["width"] == 0.7 and ov["alpha"] < 0.5
    assert ov["abs"] is not None and ov["abs"][1, 3] < 1.6 and ov["abs"][2, 3] < -0.6   # ahead, below eyes
    tick(30)
    assert ov["alpha"] > 0.99
    rt.post(rt.cmd_subtitle, Image.new("RGBA", (1000, 160), "gray"), 0.7, 0.9)
    tick()
    assert ov["uploads"] == 2
    tick(int(SUB_IDLE_S * 60) - 10)                           # still within the idle window
    assert ov["visible"] and ov["alpha"] > 0.99
    tick(60)                                                  # silence -> faded away
    assert not ov["visible"]
    rt.post(rt.cmd_subtitle, Image.new("RGBA", (1000, 160), "white"), 0.7, 0.9)
    tick()
    assert ov["visible"]
    rt.post(rt.cmd_subtitle_stop)                             # interpreter stopped -> immediately
    tick()
    assert not ov["visible"]
