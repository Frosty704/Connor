"""Checking a user module folder (scripts/check_module.py, the install step, the coding agent).

    check(folder)        -> Report    static checks + a probe in a SUBPROCESS + the module's tests
    format_report(r)     -> text      PASS / FAIL with the reasons
    await run_check(dir) -> Report    the same, run as `scripts/check_module.py --json` (from the core)

The probe (`python -m connor.modules.check --probe <dir>`) imports the module in its own process,
with a throwaway core (temporary settings and data folder), so broken code can't hurt Connor:
MODULE is instantiated, the settings model, tools and cards are validated, and the module is
started and stopped once.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import package as pkg

CORE_DIR = Path(__file__).resolve().parents[2]            # Connor/core
SCRIPT = CORE_DIR.parent / "scripts" / "check_module.py"
PROBE_TIMEOUT_S = 90.0
TESTS_TIMEOUT_S = 300.0
TOOL_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
MARK = "@@CONNOR_PROBE@@"


@dataclass
class Report:
    ok: bool = False
    folder: str = ""
    id: str = ""
    name: str = ""
    version: str = ""
    created_by: str = ""
    author: str = ""
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    files: int = 0
    python: list[str] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    cards: list[str] = field(default_factory=list)
    has_ui: bool = False
    tests: dict = field(default_factory=lambda: {"ran": False, "ok": True, "summary": ""})

    def to_dict(self) -> dict:
        return asdict(self)


def _env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(CORE_DIR) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["CONNOR_NO_BG_INDEX"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


# --------------------------------------------------------------------------- static
def static_check(folder: Path) -> Report:
    folder = Path(folder).resolve()
    r = Report(folder=str(folder))
    try:
        man = pkg.read_manifest(folder)
    except pkg.PackageError as e:
        r.errors.append(str(e))
        return r
    r.id, r.name, r.version = man.id, man.name, man.version
    r.created_by, r.author = man.created_by, man.author
    r.python, r.secrets = list(man.requires.python), list(man.requires.secrets)
    if not (folder / man.entry).is_file():
        r.errors.append(f"the entry file {man.entry} is missing")
    if man.ui:
        r.has_ui = (folder / man.ui).is_file()
        if not r.has_ui:
            r.errors.append(f"the ui file {man.ui} is missing")
        else:
            r.errors += _ui_problems(folder / man.ui)
    r.files = pkg.file_count(folder)
    if r.files > pkg.MAX_FILES:
        r.errors.append(f"too many files ({r.files}, max {pkg.MAX_FILES})")
    try:
        from . import discover
        if man.id in discover():
            r.errors.append(f"the id '{man.id}' belongs to a built-in module - pick another one")
    except Exception:
        pass
    errs, warns = pkg.scan_imports(folder, man)
    r.errors += errs
    r.warnings += warns
    if not (folder / "tests").is_dir():
        r.notes.append("no tests/ folder (recommended: tests/test_module.py using connor.modules.testing.harness)")
    return r


def _ui_problems(path: Path) -> list[str]:
    """ui.js must be self-contained: no imports (it gets everything through `api`)."""
    src = path.read_text(encoding="utf-8")
    out = []
    if re.search(r"^\s*import\s[^(]", src, re.M) or re.search(r"\bimport\s*\(", src):
        out.append(f"{path.name}: no imports - use only the `api` object passed to register(api)")
    if not re.search(r"export\s+default\s+(async\s+)?function", src):
        out.append(f"{path.name}: must `export default function register(api) {{ ... }}`")
    return out


# --------------------------------------------------------------------------- probe (subprocess side)
def probe(folder: Path) -> dict:
    """Runs inside the probe subprocess. -> {errors, warnings, notes, tools, cards}."""
    out = {"errors": [], "warnings": [], "notes": [], "tools": [], "cards": []}
    folder = Path(folder).resolve()
    man = pkg.read_manifest(folder)
    tmp = Path(tempfile.mkdtemp(prefix="connor-probe-"))
    try:
        from .. import paths
        paths.DATA, paths.CACHE = tmp / "data", tmp / "data" / "cache"
        if folder.name != man.id:                             # load() needs <id>/ as the folder
            copy = tmp / "pkg" / man.id
            shutil.copytree(folder, copy, ignore=shutil.ignore_patterns("__pycache__"))
            folder = copy
        from ..tools import load_all
        from ..tools.base import registry
        from . import discover, import_tools
        load_all()
        import_tools()
        before = dict(registry.tools)
        try:
            m, _ = pkg.load(folder)
        except pkg.PackageError as e:
            out["errors"].append(str(e))
            return out
        if m.settings_model is not None:
            try:
                m.settings_model()
                m.settings_model.model_json_schema()
            except Exception as e:
                out["errors"].append(f"settings_model: needs defaults for every field and a JSON schema ({e})")
        from . import ModuleManager
        try:
            for dotted in m.tools or []:
                ModuleManager._import_tool_module(m, dotted)
        except Exception as e:
            out["errors"].append(f"importing the tool files failed: {type(e).__name__}: {e}")
        for name, spec in registry.tools.items():
            if before.get(name) is spec:
                continue
            if name in before:
                out["errors"].append(f"tool {name} clashes with an existing Connor tool - rename it")
                continue
            if spec.module != m.id:
                out["errors"].append(f"tool {name} is not owned by the module (define it in a file listed in MODULE.tools)")
            if not TOOL_NAME_RE.match(name):
                out["errors"].append(f"tool name {name!r}: 1-64 of a-z A-Z 0-9 _ -")
            if len(spec.description) < 20:
                out["warnings"].append(f"tool {name}: describe what it does and when to use it")
            if not isinstance(spec.params, dict) or spec.params.get("type") != "object":
                out["errors"].append(f"tool {name}: params must be a JSON schema with type 'object'")
            out["tools"].append(name)
        builtin_kinds = set()
        for bm in discover().values():
            builtin_kinds |= {c.kind for c in bm.cards or []}
        for c in m.cards or []:
            if not re.match(r"^[a-z][a-z0-9_]{1,40}$", c.kind or ""):
                out["errors"].append(f"card kind {c.kind!r}: a-z, 0-9 and _")
            if c.kind in builtin_kinds:
                out["errors"].append(f"card kind {c.kind} belongs to a built-in module")
            out["cards"].append(c.kind)
        out.update(_start_stop(m, tmp))
        out["errors"] = out["errors"] + out.pop("start_errors", [])
        return out
    finally:
        try:
            pkg.purge(man.id)
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)


def _start_stop(m, tmp: Path) -> dict:
    """Start and stop the module once in a throwaway core."""
    from .testing import _Core, _Voice
    from . import ModuleManager
    res = {"start_errors": [], "notes": []}

    async def run():
        core = _Core(tmp)
        core.hub.bind_loop(asyncio.get_running_loop())
        core.services["voice"] = _Voice([])

        async def no(*a, **k):
            return "no"
        core.hub.confirm_choice = no
        mm = ModuleManager(core, [m])
        core.modules = mm
        core.settings.update({"modules": {"enabled": {m.id: True}}})
        await mm.start()
        try:
            info = mm.info(m.id)
            if info["running"]:
                st = mm.status_of(m.id)
                res["notes"].append(f"started: LED {st['led']}{' - ' + st['text'] if st['text'] else ''}")
                prompt = "\n".join(mm.prompt_fragments())
                if len(prompt) > 1500:
                    res["notes"].append(f"prompt fragment is long ({len(prompt)} characters) - keep it short")
            elif info.get("missing"):
                res["notes"].append("not started here: " + "; ".join(info["missing"]))
            else:
                res["start_errors"].append(f"start() failed: {info.get('error') or 'unknown error'}")
        finally:
            t0 = time.monotonic()
            await mm.stop()
            if time.monotonic() - t0 > 8:
                res["start_errors"].append("stop() took longer than 8 s")
    asyncio.run(asyncio.wait_for(run(), 60))
    return res


def _run(argv: list[str], timeout: float, **kw) -> subprocess.CompletedProcess:
    """subprocess.run, but a timeout kills the whole process tree. A virtual environment's
    python.exe is a launcher that starts the real interpreter as its child; killing only the
    launcher leaves the child holding the output pipes, and the wait for them never ends."""
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                         text=True, creationflags=_flags(), **kw)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            import psutil
            parent = psutil.Process(p.pid)
            for c in parent.children(recursive=True):
                c.kill()
            parent.kill()
        except Exception:  # noqa: BLE001 - already gone
            p.kill()
        p.communicate(timeout=10)
        raise
    return subprocess.CompletedProcess(argv, p.returncode, out, err)


def _run_probe(folder: Path) -> dict:
    try:
        p = _run([sys.executable, "-m", "connor.modules.check", "--probe", str(folder)], PROBE_TIMEOUT_S, cwd=str(CORE_DIR), env=_env())
    except subprocess.TimeoutExpired:
        return {"errors": [f"the module took longer than {PROBE_TIMEOUT_S:.0f} s to import / start / stop"]}
    for line in reversed(p.stdout.splitlines()):
        if line.startswith(MARK):
            return json.loads(line[len(MARK):])
    tail = (p.stderr or p.stdout).strip().splitlines()[-6:]
    return {"errors": ["the probe crashed: " + " | ".join(tail)]}


def run_tests(folder: Path) -> dict:
    tests = Path(folder) / "tests"
    if not tests.is_dir() or not any(tests.glob("test_*.py")):
        return {"ran": False, "ok": True, "summary": "no tests"}
    try:
        p = _run([sys.executable, "-m", "pytest", str(tests), "-q", "-p", "no:cacheprovider",
                            "-o", "asyncio_mode=auto", "-o", "asyncio_default_fixture_loop_scope=function",
                            "--rootdir", str(folder), "-x"], TESTS_TIMEOUT_S, cwd=str(folder), env=_env())
    except subprocess.TimeoutExpired:
        return {"ran": True, "ok": False, "summary": f"tests took longer than {TESTS_TIMEOUT_S:.0f} s"}
    lines = [l for l in p.stdout.splitlines() if l.strip()]
    summary = next((l for l in reversed(lines) if re.search(r"\d+ (passed|failed|error)", l)), "")
    if not summary:                                  # -q progress lines only: count them
        prog = "".join(l.split()[0] for l in lines if re.match(r"^[.sFExX]+(\s+\[\s*\d+%\])?$", l.strip()))
        summary = f"{prog.count('.')} passed" + (f", {prog.count('F')} failed" if prog.count("F") else "") + \
                  (f", {prog.count('E')} errors" if prog.count("E") else "") if prog else \
                  (lines[-1] if lines else (p.stderr.strip().splitlines() or ["no output"])[-1])
    detail = "\n".join(lines[-25:]) if p.returncode else ""
    return {"ran": True, "ok": p.returncode == 0, "summary": summary.strip("= "), "detail": detail}


# --------------------------------------------------------------------------- whole check
def check(folder: Path, tests: bool = True, probe_it: bool = True) -> Report:
    folder = Path(folder).resolve()
    r = static_check(folder)
    if not r.errors and probe_it:
        pr = _run_probe(Path(folder))
        r.errors += pr.get("errors", [])
        r.warnings += pr.get("warnings", [])
        r.notes += pr.get("notes", [])
        r.tools, r.cards = pr.get("tools", []), pr.get("cards", [])
    if not r.errors and tests:
        r.tests = run_tests(Path(folder))
        if not r.tests["ok"]:
            r.errors.append(f"tests failed: {r.tests['summary']}")
    r.ok = not r.errors
    return r


def format_report(r: Report | dict) -> str:
    d = r.to_dict() if isinstance(r, Report) else r
    head = f"{'PASS' if d['ok'] else 'FAIL'}: {d.get('name') or '?'} ({d.get('id') or '?'}) {d.get('version') or ''}".rstrip()
    lines = [head]
    for e in d.get("errors", []):
        lines.append(f"  error: {e}")
    for w in d.get("warnings", []):
        lines.append(f"  warning: {w}")
    for n in d.get("notes", []):
        lines.append(f"  note: {n}")
    if d.get("tools"):
        lines.append(f"  tools: {', '.join(d['tools'])}")
    if d.get("cards"):
        lines.append(f"  cards: {', '.join(d['cards'])}")
    t = d.get("tests") or {}
    if t.get("ran"):
        lines.append(f"  tests: {t.get('summary')}")
        if not t.get("ok") and t.get("detail"):
            lines += ["    " + x for x in t["detail"].splitlines()[-15:]]
    return "\n".join(lines)


async def run_check(folder: Path, tests: bool = True) -> dict:
    """Run scripts/check_module.py --json on a folder (from the running core)."""
    def go():
        argv = [sys.executable, str(SCRIPT), str(folder), "--json"] + ([] if tests else ["--no-tests"])
        p = _run(argv, PROBE_TIMEOUT_S + TESTS_TIMEOUT_S + 30, cwd=str(CORE_DIR), env=_env())
        try:
            return json.loads(p.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"ok": False, "folder": str(folder), "errors": ["the check script failed: "
                    + " | ".join((p.stderr or p.stdout).strip().splitlines()[-5:])], "warnings": [], "notes": []}
    try:
        return await asyncio.to_thread(go)
    except subprocess.TimeoutExpired:
        return {"ok": False, "folder": str(folder), "errors": ["the check took too long"], "warnings": [], "notes": []}


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Check a Connor user module folder.")
    ap.add_argument("folder")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    ap.add_argument("--no-tests", action="store_true", help="skip the module's tests")
    ap.add_argument("--probe", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if a.probe:
        import logging
        logging.basicConfig(level=logging.WARNING)
        try:
            res = probe(Path(a.folder))
        except Exception as e:  # noqa: BLE001
            res = {"errors": [f"{type(e).__name__}: {e}"]}
        print(MARK + json.dumps(res))
        return 0
    r = check(Path(a.folder), tests=not a.no_tests)
    print(json.dumps(r.to_dict()) if a.json else format_report(r))
    return 0 if r.ok else 1


def hard_exit(code: int) -> None:
    """Exit right after flushing. Native Windows libraries a module (or Connor's own imports) may
    load can hang or crash during interpreter finalization after everything has finished - the
    same reason connor/__main__.py and the test suite end with os._exit."""
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    finally:
        os._exit(int(code or 0))


if __name__ == "__main__":
    hard_exit(main())
