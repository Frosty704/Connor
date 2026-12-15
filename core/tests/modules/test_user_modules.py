"""User modules (Connor/modules/<id>/): install / reload / uninstall at runtime, zip packages
(zip-slip, id clash), Python deps (mocked pip), failure isolation, the check script (subprocess),
the ui.js route, the coding-agent create flow (fake agent), confirmation gating, the public API."""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from connor import config, paths
from connor.modules import ModuleManager, package as pkg, workspace
from connor.modules.check import format_report
from connor.tools.base import module_of, registry

TEMPLATE = workspace.TEMPLATE
SCRIPT = paths.ROOT / "scripts" / "check_module.py"


def copy_template(dest_parent: Path, mid: str = "focus_timer", **manifest) -> Path:
    dest = dest_parent / mid
    shutil.copytree(TEMPLATE, dest, ignore=shutil.ignore_patterns("__pycache__"))
    if mid != "focus_timer":
        for f in dest.rglob("*"):
            if f.is_file() and f.suffix in (".py", ".js", ".json"):
                f.write_text(f.read_text(encoding="utf-8").replace("focus_timer", mid), encoding="utf-8")
    if manifest:
        man = json.loads((dest / "module.json").read_text(encoding="utf-8"))
        man.update(manifest)
        (dest / "module.json").write_text(json.dumps(man), encoding="utf-8")
    return dest


@pytest.fixture
async def mm(mini_core, tmp_path, monkeypatch):
    """A manager with no built-ins, a temp user-module folder and trash, confirms answered."""
    monkeypatch.setattr(paths, "MODULES_DEV", tmp_path / "modules-dev")
    m = ModuleManager(mini_core, [], user_root=tmp_path / "modules")
    m.trash_root = tmp_path / "trash"
    mini_core.modules = m
    m.asked = []
    m.answers = []

    async def confirm(title, detail="", kind="generic", timeout=90.0, auto_approve_s=None, spoken=None):
        m.asked.append({"title": title, "detail": detail, "kind": kind, "spoken": spoken})
        return m.answers.pop(0) if m.answers else True
    monkeypatch.setattr(mini_core.hub, "confirm", confirm)
    await m.start()
    yield m
    await m.stop()
    for mid in list(m.entries):
        if m.is_user(mid):
            m._unload_user(mid)


def purged(mid: str) -> bool:
    return not any(k == f"connor_user_modules.{mid}" or k.startswith(f"connor_user_modules.{mid}.") for k in sys.modules)


# --------------------------------------------------------------------------- install / reload / uninstall
async def test_install_reload_uninstall_at_runtime(mm, mini_core, tmp_path):
    src = copy_template(tmp_path / "src")
    r = await mm.install(str(src))
    assert r["ok"], r
    assert r["report"]["ok"] and r["report"]["tests"]["ran"] and r["report"]["tests"]["ok"]
    ask = mm.asked[0]
    assert ask["kind"] == "module_install" and "Focus timer" in ask["title"]
    assert "same permissions as Connor" in ask["detail"] and "Python packages: none" in ask["detail"]
    assert (tmp_path / "modules" / "focus_timer" / "module.json").is_file()
    assert not list((tmp_path / "modules").glob(".staging-*"))
    info = mm.info("focus_timer")
    assert info["user"] and info["running"] and info["ui_url"] == "/modules/focus_timer/ui.js" and info["removable"]
    assert sorted(t.name for t in registry.of_module("focus_timer")) == ["focus_start", "focus_status", "focus_stop"]
    assert config.MODULE_MODELS["focus_timer"].__name__ == "FocusSettings"
    assert mini_core.settings.s.modules.section("focus_timer").minutes == 25
    assert module_of("connor_user_modules.focus_timer.tools") == "focus_timer"
    res = await registry.call(mini_core, "focus_start", {"minutes": 3})
    assert not res.is_error and "3 minutes" in res.blocks[0]["text"]
    assert "focus_timer.status" in mini_core.hub.handlers
    # reload picks up an edit without a restart
    tools_py = tmp_path / "modules" / "focus_timer" / "tools.py"
    tools_py.write_text(tools_py.read_text(encoding="utf-8").replace("Focus session started", "Focus on"), encoding="utf-8")
    old_spec = registry.tools["focus_start"]
    r = await mm.reload("focus_timer")
    assert r["ok"] and mm.is_running("focus_timer")
    assert registry.tools["focus_start"] is not old_spec
    res = await registry.call(mini_core, "focus_start", {"minutes": 2})
    assert res.blocks[0]["text"].startswith("Focus on")
    # uninstall: everything goes, the folder lands in the trash with its settings
    mini_core.settings.update({"modules": {"focus_timer": {"minutes": 40}}})
    r = await mm.uninstall("focus_timer")
    assert r["ok"]
    assert not registry.of_module("focus_timer") and "focus_timer.status" not in mini_core.hub.handlers
    assert "focus_timer" not in config.MODULE_MODELS and "focus_timer" not in mm.entries and purged("focus_timer")
    assert "focus_timer" not in mini_core.services
    trash = Path(r["trash"])
    assert trash.parent == tmp_path / "trash" and (trash / "module.json").is_file()
    assert json.loads((trash / "settings.backup.json").read_text())["minutes"] == 40
    assert not (tmp_path / "modules" / "focus_timer").exists()
    assert all(m["id"] != "focus_timer" for m in mm.list())


async def test_builtins_cannot_be_removed_or_reloaded(mini_core, manager_factory):
    from connor.modules import discover
    m = manager_factory(mini_core, discover()["markets"])
    r = await m.uninstall("markets")
    assert not r["ok"] and "built in" in r["error"]
    assert m.info("markets")["builtin"] and not m.info("markets")["removable"]
    assert not (await m.reload("markets"))["ok"]


async def test_install_confirm_declined(mm, tmp_path):
    mm.answers = [False]
    r = await mm.install(str(copy_template(tmp_path / "src")))
    assert r["declined"] and not (tmp_path / "modules" / "focus_timer").exists() and "focus_timer" not in mm.entries


# --------------------------------------------------------------------------- zip packages
def make_zip(path: Path, files: dict[str, str]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return path


def tree(folder: Path, prefix: str = "") -> dict[str, str]:
    return {prefix + f.relative_to(folder).as_posix(): f.read_text(encoding="utf-8")
            for f in folder.rglob("*") if f.is_file() and "__pycache__" not in f.parts}


async def test_zip_install_and_refusals(mm, tmp_path):
    files = tree(TEMPLATE, "focus_timer/")
    z = make_zip(tmp_path / "focus.zip", files)
    r = await mm.install(str(z), enable=False)
    assert r["ok"], r
    assert mm.is_user("focus_timer") and not mm.is_running("focus_timer")
    await mm.uninstall("focus_timer")
    evil = make_zip(tmp_path / "evil.zip", {**files, "../escaped.txt": "x"})
    r = await mm.install(str(evil))
    assert not r["ok"] and "leaves the module folder" in r["error"]
    assert not (tmp_path / "escaped.txt").exists()
    absolute = make_zip(tmp_path / "abs.zip", {**files, "C:/Windows/x.txt": "x"})
    assert "absolute" in (await mm.install(str(absolute)))["error"]
    clash = {k: (v.replace('"id": "focus_timer"', '"id": "markets"') if k.endswith("module.json") else v)
             for k, v in files.items()}
    r = await mm.install(str(make_zip(tmp_path / "clash.zip", clash)))
    assert not r["ok"] and "built-in" in r["error"]
    assert not list((tmp_path / "modules").glob(".staging-*"))


def test_stage_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(pkg, "MAX_FILES", 3)
    src = copy_template(tmp_path / "src")
    with pytest.raises(pkg.PackageError, match="too big"):
        pkg.stage(src, tmp_path / "staging")
    with pytest.raises(pkg.PackageError):
        pkg.stage(tmp_path / "nothing", tmp_path / "staging")


# --------------------------------------------------------------------------- Python packages
async def test_python_deps_go_into_the_module_folder(mm, tmp_path):
    src = copy_template(tmp_path / "src", "dep_timer", requires={"python": ["tinyhelper==1.0"], "secrets": [], "modules": []})
    (src / "tools.py").write_text((src / "tools.py").read_text(encoding="utf-8").replace(
        "from connor.tools.base", "import tinyhelper\nfrom connor.tools.base"), encoding="utf-8")
    ran = []

    def fake_pip(argv, on_line):
        target = Path(argv[argv.index("--target") + 1])
        assert argv[:3] == [sys.executable, "-m", "pip"] and argv[-1] == "tinyhelper==1.0"
        (target / "tinyhelper").mkdir(parents=True)
        (target / "tinyhelper" / "__init__.py").write_text("VALUE = 7\n")
        on_line("Successfully installed tinyhelper-1.0")
        ran.append(argv)
        return 0
    r = await mm.install(str(src), deps_runner=fake_pip)
    assert r["ok"], r.get("report") and format_report(r["report"])
    assert "tinyhelper==1.0" in mm.asked[0]["detail"]
    assert ran and (tmp_path / "modules" / "dep_timer" / ".deps" / "tinyhelper").is_dir()
    assert sys.modules["tinyhelper"].VALUE == 7
    await mm.uninstall("dep_timer")
    assert not any(p.endswith(".deps") and "dep_timer" in p for p in sys.path)
    sys.modules.pop("tinyhelper", None)
    with pytest.raises(pkg.PackageError):
        pkg.install_deps(tmp_path, ["https://example.com/evil.whl"], runner=fake_pip)


# --------------------------------------------------------------------------- failures stay contained
async def test_failing_modules_are_isolated(mm, mini_core, tmp_path):
    root = tmp_path / "modules"
    bad = copy_template(root, "broken_import")
    (bad / "module.py").write_text("raise RuntimeError('boom at import')\n", encoding="utf-8")
    fails = copy_template(root, "broken_start")
    (fails / "module.py").write_text((fails / "module.py").read_text(encoding="utf-8").replace(
        "        from .service import", "        raise RuntimeError('boom at start')\n        from .service import"),
        encoding="utf-8")
    r = await mm.rescan()
    assert r["new"] == ["broken_start"] and "boom at import" in r["errors"]["broken_import"]["error"]
    listed = {m["id"]: m for m in mm.list()}
    assert listed["broken_import"]["broken"] and listed["broken_import"]["user"] and listed["broken_import"]["removable"]
    assert listed["broken_import"]["status"]["led"] == "err"
    info = await mm.enable("broken_start")
    assert not info["running"] and "boom at start" in info["error"]
    assert mm.status_of("broken_start")["led"] == "err"
    assert not {t.name for t in registry.available(mini_core)} & {"focus_start", "focus_status"}   # never offered
    assert (await mm.uninstall("broken_import"))["ok"] and not (root / "broken_import").exists()


# --------------------------------------------------------------------------- check script
def run_check(folder: Path, *args) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), str(folder), *args], capture_output=True, text=True,
                          timeout=400, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def test_check_script_pass_and_fail(tmp_path):
    p = run_check(TEMPLATE)
    assert p.returncode == 0, p.stdout + p.stderr
    assert p.stdout.startswith("PASS: Focus timer (focus_timer)") and "warning" not in p.stdout
    assert "tests: 2 passed" in p.stdout
    bad = copy_template(tmp_path, "syntax_err")
    (bad / "tools.py").write_text("def broken(:\n", encoding="utf-8")
    p = run_check(bad, "--json")
    r = json.loads(p.stdout.strip().splitlines()[-1])
    assert p.returncode == 1 and not r["ok"] and any("syntax error" in e for e in r["errors"])
    clash = copy_template(tmp_path, "clash_tool")
    (clash / "tools.py").write_text((clash / "tools.py").read_text(encoding="utf-8").replace(
        'name="focus_status"', 'name="weather"'), encoding="utf-8")
    p = run_check(clash, "--no-tests")
    assert p.returncode == 1 and "clashes with an existing Connor tool" in p.stdout
    internal = copy_template(tmp_path, "internal_imp")
    (internal / "service.py").write_text("from connor.hub import Hub\n" + (internal / "service.py").read_text(encoding="utf-8"),
                                         encoding="utf-8")
    p = run_check(internal, "--no-tests")
    assert "'connor.hub' is not part of Connor's public module API" in p.stdout
    failing = copy_template(tmp_path, "red_tests")
    (failing / "tests" / "test_module.py").write_text("def test_no():\n    assert False\n", encoding="utf-8")
    p = run_check(failing)
    assert p.returncode == 1 and "tests failed" in p.stdout


def test_public_api_only_in_the_template():
    man = pkg.read_manifest(TEMPLATE)
    errors, warnings = pkg.scan_imports(TEMPLATE, man)
    assert errors == [] and warnings == []
    seen = set()
    for f in pkg.py_files(TEMPLATE):
        for _, level, mod, names in pkg._imports(f):
            if mod.startswith("connor"):
                assert mod in pkg.PUBLIC_API, (f, mod)
                assert set(names) <= set(pkg.PUBLIC_API[mod]), (f, names)
                seen.add(mod)
    assert {"connor.modules.base", "connor.tools.base", "connor.modules.testing"} <= seen
    ui = (TEMPLATE / "ui.js").read_text(encoding="utf-8")
    assert not re.search(r"^\s*import\s", ui, re.M) and "export default function register(api)" in ui


def test_agents_md_covers_the_public_api(tmp_path):
    ws = workspace.ensure_workspace(tmp_path / "ws")
    md = (ws / "AGENTS.md").read_text(encoding="utf-8")
    for mod, names in pkg.PUBLIC_API.items():
        assert f"`{mod}`" in md, mod
        for n in names:
            assert re.search(rf"\b{re.escape(n)}\b", md), f"{mod}.{n} missing from AGENTS.md"
    for needle in ("module.json", "harness", "check_module.py", "UI api", "connor_api", "never paths"):
        assert needle in md, needle
    assert (ws / "template" / "focus_timer" / "module.json").is_file()


# --------------------------------------------------------------------------- the ui.js route
async def test_ui_route_serves_only_installed_user_modules(mm, mini_core, tmp_path):
    from aiohttp.test_utils import TestClient, TestServer
    from connor.server import build_app
    assert (await mm.install(str(copy_template(tmp_path / "src")), enable=False))["ok"]
    (tmp_path / "modules" / "loose").mkdir()
    (tmp_path / "modules" / "loose" / "ui.js").write_text("export default () => {}")
    app = build_app(mini_core.hub, "tok", mini_core)
    async with TestClient(TestServer(app)) as c:
        r = await c.get("/modules/focus_timer/ui.js", params={"token": "tok"})
        assert r.status == 200 and "javascript" in r.headers["Content-Type"]
        assert "export default function register(api)" in await r.text()
        assert (await c.get("/modules/focus_timer/ui.js")).status == 401
        assert (await c.get("/modules/focus_timer/ui.js", params={"token": "nope"})).status == 401
        assert (await c.get("/modules/loose/ui.js", params={"token": "tok"})).status == 404       # not installed
        assert (await c.get("/modules/markets/ui.js", params={"token": "tok"})).status == 404      # built-in
        assert (await c.get("/modules/..%2F..%2Fx/ui.js", params={"token": "tok"})).status == 404


# --------------------------------------------------------------------------- the coding agent writes one
class FakeAgentService:
    name = "coding_agent"

    def __init__(self, answer=True):
        self.started = []
        self.answer = answer

    def agent_cfg(self):
        return object()

    async def start_task(self, text, project=None, origin="voice", turn_id=None, workspace=None, title=None, on_done=None):
        self.started.append({"text": text, "workspace": workspace, "title": title, "on_done": on_done})
        return {"ok": True} if self.answer else {"ok": False, "declined": True, "message": "no"}


async def test_module_create_with_the_coding_agent(mm, mini_core, tmp_path):
    r = await mm.create("a weather station reader")
    assert not r["ok"] and "Coding agent module" in r["error"]
    agent = FakeAgentService()
    mini_core.services["coding_agent"] = agent
    r = await mm.create("Show readings from my local weather station")
    assert r["ok"] and r["id"] == "show_readings_from"
    task = agent.started[0]
    ws = tmp_path / "modules-dev"
    assert task["workspace"] == {"name": "Connor modules", "path": str(ws)} and task["title"].startswith("New module")
    assert "AGENTS.md" in task["text"] and str(SCRIPT) in task["text"] and "show_readings_from" in task["text"]
    folder = ws / "show_readings_from"
    man = pkg.read_manifest(folder)
    assert man.id == "show_readings_from" and man.created_by == "coding_agent"
    assert (ws / "AGENTS.md").is_file() and (ws / "template" / "focus_timer").is_dir()
    # the "agent" is done (the renamed template passes): Connor checks it and asks before installing
    await task["on_done"](object())
    assert mm.asked[-1]["kind"] == "module_install" and "created by the coding agent" in mm.asked[-1]["detail"]
    assert mm.is_user("show_readings_from") and mm.is_running("show_readings_from")
    assert mm.info("show_readings_from")["created_by"] == "coding_agent"
    # a failing result is reported, not installed
    r = await mm.create("count my steps", module_id="step_counter")
    (ws / "step_counter" / "tools.py").write_text("this is not python", encoding="utf-8")
    await agent.started[-1]["on_done"](object())
    assert not mm.is_user("step_counter") and not mm.last_create["report"]["ok"]
    # the user declines the install
    r = await mm.create("track water", module_id="water_log")
    mm.answers = [False]
    await agent.started[-1]["on_done"](object())
    assert not mm.is_user("water_log")
    # an agent start the user declined leaves no folder behind
    mini_core.services["coding_agent"] = FakeAgentService(answer=False)
    r = await mm.create("anything", module_id="never_made")
    assert not r["ok"] and not (ws / "never_made").exists()


async def test_agent_tools_are_confirm_gated(mm, mini_core, tmp_path):
    from connor.tools import load_all
    load_all()
    src = copy_template(tmp_path / "src")
    mm.answers = [False]
    r = await registry.call(mini_core, "module_install", {"path": str(src)})
    assert "the user said no" in r.blocks[0]["text"] and not mm.is_user("focus_timer")
    r = await registry.call(mini_core, "module_install", {"path": str(src)})
    assert not r.is_error and mm.is_running("focus_timer")
    lst = (await registry.call(mini_core, "module_list", {})).blocks[0]["text"]
    assert "Focus timer (focus_timer, user" in lst
    mm.answers = [False]
    r = await registry.call(mini_core, "module_uninstall", {"id": "focus_timer"})
    assert "the user said no" in r.blocks[0]["text"] and mm.is_user("focus_timer")
    r = await registry.call(mini_core, "module_uninstall", {"id": "focus_timer"})
    assert not r.is_error and not mm.is_user("focus_timer")
    assert mm.asked[-1]["kind"] == "module_uninstall"


def test_manifest_rules():
    ok = {"id": "my_mod", "name": "My mod", "version": "1.0"}
    assert pkg.Manifest.model_validate(ok).entry == "module.py"
    for bad in ({**ok, "id": "My-Mod"}, {**ok, "entry": "../x.py"}, {**ok, "ui": "C:/x.js"}, {**ok, "connor_api": 2},
                {**ok, "requires": {"python": ["pkg; os_name=='nt'"]}}, {**ok, "surprise": 1}, {**ok, "version": "one"}):
        with pytest.raises(Exception):
            pkg.Manifest.model_validate(bad)
