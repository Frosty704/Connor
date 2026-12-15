"""Misheard names in the PC tools: open_app picks the clear match or asks (launching nothing),
windows and Discord friends resolve sound-alikes, launches are counted for vocab biasing.
Nothing is launched for real: os.startfile / subprocess / focus are mocked."""
import asyncio
import json
import os
import time

import pytest

from connor import app_usage
from connor.config import Settings
from connor.tools import load_all, registry
from connor.modules.discord.tools import send as discord
from connor.tools.pc import _win, apps, windows

load_all()


def run(c):
    return asyncio.run(c)


def text(res):
    return " ".join(b.get("text", "") for b in res.blocks)


INDEX = [
    {"name": "Doodlepad2000", "kind": "exe", "target": r"C:\Program Files (x86)\Doodlepad2000\Doodlepad2000.exe", "args": ""},
    {"name": "Google Chrome", "kind": "shortcut", "target": r"C:\x\chrome.exe", "args": ""},
    {"name": "Notepad", "kind": "startapp", "aumid": "notepad"},
    {"name": "Notion", "kind": "shortcut", "target": r"C:\x\Notion.exe", "args": ""},
    {"name": "Minecraft Launcher", "kind": "shortcut", "target": r"C:\x\mc.exe", "args": ""},
    {"name": "Minecraft Education", "kind": "shortcut", "target": r"C:\x\mce.exe", "args": ""},
    {"name": "Discord", "kind": "shortcut", "target": r"C:\x\Update.exe", "args": "--processStart Discord.exe"},
    {"name": "Discord Canary", "kind": "shortcut", "target": r"C:\x\Update.exe", "args": "--processStart DiscordCanary.exe"},
    {"name": "SteamVR", "kind": "steam", "appid": "250820", "launchable": False, "blocked": "user starts it"},
    {"name": "VRChat", "kind": "steam", "appid": "438100"},
]


@pytest.fixture
def fake_index(monkeypatch):
    monkeypatch.setattr(apps.index, "apps", lambda: INDEX)
    monkeypatch.setattr(apps.index, "age", lambda: 0)
    monkeypatch.setattr(apps, "running_groups", lambda: [])
    launched = []
    monkeypatch.setattr(apps, "launch", lambda e: launched.append(e["name"]) or "test")
    return launched


@pytest.mark.parametrize("heard, want", [
    ("dudel pad", "Doodlepad2000"), ("doodle pad", "Doodlepad2000"), ("doodle pad 2000", "Doodlepad2000"),
    ("doodlepad two thousand", "Doodlepad2000"), ("notepad", "Notepad"), ("notion", "Notion"),
    ("v r chat", "VRChat"), ("this cord", "Discord"),
])
def test_open_app_resolves_mishearings(fake_index, ctx, heard, want):
    res = run(registry.tools["open_app"].handler(ctx, name=heard))
    assert not res.is_error and fake_index == [want], (heard, text(res))
    assert want in text(res)


def test_open_app_ambiguous_asks_and_launches_nothing(fake_index, ctx):
    res = run(registry.tools["open_app"].handler(ctx, name="minecraft"))
    t = text(res)
    assert fake_index == [] and not res.is_error
    assert "Did you mean" in t and "Minecraft Launcher" in t and "Minecraft Education" in t and "ask the user" in t


def test_open_app_no_match(fake_index, ctx):
    res = run(registry.tools["open_app"].handler(ctx, name="photoshop"))
    assert res.is_error and fake_index == []


def test_open_app_steamvr_still_blocked(fake_index, ctx):
    res = run(registry.tools["open_app"].handler(ctx, name="steam v r"))
    assert res.is_error and fake_index == []


def test_open_app_records_usage(fake_index, ctx, _app_usage_tmp):
    run(registry.tools["open_app"].handler(ctx, name="dudel pad"))
    run(registry.tools["open_app"].handler(ctx, name="Doodlepad2000"))
    run(registry.tools["open_app"].handler(ctx, name="chrome"))
    data = json.loads(_app_usage_tmp.read_text(encoding="utf-8"))
    assert data["Doodlepad2000"]["n"] == 2 and data["Google Chrome"]["n"] == 1
    assert app_usage.frequent_names(10)[:2] == ["Doodlepad2000", "Google Chrome"]


def test_frequent_names_decay_cap_and_steam_recent(monkeypatch, tmp_path, _app_usage_tmp):
    now = time.time()
    _app_usage_tmp.write_text(json.dumps({
        "Old Favourite": {"n": 40, "last": now - 400 * 86400},       # decayed away
        "Spotify": {"n": 3, "last": now - 3600},
        "Doodlepad2000": {"n": 9, "last": now - 86400},
        **{f"App {i}": {"n": 1, "last": now - 10 * 86400} for i in range(80)}}), encoding="utf-8")
    from connor import paths
    monkeypatch.setattr(paths, "CACHE", tmp_path)
    (tmp_path / "apps.json").write_text(json.dumps({"apps": [
        {"name": "Beat Saber", "kind": "steam", "last_played": now - 2 * 86400},
        {"name": "Ancient Game", "kind": "steam", "last_played": now - 500 * 86400},
        {"name": "Never Played", "kind": "steam", "last_played": 0}]}), encoding="utf-8")
    names = app_usage.frequent_names(5, now=now)
    assert names[:2] == ["Doodlepad2000", "Spotify"] and len(names) == 5 and "Old Favourite" not in names
    full = app_usage.frequent_names(200, now=now)
    assert "Beat Saber" in full and "Ancient Game" not in full and "Never Played" not in full


def test_scan_program_dirs_finds_shortcutless_apps(tmp_path):
    root = tmp_path / "Program Files"
    for folder, exes in {"Doodlepad2000": ["Doodlepad2000.exe", "Doodlepad2000 Shell Associations Updater.exe",
                                        "uninstall.exe"],
                         "PowerToys": ["PowerToys.exe", "PowerToys.Awake.exe", "PowerToys.ZoomIt.exe"],
                         "Some Vendor": ["helper.exe", "tool.exe"],
                         "Windows Defender": ["MpCmdRun.exe"]}.items():
        (root / folder).mkdir(parents=True)
        for e in exes:
            (root / folder / e).write_bytes(b"")
    found = {e["name"]: e["target"] for e in apps.scan_program_dirs([root])}
    assert set(found) == {"Doodlepad2000", "PowerToys"}
    assert found["Doodlepad2000"].endswith(os.path.join("Doodlepad2000", "Doodlepad2000.exe"))


# --------------------------------------------------------------------------- windows
WINS = [
    _win.Win(1, "Now playing - Doodlepad2000 v2.1", 10, "Doodlepad2000.exe", "x", False, False),
    _win.Win(2, "Inbox - Google Chrome", 11, "chrome.exe", "x", False, False),
    _win.Win(3, "Docs - Google Chrome", 11, "chrome.exe", "x", False, False),
    _win.Win(4, "Minecraft Launcher", 12, "MinecraftLauncher.exe", "x", False, False),
    _win.Win(5, "Minecraft Education", 13, "MinecraftEducation.exe", "x", False, False),
]


def test_resolve_window_sound_alike_and_same_app(monkeypatch):
    monkeypatch.setattr(_win, "friendly_exe_name", lambda p: os.path.splitext(os.path.basename(p))[0])
    monkeypatch.setattr(_win, "exe_path_of_pid", lambda pid: "")
    w, opts = windows.resolve_window("dudel pad", WINS)
    assert w is not None and w.hwnd == 1 and opts == []
    w, opts = windows.resolve_window("chrome", WINS)          # two Chrome windows: front-most, no question
    assert w is not None and w.hwnd == 2 and opts == []
    w, opts = windows.resolve_window("minecraft", WINS)
    assert w is None and {o.hwnd for o in opts} == {4, 5}


def test_focus_window_asks_when_ambiguous(monkeypatch, ctx):
    monkeypatch.setattr(_win, "enum_windows", lambda include_hidden=False: WINS)
    monkeypatch.setattr(_win, "friendly_exe_name", lambda p: os.path.splitext(os.path.basename(p))[0])
    monkeypatch.setattr(_win, "exe_path_of_pid", lambda pid: "")
    focused = []
    monkeypatch.setattr(_win, "force_foreground", lambda h, *a: focused.append(h) or True)
    res = run(registry.tools["focus_window"].handler(ctx, title_or_app="minecraft"))
    assert "Did you mean" in text(res) and focused == []
    res = run(registry.tools["focus_window"].handler(ctx, title_or_app="doodle pad"))
    assert not res.is_error and focused == [1]


# --------------------------------------------------------------------------- Discord friends
FRIENDS = Settings.model_validate({"modules": {"discord": {"friends": [
    {"name": "tomfox", "aliases": ["Tommy"]}, {"name": "LuLu", "aliases": ["Lu"]},
    {"name": "Renato"}, {"name": "Jonny"}, {"name": "Johnny"}]}}}).modules.section("discord").friends


@pytest.mark.parametrize("heard, want", [
    ("tom fox", "tomfox"), ("@Tomfex", "tomfox"), ("lou lou", "LuLu"), ("Renata", "Renato"),
])
def test_resolve_recipient_sound_alikes(heard, want):
    name, note, opts = discord.resolve_recipient(heard, FRIENDS)
    assert name == want and opts == [] and want in note


@pytest.mark.parametrize("given", ["tomfox", "Tommy", "#general", "Someone Else Entirely"])
def test_resolve_recipient_passthrough(given):
    assert discord.resolve_recipient(given, FRIENDS) == (given, "", [])


def test_resolve_recipient_ambiguous():
    name, note, opts = discord.resolve_recipient("Jonnie", FRIENDS)
    assert set(opts) == {"Jonny", "Johnny"} and note == ""


def test_discord_tool_asks_on_ambiguous_friend(ctx):
    from test_pc_tools import _FakeBridge
    b = _FakeBridge()
    ctx._settings = Settings.model_validate({"modules": {"discord": {"friends": [{"name": "Jonny"}, {"name": "Johnny"}]}}})
    ctx.service = lambda name: b if name == "discord_bridge" else None
    res = run(registry.tools["discord_send_message"].handler(ctx, recipient="Jonnie", message="hi"))
    assert "Did you mean" in text(res) and ctx.confirms == [] and b.sent == []


def test_discord_tool_uses_matched_friend_in_confirm(ctx):
    from test_pc_tools import _FakeBridge
    b = _FakeBridge()
    ctx._settings = Settings.model_validate({"modules": {"discord": {"friends": [{"name": "tomfox"}]}}})
    ctx.service = lambda name: b if name == "discord_bridge" else None
    ctx.approve = False
    run(registry.tools["discord_send_message"].handler(ctx, recipient="tom fox", message="hey"))
    assert ctx.confirms and "To: tomfox" in ctx.confirms[0][1]
    ctx.confirms.clear()
    run(registry.tools["discord_send_message"].handler(ctx, recipient="tom fox", message="hey", exact=True))
    assert "To: tom fox" in ctx.confirms[0][1] and b.sent == []
