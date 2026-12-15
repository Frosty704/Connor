"""Small rigid-transform helpers + panel placement math (pure numpy, unit-tested).

Conventions (OpenVR): right-handed, +Y up, +X right, -Z forward, metres.
Matrices are 4x4 numpy float64 "device/overlay -> world" transforms.
An overlay quad faces +Z (it is seen from the +Z side), so an overlay whose
rotation equals the head rotation faces the user.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np


# --------------------------------------------------------------------------- conversions
def m34_to_np(m) -> np.ndarray:
    """HmdMatrix34_t (anything indexable as m.m[r][c] or m[r][c]) -> 4x4."""
    src = getattr(m, "m", m)
    out = np.eye(4)
    for r in range(3):
        row = src[r]
        for c in range(4):
            out[r, c] = float(row[c])
    return out


def np_to_m34(ovr, M: np.ndarray):
    """4x4 -> ovr.HmdMatrix34_t."""
    out = ovr.HmdMatrix34_t()
    for r in range(3):
        for c in range(4):
            out.m[r][c] = float(M[r, c])
    return out


def inv(M: np.ndarray) -> np.ndarray:
    """Inverse of a rigid (rotation+translation) transform."""
    R = M[:3, :3]
    t = M[:3, 3]
    out = np.eye(4)
    out[:3, :3] = R.T
    out[:3, 3] = -R.T @ t
    return out


def translation(x: float, y: float, z: float) -> np.ndarray:
    M = np.eye(4)
    M[:3, 3] = (x, y, z)
    return M


def rot_x(deg: float) -> np.ndarray:
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    M = np.eye(4)
    M[1, 1], M[1, 2], M[2, 1], M[2, 2] = c, -s, s, c
    return M


def rot_y(deg: float) -> np.ndarray:
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    M = np.eye(4)
    M[0, 0], M[0, 2], M[2, 0], M[2, 2] = c, s, -s, c
    return M


def rot_z(deg: float) -> np.ndarray:
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    M = np.eye(4)
    M[0, 0], M[0, 1], M[1, 0], M[1, 1] = c, -s, s, c
    return M


def position(M: np.ndarray) -> np.ndarray:
    return M[:3, 3].copy()


def forward(M: np.ndarray) -> np.ndarray:
    """World-space forward (-Z) of a transform."""
    return -M[:3, 2]


def yaw_of(M: np.ndarray) -> float:
    """Heading (degrees) of a transform's forward vector projected on the floor.
    yaw 0 looks down -Z; positive yaw turns left (counter-clockwise from above)."""
    f = forward(M)
    return math.degrees(math.atan2(-f[0], -f[2]))


def pose_from_yaw(pos, yaw_deg: float, pitch_deg: float = 0.0) -> np.ndarray:
    M = rot_y(yaw_deg) @ rot_x(pitch_deg)
    M[:3, 3] = pos
    return M


def angle_diff(a: float, b: float) -> float:
    """Smallest signed difference a-b in degrees, in (-180, 180]."""
    d = (a - b + 180.0) % 360.0 - 180.0
    return 180.0 if d == -180.0 else d


# --------------------------------------------------------------------------- placement
def front_of_head(head: np.ndarray, distance: float = 0.9, drop: float = 0.12) -> tuple[np.ndarray, float]:
    """A point `distance` m in front of the head (floor-projected heading),
    `drop` m below eye height, plus the yaw facing back at the user."""
    yaw = yaw_of(head)
    fwd = rot_y(yaw)[:3, :3] @ np.array([0.0, 0.0, -1.0])
    pos = position(head) + fwd * distance + np.array([0.0, -drop, 0.0])
    return pos, yaw


def facing_cos(panel: np.ndarray, viewer_pos) -> float:
    """cos(angle) between the panel's front normal (+Z) and the direction to the viewer.
    1.0 = viewer straight in front of the panel, <0 = viewer behind it."""
    n = panel[:3, 2]
    d = np.asarray(viewer_pos, float) - panel[:3, 3]
    norm = np.linalg.norm(d)
    if norm < 1e-6:
        return 1.0
    return float(np.dot(n, d / norm))


class FacingGate:
    """Hysteresis on facing_cos so the wrist panel doesn't flicker."""

    def __init__(self, show_deg: float = 55.0, hide_deg: float = 70.0) -> None:
        self.show_cos = math.cos(math.radians(show_deg))
        self.hide_cos = math.cos(math.radians(hide_deg))
        self.visible = False

    def update(self, cos_angle: float) -> bool:
        if self.visible and cos_angle < self.hide_cos:
            self.visible = False
        elif not self.visible and cos_angle > self.show_cos:
            self.visible = True
        return self.visible


# Wrist placement relative to the controller's raw pose (defaults = config.VR):
# panel floats ~6 cm above and ~8 cm behind the controller origin, tilted 50 deg so
# its face points up/back toward the head when the hand is held in front of the
# chest. Values are expressed for the LEFT hand; the right hand is the mirror image
# (x, yaw and roll flip sign).
WRIST_DEFAULT = {"wrist_x_cm": 0.0, "wrist_y_cm": 6.0, "wrist_z_cm": 8.0,
                 "wrist_pitch_deg": -50.0, "wrist_yaw_deg": 0.0, "wrist_roll_deg": 0.0}
_MIRROR = np.diag([-1.0, 1.0, 1.0, 1.0])


def mirror_x(M: np.ndarray) -> np.ndarray:
    """Reflect a transform across the YZ plane (left-hand <-> right-hand placement)."""
    return _MIRROR @ M @ _MIRROR


def wrist_offset(hand: str, x_cm: float = 0.0, y_cm: float = 6.0, z_cm: float = 8.0,
                 pitch_deg: float = -50.0, yaw_deg: float = 0.0, roll_deg: float = 0.0) -> np.ndarray:
    """Controller -> panel transform. Rotation order: yaw (Y), then pitch (X), then roll (Z)."""
    M = translation(x_cm / 100.0, y_cm / 100.0, z_cm / 100.0) @ rot_y(yaw_deg) @ rot_x(pitch_deg) @ rot_z(roll_deg)
    return mirror_x(M) if hand == "right" else M


def wrist_transform(hand: str, s=None) -> np.ndarray:
    """Wrist offset from a settings object (config.VR) or the defaults."""
    g = (lambda k: float(getattr(s, k, WRIST_DEFAULT[k]))) if s is not None else WRIST_DEFAULT.__getitem__
    return wrist_offset(hand, g("wrist_x_cm"), g("wrist_y_cm"), g("wrist_z_cm"),
                        g("wrist_pitch_deg"), g("wrist_yaw_deg"), g("wrist_roll_deg"))


def ypr_from_matrix(M: np.ndarray) -> tuple[float, float, float]:
    """Inverse of rot_y(yaw) @ rot_x(pitch) @ rot_z(roll) -> (yaw, pitch, roll) degrees."""
    R = M[:3, :3]
    pitch = math.degrees(math.asin(max(-1.0, min(1.0, -R[1, 2]))))
    yaw = math.degrees(math.atan2(R[0, 2], R[2, 2]))
    roll = math.degrees(math.atan2(R[1, 0], R[1, 1]))
    return yaw, pitch, roll


def wrist_params_from_offset(M: np.ndarray, hand: str) -> dict:
    """Controller -> panel transform back to (left-hand) wrist settings."""
    L = mirror_x(M) if hand == "right" else M
    yaw, pitch, roll = ypr_from_matrix(L)
    x, y, z = (L[:3, 3] * 100.0).tolist()
    r = lambda v: round(float(v), 1)  # noqa: E731
    return {"wrist_x_cm": r(x), "wrist_y_cm": r(y), "wrist_z_cm": r(z),
            "wrist_pitch_deg": r(pitch), "wrist_yaw_deg": r(yaw), "wrist_roll_deg": r(roll)}


# --------------------------------------------------------------------------- wrist fade
def gaze_angle_deg(head: np.ndarray, point) -> float:
    """Angle between the head's forward vector and the direction to `point`."""
    d = np.asarray(point, float) - head[:3, 3]
    n = np.linalg.norm(d)
    if n < 1e-6:
        return 0.0
    c = float(np.dot(forward(head), d / n))
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def fade_curve(angle_deg: float, full_deg: float, zero_deg: float, min_alpha: float) -> float:
    """1 inside full_deg, min_alpha beyond zero_deg, smoothstep in between."""
    if angle_deg <= full_deg:
        return 1.0
    if angle_deg >= zero_deg:
        return min_alpha
    t = (angle_deg - full_deg) / (zero_deg - full_deg)
    s = t * t * (3 - 2 * t)
    return 1.0 + (min_alpha - 1.0) * s


def wrist_target_alpha(head: np.ndarray, panel: np.ndarray, min_alpha: float = 0.1,
                       gaze_full: float = 20.0, gaze_zero: float = 45.0,
                       face_full: float = 45.0, face_zero: float = 75.0) -> float:
    """How visible the wrist panel should be: looked at (gaze) AND turned toward the eyes."""
    gaze = fade_curve(gaze_angle_deg(head, panel[:3, 3]), gaze_full, gaze_zero, min_alpha)
    c = facing_cos(panel, head[:3, 3])
    face = fade_curve(math.degrees(math.acos(max(-1.0, min(1.0, c)))), face_full, face_zero, min_alpha)
    return min(gaze, face)


def smooth(current: float, target: float, dt: float, tau: float = 0.12) -> float:
    """Frame-rate independent exponential smoothing."""
    if tau <= 0:
        return target
    return current + (target - current) * (1.0 - math.exp(-max(dt, 0.0) / tau))


@dataclass
class FollowState:
    """Lazy-follow: the panel stays put until it drifts out of a comfort cone or
    distance band around the head's target spot, then glides back smoothly."""

    distance: float = 0.9
    drop: float = 0.12
    trigger_deg: float = 28.0
    trigger_dist: float = 0.35
    settle_deg: float = 3.0
    settle_dist: float = 0.03
    rate: float = 4.0                  # 1/s exponential approach
    pos: np.ndarray | None = None
    yaw: float = 0.0
    moving: bool = False
    _last: np.ndarray | None = field(default=None, repr=False)

    def reset(self, head: np.ndarray) -> np.ndarray:
        self.pos, self.yaw = front_of_head(head, self.distance, self.drop)
        self.moving = False
        return self.matrix()

    def matrix(self) -> np.ndarray:
        assert self.pos is not None
        return pose_from_yaw(self.pos, self.yaw)

    def step(self, head: np.ndarray, dt: float) -> np.ndarray:
        if self.pos is None:
            return self.reset(head)
        tpos, tyaw = front_of_head(head, self.distance, self.drop)
        dyaw = angle_diff(tyaw, self.yaw)
        dist = float(np.linalg.norm(tpos - self.pos))
        if not self.moving and (abs(dyaw) > self.trigger_deg or dist > self.trigger_dist):
            self.moving = True
        if self.moving:
            k = 1.0 - math.exp(-self.rate * max(dt, 0.0))
            self.pos = self.pos + (tpos - self.pos) * k
            self.yaw = self.yaw + dyaw * k
            if abs(angle_diff(tyaw, self.yaw)) < self.settle_deg and \
                    float(np.linalg.norm(tpos - self.pos)) < self.settle_dist:
                self.moving = False
        return self.matrix()


@dataclass
class WorldState:
    """Fixed world panel; grab-to-move keeps the hand->panel offset while held."""

    matrix: np.ndarray | None = None
    grab_hand: str | None = None
    _grab_offset: np.ndarray | None = None
    grab_radius: float = 0.30

    def place_in_front(self, head: np.ndarray, distance: float = 0.9) -> np.ndarray:
        pos, yaw = front_of_head(head, distance, 0.10)
        self.matrix = pose_from_yaw(pos, yaw)
        return self.matrix

    def try_grab(self, hand: str, hand_pose: np.ndarray) -> bool:
        if self.matrix is None or self.grab_hand is not None:
            return False
        if np.linalg.norm(position(hand_pose) - position(self.matrix)) > self.grab_radius:
            return False
        self.grab_hand = hand
        self._grab_offset = inv(hand_pose) @ self.matrix
        return True

    def update(self, hand: str, hand_pose: np.ndarray) -> np.ndarray | None:
        if self.grab_hand != hand or self._grab_offset is None:
            return None
        self.matrix = hand_pose @ self._grab_offset
        return self.matrix

    def release(self, hand: str | None = None) -> None:
        if hand is None or hand == self.grab_hand:
            self.grab_hand = None
            self._grab_offset = None
