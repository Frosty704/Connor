"""Self-heal for SteamVR resetting Connor's controller bindings on every launch.

SteamVR autosaves a user's edited binding into a personal workshop item and remembers it
in steamvr.vrsettings ("<controller>_250820_AutosaveURL_steamvrinput"). If that item was
created while the app looked like a *legacy* input app, SteamVR keeps tagging it
"legacy" and, on every launch, rejects it for our SteamVR Input app:

    User had an invalid config selected for connor.assistant(frame_controller) ...
    category legacy != steamvr_input. Setting back to default URL ...

Every later save goes back into the same legacy item, so the reset repeats forever. When
we see that rejection for our own process in vrserver.txt we drop the stale autosave
pointer (through IVRSettings, so the running vrserver persists it); the next save then
creates a fresh, correctly tagged item.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)

STEAMVR_APPID = "250820"
_TAIL_BYTES = 1_500_000


def steam_log_path() -> Path | None:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            steam = winreg.QueryValueEx(k, "SteamPath")[0]
    except Exception:
        return None
    p = Path(steam) / "logs" / "vrserver.txt"
    return p if p.is_file() else None


def read_tail(path: Path, n: int = _TAIL_BYTES) -> str:
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - n))
        return f.read().decode("utf-8", "replace")


def legacy_rejections(log_text: str, app_key: str, pid: int) -> list[str]:
    """Controller types whose saved config SteamVR rejected as legacy since `pid` was
    attached as `app_key` (only lines after the last SetApplicationPid for our pid)."""
    anchor = f"SetApplicationPid appkey={app_key} pid={pid}"
    i = log_text.rfind(anchor)
    if i < 0:
        return []
    pat = re.compile(r"User had an invalid config selected for " + re.escape(app_key)
                     + r"\(([\w.-]+)\)[^\n]*category legacy != steamvr_input")
    out: list[str] = []
    for m in pat.finditer(log_text, i):
        if m.group(1) not in out:
            out.append(m.group(1))
    return out


def autosave_keys(controller_type: str) -> list[str]:
    base = f"{controller_type}_{STEAMVR_APPID}_"
    return [base + "AutosaveURL_steamvrinput", base + "PreviousURL_steamvrinput",
            base + "NeedToUpdateAutosave_steamvrinput"]


def heal(settings, app_key: str, controller_types: list[str]) -> list[str]:
    """Remove the stale autosave pointers. Returns the keys removed."""
    removed = []
    for ct in controller_types:
        for key in autosave_keys(ct):
            try:
                settings.removeKeyInSection(app_key, key)
                removed.append(key)
            except Exception as e:  # missing key etc. - harmless
                log.debug("removeKeyInSection(%s, %s): %s", app_key, key, e)
    return removed


def check_and_heal(settings, app_key: str, pid: int, log_path: Path | None = None) -> list[str]:
    path = log_path or steam_log_path()
    if path is None:
        return []
    try:
        types = legacy_rejections(read_tail(path), app_key, pid)
    except OSError:
        return []
    if not types:
        return []
    removed = heal(settings, app_key, types)
    log.warning("SteamVR rejected the saved %s binding(s) for %s as 'legacy' and reset them to "
                "default; cleared the stale autosave pointer so the next save sticks (%s)",
                ", ".join(types), app_key, ", ".join(removed))
    return types
