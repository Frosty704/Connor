"""PC health snapshot: CPU, RAM, GPU (NVML), disks, uptime, top processes."""
from __future__ import annotations

import logging
import time

from ..base import ToolContext, ToolResult, tool
from ._common import fmt_duration

log = logging.getLogger(__name__)

GB = 1024 ** 3
MB = 1024 ** 2
_IGNORE_PROCS = {"System Idle Process", "Idle", "System", "Registry", "Memory Compression", "Secure System"}


def _gpus() -> list[dict]:
    try:
        import pynvml
    except ImportError:
        return []
    try:
        pynvml.nvmlInit()
    except Exception as e:
        log.debug("nvml init failed: %s", e)
        return []
    out = []
    try:
        for i in range(pynvml.nvmlDeviceGetCount()):
            h = pynvml.nvmlDeviceGetHandleByIndex(i)
            name = pynvml.nvmlDeviceGetName(h)
            name = name.decode() if isinstance(name, bytes) else name
            g = {"name": name}
            try:
                u = pynvml.nvmlDeviceGetUtilizationRates(h)
                g["util"] = int(u.gpu)
            except Exception:
                g["util"] = None
            try:
                g["temp"] = int(pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU))
            except Exception:
                g["temp"] = None
            try:
                m = pynvml.nvmlDeviceGetMemoryInfo(h)
                g["vram_used"], g["vram_total"] = int(m.used // MB), int(m.total // MB)
            except Exception:
                g["vram_used"] = g["vram_total"] = None
            try:
                g["power_w"] = round(pynvml.nvmlDeviceGetPowerUsage(h) / 1000)
            except Exception:
                pass
            out.append(g)
    finally:
        try:
            pynvml.nvmlShutdown()
        except Exception:
            pass
    return out


def snapshot(top_n: int = 5) -> dict:
    import psutil

    procs = []
    for p in psutil.process_iter(["name"]):
        try:
            p.cpu_percent(None)
            procs.append(p)
        except (psutil.Error, OSError):
            pass
    cpu = psutil.cpu_percent(interval=0.6)  # also the sampling window for per-process cpu
    ncpu = psutil.cpu_count() or 1
    rows = []
    for p in procs:
        try:
            name = p.info.get("name") or "?"
            if name in _IGNORE_PROCS:
                continue
            rows.append({"name": name, "pid": p.pid, "cpu": p.cpu_percent(None) / ncpu,
                         "ram_mb": p.memory_info().rss / MB})
        except (psutil.Error, OSError):
            continue

    def group(key):
        agg: dict[str, dict] = {}
        for r in rows:
            a = agg.setdefault(r["name"], {"name": r["name"], "cpu": 0.0, "ram_mb": 0.0, "count": 0})
            a["cpu"] += r["cpu"]
            a["ram_mb"] += r["ram_mb"]
            a["count"] += 1
        return sorted(agg.values(), key=lambda a: -a[key])[:top_n]

    vm = psutil.virtual_memory()
    disks = []
    for part in psutil.disk_partitions(all=False):
        if "cdrom" in part.opts or not part.fstype:
            continue
        try:
            du = psutil.disk_usage(part.mountpoint)
        except (PermissionError, OSError):
            continue
        disks.append({"mount": part.mountpoint.rstrip("\\"), "free_gb": round(du.free / GB, 1),
                      "total_gb": round(du.total / GB, 1), "used_pct": du.percent})
    freq = None
    try:
        f = psutil.cpu_freq()
        freq = round(f.current) if f else None
    except Exception:
        pass
    gpus = _gpus()
    return {
        "cpu_pct": round(cpu, 1), "cpu_count": ncpu, "cpu_mhz": freq,
        "ram_pct": vm.percent, "ram_used_gb": round(vm.used / GB, 1), "ram_total_gb": round(vm.total / GB, 1),
        "gpu": gpus[0] if gpus else None, "gpus": gpus,
        "uptime_s": int(time.time() - psutil.boot_time()), "disks": disks,
        "top_cpu": [{"name": a["name"], "cpu_pct": round(a["cpu"], 1), "count": a["count"]} for a in group("cpu")],
        "top_ram": [{"name": a["name"], "ram_mb": int(a["ram_mb"]), "count": a["count"]} for a in group("ram_mb")],
    }


@tool(
    name="system_status",
    description=(
        "Live PC health: CPU load, RAM use, NVIDIA GPU load/temperature/VRAM, disk free space, uptime and the "
        "top processes by CPU and by RAM. Use for 'how's my PC doing', 'what's using my GPU/RAM', 'why is it "
        "laggy', disk space questions. Shows a system card. (Takes ~1 s to sample.)"
    ),
    params={"type": "object", "properties": {}, "required": []},
    category="info",
)
async def system_status(ctx: ToolContext) -> ToolResult:
    try:
        s = await ctx.run_sync(snapshot)
    except Exception as e:
        log.exception("system snapshot failed")
        return ToolResult.error(f"Could not read system status: {type(e).__name__}: {e}")
    await ctx.card("system", s)
    parts = [f"CPU {s['cpu_pct']:.0f}%", f"RAM {s['ram_pct']:.0f}% ({s['ram_used_gb']}/{s['ram_total_gb']} GB)"]
    for g in s["gpus"]:
        gp = f"GPU {g['name']}: {g['util']}%"
        if g.get("temp") is not None:
            gp += f", {g['temp']}°C"
        if g.get("vram_total"):
            gp += f", VRAM {g['vram_used'] / 1024:.1f}/{g['vram_total'] / 1024:.1f} GB"
        parts.append(gp)
    parts.append(f"up {fmt_duration(s['uptime_s'])}")
    lines = ["; ".join(parts)]
    if s["disks"]:
        lines.append("Disks free: " + ", ".join(f"{d['mount']} {d['free_gb']:.0f}/{d['total_gb']:.0f} GB"
                                                for d in s["disks"]))
    lines.append("Top CPU: " + ", ".join(f"{p['name']} {p['cpu_pct']:.1f}%" for p in s["top_cpu"]))
    lines.append("Top RAM: " + ", ".join(f"{p['name']} {p['ram_mb'] / 1024:.1f} GB" if p["ram_mb"] >= 1024
                                         else f"{p['name']} {p['ram_mb']} MB" for p in s["top_ram"]))
    return ToolResult.text("\n".join(lines))
