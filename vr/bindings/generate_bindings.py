"""Regenerates vr/actions.json and the default binding files in vr/bindings/.

    core\\.venv\\Scripts\\python.exe vr\\bindings\\generate_bindings.py

Edit the tables below rather than the JSON by hand. Component names come from
each controller's SteamVR input profile (e.g. the Steam Frame's
drivers/frame_controller/resources/input/frame_controller_profile.json).
"""
from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
VR = HERE.parent
APP_KEY = "connor.assistant"
SET = "/actions/connor"
FRAME = "/actions/connor_frame"

ACTIONS = [
    {"name": f"{SET}/in/talk", "type": "boolean", "requirement": "suggested"},
    {"name": f"{SET}/in/stop_speaking", "type": "boolean", "requirement": "optional"},
    {"name": f"{SET}/in/toggle_panel", "type": "boolean", "requirement": "optional"},
    {"name": f"{SET}/in/frame_mode", "type": "boolean", "requirement": "optional"},
    {"name": f"{SET}/in/grab_panel", "type": "boolean", "requirement": "optional"},
    # A module's button (core/connor/vr/runtime.py MODULE_ACTIONS). No profile binds it: the user
    # picks a control. Only ever add optional actions, and never rename one: a saved personal binding
    # stays valid only while the actions it names are still here.
    {"name": f"{SET}/in/chatbox_talk", "type": "boolean", "requirement": "optional"},
    {"name": f"{SET}/in/pose_left", "type": "pose", "requirement": "optional"},
    {"name": f"{SET}/in/pose_right", "type": "pose", "requirement": "optional"},
    {"name": f"{SET}/in/skeleton_left", "type": "skeleton", "skeleton": "/skeleton/hand/left",
     "requirement": "optional"},
    {"name": f"{SET}/in/skeleton_right", "type": "skeleton", "skeleton": "/skeleton/hand/right",
     "requirement": "optional"},
    {"name": f"{SET}/out/haptic_left", "type": "vibration", "requirement": "optional"},
    {"name": f"{SET}/out/haptic_right", "type": "vibration", "requirement": "optional"},
    # Layer that is only activated while the hand frame is up (high priority, so the
    # trigger goes to Connor instead of the game for those moments only).
    {"name": f"{FRAME}/in/capture", "type": "boolean", "requirement": "optional"},
]

LOCALIZATION = [{
    "language_tag": "en_US",
    SET: "Connor assistant",
    FRAME: "Connor hand-frame camera (active only while framing)",
    f"{SET}/in/talk": "Talk to Connor (hold)",
    f"{SET}/in/stop_speaking": "Stop Connor speaking",
    f"{SET}/in/toggle_panel": "Show / hide Connor panel",
    f"{SET}/in/frame_mode": "Show camera viewfinder (hold)",
    f"{SET}/in/grab_panel": "Grab / move panel (world mode)",
    f"{SET}/in/chatbox_talk": "Speak to VRChat chatbox (not Connor)",
    f"{SET}/in/pose_left": "Left hand pose",
    f"{SET}/in/pose_right": "Right hand pose",
    f"{SET}/in/skeleton_left": "Left hand skeleton (finger tracking)",
    f"{SET}/in/skeleton_right": "Right hand skeleton (finger tracking)",
    f"{SET}/out/haptic_left": "Left hand haptics",
    f"{SET}/out/haptic_right": "Right hand haptics",
    f"{FRAME}/in/capture": "Take photo (shutter)",
}]

# (hand, component, mode, input) -> action ; None entries are skipped.
# Defaults favour inputs games rarely use, and *held*/*long* variants of them.
PROFILES: dict[str, dict] = {
    "frame_controller": {
        "name": "Connor default (Steam Frame controllers)",
        "description": "Connor defaults: hold left stick or right bumper = talk, long-press left d-pad down = "
                       "toggle panel, left bumper = frame mode, grips = grab panel, trigger = shutter only while "
                       "framing.",
        "talk": ("left", "thumbstick", "button", "held"),
        "talk_also": ("right", "bumper", "button", "click"),
        "stop_speaking": None,
        "toggle_panel": ("left", "dpad_down", "button", "long"),
        "frame_mode": ("left", "bumper", "button", "held"),
        "grab": ("grip", "trigger", "click"),
        "capture": ("trigger", "trigger", "click"),
    },
    "knuckles": {
        "name": "Connor default (Valve Index controllers)",
        "talk": ("left", "thumbstick", "button", "held"),
        "stop_speaking": ("right", "thumbstick", "button", "held"),
        "toggle_panel": ("left", "b", "button", "long"),
        "frame_mode": ("left", "trackpad", "button", "held"),
        "grab": ("grip", "grab", "grab"),
        "capture": ("trigger", "trigger", "click"),
    },
    "oculus_touch": {
        "name": "Connor default (Oculus Touch)",
        "talk": ("left", "joystick", "button", "held"),
        "stop_speaking": ("right", "joystick", "button", "held"),
        "toggle_panel": ("left", "y", "button", "long"),
        "frame_mode": ("left", "x", "button", "held"),
        "grab": ("grip", "trigger", "click"),
        "capture": ("trigger", "trigger", "click"),
    },
    "vive_controller": {
        "name": "Connor default (Vive wands)",
        "talk": ("left", "application_menu", "button", "held"),
        "stop_speaking": ("right", "application_menu", "button", "held"),
        "toggle_panel": ("left", "trackpad", "button", "long"),
        "frame_mode": None,
        "grab": ("grip", "button", "click"),
        "capture": ("trigger", "trigger", "click"),
    },
    "generic": {
        "name": "Connor default (generic controller)",
        "talk": ("left", "joystick", "button", "held"),
        "stop_speaking": ("right", "joystick", "button", "held"),
        "toggle_panel": ("left", "application_menu", "button", "long"),
        "frame_mode": None,
        "grab": ("grip", "trigger", "click"),
        "capture": ("trigger", "trigger", "click"),
    },
}


def _src(hand: str, comp: str, mode: str, inp: str, action: str) -> dict:
    return {"path": f"/user/hand/{hand}/input/{comp}", "mode": mode, "parameters": {},
            "inputs": {inp: {"output": action}}}


def binding(ctype: str, p: dict) -> dict:
    sources = []
    merged: dict[tuple, dict] = {}

    def add(hand, comp, mode, inp, action):
        key = (hand, comp, mode)
        if key in merged:
            merged[key]["inputs"][inp] = {"output": action}
        else:
            merged[key] = _src(hand, comp, mode, inp, action)
            sources.append(merged[key])

    for act in ("talk", "stop_speaking", "toggle_panel", "frame_mode"):
        spec = p.get(act)
        if spec:
            add(*spec, f"{SET}/in/{act}")
    also = p.get("talk_also")
    g = p.get("grab")
    if g:
        for hand in ("left", "right"):
            add(hand, g[0], g[1], g[2], f"{SET}/in/grab_panel")
    if also:
        add(*also, f"{SET}/in/talk")
    frame_sources = []
    c = p.get("capture")
    if c:
        for hand in ("left", "right"):
            frame_sources.append(_src(hand, c[0], c[1], c[2], f"{FRAME}/in/capture"))
    return {
        "action_manifest_version": 0,
        "alias_info": {},
        "app_key": APP_KEY,
        "bindings": {
            SET: {
                "chords": [],
                "haptics": [{"output": f"{SET}/out/haptic_{h}", "path": f"/user/hand/{h}/output/haptic"}
                            for h in ("left", "right")],
                "poses": [{"output": f"{SET}/in/pose_{h}", "path": f"/user/hand/{h}/pose/tip"}
                          for h in ("left", "right")],
                "skeleton": [{"output": f"{SET}/in/skeleton_{h}", "path": f"/user/hand/{h}/input/skeleton/{h}"}
                             for h in ("left", "right")],
                "sources": sources,
            },
            FRAME: {"chords": [], "haptics": [], "poses": [], "skeleton": [], "sources": frame_sources},
        },
        "category": "steamvr_input",
        "controller_type": ctype,
        "description": p.get("description") or ("Connor defaults: hold left stick = talk, hold right stick = stop "
                                                "speaking, long-press = toggle panel, trigger = shutter only while "
                                                "framing."),
        "name": p["name"],
        "options": {},
        "simulated_actions": [],
    }


def main() -> None:
    manifest = {
        "default_bindings": [{"controller_type": c, "binding_url": f"bindings/{c}.json"} for c in PROFILES],
        "actions": ACTIONS,
        "action_sets": [
            {"name": SET, "usage": "leftright"},
            {"name": FRAME, "usage": "single"},
        ],
        "localization": LOCALIZATION,
    }
    (VR / "actions.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    for ctype, p in PROFILES.items():
        (HERE / f"{ctype}.json").write_text(json.dumps(binding(ctype, p), indent=2) + "\n", encoding="utf-8")
    print("wrote", VR / "actions.json", "and", len(PROFILES), "binding files")


if __name__ == "__main__":
    main()
