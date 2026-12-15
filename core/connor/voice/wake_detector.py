"""microWakeWord: a small model that hears the wake word by itself, for `stt.wake_detector`.

    detector = WakeDetector(cutoff)              # needs pymicro_wakeword, in requirements.txt
    detector.feed(window) -> bool                # 16 kHz float32 mono, any length; True = it fired

It takes no transcription and keeps no audio beyond its own short feature state: nothing it hears
is logged, stored or passed on. There is no confirm step, so a false wake is a real wake.

The model is trained for one name, in `wakeword/`: 62 KB, covering both "Connor" and "Hey Connor". It
can't follow `stt.wake_word`, so anything `covers()` refuses stays on transcription. Retraining is
the only way to another name. How it was trained and measured: data/research/wakeword.md. Its
training negatives are CC-BY-NC-4.0, so treat the model as personal-use.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

from .. import names
from .wake_gate import WakeMatcher

MODEL_CONFIG = Path(__file__).with_name("wakeword") / "connor_snap1.json"
MODEL_WORD = "Connor"
MIN_CUTOFF, MAX_CUTOFF = 0.05, 0.99    # past these it fires on everything, or on nothing


def covers(wake_word: str) -> bool:
    """Is this the name the model was trained on, in either form, or a spelling of it?"""
    text = " ".join(names.norm(wake_word).split()).removeprefix("hey ")
    return WakeMatcher(MODEL_WORD).find(text) == (0, len(text))


class WakeDetector:
    def __init__(self, cutoff: float = 0.9):
        from pymicro_wakeword import MicroWakeWord, MicroWakeWordFeatures
        self._model = MicroWakeWord.from_config(MODEL_CONFIG)
        self._model.probability_cutoff = min(MAX_CUTOFF, max(MIN_CUTOFF, float(cutoff)))
        self._features = MicroWakeWordFeatures()

    def feed(self, window: np.ndarray) -> bool:
        """The model steps every 30 ms and the leftover is kept for the next call, so a 32 ms window
        gives zero or one step."""
        pcm = (np.clip(window, -1, 1) * 32767).astype(np.int16).tobytes()
        fired = False
        for features in self._features.process_streaming(pcm):
            fired = bool(self._model.process_streaming(features)) or fired
        return fired
