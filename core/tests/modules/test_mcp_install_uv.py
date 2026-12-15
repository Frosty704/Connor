"""Private Python (uv) installs of MCP servers: spec rules, uv kept inside the Connor folder (no
Windows registry, no PATH, no user config), console script -> server command, uninstall."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from connor.modules.mcp_servers import install as installer

from test_mcp_servers_stdio import connor_root  # noqa: F401  (fixture)


def fake_uv(argv, cwd, env, on_line, timeout=None):
    """Stands in for `uv tool install`: checks the private-install environment, then lays out what
    uv would create (a console script in bin/ and the package metadata in env/)."""
    assert argv[1:4] == ["tool", "install", "--force"] and argv[0].endswith("uv.exe")
    target = Path(cwd)
    assert env["UV_TOOL_DIR"] == str(target / "env") and env["UV_TOOL_BIN_DIR"] == str(target / "bin")
    for k in ("UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "UV_PYTHON_BIN_DIR"):
        assert installer.inside(Path(env[k]), installer.base_dir()), k
    assert env["UV_PYTHON_INSTALL_REGISTRY"] == "0" and env["UV_NO_MODIFY_PATH"] == "1" and env["UV_NO_CONFIG"] == "1"
    spec = argv[-1]
    name = spec.split("[")[0].split("=")[0].split(">")[0]
    (target / "bin").mkdir(parents=True)
    (target / "bin" / f"{name}.exe").write_bytes(b"MZ")
    (target / "bin" / "some-helper.exe").write_bytes(b"MZ")
    meta = target / "env" / name / "Lib" / "site-packages" / f"{name.replace('-', '_')}-1.4.0.dist-info"
    meta.mkdir(parents=True)
    (meta / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.4.0\n", encoding="utf-8")
    on_line(f"Installed 1 executable: {name}")
    return 0


@pytest.fixture
def uv_exe(connor_root, monkeypatch):
    exe = connor_root / "core" / ".venv" / "Scripts" / "uv.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    from connor import paths
    monkeypatch.setattr(paths, "CORE", connor_root / "core")
    return exe


def test_python_specs():
    assert installer.parse_py_spec("mcp-server-fetch") == ("mcp-server-fetch", "mcp-server-fetch")
    assert installer.parse_py_spec("notes_tool[cli] >= 1.2") == ("notes_tool", "notes_tool[cli]>=1.2")
    assert installer.parse_py_spec("x==1.0,!=1.0.3")[1] == "x==1.0,!=1.0.3"
    for bad in ("git+https://example.com/x", "x; whoami", "../x", "two words", "x @ https://example.com/x.whl", ""):
        with pytest.raises(installer.InstallError):
            installer.parse_py_spec(bad)
    with pytest.raises(installer.InstallError):
        installer.parse_any("x", "pip")


async def test_uv_install_and_uninstall(connor_root, uv_exe):
    lines = []
    r = await installer.install("mcp-server-notes", progress=lines.append, runner=fake_uv, kind="uv")
    target = connor_root / "tools" / "mcp" / "py-mcp-server-notes"
    exe = target / "bin" / "mcp-server-notes.exe"
    assert r["command"] == str(exe.resolve()) and r["args"] == [] and r["version"] == "1.4.0"
    assert r["kind"] == "uv" and r["name"] == "notes" and (target / installer.MARKER).is_file()
    await asyncio.sleep(0)
    assert lines == ["Installed 1 executable: mcp-server-notes"]
    pk = installer.installed()
    assert [(p["package"], p["kind"]) for p in pk] == [("mcp-server-notes", "uv")]
    assert installer.uninstall("py-mcp-server-notes") and not target.exists()


async def test_uv_missing_or_failing(connor_root, monkeypatch):
    from connor import paths
    monkeypatch.setattr(paths, "CORE", connor_root / "core")        # no uv.exe in this Connor
    with pytest.raises(installer.InstallError, match="uv isn't installed"):
        await installer.install("mcp-server-notes", runner=fake_uv, kind="uv")


async def test_uv_failure_message(connor_root, uv_exe):
    def failing(argv, cwd, env, on_line, timeout=None):
        on_line("error: No solution found when resolving dependencies")
        return 2
    with pytest.raises(installer.InstallError, match="uv failed .*No solution found"):
        await installer.install("mcp-server-notes", runner=failing, kind="uv")


async def test_service_passes_the_kind_and_keeps_used_installs(mini_core, manager_factory, connor_root, monkeypatch):
    from connor.modules import discover
    calls = []

    async def fake_install(spec, progress=None, runner=None, kind="npm"):
        calls.append((spec, kind))
        return {"package": spec, "kind": kind, "command": "x.exe", "args": [], "name": "notes"}
    monkeypatch.setattr(installer, "install", fake_install)
    mini_core.settings.update({"modules": {"enabled": {"mcp_servers": True}, "mcp_servers": {"servers": []}}})
    mm = manager_factory(mini_core, discover()["mcp_servers"])
    await mm.start()
    svc = mini_core.services["mcp_servers"]
    events = []
    mini_core.hub.on_event(lambda t, d: events.append((t, d)))

    async def approve(*a, **k):
        return True
    monkeypatch.setattr(mini_core.hub, "confirm", approve)
    r = await svc._cmd_install({"package": "mcp-server-notes", "kind": "uv"})
    assert r["ok"] and r["kind"] == "uv"
    await svc._install_task
    assert calls == [("mcp-server-notes", "uv")]
    assert any(t == "mcp_servers.install" and d.get("stage") == "done" for t, d in events)
    bad = await svc._cmd_install({"package": "not a package", "kind": "uv"})
    assert not bad["ok"]
    # an install whose program a server uses can't be removed
    folder = connor_root / "tools" / "mcp" / "py-notes"
    (folder / "bin").mkdir(parents=True)
    (folder / installer.MARKER).write_text("{}", encoding="utf-8")
    mini_core.settings.update({"modules": {"mcp_servers": {"servers": [
        {"name": "notes", "transport": "stdio", "command": str(folder / "bin" / "notes.exe"), "enabled": False}]}}})
    r = svc._cmd_uninstall({"folder": "py-notes"})
    assert not r["ok"] and "still used" in r["error"]
    await mm.stop()
