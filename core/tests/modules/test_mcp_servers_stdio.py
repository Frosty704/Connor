"""mcp_servers module: stdio servers (launch, secrets in env, crash restarts with backoff, clean
stop), integrations (attach/detach, raw tools hidden), private npm installs, and a guard that the
module writes only inside the Connor folder (+ keyring)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path

import psutil
import pytest

from connor.modules import discover
from connor.modules.mcp_servers import install as installer
from connor.modules.mcp_servers import integrations
from connor.modules.mcp_servers import service as S
from connor.modules.mcp_servers.integrations.base import Integration, ToolSet
from connor.tools import registry

FAKE = str(Path(__file__).with_name("fake_stdio_mcp.py"))


def stdio(name="local", *extra, **kw) -> dict:
    return {"name": name, "transport": "stdio", "command": sys.executable, "args": [FAKE, *extra], **kw}


async def wait_for(pred, n=300, dt=0.02):
    for _ in range(n):
        if pred():
            return True
        await asyncio.sleep(dt)
    return pred()


async def start(mini_core, manager_factory, servers):
    mini_core.settings.update({"modules": {"enabled": {"mcp_servers": True}, "mcp_servers": {"servers": servers}}})
    mm = manager_factory(mini_core, discover()["mcp_servers"])
    await mm.start()
    assert mm.is_running("mcp_servers"), mm.info("mcp_servers")
    return mm, mini_core.services["mcp_servers"]


def gone(pid) -> bool:
    try:
        p = psutil.Process(pid)
        return not p.is_running() or p.status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


@pytest.fixture
def keyring(monkeypatch):
    from connor import secrets
    store: dict = {}
    monkeypatch.setattr(secrets.keyring, "get_password", lambda svc, name: store.get(name))
    monkeypatch.setattr(secrets.keyring, "set_password", lambda svc, name, v: store.__setitem__(name, v))
    monkeypatch.setattr(secrets.keyring, "delete_password", lambda svc, name: store.pop(name, None))
    return store


# --------------------------------------------------------------------------- stdio servers
async def test_stdio_server_tools_calls_and_clean_stop(mini_core, manager_factory, tmp_path):
    mm, svc = await start(mini_core, manager_factory, [stdio(confirm="never")])
    assert await wait_for(lambda: svc.conns["local"].state == "connected"), svc.conns["local"].error
    conn = svc.conns["local"]
    assert "mcp_local_echo" in conn.registered and registry.tools["mcp_local_echo"].module == "mcp_servers"
    r = await registry.call(mini_core, "mcp_local_echo", {"text": "over stdio"})
    assert r.blocks[0]["text"] == "over stdio"
    cwd = await registry.call(mini_core, "mcp_local_env", {"name": "PWD_CHECK"})
    assert cwd.blocks[0]["text"] == "<unset>"
    assert (tmp_path / "data" / "mcp" / "local").is_dir()                 # default working folder
    info = mini_core.hub.handlers["mcp_servers.status"]({}, None)["servers"][0]
    assert info["led"] == "on" and info["pid"] == conn.client.pid and info["transport"] == "stdio"
    pid = conn.client.pid
    # turning the server off stops the process cleanly
    srv = dict(stdio(confirm="never"), enabled=False)
    mini_core.settings.update({"modules": {"mcp_servers": {"servers": [srv]}}})
    assert await wait_for(lambda: gone(pid))
    assert not any(n.startswith("mcp_local_") for n in registry.tools)
    # ... and so does turning the module off
    mini_core.settings.update({"modules": {"mcp_servers": {"servers": [stdio()]}}})
    assert await wait_for(lambda: "local" in svc.conns and svc.conns["local"].state == "connected")
    pid = svc.conns["local"].client.pid
    await mm.disable("mcp_servers")
    assert gone(pid)


async def test_tools_over_the_limit_are_reported_not_silently_dropped(mini_core, manager_factory):
    mm, svc = await start(mini_core, manager_factory, [stdio(max_tools=2)])
    assert await wait_for(lambda: svc.conns["local"].state == "connected"), svc.conns["local"].error
    conn = svc.conns["local"]
    assert conn.registered == ["mcp_local_echo", "mcp_local_env"] and "crash" in conn.dropped
    info = conn.info()
    total = 2 + len(conn.dropped)
    assert info["led"] == "warn" and info["text"] == f"Connected · 2 of {total} tools"
    assert "Max tools" in info["detail"] and info["dropped"] == conn.dropped
    mini_core.settings.update({"modules": {"mcp_servers": {"servers": [stdio(max_tools=100)]}}})
    assert await wait_for(lambda: "local" in svc.conns and svc.conns["local"].state == "connected"
                          and not svc.conns["local"].dropped)
    assert svc.conns["local"].info()["led"] == "on" and "mcp_local_crash" in registry.tools
    await mm.disable("mcp_servers")


def test_new_servers_offer_up_to_100_tools():
    from connor.modules.mcp_servers.settings import MCPServer
    assert MCPServer.model_validate(stdio()).max_tools == 100


async def test_env_secret_from_keyring_never_logged(mini_core, manager_factory, keyring, caplog):
    caplog.set_level(logging.DEBUG)
    keyring["local_api_token"] = "tok-1234567890-secret"
    mm, svc = await start(mini_core, manager_factory, [stdio("local", "--echo-env", "SERVICE_TOKEN",
                                                            env={"SERVICE_TOKEN": "secret:local_api_token",
                                                                 "PLAIN": "visible"}, confirm="never")])
    assert await wait_for(lambda: svc.conns["local"].state == "connected"), svc.conns["local"].error
    r = await registry.call(mini_core, "mcp_local_env", {"name": "SERVICE_TOKEN"})
    assert r.blocks[0]["text"] == "tok-1234567890-secret"               # the child got the real value
    r = await registry.call(mini_core, "mcp_local_env", {"name": "PLAIN"})
    assert r.blocks[0]["text"] == "visible"
    await asyncio.sleep(0.3)
    assert "tok-1234567890-secret" not in caplog.text
    assert "SERVICE_TOKEN=[secret]" in caplog.text
    assert "tok-1234567890" not in mini_core.settings.path.read_text(encoding="utf-8")
    from connor import secrets
    assert secrets.status()["local_api_token"]["module"] == "mcp_servers"     # listed in the Keys tab
    info = mini_core.hub.handlers["mcp_servers.status"]({}, None)["servers"][0]
    assert "tok-1234567890" not in json.dumps(info)


async def test_missing_secret_or_program_is_an_error_not_a_crash(mini_core, manager_factory, keyring):
    mm, svc = await start(mini_core, manager_factory, [
        stdio("nokey", env={"X_TOKEN": "secret:not_set_anywhere"}),
        {"name": "noprog", "transport": "stdio", "command": "surely-not-a-program-xyz"},
        stdio("dies", "--crash-on-start")])
    assert await wait_for(lambda: all(svc.conns[n].state == "error" for n in ("nokey", "noprog"))
                          and svc.conns["dies"].state == "restarting")
    assert "not_set_anywhere" in svc.conns["nokey"].error and "Keys tab" in svc.conns["nokey"].error
    assert "not found" in svc.conns["noprog"].error
    # a server that exits at startup is retried (test_mcp_servers_retry.py); the two that can't
    # be launched as configured stay errors
    assert svc.conns["dies"].error == "retrying in 1 s - " + svc.conns["dies"].error.split(" - ", 1)[1]
    assert "missing configuration" in svc.conns["dies"].error            # its stderr explains it
    assert svc.conns["dies"].crashes == []                               # not counted as crashes
    assert svc.conns["nokey"].task.done() and svc.conns["noprog"].task.done()
    assert mm.status_of("mcp_servers")["led"] == "err"


async def test_crash_restarts_with_backoff_then_gives_up(mini_core, manager_factory, monkeypatch):
    monkeypatch.setattr(S, "BACKOFF_S", (0.05, 0.1))
    monkeypatch.setattr(S, "MAX_CRASHES", 2)
    mm, svc = await start(mini_core, manager_factory, [stdio(confirm="never")])
    assert await wait_for(lambda: svc.conns["local"].state == "connected")
    conn = svc.conns["local"]
    for n in (1, 2):
        pid = conn.client.pid
        r = await registry.call(mini_core, "mcp_local_crash", {})
        assert r.is_error
        assert await wait_for(lambda: conn.state == "connected" and conn.client.pid != pid), conn.error
        assert len(conn.crashes) == n
    await registry.call(mini_core, "mcp_local_crash", {})
    assert await wait_for(lambda: conn.state == "error")
    assert "stopped restarting after 2 crashes" in conn.error and "exit code 3" in conn.error
    assert mm.status_of("mcp_servers")["led"] == "err"
    r = await mini_core.hub.handlers["mcp_servers.test"]({"name": "local"}, None)   # Test starts it again
    assert r["ok"] and conn.crashes == []


# --------------------------------------------------------------------------- integrations
NOTES = ToolSet()


@NOTES.tool(name="notes_count", description="How many notes there are.")
async def notes_count(ctx):
    host = ctx.service("mcp_servers")
    client = host.conns["notes"].client
    return (await client.call_tool("echo", {"text": "3 notes"})).text


class NotesIntegration(Integration):
    id = "notes_test"
    name = "Notes (test)"
    preset = {"name": "notes"}
    tools_module = __name__
    calls: list = []

    async def attach(self, ictx):
        self.calls.append(("attach", ictx.server_name))
        ictx.command("notes_test.ping")(lambda data, client: {"pong": True})

    async def detach(self, ictx):
        self.calls.append(("detach", ictx.server_name))

    async def on_connection(self, ictx, connected):
        self.calls.append(("connection", connected))

    def prompt(self, ictx):
        return "- Notes: notes_count."

    def vocab_bias(self, ictx):
        return ["Quillfeather"]


TOOLS = NOTES                                    # tools_module = this test module


@pytest.fixture
def notes_integration(monkeypatch):
    integ = NotesIntegration()
    integ.calls = []
    monkeypatch.setattr(integrations, "_found", {**integrations.discover(), "notes_test": integ})
    return integ


async def test_integration_replaces_raw_tools_and_detaches(mini_core, manager_factory, notes_integration):
    mm, svc = await start(mini_core, manager_factory, [
        stdio("notes", integration="notes_test", confirm="never"), stdio("plain", confirm="never")])
    assert await wait_for(lambda: all(c.state == "connected" for c in svc.conns.values()))
    assert await wait_for(lambda: svc.conns["notes"].attached and len(notes_integration.calls) >= 2)
    assert notes_integration.calls[:2] == [("attach", "notes"), ("connection", True)]
    assert svc.conns["notes"].registered == [] and "notes_count" in registry.tools     # raw tools hidden
    assert "mcp_plain_echo" in registry.tools
    r = await registry.call(mini_core, "notes_count", {})
    assert r.blocks[0]["text"] == "3 notes"
    assert "notes_test.ping" in mini_core.hub.handlers
    frags = "\n".join(mm.prompt_fragments())
    assert "- Notes: notes_count." in frags and "mcp_<server>_<tool>" in frags
    assert "Quillfeather" in mm.vocab_bias()
    info = {i["name"]: i for i in mini_core.hub.handlers["mcp_servers.status"]({}, None)["servers"]}
    assert info["notes"]["integration"]["attached"] and info["notes"]["tools"] == ["notes_count"]
    mini_core.settings.update({"modules": {"mcp_servers": {"servers": [
        dict(stdio("notes", integration="notes_test"), enabled=False), stdio("plain")]}}})
    assert await wait_for(lambda: "notes" in svc.conns and not svc.conns["notes"].cfg.enabled
                          and not svc.conns["notes"].attached)
    assert ("detach", "notes") in notes_integration.calls
    assert "notes_count" not in registry.tools and "notes_test.ping" not in mini_core.hub.handlers
    assert "Quillfeather" not in mm.vocab_bias()


async def test_unknown_integration_is_shown_not_fatal(mini_core, manager_factory):
    mm, svc = await start(mini_core, manager_factory, [stdio("odd", integration="no_such_thing")])
    info = mini_core.hub.handlers["mcp_servers.status"]({}, None)["servers"][0]
    assert info["led"] == "err" and "unknown integration" in info["detail"]


def test_catalog_offers_the_foobar_preset():
    cat = {c["id"]: c for c in integrations.catalog()}
    p = cat["foobar2000"]["preset"]
    assert (p["name"], p["transport"], p["integration"], p["url"]) == ("foobar2000", "sse", "foobar2000",
                                                                       "http://localhost:9910/sse")
    assert p["integration_settings"] == {"playlist": "Connor", "autostart": True}


def test_stdio_settings_validation():
    from connor.config import Settings

    def srv(**kw):
        return Settings.model_validate({"modules": {"mcp_servers": {"servers": [kw]}}}).modules.section("mcp_servers").servers[0]
    s = srv(name="a", transport="stdio", command="node", args=["C:/x/server.js"], env={"API_TOKEN": "secret:a_token"})
    assert s.url == "" and s.secret_refs() == {"API_TOKEN": "a_token"}
    for bad in ({"name": "a", "transport": "stdio"},                                    # no command
                {"name": "a", "transport": "stdio", "command": "C:/x/run.ps1"},
                {"name": "a", "transport": "stdio", "command": "node", "env": {"1BAD": "x"}},
                {"name": "a", "transport": "stdio", "command": "node", "env": {"K": "secret:no spaces"}},
                {"name": "a", "url": ""}):
        with pytest.raises(Exception):
            srv(**bad)
    f = srv(name="fb", url="http://localhost:9910/sse", transport="sse", integration="foobar2000")
    assert f.integration_settings == {"playlist": "Connor", "autostart": True}


# --------------------------------------------------------------------------- private installs
@pytest.fixture
def connor_root(tmp_path, monkeypatch):
    from connor import paths
    root = tmp_path / "Connor"
    (root / "tools").mkdir(parents=True)
    monkeypatch.setattr(paths, "ROOT", root)
    monkeypatch.setattr(paths, "TOOLS", root / "tools")
    monkeypatch.setattr(paths, "DATA", root / "data")
    monkeypatch.setattr(paths, "CACHE", root / "data" / "cache")
    return root


def fake_npm(argv, cwd, env, on_line, timeout=None):
    """Stands in for npm: checks the private-install flags, then lays out node_modules."""
    assert "install" in argv and "-g" not in argv and "--global" not in argv
    i = argv.index("--prefix")
    target = Path(argv[i + 1])
    cache = Path(argv[argv.index("--cache") + 1])
    assert target == Path(cwd) and env["npm_config_cache"] == str(cache) and env["npm_config_global"] == "false"
    assert "--no-fund" in argv and "--no-audit" in argv
    spec = argv[-1]
    name = spec if not spec[1:].count("@") else spec[:spec.rfind("@")]
    pkg = target / "node_modules" / Path(*name.split("/"))
    (pkg / "dist").mkdir(parents=True)
    (pkg / "dist" / "index.js").write_text("// server", encoding="utf-8")
    (pkg / "package.json").write_text(json.dumps({"name": name, "version": "1.2.3",
                                                  "bin": {name.split("/")[-1]: "dist/index.js"}}), encoding="utf-8")
    on_line(f"added 1 package for {name}")
    return 0


def test_spec_parsing_and_names():
    assert installer.parse_spec("@scope/notes-mcp@1.2.3") == ("@scope/notes-mcp", "1.2.3")
    assert installer.parse_spec("notes-mcp-server") == ("notes-mcp-server", None)
    for bad in ("", "../x", "a b", "x&calc", "https://evil/x.tgz", "C:\\x", "git+ssh://x", "x@1|2", "UPPER"):
        with pytest.raises(installer.InstallError):
            installer.parse_spec(bad)
    assert installer.safe_name("@scope/notes-mcp") == "scope-notes-mcp"
    assert installer.server_name("@scope/notes-mcp-server") == "notes"
    assert installer.server_name("mcp-server-weather") == "weather"


async def test_install_and_uninstall_stay_in_tools_mcp(connor_root):
    lines = []
    r = await installer.install("@scope/notes-mcp@1.2.3", progress=lines.append, runner=fake_npm)
    target = connor_root / "tools" / "mcp" / "scope-notes-mcp"
    script = target / "node_modules" / "@scope" / "notes-mcp" / "dist" / "index.js"
    assert r["command"] == "node" and r["args"] == [str(script.resolve())] and r["version"] == "1.2.3"
    assert r["name"] == "notes" and (target / installer.MARKER).is_file()
    await asyncio.sleep(0)
    assert lines == ["added 1 package for @scope/notes-mcp"]
    assert [p["package"] for p in installer.installed()] == ["@scope/notes-mcp"]
    with pytest.raises(installer.InstallError):
        installer.uninstall("..")
    with pytest.raises(installer.InstallError):
        installer.uninstall(".npm-cache")
    assert installer.uninstall("scope-notes-mcp") and not target.exists()


async def test_install_failure_and_package_without_a_program(connor_root):
    def failing(argv, cwd, env, on_line, timeout=None):
        on_line("npm error 404 Not Found")
        return 1
    with pytest.raises(installer.InstallError, match="404"):
        await installer.install("notes-mcp", runner=failing)

    def no_bin(argv, cwd, env, on_line, timeout=None):
        pkg = Path(cwd) / "node_modules" / "notes-lib"
        pkg.mkdir(parents=True)
        (pkg / "package.json").write_text('{"name": "notes-lib", "version": "1.0.0"}', encoding="utf-8")
        return 0
    with pytest.raises(installer.InstallError, match="no program"):
        await installer.install("notes-lib", runner=no_bin)


async def test_install_command_confirms_first(mini_core, manager_factory, connor_root, monkeypatch):
    monkeypatch.setattr(installer, "run_npm", fake_npm)
    mm, svc = await start(mini_core, manager_factory, [])
    events = []
    mini_core.hub.on_event(lambda t, d: events.append((t, d)) if t == "mcp_servers.install" else None)
    answers = iter([False, True])

    async def confirm(title, detail="", kind="generic", **kw):
        assert kind == "mcp_install" and "notes-mcp" in title and "tools" in detail
        return next(answers)
    monkeypatch.setattr(mini_core.hub, "confirm", confirm)
    r = await mini_core.hub.handlers["mcp_servers.install"]({"package": "notes-mcp"}, None)
    assert r["ok"] and r["started"]
    await svc._install_task
    assert [d["stage"] for _, d in events] == ["cancelled"]
    assert not (connor_root / "tools" / "mcp" / "notes-mcp").exists()
    r = await mini_core.hub.handlers["mcp_servers.install"]({"package": "notes-mcp"}, None)
    await svc._install_task
    stages = [d["stage"] for _, d in events]
    assert stages[1] == "installing" and stages[-1] == "done", stages
    done = events[-1][1]["result"]
    assert done["name"] == "notes" and done["command"] == "node"
    bad = await mini_core.hub.handlers["mcp_servers.install"]({"package": "x && calc"}, None)
    assert bad["ok"] is False
    # an installed package that a server still uses can't be removed
    mini_core.settings.update({"modules": {"mcp_servers": {"servers": [
        {"name": "notes", "transport": "stdio", "command": "node", "args": done["args"], "enabled": False}]}}})
    r = mini_core.hub.handlers["mcp_servers.uninstall"]({"folder": "notes-mcp"}, None)
    assert r["ok"] is False and "notes" in r["error"]


# --------------------------------------------------------------------------- write guard
class WriteAudit:
    """Records every file-system write Python makes (sys.addaudithook can't be removed, so the
    hook checks a flag)."""
    active = False
    writes: list[str] = []
    installed = False

    @classmethod
    def install(cls):
        if cls.installed:
            return
        cls.installed = True

        def hook(event, args):
            if not cls.active:
                return
            if event == "open":
                path, mode, flags = (list(args) + [None, None, 0])[:3]
                if isinstance(path, (str, bytes, os.PathLike)):
                    m = str(mode or "")
                    if any(c in m for c in "wax+") or (isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)):
                        cls.writes.append(os.fsdecode(path))
            elif event in ("os.mkdir", "os.remove", "os.rename", "os.rmdir", "shutil.rmtree", "shutil.copyfile",
                           "os.replace", "os.truncate"):
                if args and isinstance(args[0], (str, bytes, os.PathLike)):
                    cls.writes.append(os.fsdecode(args[0]))
        sys.addaudithook(hook)


async def test_module_writes_only_inside_the_connor_folder(mini_core, manager_factory, connor_root, monkeypatch,
                                                           keyring):
    """Installing, configuring and running stdio servers touches only Connor's own folder (and
    the keyring) - never another MCP client's configuration."""
    monkeypatch.setattr(installer, "run_npm", fake_npm)
    WriteAudit.install()
    WriteAudit.writes = []
    WriteAudit.active = True
    try:
        mm, svc = await start(mini_core, manager_factory, [stdio(confirm="never")])
        assert await wait_for(lambda: svc.conns["local"].state == "connected")
        await registry.call(mini_core, "mcp_local_echo", {"text": "x"})
        monkeypatch.setattr(mini_core.hub, "confirm", lambda *a, **k: asyncio.sleep(0, True))
        await mini_core.hub.handlers["mcp_servers.install"]({"package": "notes-mcp"}, None)
        await svc._install_task
        mini_core.hub.handlers["mcp_servers.uninstall"]({"folder": "notes-mcp"}, None)
        await mini_core.hub.handlers["mcp_servers.set_token"]({"name": "local", "token": "t0ken-value"}, None)
        await mm.disable("mcp_servers")
    finally:
        WriteAudit.active = False
    allowed = [connor_root.resolve(), mini_core.settings.path.parent.resolve()]
    outside = [w for w in WriteAudit.writes
               if not any(Path(w).resolve().is_relative_to(a) for a in allowed)]
    assert WriteAudit.writes and outside == [], outside
    home = Path.home().resolve()
    for w in WriteAudit.writes:
        assert not Path(w).resolve().is_relative_to(home / ".config"), w
        assert "opencode" not in w.lower() and "claude" not in Path(w).name.lower()


def test_npm_install_can_reach_jsr_packages(connor_root):
    argv = installer.install_argv("some-server", connor_root / "tools" / "mcp" / "x", installer.cache_dir())
    assert "--@jsr:registry=https://npm.jsr.io" in argv and argv[-1] == "some-server"
    assert "-g" not in argv and "--global" not in argv
