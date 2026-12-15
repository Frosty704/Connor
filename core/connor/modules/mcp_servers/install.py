"""Connor-private installs of MCP server packages: npm (Node.js) and Python packages through uv.

`install("some-mcp-server")` puts the package into `Connor/tools/mcp/<safe-name>/` with

    npm install --prefix <that folder> --no-fund --no-audit --cache Connor/tools/mcp/.npm-cache <pkg>

run as `node <npm-cli.js> ...` (the program behind npm.cmd, so no cmd.exe / PowerShell): nothing
global, no -g, no global npm cache, no npx download cache. The package's `bin` script then
becomes the server's command: `node <absolute path to the script>`. Nothing is registered
anywhere else - no other MCP client's configuration is read or written, so the server is
usable only by Connor. `uninstall()` deletes the folder again.

Python packages (`kind="uv"`) go through Connor's own uv (core/.venv/Scripts/uv.exe, a Python
package of Connor's environment - not a uv the user may have installed):

    uv tool install --force <pkg>      with UV_TOOL_DIR=<folder>/env, UV_TOOL_BIN_DIR=<folder>/bin,
                                        UV_CACHE_DIR / UV_PYTHON_INSTALL_DIR under Connor/tools/mcp/

which is what `uvx` does, but kept. uv picks a Python the package accepts - the system one if it
fits, else it downloads one into Connor/tools/mcp/.uv-python (not registered with Windows, PATH
untouched, the user's own uv configuration ignored). The package's console script in <folder>/bin
becomes the server's command.

Every path this module writes is checked to be inside the Connor folder (`guard`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ... import paths, winproc
from ...mcp_client import redact

log = logging.getLogger(__name__)

INSTALL_TIMEOUT_S = 600.0
MARKER = "connor-install.json"
_NAME = re.compile(r"^(@[a-z0-9][a-z0-9._~-]{0,100}/)?[a-z0-9][a-z0-9._~-]{0,100}$")
_VERSION = re.compile(r"^[A-Za-z0-9._~^+-]{1,64}$")
# PyPI name, optional extras, optional version constraint: foo, foo-bar[cli], foo==1.2, foo>=1,<2
_PY_SPEC = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]{0,100}[A-Za-z0-9])?)(\[[A-Za-z0-9,._ -]{1,80}\])?"
                      r"((?:===?|>=|<=|~=|!=|>|<)[A-Za-z0-9.*+!_-]{1,40}(?:,(?:===?|>=|<=|~=|!=|>|<)[A-Za-z0-9.*+!_-]{1,40}){0,3})?$")
KINDS = ("npm", "uv")


class InstallError(Exception):
    pass


# --------------------------------------------------------------------------- names and places
def parse_spec(spec: str) -> tuple[str, str | None]:
    """"@scope/pkg@1.2.3" -> ("@scope/pkg", "1.2.3"). Only plain registry names (no URLs,
    paths, git or shell characters). Raises InstallError."""
    s = str(spec or "").strip()
    at = s.rfind("@")
    name, ver = (s[:at], s[at + 1:]) if at > 0 else (s, None)
    if not _NAME.match(name) or (ver is not None and not _VERSION.match(ver)):
        raise InstallError("Enter an npm package name like some-mcp-server, @scope/server or name@1.2.3.")
    return name, ver


def parse_py_spec(spec: str) -> tuple[str, str]:
    """"foo-bar[cli]==1.2" -> ("foo-bar", "foo-bar[cli]==1.2"). Only registry names (no URLs,
    paths, git or shell characters). Raises InstallError."""
    s = re.sub(r"\s*([=<>!~,\[\]])\s*", r"\1", str(spec or "").strip())   # "foo >= 1" -> "foo>=1"
    m = _PY_SPEC.match(s) if not re.search(r"\s", s) else None
    if not m:
        raise InstallError("Enter a Python package name like some-mcp-server, name[extra] or name==1.2.3.")
    return m.group(1), s


def parse_any(spec: str, kind: str) -> tuple[str, str]:
    """-> (package name, full spec) for kind "npm" or "uv"."""
    if kind == "uv":
        return parse_py_spec(spec)
    if kind != "npm":
        raise InstallError(f"unknown package kind '{kind}' (npm or uv)")
    name, ver = parse_spec(spec)
    return name, (f"{name}@{ver}" if ver else name)


def safe_name(name: str) -> str:
    s = re.sub(r"[^a-z0-9._-]+", "-", name.lower().lstrip("@").replace("/", "-")).strip(".-")
    return s[:80] or "package"


def server_name(name: str) -> str:
    """A suggested MCP server entry name for a package ("@scope/foo-mcp-server" -> "foo")."""
    base = name.split("/")[-1].lower()
    for affix in ("-mcp-server", "-mcp", "-server"):
        if base.endswith(affix) and len(base) > len(affix):
            base = base[: -len(affix)]
    for affix in ("mcp-server-", "server-", "mcp-"):
        if base.startswith(affix) and len(base) > len(affix):
            base = base[len(affix):]
    s = re.sub(r"_+", "_", re.sub(r"[^a-z0-9]", "_", base)).strip("_")[:24]
    return s or "server"


def base_dir() -> Path:
    return paths.TOOLS / "mcp"


def cache_dir() -> Path:
    return base_dir() / ".npm-cache"


def install_dir(name: str, kind: str = "npm") -> Path:
    # Python packages get a "py-" folder so an npm and a Python package of the same name never collide
    return base_dir() / (("py-" if kind == "uv" else "") + safe_name(name))


def inside(path: Path, root: Path) -> bool:
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False


def guard(path: Path) -> Path:
    """Refuse any write target outside the Connor folder (Connor/, incl. its data/ folder)."""
    if not (inside(path, paths.ROOT) or inside(path, paths.DATA)):
        raise PermissionError(f"refusing to write outside the Connor folder: {path}")
    return Path(path)


# --------------------------------------------------------------------------- npm
def npm_argv() -> list[str]:
    try:
        return winproc.resolve_command("npm")
    except (FileNotFoundError, ValueError) as e:
        raise InstallError(f"npm was not found ({e}). Install Node.js first.") from None


# Some packages depend on packages published on JSR (the public JavaScript registry at jsr.io),
# which npm reaches as the @jsr scope through JSR's npm-compatible endpoint. The scope only
# exists there, so pointing it at JSR never changes where any other package comes from.
JSR_REGISTRY = "https://npm.jsr.io"


def install_argv(spec: str, target: Path, cache: Path) -> list[str]:
    return npm_argv() + ["install", "--prefix", str(target), "--no-fund", "--no-audit",
                         "--cache", str(cache), "--no-update-notifier", f"--@jsr:registry={JSR_REGISTRY}", spec]


def npm_env(cache: Path) -> dict[str, str]:
    return winproc.child_env({"npm_config_cache": str(cache), "npm_config_global": "false",
                              "npm_config_update_notifier": "false", "npm_config_fund": "false",
                              "npm_config_audit": "false", "NO_UPDATE_NOTIFIER": "1"})


def run_npm(argv: list[str], cwd: Path, env: dict, on_line: Callable[[str], None],
            timeout: float = INSTALL_TIMEOUT_S) -> int:
    """Blocking: run the install command (npm or uv) hidden inside a job object, every output
    line -> on_line. -> exit code."""
    job = winproc.Job()
    try:
        proc = winproc.spawn(argv, env=env, cwd=str(cwd), job=job, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        timer = threading.Timer(timeout, proc.kill)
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


def read_bins(target: Path, name: str) -> tuple[str, list[dict]]:
    """(version, [{name, path}]) of the installed package's `bin` scripts (inside target only)."""
    pkg_dir = target / "node_modules" / Path(*name.split("/"))
    try:
        meta = json.loads((pkg_dir / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise InstallError(f"{name} was not installed (no package.json)") from None
    raw = meta.get("bin")
    if isinstance(raw, str):
        raw = {name.split("/")[-1]: raw}
    bins = []
    for bname, rel in (raw or {}).items() if isinstance(raw, dict) else []:
        p = (pkg_dir / str(rel)).resolve()
        if inside(p, target) and p.is_file():
            bins.append({"name": str(bname), "path": str(p)})
    return str(meta.get("version") or ""), bins


def choose_bin(bins: list[dict], name: str) -> dict | None:
    base = name.split("/")[-1]
    return next((b for b in bins if b["name"] == base), None) or (bins[0] if bins else None)


# --------------------------------------------------------------------------- uv (Python packages)
def uv_path() -> Path:
    p = paths.CORE / ".venv" / "Scripts" / "uv.exe"
    if not p.is_file():
        raise InstallError("uv isn't installed in Connor's environment (core\\.venv: pip install uv).")
    return p


def uv_env(target: Path) -> dict[str, str]:
    base = base_dir()
    return winproc.child_env({
        "UV_TOOL_DIR": str(target / "env"), "UV_TOOL_BIN_DIR": str(target / "bin"),
        "UV_CACHE_DIR": str(base / ".uv-cache"), "UV_PYTHON_INSTALL_DIR": str(base / ".uv-python"),
        "UV_PYTHON_BIN_DIR": str(base / ".uv-python" / "bin"),
        "UV_PYTHON_PREFERENCE": "system",          # a fitting system Python first, else a private download
        "UV_PYTHON_INSTALL_REGISTRY": "0",         # never register a downloaded Python with Windows
        "UV_NO_MODIFY_PATH": "1", "UV_NO_CONFIG": "1", "UV_NO_PROGRESS": "1", "NO_COLOR": "1"})


def uv_install_argv(spec: str) -> list[str]:
    return [str(uv_path()), "tool", "install", "--force", spec]


def _norm(s: str) -> str:
    return re.sub(r"[-_.]+", "-", s).lower()


def read_py(target: Path, name: str) -> tuple[str, list[dict]]:
    """(version, [{name, path}]) of the console scripts uv put into <target>/bin."""
    version = ""
    for meta in (target / "env").glob("*/Lib/site-packages/*.dist-info/METADATA"):
        try:
            head = meta.read_text(encoding="utf-8", errors="replace")[:4000]
        except OSError:
            continue
        n = re.search(r"^Name:\s*(.+)$", head, re.M)
        v = re.search(r"^Version:\s*(.+)$", head, re.M)
        if n and v and _norm(n.group(1).strip()) == _norm(name):
            version = v.group(1).strip()
            break
    bins = []
    bdir = target / "bin"
    for exe in sorted(bdir.glob("*.exe")) if bdir.is_dir() else []:
        if inside(exe, target):
            bins.append({"name": exe.stem, "path": str(exe.resolve())})
    return version, bins


def choose_py_bin(bins: list[dict], name: str) -> dict | None:
    n = _norm(name)
    return (next((b for b in bins if _norm(b["name"]) == n), None)
            or next((b for b in bins if "mcp" in b["name"].lower()), None)
            or (bins[0] if bins else None))


# --------------------------------------------------------------------------- install / uninstall
async def install(spec: str, progress: Callable[[str], Any] | None = None,
                  runner: Callable[..., int] | None = None, kind: str = "npm") -> dict:
    """Install a package privately (kind "npm" or "uv").
    -> {package, version, dir, bins, command, args, name, kind}."""
    name, full = parse_any(spec, kind)
    target = guard(install_dir(name, kind))
    target.mkdir(parents=True, exist_ok=True)
    loop = asyncio.get_running_loop()
    tail: list[str] = []

    def on_line(line: str) -> None:
        tail.append(line)
        del tail[:-12]
        if progress is not None:
            loop.call_soon_threadsafe(progress, line)

    if kind == "uv":
        for d in (base_dir() / ".uv-cache", base_dir() / ".uv-python"):
            guard(d).mkdir(parents=True, exist_ok=True)
        argv, env, tool = uv_install_argv(full), uv_env(target), "uv"
    else:
        cache = guard(cache_dir())
        cache.mkdir(parents=True, exist_ok=True)
        argv, env, tool = install_argv(full, target, cache), npm_env(cache), "npm"
    log.info("installing %s (%s) into %s", full, tool, target)
    code = await asyncio.to_thread(runner or run_npm, argv, target, env, on_line)
    if code != 0:
        raise InstallError(f"{tool} failed (exit code {code})" + (f": {tail[-1]}" if tail else ""))
    if kind == "uv":
        version, bins = read_py(target, name)
        best = choose_py_bin(bins, name)
        if best is None:
            raise InstallError(f"{name} installed, but it has no program to start (no console script)")
        command, args = best["path"], []
    else:
        version, bins = read_bins(target, name)
        best = choose_bin(bins, name)
        if best is None:
            raise InstallError(f"{name} installed, but it has no program to start (no 'bin' in its package.json)")
        command, args = "node", [best["path"]]
    result = {"package": name, "version": version, "dir": str(target), "folder": target.name, "bins": bins,
              "command": command, "args": args, "name": server_name(name), "kind": kind, "ts": time.time()}
    guard(target / MARKER).write_text(json.dumps(result, indent=1), encoding="utf-8")
    log.info("installed %s %s (%s)", name, version, best["path"])
    return result


def installed() -> list[dict]:
    out = []
    root = base_dir()
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir()):
        m = d / MARKER
        if d.is_dir() and not d.name.startswith(".") and m.is_file():
            try:
                out.append(json.loads(m.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                out.append({"folder": d.name, "dir": str(d), "package": d.name, "broken": True})
    return out


def uninstall(folder: str) -> bool:
    """Delete tools/mcp/<folder> (only a folder this module installed)."""
    folder = str(folder or "")
    target = base_dir() / folder
    if (not folder or folder.startswith(".") or "/" in folder or "\\" in folder
            or target.resolve().parent != base_dir().resolve() or not (target / MARKER).is_file()):
        raise InstallError(f"'{folder}' is not a package Connor installed")
    guard(target)
    shutil.rmtree(target)
    log.info("uninstalled %s", target)
    return True
