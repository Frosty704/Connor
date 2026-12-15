"""Global hotkeys via the `keyboard` low-level hook (no admin needed for normal apps).

We track pressed scan codes ourselves so "hold" mode can see the key-up of *any*
key in the combo. Callbacks run on keyboard's hook thread — keep them short and
hop to the asyncio loop.
"""
from __future__ import annotations

import ctypes
import logging
import sys
import threading
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger(__name__)

MODIFIER_NAMES = {"ctrl", "shift", "alt", "windows", "alt gr"}
_CANON_MOD = {
    "left ctrl": "ctrl", "right ctrl": "ctrl", "control": "ctrl", "ctl": "ctrl",
    "left shift": "shift", "right shift": "shift",
    "left alt": "alt", "right alt": "alt", "alt gr": "alt", "option": "alt",
    "left windows": "windows", "right windows": "windows", "win": "windows",
    "super": "windows", "cmd": "windows", "command": "windows", "meta": "windows",
}
MOD_ORDER = ["ctrl", "shift", "alt", "windows"]
_SHIFTED = dict(zip('!@#$%^&*()_+{}|:"<>?~', "1234567890-=[]\\;',./`"))
_VK = {"ctrl": 0x11, "shift": 0x10, "alt": 0x12}


def canon_key(name: str) -> str:
    n = (name or "").strip().lower()
    n = _CANON_MOD.get(n, n)
    if len(n) == 1 and n in _SHIFTED:
        n = _SHIFTED[n]
    return {"spacebar": "space", "return": "enter", "escape": "esc", "del": "delete",
            "+": "plus", "pgup": "page up", "pgdn": "page down"}.get(n, n)


def normalize_combo(text: str) -> str:
    """'Shift + CTRL+Space' -> 'ctrl+shift+space' (modifiers first, canonical order)."""
    if not text:
        return ""
    parts = [canon_key(p) for p in text.replace(" + ", "+").split("+") if p.strip()]
    mods = [m for m in MOD_ORDER if m in parts]
    keys = [p for p in parts if p not in MODIFIER_NAMES]
    return "+".join(mods + keys)


def default_scan_codes(name: str) -> tuple[int, ...]:
    import keyboard
    return tuple(keyboard.key_to_scan_codes(name))


@dataclass(frozen=True)
class Combo:
    text: str
    keys: tuple[frozenset[int], ...]       # each key: alternative scan codes
    names: tuple[str, ...]

    @classmethod
    def parse(cls, text: str, resolver: Callable[[str], tuple[int, ...]] = default_scan_codes) -> "Combo | None":
        norm = normalize_combo(text.split(",")[0] if text else "")
        if not norm:
            return None
        names = tuple(norm.split("+"))
        keys = []
        for n in names:
            codes = resolver(n)
            if not codes:
                raise ValueError(f"unknown key {n!r} in hotkey {text!r}")
            keys.append(frozenset(codes))
        return cls(norm, tuple(keys), names)

    def active(self, pressed: set[int]) -> bool:
        return all(k & pressed for k in self.keys)

    def contains(self, scan: int) -> bool:
        return any(scan in k for k in self.keys)


class HotkeyMatcher:
    """Pure state machine: feed (event_type, scan_code); get [(binding, 'press'|'release')]."""

    def __init__(self) -> None:
        self.bindings: dict[str, Combo] = {}
        self.pressed: set[int] = set()
        self._active: set[str] = set()     # combos currently satisfied
        self._fired: set[str] = set()      # subset that actually fired a press

    def set_bindings(self, bindings: dict[str, Combo]) -> None:
        self.bindings = dict(bindings)
        self._active.clear()
        self._fired.clear()

    def handle(self, event_type: str, scan: int) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if event_type == "down":
            if scan in self.pressed:
                return out                 # auto-repeat
            self.pressed.add(scan)
            newly = [n for n, c in self.bindings.items()
                     if n not in self._active and c.contains(scan) and c.active(self.pressed)]
            if newly:
                best = max(newly, key=lambda n: len(self.bindings[n].keys))
                self._active.update(newly)
                self._fired.add(best)
                out.append((best, "press"))
        elif event_type == "up":
            self.pressed.discard(scan)
            for n in list(self._active):
                c = self.bindings.get(n)
                if c is None or (c.contains(scan) and not c.active(self.pressed)):
                    self._active.discard(n)
                    if n in self._fired:
                        self._fired.discard(n)
                        out.append((n, "release"))
        return out


def _async_key_down(vk: int) -> bool:
    if sys.platform != "win32":
        return True
    return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)


class HotkeyManager:
    """Owns the keyboard hook. on_action(name, phase) for bindings; on_recorded(combo)."""

    def __init__(self, on_action: Callable[[str, str], None], on_recorded: Callable[[str], None]):
        self.on_action = on_action
        self.on_recorded = on_recorded
        self.matcher = HotkeyMatcher()
        self._hooked = None
        self._lock = threading.Lock()
        self._recording = False
        self._mod_codes: dict[str, set[int]] = {}
        self.errors: dict[str, str] = {}

    def start(self, bindings: dict[str, str]) -> None:
        self.set_bindings(bindings)
        if self._hooked is None:
            import keyboard
            self._mod_codes = {m: set(default_scan_codes(m)) for m in ("ctrl", "shift", "alt", "windows")}
            self._hooked = keyboard.hook(self._on_event)
            log.info("global hotkeys active: %s",
                     ", ".join(f"{k}={c.text}" for k, c in self.matcher.bindings.items()))

    def set_bindings(self, bindings: dict[str, str]) -> None:
        combos: dict[str, Combo] = {}
        self.errors = {}
        for name, text in bindings.items():
            if not text:
                continue
            try:
                c = Combo.parse(text)
                if c:
                    combos[name] = c
            except Exception as e:
                self.errors[name] = str(e)
                log.warning("hotkey %s=%r invalid: %s", name, text, e)
        with self._lock:
            self.matcher.set_bindings(combos)

    def stop(self) -> None:
        if self._hooked is not None:
            import keyboard
            try:
                keyboard.unhook(self._hooked)
            except Exception:
                log.exception("keyboard.unhook failed")
            self._hooked = None
        self._recording = False

    def record(self, on: bool) -> None:
        self._recording = on

    @property
    def recording(self) -> bool:
        return self._recording

    def _validate_modifiers(self) -> None:
        """Drop modifiers we think are held but Windows says are not (missed key-ups)."""
        for m, vk in _VK.items():
            codes = self._mod_codes.get(m, set())
            if codes & self.matcher.pressed and not _async_key_down(vk):
                self.matcher.pressed -= codes
        wcodes = self._mod_codes.get("windows", set())
        if wcodes & self.matcher.pressed and not (_async_key_down(0x5B) or _async_key_down(0x5C)):
            self.matcher.pressed -= wcodes

    def _held_mods(self) -> list[str]:
        return [m for m in MOD_ORDER if self._mod_codes.get(m, set()) & self.matcher.pressed]

    def _on_event(self, e) -> None:  # keyboard hook thread
        try:
            scan = e.scan_code
            is_mod = any(scan in s for s in self._mod_codes.values())
            with self._lock:
                if e.event_type == "down" and not is_mod and scan not in self.matcher.pressed:
                    self._validate_modifiers()
                if self._recording:
                    if e.event_type == "down":
                        self.matcher.pressed.add(scan)
                        if not is_mod:
                            self._recording = False
                            key = canon_key(e.name or "")
                            combo = "+".join(self._held_mods() + [key])
                            rec = normalize_combo(combo)
                        else:
                            rec = None
                    else:
                        self.matcher.pressed.discard(scan)
                        rec = None
                    actions = []
                else:
                    rec = None
                    actions = self.matcher.handle(e.event_type, scan)
            if rec:
                self.on_recorded(rec)
            for name, phase in actions:
                self.on_action(name, phase)
        except Exception:
            log.exception("hotkey handler failed")
