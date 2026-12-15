"""Manual GPU check (not collected by pytest): on real speech, the audio handed to Azure after
the wake word starts after the wake word ends and before the request starts.

    core\\.venv\\Scripts\\python core\\tests\\voice\\wake_cut_check.py
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from connor import paths  # noqa: E402
from connor.voice.stt_whisper import SAMPLE_RATE, WhisperEngine, audio_cut_after, load_wav_16k  # noqa: E402
from connor.voice.wake_gate import WakeGate  # noqa: E402


def main() -> None:
    eng = WhisperEngine()
    eng.load()
    audio = load_wav_16k(paths.DATA / "cache" / "voice_test" / "sapi1.wav")   # "Hey Connor, what's ..."
    t = time.perf_counter()
    r = eng.transcribe(audio, "en", None, private=True, words=True)
    ms = int((time.perf_counter() - t) * 1000)
    out = WakeGate("Connor").feed(r.text, final=True)
    assert out is not None and out.kind == "final", out
    cut = audio_cut_after(r.words, out.wake_end)
    wake_end = next(e for w, s, e in r.words if "connor" in w.lower())
    req_start = next(s for w, s, e in r.words if w.strip().lower().startswith("what"))
    ok = wake_end * SAMPLE_RATE <= cut <= req_start * SAMPLE_RATE + 0.05 * SAMPLE_RATE
    print(f"decode {ms} ms; wake word ends {wake_end:.2f}s, request starts {req_start:.2f}s, "
          f"cut {cut / SAMPLE_RATE:.2f}s -> {'OK' if ok else 'WRONG'}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
