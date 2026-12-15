"""Manual check (not collected by pytest): the real GPU Parakeet server, through Connor's own classes.

    core\\.venv\\Scripts\\python core\\tests\\voice\\parakeet_gpu_check.py <samples folder> [--whisper] [--fail]

<samples folder> holds libri\\ and commands\\ with a manifest.json each: public clips only.

1. ParakeetGpuEngine: cold start, first and warm decode of a 3 s clip, server CPU per decode against the CPU
   engine, GPU memory, commit charge, memory after a 60 s clip, words joined back to the text.
2. The wake path: a real VoiceService, WakeGate and server, a throwaway settings file, no hotkeys, no microphone.
   Only what follows the wake word may reach the agent. Then where a cut after the wake word lands.
3. --whisper: real Whisper and the server loaded together, in both orders, each decoding.
4. --fail: the server is killed, then made unable to start. A real utterance must still come back, from the next
   engine, with a notice. Selecting another engine must end the process.
5. The job object: the process that started the server is killed outright, and the server must die with it.

Never starts Connor, never touches the owner's settings. Everything it starts, it ends.
"""
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from connor import paths  # noqa: E402
from connor.voice import parakeet_gpu as pg, stt_parakeet_gpu as gpu  # noqa: E402
from connor.voice.stt_parakeet import ParakeetEngine  # noqa: E402
from connor.voice.stt_whisper import audio_cut_after, load_wav_16k  # noqa: E402
from connor.voice.vad import Segment  # noqa: E402
from connor.voice.wake_gate import WakeGate  # noqa: E402
from parakeet_check import gpu_mb, make_service, types_segment  # noqa: E402


def counter_mb(pid: int) -> int:
    cmd = (f"$c=(Get-Counter '\\GPU Process Memory(pid_{pid}_*)\\Dedicated Usage' -ErrorAction SilentlyContinue)."
           "CounterSamples; if ($c) { ($c | Measure-Object CookedValue -Sum).Sum } else { 0 }")
    r = subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True, timeout=30)
    return round(float((r.stdout.strip() or "0").replace(",", ".")) / 2**20)


def clip(samples: Path) -> Path:
    items = json.loads((samples / "libri" / "manifest.json").read_text(encoding="utf-8"))
    return samples / "libri" / next(c for c in items if 2.8 <= c["dur"] <= 3.6)["file"]


def cpu_of(p: psutil.Process) -> float:
    t = p.cpu_times()
    return t.user + t.system


def measure(fn, process: psutil.Process, n: int) -> dict:
    """fn() n times: CPU seconds of `process` per call, and how many cores that was while it ran."""
    c0, t0 = cpu_of(process), time.perf_counter()
    for _ in range(n):
        fn()
    wall, used = time.perf_counter() - t0, cpu_of(process) - c0
    return {"wall_ms": round(wall / n * 1000, 1), "cpu_ms": round(used / n * 1000, 1), "cores": round(used / wall, 2)}


def check_engine(samples: Path) -> None:
    audio = load_wav_16k(clip(samples))
    e = gpu.ParakeetGpuEngine()
    t = time.perf_counter()
    e.load()
    cold = time.perf_counter() - t
    srv = psutil.Process(e._srv.proc.pid)
    t = time.perf_counter()
    first = e.transcribe(audio, words=True)
    first_ms = (time.perf_counter() - t) * 1000
    print(f"engine: cold start {cold:.2f}s, first decode {first_ms:.0f} ms, device {first.device}")
    print(f"engine: {first.text!r}")
    assert first.text and not first.dropped and "".join(w[0] for w in first.words) == first.text
    ms = sorted((lambda t0: (e.transcribe(audio), (time.perf_counter() - t0) * 1000)[1])(time.perf_counter()) for _ in range(31))
    print(f"engine: {len(audio) / 16000:.2f}s clip, median {ms[15]:.1f} ms, p95 {ms[29]:.1f} ms")
    server = measure(lambda: e.transcribe(audio), srv, 200)
    client = measure(lambda: e.transcribe(audio), psutil.Process(), 200)
    print(f"engine: server per decode {server}; Connor's side of the same call {client}")
    m = srv.memory_info()
    print(f"engine: GPU {counter_mb(srv.pid)} MB, commit {m.private >> 20} MB, working set {m.rss >> 20} MB")
    long = np.concatenate([audio] * 19)[:60 * 16000]
    t = time.perf_counter()
    r = e.transcribe(long)
    print(f"engine: 60 s clip {(time.perf_counter() - t) * 1000:.0f} ms, {len(r.text)} chars, GPU {counter_mb(srv.pid)} MB, "
          f"commit {srv.memory_info().private >> 20} MB")
    silence = e.transcribe(np.zeros(16000, np.float32))
    print(f"engine: one second of silence gives {silence.text!r} ({silence.dropped})")
    time.sleep(1)
    c0 = cpu_of(srv)
    time.sleep(10)
    print(f"engine: idle CPU {(cpu_of(srv) - c0) / 10:.4f} cores")
    e.unload()
    assert not srv.is_running(), "the server outlived unload"
    p = ParakeetEngine()
    p.load()
    cpu = measure(lambda: p.transcribe(audio), psutil.Process(), 30)
    print(f"cpu engine: per decode {cpu}")
    p.unload()


NORM = re.compile(r"[a-z0-9']+")


def check_cut(samples: Path) -> None:
    """Where a word's end falls: does the wake word stay out of what Azure would get, and the request in?"""
    items = [c for c in json.loads((samples / "commands" / "manifest.json").read_text(encoding="utf-8"))
             if c["ref"].startswith("Connor,")][:30]
    e = gpu.ParakeetGpuEngine()
    e.load()
    for pad in (0.0, 0.08, 0.16, 0.24):
        gpu.WORD_END_PAD_S = pad
        gone, recall, n = 0, [], 0
        for c in items:
            x = load_wav_16k(samples / "commands" / c["file"])
            r = e.transcribe(x, words=True)
            out = WakeGate("Connor").feed(r.text, final=True)
            if out is None or out.kind != "final" or not r.words:
                continue
            at = audio_cut_after(r.words, out.wake_end)
            if at is None:
                continue
            n += 1
            after = NORM.findall(e.transcribe(x[at:]).text.lower())
            rest = NORM.findall(c["ref"].lower())[1:]
            gone += "connor" not in after
            recall.append(sum(w in after for w in rest) / max(1, len(rest)))
        print(f"cut: pad {pad:.2f}: wake word gone from {gone}/{n}, {np.mean(recall):.3f} of the request kept")
    gpu.WORD_END_PAD_S = 0.08
    e.unload()


async def check_wake(samples: Path) -> None:
    from connor.voice.continuous import UtteranceInfo
    item = next(c for c in json.loads((samples / "commands" / "manifest.json").read_text(encoding="utf-8"))
                if c["ref"].startswith("Connor,"))
    audio = load_wav_16k(samples / "commands" / item["file"])
    svc, st, hub = await make_service({"engine": "parakeet_gpu"})
    agent = []

    async def on_utt(text, meta):
        agent.append((text, meta))
    svc.on_utterance(on_utt)
    await svc.start()
    await svc.wake.start(open_mic=False)
    assert svc._effective_engine() == "parakeet_gpu" and svc.whisper is None
    raw, words, used = await svc.wake._whisper_raw(types_segment(audio, Segment), True)
    out = WakeGate("Connor").feed(raw, final=True)
    cut = audio_cut_after(words, out.wake_end)
    print(f"wake: engine {used}, {len(words)} words, the cut is {cut / 16000:.2f}s into {len(audio) / 16000:.2f}s")
    assert used == "parakeet_gpu" and cut is not None
    info = UtteranceInfo(types_segment(audio, Segment), overlapped=False, barged=False, speech_after_ms=0.0, check_echo=False)
    await svc.wake._on_segment(info, None, False, time.perf_counter())
    await asyncio.sleep(0.05)
    print(f"wake: reached the agent {agent}")
    assert len(agent) == 1 and agent[0][1]["engine"] == "parakeet_gpu" and agent[0][1]["source"] == "wake"
    assert "connor" not in agent[0][0].lower()
    await svc.wake.stop()
    assert svc.whisper is None
    print("wake: Whisper never loaded")
    await svc.stop()


async def check_whisper(samples: Path) -> None:
    from connor.voice.stt_whisper import WhisperEngine
    audio = load_wav_16k(clip(samples))
    for order in (("server", "whisper"), ("whisper", "server")):
        w, e = WhisperEngine("large-v3-turbo", "cuda", "int8_float16"), gpu.ParakeetGpuEngine()
        for name in order:
            (w if name == "whisper" else e).load()
        ww = w.transcribe(audio, "en", None, private=True)
        pp = e.transcribe(audio)
        ww2, pp2 = w.transcribe(audio, "en", None, private=True), e.transcribe(audio)
        srv = e._srv.proc.pid
        print(f"together ({' then '.join(order)}): whisper {ww2.ms} ms, parakeet {pp2.ms} ms, "
              f"server GPU {counter_mb(srv)} MB, this process GPU {gpu_mb()} MB")
        assert ww.text and pp.text
        e.unload()
        w.unload()


async def check_fail(samples: Path) -> None:
    audio = load_wav_16k(clip(samples))
    svc, st, hub = await make_service({"engine": "parakeet_gpu"})
    notices = []
    hub.on_event(lambda t, d: notices.append(d.get("title")) if t == "notify" else None)
    await svc.start()
    p = await svc.pgpu.ensure()
    pid = p._srv.proc.pid
    text, used = await svc._transcribe("parakeet_gpu", audio)
    print(f"fail: first {used}: {text!r}")
    assert used == "parakeet_gpu"
    psutil.Process(pid).kill()
    await asyncio.sleep(0.3)
    text, used = await svc._transcribe("parakeet_gpu", audio)
    print(f"fail: server killed while idle, restarted by itself: {used}: {text!r}")
    assert used == "parakeet_gpu" and text

    # dead in the middle of a request, for good: the next engine gets this very utterance
    real = pg.ParakeetGpuEngine
    bad = svc.pgpu.engine
    bad._srv.proc.kill()
    bad._make = lambda *a: real_fail(*a)
    text, used = await svc._transcribe(svc._effective_engine(), audio)
    print(f"fail: server gone and can't restart: {used}: {text!r}; notices {notices}")
    assert used != "parakeet_gpu" and text and any("Parakeet GPU failed" in n for n in notices)
    print(f"fail: status {json.dumps({k: v for k, v in svc.pgpu.status().items() if k in ('error', 'active', 'fallback', 'loaded')})}")

    # the try again: pretend the time has passed
    svc.pgpu.make = real
    svc.pgpu.retry_at = 0
    await svc.pgpu.tick()
    await asyncio.sleep(0.2)
    print(f"fail: retried, effective engine {svc._effective_engine()}, notices {notices}")
    assert svc._effective_engine() == "parakeet_gpu"
    pid = svc.pgpu.engine._srv.proc.pid
    st.update({"stt": {"engine": "whisper"}})
    await svc._apply_settings({"stt"})
    await asyncio.sleep(0.2)
    assert not psutil.pid_exists(pid), "the server outlived the switch"
    print("fail: selecting Whisper ended the server")
    await svc.stop()


class real_fail(gpu.NemoServer):
    def start(self, cancelled, timeout=5.0):
        raise RuntimeError("The GPU speech server stopped while it was loading. The GPU may be out of memory.")


def check_job() -> None:
    """A parent killed outright, as a crash would: the child goes with it."""
    code = ("import sys,time,threading\nsys.path.insert(0,r'%s')\nfrom connor.voice.stt_parakeet_gpu import ParakeetGpuEngine\n"
            "e=ParakeetGpuEngine()\ne.load()\nprint(e._srv.proc.pid,flush=True)\ntime.sleep(120)\n"
            % str(Path(__file__).resolve().parents[2]))
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    pid = int(p.stdout.readline())
    assert psutil.pid_exists(pid)
    p.kill()
    p.wait()
    time.sleep(0.5)
    print(f"job: parent killed, server (pid {pid}) alive: {psutil.pid_exists(pid)}")
    assert not psutil.pid_exists(pid), "the server outlived its parent"


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    samples = Path(args[0])
    paths.CACHE = Path(tempfile.mkdtemp(prefix="connor-pgpu-check"))
    check_engine(samples)
    check_cut(samples)
    asyncio.run(check_wake(samples))
    if "--whisper" in sys.argv:
        asyncio.run(check_whisper(samples))
    if "--fail" in sys.argv:
        asyncio.run(check_fail(samples))
    check_job()
    print("OK")
    sys.stdout.flush()
    os._exit(0)                                     # native libraries can crash at interpreter exit


if __name__ == "__main__":
    main()
