"""Manual check of the browser speech engine with the REAL helper browser (not run by pytest).

    .venv\\Scripts\\python tests\\voice\\webspeech_check.py [wav] [--gap 12]

Generates a spoken-English WAV with Windows SAPI when none is given, streams it in real time
into a WebSpeechSession (like push-to-talk), optionally with a long silence in the middle
(the recognizer ends on its own and must be restarted), and prints the result. Needs the
browser (scripts\\install-webspeech-browser.ps1) and internet access.
"""
from __future__ import annotations

import subprocess
import sys
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from connor import paths  # noqa: E402
from connor.voice import stt_webspeech as ws  # noqa: E402

PHRASE = "The quick brown fox jumps over the lazy dog. What is the weather like today?"


def sapi_wav() -> Path:
    p = paths.DATA / "cache" / "voice_test" / "webspeech_16k.wav"
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        ps = ("Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
              "$f = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, "
              "[System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono); "
              f"$s.SetOutputToWaveFile('{p}', $f); $s.Speak('{PHRASE}'); $s.Dispose()")
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True, timeout=60)
    return p


def load(p: Path) -> np.ndarray:
    with wave.open(str(p)) as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1 and w.getsampwidth() == 2
        return np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768


def stream(sess, audio: np.ndarray) -> None:
    for i in range(0, len(audio), 320):            # 20 ms chunks in real time
        sess.push(audio[i:i + 320])
        time.sleep(0.02)


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    gap = float(sys.argv[sys.argv.index("--gap") + 1]) if "--gap" in sys.argv else 0.0
    if "--gap" in sys.argv:
        args = [a for a in args if a != sys.argv[sys.argv.index("--gap") + 1]]
    audio = load(Path(args[0]) if args else sapi_wav())
    host = ws.WebSpeechHost(idle_shutdown_s=60)
    try:
        t0 = time.perf_counter()
        partials = []
        sess = ws.WebSpeechSession("en-US", on_partial=partials.append, phrases=["lazy dog"], host=host)
        sess.push(audio[:16000])                     # pushed BEFORE start (pre-roll buffering)
        sess.start()
        print(f"browser ready + session started in {time.perf_counter() - t0:.2f}s (pid {host.proc.pid})")
        stream(sess, audio[16000:])
        if gap:
            stream(sess, np.zeros(int(gap * 16000), np.float32))
            stream(sess, audio)
        t1 = time.perf_counter()
        text = sess.finish()
        print(f"final after stop: {time.perf_counter() - t1:.2f}s; restarts={sess.restarts}; error={sess.error!r}")
        print(f"partials: {len(partials)}; last: {partials[-1] if partials else ''!r}")
        print(f"TEXT: {text!r}")
        ok = "quick brown fox" in text.lower() and "weather" in text.lower()
        if gap:
            ok = ok and text.lower().count("quick brown fox") >= 2
        print("OK" if ok else "MISMATCH")
        return 0 if ok else 1
    finally:
        pid = host.proc.pid if host.proc else None
        host.shutdown()
        time.sleep(1.0)
        if pid:
            import psutil
            print("browser process gone:", not psutil.pid_exists(pid))


if __name__ == "__main__":
    sys.exit(main())
