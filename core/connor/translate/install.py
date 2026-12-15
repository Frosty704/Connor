"""Install a local translator: llama-server (llama.cpp, Vulkan build), shared, and one model.

    python -m connor.translate.install [gemma|translategemma] [--force]

* Optional: Connor runs fine without these files, they only matter once a local engine is chosen.
  Each model installs on its own, on demand. The first one also brings the server.
* Everything stays inside Connor: downloads go to tools\\_downloads\\, the result to tools\\translate\\
  (gitignored). The server is built in a new, empty directory that replaces the old one when it is
  complete, and a `.installed` marker says it's whole. A model only reaches its final path verified.
* Verification: pinned HTTPS URLs and SHA-256 hashes. Only the files llama-server needs are taken
  from the archive, by name.
* Idempotent: files already in place are hashed and kept, nothing is downloaded for them.
* Free space is checked before anything large is written.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
import sys
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from .. import paths

log = logging.getLogger(__name__)

SERVER_URL = "https://github.com/ggml-org/llama.cpp/releases/download/b12137/llama-b12137-bin-win-vulkan-x64.zip"
SERVER_SIZE = 37677976
SERVER_SHA256 = "6c30af8aa3ac882cd409a13f912d2f69858d05e8f9d7a4ff6d7e361d487e02b1"
ALLOWED_HOSTS = {"github.com", "huggingface.co"}

SERVER_CORE = ("llama-server.exe", "llama-server-impl.dll", "llama-common.dll", "llama.dll", "mtmd.dll", "ggml.dll",
               "ggml-base.dll", "ggml-vulkan.dll", "libomp.dll", "LICENSE-LLVM-OpenMP")
CPU_BACKENDS = ("x64", "sse42", "sandybridge", "ivybridge", "piledriver", "haswell", "skylakex", "cannonlake",
                "cascadelake", "cooperlake", "icelake", "alderlake", "sapphirerapids", "zen4")
SERVER_FILES = SERVER_CORE + tuple(f"ggml-cpu-{b}.dll" for b in CPU_BACKENDS)
SERVER_DIGEST = "0816c974b25d0d412309a37e2702479474d0864905538ee95e86bd16ddbd46b3"    # server_digest() of SERVER_FILES

FREE_MARGIN = 1 << 30         # left free after the install
CHUNK = 1 << 20

Progress = Callable[[dict], None]


class InstallError(RuntimeError):
    pass


@dataclass(frozen=True)
class Model:
    id: str                   # the translate service's engine id
    name: str                 # what the user reads
    file: str
    url: str
    size: int
    sha256: str
    disk_gb: float            # shown in the UI
    gpu_gb: float             # shown in the UI, measured per process after a run of real lines


_GEMMA_FILE = "gemma-4-E2B-it-Q4_K_M.gguf"
_TG_FILE = "translategemma-4b-it.Q4_K_M.gguf"
MODELS: dict[str, Model] = {
    "gemma": Model(
        "gemma", "Gemma 4", _GEMMA_FILE,
        f"https://huggingface.co/unsloth/gemma-4-E2B-it-GGUF/resolve/0314792d7f1f7e229411f620751375812bb9faf2/{_GEMMA_FILE}",
        3106738272, "740185b21d22ceb83a11c3aa62ad5842ef32c70f6096d756bbee85a1e4ec34b8",
        3.1, 1.6),            # 1541 MB loaded, 1634 MB after a run
    "translategemma": Model(
        "translategemma", "TranslateGemma", _TG_FILE,
        f"https://huggingface.co/mradermacher/translategemma-4b-it-GGUF/resolve/d37868f759d2f817a43d28dd80cf9f982ffa62fd/{_TG_FILE}",
        2489909760, "81200d03e843d2ec1ece6eeafe7d13cb6e5211e1fcd336ade55790b683a08330",
        2.4, 2.6),            # 2540 MB loaded, 2646 MB after a run
}


@dataclass(frozen=True)
class Files:
    root: Path
    server: Path
    model: Path
    marker: Path


def files(tools: Path | None = None, model: str = "gemma") -> Files:
    root = (tools or paths.TOOLS) / "translate"
    return Files(root, root / "llama" / "llama-server.exe", root / "models" / MODELS[model].file, root / ".installed")


def installed(model: str = "gemma", tools: Path | None = None) -> bool:
    """Cheap: called by status polling, so it trusts the marker and hashes nothing."""
    f = files(tools, model)
    try:
        return f.marker.is_file() and f.server.is_file() and f.model.stat().st_size == MODELS[model].size
    except OSError:
        return False


def _check_url(url: str) -> None:
    u = urlparse(url)
    if u.scheme != "https" or u.hostname not in ALLOWED_HOSTS:
        raise InstallError(f"refusing to download from {url!r} (HTTPS from the official hosts only)")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for b in iter(lambda: fp.read(CHUNK), b""):
            h.update(b)
    return h.hexdigest()


def server_digest(folder: Path, names: tuple[str, ...] = SERVER_FILES) -> str:
    """One hash over the files, so a folder can be checked without its archive."""
    h = hashlib.sha256()
    for name in sorted(names):
        h.update(f"{name}:{sha256(folder / name)}\n".encode())
    return h.hexdigest()


def server_ok(folder: Path) -> bool:
    return all((folder / n).is_file() for n in SERVER_FILES) and server_digest(folder) == SERVER_DIGEST


def need_space(path: Path, size: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(path).free
    if free < size + FREE_MARGIN:
        raise InstallError(f"Not enough disk space: {(size + FREE_MARGIN) / 2**30:.1f} GB needed, "
                           f"{free / 2**30:.1f} GB free.")


def download(url: str, dest: Path, size: int, digest: str, progress: Progress, what: str) -> None:
    """To `dest`, verified. A valid file already there is kept."""
    _check_url(url)
    if dest.exists():
        if dest.stat().st_size == size and sha256(dest) == digest:
            return
        dest.unlink()
    need_space(dest.parent, size)
    tmp = dest.with_suffix(dest.suffix + ".part")
    done, last = 0, 0.0
    req = urllib.request.Request(url, headers={"User-Agent": "Connor-translate-install"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as fp:
            while True:
                b = r.read(CHUNK)
                if not b:
                    break
                fp.write(b)
                done += len(b)
                now = time.monotonic()
                if now - last > 0.5:
                    last = now
                    progress({"stage": "download", "percent": round(100 * done / size, 1),
                              "message": f"downloading {what}: {done / 1e6:.0f} / {size / 1e6:.0f} MB"})
        progress({"stage": "verify", "percent": 100, "message": f"checking {what}"})
        if tmp.stat().st_size != size or sha256(tmp) != digest:
            raise InstallError(f"The {what} download didn't match its checksum.")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def unpack_server(archive: Path, target: Path) -> None:
    """Only the listed files, read by name, into `target`, which must not exist yet."""
    if target.exists():
        raise InstallError(f"{target} already exists")
    target.mkdir(parents=True)
    with zipfile.ZipFile(archive) as z:
        have = set(z.namelist())
        for name in SERVER_FILES:
            if name not in have:
                raise InstallError(f"The archive has no {name}.")
            with z.open(name) as src, open(target / name, "wb") as dst:
                shutil.copyfileobj(src, dst)


def install_server(f: Files, tools: Path, progress: Progress) -> None:
    final = f.server.parent
    progress({"stage": "check", "percent": 0, "message": "checking the translator program"})
    if not (final.is_dir() and server_ok(final)):
        f.marker.unlink(missing_ok=True)      # the other model can't run while its server is replaced
        archive = tools / "_downloads" / SERVER_URL.rsplit("/", 1)[1]
        download(SERVER_URL, archive, SERVER_SIZE, SERVER_SHA256, progress, "translator program")
        partial = final.with_name("llama.partial")
        if partial.exists():
            shutil.rmtree(partial)
        unpack_server(archive, partial)
        if server_digest(partial) != SERVER_DIGEST:
            shutil.rmtree(partial, ignore_errors=True)
            raise InstallError("The translator program didn't match its checksum.")
        if final.exists():
            shutil.rmtree(final)
        os.replace(partial, final)
        archive.unlink(missing_ok=True)
    if not f.marker.is_file():
        f.marker.write_text(json.dumps({"server": SERVER_URL, "server_digest": SERVER_DIGEST,
                                        "installed": time.strftime("%Y-%m-%d %H:%M:%S")}))


def install_model(m: Model, f: Files, tools: Path, progress: Progress) -> None:
    progress({"stage": "check", "percent": 0, "message": f"checking {m.name}"})
    if f.model.is_file() and f.model.stat().st_size == m.size and sha256(f.model) == m.sha256:
        return
    part = tools / "_downloads" / m.file
    download(m.url, part, m.size, m.sha256, progress, m.name)
    f.model.parent.mkdir(parents=True, exist_ok=True)
    os.replace(part, f.model)


def install(model: str = "gemma", force: bool = False, progress: Progress | None = None,
            tools: Path | None = None) -> dict:
    """-> {ok, skipped, size_mb}. Raises InstallError."""
    progress = progress or (lambda d: None)
    tools = tools or paths.TOOLS
    m = MODELS[model]
    f = files(tools, model)
    if installed(model, tools) and not force:
        progress({"stage": "done", "percent": 100, "message": "already installed"})
        return {"ok": True, "skipped": True, "size_mb": round(_folder_size(f.root) / 1e6)}
    install_server(f, tools, progress)
    install_model(m, f, tools, progress)
    mb = round(_folder_size(f.root) / 1e6)
    progress({"stage": "done", "percent": 100, "message": f"installed ({mb} MB)"})
    return {"ok": True, "skipped": False, "size_mb": mb}


def _folder_size(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Install one of Connor's local translators")
    ap.add_argument("model", nargs="?", default="gemma", choices=sorted(MODELS))
    ap.add_argument("--force", action="store_true", help="check every file again, and fetch what is wrong or missing")
    a = ap.parse_args(argv)
    try:
        r = install(a.model, a.force, progress=lambda d: print(f"[{d['stage']}] {d['message']}", flush=True))
    except Exception as e:
        print(f"install failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
