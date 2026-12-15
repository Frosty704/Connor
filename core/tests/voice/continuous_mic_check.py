"""Manual check: run the continuous listener on the real default mic for ~2 s.

    core\\.venv\\Scripts\\python core\\tests\\voice\\continuous_mic_check.py
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from connor.config import Settings  # noqa: E402
from connor.voice.audio import MicCapture  # noqa: E402
from connor.voice.continuous import ContinuousListener, ListenerCallbacks  # noqa: E402

events = []
cbs = ListenerCallbacks(on_hearing=lambda h: events.append(("hearing", h)),
                        on_utterance=lambda u: events.append(("utt", u.segment.speech_ms)),
                        on_discard=lambda r: events.append(("discard", r)),
                        on_error=lambda m: events.append(("error", m)))
lst = ContinuousListener(Settings().stt, cbs,
                         mic_factory=lambda feed: MicCapture(None, on_chunk=feed, max_seconds=1e9, keep=False))
t0 = time.perf_counter()
lst.start()
time.sleep(2.0)
lst.stop()
print(f"mic={lst.mic or 'closed'} windows={lst.windows} ({lst.windows * 0.032:.2f}s audio in "
      f"{time.perf_counter() - t0:.2f}s) events={events}")
