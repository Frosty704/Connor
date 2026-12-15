"""User modules: Connor's hot-swappable module package format.

A user module is a folder `Connor/modules/<id>/` (installable from a folder or a .zip of it):

    <id>/
      module.json      manifest (Manifest below)
      module.py        entry: exports MODULE (a connor.modules.base.Module instance)
      *.py             more code - relative imports inside the folder only
      ui.js            optional: an ES module `export default function register(api) {...}`
      tests/           optional: pytest files, run by scripts/check_module.py
      .deps/           Python packages from manifest requires.python (pip --target), managed by Connor

Python code may import only the stdlib, its declared packages, its own files, and the public
Connor API (PUBLIC_API). It is imported as the package `connor_user_modules.<id>` and can be
loaded, unloaded (sys.modules purged) and loaded again without restarting Connor.
"""
from __future__ import annotations

import ast
import importlib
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
import types
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

log = logging.getLogger(__name__)

CONNOR_API = 1
PKG = "connor_user_modules"
MANIFEST = "module.json"
ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
PIP_SPEC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9,._-]+\])?"
                         r"((==|>=|<=|~=|!=|>|<)[A-Za-z0-9.*+!_-]+(,(==|>=|<=|~=|!=|>|<)[A-Za-z0-9.*+!_-]+)*)?$")
MAX_FILES = 400
MAX_BYTES = 20 * 1024 * 1024
SKIP_DIRS = {"__pycache__", ".deps", ".git", "node_modules", ".venv", "venv", ".pytest_cache", ".mypy_cache"}
DEPS_TIMEOUT_S = 900.0

# THE stable public API for module code: module -> the names it may import from it.
PUBLIC_API: dict[str, tuple[str, ...]] = {
    "connor.modules.base": ("Module", "ModuleContext", "Status", "CardKind", "Requires"),
    "connor.tools.base": ("tool", "ToolContext", "ToolResult"),
    "connor.names": ("rank", "decide", "did_you_mean", "name_score", "fuzzy_score"),
    "connor.secrets": ("get",),
    "connor.modules.testing": ("harness", "load"),          # for a module's tests/ only
}
TEST_ONLY = {"connor.modules.testing"}
TEST_EXTRA = {"pytest", "pytest_asyncio"}
BUNDLED = {"pydantic"}                       # shipped with Connor (settings models need it)


class PackageError(Exception):
    """A module package is invalid or can't be installed (user-facing message)."""


# --------------------------------------------------------------------------- manifest
class Requirements(BaseModel):
    model_config = ConfigDict(extra="forbid")
    python: list[str] = Field(default_factory=list)      # pip specs: "requests", "rich>=13"
    secrets: list[str] = Field(default_factory=list)     # keyring names the module needs
    modules: list[str] = Field(default_factory=list)     # other modules that must be running

    @field_validator("python")
    @classmethod
    def _pip(cls, v: list[str]) -> list[str]:
        v = [str(s).strip() for s in v or []]
        bad = [s for s in v if not PIP_SPEC_RE.match(s)]
        if bad:
            raise ValueError(f"requires.python: plain package names with optional versions only, not {bad}")
        return v

    @field_validator("secrets", "modules")
    @classmethod
    def _names(cls, v: list[str]) -> list[str]:
        v = [str(s).strip() for s in v or []]
        bad = [s for s in v if not re.match(r"^[A-Za-z0-9_]{1,64}$", s)]
        if bad:
            raise ValueError(f"names are letters, digits and _: {bad}")
        return v


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    name: str
    version: str
    description: str = ""
    connor_api: int = CONNOR_API
    entry: str = "module.py"
    ui: str = ""
    requires: Requirements = Field(default_factory=Requirements)
    author: str = ""
    created_by: Literal["coding_agent", "user", ""] = ""

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not ID_RE.match(str(v or "")):
            raise ValueError("id: 2-32 characters a-z, 0-9 and _, starting with a letter")
        return v

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = str(v or "").strip()
        if not 1 <= len(v) <= 60:
            raise ValueError("name: 1-60 characters")
        return v

    @field_validator("version")
    @classmethod
    def _version(cls, v: str) -> str:
        if not re.match(r"^\d+(\.\d+){0,3}([.-][A-Za-z0-9]+)?$", str(v or "")):
            raise ValueError("version: like 1.0 or 0.3.1")
        return v

    @field_validator("connor_api")
    @classmethod
    def _api(cls, v: int) -> int:
        if v != CONNOR_API:
            raise ValueError(f"connor_api must be {CONNOR_API}")
        return v

    @field_validator("entry", "ui")
    @classmethod
    def _rel(cls, v: str, info) -> str:
        v = str(v or "").strip().replace("\\", "/")
        if not v:
            if info.field_name == "entry":
                raise ValueError("entry: the Python file that exports MODULE")
            return v
        if v.startswith("/") or ":" in v or any(p in ("", "..", ".") for p in v.split("/")):
            raise ValueError(f"{info.field_name}: a relative path inside the module folder")
        ext = ".py" if info.field_name == "entry" else ".js"
        if not v.endswith(ext):
            raise ValueError(f"{info.field_name} must be a {ext} file")
        return v


def read_manifest(folder: Path) -> Manifest:
    p = Path(folder) / MANIFEST
    if not p.is_file():
        raise PackageError(f"no {MANIFEST} in {folder}")
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise PackageError(f"{MANIFEST} is not valid JSON: {e}") from None
    try:
        return Manifest.model_validate(raw)
    except Exception as e:  # pydantic ValidationError
        raise PackageError(f"{MANIFEST}: {_short_validation(e)}") from None


def _short_validation(e: Exception) -> str:
    errs = getattr(e, "errors", None)
    if callable(errs):
        try:
            return "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in errs())
        except Exception:
            pass
    return str(e)


# --------------------------------------------------------------------------- import scan
def _imports(path: Path) -> list[tuple[int, int, str, list[str]]]:
    """(line, level, module, names) for every import in a file."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                out.append((node.lineno, 0, a.name, []))
        elif isinstance(node, ast.ImportFrom):
            out.append((node.lineno, node.level, node.module or "", [a.name for a in node.names]))
    return out


def dep_import_names(specs: list[str], folder: Path | None = None) -> set[str]:
    """Top-level import names a module's declared packages probably provide."""
    names = set()
    for s in specs:
        base = re.split(r"[\[<>=!~]", s, maxsplit=1)[0]
        names |= {base.lower().replace("-", "_"), base.lower().replace("-", "_").replace(".", "_")}
    deps = Path(folder) / ".deps" if folder else None
    if deps and deps.is_dir():
        for p in deps.iterdir():
            if p.is_dir() and not p.name.endswith((".dist-info", ".egg-info")) and p.name != "bin":
                names.add(p.name.lower())
            elif p.suffix == ".py":
                names.add(p.stem.lower())
    return names


def py_files(folder: Path) -> list[Path]:
    return [p for p in sorted(Path(folder).rglob("*.py")) if not (set(p.relative_to(folder).parts[:-1]) & SKIP_DIRS)]


def scan_imports(folder: Path, man: Manifest) -> tuple[list[str], list[str]]:
    """(errors, warnings): syntax errors are errors; imports outside the public API, the stdlib,
    the module's own files and its declared packages are warnings."""
    errors, warnings = [], []
    folder = Path(folder)
    own = {p.stem for p in folder.glob("*.py")} | {p.name for p in folder.iterdir() if p.is_dir()}
    deps = dep_import_names(man.requires.python, folder)
    std = set(getattr(sys, "stdlib_module_names", ()))
    for f in py_files(folder):
        rel = f.relative_to(folder).as_posix()
        is_test = rel.startswith("tests/") or f.name.startswith("test_") or f.name == "conftest.py"
        try:
            imports = _imports(f)
        except SyntaxError as e:
            errors.append(f"{rel}:{e.lineno}: syntax error: {e.msg}")
            continue
        for line, level, mod, names in imports:
            if level:                                       # relative: inside the folder
                continue
            top = mod.split(".")[0]
            where = f"{rel}:{line}"
            if top == "connor":
                allowed = PUBLIC_API.get(mod)
                if allowed is None and names:
                    sub = [f"{mod}.{n}" for n in names if f"{mod}.{n}" in PUBLIC_API]
                    if sub and len(sub) == len(names):
                        continue                            # from connor.modules import base? -> fine if public
                if allowed is None:
                    warnings.append(f"{where}: '{mod}' is not part of Connor's public module API")
                elif mod in TEST_ONLY and not is_test:
                    warnings.append(f"{where}: '{mod}' is for a module's tests only")
                else:
                    extra = [n for n in names if n not in allowed and n != "*"]
                    if extra:
                        warnings.append(f"{where}: {', '.join(extra)} from '{mod}' are not public API "
                                        f"(public: {', '.join(allowed)})")
            elif top == PKG:
                warnings.append(f"{where}: import your own files relatively (from . import ...)")
            elif top in std or top in own or top in BUNDLED or top.lower() in deps or (is_test and top in TEST_EXTRA):
                continue
            else:
                warnings.append(f"{where}: '{top}' is not in the standard library or requires.python")
    return errors, warnings


# --------------------------------------------------------------------------- staging (folder / zip)
def _safe_parts(name: str) -> list[str]:
    n = name.replace("\\", "/")
    if n.startswith("/") or re.match(r"^[A-Za-z]:", n):
        raise PackageError(f"refusing an absolute path in the package: {name}")
    parts = [p for p in n.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise PackageError(f"refusing a path that leaves the module folder: {name}")
    return parts


def _skip(parts: list[str]) -> bool:
    return any(p in SKIP_DIRS for p in parts[:-1]) or (parts and parts[-1] in SKIP_DIRS)


def stage(source: Path, staging_root: Path) -> Path:
    """Copy a module folder or extract a .zip into a fresh staging folder (limits checked,
    zip-slip safe, no links). -> the staged module folder (contains module.json)."""
    source = Path(source)
    staging_root.mkdir(parents=True, exist_ok=True)
    dest = staging_root / f".staging-{uuid.uuid4().hex[:8]}"
    raw = dest / "src"
    raw.mkdir(parents=True)
    try:
        if source.is_dir():
            _copy_dir(source, raw)
        elif source.is_file() and source.suffix.lower() == ".zip":
            _extract(source, raw)
        else:
            raise PackageError(f"{source} is neither a module folder nor a .zip")
        root = raw
        if not (raw / MANIFEST).is_file():                  # a zip of the folder: one top-level dir
            subs = [p for p in raw.iterdir() if p.is_dir()]
            if len(subs) == 1 and (subs[0] / MANIFEST).is_file():
                root = subs[0]
            else:
                raise PackageError(f"no {MANIFEST} at the top of the package")
        man = read_manifest(root)
        final = dest / man.id                                # the folder is named after its id
        root.rename(final)
        return final
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise


def _copy_dir(src: Path, dest: Path) -> None:
    n, size = 0, 0
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        rel_dir = Path(dirpath).relative_to(src)
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for d in dirnames:
            if _is_link(Path(dirpath) / d):
                raise PackageError(f"refusing a linked folder in the package: {rel_dir / d}")
        for f in filenames:
            p = Path(dirpath) / f
            if _is_link(p):
                raise PackageError(f"refusing a linked file in the package: {rel_dir / f}")
            n += 1
            size += p.stat().st_size
            if n > MAX_FILES or size > MAX_BYTES:
                raise PackageError(f"the module is too big (max {MAX_FILES} files / {MAX_BYTES // 2**20} MB)")
            out = dest / rel_dir / f
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, out)


def _is_link(p: Path) -> bool:
    try:
        st = os.lstat(p)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)   # reparse point


def _extract(zpath: Path, dest: Path) -> None:
    try:
        zf = zipfile.ZipFile(zpath)
    except zipfile.BadZipFile as e:
        raise PackageError(f"not a valid .zip: {e}") from None
    with zf:
        infos = zf.infolist()
        files = [i for i in infos if not i.is_dir()]
        if len(files) > MAX_FILES or sum(i.file_size for i in files) > MAX_BYTES:
            raise PackageError(f"the module is too big (max {MAX_FILES} files / {MAX_BYTES // 2**20} MB)")
        root = dest.resolve()
        for i in files:
            parts = _safe_parts(i.filename)
            if not parts or _skip(parts):
                continue
            if stat.S_ISLNK(i.external_attr >> 16):
                raise PackageError(f"refusing a link in the package: {i.filename}")
            out = dest.joinpath(*parts)
            if not str(out.resolve()).startswith(str(root)):
                raise PackageError(f"refusing a path that leaves the module folder: {i.filename}")
            out.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(i) as r, open(out, "wb") as w:
                shutil.copyfileobj(r, w)


def file_count(folder: Path) -> int:
    return sum(1 for p in Path(folder).rglob("*") if p.is_file() and not (set(p.relative_to(folder).parts) & SKIP_DIRS))


def discard(staged: Path) -> None:
    """Remove a staging folder (stage() returns <staging>/<id>)."""
    top = Path(staged).parent
    if top.name.startswith(".staging-"):
        shutil.rmtree(top, ignore_errors=True)


def commit(staged: Path, root: Path, module_id: str) -> Path:
    target = Path(root) / module_id
    if target.exists():
        raise PackageError(f"modules/{module_id} already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(staged), str(target))
    discard(staged)
    return target


def trash(folder: Path, trash_root: Path, module_id: str, settings: Any = None) -> Path:
    """Move an uninstalled module to trash_root/<id>-<timestamp>/ (with its settings section)."""
    trash_root.mkdir(parents=True, exist_ok=True)
    out = trash_root / f"{module_id}-{time.strftime('%Y%m%d-%H%M%S')}"
    n = 1
    while out.exists():
        n += 1
        out = trash_root / f"{module_id}-{time.strftime('%Y%m%d-%H%M%S')}-{n}"
    shutil.move(str(folder), str(out))
    if settings is not None:
        (out / "settings.backup.json").write_text(json.dumps(settings, indent=2, default=str), encoding="utf-8")
    return out


# --------------------------------------------------------------------------- Python packages
def install_deps(folder: Path, specs: list[str], on_line: Callable[[str], None] | None = None,
                 runner: Callable[..., int] | None = None) -> None:
    """pip install --target <folder>/.deps with Connor's own Python (hidden, in a job object)."""
    if not specs:
        return
    for s in specs:
        if not PIP_SPEC_RE.match(s):
            raise PackageError(f"refusing the package spec {s!r}")
    target = Path(folder) / ".deps"
    target.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-m", "pip", "install", "--target", str(target), "--no-input",
            "--disable-pip-version-check", "--no-warn-script-location", "--upgrade", *specs]
    code = (runner or _run)(argv, on_line or (lambda line: None))
    if code != 0:
        raise PackageError(f"pip failed (exit code {code}) installing {', '.join(specs)}")


def _run(argv: list[str], on_line: Callable[[str], None]) -> int:
    from .. import winproc
    from ..stdio_proc import redact
    job = winproc.Job()
    try:
        proc = winproc.spawn(argv, env=winproc.child_env(), job=job, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        timer = threading.Timer(DEPS_TIMEOUT_S, proc.kill)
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


# --------------------------------------------------------------------------- loading
_DEP_PATHS: dict[str, str] = {}


def ensure_parent(root: Path) -> None:
    """The `connor_user_modules` package whose path is the user-module folder."""
    pkg = sys.modules.get(PKG)
    if pkg is None:
        pkg = types.ModuleType(PKG)
        pkg.__doc__ = "Connor user modules (Connor/modules/<id>/)"
        pkg.__path__ = []
        sys.modules[PKG] = pkg
    path = str(Path(root))
    if path not in pkg.__path__:
        pkg.__path__.insert(0, path)


def package_name(module_id: str) -> str:
    return f"{PKG}.{module_id}"


def load(folder: Path):
    """Import a user module folder -> (Module, Manifest). Raises PackageError (with the cause)."""
    from .base import Module
    folder = Path(folder)
    man = read_manifest(folder)
    if folder.name != man.id:
        raise PackageError(f"the folder name {folder.name!r} must equal the manifest id {man.id!r}")
    if not (folder / man.entry).is_file():
        raise PackageError(f"the entry file {man.entry} is missing")
    purge(man.id)
    ensure_parent(folder.parent)
    deps = folder / ".deps"
    if deps.is_dir():
        sys.path.insert(0, str(deps))
        _DEP_PATHS[man.id] = str(deps)
    modname = package_name(man.id) + "." + man.entry[:-3].replace("/", ".")
    try:
        importlib.invalidate_caches()
        mod = importlib.import_module(modname)
        m = getattr(mod, "MODULE", None)
        if isinstance(m, type):
            m = m()
        if not isinstance(m, Module):
            raise PackageError(f"{man.entry} must export MODULE = <a Module subclass instance>")
        if m.id != man.id:
            raise PackageError(f"MODULE.id {m.id!r} must equal the manifest id {man.id!r}")
    except PackageError:
        purge(man.id)
        raise
    except Exception as e:
        purge(man.id)
        raise PackageError(f"importing {man.entry} failed: {type(e).__name__}: {e}") from e
    m.name = m.name or man.name
    m.version = man.version
    m.description = m.description or man.description
    m.package = {"path": str(folder), "manifest": man}
    return m, man


def purge(module_id: str) -> list[str]:
    """Forget every imported piece of a user module (and its .deps path). -> purged names."""
    prefix = package_name(module_id)
    gone = [k for k in list(sys.modules) if k == prefix or k.startswith(prefix + ".")]
    for k in gone:
        sys.modules.pop(k, None)
    dep = _DEP_PATHS.pop(module_id, None)
    if dep and dep in sys.path:
        sys.path.remove(dep)
    importlib.invalidate_caches()
    return gone


def user_dirs(root: Path) -> list[Path]:
    root = Path(root)
    if not root.is_dir():
        return []
    return [p for p in sorted(root.iterdir()) if p.is_dir() and not p.name.startswith((".", "_"))
            and (p / MANIFEST).is_file()]


def is_inside(path: Path, root: Path) -> bool:
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False
