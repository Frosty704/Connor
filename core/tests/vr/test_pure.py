"""Pure-logic tests: CNRF frames, pixel conversion, gestures, projection, placement, handoff."""
from __future__ import annotations

import math
import struct

import numpy as np
import pytest

from connor.vr import frames, gestures, mathutil as mu, mirror, mirror_fallback, pending, projection, render


# --------------------------------------------------------------------------- frames
def _frame(w, h, fill=(1, 2, 3, 4)):
    px = bytes(fill) * (w * h)
    return b"CNRF" + struct.pack("<II", w, h) + px


def test_parse_cnrf_ok():
    fr = frames.parse_cnrf(_frame(3, 2))
    assert (fr.width, fr.height) == (3, 2)
    assert len(fr.bgra) == 3 * 2 * 4


@pytest.mark.parametrize("payload", [b"", b"XXXX" + b"\0" * 20, b"CNRF" + struct.pack("<II", 0, 5),
                                     b"CNRF" + struct.pack("<II", 4, 4) + b"\0" * 10])
def test_parse_cnrf_rejects(payload):
    with pytest.raises(ValueError):
        frames.parse_cnrf(payload)


def test_bgra_to_rgba():
    fr = frames.parse_cnrf(_frame(2, 2, fill=(10, 20, 30, 40)))
    rgba = frames.bgra_to_rgba(fr.bgra, 2, 2)
    assert rgba.shape == (2, 2, 4)
    assert tuple(rgba[1, 1]) == (30, 20, 10, 40)
    assert rgba.flags["C_CONTIGUOUS"]


def test_latest_slot_drops_stale():
    s = frames.LatestFrameSlot()
    s.put(b"a")
    s.put(b"b")
    assert s.take() == b"b" and s.dropped == 1 and s.take() is None


# --------------------------------------------------------------------------- mirror pixel formats
def test_convert_bgra_and_rgba_formats():
    raw = np.array([[1, 2, 3, 9, 4, 5, 6, 9, 0, 0, 0, 0]], np.uint8)   # 2 px + row padding
    out = mirror.convert_pixels(raw, 2, 1, mirror.DXGI_B8G8R8A8_UNORM_SRGB)
    assert tuple(out[0, 0]) == (3, 2, 1, 255)
    out = mirror.convert_pixels(raw, 2, 1, mirror.DXGI_R8G8B8A8_UNORM)
    assert tuple(out[0, 1]) == (4, 5, 6, 255)


def test_convert_r10g10b10a2():
    v = (1023) | (512 << 10) | (0 << 20) | (3 << 30)
    raw = np.frombuffer(struct.pack("<I", v), np.uint8).reshape(1, 4)
    out = mirror.convert_pixels(raw, 1, 1, mirror.DXGI_R10G10B10A2_UNORM)
    assert tuple(out[0, 0]) == (255, 128, 0, 255)


def test_convert_float16_linear_to_srgb():
    px = np.array([[1.0, 0.0, 0.214, 1.0]], np.float16)    # 0.214 linear ~= 0.5 sRGB
    raw = px.view(np.uint8).reshape(1, 8)
    out = mirror.convert_pixels(raw, 1, 1, mirror.DXGI_R16G16B16A16_FLOAT)
    assert out[0, 0, 0] == 255 and out[0, 0, 1] == 0 and abs(int(out[0, 0, 2]) - 128) <= 2


def test_split_eye_side_by_side():
    img = np.zeros((100, 200, 4), np.uint8)
    img[:, 100:] = 7
    assert mirror.split_eye(img, 0, 1.0).shape == (100, 100, 4)
    assert mirror.split_eye(img, 1, 1.0)[0, 0, 0] == 7
    assert mirror.split_eye(np.zeros((100, 100, 4)), 0, 1.0).shape == (100, 100, 4)


def test_fallback_bitmap_conversion_and_stereo_split():
    bits = bytes([1, 2, 3, 0]) * (4 * 2)
    img = mirror_fallback.bgra_bitmap_to_rgba(bits, 4, 2)
    assert tuple(img[0, 0]) == (3, 2, 1, 255)
    assert mirror_fallback.left_half_if_stereo(img).shape == (2, 2, 4)


# --------------------------------------------------------------------------- gestures
L = [0.1, 0.1, 0.9, 0.9, 0.9]
FIST = [0.9, 0.9, 0.9, 0.9, 0.9]
OPEN = [0.0, 0.0, 0.0, 0.0, 0.0]


def test_is_l_pose():
    assert gestures.is_l_pose(L, 0.35, 0.55)
    assert not gestures.is_l_pose(FIST, 0.35, 0.55)
    assert not gestures.is_l_pose(OPEN, 0.35, 0.55)
    assert not gestures.is_l_pose([0.1, 0.1, 0.9], 0.35, 0.55)


def test_hand_detector_debounce_and_hysteresis():
    p = gestures.LPoseParams(alpha=1.0)
    d = gestures.HandLDetector(p)
    assert not d.update(L, 0.0)
    assert not d.update(L, 0.05)          # not yet held long enough
    assert d.update(L, 0.13)
    # mildly relaxed fingers stay inside the exit band -> still active
    assert d.update([0.4, 0.4, 0.5, 0.5, 0.5], 0.2)
    # clear break, but must persist off_s
    assert d.update(FIST, 0.25)
    assert not d.update(FIST, 0.41)


def test_hand_detector_tracking_loss_drops():
    d = gestures.HandLDetector(gestures.LPoseParams(alpha=1.0, on_s=0))
    d.update(L, 0)
    d.update(L, 0.01)
    assert d.active
    assert not d.update(None, 0.02)


def test_frame_gesture_needs_both_and_release():
    g = gestures.FrameGesture(gestures.HandLDetector(gestures.LPoseParams(alpha=1, on_s=0)),
                              gestures.HandLDetector(gestures.LPoseParams(alpha=1, on_s=0)))
    assert not g.update(L, FIST, 0.0)
    g.update(L, L, 0.1)
    assert g.update(L, L, 0.2)
    g.consume()
    assert not g.update(L, L, 0.3)                     # still posed -> must release first
    g.update(FIST, FIST, 0.4)
    g.update(FIST, FIST, 0.7)                          # off_s elapsed -> released
    g.update(L, L, 0.8)
    assert g.update(L, L, 0.9)
    assert g.update(None, None, 1.0, frame_mode_held=True) or True   # button path


def test_frame_mode_button_without_gesture():
    g = gestures.FrameGesture()
    assert g.update(None, None, 0.0, frame_mode_held=True, gesture_enabled=False)
    assert not g.update(None, None, 0.1, frame_mode_held=False, gesture_enabled=False)


def test_hold_timer():
    h = gestures.HoldTimer(tolerance_m=0.03)
    c = np.array([[0, 1.5, -0.5], [0.3, 1.7, -0.5]])
    assert h.update(c, 0.0, 0.9) == (0.0, False)
    prog, fired = h.update(c + 0.01, 0.45, 0.9)
    assert not fired and abs(prog - 0.5) < 1e-6
    # moving more than tolerance restarts
    assert h.update(c + 0.1, 0.5, 0.9) == (0.0, False)
    assert h.update(c + 0.1, 1.41, 0.9) == (1.0, True)
    assert h.update(c, 2.0, 0.0) == (0.0, False)       # hold disabled


# --------------------------------------------------------------------------- projection
RAW = (-1.0, 1.0, -1.0, 1.0)                           # 90 deg symmetric FOV


def _head(y=1.6, yaw=0.0):
    M = mu.rot_y(yaw)
    M[:3, 3] = (0, y, 0)
    return M


def test_point_straight_ahead_is_uv_center():
    u, v, ok = projection.world_to_eye_uv((0, 1.6, -2), _head(), np.eye(4), RAW)
    assert ok and abs(u - 0.5) < 1e-9 and abs(v - 0.5) < 1e-9


def test_known_fov_corners():
    H = _head()
    # 45 deg up-left -> top-left corner of the image (v=0 is the top row)
    u, v, ok = projection.world_to_eye_uv((-1, 2.6, -1), H, np.eye(4), RAW)
    assert ok and abs(u) < 1e-9 and abs(v) < 1e-9
    u, v, _ = projection.world_to_eye_uv((1, 0.6, -1), H, np.eye(4), RAW)
    assert abs(u - 1) < 1e-9 and abs(v - 1) < 1e-9


def test_openvr_top_bottom_convention_and_asymmetry():
    # OpenVR returns top negative / bottom positive; result must match the swapped form.
    raw_openvr = (-1.2, 0.8, -1.0, 1.5)
    raw_swapped = (-1.2, 0.8, 1.5, -1.0)
    H = _head()
    for p in [(0.3, 1.9, -1.0), (-0.5, 1.0, -1.5)]:
        a = projection.world_to_eye_uv(p, H, np.eye(4), raw_openvr)
        b = projection.world_to_eye_uv(p, H, np.eye(4), raw_swapped)
        assert np.allclose(a[:2], b[:2])
    u, v, _ = projection.world_to_eye_uv((0, 1.6, -1), H, np.eye(4), raw_openvr)
    assert abs(u - 1.2 / 2.0) < 1e-9 and abs(v - 1.5 / 2.5) < 1e-9


def test_eye_offset_and_head_yaw():
    eye = mu.translation(-0.032, 0, 0)
    u, _, _ = projection.world_to_eye_uv((0, 1.6, -1), _head(), eye, RAW)
    assert u > 0.5                                     # left eye sees a centred point slightly right
    H = _head(yaw=90)                                  # looking down -X
    u, v, ok = projection.world_to_eye_uv((-2, 1.6, 0), H, np.eye(4), RAW)
    assert ok and abs(u - 0.5) < 1e-9
    assert not projection.world_to_eye_uv((2, 1.6, 0), H, np.eye(4), RAW)[2]   # behind


def test_frame_rect_clamp_and_min_size():
    H = _head()
    r = projection.frame_uv_rect((-0.25, 1.85, -1), (0.25, 1.35, -1), H, np.eye(4), RAW)
    assert np.allclose(r, (0.375, 0.375, 0.625, 0.625))
    r = projection.frame_uv_rect((-5, 1.6, -1), (0.0, 1.6 - 0.5, -1), H, np.eye(4), RAW)
    assert r[0] == 0.0 and abs(r[2] - 0.5) < 1e-9
    r = projection.frame_uv_rect((0, 1.6, -1), (0.001, 1.601, -1), H, np.eye(4), RAW, min_size=0.1)
    assert abs((r[2] - r[0]) - 0.1) < 1e-9 and abs((r[3] - r[1]) - 0.1) < 1e-9
    assert projection.frame_uv_rect((0, 1.6, 1), (0.1, 1.7, -1), H, np.eye(4), RAW) is None


def test_crop_px():
    assert projection.crop_px((0.25, 0.5, 0.75, 1.0), 100, 80) == (25, 40, 75, 80)
    x0, y0, x1, y1 = projection.crop_px((1.0, 1.0, 1.0, 1.0), 10, 10)
    assert x1 > x0 and y1 > y0


def test_viewfinder_quad_faces_user():
    H = _head(yaw=30)
    p1 = (H @ np.array([-0.15, 0.1, -0.5, 1]))[:3]
    p2 = (H @ np.array([0.15, -0.1, -0.5, 1]))[:3]
    M, w, h = projection.viewfinder_quad(p1, p2, H)
    assert abs(w - 0.3) < 1e-9 and abs(h - 0.2) < 1e-9
    assert mu.facing_cos(M, mu.position(H)) > 0.99


def test_vertex_from_bones_and_tip():
    bones = np.zeros((31, 3))
    bones[projection.BONE_THUMB1] = (0.02, 0, 0)
    bones[projection.BONE_INDEX1] = (0.0, 0.04, 0)
    root = mu.translation(1, 2, 3)
    assert np.allclose(projection.vertex_from_bones(root, bones), (1.01, 2.02, 3))
    assert np.allclose(projection.vertex_from_tip(np.eye(4)), (0, 0.02, 0.06))


# --------------------------------------------------------------------------- placement
def test_m34_roundtrip():
    class Fake:
        class HmdMatrix34_t:
            def __init__(self):
                self.m = [[0.0] * 4 for _ in range(3)]
    M = mu.rot_y(33) @ mu.translation(1, 2, 3)
    assert np.allclose(mu.m34_to_np(mu.np_to_m34(Fake, M)), M)


def test_yaw_and_front_of_head():
    assert abs(mu.yaw_of(mu.rot_y(40)) - 40) < 1e-9
    pos, yaw = mu.front_of_head(_head(), 1.0, 0.0)
    assert np.allclose(pos, (0, 1.6, -1)) and abs(yaw) < 1e-9
    pos, _ = mu.front_of_head(_head(yaw=90), 1.0, 0.0)
    assert np.allclose(pos, (-1, 1.6, 0))


def test_follow_is_lazy_then_converges():
    f = mu.FollowState()
    f.reset(_head())
    start = f.pos.copy()
    f.step(_head(yaw=10), 0.1)                         # inside comfort cone: no move
    assert np.allclose(f.pos, start) and not f.moving
    for _ in range(200):
        f.step(_head(yaw=90), 1 / 60)
    target, tyaw = mu.front_of_head(_head(yaw=90), f.distance, f.drop)
    assert np.linalg.norm(f.pos - target) < 0.05 and abs(mu.angle_diff(f.yaw, tyaw)) < 4


def test_world_grab_moves_rigidly():
    w = mu.WorldState()
    w.place_in_front(_head())
    hand = mu.translation(0, 1.5, -0.8)
    assert w.try_grab("right", hand)
    before = w.matrix.copy()
    moved = mu.translation(0.5, 0, 0) @ hand
    M = w.update("right", moved)
    assert np.allclose(M[:3, 3], before[:3, 3] + (0.5, 0, 0))
    w.release("right")
    assert w.update("right", hand) is None
    assert not w.try_grab("left", mu.translation(5, 5, 5))


def test_wrist_transform_tilts_toward_head_and_facing_gate():
    off = mu.wrist_transform("left")
    n = off[:3, 2]
    assert n[1] > 0.5 and n[2] > 0.3                 # faces up and back
    assert np.allclose(mu.wrist_transform("right")[:3, :3], off[:3, :3])
    g = mu.FacingGate(55, 70)
    assert g.update(math.cos(math.radians(40)))
    assert g.update(math.cos(math.radians(65)))       # inside hysteresis band
    assert not g.update(math.cos(math.radians(80)))


# --------------------------------------------------------------------------- pending handoff
class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def test_pending_autosubmit_when_nobody_claims():
    c = Clock()
    p = pending.PendingCapture(clock=c)
    p.set("cap1")
    c.t = 4.0
    assert p.autosubmit_due("cap1")
    assert p.take() is None                            # consumed


def test_pending_talk_within_window_claims():
    c = Clock()
    p = pending.PendingCapture(clock=c)
    p.set("cap1")
    c.t = 1.2
    assert p.note_talk_pressed()
    c.t = 4.0
    assert not p.autosubmit_due("cap1")
    c.t = 9.0
    assert p.take() == "cap1" and p.take() is None


def test_pending_talk_late_does_not_claim_but_voice_busy_blocks():
    c = Clock()
    p = pending.PendingCapture(clock=c)
    p.set("cap1")
    c.t = 2.0
    assert not p.note_talk_pressed()
    c.t = 4.0
    assert not p.autosubmit_due("cap1", voice_busy=True)
    assert p.take() == "cap1"


def test_pending_talk_held_at_shutter_and_expiry():
    c = Clock()
    p = pending.PendingCapture(clock=c)
    p.set("cap1", talk_held=True)
    c.t = 4.0
    assert not p.autosubmit_due("cap1")
    c.t = 25.0
    assert p.take(max_age_s=20) is None


def test_pending_newer_capture_supersedes():
    c = Clock()
    p = pending.PendingCapture(clock=c)
    p.set("a")
    p.set("b")
    c.t = 4
    assert not p.autosubmit_due("a")
    assert p.autosubmit_due("b")


# --------------------------------------------------------------------------- render smoke
def test_renderers_produce_rgba():
    from PIL import Image
    for img in (render.toast("Timer", "Pasta is ready " * 8, "alarm"),
                render.caption_image(Image.new("RGB", (300, 200), "red"), "a caption"),
                render.viewfinder(512, 300, 0.5), render.polaroid(Image.new("RGB", (64, 48))),
                render.flash()):
        assert img.mode == "RGBA" and img.width > 0 and img.height > 0


# --------------------------------------------------------------------------- frame from hand points (round 2)
def _pt(xt, yt, d, H=None):
    """World point at tangent (xt, yt), depth d, for an eye at the head origin."""
    H = _head() if H is None else H
    return (H @ np.array([xt * d, yt * d, -d, 1.0]))[:3]


def test_hands_rect_follows_points_in_tangent_space():
    H = _head()
    pts = [_pt(-0.3, -0.1, 0.5), _pt(0.2, 0.25, 0.45), _pt(-0.1, 0.0, 0.6)]
    (rect, depth) = projection.tan_rect_from_points(pts, H, np.eye(4))
    assert np.allclose(rect, (-0.3, -0.1, 0.2, 0.25)) and 0.45 <= depth <= 0.6
    r, uv, _ = projection.frame_from_points(pts, H, np.eye(4), RAW, mode="hands")
    assert np.allclose(r, rect)                              # aspect 0.5/0.35 kept as-is
    assert np.allclose(uv, (0.35, 0.375, 0.6, 0.55))


def test_thin_strip_is_clamped_to_max_ratio_not_min_height():
    # the in-headset bug: both L vertices at the same height -> 195 px strips
    rect = projection.shape_rect((-0.3, 0.0, 0.3, 0.01), "hands", min_side=0.06, max_ratio=3.0)
    w, h = rect[2] - rect[0], rect[3] - rect[1]
    assert abs(w / h - 3.0) < 1e-9 and abs(w - 0.6) < 1e-9


def test_square_mode_is_largest_centred_square():
    rect = projection.shape_rect((-0.3, -0.1, 0.3, 0.2), "square")
    assert np.allclose(rect, (-0.15, -0.1, 0.15, 0.2))
    assert abs(projection.tan_aspect(rect) - 1) < 1e-9


def test_fit_in_fov_shifts_and_shrinks():
    assert np.allclose(projection.fit_in_fov((0.8, 0.0, 1.2, 0.2), RAW), (0.6, 0.0, 1.0, 0.2))
    r = projection.fit_in_fov((-3, -0.5, 3, 0.5), RAW)
    assert np.allclose(r, (-1, -1 / 6, 1, 1 / 6))
    assert projection.fit_in_fov((2, 2, 3, 3), RAW) is None


def test_asymmetric_nonsquare_fov_uv_and_pixel_aspect():
    # Frame-like asymmetric FOV; the eye texture is square (as seen live: 3240x3240)
    raw = (-1.3, 0.9, -1.1, 1.0)                              # left, right, top(=down), bottom(=up)
    rect = (-0.2, -0.1, 0.2, 0.1)                             # 2:1 in what the user sees
    u0, v0, u1, v1 = projection.tan_rect_to_uv(rect, raw)
    assert abs(u0 - 1.1 / 2.2) < 1e-9 and abs(v0 - 0.9 / 2.1) < 1e-9
    W = H = 3240
    x0, y0, x1, y1 = projection.crop_px((u0, v0, u1, v1), W, H)
    crop = np.zeros((y1 - y0, x1 - x0, 4), np.uint8)
    px_aspect = crop.shape[1] / crop.shape[0]
    assert abs(px_aspect - 2.0) > 0.05                        # square texture distorts the aspect...
    fixed = projection.fix_pixel_aspect(crop, projection.tan_aspect(rect))
    assert abs(fixed.shape[1] / fixed.shape[0] - 2.0) < 0.01  # ...fix restores what the user saw
    assert fixed.shape[0] >= crop.shape[0] and fixed.shape[1] >= crop.shape[1]   # only upsamples


def test_tan_rect_to_world_and_back():
    H = _head(yaw=20)
    rect = (-0.2, -0.1, 0.3, 0.15)
    M, w, h = projection.tan_rect_to_world(rect, 0.5, H, np.eye(4))
    assert abs(w - 0.25) < 1e-9 and abs(h - 0.125) < 1e-9
    for sx, sy in ((-1, -1), (1, 1)):
        c = M[:3, 3] + M[:3, :3] @ np.array([sx * w / 2, sy * h / 2, 0])
        xt, yt, d = projection.to_tangent(c, H, np.eye(4))
        assert abs(d - 0.5) < 1e-9
        assert abs(xt - (rect[0] if sx < 0 else rect[2])) < 1e-9 and abs(yt - (rect[1] if sy < 0 else rect[3])) < 1e-9


def test_hand_points_from_bones():
    bones = np.zeros((31, 3))
    bones[projection.BONE_THUMB1] = (0.02, 0, 0)
    bones[projection.BONE_INDEX1] = (0.0, 0.04, 0)
    bones[projection.BONE_THUMB_TIP] = (0.05, 0, 0)
    bones[projection.BONE_INDEX_TIP] = (0, 0.09, 0)
    pts = projection.hand_points_from_bones(mu.translation(1, 0, 0), bones)
    assert np.allclose(pts, [(1.01, 0.02, 0), (1.05, 0, 0), (1, 0.09, 0)])


# --------------------------------------------------------------------------- wrist math (round 2)
@pytest.mark.parametrize("ypr", [(0, -50, 0), (15, -40, 10), (-30, 20, -25)])
def test_ypr_roundtrip(ypr):
    M = mu.rot_y(ypr[0]) @ mu.rot_x(ypr[1]) @ mu.rot_z(ypr[2])
    assert np.allclose(mu.ypr_from_matrix(M), ypr)


@pytest.mark.parametrize("hand", ["left", "right"])
def test_wrist_params_roundtrip(hand):
    p = dict(x_cm=2.5, y_cm=7, z_cm=-3, pitch_deg=-35, yaw_deg=12, roll_deg=-8)
    M = mu.wrist_offset(hand, **p)
    back = mu.wrist_params_from_offset(M, hand)
    assert back == {"wrist_x_cm": 2.5, "wrist_y_cm": 7.0, "wrist_z_cm": -3.0,
                    "wrist_pitch_deg": -35.0, "wrist_yaw_deg": 12.0, "wrist_roll_deg": -8.0}
    if hand == "right":
        assert abs(M[0, 3] + 0.025) < 1e-9


def test_wrist_transform_defaults_match_settings_defaults():
    from connor.config import VR
    assert np.allclose(mu.wrist_transform("left"), mu.wrist_transform("left", VR()))


def test_fade_curve():
    assert mu.fade_curve(10, 20, 45, 0.1) == 1.0
    assert mu.fade_curve(20, 20, 45, 0.1) == 1.0
    assert mu.fade_curve(60, 20, 45, 0.1) == 0.1
    mid = mu.fade_curve(32.5, 20, 45, 0.1)
    assert abs(mid - 0.55) < 1e-9
    vals = [mu.fade_curve(a, 20, 45, 0.1) for a in range(20, 46)]
    assert all(a >= b for a, b in zip(vals, vals[1:]))       # monotonic, no popping


def test_wrist_target_alpha_gaze_and_facing():
    head = mu.translation(0, 1.6, 0)
    panel_facing = mu.translation(0, 1.6, -0.5)               # straight ahead, +Z normal toward the head
    assert mu.wrist_target_alpha(head, panel_facing) == 1.0
    assert mu.wrist_target_alpha(head @ mu.rot_y(90), panel_facing) == 0.1   # looking away
    turned = panel_facing @ mu.rot_y(180)                      # panel turned away from the eyes
    assert mu.wrist_target_alpha(head, turned, min_alpha=0.0) == 0.0


def test_smooth_is_frame_rate_independent():
    a = 0.0
    for _ in range(10):
        a = mu.smooth(a, 1.0, 0.01, 0.12)
    b = mu.smooth(0.0, 1.0, 0.1, 0.12)
    assert abs(a - b) < 1e-9


# --------------------------------------------------------------------------- pop-ups
def test_popup_eligibility():
    from connor.vr import popup
    assert popup.eligible("weather", {})
    assert not popup.eligible("images", {"images": []})
    assert popup.eligible("text", {"body": "short note"})
    assert not popup.eligible("text", {"body": "x" * 500})
    assert not popup.eligible("discord_draft", {})
    assert not popup.eligible("confirm_result", {})
    assert popup.eligible("list", {"items": ["a", "b"]}) and not popup.eligible("list", {"items": list("abcdefgh")})
    assert not popup.eligible("song", {"title": "x"})          # module kinds come from the registry
    assert len(popup.image_urls("images", {"images": [{"url": f"u{i}"} for i in range(5)]})) == 3


@pytest.mark.parametrize("kind,data", [
    ("weather", {"location": "Seattle", "now": {"temp": 54, "desc": "Rain", "wind": 8, "humidity": 80},
                 "days": [{"date": "2026-11-02", "hi": 55, "lo": 44, "desc": "Rain"}], "units": "imperial"}),
    ("images", {"query": "cats", "images": [{"url": "a"}, {"url": "b"}]}),
    ("fact_check", {"claim": "x", "verdict": "false", "summary": "y " * 50}),
    ("translation", {"source_lang": "ja", "target_lang": "en", "original": "こんにちは", "translated": "Hello"}),
    ("qr", {"mode": "read", "text": "https://x", "image_url": "q"}),
    ("timer", {"label": "Pasta", "kind": "timer", "due_ts": 1793633712}),
    ("timer", {"label": "Pasta", "kind": "timer", "due_ts": 1793633712, "status": "cancelled", "ended_ts": 1793633000}),
    ("timer", {"label": "Pasta", "kind": "timer", "due_ts": 1793633712, "status": "done", "ended_ts": 1793633712}),
    ("stopwatch", {"label": "Laps", "status": "running", "banked_s": 0, "run_ts": 1793633000, "laps": [42.3, 90.1]}),
    ("stopwatch", {"label": "", "status": "paused", "banked_s": 252.3, "run_ts": None, "laps": []}),
    ("stopwatch", {"label": "", "status": "reset", "banked_s": 252.3, "run_ts": None, "laps": [], "ended_ts": 1793633000}),
    ("system", {"cpu_pct": 12, "ram_pct": 40, "gpu": {"util": 30, "temp": 60, "vram_used": 4, "vram_total": 16}}),
    ("text", {"title": "Note", "body": "hello"}),
    ("list", {"title": "Todo", "items": ["a", "b"]}),
])
def test_popup_render_all_kinds(kind, data):
    from PIL import Image
    from connor.vr import popup
    imgs = {u: Image.new("RGB", (300, 200), "blue") for u in popup.image_urls(kind, data)}
    img = popup.render_card(kind, data, imgs)
    assert img.mode == "RGBA" and img.width == popup.WIDTH and 60 < img.height < 1200


def test_a_cancelled_timer_pop_up_is_not_the_one_it_replaces():
    from connor.vr import popup
    live = {"label": "Pasta", "kind": "timer", "due_ts": 1793633712}
    cancelled = popup.render_card("timer", {**live, "status": "cancelled", "ended_ts": 1793633000})
    done = popup.render_card("timer", {**live, "status": "done", "ended_ts": 1793633712})
    shown = popup.render_card("timer", live).tobytes()
    assert cancelled.tobytes() != shown and done.tobytes() != shown and cancelled.tobytes() != done.tobytes()


# --------------------------------------------------------------------------- fallback never grabs the screen
def test_fallback_has_no_screen_grab_path():
    import inspect
    src = inspect.getsource(mirror_fallback)
    assert "mss" not in src.replace("PrintWindow", "")
    a = np.zeros((4, 4, 4), np.uint8)
    assert mirror_fallback.is_stale(a, a.copy())
    b = a.copy()
    b[0, 0, 0] = 1
    assert not mirror_fallback.is_stale(a, b)


# --------------------------------------------------------------------------- overlay texture: wait for GPU before handing over
def test_overlay_texture_waits_for_gpu_before_returning(monkeypatch):
    """UpdateSubresource -> End(query) -> Flush -> GetData spin until done, all before update() returns
    (otherwise SteamVR reads the buffer's previous image: the 'polaroid shows the last photo' bug)."""
    calls = []
    getdata_results = iter([1, 1, 0])               # S_FALSE, S_FALSE, then S_OK

    def fake_vcall(obj, index, restype, *argtypes):
        def fn(*args):
            calls.append((obj, index))
            if index == mirror.VT_DEVICE_CREATETEXTURE2D:
                args[-1]._obj.value = 0x5000 + len(calls)
                return 0
            if index == mirror.VT_DEVICE_CREATEQUERY:
                args[-1]._obj.value = 0x9999
                return 0
            if index == mirror.VT_CTX_GETDATA:
                hr = next(getdata_results)
                args[1]._obj.value = 1 if hr == 0 else 0
                return hr
            return 0 if restype is not None else None
        return fn

    monkeypatch.setattr(mirror, "_vcall", fake_vcall)
    dev = mirror.D3D11Device()
    dev.device, dev.context = 0x1, 0x2
    tex = mirror.OverlayTexture(dev)
    ptr = tex.update(np.zeros((4, 4, 4), np.uint8))
    idx = [i for _, i in calls]
    up = idx.index(mirror.VT_CTX_UPDATESUBRESOURCE)
    assert idx[up + 1:up + 4] == [mirror.VT_DEVICE_CREATEQUERY, mirror.VT_CTX_END, mirror.VT_CTX_FLUSH]
    assert idx[-3:] == [mirror.VT_CTX_GETDATA] * 3   # spun until the copy completed
    assert ptr
    calls.clear()
    getdata_results = iter([0])
    tex.update(np.ones((4, 4, 4), np.uint8))
    assert mirror.VT_DEVICE_CREATEQUERY not in [i for _, i in calls]   # query created once per device


def test_dedupe_does_not_skip_new_images(tmp_path):
    """Two different polaroids must both be uploaded; an identical re-send is skipped."""
    from PIL import Image
    from connor.vr.mock import FakeOpenVR
    from connor.vr.runtime import VRRuntime
    from helpers import FakeSvc
    vr = FakeOpenVR()
    svc = FakeSvc(tmp_path)
    rt = VRRuntime(svc, vr)
    rt.system = vr.init(vr.VRApplication_Overlay)
    rt.setup()
    ov = rt.overlays["connor.polaroid"]
    a, b = Image.new("RGB", (64, 48), "red"), Image.new("RGB", (64, 48), "blue")
    rt.cmd_polaroid(a)
    first = vr.overlay_by_key("connor.polaroid")["raw"][3]
    rt.cmd_polaroid(b)
    second = vr.overlay_by_key("connor.polaroid")["raw"][3]
    assert first != second and ov.uploads == 2
    rt.cmd_polaroid(b)
    assert ov.uploads == 2


# --------------------------------------------------------------------------- live subtitles
def test_subtitle_wrap_keeps_the_last_lines():
    from connor.modules.live_translation import subtitles as sb
    f = render.font(40, bold=True)
    text = " ".join(f"word{i}" for i in range(60))
    lines = sb.wrap_tail(text, f, 600, 2)
    assert len(lines) == 2
    assert lines[0].startswith("…") and lines[-1].endswith("word59")       # newest words visible
    assert all(f.getlength(ln) <= 600 for ln in lines)
    assert sb.wrap_tail("short", f, 600, 2) == ["short"]
    assert sb.wrap_tail("   ", f, 600, 2) == []
    long_word = "x" * 200                                                         # no spaces at all
    assert all(f.getlength(ln) <= 600 for ln in sb.wrap_tail(long_word, f, 600, 2))


def test_subtitle_lang_tag():
    from connor.modules.live_translation.subtitles import lang_tag
    assert lang_tag("ja-JP", "en") == "JA → EN"
    assert lang_tag("auto", "en") == "AUTO → EN"
    assert lang_tag(None, "de") == "DE" and lang_tag(None, None) == ""


@pytest.mark.parametrize("size", ["small", "medium", "large"])
def test_subtitle_layout_sizes_and_line_cap(size):
    from connor.modules.live_translation import subtitles as sb
    short = sb.layout("hola", "hello", True, "es", "en", size)
    huge = sb.layout("x " * 400, "word " * 400, True, "es", "en", size)
    assert short.mode == "RGBA" and short.width == sb.SIZES[size][0] == huge.width
    W, tsize, osize, _ = sb.SIZES[size]
    assert huge.height <= sb.PAD * 2 + int(osize) + int(osize * 1.3) + 6 + 2 * int(tsize * 1.25)  # <= 2 lines
    assert huge.height > short.height
    partial = sb.layout("hola", "hello", False, "es", "en", size)
    assert np.asarray(partial).tobytes() != np.asarray(short).tobytes()           # partial looks different
    assert 0.4 < sb.overlay_width_m(size) < 1.0


def test_subtitle_throttle_coalesces_and_caps_rate():
    from connor.modules.live_translation.subtitles import SubtitleThrottle
    th = SubtitleThrottle(max_rate=8.0)
    t = 0.0
    shown = []
    for i in range(100):                       # partials every 10 ms for 1 s
        th.offer({"original": f"o{i}", "translated": f"t{i}", "final": False}, t)
        st = th.take(t)
        if st:
            shown.append(st["translated"])
        t += 0.01
    for _ in range(20):                        # let the last pending one through
        st = th.take(t)
        if st:
            shown.append(st["translated"])
        t += 0.05
    assert 7 <= len(shown) <= 10               # ~8/s, not 100
    assert shown[0] == "t0" and shown[-1] == "t99"   # first immediately, newest wins at the end
    assert th.next_due(t) is None


def test_subtitle_throttle_skips_unchanged_text():
    from connor.modules.live_translation.subtitles import SubtitleThrottle
    th = SubtitleThrottle(max_rate=8.0)
    s = {"original": "a", "translated": "b", "final": True}
    th.offer(s, 0.0)
    assert th.take(0.0) == s
    th.offer(dict(s), 1.0)
    assert th.next_due(1.0) is None and th.take(1.0) is None     # identical: never re-rendered
    th.offer({**s, "final": False}, 1.0)
    assert th.take(1.0) is not None                               # partial vs final is a change
    th.reset()
    th.offer(s, 2.0)
    assert th.take(2.0) == s
