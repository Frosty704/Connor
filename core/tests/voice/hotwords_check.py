"""Manual check: whisper latency/accuracy with and without custom-word hotwords.

    core\\.venv\\Scripts\\python core\\tests\\voice\\hotwords_check.py
"""
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from connor import paths  # noqa: E402
from connor.voice.stt_whisper import WhisperEngine, load_wav_16k  # noqa: E402
from connor.voice.vocab import whisper_hotwords  # noqa: E402

WORDS = ["quillfeather", "ZebaDee", "Sam", "Connor", "Torvald", "Aoife", "Quill", "Zeb", "Nightbot",
         "Shazam", "Mixer", "SteamVR"]


def main() -> None:
    eng = WhisperEngine()
    eng.load()
    hot = whisper_hotwords(WORDS)
    print("hotwords:", hot)
    for wav in ("sapi1.wav", "sapi2.wav", "sapi_names.wav"):
        audio = load_wav_16k(paths.DATA / "cache" / "voice_test" / wav)
        for label, hw in (("plain", None), ("hotwords", hot)):
            runs = [eng.transcribe(audio, "en", hw) for _ in range(4)]
            ms = [r.ms for r in runs[1:]]
            print(f"{wav} {label:9} median {statistics.median(ms):.0f} ms  {runs[-1].text!r}")


if __name__ == "__main__":
    main()

