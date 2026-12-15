"""The module input hooks: a hotkey and a VR action that exist only while the module runs, and the
manifest change that must leave saved SteamVR bindings alone."""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import numpy as np
import pytest

from connor import paths
from connor.modules import discover
from connor.vr.mock import FakeMirror, FakeOpenVR
from connor.vr.service import VRService


class KeyVoice:
    """The voice service's hotkey surface."""

    def __init__(self) -> None:
        self.keys: dict = {}
        self.removed: list = []

    def set_hotkey(self, name, combo, fn):
        self.keys[name] = (combo, fn)
        return ""

    def remove_hotkey(self, name):
        self.removed.append(name)
        self.keys.pop(name, None)

    def hotkey_problem(self, name):
        return ""


def vr_service(core, tmp_path):
    return VRService(core, ovr=FakeOpenVR(), process_probe=lambda: False,
                     mirror_factory=lambda rt: FakeMirror(np.full((10, 10, 4), 0, np.uint8)), fallback_grab=None,
                     d3d_factory=None, generated_dir=tmp_path)


@pytest.fixture
async def running(mini_core, manager_factory, tmp_path):
    core = mini_core
    voice = KeyVoice()
    core.services.update(voice=voice, vr=vr_service(core, tmp_path))
    mgr = manager_factory(core, discover()["vrchat"])
    await mgr.start()
    core.settings.update({"modules": {"enabled": {"vrchat": True}, "vrchat": {"speech_enabled": True}}})
    await mgr._reconcile() if not mgr.entries["vrchat"].running else None
    return core, mgr, voice


async def test_a_module_gets_a_vr_press_and_loses_it_when_off(running, monkeypatch):
    core, mgr, voice = running
    assert mgr.entries["vrchat"].running
    presses = []
    vr = core.services["vr"]
    assert len(vr._action_fns["chatbox_talk"]) == 1
    monkeypatch.setattr(core.services["vrchat"].speech, "_want", False)
    real = vr._action_fns["chatbox_talk"][0]
    assert real.__self__ is core.services["vrchat"].speech
    monkeypatch.setattr(vr, "_action_fns", {"chatbox_talk": []})
    undo = vr.on_action("chatbox_talk", presses.append)
    vr.action_edge("chatbox_talk", True)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert presses == [True]
    undo()
    vr.action_edge("chatbox_talk", False)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert presses == [True]


async def test_turning_the_module_off_takes_the_vr_action_away(running):
    core, mgr, voice = running
    vr = core.services["vr"]
    assert len(vr._action_fns["chatbox_talk"]) == 1
    await mgr.disable("vrchat")
    assert vr._action_fns["chatbox_talk"] == []
    vr.action_edge("chatbox_talk", True)                # nobody is listening: nothing happens
    await asyncio.sleep(0)
    assert "vrchat" not in core.services


async def test_the_hotkey_exists_only_while_the_module_runs(running):
    core, mgr, voice = running
    assert voice.keys["vrchat.speech"][0] == ""         # unset by default
    core.settings.update({"modules": {"vrchat": {"speech_hotkey": "f9"}}})
    await asyncio.sleep(0)
    assert voice.keys["vrchat.speech"][0] == "f9"
    core.settings.update({"modules": {"vrchat": {"speech_enabled": False}}})
    await asyncio.sleep(0)
    assert voice.keys["vrchat.speech"][0] == ""         # switched off: the keys are free again
    await mgr.disable("vrchat")
    assert voice.keys == {} and voice.removed == ["vrchat.speech"]


async def test_default_settings_leave_it_off(mini_core, manager_factory):
    manager_factory(mini_core, discover()["vrchat"])
    s = mini_core.settings.s.modules.section("vrchat")
    assert (s.speech_enabled, s.speech_hotkey, s.translate_enabled) == (False, "", False)
    assert discover()["vrchat"].default_enabled is False


async def test_a_held_action_is_released_when_steamvr_goes_away(mini_core, tmp_path):
    core = mini_core
    vr = vr_service(core, tmp_path)
    seen = []
    off = vr.on_action("chatbox_talk", seen.append)
    vr.action_edge("chatbox_talk", True)
    rt = type("Rt", (), {"init_error": None, "quit_by_runtime": False})()
    vr._runtime_finished(rt)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert seen == [True, False]
    off()
    assert vr._action_fns["chatbox_talk"] == []


async def test_a_failing_listener_does_not_stop_the_others(mini_core, tmp_path):
    vr = vr_service(mini_core, tmp_path)
    seen = []

    def boom(pressed):
        raise RuntimeError("no")
    vr.on_action("chatbox_talk", boom)
    vr.on_action("chatbox_talk", seen.append)
    vr._dispatch_action("chatbox_talk", True)
    assert seen == [True]


# ------------------------------------------------------------------ the manifest
def generator():
    spec = importlib.util.spec_from_file_location("generate_bindings", paths.VR_DIR / "bindings" / "generate_bindings.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def manifest() -> dict:
    return json.loads((paths.VR_DIR / "actions.json").read_text(encoding="utf-8"))


def test_the_action_is_optional_and_named():
    actions = {a["name"]: a for a in manifest()["actions"]}
    a = actions["/actions/connor/in/chatbox_talk"]
    assert (a["type"], a["requirement"]) == ("boolean", "optional")
    assert "not Connor" in manifest()["localization"][0]["/actions/connor/in/chatbox_talk"]


def test_every_action_a_saved_binding_can_name_is_still_there():
    """A personal binding stays valid while the actions it names exist: nothing renamed or removed,
    and the only addition is optional, so SteamVR has no reason to flag or reset one."""
    names = {a["name"] for a in manifest()["actions"]}
    for n in ("talk", "stop_speaking", "toggle_panel", "frame_mode", "grab_panel", "pose_left", "pose_right",
              "skeleton_left", "skeleton_right"):
        assert f"/actions/connor/in/{n}" in names
    assert {"/actions/connor/out/haptic_left", "/actions/connor/out/haptic_right",
            "/actions/connor_frame/in/capture"} <= names
    required = [a["name"] for a in manifest()["actions"] if a["requirement"] != "optional"]
    assert required == ["/actions/connor/in/talk"]
    assert {s["name"] for s in manifest()["action_sets"]} == {"/actions/connor", "/actions/connor_frame"}


def test_no_default_profile_binds_it():
    for f in (paths.VR_DIR / "bindings").glob("*.json"):
        assert "chatbox_talk" not in f.read_text(encoding="utf-8"), f.name


def test_default_bindings_match_the_generator():
    gen = generator()

    def norm(binding: dict) -> list:
        return sorted(json.dumps(s, sort_keys=True) for s in binding["bindings"]["/actions/connor"]["sources"])
    for ctype, profile in gen.PROFILES.items():
        shipped = json.loads((paths.VR_DIR / "bindings" / f"{ctype}.json").read_text(encoding="utf-8"))
        assert norm(shipped) == norm(gen.binding(ctype, profile)), ctype
    assert gen.ACTIONS == manifest()["actions"] and gen.LOCALIZATION == manifest()["localization"]
    assert all(b["binding_url"].startswith("bindings/") for b in manifest()["default_bindings"])
    assert Path(paths.VR_DIR / "actions.json").is_file()
