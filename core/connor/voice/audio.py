"""Audio devices, resampling and microphone capture.

Devices are listed from the WASAPI host API (full names, the real Windows
devices) with MME as a fallback. Capture is float32 mono 16 kHz.
"""
from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

import numpy as np

log = logging.getLogger(__name__)

STT_RATE = 16000

# ---------------------------------------------------------------- audio thread
# PortAudio's WASAPI backend fails to start streams ("Unanticipated host error",
# misleadingly reported as WDM-KS) from threads without COM initialised. All
# PortAudio calls (device queries, stream open/start/stop/close) therefore run
# on one dedicated thread that initialises COM itself — the asyncio thread's COM
# apartment (used by comtypes/winrt elsewhere) is never touched.
_AUDIO_PREFIX = "connor-audio"
_audio_ex: ThreadPoolExecutor | None = None
_audio_ex_lock = threading.Lock()
_open_streams = 0


def _audio_thread_init() -> None:
    if sys.platform == "win32":
        ctypes.windll.ole32.CoInitializeEx(None, 0)   # MTA; S_FALSE/changed-mode are fine


def audio_call(fn, *args, **kw):
    """Run fn on the audio thread and return its result (direct call if already there)."""
    global _audio_ex
    if threading.current_thread().name.startswith(_AUDIO_PREFIX):
        return fn(*args, **kw)
    with _audio_ex_lock:
        if _audio_ex is None:
            _audio_ex = ThreadPoolExecutor(1, thread_name_prefix=_AUDIO_PREFIX,
                                           initializer=_audio_thread_init)
    return _audio_ex.submit(fn, *args, **kw).result()


def stream_opened() -> None:
    global _open_streams
    _open_streams += 1


def stream_closed() -> None:
    global _open_streams
    _open_streams = max(0, _open_streams - 1)


# ---------------------------------------------------------------- resampling
def _lowpass_taps(cutoff: float, ntaps: int = 63) -> np.ndarray:
    """Windowed-sinc lowpass. cutoff is a fraction of the sample rate (0..0.5)."""
    n = np.arange(ntaps) - (ntaps - 1) / 2
    h = 2 * cutoff * np.sinc(2 * cutoff * n) * np.blackman(ntaps)
    return (h / h.sum()).astype(np.float32)


class StatefulResampler:
    """Streaming float32 mono resampler: FIR anti-alias (when downsampling) +
    linear interpolation. State is carried across `process` calls so chunked
    input gives click-free output."""

    def __init__(self, sr_in: int, sr_out: int):
        self.sr_in, self.sr_out = int(sr_in), int(sr_out)
        self.step = self.sr_in / self.sr_out
        self.taps = _lowpass_taps(0.45 * self.sr_out / self.sr_in) if self.sr_out < self.sr_in else None
        self._hist = np.zeros(0 if self.taps is None else len(self.taps) - 1, np.float32)
        self._tail = np.zeros(0, np.float32)
        self._t = 0.0

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float32).reshape(-1)
        if self.sr_in == self.sr_out:
            return x
        if self.taps is not None:
            buf = np.concatenate([self._hist, x])
            if len(buf) < len(self.taps):
                self._hist = buf
                return np.zeros(0, np.float32)
            filt = np.convolve(buf, self.taps, mode="valid").astype(np.float32)
            self._hist = buf[-(len(self.taps) - 1):]
            x = filt
        y = np.concatenate([self._tail, x])
        if len(y) < 2:
            self._tail = y
            return np.zeros(0, np.float32)
        last = len(y) - 1
        n = int(np.floor((last - self._t) / self.step)) + 1 if self._t < last else 0
        if n <= 0:
            self._t -= len(y) - 1
            self._tail = y[-1:]
            return np.zeros(0, np.float32)
        t = self._t + self.step * np.arange(n)
        i = np.floor(t).astype(np.int64)
        i = np.minimum(i, last - 1)
        frac = (t - i).astype(np.float32)
        out = y[i] * (1 - frac) + y[i + 1] * frac
        self._t = float(t[-1] + self.step - last)
        self._tail = y[-1:]
        return out.astype(np.float32)


def resample(x: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    if int(sr_in) == int(sr_out):
        return np.asarray(x, dtype=np.float32).reshape(-1)
    r = StatefulResampler(sr_in, sr_out)
    # pad so the FIR delay doesn't eat the end
    pad = 0 if r.taps is None else len(r.taps) // 2
    out = r.process(np.concatenate([np.asarray(x, np.float32).reshape(-1), np.zeros(pad + 2, np.float32)]))
    want = int(round(len(x) * sr_out / sr_in))
    if r.taps is not None:
        out = out[int(round((len(r.taps) // 2) * sr_out / sr_in)):]
    return out[:want]


# ---------------------------------------------------------------- devices
def _sd():
    import sounddevice as sd
    return sd


def _preferred_hostapi() -> int | None:
    sd = _sd()
    apis = sd.query_hostapis()
    for want in ("Windows WASAPI", "MME"):
        for i, h in enumerate(apis):
            if h["name"] == want:
                return i
    return None


def list_devices() -> dict:
    """{inputs:[{name, default, index, channels, samplerate, hostapi}], outputs:[...]}"""
    return audio_call(_list_devices)


def open_stream_count() -> int:
    return _open_streams


def reinit_portaudio() -> bool:
    """Re-scan audio devices: PortAudio keeps the device list it saw at init, so newly plugged
    devices only appear after terminate+initialize. That would kill open streams, so it only
    runs when none is open (callers close/reopen theirs). -> done?"""
    def run() -> bool:
        if _open_streams:
            return False
        sd = _sd()
        try:
            sd._terminate()
            sd._initialize()
            return True
        except Exception:
            log.exception("PortAudio re-init failed")
            return False
    return audio_call(run)


def endpoint_signature() -> tuple:
    """Cheap fingerprint of the Windows audio endpoints (names of capture + render devices,
    straight from WASAPI via `soundcard`, which does not cache) - to notice plugged/unplugged
    devices without touching PortAudio or open streams. () when unavailable."""
    import warnings
    if sys.platform != "win32":
        return ()
    inited = False
    try:
        try:
            import soundcard as sc       # its first import initialises COM itself
        except Exception:
            return ()
        inited = ctypes.windll.ole32.CoInitializeEx(None, 0) >= 0
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            mics = sorted(str(m.name) for m in sc.all_microphones(include_loopback=False))
            spk = sorted(str(s.name) for s in sc.all_speakers())
        return tuple(mics), tuple(spk)
    except Exception as e:
        log.debug("endpoint signature unavailable: %s", e)
        return ()
    finally:
        if inited:
            ctypes.windll.ole32.CoUninitialize()


def _list_devices() -> dict:
    sd = _sd()
    if _open_streams == 0:      # re-scan for hot-plugged devices (would kill open streams)
        try:
            sd._terminate()
            sd._initialize()
        except Exception:
            log.exception("PortAudio re-init failed")
    apis = sd.query_hostapis()
    hi = _preferred_hostapi()
    devs = sd.query_devices()
    out: dict[str, list] = {"inputs": [], "outputs": []}
    if hi is None:
        return out
    api = apis[hi]
    seen: set[tuple[str, str]] = set()
    for d in devs:
        if d["hostapi"] != hi or not d["name"].strip():
            continue
        for kind, chkey, defkey in (("inputs", "max_input_channels", "default_input_device"),
                                    ("outputs", "max_output_channels", "default_output_device")):
            if d[chkey] <= 0 or (kind, d["name"]) in seen:
                continue
            seen.add((kind, d["name"]))
            out[kind].append({
                "name": d["name"], "default": d["index"] == api[defkey], "index": d["index"],
                "channels": d[chkey], "samplerate": d["default_samplerate"], "hostapi": api["name"],
            })
    for k in out:
        out[k].sort(key=lambda e: (not e["default"], e["name"].lower()))
    return out


def find_device(name: str | None, kind: str) -> int | None:
    """Device index for `name` (exact, then case-insensitive prefix/substring),
    preferring WASAPI. None -> the preferred host API's default device."""
    return audio_call(_find_device, name, kind)


def _find_device(name: str | None, kind: str) -> int | None:
    sd = _sd()
    hi = _preferred_hostapi()
    chkey = "max_input_channels" if kind == "input" else "max_output_channels"
    devs = [d for d in sd.query_devices() if d[chkey] > 0]
    if name:
        order = sorted(devs, key=lambda d: d["hostapi"] != hi)
        lname = name.lower()
        for test in (lambda d: d["name"] == name,
                     lambda d: d["name"].lower() == lname,
                     lambda d: d["name"].lower().startswith(lname) or lname.startswith(d["name"].lower()),
                     lambda d: lname in d["name"].lower()):
            for d in order:
                if test(d):
                    return d["index"]
        log.warning("audio %s device %r not found - using default", kind, name)
    if hi is not None:
        idx = sd.query_hostapis()[hi]["default_input_device" if kind == "input" else "default_output_device"]
        if idx is not None and idx >= 0:
            return idx
    return None


def wasapi_settings(dev_index: int | None):
    """auto_convert lets Windows do sample-rate/channel conversion in shared mode."""
    sd = _sd()
    if dev_index is None:
        return None
    try:
        api = sd.query_hostapis()[sd.query_devices(dev_index)["hostapi"]]["name"]
        if api == "Windows WASAPI":
            return sd.WasapiSettings(auto_convert=True)
    except Exception:
        pass
    return None


# ---------------------------------------------------------------- capture
class MicCapture:
    """Records the microphone into memory as float32 mono 16 kHz.

    on_chunk(np.ndarray) is called from the audio thread with each converted
    block (used to feed Azure push streams)."""

    def __init__(self, device_name: str | None = None, rate: int = STT_RATE,
                 on_chunk: Callable[[np.ndarray], None] | None = None,
                 max_seconds: float = 60.0, on_limit: Callable[[], None] | None = None,
                 keep: bool = True):
        self.keep = keep                 # False: only stream to on_chunk (continuous mode)
        self.device_name = device_name
        self.rate = rate
        self.on_chunk = on_chunk
        self.max_samples = int(max_seconds * rate)
        self.on_limit = on_limit
        self._chunks: list[np.ndarray] = []
        self._n = 0
        self._lock = threading.Lock()
        self._stream = None
        self._resampler: StatefulResampler | None = None
        self._limited = False
        self.device_label = ""
        self.started_at = 0.0
        self.peak = 0.0

    @property
    def seconds(self) -> float:
        return self._n / self.rate

    def recent(self, seconds: float) -> np.ndarray:
        """The newest `seconds` recorded so far, a copy. Thread-safe."""
        want = int(seconds * self.rate)
        got: list[np.ndarray] = []
        with self._lock:
            n = 0
            for c in reversed(self._chunks):
                got.append(c)
                n += len(c)
                if n >= want:
                    break
        return np.concatenate(got[::-1])[-want:] if got else np.zeros(0, np.float32)

    def _callback(self, indata, frames, time_info, status):  # audio thread
        x = indata.mean(axis=1) if indata.shape[1] > 1 else indata[:, 0]
        if self._resampler is not None:
            x = self._resampler.process(x)
        else:
            x = x.astype(np.float32, copy=True)
        if not len(x):
            return
        if not self.keep:
            if self.on_chunk:
                try:
                    self.on_chunk(x)
                except Exception:
                    log.exception("on_chunk failed")
            return
        with self._lock:
            if self._n >= self.max_samples:
                if not self._limited:
                    self._limited = True
                    if self.on_limit:
                        try:
                            self.on_limit()
                        except Exception:
                            log.exception("on_limit failed")
                return
            self._chunks.append(x)
            self._n += len(x)
        self.peak = max(self.peak, float(np.abs(x).max()))
        if self.on_chunk:
            try:
                self.on_chunk(x)
            except Exception:
                log.exception("on_chunk failed")

    def start(self) -> None:
        audio_call(self._start)

    def _start(self) -> None:
        sd = _sd()
        idx = find_device(self.device_name, "input")
        info = sd.query_devices(idx) if idx is not None else sd.query_devices(kind="input")
        self.device_label = info["name"]
        errors = []
        # 1) native 16 kHz mono with Windows-side conversion  2) device rate + our resampler
        native = int(info["default_samplerate"])
        plans = [(self.rate, 1, wasapi_settings(idx)),
                 (native, 1, None),
                 (native, min(2, info["max_input_channels"]), None)]
        for sr, ch, extra in plans:
            try:
                st = sd.InputStream(device=idx, samplerate=sr, channels=ch, dtype="float32",
                                    blocksize=int(sr * 0.02), latency="low",
                                    extra_settings=extra, callback=self._callback)
                self._resampler = StatefulResampler(sr, self.rate) if sr != self.rate else None
                try:
                    st.start()
                except Exception:
                    st.close()
                    raise
                stream_opened()
                self._stream = st
                self.started_at = time.perf_counter()
                log.debug("mic open: %s @ %d Hz x%d", self.device_label, sr, ch)
                return
            except Exception as e:
                errors.append(f"{sr}Hz/{ch}ch: {e}")
        raise RuntimeError(f"cannot open microphone {self.device_label!r}: " + "; ".join(errors))

    def stop(self) -> np.ndarray:
        st, self._stream = self._stream, None
        if st is not None:
            def close():
                try:
                    st.stop()
                    st.close()
                except Exception:
                    log.exception("closing mic stream")
                finally:
                    stream_closed()
            audio_call(close)
        with self._lock:
            audio = np.concatenate(self._chunks) if self._chunks else np.zeros(0, np.float32)
            self._chunks = []
        return audio

    @property
    def active(self) -> bool:
        return self._stream is not None
