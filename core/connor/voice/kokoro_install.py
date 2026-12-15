"""Install the free local voice "kokoro": Kokoro-82M through the kokoro-onnx package, on the CPU.

    python -m connor.voice.kokoro_install [--force] [--remove]
    (or Install / Remove in the Voice tab)

* Optional: Connor speaks with another voice until it's there (see voice/speech.py FALLBACKS).
* Nothing is shipped in the release zip. This downloads, onto this PC:
    - the pinned Python packages (PIP_SPECS) from PyPI into Connor's own core\\.venv, wheels only;
    - the model and the voices file from the pinned GitHub release into models\\kokoro\\, with resume.
  Everything stays inside the Connor folder (pip's temp files too: tools\\_downloads\\kokoro-pip, removed after).
* Licences, shown to the user before they install: the Kokoro-82M weights are Apache-2.0 and kokoro-onnx is MIT;
  the packages it pulls in include phonemizer (GPL-3.0 or later) and espeakng-loader, which carries espeak-ng
  (GPL-3.0). They are fetched by this PC's own pip and never bundled in Connor.
* Verification, and it never installs what it can't check: the SHA-256 of both files is pinned in SHA256. While
  any of them is empty or malformed, install() refuses before it downloads or installs anything. Each file is
  hashed after the download and a mismatch deletes it. HTTPS from GitHub only, redirects included.
* pip may add packages but never change one Connor uses: it gets -c with every installed version, and no pip
  config file is read (--isolated and PIP_CONFIG_FILE=NUL). When Kokoro needs newer versions than Connor has,
  pip changes nothing and the install says so.
* Python 3.14 or newer is refused first: kokoro-onnx 0.6.1 asks for below 3.14.
* A ".installed" marker is written last and records which packages this install added, so Remove takes out only
  those (never something that was already in the venv, nor a package another installed one still needs). When pip
  can't remove them, the marker is written back with those still present, so the next Remove knows them.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.metadata
import importlib.util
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

PACKAGE = "kokoro-onnx"
PACKAGE_VERSION = "0.6.1"
PIP_SPECS = (f"{PACKAGE}=={PACKAGE_VERSION}", "espeakng-loader==0.2.4")
PIP_INDEX = "https://pypi.org/simple"
IMPORT_NAMES = ("kokoro_onnx", "espeakng_loader", "phonemizer")      # all three must be importable

BASE_URL = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/"
MODEL, VOICES = "kokoro-v1.0.onnx", "voices-v1.0.bin"
FILES = (MODEL, VOICES)
# Sizes as GitHub's release API lists them (a wrong one only makes the install refuse: the hash decides).
SIZES = {MODEL: 325505369, VOICES: 28214398}
# SHA-256 of each file, lower-case hex: the digest GitHub computed for each release asset on upload
# (api.github.com/repos/thewh1teagle/kokoro-onnx/releases/tags/model-files-v1.1, read 2026-11-14). A file whose
# bytes don't match is deleted and the install fails. Empty would make install() refuse.
SHA256 = {MODEL: "beb0d1848dee9a49da392cc3df26958d46cfa35d321edf434f52949153f0df3a",
          VOICES: "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"}
ALLOWED_HOSTS = {"github.com"}                      # and, for the redirect to the asset host, below
REDIRECT_SUFFIXES = (".githubusercontent.com",)

DOWNLOAD_MB = 370                      # shown in the UI: the two files plus the packages
DISK_MB = 450                          # what it takes once installed
NEED_FREE_MB = 800                     # free space asked for before anything is written (pip's temp files too)
RAM_MB = 1300                          # held while the voice is loaded (fp32 model, per the kokoro-onnx numbers)
CHUNK = 1 << 20
PIP_TIMEOUT_S = 900

Progress = Callable[[dict], None]
PipRunner = Callable[[list[str], Callable[[str], None], dict], int]


class InstallError(RuntimeError):
    pass


# --------------------------------------------------------------------------- what is installed
def model_dir(models: Path | None = None) -> Path:
    return (models or paths.MODELS) / "kokoro"


def model_path(models: Path | None = None) -> Path:
    return model_dir(models) / MODEL


def voices_path(models: Path | None = None) -> Path:
    return model_dir(models) / VOICES


def package_installed() -> bool:
    """The Python packages can be imported (not imported here: only found)."""
    try:
        return all(importlib.util.find_spec(n) is not None for n in IMPORT_NAMES)
    except (ImportError, ValueError):
        return False


def files_installed(models: Path | None = None) -> bool:
    d = model_dir(models)
    try:
        return (d / ".installed").is_file() and all((d / n).stat().st_size == SIZES[n] for n in FILES)
    except OSError:
        return False


def installed(models: Path | None = None) -> bool:
    """Cheap: read on every reply, so it trusts the marker and hashes nothing."""
    return files_installed(models) and package_installed()


def pinned() -> bool:
    return all(re.fullmatch(r"[0-9a-f]{64}", str(SHA256.get(n, "")).lower()) for n in FILES)


def check_pinned() -> None:
    if not pinned():
        raise InstallError("This copy of Connor can't check the Kokoro files yet, so it won't install them.")


def python_ok() -> bool:
    """kokoro-onnx 0.6.1 asks for Python below 3.14."""
    return not sys.version_info >= (3, 14)


def check_python() -> None:
    if not python_ok():
        raise InstallError("Kokoro doesn't run on this version of Python yet. Connor's other voices still work.")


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
    """GitHub sends release files on to its own asset host: follow only that, over HTTPS."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl, redirect=True)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, start: int = 0, timeout: float = 60):
    """The response for `url`, from byte `start` on (HTTP Range)."""
    _check_url(url)
    headers = {"User-Agent": "Connor-kokoro-install"}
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


def download(name: str, dest_dir: Path, progress: Callable[[int], None]) -> None:
    """One file into `dest_dir`, checked against SHA256. A valid file already there is kept. A half-done
    download (name.part) carries on where it stopped; one that fails its hash is deleted."""
    size, digest = SIZES[name], SHA256[name].lower()
    dest = dest_dir / name
    if dest.is_file():
        if dest.stat().st_size == size and sha256(dest) == digest:
            progress(size)
            return
        dest.unlink()
    part = dest.with_name(name + ".part")
    have = part.stat().st_size if part.is_file() else 0
    if have > size:
        part.unlink()
        have = 0
    try:
        if have < size:
            with _open(BASE_URL + name, start=have) as r:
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
    except (OSError, urllib.error.URLError) as e:        # the .part stays: Install again carries on
        raise InstallError(f"The download stopped ({type(e).__name__}). Try Install again to carry on.") from e
    if part.stat().st_size != size or sha256(part) != digest:
        part.unlink(missing_ok=True)
        raise InstallError("The download didn't match its checksum, so it was deleted.")
    os.replace(part, dest)


# --------------------------------------------------------------------------- pip
def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", str(name).lower())


def _installed() -> dict[str, tuple[str, list[str]]]:
    """Every distribution in this Python: normalised name -> (version, its requirements). The first one found
    wins, as it does when importing."""
    importlib.invalidate_caches()
    out: dict[str, tuple[str, list[str]]] = {}
    for d in importlib.metadata.distributions():
        name = d.metadata["Name"]
        if not name:
            continue
        try:
            reqs = list(d.requires or [])
        except Exception:                      # damaged metadata: it needs nothing we can see
            reqs = []
        out.setdefault(_norm(name), (str(d.version or ""), reqs))
    return out


def _dists() -> set[str]:
    return set(_installed())


_PEP440 = re.compile(r"(\d+!)?\d+(\.\d+)*((a|b|rc)\d+)?(\.post\d+)?(\.dev\d+)?(\+[a-z0-9]+(\.[a-z0-9]+)*)?", re.I)


def _constraints() -> list[str]:
    """`name==version` for everything installed now, so pip may add packages but never change one Connor uses.
    The two Kokoro packages are left out: the install pins those itself."""
    own = {_norm(re.split(r"[=<>!~ ]", s, maxsplit=1)[0]) for s in PIP_SPECS}
    return [f"{n}=={v}" for n, (v, _) in sorted(_installed().items()) if n not in own and _PEP440.fullmatch(v)]


_REQ_NAME = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _required_names(reqs: list[str]) -> set[str]:
    """The names a distribution's requirements ask for. Optional extras nobody asked for don't count; any other
    marker is taken as true (keeping a package by mistake is harmless, removing one is not)."""
    out = set()
    for r in reqs:
        base, _, marker = str(r).partition(";")
        m = _REQ_NAME.match(base)
        if m and "extra" not in marker:
            out.add(_norm(m.group(1)))
    return out


def _still_needed(packages: list[str], installed: dict[str, tuple[str, list[str]]]) -> set[str]:
    """Those of `packages` that a distribution we are NOT removing needs, directly or through another kept one."""
    mine = {_norm(p) for p in packages}
    keep: set[str] = set()
    for name, (_, reqs) in installed.items():
        if name not in mine:
            keep |= _required_names(reqs) & mine
    todo = list(keep)
    while todo:
        for n in _required_names(installed.get(todo.pop(), ("", []))[1]) & mine:
            if n not in keep:
                keep.add(n)
                todo.append(n)
    return keep


def venv_python() -> str:
    """Connor's own Python: only ever install into the venv that's running, inside the Connor folder."""
    if sys.prefix == sys.base_prefix:
        raise InstallError("Connor isn't running from its own Python folder, so it won't install into it.")
    try:
        Path(sys.prefix).resolve().relative_to(paths.ROOT.resolve())
    except ValueError:
        raise InstallError("Connor's Python folder isn't inside the Connor folder, so it won't install into it.")
    return sys.executable


def _run_pip(argv: list[str], on_line: Callable[[str], None], env: dict) -> int:
    from .. import winproc
    from ..stdio_proc import redact
    job = winproc.Job()
    try:
        proc = winproc.spawn(argv, env=winproc.child_env(env), job=job, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        timer = threading.Timer(PIP_TIMEOUT_S, proc.kill)
        timer.start()
        try:
            for raw in iter(proc.stdout.readline, b""):
                line = redact(raw.decode("utf-8", "replace").rstrip())[:300]
                if line.strip():
                    on_line(line)
            return proc.wait()
        finally:
            timer.cancel()
            proc.stdout.close()
    finally:
        job.close()


_CONFLICT = re.compile(r"conflicting dependencies|ResolutionImpossible|The conflict is caused by")


def _pip(args: list[str], progress: Progress, tools: Path, run: PipRunner | None, python: str | None,
         start: int, end: int, what: str, constrain: bool = False) -> None:
    """pip, hidden, with Connor-local temp files, no cache and no pip config of any kind (--isolated alone still
    reads the machine-wide pip.ini and PIP_CONFIG_FILE). `constrain`: pip may add packages but not change one that
    is installed (-c with every installed version); if that can't be done, it changes nothing and fails."""
    tmp = tools / "_downloads" / "kokoro-pip"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)
    argv = [python or venv_python(), "-m", "pip", *args[:1], "--isolated", "--no-input", "--disable-pip-version-check",
            *args[1:]]
    if constrain:
        pins = tmp / "constraints.txt"
        pins.write_text("\n".join(_constraints()) + "\n", encoding="utf-8")
        argv += ["-c", str(pins)]
    seen = [0]
    conflict = [False]
    tail: list[str] = []

    def on_line(line: str) -> None:
        tail.append(line)
        del tail[:-6]
        if _CONFLICT.search(line):
            conflict[0] = True
        if line.startswith(("Collecting ", "Downloading ", "Installing collected", "Successfully")):
            seen[0] += 1
            pct = start + (end - start) * min(seen[0], 10) / 10
            progress({"stage": "pip", "percent": round(pct, 1), "message": what})

    try:
        code = (run or _run_pip)(argv, on_line, {"TEMP": str(tmp), "TMP": str(tmp), "TMPDIR": str(tmp),
                                                 "PIP_CONFIG_FILE": os.devnull})
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if code != 0:
        log.warning("pip %s failed (exit %s): %s", args[0], code, " | ".join(tail))
        if constrain and conflict[0]:
            raise InstallError("Kokoro needs newer versions of packages Connor already uses. "
                               "Update Connor, then try again.")
        raise InstallError(f"The speech packages couldn't be {'removed' if args[0] == 'uninstall' else 'installed'}. "
                           "Check the internet connection and try again; the details are in Connor's log.")


# --------------------------------------------------------------------------- install / remove
def _marker(models: Path | None) -> dict:
    try:
        d = json.loads((model_dir(models) / ".installed").read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def install(force: bool = False, progress: Progress | None = None, models: Path | None = None,
            tools: Path | None = None, run: PipRunner | None = None, python: str | None = None) -> dict:
    """-> {ok, skipped, size_mb, path}. Raises InstallError. Nothing is touched until the hashes are pinned and
    there is room."""
    progress = progress or (lambda d: None)
    models = models or paths.MODELS
    tools = tools or paths.TOOLS
    check_python()
    check_pinned()
    final = model_dir(models)

    def result(skipped: bool) -> dict:
        return {"ok": True, "skipped": skipped, "path": str(final),
                "size_mb": round(sum(p.stat().st_size for p in final.iterdir() if p.is_file()) / 2**20)}

    if installed(models) and not force:
        progress({"stage": "done", "percent": 100, "message": "already installed"})
        return result(True)
    progress({"stage": "check", "percent": 0, "message": "checking free disk space"})
    need_space(models, NEED_FREE_MB * 2**20)
    final.mkdir(parents=True, exist_ok=True)

    added: list[str] = list(_marker(models).get("packages") or [])
    if force or not package_installed():
        before = _dists()
        _pip(["install", "--index-url", PIP_INDEX, "--only-binary=:all:", "--no-cache-dir", "--no-warn-script-location",
              "--progress-bar", "off", *PIP_SPECS], progress, tools, run, python, 2, 20, "installing the speech packages",
              constrain=True)
        importlib.invalidate_caches()
        added = sorted(set(added) | (_dists() - before))
        if not package_installed():
            raise InstallError("The speech packages installed, but Connor can't load them.")

    total = sum(SIZES.values())
    base = {n: sum(SIZES[m] for m in FILES[:i]) for i, n in enumerate(FILES)}
    last = [0.0]
    for name in FILES:
        label = "the voice model" if name == MODEL else "the voices"

        def tick(done: int, name=name, label=label) -> None:
            now = time.monotonic()
            if now - last[0] > 0.5 or done >= SIZES[name]:
                last[0] = now
                got = base[name] + done
                progress({"stage": "download", "percent": round(20 + 75 * got / total, 1),
                          "message": f"downloading {label}: {got / 1e6:.0f} / {total / 1e6:.0f} MB"})

        download(name, final, tick)
    # (download() has already hashed each file, a kept one included, and deleted any that didn't match)
    (final / ".installed").write_text(json.dumps({
        "package": f"{PACKAGE}=={PACKAGE_VERSION}", "url": BASE_URL, "sha256": {n: SHA256[n].lower() for n in FILES},
        "packages": added, "installed": time.strftime("%Y-%m-%d %H:%M:%S")}), encoding="utf-8")
    r = result(False)
    progress({"stage": "done", "percent": 100, "message": f"installed ({r['size_mb']} MB of voice files)"})
    return r


def uninstall(progress: Progress | None = None, models: Path | None = None, tools: Path | None = None,
              run: PipRunner | None = None, python: str | None = None) -> dict:
    """Delete the voice files, then the packages this install added (the marker lists them).
    -> {ok, removed, packages_left}. The caller must have unloaded the voice first."""
    progress = progress or (lambda d: None)
    tools = tools or paths.TOOLS
    d = model_dir(models)
    packages = [p for p in (_marker(models).get("packages") or []) if re.fullmatch(r"[a-z0-9][a-z0-9._-]*", str(p))]
    # A general library (regex, jsonschema, joblib...) that something else installed here still needs stays.
    keep = _still_needed(packages, _installed()) if packages else set()
    if keep:
        log.info("kokoro remove keeps %s: another installed package still needs %s",
                 ", ".join(sorted(keep)), "it" if len(keep) == 1 else "them")
    progress({"stage": "remove", "percent": 10, "message": "removing the voice files"})
    try:
        if d.exists():
            shutil.rmtree(d)
    except OSError as e:
        raise InstallError("The voice files are in use. Choose another voice, or close Connor, then try again.") from e
    left = False
    gone = [p for p in packages if _norm(p) not in keep]
    if gone:
        try:
            _pip(["uninstall", "-y", *gone], progress, tools, run, python, 30, 90, "removing the speech packages")
        except InstallError as e:
            left = True
            log.warning("kokoro packages left in place: %s", e)
    importlib.invalidate_caches()
    if left:
        # The list went with the folder: keep what is still there, so the next Remove can try again.
        present = _dists()
        still = [p for p in packages if _norm(p) in present]
        try:
            if still:
                d.mkdir(parents=True, exist_ok=True)
                (d / ".installed").write_text(json.dumps({"packages": still}), encoding="utf-8")
        except OSError as e:
            log.warning("couldn't keep the list of kokoro packages left in place: %s", e)
    progress({"stage": "done", "percent": 100, "message": "removed" + (
        ". The packages Kokoro added couldn't be removed while Connor is running: they stay in its Python folder, "
        "and installing again uses them" if left else "")})
    return {"ok": True, "removed": True, "packages_left": left}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Install or remove Connor's free local voice (Kokoro)")
    ap.add_argument("--force", action="store_true", help="install again even if present")
    ap.add_argument("--remove", action="store_true", help="remove the voice files and the packages it added")
    a = ap.parse_args(argv)
    say = lambda d: print(f"[{d['stage']}] {d['message']}", flush=True)       # noqa: E731
    try:
        r = uninstall(progress=say) if a.remove else install(a.force, progress=say)
    except Exception as e:
        print(f"{'remove' if a.remove else 'install'} failed: {e}", file=sys.stderr)
        return 1
    print(json.dumps(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
