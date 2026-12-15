"""Install the free local character-voice engine "pocket": Kyutai's Pocket TTS, on the CPU, in a Python folder of its own.

    python -m connor.voice.pocket_install [--force] [--remove]
    (or Install / Remove in the Voice tab)

* Optional: Connor speaks with another voice until it's there (see voice/speech.py FALLBACKS). Nothing is shipped
  in the release zip. This downloads, onto this PC and into the Connor folder only:
    - tools\\pocket-tts\\venv\\: a Python folder of its own, made by THIS Python (python -m venv, so no uv or conda
      is needed), with the packages of pocket_requirements.txt, pinned by version, wheels only, from PyPI. Connor's
      own Python (core\\.venv) is never touched. Pocket runs in it as a child process (tts_pocket.py).
    - models\\pocket-tts\\: the English weights, the tokenizer and one built-in voice, from Hugging Face, at the
      revisions pinned in FILES, each checked against its SHA-256. Only the UNGATED repository: no Hugging Face
      account, token or login, ever. (A voice made from someone's audio needs the gated weights, and is made in the
      trainer app. Speaking one needs only these.)
* Licences, shown before installing: the pocket-tts code is MIT; the weights are CC-BY-4.0 ("Pocket TTS by Kyutai")
  with a prohibited-use notice on the model card; the packages keep their own (torch is BSD-3-Clause). They are
  fetched by this PC and never bundled in Connor.
* Verification, and it never installs what it can't check: while any pin in FILES, or the requirements file, is
  empty or malformed, install() refuses before it touches anything. A file whose bytes don't match is deleted.
  HTTPS from huggingface.co only, redirects to its CDN (hf.co) included. The packages are version-pinned, not
  hash-pinned: the same trust as the Kokoro install.
* Python 3.11 to 3.13: the pinned torch and filelock need 3.11 or newer, and nothing newer than 3.13 has been
  tried (pocket-tts itself asks for below 3.15).
* The marker models\\pocket-tts\\.installed is written last. Remove deletes tools\\pocket-tts\\ and models\\pocket-tts\\.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from .. import paths

log = logging.getLogger(__name__)

PACKAGE = "pocket-tts"
PACKAGE_VERSION = "4.0.1"
PIP_INDEX = "https://pypi.org/simple"
REQUIREMENTS = Path(__file__).with_name("pocket_requirements.txt")
WORKER = Path(__file__).with_name("pocket_worker.py")
PYTHON_MIN, PYTHON_BELOW = (3, 11), (3, 14)

WEIGHTS_REPO = "kyutai/pocket-tts-without-voice-cloning"        # the ungated repository
WEIGHTS_REVISION = "a7056f505a4a8ca72d8b5fb1440071d6f1a35739"
TOKENIZER_REVISION = "00eac05ed3d16bdc3f6b5d598874019c34a89214"
BASE_URL = "https://huggingface.co/"
ALLOWED_HOSTS = {"huggingface.co"}
REDIRECT_SUFFIXES = (".hf.co", ".huggingface.co")             # Hugging Face's CDN (the xet bridge, cdn-lfs)


@dataclass(frozen=True)
class ModelFile:
    name: str            # the file name in models\\pocket-tts\\
    path: str            # in the repository
    revision: str
    size: int
    sha256: str          # lower-case hex; empty would make install() refuse

    @property
    def url(self) -> str:
        return f"{BASE_URL}{WEIGHTS_REPO}/resolve/{self.revision}/{self.path}"


# Sizes and SHA-256 computed from the files in the benchmark's Hugging Face cache (2026-12-06), the sizes also as
# the Hub reports them (HEAD, X-Linked-Size), and checked again by downloading them through download() below.
MODEL = ModelFile("model.safetensors", "languages/english/model.safetensors", WEIGHTS_REVISION, 219029196,
                  "4c56cbd171c63e8a26ea61f5d48b8a0cd8f3c51f4652c0ab9a19bfcced8c931d")
ALBA = ModelFile("alba.safetensors", "languages/english/embeddings/alba.safetensors", WEIGHTS_REVISION, 6244152,
                 "5850f417028fb2bf6de31e5e395e56ee7a21ac0e52ef31aebd4a6a2847d72e9c")
TOKENIZER = ModelFile("tokenizer.json", "languages/english/tokenizer.json", TOKENIZER_REVISION, 245020,
                      "f498428e1eafee50492f7be13dc9bfafcfc12e508cd0eb1b01c92ecd5d8c6687")
FILES = (MODEL, ALBA, TOKENIZER)

# Costs, measured on 2026-12-06 with a real install on Python 3.11.0 (Windows 11, x64) and shown in the UI.
MODEL_BYTES = 225518368                # the three files above
PACKAGES_BYTES = 202760815             # the 50 wheels of pocket_requirements.txt, sizes from PyPI (pip's own log: 202.9 MB)
DOWNLOAD_MB = 430                      # model files + packages
DISK_MB = 1200                         # once installed: the Python folder (939 MB) and the model files (226 MB)
NEED_FREE_MB = 2000                    # free space asked for first: the above plus pip's temp copies of the wheels
RAM_MB = 1000                          # held while Pocket is loaded: 771 MiB just loaded, 885 MiB after several sentences (the design said 1.0 to 1.25 GB with cloning)
IDLE_UNLOAD_S = 600
CHUNK = 1 << 20
PIP_TIMEOUT_S = 1800
VENV_TIMEOUT_S = 300

Progress = Callable[[dict], None]
Runner = Callable[[list, Callable[[str], None], dict], int]
Fetch = Callable[[ModelFile, Path, Callable[[int], None]], None]


class InstallError(RuntimeError):
    pass


# --------------------------------------------------------------------------- what is where
def root_dir(tools: Path | None = None) -> Path:
    return (tools or paths.TOOLS) / "pocket-tts"


def venv_dir(tools: Path | None = None) -> Path:
    return root_dir(tools) / "venv"


def venv_python(tools: Path | None = None) -> Path:
    v = venv_dir(tools)
    return v / "Scripts" / "python.exe" if sys.platform == "win32" else v / "bin" / "python"


def model_dir(models: Path | None = None) -> Path:
    return (models or paths.MODELS) / "pocket-tts"


def marker_path(models: Path | None = None) -> Path:
    return model_dir(models) / ".installed"


def _packages_note(tools: Path | None) -> Path:
    return root_dir(tools) / "packages.json"


def _home_of(venv: Path) -> Path | None:
    """The Python this venv was made from (pyvenv.cfg `home`), or None when it can't be read."""
    try:
        for line in (venv / "pyvenv.cfg").read_text(encoding="utf-8", errors="replace").splitlines():
            k, _, v = line.partition("=")
            if k.strip().lower() == "home" and v.strip():
                return Path(v.strip())
    except OSError:
        pass
    return None


def files_installed(models: Path | None = None) -> bool:
    d = model_dir(models)
    try:
        return marker_path(models).is_file() and all((d / f.name).stat().st_size == f.size for f in FILES)
    except OSError:
        return False


def package_installed(tools: Path | None = None) -> bool:
    """Its own Python is there, and the Python it was made from still is (an uninstalled Python breaks a venv)."""
    try:
        if not venv_python(tools).is_file() or not _packages_note(tools).is_file():
            return False
        home = _home_of(venv_dir(tools))
        return home is not None and any((home / n).is_file() for n in ("python.exe", "python", "python3"))
    except OSError:
        return False


def installed(models: Path | None = None, tools: Path | None = None) -> bool:
    """Cheap: read on every reply, so it trusts the marker and hashes nothing."""
    return files_installed(models) and package_installed(tools)


def requirement_pins() -> dict[str, str]:
    """pocket_requirements.txt as {normalised name: version}; empty when it is missing or any line is not a pin."""
    try:
        text = REQUIREMENTS.read_text(encoding="utf-8")
    except OSError:
        return {}
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([0-9][A-Za-z0-9.+!_-]*)", line)
        if not m:
            return {}
        out[re.sub(r"[-_.]+", "-", m.group(1)).lower()] = m.group(2)
    return out


def pinned() -> bool:
    """Every file is pinned by revision, size and SHA-256, and every package by version, pocket-tts itself included."""
    pins = requirement_pins()
    files_ok = all(re.fullmatch(r"[0-9a-f]{64}", str(f.sha256).lower()) and re.fullmatch(r"[0-9a-f]{40}", f.revision)
                   and f.size > 0 for f in FILES)
    return bool(files_ok and pins.get(PACKAGE) == PACKAGE_VERSION and "torch" in pins)


def check_pinned() -> None:
    if not pinned():
        raise InstallError("This copy of Connor can't check the Pocket files yet, so it won't install them.")


def python_ok(version: tuple | None = None) -> bool:
    v = tuple(version or sys.version_info[:2])[:2]
    return PYTHON_MIN <= v < PYTHON_BELOW


def check_python() -> None:
    if not python_ok():
        raise InstallError("Pocket doesn't run on this version of Python yet (it needs 3.11 to 3.13). "
                           "Connor's other voices still work.")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for b in iter(lambda: fp.read(CHUNK), b""):
            h.update(b)
    return h.hexdigest()


# --------------------------------------------------------------------------- downloading
def _check_url(url: str, redirect: bool = False) -> None:
    u = urlparse(url)
    host = u.hostname or ""
    ok = host in ALLOWED_HOSTS or (redirect and host.endswith(REDIRECT_SUFFIXES))
    if u.scheme != "https" or not ok:
        raise InstallError(f"refusing to download from {url!r} (HTTPS from Hugging Face only)")


class _Redirects(urllib.request.HTTPRedirectHandler):
    """The Hub sends a file on to its CDN: follow only that, over HTTPS."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl, redirect=True)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, start: int = 0, timeout: float = 60):
    """The response for `url`, from byte `start` on (HTTP Range). No token is ever sent."""
    _check_url(url)
    headers = {"User-Agent": "Connor-pocket-install"}
    if start:
        headers["Range"] = f"bytes={start}-"
    return urllib.request.build_opener(_Redirects).open(urllib.request.Request(url, headers=headers), timeout=timeout)


def _range_start(resp) -> int | None:
    m = re.match(r"bytes (\d+)-", str(getattr(resp, "headers", {}).get("Content-Range") or ""))
    return int(m.group(1)) if m else None


def need_space(path: Path, size: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(path).free
    if free < size:
        raise InstallError(f"Not enough disk space: {size / 2**20:.0f} MB needed, {free / 2**20:.0f} MB free.")


def download(f: ModelFile, dest_dir: Path, progress: Callable[[int], None]) -> None:
    """One file into `dest_dir`, checked against its size and SHA-256. A valid file already there is kept. A
    half-done download (name.part) carries on where it stopped; one that fails its hash is deleted."""
    digest = f.sha256.lower()
    dest = dest_dir / f.name
    if dest.is_file():
        if dest.stat().st_size == f.size and sha256(dest) == digest:
            progress(f.size)
            return
        dest.unlink()
    part = dest.with_name(f.name + ".part")
    have = part.stat().st_size if part.is_file() else 0
    if have > f.size:
        part.unlink()
        have = 0
    try:
        if have < f.size:
            with _open(f.url, start=have) as r:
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
                        if done > f.size:
                            raise InstallError("The download was larger than expected.")
                        fp.write(b)
                        progress(done)
    except InstallError:
        part.unlink(missing_ok=True)
        raise
    except (OSError, urllib.error.URLError) as e:        # the .part stays: Install again carries on
        raise InstallError(f"The download stopped ({type(e).__name__}). Try Install again to carry on.") from e
    if part.stat().st_size != f.size or sha256(part) != digest:
        part.unlink(missing_ok=True)
        raise InstallError("The download didn't match its checksum, so it was deleted.")
    os.replace(part, dest)


# --------------------------------------------------------------------------- child processes: venv and pip
def _run_hidden(argv: list, on_line: Callable[[str], None], env: dict, timeout: float = PIP_TIMEOUT_S) -> int:
    """Run argv with no window, in a kill-on-close job, feeding each output line to on_line. -> the exit code."""
    from .. import winproc
    from ..stdio_proc import redact
    job = winproc.Job()
    try:
        proc = winproc.spawn([str(a) for a in argv], env=winproc.child_env(env), job=job, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = proc.stdout
        assert out is not None
        timer = threading.Timer(timeout, proc.kill)
        timer.start()
        try:
            for raw in iter(out.readline, b""):
                line = redact(raw.decode("utf-8", "replace").rstrip())[:300]
                if line.strip():
                    on_line(line)
            return proc.wait()
        finally:
            timer.cancel()
            out.close()
    finally:
        job.close()


def _rmtree(path: Path) -> None:
    def retry(func, p, _exc):                     # a read-only file (a .git, a pip leftover) must not stop a delete
        os.chmod(p, stat.S_IWRITE)
        func(p)
    shutil.rmtree(path, onerror=retry)


def _count_requirements() -> int:
    return len(requirement_pins())


def _make_venv(tools: Path, progress: Progress, run: Runner | None, python: str | None) -> None:
    v = venv_dir(tools)
    if v.exists():
        _rmtree(v)
    v.parent.mkdir(parents=True, exist_ok=True)
    tail: list[str] = []

    def on_line(line: str) -> None:
        tail.append(line)
        del tail[:-6]

    progress({"stage": "venv", "percent": 3, "message": "making Pocket's own Python folder"})
    argv = [python or sys.executable, "-m", "venv", str(v)]
    try:
        code = (run or (lambda a, f, e: _run_hidden(a, f, e, VENV_TIMEOUT_S)))(argv, on_line, {})
    except OSError as e:
        raise InstallError("Pocket couldn't make its own Python folder here.") from e
    if code != 0 or not venv_python(tools).is_file():
        log.warning("venv failed (exit %s): %s", code, " | ".join(tail))
        shutil.rmtree(v, ignore_errors=True)
        raise InstallError("Pocket couldn't make its own Python folder. Python from python.org includes what it needs; "
                           "if this Python was installed another way, install Python 3.11 from python.org and try again.")


def _pip_install(tools: Path, progress: Progress, run: Runner | None) -> None:
    """pip of Pocket's own folder: no pip config of any kind, no cache, wheels only, temp files inside Connor."""
    tmp = tools / "_downloads" / "pocket-pip"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    argv = [str(venv_python(tools)), "-m", "pip", "install", "--isolated", "--no-input", "--disable-pip-version-check",
            "--only-binary=:all:", "--no-cache-dir", "--no-warn-script-location", "--progress-bar", "off",
            "--index-url", PIP_INDEX, "-r", str(REQUIREMENTS)]
    total = max(1, _count_requirements())
    seen = [0]
    tail: list[str] = []

    def on_line(line: str) -> None:
        tail.append(line)
        del tail[:-6]
        text = line.strip()                  # pip indents "Downloading ..." under its "Collecting ..."
        if text.startswith("Downloading "):
            seen[0] += 1
            progress({"stage": "pip", "percent": round(8 + 47 * min(seen[0], total) / total, 1),
                      "message": f"downloading the speech packages: {min(seen[0], total)} of {total}"})
        elif text.startswith("Installing collected"):
            progress({"stage": "pip", "percent": 55, "message": "installing the speech packages"})

    try:
        code = (run or (lambda a, f, e: _run_hidden(a, f, e, PIP_TIMEOUT_S)))(
            argv, on_line, {"TEMP": str(tmp), "TMP": str(tmp), "TMPDIR": str(tmp), "PIP_CONFIG_FILE": os.devnull})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if code != 0:
        log.warning("pip install failed (exit %s): %s", code, " | ".join(tail))
        raise InstallError("The speech packages couldn't be installed. Check the internet connection and try again; "
                           "the details are in Connor's log.")


# --------------------------------------------------------------------------- install / remove
def _requirements_digest() -> str:
    return hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest()


def _packages_current(tools: Path) -> bool:
    """The packages in the venv are the ones this Connor pins, for the Python that is running."""
    try:
        note = json.loads(_packages_note(tools).read_text(encoding="utf-8"))
        return (venv_python(tools).is_file() and note.get("requirements") == _requirements_digest()
                and note.get("python") == f"{sys.version_info[0]}.{sys.version_info[1]}")
    except (OSError, ValueError, AttributeError):
        return False


def install(force: bool = False, progress: Progress | None = None, models: Path | None = None,
            tools: Path | None = None, run: Runner | None = None, python: str | None = None,
            fetch: Fetch | None = None) -> dict:
    """-> {ok, skipped, size_mb, path}. Raises InstallError. Nothing is touched until the pins are in place and
    there is room. `run` and `fetch` stand in for the child processes and the downloads in tests."""
    progress = progress or (lambda d: None)
    models = models or paths.MODELS
    tools = tools or paths.TOOLS
    check_python()
    check_pinned()
    final = model_dir(models)

    def result(skipped: bool) -> dict:
        n = sum(p.stat().st_size for d in (final, root_dir(tools)) if d.exists() for p in d.rglob("*") if p.is_file())
        return {"ok": True, "skipped": skipped, "path": str(final), "size_mb": round(n / 2**20)}

    if installed(models, tools) and not force:
        progress({"stage": "done", "percent": 100, "message": "already installed"})
        return result(True)
    progress({"stage": "check", "percent": 0, "message": "checking free disk space"})
    need_space(models, NEED_FREE_MB * 2**20)
    final.mkdir(parents=True, exist_ok=True)
    root_dir(tools).mkdir(parents=True, exist_ok=True)
    marker_path(models).unlink(missing_ok=True)         # until the end it counts as not installed

    if force or not _packages_current(tools) or not package_installed(tools):
        _packages_note(tools).unlink(missing_ok=True)
        _make_venv(tools, progress, run, python)
        _pip_install(tools, progress, run)
        _packages_note(tools).write_text(json.dumps({
            "package": f"{PACKAGE}=={PACKAGE_VERSION}", "requirements": _requirements_digest(),
            "python": f"{sys.version_info[0]}.{sys.version_info[1]}", "installed": time.strftime("%Y-%m-%d %H:%M:%S")}),
            encoding="utf-8")
        if not package_installed(tools):
            raise InstallError("The speech packages installed, but Connor can't find Pocket's Python folder.")

    total = sum(f.size for f in FILES)
    base = {f.name: sum(g.size for g in FILES[:i]) for i, f in enumerate(FILES)}
    last = [0.0]
    labels = {MODEL.name: "the voice model", ALBA.name: "the built-in voice", TOKENIZER.name: "the tokenizer"}
    get = fetch or download
    for f in FILES:
        def tick(done: int, f=f) -> None:
            now = time.monotonic()
            if now - last[0] > 0.5 or done >= f.size:
                last[0] = now
                got = base[f.name] + done
                progress({"stage": "download", "percent": round(56 + 40 * got / total, 1),
                          "message": f"downloading {labels.get(f.name, f.name)}: {got / 1e6:.0f} / {total / 1e6:.0f} MB"})
        get(f, final, tick)
    # (download() has already hashed each file, a kept one included, and deleted any that didn't match)
    marker_path(models).write_text(json.dumps({
        "package": f"{PACKAGE}=={PACKAGE_VERSION}", "repo": WEIGHTS_REPO,
        "files": {f.name: {"revision": f.revision, "sha256": f.sha256.lower(), "bytes": f.size} for f in FILES},
        "installed": time.strftime("%Y-%m-%d %H:%M:%S")}), encoding="utf-8")
    r = result(False)
    progress({"stage": "done", "percent": 100, "message": f"installed ({r['size_mb']} MB)"})
    return r


def uninstall(progress: Progress | None = None, models: Path | None = None, tools: Path | None = None) -> dict:
    """Delete tools\\pocket-tts\\ and models\\pocket-tts\\, and nothing else. -> {ok, removed}.
    The caller must have stopped the worker first (its files are in use while it runs)."""
    progress = progress or (lambda d: None)
    tools = tools or paths.TOOLS
    progress({"stage": "remove", "percent": 10, "message": "removing Pocket's files"})
    for d in (model_dir(models), root_dir(tools), tools / "_downloads" / "pocket-pip"):
        for attempt in range(4):
            try:
                if d.exists():
                    _rmtree(d)
                break
            except OSError as e:
                if attempt == 3:
                    raise InstallError("Pocket's files are in use. Choose another voice, or close Connor, then try "
                                       "again.") from e
                time.sleep(0.5)                 # the worker has only just ended, or a scanner holds a file
        progress({"stage": "remove", "percent": 60, "message": "removing Pocket's files"})
    progress({"stage": "done", "percent": 100, "message": "removed"})
    return {"ok": True, "removed": True}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Install or remove Connor's Pocket TTS voice engine")
    ap.add_argument("--force", action="store_true", help="install again even if present")
    ap.add_argument("--remove", action="store_true", help="remove Pocket's Python folder and model files")
    ap.add_argument("--models", type=Path, help="install under this folder instead of Connor's models (a trial)")
    ap.add_argument("--tools", type=Path, help="install under this folder instead of Connor's tools (a trial)")
    a = ap.parse_args(argv)
    say = lambda d: print(f"[{d['stage']}] {d['message']}", flush=True)       # noqa: E731
    try:
        r = (uninstall(progress=say, models=a.models, tools=a.tools) if a.remove
             else install(a.force, progress=say, models=a.models, tools=a.tools))
    except Exception as e:
        print(f"{'remove' if a.remove else 'install'} failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
