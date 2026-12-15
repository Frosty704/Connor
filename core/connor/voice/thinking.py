"""Soft looping "processing" earcon after a voice utterance while Connor thinks.

Pure state machine driven by tick(now); the service polls it every ~50 ms."""
from __future__ import annotations

import time
from typing import Callable

PERIOD_S = 1.1          # one blip per period
MAX_S = 30.0            # give up after this long
NO_AGENT_GRACE_S = 3.0  # thinking never went true -> nobody is processing


class ThinkingSound:
    def __init__(self, play: Callable[[], None], silence: Callable[[], None],
                 speech_audio: Callable[[], bool], speech_pending: Callable[[], bool],
                 thinking: Callable[[], bool], clock: Callable[[], float] = time.monotonic):
        self._play = play                  # play one blip
        self._silence = silence            # cut any blip that is still sounding
        self._speech_audio = speech_audio  # reply audio is coming out of the speakers
        self._speech_pending = speech_pending  # reply sentences queued / synthesizing
        self._thinking = thinking          # hub state "thinking"
        self.clock = clock
        self.active = False
        self.reason = ""
        self.plays = 0
        self._t0 = 0.0
        self._next = 0.0
        self._seen_thinking = False

    def arm(self, delay_s: float) -> None:
        now = self.clock()
        self.active = True
        self.reason = ""
        self.plays = 0
        self._t0 = now
        self._next = now + max(0.0, delay_s)
        self._seen_thinking = bool(self._thinking())

    def cancel(self, reason: str = "cancelled") -> None:
        if self.active:
            self.active = False
            self.reason = reason
            if self.plays:
                self._silence()

    def tick(self, now: float | None = None) -> str | None:
        """Returns "play" when a blip was started, a stop reason when it stopped, else None."""
        if not self.active:
            return None
        now = self.clock() if now is None else now
        if self._speech_audio():
            self.cancel("speech")
            return "speech"
        th = bool(self._thinking())
        self._seen_thinking |= th
        if not th and not self._speech_pending():
            if self._seen_thinking:
                self.cancel("done")
                return "done"
            if now - self._t0 >= NO_AGENT_GRACE_S:
                self.cancel("no-agent")
                return "no-agent"
        if now - self._t0 >= MAX_S:
            self.cancel("timeout")
            return "timeout"
        if now >= self._next:
            self._next = now + PERIOD_S
            self.plays += 1
            self._play()
            return "play"
        return None
