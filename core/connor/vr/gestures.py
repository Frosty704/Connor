"""Hand-frame ("L-shape") gesture detection from SteamVR skeletal summary data.

Input per hand: finger curls [thumb, index, middle, ring, pinky], 0 = straight,
1 = fully curled (VRSkeletalSummaryData_t.flFingerCurl). On the Steam Frame
controllers these come from capacitive sensing, so an "L" is: thumb lifted off
the face buttons, index lifted off the trigger, other three fingers gripping.

Pure logic; the clock is passed in (seconds) so everything is unit-testable.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

import numpy as np

THUMB, INDEX, MIDDLE, RING, PINKY = range(5)


@dataclass(frozen=True)
class LPoseParams:
    ext_enter: float = 0.35     # thumb & index must be straighter than this to enter
    ext_exit: float = 0.45      # ...and leave once they curl past this
    curl_enter: float = 0.55    # middle/ring/pinky must be curled more than this to enter
    curl_exit: float = 0.45     # ...and leave once they open past this
    alpha: float = 0.5          # EMA smoothing factor per update (1 = no smoothing)
    on_s: float = 0.12          # pose must hold this long before it counts
    off_s: float = 0.15         # pose must be lost this long before it drops


def is_l_pose(curls: Sequence[float], ext_max: float, curl_min: float) -> bool:
    """Static L-shape test for one hand."""
    if len(curls) < 5:
        return False
    return (curls[THUMB] < ext_max and curls[INDEX] < ext_max
            and curls[MIDDLE] > curl_min and curls[RING] > curl_min and curls[PINKY] > curl_min)


@dataclass
class HandLDetector:
    params: LPoseParams = field(default_factory=LPoseParams)
    smoothed: np.ndarray | None = None
    active: bool = False
    _raw_since: float | None = None   # time the raw (hysteresis) state last differed from `active`

    def reset(self) -> None:
        self.smoothed = None
        self.active = False
        self._raw_since = None

    def update(self, curls: Sequence[float] | None, t: float) -> bool:
        p = self.params
        if curls is None:              # tracking lost -> drop quickly
            self.reset()
            return False
        c = np.clip(np.asarray(curls[:5], dtype=float), 0.0, 1.0)
        self.smoothed = c if self.smoothed is None else self.smoothed + (c - self.smoothed) * p.alpha
        if self.active:
            raw = is_l_pose(self.smoothed, p.ext_exit, p.curl_exit)
        else:
            raw = is_l_pose(self.smoothed, p.ext_enter, p.curl_enter)
        if raw == self.active:
            self._raw_since = None
            return self.active
        if self._raw_since is None:
            self._raw_since = t
        hold = p.on_s if raw else p.off_s
        if t - self._raw_since >= hold:
            self.active = raw
            self._raw_since = None
        return self.active


@dataclass
class FrameGesture:
    """Both hands L-posed (or the frame_mode button held) -> the frame is up.

    After a shutter the gesture must be released (any hand leaves the L) before it
    can arm again, so one pose = one photo."""

    left: HandLDetector = field(default_factory=HandLDetector)
    right: HandLDetector = field(default_factory=HandLDetector)
    active: bool = False
    needs_release: bool = False

    def update(self, curls_left, curls_right, t: float, frame_mode_held: bool = False,
               gesture_enabled: bool = True) -> bool:
        if gesture_enabled:
            l_ok = self.left.update(curls_left, t)
            r_ok = self.right.update(curls_right, t)
            both = l_ok and r_ok
        else:
            both = False
        if self.needs_release:
            if not both and not frame_mode_held:
                self.needs_release = False
            self.active = False
            return False
        self.active = both or frame_mode_held
        return self.active

    def consume(self) -> None:
        """Call after a shutter fires."""
        self.needs_release = True
        self.active = False


@dataclass
class HoldTimer:
    """Fires once the two frame corners stay within `tolerance_m` of where they
    were when the hold started, for `hold_s` seconds. Progress is 0..1."""

    tolerance_m: float = 0.03
    anchor: np.ndarray | None = None
    start: float | None = None

    def reset(self) -> None:
        self.anchor = None
        self.start = None

    def update(self, corners: np.ndarray | None, t: float, hold_s: float) -> tuple[float, bool]:
        if corners is None or hold_s <= 0:
            self.reset()
            return 0.0, False
        corners = np.asarray(corners, float).reshape(2, 3)
        if self.anchor is None or np.max(np.linalg.norm(corners - self.anchor, axis=1)) > self.tolerance_m:
            self.anchor = corners.copy()
            self.start = t
            return 0.0, False
        assert self.start is not None
        progress = min(1.0, (t - self.start) / hold_s)
        if progress >= 1.0:
            self.reset()
            return 1.0, True
        return progress, False
