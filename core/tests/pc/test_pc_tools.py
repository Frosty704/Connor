"""PC tool tests. Every side-effecting path is mocked: nothing here sends keys,
messages, power commands or closes/kills anything."""
import asyncio
import json
from pathlib import Path

import pytest

from connor.config import Settings
from connor.tools import load_all, registry
from connor.modules.discord.tools import send as discord
from connor.tools.pc import _win, apps, input as pcinput, shell, system, web

load_all()
PC_TOOLS = [t for t in registry.tools.values() if t.category == "pc"]


def run(c):
    return asyncio.run(c)


def text(res):
    return " ".join(b.get("text", "") for b in res.blocks)


# --------------------------------------------------------------------------- registry / schemas
_JSON_TYPES = {"object", "string", "integer", "number", "boolean", "array", "null"}


def _check_schema(s, path="$"):
    assert isinstance(s, dict), path
    t = s.get("type")
    assert t in _JSON_TYPES, f"{path}: bad type {t}"
    if "enum" in s:
        assert isinstance(s["enum"], list) and s["enum"], path
    if t == "object":
        props = s.get("properties", {})
        assert isinstance(props, dict)
        for k, v in props.items():
            _check_schema(v, f"{path}.{k}")
        for r in s.get("required", []):
            assert r in props, f"{path}: required {r} not in properties"


def test_load_all_and_schemas():
    from connor.tools import failed
    assert not {k: v for k, v in failed.items() if ".pc." in k}
    names = {t.name for t in PC_TOOLS}
    expected = {"open_app", "close_app", "list_running_apps", "search_apps", "focus_window", "window_action",
                "list_windows", "media_control", "now_playing", "set_volume", "mute", "set_app_volume", "get_volume",
                "type_text", "press_keys", "get_clipboard", "set_clipboard", "open_url", "open_path", "find_files",
                "recent_files", "screenshot_desktop", "discord_send_message", "run_powershell",
                "lock_pc", "power_action", "kill_process", "open_settings_page"}
    assert expected <= names, expected - names
    for t in PC_TOOLS:
        _check_schema(t.params)
        assert t.params["type"] == "object"
        assert len(t.description) > 30
        json.dumps(t.anthropic_schema())
    try:
        import jsonschema
    except ImportError:
        return
    for t in PC_TOOLS:
        jsonschema.Draft202012Validator.check_schema(t.params)


def test_smart_flags():
    assert registry.tools["screenshot_desktop"].smart
    assert registry.tools["run_powershell"].smart


# --------------------------------------------------------------------------- discord
# Sends go through the background bridge only (there is no main-client automation any
# more); the full off/starting/not-logged-in flows are tested against the real bridge
# service in tests/discord_bridge/test_bridge_tools.py.
@pytest.mark.parametrize("title,rec,ok", [
    ("@Alice - Discord", "alice", True),
    ("Discord | @alice_99", "alice_99", True),
    ("#general | My Server - Discord", "#general", True),
    ("@John Smith - Discord", "john", True),
    ("@Bob - Discord", "alice", False),
    ("Friends - Discord", "alice", False),
    ("Discord", "discord", False),
    ("#general | Server - Discord", "al", False),
    # a user recipient must land in a DM, never a server/channel with a similar name
    ("Tommy Fan Club - Discord", "tom fox", False),
    ("#tom-fox | Tom Fox Club - Discord", "tom fox", False),
    ("@tom fox - Discord", "tom fox", True),
])
def test_title_matches(title, rec, ok):
    assert discord.title_matches(title, rec) is ok


@pytest.mark.parametrize("rec,query", [
    ("tom fox", "@tom fox"),
    ("@lulu", "@lulu"),
    ("  Alice ", "@Alice"),
    ("#general", "#general"),
])
def test_switcher_query_restricts_to_users(rec, query):
    assert discord.switcher_query(rec) == query


class _FakeBridge:
    """Ready background bridge (readiness API of connor.modules.discord.bridge.service)."""

    def __init__(self, ok=True, state="ready", status="confirmed"):
        self.ok, self.sent, self.state, self.last_send_status = ok, [], state, status
        self.status = {"running": True, "logged_in": True, "mode": "hidden", "last_error": "boom"}

    def readiness(self):
        return self.state

    async def ensure_ready(self, start=None, timeout=45.0):
        return self.state

    def not_ready_text(self, st):
        return f"not ready: {st} - nothing was sent."

    async def send(self, friend, text):
        self.sent.append((friend, text))
        return self.ok


class _Ctx:
    def __init__(self, bridge, approve=True):
        from types import SimpleNamespace as NS
        self.settings = NS(modules=NS(discord=NS(send_enabled=True, friends=[])))
        self._bridge, self._approve, self.confirms = bridge, approve, []

    def service(self, name):
        return self._bridge if name == "discord_bridge" else None

    async def confirm(self, title, detail="", kind="generic", **kw):
        self.confirms.append((title, detail, kind))
        return self._approve

    async def run_sync(self, fn, *a, **kw):  # nothing may run desktop automation
        raise AssertionError("desktop automation used")


async def test_discord_send_uses_background_bridge():
    b = _FakeBridge()
    ctx = _Ctx(b)
    res = await discord.discord_send_message(ctx, "@tom fox", "hey")
    assert not res.is_error and b.sent == [("tom fox", "hey")]
    assert ctx.confirms == [("Send Discord message?", 'To: tom fox\n"hey"', "discord")]


async def test_discord_bridge_declined_sends_nothing():
    b = _FakeBridge()
    res = await discord.discord_send_message(_Ctx(b, approve=False), "tomfox", "hey")
    assert b.sent == [] and "Cancelled" in res.summary()


async def test_discord_bridge_failure_does_not_fall_back():
    b = _FakeBridge(ok=False)
    res = await discord.discord_send_message(_Ctx(b), "tomfox", "hey")
    assert res.is_error and "check the DM before retrying" in res.summary()


async def test_discord_unconfirmed_reported_as_sent():
    b = _FakeBridge(status="unconfirmed")
    res = await discord.discord_send_message(_Ctx(b), "tomfox", "hey")
    assert not res.is_error and "Don't resend" in res.summary()


async def test_discord_not_ready_sends_nothing():
    b = _FakeBridge(state="not_logged_in")
    res = await discord.discord_send_message(_Ctx(b), "tomfox", "hey")
    assert res.is_error and b.sent == [] and "nothing was sent" in res.summary()


async def test_discord_channels_refused():
    b = _FakeBridge()
    ctx = _Ctx(b)
    res = await discord.discord_send_message(ctx, "#general", "hey")
    assert res.is_error and b.sent == [] and ctx.confirms == []


def test_discord_disabled(ctx):
    ctx._settings = Settings.model_validate({"modules": {"discord": {"send_enabled": False}}})
    res = run(registry.tools["discord_send_message"].handler(ctx, recipient="A", message="b"))
    assert res.is_error


# --------------------------------------------------------------------------- shell
def test_shell_gate(monkeypatch, ctx):
    called = []
    monkeypatch.setattr(shell, "run", lambda c, *a: called.append(c))
    ctx._settings = Settings.model_validate({"pc": {"allow_shell": False}})
    res = run(registry.tools["run_powershell"].handler(ctx, command="Get-Date", reason="time"))
    assert res.is_error and not called and not ctx.confirms


def test_shell_declined_and_approved(monkeypatch, ctx):
    called = []
    monkeypatch.setattr(shell, "run", lambda c, *a: called.append(c) or
                        {"code": 0, "timed_out": False, "stdout": "ok", "stderr": ""})
    cmd = 'Get-ChildItem "C:\\Temp" | Select -First 3'
    ctx.approve = False
    res = run(registry.tools["run_powershell"].handler(ctx, command=cmd, reason="list temp"))
    assert "not run" in text(res) and not called
    assert cmd in ctx.confirms[0][1] and ctx.confirms[0][2] == "shell"
    ctx.approve = True
    res = run(registry.tools["run_powershell"].handler(ctx, command=cmd, reason="list temp"))
    assert called == [cmd] and "Exit code 0" in text(res)


@pytest.mark.parametrize("code,timed_out,error,failed", [
    (0, False, False, False), (3, False, False, True), (1, True, True, True)],
    ids=["exit 0", "non-zero exit", "timed out"])
def test_shell_marks_a_failed_command_without_making_it_an_error(monkeypatch, ctx, code, timed_out, error, failed):
    monkeypatch.setattr(shell, "run", lambda c, *a: {"code": code, "timed_out": timed_out, "stdout": "", "stderr": ""})
    res = run(registry.tools["run_powershell"].handler(ctx, command="Get-Date", reason="time"))
    assert (res.is_error, res.failed) == (error, failed)


def test_shell_refuses_steamvr(ctx):
    res = run(registry.tools["run_powershell"].handler(ctx, command="Start-Process steam://run/250820", reason="x"))
    assert res.is_error and not ctx.confirms


def test_shell_real_readonly_unicode():
    r = shell.run("Write-Output 'héllo ✓'; Write-Error 'oops' 2>$null; exit 3", timeout=30)
    assert r["code"] == 3 and "héllo ✓" in r["stdout"]


# --------------------------------------------------------------------------- web
@pytest.mark.parametrize("ext", [".exe", ".bat", ".ps1", ".cmd", ".vbs", ".msi", ".lnk"])
def test_open_path_refuses_executables(monkeypatch, tmp_path, ctx, ext):
    opened = []
    monkeypatch.setattr(web.os, "startfile", lambda p, *a: opened.append(p))
    f = tmp_path / f"thing{ext}"
    f.write_bytes(b"")
    res = run(registry.tools["open_path"].handler(ctx, path=str(f)))
    assert res.is_error and "Refused" in text(res) and not opened


def test_open_path_opens_document(monkeypatch, tmp_path, ctx):
    opened = []
    monkeypatch.setattr(web.os, "startfile", lambda p, *a: opened.append(p))
    f = tmp_path / "notes.txt"
    f.write_text("x")
    res = run(registry.tools["open_path"].handler(ctx, path=str(f)))
    assert not res.is_error and opened == [str(f.resolve())]


@pytest.mark.parametrize("url,expect", [
    ("youtube.com", "https://youtube.com"), ("https://example.com/a?b=1", "https://example.com/a?b=1"),
    ("mailto:a@b.com", "mailto:a@b.com"), ("javascript:alert(1)", None), ("file:///C:/Windows", None),
    ("steam://run/250820", None), ("ms-settings:sound", None), ("http://", None), ("not a url", None),
])
def test_normalize_url(url, expect):
    if expect is None:
        with pytest.raises(ValueError):
            web.normalize_url(url)
    else:
        assert web.normalize_url(url) == expect


# --------------------------------------------------------------------------- apps / SteamVR
def _fake_steam(tmp_path: Path) -> Path:
    root = tmp_path / "Steam"
    lib2 = tmp_path / "Lib2"
    (root / "steamapps").mkdir(parents=True)
    (lib2 / "steamapps").mkdir(parents=True)
    (root / "steamapps" / "libraryfolders.vdf").write_text(
        '"libraryfolders"\n{\n "0"\n {\n  "path" "%s"\n }\n "1"\n {\n  "path" "%s"\n }\n}\n'
        % (str(root).replace("\\", "\\\\"), str(lib2).replace("\\", "\\\\")))
    for d, appid, name in [(root, "250820", "SteamVR"), (lib2, "438100", "VRChat"), (root, "228980", "Steamworks Common Redistributables")]:
        (d / "steamapps" / f"appmanifest_{appid}.acf").write_text(
            f'"AppState"\n{{\n "appid" "{appid}"\n "name" "{name}"\n}}\n')
    return root


def test_steam_scan_and_steamvr_exclusion(tmp_path, monkeypatch):
    entries = apps.scan_steam(_fake_steam(tmp_path))
    by = {e["appid"]: e for e in entries}
    assert set(by) == {"250820", "438100"}
    assert apps.is_steamvr(by["250820"]) and not apps.is_steamvr(by["438100"])
    started = []
    monkeypatch.setattr(apps.os, "startfile", lambda p, *a: started.append(p))
    with pytest.raises(PermissionError):
        apps.launch({**by["250820"], "launchable": True})
    apps.launch({**by["438100"], "launchable": True})
    assert started == ["steam://rungameid/438100"]


@pytest.mark.parametrize("entry", [
    {"name": "SteamVR", "kind": "shortcut", "target": r"C:\Steam\steamapps\common\SteamVR\bin\win64\vrstartup.exe"},
    {"name": "Steam VR", "kind": "shortcut", "url": "steam://rungameid/250820"},
    {"name": "VR thing", "kind": "shortcut", "target": r"C:\x\vrmonitor.exe"},
])
def test_steamvr_detection(entry):
    assert apps.is_steamvr(entry)


def test_open_app_blocks_steamvr(monkeypatch, ctx):
    fake = [{"name": "SteamVR", "kind": "steam", "appid": "250820", "launchable": False, "blocked": "x"},
            {"name": "VRChat", "kind": "steam", "appid": "438100", "launchable": True}]
    monkeypatch.setattr(apps.index, "apps", lambda: fake)
    monkeypatch.setattr(apps.index, "age", lambda: 0)
    started = []
    monkeypatch.setattr(apps.os, "startfile", lambda p, *a: started.append(p))
    for q in ("steamvr", "steam vr", "SteamVR"):
        res = run(registry.tools["open_app"].handler(ctx, name=q))
        assert res.is_error, q
    assert not started
    res = run(registry.tools["open_app"].handler(ctx, name="vrchat"))
    assert not res.is_error and started == ["steam://rungameid/438100"]


def test_fuzzy_and_aliases():
    fake = [{"name": n, "kind": "shortcut"} for n in
            ("Google Chrome", "Discord", "Spotify", "Notepad", "Notepad++", "Visual Studio Code", "Microsoft Edge")]
    assert apps.match_apps("chrome", fake)[0][1]["name"] == "Google Chrome"
    assert apps.match_apps("vs code", fake)[0][1]["name"] == "Visual Studio Code"
    assert apps.match_apps("notepad", fake)[0][1]["name"] == "Notepad"
    assert apps.match_apps("spotfy", fake)[0][1]["name"] == "Spotify"
    assert apps.match_apps("edge", fake)[0][1]["name"] == "Microsoft Edge"
    assert not apps.match_apps("photoshop", fake)


def test_close_app_declined(monkeypatch, ctx):
    w = _win.Win(5, "Untitled - Notepad", 42, "Notepad.exe", "Notepad", False, False)
    monkeypatch.setattr(apps, "running_groups", lambda: [{"pid": 42, "exe": "Notepad.exe", "name": "Notepad",
                                                          "path": "", "windows": [w]}])
    monkeypatch.setattr(apps.index, "apps", lambda: [])
    posted = []
    monkeypatch.setattr(apps, "_post_close", lambda h: posted.append(h))
    ctx.approve = False
    res = run(registry.tools["close_app"].handler(ctx, name="notepad"))
    assert "Cancelled" in text(res) and not posted
    assert ctx.confirms and "Untitled - Notepad" in ctx.confirms[0][1] and "42" in ctx.confirms[0][1]


# --------------------------------------------------------------------------- system
def test_power_declined_and_approved(monkeypatch, ctx):
    execd, susp = [], []
    monkeypatch.setattr(system, "_exec", lambda argv: execd.append(argv))
    monkeypatch.setattr(system, "_suspend", lambda: susp.append(1))
    ctx.approve = False
    for a in ("shutdown", "restart", "sleep", "sign_out"):
        res = run(registry.tools["power_action"].handler(ctx, action=a))
        assert "Cancelled" in text(res)
    assert not execd and not susp and len(ctx.confirms) == 4
    ctx.approve = True
    run(registry.tools["power_action"].handler(ctx, action="shutdown", delay_s=60))
    assert execd == [["shutdown.exe", "/s", "/t", "60"]]
    assert "shutdown.exe /s /t 60" in ctx.confirms[-1][1]


def test_lock_no_confirm(monkeypatch, ctx):
    monkeypatch.setattr(system, "_lock", lambda: True)
    res = run(registry.tools["lock_pc"].handler(ctx))
    assert "locked" in text(res) and not ctx.confirms


def test_kill_declined_and_protected(monkeypatch, ctx):
    class P:
        def __init__(self, pid, name):
            self.pid, self._n = pid, name
            self.info = {"name": name, "pid": pid}

        def name(self):
            return self._n
    killed = []
    monkeypatch.setattr(system, "kill", lambda pids: killed.append(pids) or (pids, []))
    monkeypatch.setattr(system, "find_processes", lambda q: [P(999991, "game.exe")])
    ctx.approve = False
    res = run(registry.tools["kill_process"].handler(ctx, name_or_pid="game"))
    assert "Cancelled" in text(res) and not killed and "999991" in ctx.confirms[0][1]
    monkeypatch.setattr(system, "find_processes", lambda q: [P(700, "csrss.exe")])
    ctx.approve = True
    res = run(registry.tools["kill_process"].handler(ctx, name_or_pid="csrss"))
    assert res.is_error and not killed


def test_settings_pages(monkeypatch, ctx):
    opened = []
    monkeypatch.setattr(system.os, "startfile", lambda p, *a: opened.append(p))
    run(registry.tools["open_settings_page"].handler(ctx, page="bluetooth"))
    res = run(registry.tools["open_settings_page"].handler(ctx, page="rm -rf"))
    assert opened == ["ms-settings:bluetooth"] and res.is_error


# --------------------------------------------------------------------------- input
def test_press_closing_combo_needs_confirm(monkeypatch, ctx):
    import keyboard
    sent = []
    monkeypatch.setattr(keyboard, "send", lambda c, *a, **k: sent.append(c))
    ctx.approve = False
    res = run(registry.tools["press_keys"].handler(ctx, combo="Alt + F4"))
    assert "Cancelled" in text(res) and not sent and ctx.confirms[0][2] == "close_app"
    res = run(registry.tools["press_keys"].handler(ctx, combo="ctrl+s"))
    assert sent == ["ctrl+s"]


def test_type_text_paths(monkeypatch):
    import keyboard
    wrote, pasted = [], []
    monkeypatch.setattr(keyboard, "write", lambda t, *a, **k: wrote.append(t))
    monkeypatch.setattr(keyboard, "send", lambda *a, **k: None)
    monkeypatch.setattr(_win, "paste_text", lambda t, *a, **k: pasted.append(t))
    monkeypatch.setattr(_win, "wait_modifiers_released", lambda *a: None)
    pcinput.type_into_focused("hello")
    pcinput.type_into_focused("héllo wörld")
    pcinput.type_into_focused("line1\nline2")
    assert wrote == ["hello"] and pasted == ["héllo wörld", "line1\nline2"]
    assert pcinput.dictate("x" * 100).startswith("typed 100")
