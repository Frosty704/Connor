"""Short retro beeps, generated (no asset files)."""
from __future__ import annotations

from functools import lru_cache

import numpy as np

RATE = 24000
LEVEL = 0.18


def _tone(freq: float, ms: float, duty: float = 0.5, level: float = LEVEL) -> np.ndarray:
    n = int(RATE * ms / 1000)
    t = np.arange(n) / RATE
    phase = (t * freq) % 1.0
    sq = np.where(phase < duty, 1.0, -1.0)
    # soften the square wave a little (mix with sine) and apply a short attack/release
    wave = 0.55 * sq + 0.45 * np.sin(2 * np.pi * freq * t)
    env = np.ones(n)
    a = max(1, int(RATE * 0.004))
    r = max(1, int(RATE * 0.012))
    env[:a] = np.linspace(0, 1, a)
    env[-r:] = np.linspace(1, 0, r)
    return (wave * env * level).astype(np.float32)


def _gap(ms: float) -> np.ndarray:
    return np.zeros(int(RATE * ms / 1000), np.float32)


@lru_cache(maxsize=None)
def earcon(kind: str) -> np.ndarray:
    if kind == "listen_start":
        return np.concatenate([_tone(660, 45), _tone(990, 60)])
    if kind == "listen_stop":
        return np.concatenate([_tone(990, 45), _tone(660, 60)])
    if kind == "error":
        return np.concatenate([_tone(220, 90, 0.3), _gap(40), _tone(165, 140, 0.3)])
    if kind == "notification":
        return np.concatenate([_tone(784, 50), _tone(988, 50), _tone(1319, 90)])
    if kind == "alarm":
        one = np.concatenate([_tone(1047, 90), _gap(50), _tone(1047, 90), _gap(180)])
        return np.concatenate([one, one, one])
    if kind == "continuous_on":      # hands-free armed: rising three-note
        return np.concatenate([_tone(523, 50), _tone(784, 50), _tone(1047, 80)])
    if kind == "continuous_off":     # hands-free disarmed: falling three-note
        return np.concatenate([_tone(1047, 50), _tone(784, 50), _tone(523, 90)])
    if kind == "tick":               # very subtle "got it" at the end of an utterance
        return _tone(1760, 18, 0.5, level=0.05)
    if kind == "thinking":           # soft two-note blip, looped ~1/s while processing
        return np.concatenate([_soft(392, 70), _gap(30), _soft(523, 90)])
    # speech to the VRChat chatbox: thin pulses with a gap, so they can't pass for Connor's sounds
    if kind == "chatbox_start":
        return np.concatenate([_tone(1319, 28, 0.2), _gap(22), _tone(1760, 42, 0.2)])
    if kind == "chatbox_stop":
        return np.concatenate([_tone(1760, 28, 0.2), _gap(22), _tone(1319, 42, 0.2)])
    if kind == "chatbox_fail":
        return np.concatenate([_tone(330, 60, 0.2), _gap(30), _tone(330, 60, 0.2), _gap(30), _tone(247, 90, 0.2)])
    raise KeyError(kind)


def _soft(freq: float, ms: float, level: float = 0.16) -> np.ndarray:
    """Gentle sine blip with a slow attack/decay (no square-wave edge). A sine this low and short
    sounds far quieter than the other earcons at the same peak: 0.045 couldn't be heard over a game."""
    n = int(RATE * ms / 1000)
    t = np.arange(n) / RATE
    env = np.sin(np.pi * np.arange(n) / max(1, n - 1)) ** 2
    return (np.sin(2 * np.pi * freq * t) * env * level).astype(np.float32)


KINDS = ("listen_start", "listen_stop", "error", "notification", "alarm",
         "continuous_on", "continuous_off", "tick", "thinking",
         "chatbox_start", "chatbox_stop", "chatbox_fail")
