"""Manual check (not collected by pytest): the real microWakeWord model on real audio, through a real
VoiceService, WakeMode, ContinuousListener, Silero and speech engine, to what reaches the agent.

    core\\.venv\\Scripts\\python -B core\\tests\\voice\\wake_detector_check.py wake <clips dir> [--engine parakeet] [--per 40]
    core\\.venv\\Scripts\\python -B core\\tests\\voice\\wake_detector_check.py cpu <speech wav> [--seconds 60]

`clips dir` holds wav clips and a manifest.json of {file, kind, text}, with kinds such as connor, hey, connor_req,
hey_req and near (pick with --kinds). Public or synthetic clips only. No mic, speaker, hotkeys, real settings or
real keys. --keep tries another pre-roll, and --echo-db mixes the listening cue back in, as speakers would.

wake: each clip is one wake attempt, fed through the listener the way a mic would: 0.5 s of quiet, the clip,
quiet to end the segment, then a wait for the window to close. Says how many woke, how many reached the agent,
whether the name got through, whether the first word of the request survived, and counts every engine call.

cpu: real-time paced. This process's CPU while idle in voice activation with a speech engine loaded, on
silence, then on speech with no wake word, and proof the engine was never called.

Manual because a second native model in the pytest process crashes at teardown.
"""
import argparse
import asyncio
import json
import logging
import os
import random
import re
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from connor import paths  # noqa: E402
from connor.voice.stt_whisper import load_wav_16k  # noqa: E402

SR = 16000
CHUNK = 320                     # samples per mic callback


class FakeCore:
    def __init__(self, hub, settings):
        self.hub, self.settings, self.http = hub, settings, None
        self.services, self.service_errors = {}, {}


class QuietMic:
    def __init__(self, feed):
        self.feed = feed

    def start(self):
        pass

    def stop(self):
        pass


class Rig:
    """A real voice service in a throwaway folder, in microWakeWord mode, fed by hand."""
    echo = None                 # the listening cue as the mic would pick it up from speakers

    async def start(self, engine: str, cutoff: float, follow: float) -> "Rig":
        from connor import secrets
        from connor.config import SettingsStore
        from connor.hub import Hub
        from connor.voice import service as vs
        secrets.get = lambda name: None
        tmp = Path(tempfile.mkdtemp(prefix="connor-wake-check"))
        paths.CACHE = tmp / "cache"
        self.hub = Hub()
        self.hub.bind_loop(asyncio.get_running_loop())
        self.st = SettingsStore(tmp / "settings.json")
        self.st.update({"general": {"sound_effects": False},
                        "stt": {"engine": engine, "language": "en", "wake_detector": "microwakeword",
                                "wake_cutoff": cutoff, "wake_follow_s": follow}})
        self.svc = vs.create(FakeCore(self.hub, self.st))
        self.svc.hotkeys.start = lambda b: None
        self.svc.mic_factory = QuietMic
        self.agent: list = []
        self.engine_calls = 0

        async def on_utt(text, meta):
            self.agent.append((text, meta))
        self.svc.on_utterance(on_utt)
        self.stops: list = []
        await self.svc.start()
        self.st.update({"hotkeys": {"talk_mode": "wake"}})
        for _ in range(500):
            if self.svc.wake.running:
                break
            await asyncio.sleep(0.01)
        assert self.svc.wake.running and self.svc.wake.detecting, self.hub.state
        await self._count_engine(engine)
        self.fires = 0
        fired = self.svc.wake._detected

        async def counted():
            self.fires += 1
            await fired()
        self.svc.wake._detected = counted
        return self

    async def _count_engine(self, engine: str) -> None:
        if engine == "parakeet":
            eng = await self.svc._ensure_parakeet()
        else:
            eng = await self.svc._ensure_whisper()
        assert eng is not None and eng.ready, "the engine must be really loaded"
        real = eng.transcribe

        def counted(*a, **kw):
            self.engine_calls += 1
            return real(*a, **kw)
        eng.transcribe = counted

    @property
    def listener(self):
        return self.svc.wake.listener

    def feed(self, audio: np.ndarray) -> None:
        for i in range(0, len(audio), CHUNK):
            self.listener.feed(audio[i:i + CHUNK])

    async def drain(self) -> None:
        await asyncio.to_thread(self.listener.drain, 30.0)

    async def stop(self) -> None:
        await self.svc.wake.stop()
        await self.svc.stop()


def words_of(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def request_of(text: str) -> list[str]:
    w = words_of(text)
    while w and w[0] in ("hey", "connor"):
        w = w[1:]
    return w


async def run_clip(rig: Rig, item: dict, folder: Path) -> dict:
    audio = load_wav_16k(folder / item["file"]).astype(np.float32)
    quiet = np.zeros(int(0.5 * SR), np.float32)
    before = len(rig.agent), rig.engine_calls, rig.fires
    t0 = time.perf_counter()
    stream = np.concatenate([quiet, audio, np.zeros(int(1.2 * SR), np.float32)])
    if rig.echo is None:
        rig.feed(stream)
        await rig.drain()
    else:                                      # the cue comes back through the mic, over what is being said
        stream, heard = stream.copy(), False
        for i in range(0, len(stream), CHUNK):
            if not heard and rig.fires > before[2]:
                heard = True
                n = min(len(rig.echo), len(stream) - i)
                stream[i:i + n] += rig.echo[:n]
            rig.listener.feed(stream[i:i + CHUNK])
            await rig.drain()
    for _ in range(500):                       # a bare wake: the follow-up window runs out, in real time
        await asyncio.sleep(0.01)
        if rig.hub.state.get("wake") == "waiting" and not rig.svc.wake.listener.hearing:
            break
    await asyncio.sleep(0.05)                  # the turn is handed over just after the state goes back
    woke = rig.fires > before[2]
    return {"id": item["file"], "kind": item["kind"], "said": item["text"], "woke": woke,
            "got": [t for t, _ in rig.agent[before[0]:]], "calls": rig.engine_calls - before[1],
            "ms": int((time.perf_counter() - t0) * 1000)}


async def check_wake(a) -> None:
    folder = Path(a.clips)
    items = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    rng = random.Random(7)
    by: dict[str, list] = {}
    for it in items:
        by.setdefault(it["kind"], []).append(it)
    rig = await Rig().start(a.engine, a.cutoff, a.follow)
    if a.echo_db:
        from connor.voice.earcons import RATE, earcon
        cue = earcon("listen_start")
        rig.echo = np.interp(np.arange(0, len(cue) * SR / RATE) * RATE / SR, np.arange(len(cue)), cue).astype(np.float32)
        rig.echo *= 10 ** (a.echo_db / 20)
    out = []
    for kind in a.kinds.split(","):
        chosen = rng.sample(by.get(kind, []), min(a.per, len(by.get(kind, []))))
        for it in chosen:
            r = await run_clip(rig, it, folder)
            out.append(r)
            if a.show:
                print(r["kind"], r["woke"], repr(r["said"]), r["got"], flush=True)
    await rig.stop()
    report(out)
    if a.save:
        Path(a.save).write_text(json.dumps(out, indent=0), encoding="utf-8")


def report(out: list[dict]) -> None:
    for kind in dict.fromkeys(r["kind"] for r in out):
        rs = [r for r in out if r["kind"] == kind]
        woke = sum(r["woke"] for r in rs)
        line = f"{kind:11s} {len(rs):4d} clips, woke {woke:4d} ({100 * woke / len(rs):5.1f} %), turns {sum(bool(r['got']) for r in rs):4d}, engine calls {sum(r['calls'] for r in rs):4d}"
        if kind.endswith("req"):
            got = [r for r in rs if r["got"]]
            name = sum(any(w in ("connor", "conor", "conner", "hey") for w in words_of(" ".join(r["got"]))) for r in got)
            first = sum(bool(r["got"]) and words_of(r["got"][0])[:1] == request_of(r["said"])[:1] for r in got)
            whole = sum(words_of(" ".join(r["got"])) == request_of(r["said"]) for r in got)
            line += f"; of those turns: wake word left in {name}, first word kept {first}, whole request right {whole}"
        print(line, flush=True)
    bare = [r for r in out if not r["kind"].endswith("req") and r["got"]]
    if bare:
        print("turns with no request said:", [r["got"] for r in bare][:10])


async def check_cpu(a) -> None:
    import psutil
    rig = await Rig().start(a.engine, a.cutoff, a.follow)
    speech = load_wav_16k(Path(a.clips)).astype(np.float32)
    proc = psutil.Process()

    async def paced(audio: np.ndarray, seconds: float) -> float:
        n = int(seconds * SR)
        audio = np.resize(audio, n)
        step = 512
        cpu0 = proc.cpu_times()
        t0 = time.perf_counter()
        for i in range(0, n, step):
            rig.listener.feed(audio[i:i + step])
            lag = t0 + (i + step) / SR - time.perf_counter()
            if lag > 0:
                await asyncio.sleep(lag)
        await rig.drain()
        cpu1 = proc.cpu_times()
        return 100 * (cpu1.user + cpu1.system - cpu0.user - cpu0.system) / (time.perf_counter() - t0)

    await asyncio.sleep(3)
    idle = await paced(np.zeros(512, np.float32), a.seconds)
    calls = rig.engine_calls
    print(f"silence: {idle:.2f} % of one core over {a.seconds:.0f} s, engine calls {calls}, turns {len(rig.agent)}", flush=True)
    heard = await paced(speech, a.seconds)
    state = rig.hub.state.get("wake")
    print(f"speech:  {heard:.2f} % of one core over {a.seconds:.0f} s, engine calls {rig.engine_calls}, "
          f"turns {len(rig.agent)}, state {state}", flush=True)
    await rig.stop()


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["wake", "cpu"])
    p.add_argument("clips")
    p.add_argument("--engine", default="parakeet")
    p.add_argument("--cutoff", type=float, default=0.9)
    p.add_argument("--follow", type=float, default=1.0)
    p.add_argument("--per", type=int, default=40)
    p.add_argument("--seconds", type=float, default=60.0)
    p.add_argument("--show", action="store_true")
    p.add_argument("--save", default="")
    p.add_argument("--kinds", default="connor,hey,connor_req,hey_req,near")
    p.add_argument("--keep", type=float, default=0.0, help="ms kept before a request, instead of the shipped value")
    p.add_argument("--echo-db", type=float, default=0.0, help="mix the listening cue into the mic at this gain, e.g. -10")
    a = p.parse_args()
    if a.keep:
        from connor.voice import continuous
        continuous.REQUEST_KEEP_MS = a.keep
    asyncio.run(check_wake(a) if a.mode == "wake" else check_cpu(a))
    sys.stdout.flush()
    os._exit(0)                                     # native libraries crash at interpreter finalization


if __name__ == "__main__":
    main()
