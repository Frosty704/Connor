r"""What this PC lets Connor measure about itself, read only: prints one real sample of connor/resources.py and says,
for the graphics card, which numbers exist per process (NVML) or only through Windows' counters, or not at all.

    core\.venv\Scripts\python.exe -X utf8 scripts\dev\resources_probe.py [--pid CORE_PID]

It measures the running Connor's process tree (the core pid is read from data\runtime.json, the one field used) or, with
no Connor running, this script's own. It reads psutil, NVML (nvml.dll through nvidia-ml-py) and the Windows GPU
performance counters. It starts no process (never nvidia-smi), writes nothing and generates no load: two readings
2 seconds apart, as the status bar takes them, and what the second one cost in this script's own processor time.
Process names are printed, never command lines.
"""
import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

from connor import resources  # noqa: E402


def core_pid(arg: int | None) -> int:
    if arg:
        return arg
    try:
        pid = int(json.loads((ROOT / "data" / "runtime.json").read_text(encoding="utf-8"))["pid"])
        import psutil
        if psutil.pid_exists(pid):
            return pid
    except (OSError, ValueError, KeyError):
        pass
    return os.getpid()


def nvml_report(n: "resources.NvmlReader", pids: set[int]) -> None:
    print("\nNVML (the card, and what it says per process)")
    if not n.open():
        print("  not available: no NVIDIA card, driver or nvidia-ml-py -> every gpu_* field is None")
        return
    lib, h = n._lib, n._h
    print("  card:", n.whole())
    for name in ("nvmlDeviceGetComputeRunningProcesses", "nvmlDeviceGetGraphicsRunningProcesses"):
        try:
            rows = getattr(lib, name)(h)
        except Exception as e:  # noqa: BLE001
            print(f"  {name}: {type(e).__name__}: {e}")
            continue
        known = [r for r in rows if getattr(r, "usedGpuMemory", None) is not None and r.usedGpuMemory < resources._NA]
        print(f"  {name}: {len(rows)} processes, {len(known)} with a memory figure, "
              f"{sum(1 for r in rows if r.pid in pids)} of them Connor's")
    print("  process_vram() ->", "None (the driver gives no per-process memory here)" if n.process_vram() is None
          else "per-process memory available")
    print("  process_util() ->", "None (no per-process utilisation here)" if n.process_util() is None else "available")


def pdh_report(p: "resources.PdhReader", pids: set[int]) -> None:
    print("\nWindows GPU performance counters (what Task Manager shows per process)")
    rows = p.read()
    time.sleep(0.5)
    rows = p.read()
    if rows is None:
        print("  not available -> vram_mb and gpu_pct stay None unless NVML has them")
        return
    mine_mem = {k: v for k, v in rows["mem"].items() if k[0] in pids}
    mine_util = {k: v for k, v in rows["util"].items() if k[0] in pids}
    print(f"  process memory instances: {len(rows['mem'])} ({len(mine_mem)} Connor's), "
          f"engine instances: {len(rows['util'])} ({len(mine_util)} Connor's), adapters: "
          f"{ {k: round(v / resources.MB) for k, v in rows['adapters'].items()} } MB dedicated in use")
    for (pid, luid), b in sorted(mine_mem.items(), key=lambda kv: -kv[1])[:8]:
        print(f"    pid {pid}: {b / resources.MB:.0f} MB dedicated")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pid", type=int, help="the core's pid (default: from data\\runtime.json)")
    pid = core_pid(ap.parse_args().pid)

    import psutil
    proc = resources.ProcessMeter(own_pid=pid)
    proc.read()
    pids = set(proc.pids)
    print(f"Connor's tree from core pid {pid} ({'running Connor' if pid != os.getpid() else 'this script only'}):")
    for p in proc.pids:
        try:
            q = psutil.Process(p)
            print(f"  {p:>6}  {q.name():<28} {q.memory_info().rss / resources.MB:7.0f} MB")
        except psutil.Error:
            pass

    meter = resources.Meter(proc=resources.ProcessMeter(own_pid=pid))
    n, w = resources.NvmlReader(), resources.PdhReader()
    nvml_report(n, pids)
    pdh_report(w, pids)
    n.close()
    w.close()

    print("\nA sample, as the status bar takes it (first one primes the counters):")
    meter.measure()
    time.sleep(resources.SAMPLE_EVERY_S)
    c0, t0 = time.process_time(), time.perf_counter()
    s = meter.measure()
    cost_s, wall_s = time.process_time() - c0, time.perf_counter() - t0
    meter.close()
    print(json.dumps(s, indent=2))
    print(f"\nthat sample took {wall_s * 1000:.1f} ms wall, {cost_s * 1000:.1f} ms of this script's processor time; "
          f"every {resources.SAMPLE_EVERY_S:.0f} s that is {100 * cost_s / resources.SAMPLE_EVERY_S:.2f}% of one core "
          f"(target under 0.5%)")
    print("vram_mb comes from:", s["vram_source"] or "nowhere (None)", "| gpu_pct comes from:",
          s["gpu_source"] or "nowhere (None)")


if __name__ == "__main__":
    main()
