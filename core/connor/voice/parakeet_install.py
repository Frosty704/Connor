"""Install the model for the "parakeet" STT engine: NVIDIA parakeet-unified-en-0.6b, sherpa-onnx export.

    python -m connor.voice.parakeet_install [--force] [--from <folder>]
    (or scripts\\install-parakeet.ps1)

* Optional: Connor runs fine without it, Whisper is used until it's there.
* Everything stays inside Connor: the archive goes to tools\\_downloads\\, the model to
  models\\parakeet\\<name>\\ (gitignored). It is built in a new, empty ".partial" folder that is renamed
  when complete, and a ".installed" marker is written last.
* Verification: a pinned HTTPS URL, the archive's size and SHA-256 (as GitHub publishes it for the
  release asset), and the size and SHA-256 of every file we use (computed from a checked copy of the
  model). Only those files are taken from the archive, by name.
* --from takes the same files from a folder already on this PC, through the same checks.
* Weights: NVIDIA Open Model License, downloaded by the user rather than shipped with Connor.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
import sys
import tarfile
import time
import urllib.request
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from .. import paths

log = logging.getLogger(__name__)

MODEL_NAME = "sherpa-onnx-nemo-parakeet-unified-en-0.6b-int8-non-streaming"
ARCHIVE = f"{MODEL_NAME}.tar.bz2"
ARCHIVE_URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{ARCHIVE}"
ARCHIVE_SIZE = 501350460
ARCHIVE_SHA256 = "99f63605b3a85a54c250c0869670a687b7d6598a47bf2421515e1f839a76e150"
ENCODER, DECODER, JOINER, TOKENS = "encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt"
FILES = {
    ENCODER: (654040552, "6716910b7a0833997fec7a410494c995d70124001a0e9b66d6370d6aced577e0"),
    DECODER: (7257753, "a5e223392c90e75f8144cdb5eb95af7625db389e39edef2bd1a9c872b3298fe6"),
    JOINER: (1735860, "869f43f7d24595c55581ad3bf249a935fb8a71389fbdaa7504b9f46f93140f8a"),
    TOKENS: (8952, "dc0b4584ab2e4ddbf888425c076c61b736e7356a015250db7d307e6f1a8188ff"),
}
ALLOWED_HOSTS = {"github.com"}        # which redirects to GitHub's asset host; the hash is what counts

DOWNLOAD_MB = 500                     # shown in the UI
DISK_MB = 630
GPU_MB = 0
FREE_MARGIN = 1 << 30                 # left free after the install
CHUNK = 1 << 20

Progress = Callable[[dict], None]


class InstallError(RuntimeError):
    pass


def model_dir(models: Path | None = None) -> Path:
    return (models or paths.MODELS) / "parakeet" / MODEL_NAME


def installed(models: Path | None = None) -> bool:
    """Cheap: read on every utterance, so it trusts the marker and hashes nothing."""
    d = model_dir(models)
    try:
        return (d / ".installed").is_file() and all((d / n).stat().st_size == s for n, (s, _) in FILES.items())
    except OSError:
        return False


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for b in iter(lambda: fp.read(CHUNK), b""):
            h.update(b)
    return h.hexdigest()


def verify_folder(folder: Path, files: dict | None = None) -> None:
    for name, (size, digest) in (files or FILES).items():
        p = folder / name
        if not p.is_file() or p.stat().st_size != size or sha256(p) != digest:
            raise InstallError(f"The model file {name} didn't match its checksum.")


def _check_url(url: str) -> None:
    u = urlparse(url)
    if u.scheme != "https" or u.hostname not in ALLOWED_HOSTS:
        raise InstallError(f"refusing to download from {url!r} (HTTPS from the official host only)")


def _open(url: str, timeout: float = 60):
    _check_url(url)
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Connor-parakeet-install"}),
                                  timeout=timeout)


def need_space(path: Path, size: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(path).free
    if free < size + FREE_MARGIN:
        raise InstallError(f"Not enough disk space: {(size + FREE_MARGIN) / 2**30:.1f} GB needed, "
                           f"{free / 2**30:.1f} GB free.")


def download(url: str, dest: Path, size: int, digest: str, progress: Progress) -> None:
    """To `dest`, verified. A valid file already there is kept."""
    if dest.exists():
        if dest.stat().st_size == size and sha256(dest) == digest:
            return
        dest.unlink()
    tmp = dest.with_suffix(dest.suffix + ".part")
    done, last = 0, 0.0
    try:
        with _open(url) as r, open(tmp, "wb") as fp:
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
                              "message": f"downloading {done / 1e6:.0f} / {size / 1e6:.0f} MB"})
        progress({"stage": "verify", "percent": 100, "message": "checking the download"})
        if tmp.stat().st_size != size or sha256(tmp) != digest:
            raise InstallError("The download didn't match its checksum.")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def unpack(archive: Path, target: Path, names=tuple(FILES), top: str = MODEL_NAME) -> None:
    """Only the listed regular files, read by name, into `target`, which must not exist yet."""
    if target.exists():
        raise InstallError(f"{target} already exists")
    target.mkdir(parents=True)
    wanted = {f"{top}/{n}": n for n in names}
    with tarfile.open(archive, "r|bz2") as tar:
        for m in tar:
            name = wanted.pop(m.name, None) if m.isfile() else None
            if name is not None:
                with tar.extractfile(m) as src, open(target / name, "wb") as dst:
                    shutil.copyfileobj(src, dst)
    if wanted:
        raise InstallError("The archive is missing model files.")


def copy_from(source: Path, target: Path, names=tuple(FILES)) -> None:
    if target.exists():
        raise InstallError(f"{target} already exists")
    target.mkdir(parents=True)
    for name in names:
        if not (source / name).is_file():
            raise InstallError(f"{name} isn't in that folder.")
        shutil.copyfile(source / name, target / name)


def install(force: bool = False, progress: Progress | None = None, models: Path | None = None,
            tools: Path | None = None, source: Path | None = None) -> dict:
    """-> {ok, skipped, size_mb, path}. Raises InstallError."""
    progress = progress or (lambda d: None)
    models = models or paths.MODELS
    tools = tools or paths.TOOLS
    final = model_dir(models)

    def result(skipped: bool) -> dict:
        return {"ok": True, "skipped": skipped, "path": str(final),
                "size_mb": round(sum(p.stat().st_size for p in final.iterdir() if p.is_file()) / 2**20)}

    if installed(models) and not force:
        progress({"stage": "done", "percent": 100, "message": "already installed"})
        return result(True)
    model_bytes = sum(s for s, _ in FILES.values())
    need_space(final.parent, model_bytes + (0 if source else ARCHIVE_SIZE))
    partial = final.with_name(final.name + ".partial")
    if partial.exists():
        shutil.rmtree(partial)
    archive = tools / "_downloads" / ARCHIVE
    try:
        if source is not None:
            progress({"stage": "extract", "percent": 100, "message": "copying the model"})
            copy_from(Path(source), partial)
        else:
            archive.parent.mkdir(parents=True, exist_ok=True)
            progress({"stage": "check", "percent": 0, "message": "starting the download"})
            download(ARCHIVE_URL, archive, ARCHIVE_SIZE, ARCHIVE_SHA256, progress)
            progress({"stage": "extract", "percent": 100, "message": "unpacking"})
            unpack(archive, partial)
        progress({"stage": "verify", "percent": 100, "message": "checking the model"})
        verify_folder(partial)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    if final.exists():
        shutil.rmtree(final)
    os.replace(partial, final)
    (final / ".installed").write_text(json.dumps({"url": ARCHIVE_URL, "sha256": ARCHIVE_SHA256, "from_folder": bool(source),
                                                  "installed": time.strftime("%Y-%m-%d %H:%M:%S")}))
    archive.unlink(missing_ok=True)
    r = result(False)
    progress({"stage": "done", "percent": 100, "message": f"installed ({r['size_mb']} MB)"})
    return r


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Install the model for Connor's Parakeet speech engine")
    ap.add_argument("--force", action="store_true", help="install again even if present")
    ap.add_argument("--from", dest="source", type=Path, help="a folder that already holds the model files")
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
