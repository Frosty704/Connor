"""Install the helper browser for the "webspeech" STT engine: Chrome for Testing (stable, win64).

    python -m connor.voice.webspeech_install [--force] [--keep-zip]
    (or scripts\\install-webspeech-browser.ps1)

* Everything stays inside Connor: the archive goes to tools\\_downloads\\, the browser to
  tools\\chrome-for-testing\\<version>\\chrome-win64\\ (the extraction happens in a new, empty
  "<version>.partial" directory that is renamed when complete; a ".installed" marker is
  written last). Nothing is installed system-wide and the browser's own updater never runs.
* Verification: HTTPS only, from the official Chrome for Testing endpoints; the archive's
  size and MD5 must match what Google Cloud Storage publishes for it (Content-Length,
  x-goog-hash); zip entries may not escape the target directory.
* Idempotent: an existing complete install of the current stable version is kept.
* The Chromium sandbox needs read/execute for "ALL APPLICATION PACKAGES" on the browser
  folder (otherwise its network service crashes when run from a folder with custom ACLs);
  this is granted with icacls on that folder only.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from .. import paths

log = logging.getLogger(__name__)

VERSIONS_URL = "https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json"
ALLOWED_HOSTS = {"googlechromelabs.github.io", "storage.googleapis.com"}
PLATFORM = "win64"
CHUNK = 1 << 20

Progress = Callable[[dict], None]


class InstallError(RuntimeError):
    pass


def _check_url(url: str) -> None:
    u = urlparse(url)
    if u.scheme != "https" or u.hostname not in ALLOWED_HOSTS:
        raise InstallError(f"refusing to download from {url!r} (HTTPS from the official endpoints only)")


def _open(url: str, method: str = "GET", timeout: float = 60):
    _check_url(url)
    req = urllib.request.Request(url, method=method, headers={"User-Agent": "Connor-webspeech-install"})
    return urllib.request.urlopen(req, timeout=timeout)


def latest_stable() -> tuple[str, str]:
    """-> (version, zip url) of the current stable Chrome for Testing for win64."""
    with _open(VERSIONS_URL, timeout=30) as r:
        data = json.loads(r.read().decode("utf-8"))
    st = data["channels"]["Stable"]
    for d in st["downloads"]["chrome"]:
        if d.get("platform") == PLATFORM:
            _check_url(d["url"])
            return st["version"], d["url"]
    raise InstallError("no win64 download in the Chrome for Testing index")


def published_checks(url: str) -> tuple[int, str | None]:
    """-> (size, base64 md5 or None) as published by Google Cloud Storage for the object."""
    with _open(url, method="HEAD", timeout=30) as r:
        size = int(r.headers.get("Content-Length") or 0)
        md5 = None
        for part in (r.headers.get("x-goog-hash") or "").split(","):
            k, _, v = part.strip().partition("=")
            if k == "md5" and v:
                md5 = v
    if size <= 0:
        raise InstallError("the download size is not published - refusing an unverifiable archive")
    return size, md5


def file_md5_b64(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(CHUNK), b""):
            h.update(b)
    return base64.b64encode(h.digest()).decode("ascii")


def verify(path: Path, size: int, md5: str | None) -> None:
    got = path.stat().st_size
    if got != size:
        raise InstallError(f"archive size mismatch: {got} bytes, expected {size}")
    if md5 is not None and file_md5_b64(path) != md5:
        raise InstallError("archive checksum (MD5) mismatch - download corrupted or tampered with")


def download(url: str, dest: Path, size: int, md5: str | None, progress: Progress) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        try:
            verify(dest, size, md5)
            progress({"stage": "download", "percent": 100, "message": "archive already downloaded"})
            return
        except InstallError:
            dest.unlink()
    tmp = dest.with_suffix(dest.suffix + ".part")
    done, last = 0, 0.0
    with _open(url, timeout=60) as r, open(tmp, "wb") as f:
        while True:
            b = r.read(CHUNK)
            if not b:
                break
            f.write(b)
            done += len(b)
            now = time.monotonic()
            if now - last > 0.5:
                last = now
                progress({"stage": "download", "percent": round(100 * done / size, 1),
                          "message": f"downloading {done / 1e6:.0f} / {size / 1e6:.0f} MB"})
    verify(tmp, size, md5)
    os.replace(tmp, dest)


def safe_extract(zip_path: Path, target: Path) -> None:
    """Extract into `target`, which must not exist yet (a new, empty directory)."""
    if target.exists():
        raise InstallError(f"{target} already exists")
    target.mkdir(parents=True)
    root = target.resolve()
    with zipfile.ZipFile(zip_path) as z:
        for m in z.infolist():
            dest = (root / m.filename).resolve()
            if root not in dest.parents and dest != root:
                raise InstallError(f"unsafe path in archive: {m.filename!r}")
        z.extractall(root)


def grant_sandbox_access(folder: Path) -> None:
    if sys.platform != "win32":
        return
    r = subprocess.run(["icacls", str(folder), "/grant", "*S-1-15-2-1:(OI)(CI)(RX)", "*S-1-15-2-2:(OI)(CI)(RX)",
                        "/T", "/Q"], capture_output=True, text=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        raise InstallError(f"icacls failed: {(r.stderr or r.stdout).strip()[:300]}")


def dir_size(path: Path) -> int:
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def install(force: bool = False, keep_zip: bool = False, progress: Progress | None = None,
            tools: Path | None = None) -> dict:
    """-> {ok, version, path, size_mb, skipped}. Raises InstallError."""
    progress = progress or (lambda d: None)
    tools = tools or paths.TOOLS
    root = tools / "chrome-for-testing"
    progress({"stage": "check", "percent": 0, "message": "looking up the current stable version"})
    version, url = latest_stable()
    final = root / version
    exe = final / "chrome-win64" / "chrome.exe"
    if not force and exe.is_file() and (final / ".installed").exists():
        progress({"stage": "done", "percent": 100, "message": f"Chrome for Testing {version} already installed"})
        return {"ok": True, "version": version, "path": str(exe), "skipped": True,
                "size_mb": round(dir_size(final) / 1e6)}
    size, md5 = published_checks(url)
    zip_path = tools / "_downloads" / f"chrome-{PLATFORM}-{version}.zip"
    download(url, zip_path, size, md5, progress)
    progress({"stage": "extract", "percent": 100, "message": "extracting"})
    partial = root / f"{version}.partial"
    if partial.exists():
        shutil.rmtree(partial)
    safe_extract(zip_path, partial)
    if not (partial / "chrome-win64" / "chrome.exe").is_file():
        shutil.rmtree(partial, ignore_errors=True)
        raise InstallError("the archive does not contain chrome-win64\\chrome.exe")
    grant_sandbox_access(partial)
    if final.exists():
        shutil.rmtree(final)
    os.replace(partial, final)
    (final / ".installed").write_text(json.dumps({"version": version, "url": url, "size": size, "md5": md5,
                                                  "installed": time.strftime("%Y-%m-%d %H:%M:%S")}))
    if not keep_zip:
        try:
            zip_path.unlink()
        except OSError:
            pass
    mb = round(dir_size(final) / 1e6)
    progress({"stage": "done", "percent": 100, "message": f"Chrome for Testing {version} installed ({mb} MB)"})
    return {"ok": True, "version": version, "path": str(exe), "skipped": False, "size_mb": mb}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Install the helper browser for Connor's webspeech STT engine")
    ap.add_argument("--force", action="store_true", help="reinstall even if present")
    ap.add_argument("--keep-zip", action="store_true", help="keep the downloaded archive in tools\\_downloads")
    a = ap.parse_args(argv)
    try:
        r = install(a.force, a.keep_zip, progress=lambda d: print(f"[{d['stage']}] {d['message']}", flush=True))
    except Exception as e:
        print(f"install failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
