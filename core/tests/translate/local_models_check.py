"""Real models: both local translators through lease(), one at a time, then a speech clip through each
to OSC bytes on a local UDP receiver. Manual, because a second GPU model crashes inside pytest. Needs
both models installed.

    core\\.venv\\Scripts\\python tests\\translate\\local_models_check.py <english.wav>

Uses a throwaway settings file and data folder, the sound effects off, and reads no keys. Never starts
a mic, a speaker, VRChat or SteamVR: the only output goes to this script's own socket.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[2]))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from connor import paths  # noqa: E402
from connor.config import SettingsStore  # noqa: E402
from connor.hub import Hub  # noqa: E402
from connor.modules import discover  # noqa: E402
from connor.modules.vrchat.service import VRChatService  # noqa: E402
from connor.translate import install  # noqa: E402
from connor.translate import service as translate_service  # noqa: E402
from connor.voice import service as voice_service  # noqa: E402
from connor.voice.stt_whisper import load_wav_16k  # noqa: E402

spec = importlib.util.spec_from_file_location("speech_check", HERE.parents[1] / "modules" / "vrchat" / "speech_check.py")
speech_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(speech_check)
ClipMic, Receiver, wait_for = speech_check.ClipMic, speech_check.Receiver, speech_check.wait_for

LINES = [("en", "ja", "gotta go, it's super late here"), ("ja", "en", "マイク入ってないよ")]
MODELS = tuple(install.MODELS)


def gpu_mb(pid: int) -> int:
    """Dedicated GPU memory of one process, from the Windows counters."""
    ps = (f"(Get-Counter '\\GPU Process Memory(pid_{pid}_*)\\Dedicated Usage' -ErrorAction SilentlyContinue).CounterSamples"
          " | Measure-Object -Property CookedValue -Sum | ForEach-Object { $_.Sum }")
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True).stdout.strip()
    return round(float(out) / 2**20) if out else -1


def japanese(text: str) -> bool:
    return any("぀" <= c <= "鿿" for c in text)


async def main() -> int:
    clip = load_wav_16k(Path(sys.argv[1]))
    tmp = Path(tempfile.mkdtemp(prefix="connor-translate-check-"))
    paths.DATA, paths.CACHE = tmp / "data", tmp / "data" / "cache"
    discover()
    rx = Receiver()
    core = types.SimpleNamespace(hub=Hub(), settings=SettingsStore(path=tmp / "settings.json"), services={},
                                 service_errors={}, http=None)
    core.hub.bind_loop(asyncio.get_running_loop())
    core.settings.update({"general": {"sound_effects": False}, "hotkeys": {"talk_mode": "hold"},
                          "modules": {"vrchat": {"port": rx.port, "chatbox_enabled": False, "speech_enabled": True,
                                                 "speech_mode": "hold", "scroll_hold_s": 1.0}}})
    voice = voice_service.create(core)
    voice.mic_factory = ClipMic
    translate = translate_service.create(core)
    core.services.update(voice=voice, translate=translate)
    await translate.start()
    svc = VRChatService(core)
    await svc.start()
    failures = []

    def expect(what: str, ok: bool) -> None:
        print(("  ok   " if ok else "  FAIL ") + what)
        if not ok:
            failures.append(what)

    def running() -> list[str]:
        st = translate.status()
        return [m for m in MODELS if st[m]["running"]]

    print("1. through lease(): one casual line each way")
    for engine in MODELS:
        lease = translate.lease(engine)
        ok, why = lease.ready()
        expect(f"{engine} is ready {why}", ok)
        t0 = time.perf_counter()
        await asyncio.to_thread(lease.load)
        srv = translate.backend(engine).inner._srv
        print(f"  {engine}: loaded in {time.perf_counter() - t0:.1f} s, {' '.join(srv.argv()[6:])}")
        expect(f"{engine}: no --mmproj", not any("mmproj" in a for a in srv.argv()))
        for src, tgt, line in LINES:
            r = await asyncio.to_thread(lease.translate, line, src, tgt)
            print(f"  {engine} {src}-{tgt} {r.ms:4d} ms  {line!r} -> {r.text!r}")
            expect(f"{engine} {src}-{tgt}: right script, not dropped",
                   not r.dropped and bool(r.text) and japanese(r.text) == (tgt == "ja"))
        print(f"  {engine}: {gpu_mb(srv.proc.pid)} MB of GPU memory after these lines")
        await asyncio.to_thread(lease.close)
        expect(f"{engine}: the last close ended it", running() == [])

    print("2. switching: only one process at a time")
    a, b = translate.lease("gemma"), translate.lease("translategemma")
    await asyncio.to_thread(a.load)
    first = translate.backend("gemma").inner._srv.proc
    expect("Gemma 4 runs alone", running() == ["gemma"])
    t0 = time.perf_counter()
    await asyncio.to_thread(b.load)
    print(f"  switched in {time.perf_counter() - t0:.1f} s")
    expect("TranslateGemma took over and Gemma 4's process is gone", running() == ["translategemma"] and first.poll() is not None)
    r = await asyncio.to_thread(a.translate, LINES[0][2], "en", "ja")
    print(f"  the first lease's next line came back: {r.text!r} in {r.ms} ms")
    expect("that line brought Gemma 4 back, alone", running() == ["gemma"] and bool(r.text))
    await asyncio.to_thread(a.close)
    await asyncio.to_thread(b.close)
    expect("both closed: nothing runs", running() == [])

    print("3. a speech clip to the chatbox, through each")
    for engine in MODELS:
        core.settings.update({"modules": {"vrchat": {"translate_enabled": True, "translate_engine": engine, "translate_to": "ja"}}})
        await asyncio.sleep(0.2)
        n = len(rx.lines())
        svc.speech.pressed(True)
        await wait_for(lambda: svc.speech._session is not None, 20)
        await asyncio.sleep(ClipMic.current.play(clip) + 0.2)
        t0 = time.perf_counter()
        svc.speech.pressed(False)
        ok = await wait_for(lambda: len(rx.lines()) > n)
        print(f"  {engine}: key release to UDP bytes {time.perf_counter() - t0:.2f} s" if ok else f"  {engine}: NOTHING ARRIVED; {svc.speech.status}")
        last = rx.lines()[-1] if len(rx.lines()) > n else ""
        expect(f"{engine}: tagged Japanese reached the receiver", last.endswith(" [EN->JP]") and japanese(last))
        expect(f"{engine}: the translator the plan asked for is the one running", running() == [engine])
    t0 = time.perf_counter()
    await svc.stop()
    await asyncio.sleep(1.0)
    print(f"stopped in {time.perf_counter() - t0 - 1.0:.2f} s; whisper users left: {sorted(voice._whisper_users)}")
    expect("the models let go", not voice._whisper_users and running() == [])
    await translate.stop()
    print("FAILED: " + "; ".join(failures) if failures else "all good")
    return 1 if failures else 0


if __name__ == "__main__":
    code = asyncio.run(main())
    sys.stdout.flush()
    os._exit(code)                  # native libraries crash at interpreter finalization
