"""Shared fakes for VR tests (no SteamVR anywhere)."""
from __future__ import annotations

import struct
import types
from pathlib import Path

import numpy as np

from connor.config import SettingsStore
from connor.hub import Hub
from connor.vr.frames import LatestFrameSlot
from connor.vr.mathutil import rot_y, translation
from connor.vr.pending import PendingCapture

VR_DIR = Path(__file__).resolve().parents[3] / "vr"


def cnrf(w: int, h: int, bgra=(10, 20, 30, 255)) -> bytes:
    return b"CNRF" + struct.pack("<II", w, h) + bytes(bgra) * (w * h)


def head(y: float = 1.6, yaw: float = 0.0) -> np.ndarray:
    M = rot_y(yaw)
    M[:3, 3] = (0, y, 0)
    return M


class FakeSvc:
    """What VRRuntime needs from VRService, recorded for assertions."""

    def __init__(self, tmp_path: Path, **vr_settings) -> None:
        self.settings = SettingsStore(path=tmp_path / "settings.json")
        if vr_settings:
            self.settings.update({"vr": vr_settings})
        self.frame_slot = LatestFrameSlot()
        self.action_manifest_path = VR_DIR / "actions.json"
        self.app_manifest_path = VR_DIR / "connor.vrmanifest"
        self.generated_dir = tmp_path
        self.saved_settings: list[dict] = []
        self.emitted: list[tuple[str, dict]] = []
        self.statuses: list[dict] = []
        self.talk: list[bool] = []
        self.actions: list[tuple[str, bool]] = []
        self.voice: list[str] = []
        self.captures: list[tuple] = []
        self.connected_calls = 0
        self.finished_calls = 0

    def vr_settings(self):
        return self.settings.s.vr

    def emit(self, type, data):
        self.emitted.append((type, data))

    def publish_status(self, st):
        self.statuses.append(st)

    def on_talk(self, pressed):
        self.talk.append(pressed)

    def action_edge(self, name, pressed):
        self.actions.append((name, pressed))

    def voice_call(self, m):
        self.voice.append(m)

    def captured(self, img, source, meta, talk_held=False):
        self.captures.append((img, source, meta, talk_held))

    # the real implementations (they only touch files under generated_dir)
    from connor.vr.service import VRService as _S
    prepare_app_manifest = _S.prepare_app_manifest
    _write_absolute_manifest = _S._write_absolute_manifest
    dashboard_icon_path = _S.dashboard_icon_path
    del _S

    def save_settings(self, patch):
        self.saved_settings.append(patch)
        self.settings.update({"vr": patch})

    def _runtime_connected(self, rt):
        self.connected_calls += 1

    def _runtime_finished(self, rt):
        self.finished_calls += 1


class FakeStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.saved = []

    def save(self, image, source, meta=None):
        n = len(self.saved) + 1
        cid = f"cap{n}"
        path = self.root / f"{cid}.png"
        image.save(path, "PNG")
        cap = types.SimpleNamespace(id=cid, path=path, width=image.width, height=image.height,
                                    source=source, meta=meta or {})
        self.saved.append(cap)
        return cap


class FakeAgent:
    def __init__(self) -> None:
        self.submits = []

    async def submit(self, text, capture_ids=None, source="voice"):
        self.submits.append((text, capture_ids, source))
        return "turn1"


class FakeVoice:
    def __init__(self) -> None:
        self.calls = []

    def ptt_start(self):
        self.calls.append("ptt_start")

    def ptt_stop(self):
        self.calls.append("ptt_stop")

    def talk_pressed(self):
        self.calls.append("talk_pressed")

    def talk_released(self):
        self.calls.append("talk_released")

    async def stop_speaking(self, keep_thinking=False):
        self.calls.append("stop_speaking")


class FakeCore:
    def __init__(self, tmp_path: Path, **vr_settings) -> None:
        self.hub = Hub()
        self.settings = SettingsStore(path=tmp_path / "settings.json")
        if vr_settings:
            self.settings.update({"vr": vr_settings})
        self.services: dict = {}
        self.http = None
        self.port, self.token = 1234, "tok"
        self.events: list[tuple[str, dict]] = []
        self.hub.on_event(lambda t, d: self.events.append((t, d)))

    def file_url(self, path):
        return f"http://127.0.0.1:1234/files/{Path(path).name}?token=tok"


__all__ = ["cnrf", "head", "FakeSvc", "FakeStore", "FakeAgent", "FakeVoice", "FakeCore", "translation",
           "PendingCapture"]
