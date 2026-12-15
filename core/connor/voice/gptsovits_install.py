"""Install GPT-SoVITS v2Pro, the GPU engine behind Connor's character voices, or point Connor at an install that exists.

    python -m connor.voice.gptsovits_install [--force] [--remove] [--use <folder>]
    (or Install, Remove and Use an existing install in the Voice tab)

* Optional, and the biggest thing Connor can install: **8.2 GB to download, 14.1 GB on disk, about 23 GB free while
  it installs, an NVIDIA card, and about 1.9 GB of video memory while it speaks.** The UI says all of it before
  anything starts. Nothing is shipped in the release zip.
* What is fetched, onto this PC, each over HTTPS from its own host and checked against a pinned SHA-256:
    - the integrated package GPT-SoVITS-v2pro-20250604.7z from huggingface.co/lj1995/GPT-SoVITS-windows-package, at
      the pinned revision (the package brings its own Python, PyTorch and pretrained models);
    - 7zr.exe from github.com/ip7z/7zip (release 26.04), the small program that unpacks it.
  Nothing is installed into Connor's Python or anywhere global. It all goes into tools\\gpt-sovits\\ (the archive and
  7zr.exe pass through tools\\_downloads\\gpt-sovits\\ and are deleted when it is done). A .7z can't be opened by
  Python's standard library, which is why 7zr.exe is fetched.
* Order, and the first failure stops it: the pins are filled in, this is Windows with an NVIDIA card, the folder is
  free, there is room, 7zr.exe, the archive (with resume), its hash, the unpacking into tools\\gpt-sovits.partial, the
  marker, one rename. The marker .connor-gptsovits.json is written last: without it there is no install.
* Gradio's share-tunnel program (frpc_windows_amd64_v0.2) is left out when unpacking. Antivirus flags it, and it
  is only for a public share link, which Connor never opens.
* One install for both apps: whichever of Connor and the trainer app installs it first owns it; the other is pointed at
  it with a folder picker (tts.gptsovits_dir, checked by use_existing()). Connor never writes into a folder it was
  pointed at, and Remove only ever deletes its own tools\\gpt-sovits\\.
* Licences, shown before the install: GPT-SoVITS is MIT (RVC-Boss). The package bundles its own Python, PyTorch and
  pretrained models under their own licences, which Connor hasn't audited.
* Limits: the pinned package is the one for GeForce 40 series and older. A 50 series card needs the package built for
  it (GPT-SoVITS-v2pro-20250604-nvidia50.7z), which this version of Connor doesn't offer; point it at an install of
  that one instead.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from .. import paths

log = logging.getLogger(__name__)

PACKAGE = "GPT-SoVITS-v2pro-20250604"
VERSION = "v2Pro"
REPO = "lj1995/GPT-SoVITS-windows-package"
# The revision of that repo the hash below was read from (huggingface.co/api/models/<repo>, 2026-12-06). The archive is
# fetched at this revision, so a later push to the repo can't change what is installed.
REVISION = "c8b61d4f627d1f02e74c1ba158a4844051d2289f"
ARCHIVE = f"{PACKAGE}.7z"
ARCHIVE_URL = f"https://huggingface.co/{REPO}/resolve/{REVISION}/{ARCHIVE}"
ARCHIVE_SIZE = 8185086602
ARCHIVE_SHA256 = "bd60d0796553ff05d8568136e199c13e0dc22ebe2ed24273134e34ed6f215cd6"      # the LFS hash Hugging Face lists

# 7zr.exe, release 26.04 of 7-Zip. The hash is the digest GitHub lists for the release asset, the same as the copy
# in the benchmark folder.
SEVENZIP_URL = "https://github.com/ip7z/7zip/releases/download/26.04/7zr.exe"
SEVENZIP_SIZE = 602624
SEVENZIP_SHA256 = "256feca8e274e5da655e2a284fabafd9f554365eb164862089dacd4e8276d282"

ALLOWED_HOSTS = {"huggingface.co", "github.com"}
REDIRECT_SUFFIXES = (".huggingface.co", ".hf.co", ".githubusercontent.com")     # where they send the files on to
EXCLUDE = "frpc_windows_amd64_v0.2"                  # Gradio's share-tunnel binary: left out
MARKER = ".connor-gptsovits.json"
OWN_DIR = "gpt-sovits"

DOWNLOAD_MB = 8185          # decimal megabytes: ARCHIVE_SIZE. Shown as 8.2 GB
DISK_MB = 14100             # what it takes once installed: 14.1 GB
NEED_FREE_MB = 23000        # free while it installs: the archive and what is unpacked from it, and some room
GPU_MB = 1900               # video memory while it speaks and while it is loaded and idle (about 1.9 GB)
CUDA_CC_NEEDS_OTHER_PACKAGE = 12                     # compute capability 12 is the RTX 50 series

REQUIRED = ("runtime/python.exe", "api_v2.py", "GPT_SoVITS/pretrained_models/s1v3.ckpt",
            "GPT_SoVITS/pretrained_models/v2Pro/s2Gv2Pro.pth")
CHUNK = 1 << 20
EXTRACT_TIMEOUT_S = 2 * 3600

REAL_GPU = object()          # install(gpu=...): ask the driver. The tests pass a card, or None for no card
Progress = Callable[[dict], None]
Fetcher = Callable[[str, Path, int, str, Callable[[int], None]], None]
Extractor = Callable[[Path, Path, Path, Progress], None]


class InstallError(RuntimeError):
    pass


# --------------------------------------------------------------------------- what is installed
def own_dir(tools: Path | None = None) -> Path:
    return (tools or paths.TOOLS) / OWN_DIR


def read_marker(folder: Path) -> dict:
    """The marker's JSON, or {} when it is missing or isn't an object."""
    try:
        d = json.loads((Path(folder) / MARKER).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def package_dir(folder: Path) -> Path | None:
    """The folder with api_v2.py and runtime\\ that the marker names, or None. The name is only ever a plain
    folder name: a marker can't point Connor at some other place."""
    name = read_marker(folder).get("package")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,80}", name):
        return None
    return Path(folder) / name


def check_folder(folder: Path | str) -> dict:
    """-> {folder, package_dir, marker}. Raises InstallError with a sentence for the user. Reads, never writes."""
    f = Path(folder) if str(folder or "").strip() else None
    if f is None or not f.is_dir():
        raise InstallError("That folder doesn't exist.")
    marker = read_marker(f)
    if not marker:
        raise InstallError("That folder has no GPT-SoVITS install made by Connor or the trainer app "
                           f"(it has no {MARKER} file). Choose the folder that holds it.")
    if marker.get("version") != VERSION:
        raise InstallError(f"That install is GPT-SoVITS {marker.get('version') or 'of an unknown version'}. "
                           f"Connor's voices need {VERSION}.")
    pkg = package_dir(f)
    if pkg is None or not pkg.is_dir() or not all((pkg / r).is_file() for r in REQUIRED[:2]):
        raise InstallError("The GPT-SoVITS files in that folder are incomplete. Install it again, or choose another folder.")
    return {"folder": f, "package_dir": pkg, "marker": marker}


def use_existing(folder: Path | str) -> dict:
    """Is `folder` an install Connor can speak with? Same answer as check_folder; the caller saves the setting
    (tts.gptsovits_dir). Nothing is written, there or anywhere."""
    return check_folder(folder)


def installed(folder: Path | str | None = None, tools: Path | None = None) -> bool:
    """Cheap: read on every reply, so it trusts the marker and hashes nothing. `folder` is tts.gptsovits_dir; empty
    means Connor's own."""
    try:
        check_folder(str(folder).strip() if str(folder or "").strip() else own_dir(tools))
        return True
    except (InstallError, OSError):
        return False


def pinned() -> bool:
    return (bool(re.fullmatch(r"[0-9a-f]{40}", REVISION)) and bool(re.fullmatch(r"[0-9a-f]{64}", ARCHIVE_SHA256))
            and bool(re.fullmatch(r"[0-9a-f]{64}", SEVENZIP_SHA256)) and ARCHIVE_SIZE > 0 and SEVENZIP_SIZE > 0)


def check_pinned() -> None:
    if not pinned():
        raise InstallError("This copy of Connor can't check the GPT-SoVITS files yet, so it won't install them.")


def supported() -> bool:
    return sys.platform == "win32"


@functools.lru_cache(maxsize=1)
def gpu_info() -> dict | None:
    """{name, vram_mb, cc} of the first NVIDIA card, or None without one. The driver's own library, no other install."""
    if not supported():
        return None
    try:
        import ctypes
        cuda = ctypes.WinDLL("nvcuda.dll")
        if cuda.cuInit(0) != 0:
            return None
        n = ctypes.c_int()
        if cuda.cuDeviceGetCount(ctypes.byref(n)) != 0 or n.value < 1:
            return None
        dev = ctypes.c_int()
        cuda.cuDeviceGet(ctypes.byref(dev), 0)
        name = ctypes.create_string_buffer(128)
        cuda.cuDeviceGetName(name, 128, dev)
        major, total = ctypes.c_int(), ctypes.c_size_t()
        cuda.cuDeviceGetAttribute(ctypes.byref(major), 75, dev)          # compute capability, major
        cuda.cuDeviceTotalMem_v2(ctypes.byref(total), dev)
        return {"name": name.value.decode("utf-8", "replace"), "vram_mb": int(total.value // 2**20), "cc": int(major.value)}
    except (OSError, AttributeError, ValueError):
        return None


def check_gpu(gpu: dict | None) -> None:
    if gpu is None:
        raise InstallError("GPT-SoVITS needs an NVIDIA graphics card, and this PC doesn't have one that Connor can find. "
                           "Pocket speaks on the CPU instead.")
    if gpu.get("cc", 0) >= CUDA_CC_NEEDS_OTHER_PACKAGE:
        raise InstallError("This graphics card (RTX 50 series) needs a different GPT-SoVITS package, which this version of "
                           "Connor doesn't install. If you have one installed, use Use an existing install.")


# --------------------------------------------------------------------------- downloading
def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for b in iter(lambda: fp.read(CHUNK), b""):
            h.update(b)
    return h.hexdigest()


def _check_url(url: str, redirect: bool = False) -> None:
    u = urlparse(url)
    host = u.hostname or ""
    ok = host in ALLOWED_HOSTS or (redirect and host.endswith(REDIRECT_SUFFIXES))
    if u.scheme != "https" or not ok:
        raise InstallError(f"refusing to download from {url!r} (HTTPS from the official host only)")


class _Redirects(urllib.request.HTTPRedirectHandler):
    """The hosts send their files on to a storage host of their own: follow only that, over HTTPS."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl, redirect=True)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, start: int = 0, timeout: float = 60):
    """The response for `url`, from byte `start` on (HTTP Range)."""
    _check_url(url)
    headers = {"User-Agent": "Connor-gptsovits-install"}
    if start:
        headers["Range"] = f"bytes={start}-"
    return urllib.request.build_opener(_Redirects).open(urllib.request.Request(url, headers=headers), timeout=timeout)


def _range_start(resp) -> int | None:
    m = re.match(r"bytes (\d+)-", str(getattr(resp, "headers", {}).get("Content-Range") or ""))
    return int(m.group(1)) if m else None


def fetch(url: str, dest: Path, size: int, digest: str, progress: Callable[[int], None]) -> None:
    """`url` into `dest`, checked against `size` and `digest`. A valid file already there is kept. A half-done
    download (dest.part) carries on where it stopped; one that fails its hash is deleted."""
    digest = digest.lower()
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_file():
        if dest.stat().st_size == size and sha256(dest) == digest:
            progress(size)
            return
        dest.unlink()
    part = dest.with_name(dest.name + ".part")
    have = part.stat().st_size if part.is_file() else 0
    if have > size:
        part.unlink()
        have = 0
    try:
        if have < size:
            with _open(url, start=have) as r:
                resumed = have > 0 and getattr(r, "status", 200) == 206 and _range_start(r) == have
                if have and not resumed:
                    have = 0                       # the server sent the whole file again
                done = have
                with open(part, "ab" if resumed else "wb") as fp:
                    while True:
                        b = r.read(CHUNK)
                        if not b:
                            break
                        done += len(b)
                        if done > size:
                            raise InstallError("The download was larger than expected.")
                        fp.write(b)
                        progress(done)
    except InstallError:
        part.unlink(missing_ok=True)
        raise
    except (OSError, urllib.error.URLError) as e:         # the .part stays: Install again carries on
        raise InstallError(f"The download stopped ({type(e).__name__}). Try Install again to carry on.") from e
    if part.stat().st_size != size or sha256(part) != digest:
        part.unlink(missing_ok=True)
        raise InstallError("The download didn't match its checksum, so it was deleted.")
    os.replace(part, dest)


# --------------------------------------------------------------------------- unpacking
def sevenzip_argv(exe: Path, archive: Path, target: Path) -> list[str]:
    return [str(exe), "x", str(archive), f"-o{target}", "-y", "-bso0", "-bse1", "-bsp1", f"-xr!{EXCLUDE}"]


def extract_7z(exe: Path, archive: Path, target: Path, progress: Progress) -> None:
    """7zr.exe, hidden, in a job that dies with Connor. Progress from its percentage output."""
    from .. import winproc
    job = winproc.Job()
    try:
        proc = winproc.spawn(sevenzip_argv(exe, archive, target), env=winproc.child_env(), job=job,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        timer = threading.Timer(EXTRACT_TIMEOUT_S, proc.kill)
        timer.start()
        tail = b""
        last = -1
        out = proc.stdout
        assert out is not None
        try:
            while True:
                b = out.read(256)
                if not b:
                    break
                tail = (tail + b)[-400:]
                hits = re.findall(rb"(\d{1,3})%", b)
                if hits and int(hits[-1]) != last:
                    last = int(hits[-1])
                    progress({"stage": "extract", "percent": round(65 + 33 * min(last, 100) / 100, 1),
                              "message": f"unpacking the voice engine: {min(last, 100)} %"})
            code = proc.wait()
        finally:
            timer.cancel()
            out.close()
    finally:
        job.close()
    if code != 0:
        log.warning("7zr exited with %s: %s", code, tail.decode("utf-8", "replace")[-300:])
        raise InstallError("The voice engine couldn't be unpacked. Check there is room on the disk and try Install again; "
                           "the details are in Connor's log.")


# --------------------------------------------------------------------------- install / remove
def _folder_mb(folder: Path) -> int:
    return round(sum(p.stat().st_size for p in folder.rglob("*") if p.is_file()) / 2**20)


def install(force: bool = False, progress: Progress | None = None, tools: Path | None = None,
            fetch_fn: Fetcher | None = None, extract_fn: Extractor | None = None, gpu: object = REAL_GPU,
            free_bytes: int | None = None) -> dict:
    """-> {ok, skipped, size_mb, path}. Raises InstallError. Nothing is touched until the pins are filled in, the
    PC has an NVIDIA card and there is room. `fetch_fn`, `extract_fn`, `gpu` and `free_bytes` are for the tests."""
    progress = progress or (lambda d: None)
    tools = tools or paths.TOOLS
    fetch_fn = fetch_fn or fetch
    extract_fn = extract_fn or extract_7z
    check_pinned()
    if not supported():
        raise InstallError("GPT-SoVITS runs on Windows only.")
    check_gpu(gpu_info() if gpu is REAL_GPU else gpu)       # type: ignore[arg-type]
    final = own_dir(tools)
    partial = final.with_name(OWN_DIR + ".partial")
    downloads = tools / "_downloads" / OWN_DIR

    def result(skipped: bool) -> dict:
        return {"ok": True, "skipped": skipped, "path": str(final), "size_mb": _folder_mb(final)}

    if installed(None, tools) and not force:
        progress({"stage": "done", "percent": 100, "message": "already installed"})
        return result(True)
    if final.exists() and not read_marker(final):
        # Something is there that this install didn't make: it is not Connor's to replace.
        if any(final.iterdir()):
            raise InstallError("The folder tools\\gpt-sovits already holds something that isn't a GPT-SoVITS install made "
                               "by Connor. Move it away, then try Install again.")
    progress({"stage": "check", "percent": 0, "message": "checking free disk space"})
    have = 0
    part = downloads / (ARCHIVE + ".part")
    for p in (downloads / ARCHIVE, part):
        if p.is_file():
            have = max(have, p.stat().st_size)
    need = DISK_MB * 10**6 + max(0, ARCHIVE_SIZE - have) + (1 << 30)
    if free_bytes is None:
        tools.mkdir(parents=True, exist_ok=True)
        free_bytes = shutil.disk_usage(tools).free
    if free_bytes < need:
        raise InstallError(f"Not enough disk space: about {NEED_FREE_MB / 1000:.0f} GB needed while it installs, "
                           f"{free_bytes / 1e9:.1f} GB free.")

    seven = downloads / "7zr.exe"
    archive = downloads / ARCHIVE
    progress({"stage": "download", "percent": 1, "message": "downloading the unpacking program"})
    fetch_fn(SEVENZIP_URL, seven, SEVENZIP_SIZE, SEVENZIP_SHA256, lambda n: None)
    last = [0.0]

    def tick(done: int) -> None:
        now = time.monotonic()
        if now - last[0] > 0.5 or done >= ARCHIVE_SIZE:
            last[0] = now
            progress({"stage": "download", "percent": round(3 + 57 * done / ARCHIVE_SIZE, 1),
                      "message": f"downloading the voice engine: {done / 1e9:.1f} / {ARCHIVE_SIZE / 1e9:.1f} GB"})

    fetch_fn(ARCHIVE_URL, archive, ARCHIVE_SIZE, ARCHIVE_SHA256, tick)
    # (fetch has already hashed the archive, a kept one included, and deleted any that didn't match)
    progress({"stage": "extract", "percent": 65, "message": "unpacking the voice engine"})
    shutil.rmtree(partial, ignore_errors=True)
    try:
        partial.mkdir(parents=True)
        extract_fn(seven, archive, partial, progress)
        pkg = partial / PACKAGE
        missing = [r for r in REQUIRED if not (pkg / r).is_file()]
        if missing:
            raise InstallError("The voice engine unpacked, but it is missing files. Try Install again.")
        (partial / MARKER).write_text(json.dumps({
            "format": 1, "app": "connor", "package": PACKAGE, "version": VERSION, "source": ARCHIVE_URL, "revision": REVISION,
            "sha256": ARCHIVE_SHA256, "installed": time.strftime("%Y-%m-%d %H:%M:%S")}), encoding="utf-8")
        if final.exists():
            shutil.rmtree(final)
        os.replace(partial, final)
    finally:
        shutil.rmtree(partial, ignore_errors=True)
    shutil.rmtree(downloads, ignore_errors=True)               # the archive's 8 GB goes back
    r = result(False)
    progress({"stage": "done", "percent": 100, "message": f"installed ({r['size_mb'] / 1024:.1f} GB on disk)"})
    return r


def uninstall(progress: Progress | None = None, tools: Path | None = None) -> dict:
    """Delete Connor's own tools\\gpt-sovits\\ (and a half-done install and its downloads), never a folder Connor was
    pointed at, and never anything under data\\ (the voices). The caller must have stopped the server first."""
    progress = progress or (lambda d: None)
    tools = tools or paths.TOOLS
    final = own_dir(tools)
    progress({"stage": "remove", "percent": 10, "message": "removing the voice engine"})
    try:
        for d in (final, final.with_name(OWN_DIR + ".partial"), tools / "_downloads" / OWN_DIR):
            if d.exists():
                shutil.rmtree(d)
    except OSError as e:
        raise InstallError("The voice engine's files are in use. Choose another voice, or close Connor, then try again.") from e
    progress({"stage": "done", "percent": 100, "message": "removed"})
    return {"ok": True, "removed": True}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Install or remove GPT-SoVITS for Connor's character voices")
    ap.add_argument("--force", action="store_true", help="install again even if present")
    ap.add_argument("--remove", action="store_true", help="remove Connor's own install (tools\\gpt-sovits)")
    ap.add_argument("--use", metavar="FOLDER", help="check that FOLDER holds an install Connor can use; installs nothing")
    a = ap.parse_args(argv)
    say = lambda d: print(f"[{d['stage']}] {d['message']}", flush=True)       # noqa: E731
    try:
        if a.use:
            r = {k: str(v) for k, v in use_existing(a.use).items() if k != "marker"}
        else:
            r = uninstall(progress=say) if a.remove else install(a.force, progress=say)
    except Exception as e:
        print(f"failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
