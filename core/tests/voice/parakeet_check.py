"""Manual check (not collected by pytest): the real Parakeet model and, with --gpu, the real Whisper.

    core\\.venv\\Scripts\\python core\\tests\\voice\\parakeet_check.py <wav> "<wake word clip>" [--gpu]

1. ParakeetEngine on a public clip: load time, warm latency, text, the Transcript fields.
2. The wake path: a real VoiceService, real WakeGate and real engine, with a throwaway settings file,
   no hotkeys and no microphone. A segment goes through WakeMode._on_segment, and only what follows
   the wake word may reach the agent. Then the cut Azure would get, from Parakeet's word times.
3. --gpu: Whisper really loads, the engine setting moves to "parakeet", and this process's dedicated GPU
   memory (Windows counters) must fall back to where it started.

Manual because a second native model in the pytest process crashes at teardown.
"""
import asyncio
import gc
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from connor import paths  # noqa: E402
from connor.voice.stt_parakeet import ParakeetEngine  # noqa: E402
from connor.voice.stt_whisper import audio_cut_after, load_wav_16k  # noqa: E402
from connor.voice.wake_gate import WakeGate  # noqa: E402


def gpu_mb() -> int:
    """This process's dedicated GPU memory."""
    cmd = (f"$c=(Get-Counter '\\GPU Process Memory(pid_{os.getpid()}_*)\\Dedicated Usage' -ErrorAction SilentlyContinue)."
           "CounterSamples; if ($c) { ($c | Measure-Object CookedValue -Sum).Sum } else { 0 }")
    r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True, timeout=30)
    return round(float((r.stdout.strip() or "0").replace(",", ".")) / 2**20)


def check_engine(wav: Path) -> None:
    e = ParakeetEngine()
    t = time.perf_counter()
    e.load()
    print(f"engine: loaded in {time.perf_counter() - t:.1f}s on {e.threads} threads")
    audio = load_wav_16k(wav)
    ms = sorted(e.transcribe(audio).ms for _ in range(7))
    r = e.transcribe(audio, words=True)
    print(f"engine: {r.audio_s:.2f}s clip, median {ms[3]} ms, worst {ms[-1]} ms, device {r.device}")
    print(f"engine: {r.text!r}")
    assert r.text and r.language == "en" and not r.dropped and "".join(w[0] for w in r.words) == r.text
    silence = e.transcribe(np.zeros(16000, np.float32))
    print(f"engine: one second of silence gives {silence.text!r} ({silence.dropped})")
    e.unload()


class FakeCore:
    def __init__(self, hub, settings):
        self.hub, self.settings, self.http = hub, settings, None
        self.services, self.service_errors = {}, {}


async def make_service(stt: dict):
    from connor import secrets
    from connor.config import SettingsStore
    from connor.hub import Hub
    from connor.voice import service as vs
    secrets.get = lambda name: None
    tmp = Path(tempfile.mkdtemp(prefix="connor-parakeet-check"))
    paths.CACHE = tmp / "cache"
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    st = SettingsStore(tmp / "settings.json")
    st.update({"general": {"sound_effects": False}, "stt": stt})
    svc = vs.create(FakeCore(hub, st))
    svc.hotkeys.start = lambda b: None
    svc.mic_factory = lambda feed: type("Mic", (), {"start": lambda s: None, "stop": lambda s: None})()
    return svc, st, hub


async def check_wake(wav: Path) -> None:
    from connor.voice.continuous import UtteranceInfo
    from connor.voice.vad import Segment
    svc, st, hub = await make_service({"engine": "parakeet"})
    agent = []

    async def on_utt(text, meta):
        agent.append((text, meta))
    svc.on_utterance(on_utt)
    events = []
    hub.on_event(lambda t, d: events.append((t, d)))
    await svc.start()
    await svc.wake.start(open_mic=False)
    audio = load_wav_16k(wav)
    assert svc._effective_engine() == "parakeet" and svc.whisper is None
    raw, words, used = await svc.wake._whisper_raw(types_segment(audio, Segment), True)
    out = WakeGate("Connor").feed(raw, final=True)
    cut = audio_cut_after(words, out.wake_end)
    print(f"wake: engine {used}, words {len(words)}, the cut is {cut / 16000:.2f}s into {len(audio) / 16000:.2f}s")
    assert used == "parakeet" and cut is not None
    seg = types_segment(audio, Segment)
    t = time.perf_counter()
    info = UtteranceInfo(seg, overlapped=False, barged=False, speech_after_ms=0.0, check_echo=False)
    await svc.wake._on_segment(info, None, False, t)
    await asyncio.sleep(0.05)
    print(f"wake: reached the agent {agent}")
    assert len(agent) == 1 and agent[0][1]["engine"] == "parakeet" and agent[0][1]["source"] == "wake"
    assert "connor" not in agent[0][0].lower()
    await svc.wake.stop()
    assert svc.whisper is None
    print("wake: Whisper never loaded")
    await svc.stop()


def types_segment(audio, Segment):
    return Segment(audio, 0.0, len(audio) / 16000, len(audio) / 16.0, closed_s=len(audio) / 16000)


async def check_gpu() -> None:
    """Whisper on, then Parakeet selected: is the memory really given back?"""
    svc, st, hub = await make_service({"engine": "whisper"})
    before = gpu_mb()
    await svc.start()
    w = await svc._ensure_whisper()
    assert w is not None and w.device.startswith("cuda"), "Whisper didn't load on the GPU"
    loaded = gpu_mb()
    st.update({"stt": {"engine": "parakeet"}})
    await svc._apply_settings({"stt"})
    p = await svc._ensure_parakeet()
    await asyncio.sleep(1.0)
    after = gpu_mb()
    gc.collect()
    await asyncio.sleep(1.0)
    collected = gpu_mb()
    print(f"gpu: before {before} MB, Whisper loaded {loaded} MB, Parakeet selected {after} MB, after gc {collected} MB")
    print(f"gpu: status {json.dumps({k: v for k, v in svc.parakeet_status().items() if k.startswith(('whisper', 'loaded'))})}")
    # what stays is CUDA's own context in this process, not the model: it goes only with the process
    assert p is not None and svc.whisper is None and loaded - before > 500 and collected - before < 300
    await svc.stop()


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    check_engine(Path(args[0]))
    asyncio.run(check_wake(Path(args[1])))
    if "--gpu" in sys.argv:
        asyncio.run(check_gpu())
    print("OK")
    sys.stdout.flush()
    os._exit(0)                                     # native libraries can crash at interpreter exit


if __name__ == "__main__":
    main()
