"""Dev check of Connor's GPT-SoVITS engine (core\\connor\\voice\\tts_gptsovits.py) against a REAL install. Uses the GPU.

    core\\.venv\\Scripts\\python -X utf8 scripts\\dev\\gsv_check.py --folder <folder that holds the package folder>
        --package GPT-SoVITS-v2pro-20250604 --gpt <a.ckpt> --sovits <a.pth> --ref <ref.wav> --ref-text-file <ref.txt>
        [--gpt2 <b.ckpt> --sovits2 <b.pth>] [--out <folder for the samples>] [--passes 1]

What it does, in order, and prints as JSON at the end:
  1. refuses to run while SteamVR (vrserver.exe) runs: it would take the GPU from the owner's headset;
  2. starts the server the way Connor does (warm) and times it; shows the cores and priority it was limited to, and that
     it listens on 127.0.0.1 only;
  3. speaks the run 2 probe texts (tts-bench results.md, "what text does Connor need for times") through gsv_text,
     with the time to first audio, the total, the audio length and the CPU of the server's process tree for each;
  4. changes voice (needs --gpt2 and --sovits2) and times it;
  5. cancels a long sentence after its first chunk and watches the server: how long until it stops working, and how
     long a request that follows straight away takes;
  6. lets it go idle and checks the server is gone and the video memory is back;
  7. checks that nothing under the install changed (a listing of every file's size and time, before and after) and that
     no process of the install is left.
The samples are written to --out (a folder of your own, outside the repo). It reads the
install and the voice's files and writes nothing there. The reference clip's text is read from a file, so this script
holds no character content.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "core"))

import psutil  # noqa: E402

from connor.voice import gptsovits_install, gsv_text, tts_gptsovits, voicepack  # noqa: E402
from connor.voice.tts_base import TTSOptions  # noqa: E402

PROBES = [                                   # tts-bench scripts/time_probe.py, then bench.py's VARIANTS
    "It's 3:18 AM and 72 degrees.",
    "It's 3:18 a.m. and 72 degrees.",
    "It's three eighteen A M and 72 degrees.",
    "It's three eighteen in the morning and 72 degrees.",
    "It's three eighteen in the morning and seventy two degrees.",
    "It's three eighteen A M and seventy two degrees.",
    "It's 3:18 in the morning and seventy two degrees.",
    "It's three eighteen and seventy two degrees.",
    "Okay, I'll remind you at seven thirty tomorrow morning to call the dentist, and I've also added milk and eggs to your shopping list.",
]


class DevPack(voicepack.VoicePack):
    """A voice made of files wherever they are (not a .connorvoice folder): the dev check only."""

    def __init__(self, vid: str, gpt: Path, sovits: Path, ref: Path, ref_text: str):
        super().__init__(id=vid, name=vid, engine="gptsovits", path=gpt.parent, manifest={})
        self._g = {"gpt": gpt, "sovits": sovits, "ref_audio": ref, "ref_text": ref_text, "ref_lang": "en", "text_lang": "en"}

    def gsv(self):
        return self._g


def gpu_used_mib() -> int | None:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=20).stdout.split()
        return int(out[0])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def tree(pid: int) -> list[psutil.Process]:
    if not pid or pid < 1:
        return []
    try:
        p = psutil.Process(pid)
        return [p] + p.children(recursive=True)
    except psutil.Error:
        return []


class Poller(threading.Thread):
    """CPU of the server's process tree, every 50 ms, in percent of one core summed (as the benchmark counted it)."""

    def __init__(self, get_pid):
        super().__init__(daemon=True)
        self.get_pid, self.samples, self.stop_ev, self.procs = get_pid, [], threading.Event(), {}

    def run(self):
        while not self.stop_ev.is_set():
            c = 0.0
            for pr in tree(self.get_pid() or -1):
                try:
                    c += (self.procs.setdefault(pr.pid, pr)).cpu_percent(None)
                except psutil.Error:
                    pass
            self.samples.append((time.monotonic(), c))
            time.sleep(0.05)

    def window(self, t0: float, t1: float) -> list[float]:
        return [c for t, c in self.samples if t0 <= t <= t1]

    def peak(self, t0: float, t1: float, width: float = 0.5) -> float:
        """The busiest `width` seconds in [t0, t1]: single 50 ms samples are too jittery to quote (a 4-core cap showed
        samples above 400 %)."""
        s = [(t, c) for t, c in self.samples if t0 - width <= t <= t1]
        best = 0.0
        for i, (t, _) in enumerate(s):
            if t < t0:
                continue
            w = [c for u, c in s[:i + 1] if u > t - width]
            best = max(best, statistics.mean(w))
        return best

    def stop(self):
        self.stop_ev.set()
        self.join()


def snapshot(root: Path) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    stack = [str(root)]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    else:
                        try:
                            st = e.stat(follow_symlinks=False)
                            out[e.path] = (st.st_size, st.st_mtime_ns)
                        except OSError:
                            pass
        except OSError:
            pass
    return out


def write_wav(path: Path, pcm: bytes, rate: int) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)


async def speak(prov, voice: str, text: str, poller: Poller):
    t0 = time.monotonic()
    first = None
    chunks = []
    async for c in prov.synthesize_stream(text, voice, TTSOptions()):
        if first is None:
            first = time.monotonic() - t0
        chunks.append(c)
    total = time.monotonic() - t0
    pcm = b"".join(chunks)
    secs = len(pcm) / 2 / prov.sample_rate
    cpu = poller.window(t0, t0 + total)
    return {"first_audio_s": round(first or total, 2), "total_s": round(total, 2), "audio_s": round(secs, 2),
            "rtf": round(total / secs, 2) if secs else None, "cpu_mean_pct": round(statistics.mean(cpu), 0) if cpu else None,
            "cpu_peak_pct": round(poller.peak(t0, t0 + total), 0) if cpu else None,
            "cpu_peak_sample_pct": round(max(cpu), 0) if cpu else None}, pcm


async def main(a) -> int:
    if any((p.info["name"] or "").lower() == "vrserver.exe" for p in psutil.process_iter(["name"])):
        print("SteamVR (vrserver.exe) is running: not touching the GPU. Close it and run this again.")
        return 2
    folder = Path(a.folder)
    pkg = folder / a.package
    out_dir = Path(a.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    ref_text = Path(a.ref_text_file).read_text(encoding="utf-8").strip()
    real_marker = gptsovits_install.read_marker
    gptsovits_install.read_marker = lambda f: {"package": a.package, "version": "v2Pro"} if Path(f) == folder else real_marker(f)
    packs = {"a": DevPack("a", Path(a.gpt), Path(a.sovits), Path(a.ref), ref_text)}
    if a.gpt2 and a.sovits2:
        packs["b"] = DevPack("b", Path(a.gpt2), Path(a.sovits2), Path(a.ref), ref_text)
    work = out_dir / "work"
    prov = tts_gptsovits.GptSovitsTTS(
        folder=lambda: str(folder), chosen=lambda: True, chosen_voice=lambda: "a", work=work,
        get_voice=lambda vid: packs.get(vid), idle_s=600.0,
        make_server=lambda pkg, cfg, wk: tts_gptsovits.GsvServer(pkg, cfg, wk, threads=a.threads))
    rep_threads = a.threads
    rep: dict = {"threads": rep_threads, "gpu_before_mib": gpu_used_mib(), "gpu": gptsovits_install.gpu_info()}
    before = snapshot(pkg)
    rep["files_in_install"] = len(before)
    poller = Poller(lambda: prov._srv.proc.pid if prov._srv and prov._srv.proc else None)
    poller.start()
    try:
        # 2. start
        t0 = time.monotonic()
        ok = await prov.ensure_ready(timeout=240)
        rep["start"] = {"ready": ok, "seconds": round(time.monotonic() - t0, 1), "error": prov.error, "available": prov.available()}
        if not ok:
            print(json.dumps(rep, indent=1))
            return 1
        srv = prov._srv
        main_p = psutil.Process(srv.proc.pid)
        kids = main_p.children(recursive=True)
        rep["process"] = {"pid": main_p.pid, "affinity": main_p.cpu_affinity(), "nice": main_p.nice(), "children": len(kids),
                          "children_affinity": sorted({tuple(k.cpu_affinity()) for k in kids}) if kids else [],
                          "argv": main_p.cmdline()[1:]}
        listening = sorted({(c.laddr.ip, c.laddr.port) for pr in tree(main_p.pid) for c in pr.net_connections(kind="inet")
                            if c.status == psutil.CONN_LISTEN})
        rep["process"]["listening"] = [f"{ip}:{port}" for ip, port in listening]
        rep["process"]["loopback_only"] = bool(listening) and all(ip == "127.0.0.1" for ip, _ in listening)
        await asyncio.sleep(1.0)
        rep["gpu_loaded_mib"] = gpu_used_mib()
        rep["gpu_delta_mib"] = (rep["gpu_loaded_mib"] - rep["gpu_before_mib"]) if rep["gpu_loaded_mib"] and rep["gpu_before_mib"] else None

        # 3. the probes
        await speak(prov, "a", "Warm up.", poller)
        rows = []
        for n in range(a.passes):
            for i, text in enumerate(PROBES):
                pieces = gsv_text.normalise(text)
                m, pcm = await speak(prov, "a", text, poller)
                write_wav(out_dir / f"probe_{i}_{n}.wav", pcm, prov.sample_rate)
                rows.append({"text": text, "pieces": pieces, **m})
        rep["probes"] = rows
        rep["probes_summary"] = {
            "rtf_median": statistics.median(r["rtf"] for r in rows if r["rtf"]),
            "first_audio_median_s": statistics.median(r["first_audio_s"] for r in rows),
            "cpu_mean_median_pct": statistics.median(r["cpu_mean_pct"] for r in rows if r["cpu_mean_pct"] is not None),
            "cpu_peak_max_pct": max(r["cpu_peak_pct"] for r in rows if r["cpu_peak_pct"] is not None),
            "total_s_median": statistics.median(r["total_s"] for r in rows),
            "audio_s_total": round(sum(r["audio_s"] for r in rows), 1), "time_s_total": round(sum(r["total_s"] for r in rows), 1),
            "sample_rate": prov.sample_rate}

        # 4. changing voice
        if "b" in packs:
            sw = []
            for vid in ("b", "a", "b"):
                m, _ = await speak(prov, vid, "Short check.", poller)
                sw.append({"to": vid, "switch_s": round(prov.last_switch_s or 0, 2), **m})
            rep["voice_switch"] = sw

        # 5. cancel
        long_text = PROBES[-1]
        base, _ = await speak(prov, "a", long_text, poller)
        short_base, _ = await speak(prov, "a", "Short check.", poller)
        cancels = []
        for _ in range(3):
            gen = prov.synthesize_stream(long_text, "a", TTSOptions())
            await gen.__anext__()
            tc = time.monotonic()
            await gen.aclose()
            closed_s = time.monotonic() - tc
            idle_at = None
            quiet = 0
            deadline = tc + 15
            while time.monotonic() < deadline:
                await asyncio.sleep(0.05)
                recent = poller.window(time.monotonic() - 0.2, time.monotonic())
                quiet = quiet + 1 if recent and statistics.mean(recent) < 15 else 0
                if quiet >= 6:
                    idle_at = time.monotonic() - tc - 0.3
                    break
            m, _ = await speak(prov, "a", "Short check.", poller)
            cancels.append({"aclose_s": round(closed_s, 3), "server_quiet_after_s": round(idle_at, 2) if idle_at is not None else None,
                            "next_request_first_audio_s": m["first_audio_s"], "next_request_total_s": m["total_s"]})
        immediate = []
        for _ in range(5):                    # no waiting for the server to go quiet: the next request comes straight away
            gen = prov.synthesize_stream(long_text, "a", TTSOptions())
            await gen.__anext__()
            await gen.aclose()
            try:
                m, pcm = await speak(prov, "a", "Short check.", poller)
                immediate.append({"ok": True, "first_audio_s": m["first_audio_s"], "total_s": m["total_s"], "audio_s": m["audio_s"]})
            except Exception as e:           # noqa: BLE001 - this is what the check is for
                immediate.append({"ok": False, "error": f"{type(e).__name__}: {e}"})
        rep["cancel"] = {"uncancelled_long_sentence": base, "short_baseline": short_base, "runs": cancels,
                         "straight_after": immediate, "cancel_settle_s_in_use": tts_gptsovits.CANCEL_SETTLE_S}

        # 6. idle
        used_loaded = gpu_used_mib()
        prov._idle_s = 1.0
        await asyncio.sleep(1.5)
        await prov.tick()
        await asyncio.sleep(2.0)
        rep["idle_stop"] = {"server_gone": prov._srv is None and not psutil.pid_exists(main_p.pid),
                            "gpu_used_loaded_mib": used_loaded, "gpu_used_after_mib": gpu_used_mib()}
    finally:
        poller.stop()
        await prov.close()
    # 7. nothing changed, nothing left
    await asyncio.sleep(1.0)
    after = snapshot(pkg)
    rep["install_changes"] = {"added": sorted(set(after) - set(before))[:20], "removed": sorted(set(before) - set(after))[:20],
                              "changed": sorted(k for k in before.keys() & after.keys() if before[k] != after[k])[:20]}
    left = []
    for pr in psutil.process_iter(["pid", "exe"]):
        try:
            if str(pr.info["exe"] or "").lower().startswith(str(pkg).lower()):
                left.append(pr.info["pid"])
        except psutil.Error:
            pass
    rep["processes_left"] = left
    rep["gpu_final_mib"] = gpu_used_mib()
    print(json.dumps(rep, indent=1, default=str))
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--folder", required=True)
    ap.add_argument("--package", default=gptsovits_install.PACKAGE)
    ap.add_argument("--gpt", required=True)
    ap.add_argument("--sovits", required=True)
    ap.add_argument("--gpt2")
    ap.add_argument("--sovits2")
    ap.add_argument("--ref", required=True)
    ap.add_argument("--ref-text-file", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--passes", type=int, default=1)
    ap.add_argument("--threads", type=int, default=tts_gptsovits.THREADS, help="the thread and core cap (default: Connor's 4)")
    sys.exit(asyncio.run(main(ap.parse_args())))
