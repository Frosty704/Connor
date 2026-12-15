"""What Connor itself costs this PC, and letting go of the models it holds.

Measured, for the whole of Connor's process tree (Electron's main, renderers and GPU process, the core, and every
child: the Pocket worker, the GPT-SoVITS server, the speech and translation servers):

* cpu_pct   the share of the whole machine's processor time, 0 to 100 (all cores together)
* ram_mb    the working set of those processes, added up (shared DLL pages of Electron's processes are counted once per
            process, so it reads a little high)
* vram_mb   the video memory those processes hold, or None when this PC can't say
* gpu_pct   the share of the graphics card's time those processes used, or None when this PC can't say

The card as a whole is reported separately and under its own names (gpu_name, gpu_vram_total_mb, gpu_vram_used_mb,
gpu_total_pct) and is never shown as Connor's.

Where the numbers come from, in this order, and why each can be missing:
* CPU and memory: psutil, no card needed. The tree is looked for again every TREE_RESCAN_S, not every sample.
* The card as a whole: NVML (nvidia-ml-py, a ctypes layer over the nvml.dll that ships with the NVIDIA driver). No
  NVIDIA card or no driver: every gpu_* name above is None.
* A process's own video memory: NVML says it only where the driver does (Linux, or Windows in TCC mode). Under Windows
  WDDM, the usual case (measured on the owner's RTX 4070 Ti SUPER: 0 of 29 processes had a figure), NVML answers "not
  available", so the Windows performance counter `GPU Process Memory` is read through pdh.dll (ctypes, nothing to
  install, no process started): it is what Task Manager's GPU memory column shows. When neither says anything, vram_mb
  is None. Never the whole card's number under Connor's name.
* A process's own card time: the counter `GPU Engine` (a process's busiest engine, as Task Manager shows it), and where
  that isn't there NVML's per-process utilisation if the driver keeps one. Neither: gpu_pct is None.
* When this PC has two graphics adapters (an integrated one too), only the one whose dedicated memory in use is nearest
  to NVML's figure is counted.

Sampling costs next to nothing but isn't free, so it runs only while someone asks: `resources.subscribe` (until
`resources.unsubscribe` or the client's socket closes) or a `resources.status` poll (for POLL_LEASE_S after each).
Every SAMPLE_EVERY_S it emits `resources.update`; when nobody is left it stops and gives NVML and the counters back.

Unloading: any service can offer `model_holders() -> [Holder]` (voice, translate). `resources.unload` calls each
holder's own unload, the one its idle timer or its settings change already use, and never ends a process another
way. A model that is answering right now (hearing, speaking, translating a line) is refused with a plain sentence:
nothing waits and nothing is queued, so the answer says at once what happened and the owner can press it again.
Whatever was unloaded loads again the next time it's used, as after an idle unload.
"""
from __future__ import annotations

import asyncio
import ctypes
import importlib
import logging
import os
import re
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from . import paths

log = logging.getLogger(__name__)

SAMPLE_EVERY_S = 2.0
POLL_LEASE_S = 8.0          # a resources.status poll keeps the sampler running this long
TREE_RESCAN_S = 10.0        # how often the process tree is looked for again
PDH_REBUILD_S = 60.0        # the counters' instance list is built again this often, in case it doesn't follow new processes
MB = 1024 * 1024
_NA = 1 << 62               # NVML's "not available" for a byte count is 2**64 - 1


def _no() -> bool:
    return False


def _none() -> None:
    return None


@dataclass
class Holder:
    """A model Connor holds that can be let go. The callables are read each time: a holder is built once."""
    id: str
    name: str
    where: Callable[[], str]                     # "gpu" | "cpu": where it holds its weights now
    loaded: Callable[[], bool]
    unload: Callable[[], Awaitable[None]]        # the owner's own unload path
    busy: Callable[[], bool] = field(default=_no)          # answering right now
    pid: Callable[[], int | None] = field(default=_none)   # the process it lives in, when it has one of its own
    busy_text: str = "It is working right now. Try again in a moment."


# --------------------------------------------------------------------------- Connor's own processes
class ProcessMeter:
    """CPU and memory of Connor's process tree. Blocking; one thread at a time."""

    def __init__(self, ps: Any = None, own_pid: int | None = None, root: Path | None = None, ncpu: int | None = None,
                 clock: Callable[[], float] = time.monotonic, rescan_s: float = TREE_RESCAN_S) -> None:
        if ps is None:
            import psutil as ps
        self.ps = ps
        self.own = own_pid or os.getpid()
        self.root = Path(root or paths.ROOT)
        self.ncpu = max(1, ncpu or ps.cpu_count() or 1)
        self.clock, self.rescan_s = clock, rescan_s
        self._procs: dict[int, Any] = {}
        self._cpu: dict[int, float] = {}
        self._at: float | None = None
        self._scanned = float("-inf")

    @property
    def pids(self) -> list[int]:
        return sorted(self._procs)

    def _ours(self, p: Any) -> bool:
        """An ancestor that belongs to this Connor: the venv's python launcher, Electron's main. Anything outside
        Connor's folder (a terminal, npm) ends the climb."""
        try:
            return Path(p.exe()).is_relative_to(self.root)
        except (self.ps.Error, OSError, ValueError, TypeError):
            return False

    def _scan(self) -> None:
        ps = self.ps
        top = ps.Process(self.own)
        try:
            while True:
                parent = top.parent()
                if parent is None or not self._ours(parent):
                    break
                top = parent
        except (ps.Error, OSError):
            pass
        procs = {top.pid: top}
        try:
            for c in top.children(recursive=True):
                procs[c.pid] = c
        except (ps.Error, OSError):
            pass
        procs.setdefault(self.own, ps.Process(self.own))
        self._procs = procs
        self._cpu = {pid: v for pid, v in self._cpu.items() if pid in procs}
        self._scanned = self.clock()

    def read(self) -> dict:
        """{cpu_pct (None the first time: no earlier reading to compare with), ram_mb, pids}."""
        ps, now = self.ps, self.clock()
        if not self._procs or now - self._scanned >= self.rescan_s:
            self._scan()
        cpu_now: dict[int, float] = {}
        ram = 0
        gone = []
        for pid, p in self._procs.items():
            try:
                with p.oneshot():
                    t, m = p.cpu_times(), p.memory_info()
            except (ps.Error, OSError):
                gone.append(pid)                    # ended, or not ours to look at
                continue
            cpu_now[pid] = float(t.user) + float(t.system)
            ram += int(m.rss)
        for pid in gone:
            self._procs.pop(pid, None)
        cpu_pct = None
        if self._at is not None and now > self._at:
            used = sum(max(0.0, v - self._cpu[pid]) for pid, v in cpu_now.items() if pid in self._cpu)
            cpu_pct = min(100.0, max(0.0, 100.0 * used / ((now - self._at) * self.ncpu)))
        self._cpu, self._at = cpu_now, now
        return {"cpu_pct": cpu_pct, "ram_mb": ram / MB, "pids": sorted(self._procs)}

    def read_blocking(self, settle_s: float = 0.25) -> dict:
        """read(), and the very first time two readings settle_s apart, so there is a CPU figure to give."""
        r = self.read()
        if r["cpu_pct"] is None:
            time.sleep(settle_s)
            r = self.read()
        return r


# --------------------------------------------------------------------------- the card: NVML
class NvmlReader:
    """The first NVIDIA card through nvidia-ml-py. Every call can fail; none raises."""

    def __init__(self, lib: Any = None) -> None:
        self._lib = lib
        self._h: Any = None
        self.ok = False
        self._tried = False
        self._util_ts = 0
        self._util_ok = True

    def open(self) -> bool:
        if self.ok or self._tried:
            return self.ok
        self._tried = True
        try:
            lib = self._lib or importlib.import_module("pynvml")
            lib.nvmlInit()
            try:
                if lib.nvmlDeviceGetCount() < 1:
                    raise RuntimeError("no NVIDIA card")
                self._h = lib.nvmlDeviceGetHandleByIndex(0)
            except Exception:
                lib.nvmlShutdown()
                raise
            self._lib, self.ok = lib, True
        except Exception as e:  # noqa: BLE001 - no card, no driver, no package: the fields are None
            log.debug("NVML unavailable: %s: %s", type(e).__name__, e)
        return self.ok

    def close(self) -> None:
        if self.ok:
            try:
                self._lib.nvmlShutdown()
            except Exception:  # noqa: BLE001
                pass
        self.ok = False
        self._h = None
        self._tried = False          # a card that came back is found at the next start
        self._util_ts, self._util_ok = 0, True

    def whole(self) -> dict | None:
        """{name, total_mb, used_mb, util_pct} of the card as a whole."""
        if not self.ok:
            return None
        lib, h = self._lib, self._h
        try:
            name = lib.nvmlDeviceGetName(h)
            mem = lib.nvmlDeviceGetMemoryInfo(h)
            util = lib.nvmlDeviceGetUtilizationRates(h)
            return {"name": name.decode("utf-8", "replace") if isinstance(name, bytes) else str(name),
                    "total_bytes": int(mem.total), "used_bytes": int(mem.used), "util_pct": int(util.gpu)}
        except Exception as e:  # noqa: BLE001
            log.debug("NVML read failed: %s", type(e).__name__)
            return None

    def process_vram(self) -> dict[int, int] | None:
        """{pid: bytes} when the driver says how much memory each process holds, otherwise None (Windows WDDM: the
        driver lists the processes with the amount 'not available')."""
        if not self.ok:
            return None
        lib, h = self._lib, self._h
        seen: dict[int, int] = {}
        known = False
        for name in ("nvmlDeviceGetComputeRunningProcesses", "nvmlDeviceGetGraphicsRunningProcesses"):
            try:
                procs = getattr(lib, name)(h)
            except Exception:  # noqa: BLE001
                continue
            for p in procs or ():
                used = getattr(p, "usedGpuMemory", None)
                if used is None or used >= _NA:
                    continue
                known = True
                seen[int(p.pid)] = max(seen.get(int(p.pid), 0), int(used))
        return seen if known else None

    def process_util(self) -> dict[int, float] | None:
        """{pid: % of the card's time} where the driver keeps it per process, otherwise None."""
        if not (self.ok and self._util_ok):
            return None
        try:
            rows = self._lib.nvmlDeviceGetProcessUtilization(self._h, self._util_ts)
        except Exception as e:  # noqa: BLE001 - "not supported" under WDDM: asked once, not every sample
            log.debug("NVML has no per-process utilisation here: %s", type(e).__name__)
            self._util_ok = False
            return None
        got: dict[int, list[int]] = {}
        for r in rows or ():              # several samples per process since the last call: their mean
            self._util_ts = max(self._util_ts, int(getattr(r, "timeStamp", 0) or 0))
            got.setdefault(int(r.pid), []).append(int(getattr(r, "smUtil", 0) or 0))
        return {pid: sum(v) / len(v) for pid, v in got.items()}


# --------------------------------------------------------------------------- the card: Windows performance counters
_PDH_MORE_DATA = 0x800007D2
_PDH_FMT_DOUBLE = 0x200
_PDH_FMT_LARGE = 0x400
_PID_LUID = re.compile(r"pid_(\d+)_luid_(0x[0-9a-fA-F]+_0x[0-9a-fA-F]+)")
_ENGTYPE = re.compile(r"engtype_(.+)$")
_LUID = re.compile(r"luid_(0x[0-9a-fA-F]+_0x[0-9a-fA-F]+)")


class _PdhValue(ctypes.Union):
    _fields_ = [("longValue", ctypes.c_long), ("doubleValue", ctypes.c_double),
                ("largeValue", ctypes.c_longlong), ("ptr", ctypes.c_void_p)]


class _PdhFmt(ctypes.Structure):
    _fields_ = [("CStatus", wintypes.DWORD), ("v", _PdhValue)]


class _PdhItem(ctypes.Structure):
    _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", _PdhFmt)]


def _load_pdh() -> Any:
    lib = ctypes.WinDLL("pdh")
    h = ctypes.c_void_p
    lib.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(h)]
    lib.PdhAddEnglishCounterW.argtypes = [h, wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(h)]
    lib.PdhCollectQueryData.argtypes = [h]
    lib.PdhGetFormattedCounterArrayW.argtypes = [h, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                                 ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    lib.PdhCloseQuery.argtypes = [h]
    for f in (lib.PdhOpenQueryW, lib.PdhAddEnglishCounterW, lib.PdhCollectQueryData,
              lib.PdhGetFormattedCounterArrayW, lib.PdhCloseQuery):
        f.restype = wintypes.DWORD
    return lib


class _Query:
    """One PDH query with the three counters, and the two collections that a rate counter needs."""
    PATHS = (r"\GPU Process Memory(*)\Dedicated Usage", r"\GPU Engine(*)\Utilization Percentage",
             r"\GPU Adapter Memory(*)\Dedicated Usage")

    def __init__(self, lib: Any) -> None:
        self.lib = lib
        self.q = ctypes.c_void_p()
        self.counters: list[ctypes.c_void_p] = []
        self.collects = 0
        if lib.PdhOpenQueryW(None, 0, ctypes.byref(self.q)) != 0:
            raise OSError("PdhOpenQuery failed")
        try:
            for path in self.PATHS:
                c = ctypes.c_void_p()
                if lib.PdhAddEnglishCounterW(self.q, path, 0, ctypes.byref(c)) != 0:
                    raise OSError("the GPU counters aren't on this PC")
                self.counters.append(c)
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self.q:
            try:
                self.lib.PdhCloseQuery(self.q)
            except Exception:  # noqa: BLE001
                pass
            self.q = ctypes.c_void_p()

    def collect(self) -> bool:
        ok = self.lib.PdhCollectQueryData(self.q) == 0
        if ok:
            self.collects += 1
        return ok

    def _array(self, counter: Any, fmt: int) -> list[tuple[str, float]]:
        lib = self.lib
        size, count = wintypes.DWORD(0), wintypes.DWORD(0)
        st = lib.PdhGetFormattedCounterArrayW(counter, fmt, ctypes.byref(size), ctypes.byref(count), None)
        if st != _PDH_MORE_DATA:
            return []
        for _ in range(3):                     # the list can grow between the two calls
            buf = ctypes.create_string_buffer(size.value)
            st = lib.PdhGetFormattedCounterArrayW(counter, fmt, ctypes.byref(size), ctypes.byref(count), buf)
            if st == 0:
                break
            if st != _PDH_MORE_DATA:
                return []
        else:
            return []
        items = ctypes.cast(buf, ctypes.POINTER(_PdhItem))
        out = []
        for i in range(count.value):
            it = items[i]
            if it.FmtValue.CStatus not in (0, 1) or it.szName is None:       # valid data, or new data
                continue
            v = it.FmtValue.v
            out.append((it.szName, float(v.largeValue if fmt == _PDH_FMT_LARGE else v.doubleValue)))
        return out

    def rows(self) -> dict:
        mem, util, ad = (self._array(self.counters[0], _PDH_FMT_LARGE), self._array(self.counters[1], _PDH_FMT_DOUBLE),
                         self._array(self.counters[2], _PDH_FMT_LARGE))
        return parse_pdh(mem, util, ad)


def parse_pdh(mem: list[tuple[str, float]], util: list[tuple[str, float]], adapters: list[tuple[str, float]]) -> dict:
    """The counters' instance names -> {mem: {(pid, luid): bytes}, util: {(pid, luid, engine type): %},
    adapters: {luid: bytes}}. `util` is empty until a rate has two readings behind it."""
    out_mem: dict[tuple[int, str], float] = {}
    for name, v in mem:
        m = _PID_LUID.search(name)
        if m:
            k = (int(m.group(1)), m.group(2))
            out_mem[k] = out_mem.get(k, 0.0) + v
    out_util: dict[tuple[int, str, str], float] = {}
    for name, v in util:
        m, e = _PID_LUID.search(name), _ENGTYPE.search(name)
        if m and e:
            k = (int(m.group(1)), m.group(2), e.group(1))
            out_util[k] = out_util.get(k, 0.0) + v
    out_ad: dict[str, float] = {}
    for name, v in adapters:
        m = _LUID.search(name)
        if m:
            out_ad[m.group(1)] = out_ad.get(m.group(1), 0.0) + v
    return {"mem": out_mem, "util": out_util, "adapters": out_ad}


class PdhReader:
    """Windows' GPU performance counters: what Task Manager shows per process, under WDDM too. Never raises."""

    def __init__(self, lib: Any = None, query: Callable[[Any], Any] = _Query,
                 clock: Callable[[], float] = time.monotonic, rebuild_s: float = PDH_REBUILD_S) -> None:
        self._lib = lib
        self._make = query
        self.clock, self.rebuild_s = clock, rebuild_s
        self._q: Any = None
        self._next: Any = None
        self._built = 0.0
        self._failed = False

    def _build(self) -> Any:
        q = self._make(self._lib)
        q.collect()
        return q

    def read(self) -> dict | None:
        """The counters now. `util` is empty on the first reading: a rate needs two."""
        if self._failed or (self._lib is None and sys.platform != "win32"):
            return None
        try:
            if self._lib is None:
                self._lib = _load_pdh()
            fresh = self._q is None
            if fresh:
                self._q, self._built = self._build(), self.clock()
            elif self._next is None and self.clock() - self._built >= self.rebuild_s:
                self._next = self._build()             # collected once: it has a rate to give next time
            if not fresh:
                self._q.collect()
            if self._next is not None:
                self._next.collect()
                rows = self._next.rows()
                if rows["mem"]:                        # the new one works: it takes over
                    self._q.close()
                    self._q, self._next, self._built = self._next, None, self.clock()
                    return rows
                self._next.close()
                self._next, self._built = None, self.clock()
            rows = self._q.rows()
            if fresh:
                rows["util"] = {}
            return rows
        except Exception as e:  # noqa: BLE001 - no counters on this PC: vram and gpu share stay None
            log.info("the Windows GPU counters aren't usable: %s: %s", type(e).__name__, e)
            self._failed = True
            self.close()
            return None

    def close(self) -> None:
        for q in (self._q, self._next):
            if q is not None:
                try:
                    q.close()
                except Exception:  # noqa: BLE001
                    pass
        self._q = self._next = None
        self._built = 0.0


def pick_luid(adapters: dict[str, float], used_bytes: int | None) -> str | None:
    """Which adapter is the NVIDIA card, when this PC has more than one (an integrated GPU too): the one whose dedicated
    memory in use is nearest to what NVML says the card has in use. One adapter: that one. Can't tell: None (all)."""
    if len(adapters) == 1:
        return next(iter(adapters))
    if not adapters or used_bytes is None:
        return None
    return min(adapters, key=lambda k: abs(adapters[k] - used_bytes))


# --------------------------------------------------------------------------- one measurement
class Meter:
    """CPU, memory and graphics card of Connor's tree in one blocking call. Built with the readers it uses."""

    def __init__(self, proc: ProcessMeter | None = None, nvml: NvmlReader | None = None,
                 pdh: PdhReader | None = None) -> None:
        self.proc = proc or ProcessMeter()
        self.nvml = nvml or NvmlReader()
        self.pdh = pdh or PdhReader()
        self._primed = False

    def close(self) -> None:
        self.nvml.close()
        self.pdh.close()

    def measure(self) -> dict:
        p = self.proc.read_blocking()
        pids = set(p["pids"])
        whole = self.nvml.whole() if self.nvml.open() else None
        win = self.pdh.read()
        if win is not None and not self._primed and not win["util"]:
            time.sleep(0.25)                           # the first time: a second reading, so a share can be given
            win = self.pdh.read()
        self._primed = True
        luid = pick_luid(win["adapters"], whole["used_bytes"] if whole else None) if win else None

        vram_by_pid: dict[int, float] | None = None
        vram_src = None
        nv = self.nvml.process_vram()
        if nv is not None:
            vram_by_pid, vram_src = {pid: b / MB for pid, b in nv.items() if pid in pids}, "nvml"
        elif win and win["mem"]:
            vram_by_pid = {}
            for (pid, lu), b in win["mem"].items():
                if pid in pids and (luid is None or lu == luid):
                    vram_by_pid[pid] = vram_by_pid.get(pid, 0.0) + b / MB
            vram_src = "windows"

        gpu_pct: float | None = None
        gpu_src = None
        if win and win["util"]:                           # the counters first: every engine, as Task Manager counts it
            per: dict[tuple[int, str], float] = {}
            for (pid, lu, eng), v in win["util"].items():
                if pid in pids and (luid is None or lu == luid):
                    per[(pid, eng)] = per.get((pid, eng), 0.0) + v
            best: dict[int, float] = {}
            for (pid, _eng), v in per.items():           # one process: its busiest engine, as Task Manager shows it
                best[pid] = max(best.get(pid, 0.0), v)
            gpu_pct, gpu_src = sum(best.values()), "windows"
        else:
            nu = self.nvml.process_util()                 # the driver's own per-process figure, where it keeps one
            if nu is not None:
                gpu_pct, gpu_src = float(sum(v for pid, v in nu.items() if pid in pids)), "nvml"

        return {
            "cpu_pct": round(p["cpu_pct"] or 0.0, 1),
            "ram_mb": int(round(p["ram_mb"])),
            "processes": len(pids),
            "vram_mb": None if vram_by_pid is None else int(round(sum(vram_by_pid.values()))),
            "vram_source": vram_src,
            "vram_by_pid": {} if vram_by_pid is None else {pid: int(round(v)) for pid, v in vram_by_pid.items()},
            "gpu_pct": None if gpu_pct is None else round(min(100.0, max(0.0, gpu_pct)), 1),
            "gpu_source": gpu_src,
            "gpu_name": whole["name"] if whole else None,
            "gpu_vram_total_mb": int(round(whole["total_bytes"] / MB)) if whole else None,
            "gpu_vram_used_mb": int(round(whole["used_bytes"] / MB)) if whole else None,
            "gpu_total_pct": whole["util_pct"] if whole else None,
        }


# --------------------------------------------------------------------------- the service
class ResourcesService:
    name = "resources"

    def __init__(self, core: Any, meter: Callable[[], Meter] = Meter, every_s: float = SAMPLE_EVERY_S,
                 lease_s: float = POLL_LEASE_S, clock: Callable[[], float] = time.monotonic) -> None:
        self.core = core
        self.hub = core.hub
        self._make_meter = meter
        self._meter: Meter | None = None
        self.every_s, self.lease_s, self._clock = every_s, lease_s, clock
        self._subs: set = set()                  # clients that asked for updates
        self._lease_until = 0.0                  # a status poll keeps the sampler going until then
        self._task: asyncio.Task | None = None
        self._measure_lock = asyncio.Lock()
        self._unload_lock = asyncio.Lock()
        self.last: dict | None = None
        self.last_at = float("-inf")

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        h = self.hub

        @h.command("resources.status")
        async def _status(data, client):
            self._lease_until = self._clock() + self.lease_s
            self._ensure_running()
            return await self.snapshot()

        @h.command("resources.subscribe")
        async def _subscribe(data, client):
            self._subs.add(client)
            self._ensure_running()
            return await self.snapshot()

        @h.command("resources.unsubscribe")
        def _unsubscribe(data, client):
            self._subs.discard(client)
            return {"ok": True}

        @h.command("resources.unload")
        async def _unload(data, client):
            ids = (data or {}).get("ids")
            return await self.unload(list(ids) if isinstance(ids, (list, tuple)) else None)

    async def stop(self) -> None:
        for name in ("resources.status", "resources.subscribe", "resources.unsubscribe", "resources.unload"):
            self.hub.handlers.pop(name, None)
        self._subs.clear()
        t, self._task = self._task, None
        if t is not None:
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
        self._close_meter()

    # ------------------------------------------------------------------ who is listening
    def listening(self) -> bool:
        """Someone still wants updates: a subscribed client whose socket is open, or a status poll in the last
        few seconds."""
        self._subs = {c for c in self._subs if c in self.hub.clients}
        return bool(self._subs) or self._clock() < self._lease_until

    def _ensure_running(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run(), name="resources-sampler")

    async def _run(self) -> None:
        try:
            while self.listening():
                try:
                    await self.hub.emit("resources.update", await self.snapshot())
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("resource sample failed")
                await asyncio.sleep(self.every_s)
        finally:
            self._close_meter()                  # nobody is listening: NVML and the counters are let go

    def _close_meter(self) -> None:
        m, self._meter = self._meter, None
        if m is not None:
            try:
                m.close()
            except Exception:  # noqa: BLE001
                log.debug("closing the meter failed", exc_info=True)

    # ------------------------------------------------------------------ measuring
    def holders(self) -> dict[str, Holder]:
        """Every model any running service offers to let go, by id."""
        out: dict[str, Holder] = {}
        for svc in list(self.core.services.values()):
            offer = getattr(svc, "model_holders", None)
            if offer is None:
                continue
            try:
                for h in offer():
                    out.setdefault(h.id, h)
            except Exception:
                log.exception("%s couldn't list its models", getattr(svc, "name", svc))
        return out

    async def sample(self) -> dict:
        """One measurement, now, with what is loaded. Never raises for the card or the counters: those fields are None."""
        async with self._measure_lock:
            if self._meter is None:
                self._meter = self._make_meter()
            raw = await asyncio.to_thread(self._meter.measure)
        by_pid = raw.pop("vram_by_pid", {})
        loaded = []
        for h in self.holders().values():
            try:
                if not h.loaded():
                    continue
                pid = h.pid()
                loaded.append({"id": h.id, "name": h.name, "where": h.where(),
                               "vram_mb": by_pid.get(pid) if pid is not None and raw["vram_mb"] is not None else None,
                               "busy": bool(h.busy())})
            except Exception:
                log.exception("couldn't read %s", h.id)
        out = {"ts": time.time(), **raw, "loaded": loaded}
        self.last, self.last_at = out, self._clock()
        return out

    async def snapshot(self) -> dict:
        """The last sample when it is fresh (the sampler is running), otherwise a new one."""
        if self.last is not None and self._clock() - self.last_at < self.every_s * 0.75:
            return self.last
        return await self.sample()

    # ------------------------------------------------------------------ unloading
    async def unload(self, ids: list[str] | None = None) -> dict:
        """-> {ok, message, freed:[{id, name, vram_mb}], skipped:[{id, name, reason: "busy"|"not_loaded"|"unknown"|
        "failed", message}], gpu_vram_freed_mb, sample}. Without ids: every model that holds the GPU now."""
        async with self._unload_lock:
            before = await self.sample()
            held = self.holders()
            if ids:
                wanted = list(dict.fromkeys(str(i) for i in ids))
            else:
                wanted = [i for i, h in held.items() if self._safe(h.loaded) and self._safe(h.where) == "gpu"]
            freed: list[dict] = []
            skipped: list[dict] = []
            vram = {m["id"]: m["vram_mb"] for m in before["loaded"]}
            for i in wanted:
                h = held.get(i)
                if h is None:
                    skipped.append({"id": i, "name": i, "reason": "unknown", "message": "Connor doesn’t know that model."})
                elif not self._safe(h.loaded):
                    skipped.append({"id": i, "name": h.name, "reason": "not_loaded",
                                    "message": f"{h.name} isn’t loaded."})
                elif self._safe(h.busy):
                    skipped.append({"id": i, "name": h.name, "reason": "busy", "message": h.busy_text})
                else:
                    try:
                        await h.unload()
                        freed.append({"id": i, "name": h.name, "vram_mb": vram.get(i)})
                    except Exception:
                        log.exception("unloading %s failed", i)
                        skipped.append({"id": i, "name": h.name, "reason": "failed",
                                        "message": f"{h.name} couldn’t be unloaded."})
            after = await self.sample()
            await self.hub.emit("resources.update", after)
            if self._task is None or self._task.done():
                self._close_meter()                  # nobody is listening: NVML and the counters aren't kept for this
            freed_mb = None
            if before["gpu_vram_used_mb"] is not None and after["gpu_vram_used_mb"] is not None:
                freed_mb = before["gpu_vram_used_mb"] - after["gpu_vram_used_mb"]
            return {"ok": not any(s["reason"] in ("failed", "unknown") for s in skipped),
                    "message": self._say(freed, skipped, ids), "freed": freed, "skipped": skipped,
                    "gpu_vram_freed_mb": freed_mb, "sample": after}

    @staticmethod
    def _safe(fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception:
            log.exception("reading a model's state failed")
            return None

    @staticmethod
    def _say(freed: list[dict], skipped: list[dict], asked: list[str] | None) -> str:
        parts = []
        if freed:
            names = [f["name"] for f in freed]
            if len(names) == 1:
                parts.append(f"Unloaded {names[0]}. It loads again the next time it’s needed.")
            else:
                parts.append("Unloaded " + ", ".join(names[:-1]) + " and " + names[-1]
                             + ". Each loads again the next time it’s needed.")
        for s in skipped:
            if s["reason"] == "not_loaded" and not asked:
                continue
            parts.append(f"{s['name']}: {s['message']}" if s["reason"] == "busy" else s["message"])
        return " ".join(parts) or "Nothing is loaded on the GPU."


def create(core: Any) -> ResourcesService:
    return ResourcesService(core)
