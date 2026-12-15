"""Real models: speech clips through the chatbox pipeline to OSC bytes on a local UDP receiver.
Manual, because a second GPU model crashes inside pytest. Needs Gemma 4 installed.

    core\\.venv\\Scripts\\python tests\\modules\\vrchat\\speech_check.py <folder>

The folder holds line1.wav, line2.wav (any short English speech), wake.wav (starts with the word
"chatbox") and private.wav (doesn't contain it). The clips stand in for the mic, played in real time.
Uses a throwaway settings file and data folder, the sound effects off, and reads no keys. Never starts
a mic, a speaker, VRChat or SteamVR: the only output goes to this script's own socket.
"""
from __future__ import annotations

import asyncio
import socket
import struct
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import numpy as np  # noqa: E402

from connor import paths  # noqa: E402
from connor.config import SettingsStore  # noqa: E402
from connor.hub import Hub  # noqa: E402
from connor.modules import discover  # noqa: E402
from connor.modules.vrchat.service import VRChatService  # noqa: E402
from connor.translate import service as translate_service  # noqa: E402
from connor.voice import service as voice_service  # noqa: E402
from connor.voice.stt_whisper import load_wav_16k  # noqa: E402

GAP = np.zeros(int(16000 * 1.2), np.float32)


class Receiver:
    """Stands where VRChat would: collects every OSC packet that arrives."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.got: list[tuple[str, object, bytes]] = []
        threading.Thread(target=self.run, daemon=True).start()

    def run(self) -> None:
        while True:
            data = self.sock.recv(4096)
            addr, rest = self.string(data)
            tags, rest = self.string(rest)
            value = self.string(rest)[0] if tags.startswith(",s") else tags == ",T"
            self.got.append((addr, value, data))
            if addr == "/chatbox/input":
                print(f"    UDP {len(data)} bytes: {value!r} ({len(value.encode('utf-16-le')) // 2} of 144)")

    @staticmethod
    def string(b: bytes) -> tuple[str, bytes]:
        end = b.index(b"\0")
        return b[:end].decode("utf-8"), b[(end + 4) & ~3:]

    def lines(self) -> list[str]:
        return [v for a, v, _ in self.got if a == "/chatbox/input"]

    def typing(self) -> list[bool]:
        return [v for a, v, _ in self.got if a == "/chatbox/typing"]


class ClipMic:
    """Plays what's queued in real time, and silence otherwise, like a quiet room."""
    current = None

    def __init__(self, feed) -> None:
        self.feed = feed
        self.q: list = []
        self.stop_flag = threading.Event()
        ClipMic.current = self

    def start(self) -> None:
        threading.Thread(target=self.run, daemon=True).start()

    def run(self) -> None:
        pending = np.zeros(0, np.float32)
        while not self.stop_flag.is_set():
            if not len(pending) and self.q:
                pending = self.q.pop(0)
            chunk = pending[:1600] if len(pending) else np.zeros(1600, np.float32)
            pending = pending[1600:]
            self.feed(chunk)
            time.sleep(0.1)

    def stop(self) -> None:
        self.stop_flag.set()

    def play(self, *clips) -> float:
        x = np.concatenate([c for clip in clips for c in (clip, GAP)])
        self.q.append(x)
        return len(x) / 16000


async def wait_for(pred, timeout=60.0) -> bool:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        if pred():
            return True
        await asyncio.sleep(0.05)
    return False


async def main() -> int:
    folder = Path(sys.argv[1])
    clips = {n: load_wav_16k(folder / f"{n}.wav") for n in ("line1", "line2", "wake", "private")}
    tmp = Path(tempfile.mkdtemp(prefix="connor-speech-check-"))
    paths.DATA, paths.CACHE = tmp / "data", tmp / "data" / "cache"
    discover()
    rx = Receiver()
    print("receiver on port", rx.port)
    core = types.SimpleNamespace(hub=Hub(), settings=SettingsStore(path=tmp / "settings.json"), services={},
                                 service_errors={}, http=None)
    core.hub.bind_loop(asyncio.get_running_loop())
    core.settings.update({"general": {"sound_effects": False}, "hotkeys": {"talk_mode": "hold"},
                          "modules": {"vrchat": {"port": rx.port, "chatbox_enabled": False, "speech_enabled": True,
                                                 "speech_mode": "hold", "scroll_hold_s": 1.0, "speech_pause_ms": 700}}})
    voice = voice_service.create(core)
    voice.mic_factory = ClipMic
    translate = translate_service.create(core)
    core.services.update(voice=voice, translate=translate)
    await translate.start()
    svc = VRChatService(core)
    await svc.start()

    def setup(**kw) -> None:
        core.settings.update({"modules": {"vrchat": kw}})

    async def hold(clip) -> None:
        svc.speech.pressed(True)
        await wait_for(lambda: svc.speech._session is not None, 20)
        await asyncio.sleep(ClipMic.current.play(clip) + 0.2)
        t0 = time.perf_counter()
        svc.speech.pressed(False)
        n = len(rx.lines())
        ok = await wait_for(lambda: len(rx.lines()) > n)
        print(f"    released to bytes: {time.perf_counter() - t0:.2f} s" if ok else "    NOTHING ARRIVED")

    failures = []

    def expect(what: str, ok: bool) -> None:
        print(("  ok   " if ok else "  FAIL ") + what)
        if not ok:
            failures.append(what)

    print("1. hold, Whisper, no translation")
    await hold(clips["line1"])
    expect("plain text, no tag", bool(rx.lines()) and "[" not in rx.lines()[-1])
    print("2. hold, Whisper + Gemma 4, en -> ja. The first line loads the translator")
    setup(translate_enabled=True, translate_engine="gemma", translate_to="ja")
    await hold(clips["line1"])
    last = rx.lines()[-1] if rx.lines() else ""
    expect("ends with the tag", last.endswith(" [EN->JP]"))
    expect("Japanese text", any("぀" <= c <= "鿿" for c in last))
    print("3. continuous, Local: each pause sends, the bind stops it")
    setup(speech_mode="continuous")
    n = len(rx.lines())
    svc.speech.pressed(True)
    await wait_for(lambda: svc.speech._session is not None, 20)
    await asyncio.sleep(ClipMic.current.play(clips["line1"], clips["line2"]) + 1.0)
    await wait_for(lambda: len(rx.lines()) >= n + 2, 20)
    expect("still listening", svc.speech._session is not None)
    svc.speech.pressed(True)
    await wait_for(lambda: svc.speech._session is None, 10)
    expect("two messages, both tagged", len(rx.lines()) >= n + 2 and all(s.endswith(" [EN->JP]") for s in rx.lines()[n:]))
    print("4. voice activated, Local: only what follows the wake word")
    setup(speech_mode="voice", translate_enabled=False)
    await wait_for(lambda: svc.speech._session is not None, 20)
    n, t = len(rx.lines()), len(rx.typing())
    await asyncio.sleep(ClipMic.current.play(clips["private"]) + 2.0)
    expect("the private clip sent nothing", len(rx.lines()) == n and len(rx.typing()) == t)
    await asyncio.sleep(ClipMic.current.play(clips["wake"]) + 2.0)
    await wait_for(lambda: len(rx.lines()) > n, 15)
    expect("the wake clip sent its words", len(rx.lines()) == n + 1 and "chatbox" not in rx.lines()[-1].lower())
    t0 = time.perf_counter()
    await svc.stop()
    await asyncio.sleep(1.0)
    print(f"stopped in {time.perf_counter() - t0 - 1.0:.2f} s; whisper users left: {sorted(voice._whisper_users)}")
    expect("the models let go", not voice._whisper_users and not translate.status()["gemma"]["running"])
    await translate.stop()
    print("FAILED: " + "; ".join(failures) if failures else "all good")
    return 1 if failures else 0


if __name__ == "__main__":
    import os
    code = asyncio.run(main())
    sys.stdout.flush()
    os._exit(code)                  # native libraries crash at interpreter finalization
