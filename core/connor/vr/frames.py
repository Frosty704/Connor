"""VR panel frames from Electron (CNRF binary frames) and pixel conversion.

Frame layout (docs/protocol.md):
    bytes 0..3  b"CNRF"
    bytes 4..7  width  u32 LE
    bytes 8..11 height u32 LE
    bytes 12..  BGRA8 pixels, row-major, top-down
"""
from __future__ import annotations

import struct
import threading
from dataclasses import dataclass

import numpy as np

MAGIC = b"CNRF"
HEADER = 12
MAX_SIDE = 4096


@dataclass
class PanelFrame:
    width: int
    height: int
    bgra: bytes | bytearray | memoryview   # exactly width*height*4 bytes


def parse_cnrf(payload: bytes | bytearray | memoryview) -> PanelFrame:
    """Validate and split a CNRF frame. Raises ValueError on malformed input."""
    mv = memoryview(payload)
    if len(mv) < HEADER:
        raise ValueError("frame too short")
    if bytes(mv[:4]) != MAGIC:
        raise ValueError("bad magic")
    w, h = struct.unpack_from("<II", mv, 4)
    if w <= 0 or h <= 0 or w > MAX_SIDE or h > MAX_SIDE:
        raise ValueError(f"bad frame size {w}x{h}")
    need = w * h * 4
    if len(mv) - HEADER < need:
        raise ValueError(f"truncated frame: have {len(mv) - HEADER} need {need}")
    return PanelFrame(w, h, mv[HEADER:HEADER + need])


def bgra_to_rgba(bgra, width: int, height: int) -> np.ndarray:
    """BGRA8 bytes -> contiguous RGBA8 array (H, W, 4). Swaps the B and R channels."""
    src = np.frombuffer(bgra, dtype=np.uint8, count=width * height * 4).reshape(height, width, 4)
    out = np.empty_like(src)
    out[..., 0] = src[..., 2]
    out[..., 1] = src[..., 1]
    out[..., 2] = src[..., 0]
    out[..., 3] = src[..., 3]
    return out


class LatestFrameSlot:
    """Single-slot mailbox: producers overwrite, the consumer takes the newest.

    Stale frames are dropped without being converted. Thread-safe.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._payload: bytes | None = None
        self.dropped = 0
        self.received = 0

    def put(self, payload: bytes) -> None:
        with self._lock:
            if self._payload is not None:
                self.dropped += 1
            self._payload = payload
            self.received += 1

    def take(self) -> bytes | None:
        with self._lock:
            p, self._payload = self._payload, None
            return p

    @property
    def pending(self) -> bool:
        return self._payload is not None
