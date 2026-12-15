"""Hand-off of a fresh hand-frame capture to the assistant.

Timeline after the shutter (t=0):
  * the next voice utterance takes the capture: the agent picks it up with
    `vr.take_pending_capture()` when the utterance arrives. The VR service keeps it
    available for CAPTURE_PENDING_S (120 s, not a setting), passed as take()'s
    max_age_s. Nothing is submitted if nobody asks.
  * only with settings.vr.capture_auto_ask (default off): at AUTOSUBMIT_S the service
    submits it with the default prompt, unless something already took it, it is
    *claimed* (talk already held at t=0 or pressed within CLAIM_WINDOW_S), or Connor
    is listening (hub state) - that also counts as a claim.
  * MAX_AGE_S (20 s) is only take()'s default for callers that pass no age.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable

CLAIM_WINDOW_S = 1.5
AUTOSUBMIT_S = 4.0
CAPTURE_PENDING_S = 120.0     # a hand-frame photo waits this long for the next voice question
MAX_AGE_S = 20.0


@dataclass
class _Pending:
    capture_id: str
    ts: float
    claimed: bool = False
    taken: bool = False


class PendingCapture:
    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 claim_window_s: float = CLAIM_WINDOW_S) -> None:
        self.clock = clock
        self.claim_window_s = claim_window_s
        self._p: _Pending | None = None
        self._lock = threading.Lock()

    def set(self, capture_id: str, talk_held: bool = False) -> None:
        with self._lock:
            self._p = _Pending(capture_id, self.clock(), claimed=talk_held)

    def note_talk_pressed(self) -> bool:
        """Call on every PTT press. Returns True if it claimed the pending capture."""
        with self._lock:
            p = self._p
            if p and not p.taken and self.clock() - p.ts <= self.claim_window_s:
                p.claimed = True
                return True
            return False

    @property
    def capture_id(self) -> str | None:
        p = self._p
        return p.capture_id if p and not p.taken else None

    def is_claimed(self) -> bool:
        p = self._p
        return bool(p and p.claimed and not p.taken)

    def take(self, max_age_s: float = MAX_AGE_S) -> str | None:
        """Consume the pending capture if it is younger than max_age_s."""
        with self._lock:
            p = self._p
            if p is None or p.taken or self.clock() - p.ts > max_age_s:
                return None
            p.taken = True
            return p.capture_id

    def cancel(self, capture_ids=None) -> str | None:
        """Drop the capture that is waiting for a question (none listed = whichever it is). -> its id if one
        was waiting. Afterwards take() finds nothing and the 4 s auto-submit no longer fires."""
        with self._lock:
            p = self._p
            if p is None or p.taken or (capture_ids is not None and p.capture_id not in capture_ids):
                return None
            self._p = None
            return p.capture_id

    def autosubmit_due(self, capture_id: str, voice_busy: bool = False) -> bool:
        """Decide (at AUTOSUBMIT_S) whether to submit with the default prompt.
        Consumes the capture when returning True."""
        with self._lock:
            p = self._p
            if p is None or p.capture_id != capture_id or p.taken:
                return False
            if p.claimed or voice_busy:
                p.claimed = True
                return False
            p.taken = True
            return True
