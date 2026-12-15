"""GPT-SoVITS v2Pro character voices: free, on this PC, NVIDIA GPU only. The engine is the integrated package's api_v2.py.

* Optional (gptsovits_install.py puts the package in tools\\gpt-sovits\\, or the Voice tab points at an install that
  exists). Nothing starts until GPT-SoVITS is the chosen voice, the talk key is pressed or a reply opens
  (warm()). Not installed, no voice chosen, no NVIDIA card, still loading, blocked in VR, or failed: available() is
  False and the speech engine uses the next voice in its fallback order (speech.py FALLBACKS: Pocket first), with
  no notice. So the first reply after a quiet spell is spoken by the fallback while this loads.
* The server is api_v2.py, a child process in a kill-on-close job object (it ends with Connor even after a crash), on
  127.0.0.1 and a free port, started as `runtime\\python.exe -I -X utf8 api_v2.py -a 127.0.0.1`. Never webui.py, never a
  share link, never /control (its exit and restart). The loopback port has no key (api_v2 has none): any program on
  this PC can reach it while it runs, so it runs only while it is wanted.
* Nothing is written into the install, which may be one Connor was only pointed at: the config, the child's temp
  files and its cache are in data\\cache\\gptsovits\\, bytecode is switched off (-B), and what the server prints is kept
  as a short tail in memory and goes to Connor's log only when it fails.
* Threads: OMP/MKL/OpenBLAS get 4, the process is limited to 4 logical cores (spread over distinct physical cores
  where the PC has them) and runs below normal priority. A GPU card with the package at full tilt used about 11 cores
  in bursts before this cap.
* One voice per server load; changing voice is two GETs (set_gpt_weights, set_sovits_weights) with the voice
  package's files. The speaking itself is POST /tts with streaming_mode 2: a WAV header, then raw PCM16 at 32 kHz.
  Text goes through gsv_text.normalise first (times and numbers as words, short sentences), one request per piece.
* Cancelling (the user talks over it) closes the HTTP connection; api_v2's streaming response notices and the server
  goes quiet within about 0.2 s (measured with scripts/dev/gsv_check.py: 0.15 to 0.22 s in 8 of 9 cancels, 1.75 s once). A request
  that follows at once overlaps the tail of the cancelled one on the server: it still speaks correctly in 10 of 10
  tries, with its first audio about a second late (1.0 to 1.8 s, against 0.5 to 0.9 s), so nothing waits for it.
* VR: while SteamVR is connected and tts.gptsovits_in_vr is off, it counts as unavailable and its server is stopped,
  so the video memory (about 1.9 GB) goes back and the Pocket voice speaks. In VR is on by default.
* Idle: the server stops after IDLE_STOP_S (10 minutes) without speech. A crash is tried again after RETRY_S (5 minutes).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import AsyncIterator, Callable

import aiohttp

from .. import paths, winproc
from . import gptsovits_install, gsv_text, voicepack
from .tts_base import TTSError, TTSOptions, TTSProvider

log = logging.getLogger(__name__)

SAMPLE_RATE = 32000                    # v2Pro's output; the stream's own WAV header is what is used
IDLE_STOP_S = 600.0
RETRY_S = 300.0
THREADS = 4
LOAD_TIMEOUT_S = 180.0                 # run 1 and 2: 13 to 18 s
SWITCH_TIMEOUT_S = 120.0
READ_TIMEOUT_S = 60.0
PIECE_GAP_S = 0.25                     # silence between two pieces of one sentence (GPT-SoVITS puts 0.3 s between its own)
STOP_WAIT_S = 5.0
HEALTH_EVERY_S = 0.2
NOT_INSTALLED = "GPT-SoVITS isn't installed. Install it in the Voice tab, or point Connor at an install."
NO_GPU = "GPT-SoVITS needs an NVIDIA graphics card, and Connor can't find one."
NO_VOICE = "No GPT-SoVITS voice is chosen."
LOADING = "GPT-SoVITS is loading, which takes about 15 seconds."
IN_VR = "GPT-SoVITS is switched off while SteamVR is connected (Voice tab, In VR)."
STANDBY = "GPT-SoVITS starts when it is chosen or when you start to talk."
WORK = "gptsovits"                     # data\cache\<this>


# --------------------------------------------------------------------------- the child process
def pick_cores(allowed: list[int], n: int = THREADS) -> list[int]:
    """`n` of the logical cores in `allowed`, spread out: on a PC where two logical cores share a physical one they sit
    side by side, so every other one lands on different physical cores. Fewer than `n` available: all of them."""
    allowed = sorted(allowed)
    if len(allowed) <= n:
        return allowed
    step = max(1, len(allowed) // n)
    return allowed[::step][:n]


def child_env(package: Path, work: Path, threads: int = THREADS) -> dict[str, str]:
    """The server's environment: its own runtime first on PATH, UTF-8, the thread cap, and every cache and temp folder
    in Connor's data folder (never in the install). Connor's own variables and credentials are left out."""
    tmp = work / "tmp"
    runtime = Path(package) / "runtime"
    n = str(threads)
    return winproc.child_env({
        "PATH": str(runtime) + os.pathsep + os.environ.get("PATH", ""),
        "PYTHONIOENCODING": "utf-8",
        "OMP_NUM_THREADS": n, "MKL_NUM_THREADS": n, "OPENBLAS_NUM_THREADS": n, "NUMEXPR_NUM_THREADS": n,
        "TEMP": str(tmp), "TMP": str(tmp), "TMPDIR": str(tmp),
        "HF_HOME": str(work / "hf"), "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
        "MODELSCOPE_CACHE": str(work / "modelscope"), "XDG_CACHE_HOME": str(work / "cache"),
        "NUMBA_CACHE_DIR": str(work / "numba"), "MPLCONFIGDIR": str(work / "mpl"),
        "GRADIO_ANALYTICS_ENABLED": "False", "GRADIO_TEMP_DIR": str(tmp)})


def config_text(package: Path, gpt: Path | None, sovits: Path | None) -> str:
    """tts_infer.yaml: one `custom` section, on the GPU in half precision, v2Pro. The weights are the voice's (absolute
    paths into its package folder), or the package's own pretrained ones until a voice is chosen. api_v2 reads paths
    relative to its working folder, which is the package, so the package's own files are named relative to it."""
    def q(p: str) -> str:
        return json.dumps(p)            # a JSON string is a YAML double-quoted scalar
    lines = ["custom:",
             "  bert_base_path: GPT_SoVITS/pretrained_models/chinese-roberta-wwm-ext-large",
             "  cnhuhbert_base_path: GPT_SoVITS/pretrained_models/chinese-hubert-base",
             "  device: cuda",
             "  is_half: true",
             f"  t2s_weights_path: {q(str(gpt) if gpt else 'GPT_SoVITS/pretrained_models/s1v3.ckpt')}",
             f"  version: {gptsovits_install.VERSION}",
             f"  vits_weights_path: {q(str(sovits) if sovits else 'GPT_SoVITS/pretrained_models/v2Pro/s2Gv2Pro.pth')}"]
    return "\n".join(lines) + "\n"


class GsvServer:
    """One api_v2.py process. Blocking calls; any thread. Takes no part in what is spoken."""

    def __init__(self, package: Path, config: Path, work: Path, threads: int = THREADS) -> None:
        self.package, self.config, self.work, self.threads = Path(package), Path(config), Path(work), threads
        self.proc: subprocess.Popen | None = None
        self.job: winproc.Job | None = None
        self.port = 0
        self.tail: deque[str] = deque(maxlen=25)
        # no proxy: the system's proxy settings must not see, or break, a call to 127.0.0.1
        self._http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def argv(self) -> list[str]:
        return [str(self.package / "runtime" / "python.exe"), "-I", "-B", "-X", "utf8", "api_v2.py",
                "-a", "127.0.0.1", "-p", str(self.port), "-c", str(self.config)]

    def start(self, cancelled: threading.Event, timeout: float = LOAD_TIMEOUT_S) -> None:
        """Launch and wait until it answers. Raises RuntimeError with a sentence for the user."""
        (self.work / "tmp").mkdir(parents=True, exist_ok=True)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        job = winproc.Job()
        try:
            proc = winproc.spawn(self.argv(), env=child_env(self.package, self.work, self.threads), cwd=self.package, job=job,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except (OSError, ValueError) as e:
            job.close()
            log.warning("gpt-sovits didn't start: %s", e)
            raise RuntimeError("GPT-SoVITS couldn't start.") from None
        self.proc, self.job = proc, job
        self._limit(proc.pid)
        threading.Thread(target=self._drain, args=(proc,), daemon=True, name="gptsovits-out").start()
        log.info("gpt-sovits started (pid %s, port %s)", proc.pid, self.port)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancelled.is_set():
                self.stop()
                raise RuntimeError("Starting GPT-SoVITS was cancelled.")
            if proc.poll() is not None:
                log.warning("gpt-sovits exited with code %s: %s", proc.returncode, " | ".join(self.tail))
                self.stop()
                raise RuntimeError("GPT-SoVITS stopped while it was loading. The graphics card may be out of memory.")
            if self._ready():
                return
            cancelled.wait(HEALTH_EVERY_S)
        log.warning("gpt-sovits took too long to load: %s", " | ".join(self.tail))
        self.stop()
        raise RuntimeError("GPT-SoVITS took too long to load.")

    def _limit(self, pid: int) -> None:
        """At most `threads` logical cores and below normal priority, for the process and what it starts."""
        try:
            import psutil
            p = psutil.Process(pid)
            allowed = p.cpu_affinity()
            cores = pick_cores(allowed, self.threads)
            if cores != sorted(allowed):
                p.cpu_affinity(cores)
            p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        except Exception as e:                                    # an unlimited server is still a working one
            log.warning("couldn't limit gpt-sovits to %s cores: %s", self.threads, type(e).__name__)

    def stop(self) -> None:
        """Kill it now, which gives the video memory back. Closing the job ends it even if the kill fails."""
        proc, self.proc = self.proc, None
        job, self.job = self.job, None
        try:
            if proc is not None and proc.poll() is None:
                proc.kill()
                try:
                    proc.wait(STOP_WAIT_S)
                except subprocess.TimeoutExpired:
                    log.warning("gpt-sovits (pid %s) didn't exit in time", proc.pid)
        except OSError as e:
            log.warning("stopping gpt-sovits: %s", e)
        finally:
            if job is not None:
                job.close()
            if proc is not None:
                log.info("gpt-sovits stopped (pid %s)", proc.pid)

    def _drain(self, proc: subprocess.Popen) -> None:
        """An unread pipe would stall the server once it fills. The tail reaches the log only when it fails: what
        the server prints can include the text being spoken."""
        try:
            for raw in iter(proc.stdout.readline, b""):          # type: ignore[union-attr]
                self.tail.append(raw.decode("utf-8", "replace").rstrip()[:300])
        except (OSError, ValueError):
            pass

    def _ready(self) -> bool:
        try:
            with self._http.open(f"{self.base}/openapi.json", timeout=2) as r:
                return r.status == 200
        except (urllib.error.URLError, OSError, ValueError):
            return False


# --------------------------------------------------------------------------- the provider
def _silence(seconds: float, rate: int) -> bytes:
    return b"\x00\x00" * int(rate * seconds)


class GptSovitsTTS(TTSProvider):
    name = "gptsovits"
    sample_rate = SAMPLE_RATE

    def __init__(self, *, folder: Callable[[], str] = lambda: "", chosen: Callable[[], bool] = lambda: False,
                 chosen_voice: Callable[[], str] = lambda: "", in_vr_allowed: Callable[[], bool] = lambda: True,
                 vr_connected: Callable[[], bool] = lambda: False, work: Path | None = None,
                 get_voice: Callable[[str], "voicepack.VoicePack | None"] | None = None,
                 list_packs: Callable[[], "list[voicepack.VoicePack]"] | None = None,
                 make_server: Callable[..., GsvServer] = GsvServer, gpu: Callable[[], dict | None] | None = None,
                 idle_s: float = IDLE_STOP_S, retry_s: float = RETRY_S, clock: Callable[[], float] = time.monotonic,
                 on_change: Callable[[], None] | None = None):
        self._on_change = on_change                          # it loaded, stopped or failed: the Voice tab and who speaks follow
        self._folder, self._chosen, self._chosen_voice = folder, chosen, chosen_voice
        self._in_vr_allowed, self._vr_connected = in_vr_allowed, vr_connected
        self._work = Path(work) if work else None
        self._get_voice = get_voice or voicepack.get
        self._list_packs = list_packs or voicepack.scan
        self._make = make_server
        self._gpu = gpu or gptsovits_install.gpu_info
        self._idle_s, self._retry_s, self._now = idle_s, retry_s, clock
        self._srv: GsvServer | None = None
        self._starting: asyncio.Task | None = None
        self._cancel = threading.Event()                     # an unload is waiting on a load
        self._pool_: ThreadPoolExecutor | None = None
        self._session: aiohttp.ClientSession | None = None
        self._lock: asyncio.Lock | None = None
        self._error = ""
        self._retry_at = 0.0
        self._voice = ""                                     # the id whose weights the server holds
        self._sig: tuple = ()
        self._last = 0.0                                     # when it last spoke or was last wanted
        self._busy = 0                                       # requests under way
        self._stopped_for_vr = False
        self.last_switch_s: float | None = None              # what the last change of voice took (dev check, logs)

    # ------------------------------------------------------------------ where things are
    def folder(self) -> Path:
        f = str(self._folder() or "").strip()
        return Path(f) if f else gptsovits_install.own_dir()

    def work_dir(self) -> Path:
        return self._work or (paths.CACHE / WORK)

    def installed(self) -> bool:
        return gptsovits_install.installed(str(self._folder() or "").strip() or None)

    # ------------------------------------------------------------------ status
    def vr_blocked(self) -> bool:
        """SteamVR is connected and the owner has said GPT-SoVITS stays out of VR."""
        return not self._in_vr_allowed() and bool(self._vr_connected())

    @property
    def ready(self) -> bool:
        s = self._srv
        return s is not None and s.alive

    @property
    def loading(self) -> bool:
        return self._starting is not None and not self._starting.done()

    @property
    def loaded(self) -> bool:
        return self.ready

    @property
    def busy(self) -> bool:
        """Speaking, or switching voice, right now (resources.py refuses to unload it then)."""
        return self._busy > 0

    @property
    def pid(self) -> int | None:
        """The server's process, for resources.py (its own video memory)."""
        s = self._srv
        return s.proc.pid if s is not None and s.alive and s.proc is not None else None

    @property
    def error(self) -> str:
        return self._error

    def available(self) -> bool:
        return self.ready and self.installed() and self._gpu() is not None and not self.vr_blocked()

    @property
    def unavailable_reason(self) -> str:
        if not self.installed():
            return NOT_INSTALLED
        if self._gpu() is None:
            return NO_GPU
        if self.vr_blocked():
            return IN_VR
        if self._error and self._now() < self._retry_at:
            return self._error
        if self.loading:
            return LOADING
        return "" if self.ready else STANDBY

    def status(self) -> dict:
        return {"loaded": self.ready, "loading": self.loading, "error": self._error, "vr_blocked": self.vr_blocked(),
                "voice": self._voice}

    def reset(self) -> None:
        """A changed setting, an install or a removal: forget a failure and try again when wanted."""
        self._error, self._retry_at = "", 0.0

    # ------------------------------------------------------------------ starting and stopping
    def _pool(self) -> ThreadPoolExecutor:
        if self._pool_ is None:
            self._pool_ = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gptsovits")
        return self._pool_

    def _wanted_pack(self) -> "voicepack.VoicePack | None":
        vid = str(self._chosen_voice() or "")
        pack = self._get_voice(vid) if vid else None
        return pack if pack is not None and not pack.problem and pack.engine == "gptsovits" and pack.gsv() else None

    def wanted(self) -> bool:
        """Is this the voice that will speak? Then it is kept loaded, and started again after a failure or SteamVR."""
        return bool(self._chosen())

    def can_start(self) -> bool:
        return (self.installed() and self._gpu() is not None and not self.vr_blocked() and not self.ready
                and not self.loading and (not self._error or self._now() >= self._retry_at))

    def warm(self) -> None:
        """Start the server in the background when it can start and isn't up (event loop thread). The first call
        after GPT-SoVITS becomes the chosen voice, a key press, a reply, or an idle stop being over."""
        self._last = self._now()
        if not self.can_start():
            return
        self._stopped_for_vr = False
        self._cancel.clear()
        self._starting = asyncio.get_running_loop().create_task(self._start(), name="gptsovits-start")

    def _changed(self) -> None:
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception:
                log.exception("gpt-sovits change callback failed")

    async def _start(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(self._pool(), self._start_blocking)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if not self._cancel.is_set():            # stopped on purpose (VR, a removal, shutting down): not a failure
                self._fail(str(e) if isinstance(e, RuntimeError) else "GPT-SoVITS couldn't start.")
        self._changed()

    def _start_blocking(self) -> None:
        pkg = gptsovits_install.package_dir(self.folder())
        if pkg is None:
            raise RuntimeError(NOT_INSTALLED)
        work = self.work_dir()
        work.mkdir(parents=True, exist_ok=True)
        pack = self._wanted_pack()
        g = pack.gsv() if pack else None
        cfg = work / "tts_infer.yaml"
        cfg.write_text(config_text(pkg, g["gpt"] if g else None, g["sovits"] if g else None), encoding="utf-8")
        srv = self._make(pkg, cfg, work)
        t0 = time.monotonic()
        srv.start(self._cancel)
        self._srv = srv
        self._voice = pack.id if pack else ""
        self._sig = self._signature(pack) if pack else ()
        self._last = self._now()
        self._error, self._retry_at = "", 0.0
        log.info("gpt-sovits loaded in %.1f s (voice %s)", time.monotonic() - t0, self._voice or "none yet")

    def _fail(self, why: str) -> None:
        log.warning("gpt-sovits failed: %s", why)
        self._error, self._retry_at = why, self._now() + self._retry_s
        srv, self._srv = self._srv, None
        self._voice, self._sig = "", ()
        if srv is not None:
            threading.Thread(target=srv.stop, daemon=True, name="gptsovits-stop").start()
        self._changed()

    async def stop_server(self, why: str = "") -> None:
        """The server is gone and the video memory is back when this returns."""
        self._cancel.set()
        task = self._starting
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), STOP_WAIT_S + 5)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                pass
        srv, self._srv = self._srv, None
        self._voice, self._sig = "", ()
        if srv is not None:
            if why:
                log.info("gpt-sovits stops: %s", why)
            await asyncio.get_running_loop().run_in_executor(self._pool(), srv.stop)
        self._cancel.clear()
        if srv is not None:
            self._changed()

    async def tick(self) -> None:
        """Every few seconds (VoiceService's housekeeping): stop for VR or for being idle, and try again after a failure."""
        if self.vr_blocked():
            if self.ready or self.loading:
                self._stopped_for_vr = True
                await self.stop_server("SteamVR is connected and GPT-SoVITS is off in VR")
            return
        if self._srv is not None and not self._srv.alive:
            self._fail("GPT-SoVITS stopped unexpectedly.")
            return
        if self.ready and not self._busy and self._now() - self._last > self._idle_s:
            await self.stop_server(f"{self._idle_s:.0f} s without speech")
            return
        if self.wanted() and not self.ready and not self.loading and (self._error or self._stopped_for_vr):
            self.warm()                         # SteamVR is gone, or the wait after a failure is over

    async def ensure_ready(self, timeout: float = 90.0) -> bool:
        """For Try: start if need be and wait until it can speak. False when it can't."""
        self.warm()
        t = self._starting
        if t is not None and not t.done():
            try:
                await asyncio.wait_for(asyncio.shield(t), timeout)
            except (asyncio.TimeoutError, Exception):
                pass
        return self.available()

    async def close(self) -> None:
        await self.stop_server()
        pool, self._pool_ = self._pool_, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
        sess, self._session = self._session, None
        if sess is not None:
            await sess.close()

    # ------------------------------------------------------------------ voices
    @staticmethod
    def _signature(pack: "voicepack.VoicePack") -> tuple:
        g = pack.gsv() or {}
        out = []
        for k in ("gpt", "sovits", "ref_audio"):
            try:
                st = os.stat(g[k])
                out.append((st.st_size, st.st_mtime_ns))
            except (KeyError, OSError):
                out.append(None)
        return tuple(out)

    def _pack(self, voice_id: str) -> tuple["voicepack.VoicePack", dict]:
        pack = self._get_voice(voice_id) if voice_id else None
        if pack is None:
            raise TTSError("That voice isn't imported any more. Choose another in the Voices tab.", "config")
        if pack.problem:
            raise TTSError(pack.problem, "config")
        g = pack.gsv() if pack.engine == "gptsovits" else None
        if g is None:
            raise TTSError("That isn't a GPT-SoVITS voice.", "config")
        if not all(Path(g[k]).is_file() for k in ("gpt", "sovits", "ref_audio")):
            raise TTSError("That voice's files are missing. Import it again in the Voice tab.", "config")
        return pack, g

    async def list_voices(self, refresh: bool = False) -> list[dict]:
        out = []
        for p in await asyncio.get_running_loop().run_in_executor(None, self._list_packs):
            if p.engine == "gptsovits":
                out.append({"id": p.id, "name": p.name, "locale": "en-US", "gender": "", "styles": [], "provider": "gptsovits",
                            "problem": p.problem})
        return out

    # ------------------------------------------------------------------ speaking
    def _lock_(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(
                total=None, sock_connect=5, sock_read=READ_TIMEOUT_S))
        return self._session

    def _broken(self, what: str, e: BaseException) -> TTSError:
        """The server didn't answer: it is replaced on the next try, and this reply goes to the next voice."""
        log.warning("gpt-sovits %s failed: %s", what, type(e).__name__)
        self._fail("GPT-SoVITS stopped responding.")
        return TTSError("GPT-SoVITS stopped responding.", "other")

    async def _ensure_voice(self, pack: "voicepack.VoicePack", g: dict) -> None:
        """Hand the server this voice's weights, if it doesn't hold them already."""
        sig = self._signature(pack)
        if self._voice == pack.id and self._sig == sig:
            return
        srv = self._srv
        if srv is None:
            raise TTSError("GPT-SoVITS isn't running.", "other")
        t0 = time.monotonic()
        for ep, key in (("set_gpt_weights", "gpt"), ("set_sovits_weights", "sovits")):
            try:
                async with self._http().get(f"{srv.base}/{ep}", params={"weights_path": str(g[key])},
                                            timeout=aiohttp.ClientTimeout(total=SWITCH_TIMEOUT_S)) as r:
                    if r.status != 200:
                        log.warning("gpt-sovits %s answered %s: %s", ep, r.status, (await r.text())[:200])
                        self._voice, self._sig = "", ()
                        raise TTSError("GPT-SoVITS couldn't load that voice.", "other")
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                raise self._broken(ep, e) from None
        self._voice, self._sig = pack.id, sig
        self.last_switch_s = time.monotonic() - t0
        log.info("gpt-sovits switched to voice %s in %.1f s", pack.id, self.last_switch_s)

    def request_body(self, piece: str, g: dict) -> dict:
        """The fields tts-bench's bench.py sends: one sentence, cut5, one batch, a WAV stream (mode 2), no parallel inference."""
        return {"text": piece, "text_lang": g["text_lang"], "ref_audio_path": str(g["ref_audio"]), "prompt_text": g["ref_text"],
                "prompt_lang": g["ref_lang"], "text_split_method": "cut5", "batch_size": 1, "media_type": "wav",
                "streaming_mode": 2, "parallel_infer": False}

    async def _speak_piece(self, srv: GsvServer, piece: str, g: dict) -> AsyncIterator[bytes]:
        head = b""
        carry = b""
        try:
            async with self._http().post(f"{srv.base}/tts", json=self.request_body(piece, g)) as r:
                if r.status != 200:
                    log.warning("gpt-sovits /tts answered %s: %s", r.status, (await r.text())[:200])
                    raise TTSError("GPT-SoVITS couldn't speak that.", "other")
                async for data in r.content.iter_any():
                    if len(head) < 44:
                        head += data
                        if len(head) < 44:
                            continue
                        if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
                            raise TTSError("GPT-SoVITS sent something that isn't audio.", "other")
                        rate = int.from_bytes(head[24:28], "little")
                        if not 8000 <= rate <= 96000:
                            raise TTSError("GPT-SoVITS sent audio Connor can't play.", "other")
                        self.sample_rate = rate
                        data, head = head[44:], head[:44]
                    data = carry + data
                    carry = data[len(data) & ~1:]
                    data = data[:len(data) & ~1]
                    if data:
                        yield data
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise self._broken("/tts", e) from None

    async def synthesize_stream(self, text: str, voice: str, opts: TTSOptions) -> AsyncIterator[bytes]:
        if not self.available():
            raise TTSError(self.unavailable_reason or NOT_INSTALLED, "config")
        pack, g = self._pack(voice)
        pieces = gsv_text.normalise(text)
        if not pieces:
            return
        async with self._lock_():
            srv = self._srv
            if srv is None or not srv.alive:
                raise TTSError("GPT-SoVITS isn't running.", "other")
            self._busy += 1
            self._last = self._now()
            try:
                await self._ensure_voice(pack, g)
                for i, piece in enumerate(pieces):
                    async with contextlib.aclosing(self._speak_piece(srv, piece, g)) as stream:      # closed here, not later
                        async for pcm in stream:
                            yield pcm
                    if i < len(pieces) - 1:
                        yield _silence(PIECE_GAP_S, self.sample_rate)
            finally:
                self._busy -= 1
                self._last = self._now()
