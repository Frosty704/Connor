"""Voice values that were settings and are fixed now. Nobody changed them, each is either a measured
optimum or a safety stop, and a wrong value only made speech worse. A saved value is dropped by the
settings migration (connor/modules/migrate.py, step ux3c_speech). Change one here, not in a file.

MIN_SPEECH_MS         sounds shorter than this (coughs, clicks) are dropped, in continuous and voice-activated
                      modes and the VRChat chatbox
MAX_UTTERANCE_S       one request is cut off here in every talk mode, so a stuck key can't record forever
IDLE_OFF_S            a continuous session closes after this long without speech
WAKE_FOLLOW_S         wait this long for the request after a wake word said on its own (the chatbox's too)
PARAKEET_THREADS      CPU threads for Parakeet; measured: more gains nothing, 2 is 30 % slower
PREVIEW_INTERVAL_MS   milliseconds between updates of the Parakeet GPU live text; what a shorter one costs
                      next to VR isn't measured
"""
from __future__ import annotations

MIN_SPEECH_MS = 250.0
MAX_UTTERANCE_S = 60.0
IDLE_OFF_S = 8.0
WAKE_FOLLOW_S = 6.0
PARAKEET_THREADS = 4
PREVIEW_INTERVAL_MS = 1000.0

WHISPER_COMPUTE_GPU = "int8_float16"     # half the GPU memory of float16 at the same speed
WHISPER_COMPUTE_CPU = "int8"             # CTranslate2 refuses int8_float16 on a CPU (measured: ValueError)
GPU_ONLY_COMPUTE = ("float16", "bfloat16", "int8_float16", "int8_bfloat16")   # CTranslate2's CPU lacks these


def whisper_compute_type(device: str) -> str:
    """The compute type Whisper loads with on this device. The old setting defaulted to int8_float16 for
    both, which can't load on the CPU, so a CPU choice never worked without also changing it."""
    return WHISPER_COMPUTE_CPU if device == "cpu" else WHISPER_COMPUTE_GPU
