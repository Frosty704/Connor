"""Manual check: stream-decode an MP3 in small chunks and compare with a one-shot decode.

    core\\.venv\\Scripts\\python.exe core\\tests\\voice\\mp3_check.py some.mp3
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import miniaudio  # noqa: E402
import numpy as np  # noqa: E402

from connor.voice.tts_elevenlabs import Mp3StreamDecoder  # noqa: E402


async def main(path: str) -> None:
    data = Path(path).read_bytes()[:400_000]        # ~25 s at 128 kbps
    loop = asyncio.get_running_loop()
    dec = Mp3StreamDecoder(loop, 44100)
    t0 = time.perf_counter()
    first = None
    chunks = []

    async def feed():
        for i in range(0, len(data), 8192):
            dec.feed(data[i:i + 8192])
            await asyncio.sleep(0.002)
        dec.end()
    ft = asyncio.create_task(feed())
    while True:
        item = await dec.out.get()
        if item is None:
            break
        if isinstance(item, Exception):
            raise item
        if first is None:
            first = time.perf_counter() - t0
        chunks.append(item)
    await ft
    streamed = np.frombuffer(b"".join(chunks), "<i2")
    whole = miniaudio.decode(data, output_format=miniaudio.SampleFormat.SIGNED16, nchannels=1, sample_rate=44100)
    ref = np.frombuffer(whole.samples.tobytes(), "<i2")
    n = min(len(ref), len(streamed))
    diff = np.abs(ref[:n].astype(int) - streamed[:n].astype(int)).max() if n else -1
    best = min(range(0, 4000, 1), key=lambda k: np.abs(ref[20000:60000].astype(int)
                                                       - streamed[20000 + k:60000 + k].astype(int)).mean()
               if len(streamed) > 64000 else 0)
    d2 = np.abs(ref[20000:60000].astype(int) - streamed[20000 + best:60000 + best].astype(int)).max()
    print(f"best lag {best} samples, max diff at that lag {d2}")
    print(f"first PCM after {first * 1000:.0f} ms; streamed {len(streamed) / 44100:.2f}s vs whole "
          f"{len(ref) / 44100:.2f}s; max sample diff {diff}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
