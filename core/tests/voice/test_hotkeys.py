import pytest

from connor.voice.hotkeys import Combo, HotkeyMatcher, canon_key, normalize_combo

FAKE = {"ctrl": (29, 157), "shift": (42, 54), "alt": (56,), "windows": (91, 92),
        "space": (57,), "backspace": (14,), "f12": (88,), "a": (30,), "1": (2, 79)}


def res(name):
    return FAKE.get(name, ())


def test_normalize():
    assert normalize_combo("Shift + CTRL+Space") == "ctrl+shift+space"
    assert normalize_combo("left ctrl+right shift+F12") == "ctrl+shift+f12"
    assert normalize_combo("win+a") == "windows+a"
    assert normalize_combo("") == ""
    assert canon_key("!") == "1"


def test_parse():
    c = Combo.parse("ctrl+shift+space", res)
    assert c.text == "ctrl+shift+space"
    assert c.keys == (frozenset({29, 157}), frozenset({42, 54}), frozenset({57}))
    with pytest.raises(ValueError):
        Combo.parse("ctrl+nosuchkey", res)


def test_parse_real_keyboard_lib():
    c = Combo.parse("ctrl+shift+space")
    assert len(c.keys) == 3 and 57 in c.keys[2]


def matcher(**binds):
    m = HotkeyMatcher()
    m.set_bindings({k: Combo.parse(v, res) for k, v in binds.items()})
    return m


def test_hold_press_and_release_on_any_key():
    m = matcher(talk="ctrl+shift+space")
    assert m.handle("down", 29) == []
    assert m.handle("down", 42) == []
    assert m.handle("down", 57) == [("talk", "press")]
    assert m.handle("down", 57) == []                    # auto-repeat ignored
    assert m.handle("up", 42) == [("talk", "release")]   # releasing a modifier ends it
    assert m.handle("up", 57) == []
    assert m.handle("up", 29) == []


def test_right_modifier_alternative():
    m = matcher(talk="ctrl+space")
    m.handle("down", 157)
    assert m.handle("down", 57) == [("talk", "press")]
    assert m.handle("up", 57) == [("talk", "release")]


def test_order_of_presses_irrelevant():
    m = matcher(talk="ctrl+shift+space")
    m.handle("down", 57)
    m.handle("down", 42)
    assert m.handle("down", 29) == [("talk", "press")]


def test_most_specific_wins():
    m = matcher(a="ctrl+space", b="ctrl+shift+space")
    m.handle("down", 29)
    m.handle("down", 42)
    assert m.handle("down", 57) == [("b", "press")]
    assert m.handle("up", 57) == [("b", "release")]


def test_unrelated_key_does_not_trigger():
    m = matcher(stop="ctrl+shift+backspace")
    m.handle("down", 29)
    m.handle("down", 42)
    assert m.handle("down", 57) == []
    assert m.handle("down", 14) == [("stop", "press")]
