"""Manual GPU check (not collected by pytest): loads whisper and transcribes WAV files.

    core\\.venv\\Scripts\\python.exe core\\tests\\voice\\whisper_check.py data\\cache\\voice_test\\sapi1.wav ...
"""
from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from connor.voice.stt_whisper import WhisperEngine, load_wav_16k  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def main() -> None:
    eng = WhisperEngine()
    t0 = time.perf_counter()
    eng.load()
    print(f"LOAD {eng.device} {time.perf_counter() - t0:.1f}s err={eng.error}")
    for p in sys.argv[1:]:
        audio = load_wav_16k(p)
        for i in range(3):
            r = eng.transcribe(audio, "en")
            print(f"{Path(p).name} run{i}: {r.ms} ms audio={r.audio_s:.2f}s speech={r.speech_s:.2f}s "
                  f"dev={r.device} text={r.text!r} dropped={r.dropped!r}")
    import numpy as np
    sil = np.zeros(16000 * 2, np.float32)
    r = eng.transcribe(sil, "en")
    print(f"silence: text={r.text!r} dropped={r.dropped!r} {r.ms} ms")
    noise = (np.random.default_rng(1).standard_normal(16000 * 2) * 0.002).astype(np.float32)
    r = eng.transcribe(noise, "en")
    print(f"noise: text={r.text!r} dropped={r.dropped!r} {r.ms} ms")


if __name__ == "__main__":
    main()
