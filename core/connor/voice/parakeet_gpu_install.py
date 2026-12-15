"""Install the "parakeet_gpu" STT engine: NeMo-Speech.cpp's server, CUDA build, and its model.

    python -m connor.voice.parakeet_gpu_install [--force] [--from <folder>]
    (or scripts\\install-parakeet-gpu.ps1)

* Optional, and separate from the CPU engine: nothing here is shared with parakeet_install.py.
* Everything stays inside Connor: downloads go to tools\\_downloads\\, the server to tools\\nemo-speech\\, the
  model to models\\parakeet-gpu\\ (all gitignored). The server is built in a new folder that replaces the old
  one when complete, the model reaches its final path verified, and a ".installed" marker is written last.
* Verification: pinned HTTPS URLs, sizes and SHA-256 for both downloads, one digest over the server's files,
  and a hash of the finished model.
* NVIDIA publishes no GGUF of this model, only a 2.5 GB .nemo, so the model is built here from that
  (parakeet_gguf.py, numpy only, under a minute) and the .nemo is deleted. The result matches what NVIDIA's own
  converter writes in every byte but the position table, a computed table where those small differences
  didn't change accuracy. The hash skips that table: its last digits can vary with the CPU.
* --from takes the .nemo, or a finished model, from a folder already on this PC, through the same checks.
* Weights: NVIDIA Open Model License, downloaded and converted by the user. Server: Apache-2.0; its archive
  carries the CUDA runtime under NVIDIA's EULA.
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
import zipfile
from pathlib import Path

from .. import paths
from ..translate.install import InstallError, Progress, download, need_space, sha256
from . import parakeet_gguf

log = logging.getLogger(__name__)

VERSION = "0.3.0"
_ZIP = f"nemo-speech-{VERSION}-windows-x86_64-cuda"
RUNTIME_URL = f"https://github.com/NVIDIA/NeMo-Speech.cpp/releases/download/v{VERSION}/{_ZIP}.zip"
RUNTIME_SIZE = 508625181
RUNTIME_SHA256 = "d0d32ae1bf6ee0534767a47b2aa0e9e2ff6fe39643465c0baae9301d04f6ed42"
RUNTIME_DIGEST = "455c66e08136b5491730b39893ef61d6786e1e956ae71145a08b21eb2b0b9043"    # runtime_digest() of bin\
EXE = "nemo-speech.exe"

NEMO_NAME = "parakeet-unified-en-0.6b.nemo"
NEMO_URL = f"https://huggingface.co/nvidia/parakeet-unified-en-0.6b/resolve/fe53cd885760c96b6a5f51a0bfd362cb4584a98b/{NEMO_NAME}"
NEMO_SIZE = 2474055680
NEMO_SHA256 = "ec23ed9150c8fde49072c3e2d61678ab903dbcef389d658db833420cbc1da35b"

MODEL_NAME = f"{parakeet_gguf.NAME}.gguf"
MODEL_SIZE = 701918624
MODEL_BODY_SHA256 = "2cd8a6d35dfccdb54e3e79af743216db6795a044c3f701af4f8bc6f141874727"    # model_digest()
TABLE_START, TABLE_END = 422336, 41378240     # the position table's bytes in the model file

DOWNLOAD_MB = 3000                    # shown in the UI, measured
DISK_MB = 1320
GPU_MB = 1700                         # settled, after a few hundred lines of varied length; 940 when just loaded
SYSTEM_GB = 9                         # reserved (commit charge), settled; 7.2 just loaded. Up to 2 GB really in use

FREE_MARGIN = 1 << 30                 # left free after the install
CHUNK = 1 << 20


def runtime_dir(tools: Path | None = None) -> Path:
    return (tools or paths.TOOLS) / "nemo-speech"


def model_dir(models: Path | None = None) -> Path:
    return (models or paths.MODELS) / "parakeet-gpu"


def exe_path(tools: Path | None = None) -> Path:
    return runtime_dir(tools) / EXE


def model_path(models: Path | None = None) -> Path:
    return model_dir(models) / MODEL_NAME


def installed(models: Path | None = None, tools: Path | None = None) -> bool:
    """Cheap: read on every utterance, so it trusts the marker and hashes nothing."""
    try:
        return ((model_dir(models) / ".installed").is_file() and exe_path(tools).is_file()
                and model_path(models).stat().st_size == MODEL_SIZE)
    except OSError:
        return False


def runtime_digest(folder: Path) -> str:
    """One hash over the files, so a folder can be checked without its archive."""
    h = hashlib.sha256()
    for p in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
        if p.is_file():
            h.update(f"{p.name.lower()}:{sha256(p)}\n".encode())
    return h.hexdigest()


def model_digest(path: Path) -> str:
    """SHA-256 of the model without the position table."""
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        h.update(fp.read(TABLE_START))
        fp.seek(TABLE_END)
        for b in iter(lambda: fp.read(CHUNK), b""):
            h.update(b)
    return h.hexdigest()


def model_ok(path: Path) -> bool:
    return path.is_file() and path.stat().st_size == MODEL_SIZE and model_digest(path) == MODEL_BODY_SHA256


def unpack_runtime(archive: Path, target: Path) -> None:
    """The files directly in bin\\, read by name, into `target`, which must not exist yet."""
    if target.exists():
        raise InstallError(f"{target} already exists")
    target.mkdir(parents=True)
    prefix = f"{_ZIP}/bin/"
    with zipfile.ZipFile(archive) as z:
        names = [n for n in z.namelist() if n.startswith(prefix) and "/" not in n[len(prefix):] and n != prefix]
        if f"{prefix}{EXE}" not in names:
            raise InstallError("The archive has no server program.")
        for n in names:
            with z.open(n) as src, open(target / n[len(prefix):], "wb") as dst:
                shutil.copyfileobj(src, dst)


def install_runtime(tools: Path, progress: Progress) -> None:
    final = runtime_dir(tools)
    progress({"stage": "check", "percent": 0, "message": "checking the speech server"})
    if final.is_dir() and runtime_digest(final) == RUNTIME_DIGEST:
        return
    archive = tools / "_downloads" / f"{_ZIP}.zip"
    archive.parent.mkdir(parents=True, exist_ok=True)
    download(RUNTIME_URL, archive, RUNTIME_SIZE, RUNTIME_SHA256, progress, "speech server")
    progress({"stage": "extract", "percent": 100, "message": "unpacking the speech server"})
    partial = final.with_name("nemo-speech.partial")
    if partial.exists():
        shutil.rmtree(partial)
    try:
        unpack_runtime(archive, partial)
        if runtime_digest(partial) != RUNTIME_DIGEST:
            raise InstallError("The speech server didn't match its checksum.")
        if final.exists():
            shutil.rmtree(final)
        os.replace(partial, final)
    finally:
        shutil.rmtree(partial, ignore_errors=True)
    archive.unlink(missing_ok=True)


def _local_nemo(source: Path) -> Path:
    p = source / NEMO_NAME
    if not p.is_file():
        raise InstallError(f"{NEMO_NAME} isn't in that folder.")
    if p.stat().st_size != NEMO_SIZE or sha256(p) != NEMO_SHA256:
        raise InstallError(f"{NEMO_NAME} didn't match its checksum.")
    return p


def install_model(models: Path, tools: Path, source: Path | None, progress: Progress) -> None:
    final = model_path(models)
    progress({"stage": "check", "percent": 0, "message": "checking the model"})
    if model_ok(final):
        return
    final.parent.mkdir(parents=True, exist_ok=True)
    part = final.with_suffix(".gguf.part")
    part.unlink(missing_ok=True)
    try:
        ready = source / MODEL_NAME if source else None
        if ready is not None and ready.is_file():
            progress({"stage": "extract", "percent": 100, "message": "copying the model"})
            shutil.copyfile(ready, part)
        else:
            nemo = _local_nemo(source) if source else tools / "_downloads" / NEMO_NAME
            if source is None:
                nemo.parent.mkdir(parents=True, exist_ok=True)
                download(NEMO_URL, nemo, NEMO_SIZE, NEMO_SHA256, progress, "the model")
            progress({"stage": "extract", "percent": 0, "message": "converting the model"})
            try:
                parakeet_gguf.convert(nemo, part, lambda f: progress(
                    {"stage": "extract", "percent": round(f * 100, 1), "message": f"converting the model: {f * 100:.0f} %"}))
            except parakeet_gguf.ConvertError as e:
                raise InstallError(str(e)) from e
        progress({"stage": "verify", "percent": 100, "message": "checking the model"})
        if not model_ok(part):
            raise InstallError("The model didn't match its checksum.")
        os.replace(part, final)
    finally:
        part.unlink(missing_ok=True)
    (tools / "_downloads" / NEMO_NAME).unlink(missing_ok=True)


def _space_needed(models: Path, tools: Path, source: Path | None) -> int:
    need = 0
    if not (runtime_dir(tools) / EXE).is_file():
        need += RUNTIME_SIZE * 2                       # the archive and what's in it
    if not model_path(models).is_file():
        need += MODEL_SIZE + (0 if source else NEMO_SIZE)
    return need


def _folder_mb(*folders: Path) -> int:
    return round(sum(p.stat().st_size for f in folders for p in f.rglob("*") if p.is_file()) / 2**20)


def install(force: bool = False, progress: Progress | None = None, models: Path | None = None,
            tools: Path | None = None, source: Path | None = None) -> dict:
    """-> {ok, skipped, size_mb, path}. Raises InstallError."""
    progress = progress or (lambda d: None)
    models = models or paths.MODELS
    tools = tools or paths.TOOLS
    source = Path(source) if source else None

    def result(skipped: bool) -> dict:
        return {"ok": True, "skipped": skipped, "path": str(model_dir(models)),
                "size_mb": _folder_mb(model_dir(models), runtime_dir(tools))}

    if installed(models, tools) and not force:
        progress({"stage": "done", "percent": 100, "message": "already installed"})
        return result(True)
    need_space(model_dir(models), _space_needed(models, tools, source))
    install_runtime(tools, progress)
    install_model(models, tools, source, progress)
    (model_dir(models) / ".installed").write_text(json.dumps({
        "server": RUNTIME_URL, "server_digest": RUNTIME_DIGEST, "model": NEMO_URL, "from_folder": bool(source),
        "installed": time.strftime("%Y-%m-%d %H:%M:%S")}))
    r = result(False)
    progress({"stage": "done", "percent": 100, "message": f"installed ({r['size_mb']} MB)"})
    return r


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Install Connor's GPU Parakeet speech engine")
    ap.add_argument("--force", action="store_true", help="check every file again, and fetch what is wrong or missing")
    ap.add_argument("--from", dest="source", type=Path, help=f"a folder that already holds {NEMO_NAME} or the finished model")
    a = ap.parse_args(argv)
    try:
        r = install(a.force, progress=lambda d: print(f"[{d['stage']}] {d['message']}", flush=True), source=a.source)
    except Exception as e:
        print(f"install failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
