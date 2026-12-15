"""Hand-frame -> eye-image projection math (pure numpy, unit-tested).

Eye space (OpenVR): -Z forward, +Y up, +X right. GetProjectionRaw returns the
tangents of the half-angles (left, right, top, bottom). NOTE the OpenVR quirk:
`top` is the *negative* (downward) tangent and `bottom` the positive (upward) one
- ComposeProjection maps y_tan == bottom to NDC +1 (image top). To be robust to
either convention we use the larger value as the up-extent.

Image UVs: u 0..1 left->right, v 0..1 top->bottom (texture row order).
"""
from __future__ import annotations

from typing import Sequence

import numpy as np

from .mathutil import inv, translation

# OpenVR hand skeleton bone indices (openvr wiki "Hand Skeleton").
BONE_ROOT, BONE_WRIST = 0, 1
BONE_THUMB1 = 3          # thumb proximal (base joint of the "L")
BONE_THUMB_TIP = 5
BONE_INDEX1 = 7          # index proximal (knuckle)
BONE_INDEX_TIP = 10

# Fallback when no skeleton: offset from the controller *tip* pose to the
# thumb/index vertex (≈ 6 cm back and 2 cm up). Needs in-headset tuning.
TIP_TO_VERTEX = translation(0.0, 0.02, 0.06)


def world_to_eye_uv(p_world: Sequence[float], hmd: np.ndarray, eye_to_head: np.ndarray,
                    raw: Sequence[float]) -> tuple[float, float, bool]:
    """Project a world point to (u, v, in_front) for one eye's undistorted image."""
    left, right, top, bottom = (float(x) for x in raw)
    up, down = max(top, bottom), min(top, bottom)
    world_to_eye = inv(hmd @ eye_to_head)
    p = world_to_eye @ np.array([p_world[0], p_world[1], p_world[2], 1.0])
    depth = -p[2]
    if depth <= 1e-4:
        return 0.0, 0.0, False
    xt, yt = p[0] / depth, p[1] / depth
    u = (xt - left) / (right - left)
    v = (up - yt) / (up - down)
    return float(u), float(v), True


def frame_uv_rect(p1, p2, hmd: np.ndarray, eye_to_head: np.ndarray, raw: Sequence[float],
                  min_size: float = 0.06, margin: float = 0.0) -> tuple[float, float, float, float] | None:
    """Axis-aligned UV rectangle spanned by two diagonal frame corners.

    Returns (u0, v0, u1, v1) clamped to [0,1] and at least `min_size` wide/high,
    or None if a corner is behind the eye or the rectangle is entirely off-image."""
    u1_, v1_, ok1 = world_to_eye_uv(p1, hmd, eye_to_head, raw)
    u2_, v2_, ok2 = world_to_eye_uv(p2, hmd, eye_to_head, raw)
    if not (ok1 and ok2):
        return None
    u0, u1 = sorted((u1_, u2_))
    v0, v1 = sorted((v1_, v2_))
    u0, v0, u1, v1 = u0 - margin, v0 - margin, u1 + margin, v1 + margin
    if u1 <= 0 or v1 <= 0 or u0 >= 1 or v0 >= 1:
        return None
    u0, v0, u1, v1 = max(0.0, u0), max(0.0, v0), min(1.0, u1), min(1.0, v1)
    u0, u1 = _enforce_min(u0, u1, min_size)
    v0, v1 = _enforce_min(v0, v1, min_size)
    return u0, v0, u1, v1


def _enforce_min(a: float, b: float, size: float) -> tuple[float, float]:
    size = min(size, 1.0)
    if b - a >= size:
        return a, b
    c = (a + b) / 2
    a, b = c - size / 2, c + size / 2
    if a < 0:
        a, b = 0.0, size
    if b > 1:
        a, b = 1.0 - size, 1.0
    return a, b


def crop_px(rect: tuple[float, float, float, float], width: int, height: int) -> tuple[int, int, int, int]:
    """UV rect -> integer pixel box (x0, y0, x1, y1), x1/y1 exclusive, non-empty."""
    u0, v0, u1, v1 = rect
    x0 = int(np.floor(u0 * width))
    y0 = int(np.floor(v0 * height))
    x1 = int(np.ceil(u1 * width))
    y1 = int(np.ceil(v1 * height))
    x0, y0 = min(max(x0, 0), width - 1), min(max(y0, 0), height - 1)
    x1, y1 = min(max(x1, x0 + 1), width), min(max(y1, y0 + 1), height)
    return x0, y0, x1, y1


def corners_in_view(p1, p2, hmd, eye_to_head, raw, slack: float = 0.15) -> bool:
    """Both corners project inside the (slightly enlarged) eye image."""
    for p in (p1, p2):
        u, v, ok = world_to_eye_uv(p, hmd, eye_to_head, raw)
        if not ok or not (-slack <= u <= 1 + slack and -slack <= v <= 1 + slack):
            return False
    return True


def viewfinder_quad(p1, p2, hmd: np.ndarray) -> tuple[np.ndarray, float, float]:
    """World-space quad for the viewfinder overlay: centred between the corners,
    oriented like the head (so it faces the user), sized to the corners' extent
    in the head's X/Y plane. Returns (4x4 transform, width_m, height_m)."""
    p1 = np.asarray(p1, float)
    p2 = np.asarray(p2, float)
    R = hmd[:3, :3]
    d = R.T @ (p2 - p1)
    M = np.eye(4)
    M[:3, :3] = R
    M[:3, 3] = (p1 + p2) / 2
    return M, float(abs(d[0])), float(abs(d[1]))


# --------------------------------------------------------------------------- frame from hand points
# Everything below works in *tangent space* of the eye: x_t = x/-z, y_t = y/-z with
# +y up. That is exactly the space the user perceives (and the space the eye
# texture is a linear map of), so rectangles/aspects measured here match what the
# user sees regardless of the texture's pixel size.

def to_tangent(p_world, hmd: np.ndarray, eye_to_head: np.ndarray) -> tuple[float, float, float] | None:
    """World point -> (x_t, y_t, depth) in the eye's tangent space, None if behind the eye."""
    p = inv(hmd @ eye_to_head) @ np.array([p_world[0], p_world[1], p_world[2], 1.0])
    depth = -p[2]
    if depth <= 1e-4:
        return None
    return float(p[0] / depth), float(p[1] / depth), float(depth)


def tan_rect_from_points(points, hmd: np.ndarray, eye_to_head: np.ndarray):
    """Bounding box (x0, y0, x1, y1) in tangent space of the points as seen from the
    eye, plus their mean depth. None if any point is behind the eye."""
    ts = [to_tangent(p, hmd, eye_to_head) for p in points]
    if not ts or any(t is None for t in ts):
        return None
    xs, ys, ds = zip(*ts)
    return (min(xs), min(ys), max(xs), max(ys)), float(np.mean(ds))


def fov_bounds(raw: Sequence[float]) -> tuple[float, float, float, float]:
    """(left, down, right, up) tangent extents of the eye image (see module doc for top/bottom)."""
    left, right, top, bottom = (float(x) for x in raw)
    return left, min(top, bottom), right, max(top, bottom)


def shape_rect(rect, mode: str = "hands", min_side: float = 0.06, max_ratio: float = 3.0):
    """Apply the frame-aspect mode in tangent space.
    hands  -> the hands' rectangle, aspect clamped to [1/max_ratio, max_ratio]
    square -> the largest square centred inside the hands' rectangle
    Both enforce a minimum side (tangent units, 0.06 ~ 3.4 deg)."""
    x0, y0, x1, y1 = rect
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    w, h = max(x1 - x0, 1e-9), max(y1 - y0, 1e-9)
    if mode == "square":
        w = h = max(min(w, h), min_side)
    else:
        w, h = max(w, min_side), max(h, min_side)
        if w / h > max_ratio:
            h = w / max_ratio
        elif h / w > max_ratio:
            w = h / max_ratio
    return cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2


def fit_in_fov(rect, raw: Sequence[float]):
    """Shift (then, if still too big, shrink) the rect so it lies inside the eye's FOV
    without changing its aspect more than necessary. None if it doesn't overlap at all."""
    L, D, R, U = fov_bounds(raw)
    x0, y0, x1, y1 = rect
    if x1 <= L or x0 >= R or y1 <= D or y0 >= U:
        return None
    w, h = x1 - x0, y1 - y0
    if w > R - L or h > U - D:                       # bigger than the view: scale down around centre
        k = min((R - L) / w, (U - D) / h)
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        w, h = w * k, h * k
        x0, x1, y0, y1 = cx - w / 2, cx + w / 2, cy - h / 2, cy + h / 2
    dx = (L - x0) if x0 < L else (R - x1) if x1 > R else 0.0
    dy = (D - y0) if y0 < D else (U - y1) if y1 > U else 0.0
    return x0 + dx, y0 + dy, x1 + dx, y1 + dy


def tan_rect_to_uv(rect, raw: Sequence[float]) -> tuple[float, float, float, float]:
    """Tangent rect -> UV rect (u right, v down) of the eye image, clamped to [0,1]."""
    L, D, R, U = fov_bounds(raw)
    x0, y0, x1, y1 = rect
    u0, u1 = (x0 - L) / (R - L), (x1 - L) / (R - L)
    v0, v1 = (U - y1) / (U - D), (U - y0) / (U - D)
    c = lambda v: min(1.0, max(0.0, v))  # noqa: E731
    return c(u0), c(v0), c(u1), c(v1)


def inset_rect(rect, frac: float):
    """Shrink a rect inward by `frac` of its width/height on every side - a deadzone so
    the user's own (virtual) hands at the corners aren't in the photo."""
    frac = max(0.0, min(0.4, float(frac or 0.0)))
    if frac <= 0:
        return rect
    x0, y0, x1, y1 = rect
    dx, dy = (x1 - x0) * frac, (y1 - y0) * frac
    return x0 + dx, y0 + dy, x1 - dx, y1 - dy


def frame_from_points(points, hmd: np.ndarray, eye_to_head: np.ndarray, raw: Sequence[float],
                      mode: str = "hands", min_side: float = 0.06, inset: float = 0.0):
    """Hand points -> (tan_rect, uv_rect, depth) of the photo, or None. `inset` shrinks
    the hands' rectangle inward (fraction per side) before shaping."""
    r = tan_rect_from_points(points, hmd, eye_to_head)
    if r is None:
        return None
    rect, depth = r
    rect = fit_in_fov(shape_rect(inset_rect(rect, inset), mode, min_side), raw)
    if rect is None:
        return None
    return rect, tan_rect_to_uv(rect, raw), depth


def tan_rect_to_world(rect, depth: float, hmd: np.ndarray, eye_to_head: np.ndarray):
    """Place a tangent-space rect as a world quad at `depth` in front of the eye:
    (4x4 centre transform facing the eye, width_m, height_m)."""
    x0, y0, x1, y1 = rect
    eye = hmd @ eye_to_head
    c = eye @ np.array([(x0 + x1) / 2 * depth, (y0 + y1) / 2 * depth, -depth, 1.0])
    M = np.eye(4)
    M[:3, :3] = eye[:3, :3]
    M[:3, 3] = c[:3]
    return M, (x1 - x0) * depth, (y1 - y0) * depth


def corner_transforms(center: np.ndarray, width: float, height: float) -> list[np.ndarray]:
    """World transforms for the 4 viewfinder brackets: TL, TR, BL, BR (same rotation as centre)."""
    out = []
    for sx, sy in ((-1, 1), (1, 1), (-1, -1), (1, -1)):
        M = center.copy()
        M[:3, 3] = center[:3, 3] + center[:3, :3] @ np.array([sx * width / 2, sy * height / 2, 0.0])
        out.append(M)
    return out


def tan_aspect(rect) -> float:
    x0, y0, x1, y1 = rect
    return (x1 - x0) / max(y1 - y0, 1e-9)


def fix_pixel_aspect(img: np.ndarray, target_aspect: float, tol: float = 0.02) -> np.ndarray:
    """Resample a crop so its pixel aspect equals the tangent-space aspect the user saw.
    Needed when the eye texture's pixels are not square in tangent space (e.g. a
    square texture for an asymmetric/non-square FOV). Only ever upsamples."""
    h, w = img.shape[:2]
    if h == 0 or w == 0 or target_aspect <= 0:
        return img
    if abs(np.log((w / h) / target_aspect)) <= tol:
        return img
    from PIL import Image
    if w / h < target_aspect:
        size = (int(round(h * target_aspect)), h)
    else:
        size = (w, int(round(w / target_aspect)))
    return np.asarray(Image.fromarray(img).resize(size, Image.LANCZOS))


def hand_points_from_bones(root: np.ndarray, bone_positions: np.ndarray) -> list[np.ndarray]:
    """World positions of the L vertex, thumb tip and index tip of one hand."""
    pts = [bone_positions[BONE_THUMB1] * 0.5 + bone_positions[BONE_INDEX1] * 0.5,
           bone_positions[BONE_THUMB_TIP], bone_positions[BONE_INDEX_TIP]]
    return [(root @ np.array([p[0], p[1], p[2], 1.0]))[:3] for p in pts]


def vertex_from_bones(root: np.ndarray, bone_positions: np.ndarray) -> np.ndarray:
    """World position of the thumb/index 'L' vertex from model-space bone positions
    (array (N,3) in the skeleton root frame)."""
    local = (bone_positions[BONE_THUMB1] + bone_positions[BONE_INDEX1]) / 2
    return (root @ np.array([local[0], local[1], local[2], 1.0]))[:3]


def vertex_from_tip(tip_pose: np.ndarray) -> np.ndarray:
    return (tip_pose @ TIP_TO_VERTEX)[:3, 3].copy()
