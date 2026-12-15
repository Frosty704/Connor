"""Manual live check: stream the SAPI test WAV through the Azure STT session in
real-time-ish chunks, like push-to-talk does. Needs Azure keys in Credential Manager.

    core\\.venv\\Scripts\\python core\\tests\\voice\\azure_stt_check.py
"""
import sys
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from connor import paths  # noqa: E402
from connor.voice.stt_azure import AzureSTTSession  # noqa: E402

wav_path = paths.DATA / "cache" / "voice_test" / "sapi1.wav"
with wave.open(str(wav_path)) as w:
    sr = w.getframerate()
    raw = w.readframes(w.getnframes())
audio = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
if sr != 16000:
    idx = np.linspace(0, len(audio) - 1, int(len(audio) * 16000 / sr))
    audio = np.interp(idx, np.arange(len(audio)), audio).astype(np.float32)

partials = []
sess = AzureSTTSession("en-US", on_partial=lambda t: partials.append(t))
sess.start()
chunk = 1600  # 100 ms
for i in range(0, len(audio), chunk):
    sess.push(audio[i:i + chunk])
    time.sleep(0.1)
t0 = time.perf_counter()
text = sess.finish()
print(f"final ({(time.perf_counter()-t0)*1000:.0f} ms after release): {text!r}")
print(f"{len(partials)} partials, last: {partials[-1] if partials else None!r}")
