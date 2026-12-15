"""The shared "Listen to" device: what music recognition and the live interpreter capture.

Setting: `stt.listen_device` = "loopback:<playback device>" (WASAPI loopback: what plays on it),
"input:<recording device>" (e.g. a virtual mixer's output bus), a bare name (playback devices are
matched first), or None = Automatic: the default playback device, or - when that is silent -
whichever playback device currently carries audio (Virtual mixer / virtual-cable setups often play
somewhere other than the Windows default).

Every capture runs on a worker thread under a hard wall-clock deadline: WASAPI loopback delivers
*no frames at all* while nothing plays, and device open/close can stall in the driver, so the
async side never waits longer than `seconds + grace` and keeps whatever audio arrived.

Hub commands: `listen.devices` / `listen.test` (aliases `music.devices` / `music.test_device`).
"""
from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from typing import Any, Callable

import numpy as np

from ..hub import hub

log = logging.getLogger(__name__)

SAMPLE_RATE = 44100                   # capture rate for level tests / music
SILENCE_RMS = 10 ** (-55 / 20)        # ~ -55 dBFS: nothing audible
CAPTURE_GRACE_S = 4.0                 # device open + COM + close slack on top of the listen time
CHUNK = SAMPLE_RATE // 10             # 100 ms reads, so the stop flag is checked often
MAX_STUCK = 2                         # abandoned (still blocked) capture threads before we refuse
PROBE_S = 1.5                         # per-device listen time when looking for the device with audio
PROBE_GRACE_S = 1.5
TEST_S = 2.0
STREAM_OPEN_TIMEOUT_S = 6.0           # continuous stream (interpreter): device must open within this
STREAM_STOP_TIMEOUT_S = 2.0


# --------------------------------------------------------------------------- level helpers
def to_mono_float(audio, sr: int, out_sr: int = SAMPLE_RATE) -> np.ndarray:
    """float/int audio (n,) or (n, ch) at sr -> float32 mono at out_sr in [-1, 1]."""
    x = np.asarray(audio)
    if x.dtype.kind in "iu":
        info = np.iinfo(x.dtype)
        x = (x.astype(np.float32) - (info.min + info.max + 1) / 2) / (info.max + 1)
    x = x.astype(np.float32, copy=False)
    if x.ndim == 2:
        x = x.mean(axis=1) if x.shape[1] > 1 else x[:, 0]
    x = x.reshape(-1)
    if int(sr) != int(out_sr) and len(x):
        from .audio import resample
        x = resample(x, int(sr), int(out_sr))
    return np.nan_to_num(x, nan=0.0, posinf=1.0, neginf=-1.0)


def rms(x: np.ndarray) -> float:
    x = np.asarray(x, np.float32)
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64)))) if len(x) else 0.0


def dbfs(level: float) -> float | None:
    return round(20 * float(np.log10(level)), 1) if level and level > 0 else None


# --------------------------------------------------------------------------- settings
def effective_device(settings: Any) -> str | None:
    """The configured listen device (None = Automatic)."""
    if settings is None:
        return None
    stt = getattr(settings, "stt", None)
    dev = (getattr(stt, "listen_device", None) or "").strip() if stt is not None else ""
    return dev or None


def _current_settings():
    try:
        return hub.core.settings.s
    except Exception:
        return None


def parse_device(spec: str | None) -> tuple[str, str | None]:
    """Setting value -> (kind, name). "loopback:<playback device>" / "input:<recording device>";
    a bare name is "any" (playback devices are matched first); empty = default loopback."""
    s = (spec or "").strip()
    if not s:
        return "loopback", None
    for kind in ("loopback", "input"):
        if s.lower().startswith(kind + ":"):
            return kind, s[len(kind) + 1:].strip() or None
    return "any", s


# --------------------------------------------------------------------------- capture plumbing
class CaptureJob:
    """Shared state between a capture worker thread and the waiting coroutine."""

    def __init__(self, seconds: float, sr: int = SAMPLE_RATE):
        self.seconds = float(seconds)
        self.stop = threading.Event()
        self.done = threading.Event()
        self.sr = sr
        self.device = ""
        self.kind = ""
        self.error: BaseException | None = None
        self._chunks: list[np.ndarray] = []
        self._n = 0
        self._lock = threading.Lock()

    @property
    def want(self) -> int:
        return int(self.seconds * self.sr)

    @property
    def frames(self) -> int:
        return self._n

    def add(self, x) -> None:
        if self.stop.is_set():
            return
        a = np.asarray(x, np.float32)
        if a.ndim == 2:
            a = a.mean(axis=1) if a.shape[1] > 1 else a[:, 0]
        a = a.reshape(-1)
        if len(a):
            with self._lock:
                self._chunks.append(a.copy())
                self._n += len(a)

    def audio(self) -> np.ndarray:
        with self._lock:
            return np.concatenate(self._chunks) if self._chunks else np.zeros(0, np.float32)


def _com_init() -> bool:
    if sys.platform != "win32":
        return False
    import ctypes
    try:
        # soundcard's first import calls CoInitializeEx itself and treats S_FALSE
        # ("already initialised") as an error, so import it before our own init.
        import soundcard  # noqa: F401
    except Exception:
        pass
    return ctypes.windll.ole32.CoInitializeEx(None, 0) >= 0     # 0 = MTA


def _com_uninit(inited: bool) -> None:
    if inited:
        import ctypes
        ctypes.windll.ole32.CoUninitialize()


def _sc_find(sc, kind: str, name: str | None):
    """soundcard Microphone for (kind, name): exact name, then case-insensitive, then substring."""
    if not name:
        if kind == "input":
            return sc.default_microphone()
        kind, name = "loopback", str(sc.default_speaker().name)
    mics = list(sc.all_microphones(include_loopback=True))
    loops = [m for m in mics if m.isloopback]
    inputs = [m for m in mics if not m.isloopback]
    pool = loops if kind == "loopback" else inputs if kind == "input" else loops + inputs
    want = name.strip().casefold()
    for match in (lambda n: n == name, lambda n: n.casefold() == want, lambda n: want in n.casefold()):
        for m in pool:
            if match(str(m.name)):
                return m
    what = {"loopback": "playback", "input": "recording"}.get(kind, "audio")
    raise LookupError(f"no {what} device named {name!r}")


def list_devices_sync() -> dict:
    """Every playback device (as loopback) and recording device, as soundcard sees them."""
    import warnings
    inited = _com_init()
    try:
        import soundcard as sc
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")

            def name_of(fn):
                try:
                    return str(fn().name)
                except Exception:
                    return None
            dspk, dmic = name_of(sc.default_speaker), name_of(sc.default_microphone)
            devs = []
            for m in sc.all_microphones(include_loopback=True):
                loop, name = bool(m.isloopback), str(m.name)
                kind = "loopback" if loop else "input"
                devs.append({"id": f"{kind}:{name}", "name": name, "kind": kind,
                             "label": f"loopback of {name}" if loop else "input",
                             "default": name == (dspk if loop else dmic)})
        devs.sort(key=lambda d: (d["kind"] != "loopback", not d["default"], d["name"].casefold()))
        return {"devices": devs, "default_playback": dspk, "default_recording": dmic}
    finally:
        _com_uninit(inited)


async def _in_thread(fn, timeout: float, *args):
    """fn(*args) on a daemon thread; raises asyncio.TimeoutError after `timeout` (thread is abandoned)."""
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    def run():
        try:
            res, ok = fn(*args), True
        except BaseException as e:      # noqa: BLE001 - handed to the awaiting coroutine
            res, ok = e, False

        def finish():
            if not fut.done():
                fut.set_result(res) if ok else fut.set_exception(res)
        try:
            loop.call_soon_threadsafe(finish)
        except RuntimeError:            # loop already closed
            pass

    threading.Thread(target=run, name="listen-devices", daemon=True).start()
    return await asyncio.wait_for(fut, timeout)


async def list_devices(timeout: float = 8.0) -> dict:
    return await _in_thread(list_devices_sync, timeout)


def _record_sc(job: CaptureJob, kind: str, name: str | None) -> None:
    """soundcard capture: WASAPI loopback of a playback device, or a recording device (shared
    mode), in 100 ms reads until done/stopped. kind/name as returned by parse_device."""
    import warnings
    inited = _com_init()
    try:
        import soundcard as sc
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            mic = _sc_find(sc, kind, name)
            job.device = str(mic.name)
            job.kind = "loopback" if mic.isloopback else "input"
            soft_end = time.monotonic() + job.seconds + 1.0
            block = max(1, job.sr // 10)
            with mic.recorder(samplerate=job.sr, channels=1, blocksize=block) as r:
                while job.frames < job.want and not job.stop.is_set() and time.monotonic() < soft_end:
                    job.add(r.record(numframes=block))
    finally:
        _com_uninit(inited)


def _record_mic(job: CaptureJob, device: str | None) -> None:
    """Shared-mode microphone (never takes the mic away from the voice service)."""
    from .audio import MicCapture
    cap = MicCapture(device, rate=job.sr, on_chunk=job.add, keep=False)
    cap.start()
    job.device = cap.device_label
    job.kind = "mic"
    try:
        job.stop.wait(job.seconds)
    finally:
        cap.stop()


_stuck: list[threading.Thread] = []


def _alive_stuck() -> int:
    _stuck[:] = [t for t in _stuck if t.is_alive()]
    return len(_stuck)


async def run_capture(worker, seconds: float, *args, grace: float | None = None, track_stuck: bool = True):
    """Run worker(job, *args) on a daemon thread with a hard wall-clock deadline.

    -> (float32 mono samples, sample_rate, device_label, timed_out). Never waits longer than
    seconds + grace; on timeout returns whatever audio arrived (possibly none).
    track_stuck=False (level probes): don't count / refuse because of abandoned threads."""
    if track_stuck and _alive_stuck() >= MAX_STUCK:
        raise RuntimeError("earlier audio captures are still stuck in the audio driver; "
                           "restart Connor if this keeps happening")
    job = CaptureJob(seconds)

    def runner():
        try:
            worker(job, *args)
        except BaseException as e:      # noqa: BLE001 - reported to the caller
            job.error = e
        finally:
            job.done.set()

    t = threading.Thread(target=runner, name="listen-capture", daemon=True)
    t.start()
    g = CAPTURE_GRACE_S if grace is None else grace
    deadline = time.monotonic() + seconds + g
    while not job.done.is_set() and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    timed_out = not job.done.is_set()
    job.stop.set()
    if timed_out:
        await asyncio.sleep(0.2)                      # let a cooperative worker exit
        if t.is_alive() and track_stuck:
            _stuck.append(t)
        log.warning("audio capture hit its %.1fs deadline with %d frames (worker %s)",
                    seconds + g, job.frames, "still blocked" if t.is_alive() else "exited")
    elif job.error is not None and not job.frames:
        raise job.error
    return job.audio(), job.sr, job.device, timed_out


async def capture_audio(ctx, target: tuple[str, str | None], seconds: float):
    """target = ("mic", device|None) | ("loopback"|"input"|"any", name|None).
    -> (samples, sample_rate, device_label, timed_out); hard-deadlined, never hangs.
    ctx: anything with .settings (for the STT microphone), or None."""
    kind, name = target
    if kind == "mic":
        device = name
        if device is None and ctx is not None:
            device = getattr(getattr(ctx, "settings", None) and ctx.settings.stt, "input_device", None)
        return await run_capture(_record_mic, seconds, device)
    return await run_capture(_record_sc, seconds, kind, name)


async def probe_loopbacks(exclude=(), seconds: float = PROBE_S) -> dict[str, float]:
    """RMS level on every playback device's loopback right now: {device name: rms}.
    All devices are captured in parallel, each under its own hard deadline."""
    try:
        devs = (await list_devices()).get("devices") or []
    except Exception as e:
        log.warning("listen: listing devices for the probe failed: %s: %s", type(e).__name__, e)
        return {}
    skip = {str(x) for x in exclude if x}
    names = [d["name"] for d in devs if d.get("kind") == "loopback" and d["name"] not in skip]

    async def one(name):
        try:
            audio, sr, _, _ = await run_capture(_record_sc, seconds, "loopback", name,
                                                grace=PROBE_GRACE_S, track_stuck=False)
            return name, rms(to_mono_float(audio, sr))
        except Exception as e:
            log.debug("listen probe %s failed: %s", name, e)
            return name, None

    res = await asyncio.gather(*(one(n) for n in names))
    levels = {n: r for n, r in res if r is not None}
    log.info("listen probe: %s", ", ".join(f"{n}={dbfs(r)}" for n, r in levels.items()) or "no devices")
    return levels


def active_devices(levels: dict[str, float]) -> list[tuple[str, float]]:
    """Devices above the silence floor, loudest first."""
    return sorted(((n, r) for n, r in levels.items() if r >= SILENCE_RMS), key=lambda t: -t[1])


async def auto_pick(seconds: float = PROBE_S) -> tuple[tuple[str, str | None], list[tuple[str, float]]]:
    """Automatic mode: the playback device that carries audio right now (loudest), else the
    default playback device. -> (target, active devices loudest first)."""
    act = active_devices(await probe_loopbacks(seconds=seconds))
    if act:
        return ("loopback", act[0][0]), act
    return ("loopback", None), []


async def resolve_target(settings: Any = None, probe: bool = True):
    """The capture target for the shared listen device. -> (target, auto, active)."""
    spec = effective_device(settings if settings is not None else _current_settings())
    if spec:
        return parse_device(spec), False, []
    if not probe:
        return ("loopback", None), True, []
    target, act = await auto_pick()
    return target, True, act


# --------------------------------------------------------------------------- continuous stream
class DeviceStream:
    """Continuous capture of a listen-device target for the live interpreter (16 kHz mono).

    start() blocks until the device is open or STREAM_OPEN_TIMEOUT_S passes (then raises);
    stop() never blocks longer than STREAM_STOP_TIMEOUT_S (a thread stuck in the driver -
    e.g. loopback with nothing playing - is abandoned; it's a daemon and exits on the next read)."""

    def __init__(self, target: tuple[str, str | None], on_chunk: Callable[[np.ndarray], None],
                 rate: int = 16000):
        self.target = target
        self.on_chunk = on_chunk
        self.rate = rate
        self.device_label = ""
        self.kind = ""
        self.error: str | None = None
        self._stop = threading.Event()
        self._opened = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        _, name = self.target
        self._thread = threading.Thread(target=self._run, name="listen-stream", daemon=True)
        self._thread.start()
        if not self._opened.wait(STREAM_OPEN_TIMEOUT_S):
            self._stop.set()
            raise TimeoutError(f"audio device {name or 'default output'!r} did not open within "
                               f"{STREAM_OPEN_TIMEOUT_S:.0f}s")
        if self.error:
            raise RuntimeError(self.error)

    def _run(self) -> None:
        import warnings
        inited = _com_init()
        try:
            import soundcard as sc
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                kind, name = self.target
                dev = _sc_find(sc, kind, name)
                self.device_label = str(dev.name)
                self.kind = "loopback" if dev.isloopback else "input"
                block = self.rate // 10
                with dev.recorder(samplerate=self.rate, channels=1, blocksize=block) as r:
                    self._opened.set()
                    while not self._stop.is_set():
                        d = r.record(numframes=block)              # 100 ms
                        if self._stop.is_set():
                            break
                        self.on_chunk(np.asarray(d, np.float32).reshape(-1))
        except Exception as e:
            self.error = f"capture from {self.target[1] or 'default output'!r} failed: {type(e).__name__}: {e}"
            log.error(self.error)
        finally:
            self._opened.set()
            _com_uninit(inited)

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=STREAM_STOP_TIMEOUT_S)
            if t.is_alive():
                log.warning("listen stream thread still blocked in the driver; abandoned")


# --------------------------------------------------------------------------- level test
async def test_device(spec: str | None, seconds: float = TEST_S, ctx=None) -> dict:
    """Short level capture of a device ("" = automatic / default playback). When it's silent,
    also reports which playback devices currently have audio (`active`)."""
    spec = (spec or "").strip()
    try:
        secs = max(0.5, min(5.0, float(seconds or TEST_S)))
    except (TypeError, ValueError):
        secs = TEST_S
    target = parse_device(spec)
    try:
        audio, sr, device, timed_out = await capture_audio(ctx, target, secs)
    except Exception as e:
        return {"ok": False, "device": spec or None, "error": f"{type(e).__name__}: {e}"}
    x = to_mono_float(audio, sr)
    level = rms(x)
    hearing = level >= SILENCE_RMS
    out = {"ok": True, "device": device, "rms": round(level, 6), "dbfs": dbfs(level),
           "seconds": round(len(x) / SAMPLE_RATE, 2), "timed_out": timed_out, "hearing": hearing,
           "status": "audio" if hearing else ("silent" if len(x) else "no_audio")}
    if not hearing:
        out["active"] = [{"id": f"loopback:{n}", "name": n, "dbfs": dbfs(r)}
                         for n, r in active_devices(await probe_loopbacks(exclude=[device]))]
    return out


# --------------------------------------------------------------------------- hub commands (UI)
@hub.command("listen.devices")
async def _cmd_devices(data, client=None):
    """-> {devices:[{id, name, kind:"loopback"|"input", label, default}], default_playback,
    default_recording, selected}"""
    try:
        res = dict(await list_devices())
    except asyncio.TimeoutError:
        res = {"devices": [], "error": "listing audio devices timed out"}
    except Exception as e:
        res = {"devices": [], "error": f"{type(e).__name__}: {e}"}
    res["selected"] = effective_device(_current_settings())
    return res


@hub.command("listen.test")
async def _cmd_test(data, client=None):
    """{device?: id ("" = automatic / default playback), seconds?} -> level of a short capture."""
    data = data or {}
    return await test_device(data.get("device"), data.get("seconds") or TEST_S)


# deprecated aliases (older UI builds)
hub.handlers.setdefault("music.devices", _cmd_devices)
hub.handlers.setdefault("music.test_device", _cmd_test)
