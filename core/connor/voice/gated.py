"""Always-listening speech for a feature other than Connor, behind the wake gate.

A module must not read what an always-open mic hears, so this is the only way it gets text from one:

    gated = GatedSpeech("wake word", follow_s=6.0)
    inside = gated.segment_started()                                  # the VAD opened a segment
    out = gated.hear(stt, segment.audio, language="en", speech_s=1.2, inside=inside)
    # out is a GateOutput: kind "final" with the text after the wake word, kind "wake" for a bare
    # wake word (the next utterance counts), or None: nothing may be shown, not even that it happened.

The rules of voice/wake_gate.py apply: a local engine only, and no status, event or log line for
anything that didn't pass. The gate here is anchored: the words after a wake word go out in public,
so a sentence that merely mentions the word must not open it.
"""
from __future__ import annotations

import time
from typing import Callable

import numpy as np

from .local_stt import SpeechToText
from .wake_gate import GateOutput, WakeGate


class GatedSpeech:
    def __init__(self, wake_word: str, follow_s: float = 6.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.gate = WakeGate(wake_word, follow_s, clock, anchored=True)

    @property
    def armed(self) -> bool:
        return self.gate.armed

    @property
    def valid(self) -> bool:
        return self.gate.matcher.valid

    def arm(self) -> None:
        """Skip the wake word: the next utterance counts (a key or button was pressed)."""
        self.gate.arm()

    def expired(self) -> bool:
        return self.gate.expired()

    def segment_started(self) -> bool:
        """-> True when this segment began inside the follow-up window: all of it counts, and the
        window waits for its result. Call it for every segment."""
        return self.gate.hold()

    def segment_dropped(self) -> None:
        """A segment that began inside the window produced nothing: the window goes on."""
        if self.gate.armed:
            self.gate.feed("", final=True)

    def hear(self, stt: SpeechToText, audio: np.ndarray, *, language: str, speech_s: float | None,
             inside: bool) -> GateOutput | None:
        """Blocking. The transcript ends here: the caller sees only what passed."""
        text = stt.transcribe(audio, language=language, speech_s=speech_s).text
        if inside:
            if not text:
                self.segment_dropped()
                return None
            return self.gate.authorized(text)
        return self.gate.feed(text, final=True)
