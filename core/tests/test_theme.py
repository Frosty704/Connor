"""Colors: the settings model, render.py's colors, and the tables shared with the renderer.

The default look must not move, so the values of the green theme are written out here, and the CSS
files, app/renderer/theme.js and connor/theme.py are each held to them. The renderer's own checks
(demo.js runChecks) do the same on real computed values.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from connor import config, theme
from connor.card_images import CardImages
from connor.config import Settings, SettingsStore
from connor.modules.live_translation import subtitles
from connor.vr import popup, render

ROOT = Path(__file__).resolve().parents[2]
RENDERER = ROOT / "app" / "renderer"
THEME_JS = RENDERER / "theme.js"
THEME_CSS = RENDERER / "theme.css"
APP_CSS = RENDERER / "app.css"
PANEL_CSS = ROOT / "app" / "vrpanel" / "panel.css"
OVERLAY_CSS = ROOT / "app" / "overlay" / "overlay.css"

# render.py and popup.py's colors before themes existed
PIL_TODAY = {"BG": (0x1a, 0x1f, 0x1a, 255), "TEXT": (0xb9, 0xd6, 0xad, 255), "ACCENT": (0x8f, 0xc9, 0x7a, 255),
             "TEXT_HI": (0xd8, 0xec, 0xce, 255), "TEXT_DIM": (0x8e, 0xaa, 0x83, 255), "HI": (0x3a, 0x45, 0x3a, 255),
             "LO": (0x0b, 0x0e, 0x0b, 255), "WARN": (0xe0, 0xc0, 0x60, 255), "ERROR": (0xe0, 0x70, 0x60, 255),
             "ALARM": (0xf0, 0x90, 0x40, 255), "DIM": (0x8a, 0x9f, 0x82, 255), "UP": (0x8f, 0xc9, 0x7a, 255),
             "DOWN": (0xe0, 0x70, 0x60, 255), "PARTIAL": (0xa3, 0xbd, 0x98, 255), "LIVE_ON": (0x6c, 0xd8, 0x5a, 255),
             "LIVE_OFF": (0xe0, 0x50, 0x48, 255)}
# the palette table of theme.css :root before themes existed
CSS_TODAY = {"--bg0": "#121612", "--bg1": "#1a1f1a", "--panel": "#20271f", "--panel2": "#1c221b", "--field": "#0d110d",
             "--text": "#b9d6ad", "--text-hi": "#d8ecce", "--text-dim": "#7d9872", "--accent": "#8fc97a",
             "--border": "#5e8f4e", "--sel": "#2f5a2a", "--hi": "#3d4d3a", "--hi2": "#2b3628", "--lo": "#070a07",
             "--lo2": "#0f140f", "--red": "#c86a5c", "--red-bg": "#3a1c18", "--amber": "#c9ad5e",
             "--amber-bg": "#352d16", "--ok-bg": "#1f3a1b"}
BLUE = {"preset": "blue", "overrides": {}}


@pytest.fixture(autouse=True)
def default_theme():
    theme.activate(None)
    yield
    theme.activate(None)


def theme_data() -> dict:
    src = THEME_JS.read_text(encoding="utf-8")
    return json.loads(re.search(r"/\*THEME-DATA\*/(.*?)/\*END-THEME-DATA\*/", src, re.S).group(1))


def root_vars(css_path: Path) -> dict[str, str]:
    """The custom properties of a stylesheet's :root block."""
    block = re.search(r":root\s*\{(.*?)\n\}", css_path.read_text(encoding="utf-8"), re.S).group(1)
    block = re.sub(r"/\*.*?\*/", "", block, flags=re.S)
    return {m.group(1): m.group(2).strip() for m in re.finditer(r"(--[\w-]+)\s*:\s*(.*?);\s*(?=--|$)", block, re.S)}


def contrast(a: str, b: str) -> float:
    def lum(c: str) -> float:
        r, g, bl = (v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in theme._rgb(c))
        return 0.2126 * r + 0.7152 * g + 0.0722 * bl
    x, y = lum(a), lum(b)
    return (max(x, y) + 0.05) / (min(x, y) + 0.05)


def colors_in(img: Image.Image) -> set[tuple]:
    return {c for _, c in img.convert("RGBA").getcolors(1 << 20)}


# --------------------------------------------------------------------------- the settings model
def test_defaults():
    t = Settings().ui.theme
    assert t.preset == "connor" and t.overrides == {}


def test_hex_is_validated_and_normalized():
    t = config.Theme(overrides={"accent": "#ABCDEF", "text": "abc", "panel": "#12345", "field": "red",
                                "warn": "#12345g", "error": 7, "lamp": None, "nonsense": "#000000"})
    assert t.overrides == {"accent": "#abcdef", "text": "#aabbcc"}


@pytest.mark.parametrize("bad", ["neon", "", None, 5, ["connor"], "__class__"])
def test_unknown_preset_falls_back(bad):
    assert config.Theme(preset=bad).preset == "connor"


@pytest.mark.parametrize("bad", [None, "x", 5, ["#000000"]])
def test_bad_overrides_shape_falls_back(bad):
    assert config.Theme(overrides=bad).overrides == {}


@pytest.mark.parametrize("bad", ["x", 5, None, []])
def test_bad_sections_fall_back(bad):
    assert Settings.model_validate({"ui": bad}).ui.theme.preset == "connor"
    assert Settings.model_validate({"ui": {"theme": bad}}).ui.theme.overrides == {}


def store_with(path: Path, saved: dict) -> SettingsStore:
    path.write_text(json.dumps(saved), encoding="utf-8")
    return SettingsStore(path)


def test_a_file_from_before_themes_keeps_its_values(tmp_path):
    store = store_with(tmp_path / "settings.json", {"general": {"user_name": "Robin"}, "tts": {"volume": 0.5}})
    assert store.s.general.user_name == "Robin" and store.s.tts.volume == 0.5
    assert store.s.ui.theme.preset == "connor"
    assert not (tmp_path / "settings.bad.json").exists()


def test_saved_colors_survive_a_restart(tmp_path):
    path = tmp_path / "settings.json"
    store = store_with(path, {})
    store.update({"ui": {"theme": {"preset": "amber", "overrides": {"accent": "#123456"}}}})
    again = SettingsStore(path).s.ui.theme
    assert again.preset == "amber" and again.overrides == {"accent": "#123456"}


@pytest.mark.parametrize("ui", [{"theme": {"preset": "neon", "overrides": {"accent": "red", "text": "#123456"}}},
                                {"theme": "broken"}, "broken"])
def test_a_bad_saved_value_never_loses_the_file(tmp_path, ui):
    store = store_with(tmp_path / "settings.json", {"general": {"user_name": "Robin"}, "ui": ui})
    assert store.s.general.user_name == "Robin"
    assert not (tmp_path / "settings.bad.json").exists()
    assert store.s.ui.theme.preset == "connor"
    assert store.s.ui.theme.overrides in ({}, {"text": "#123456"})


def test_null_clears_one_color_and_the_rest_stay(tmp_path):
    store = store_with(tmp_path / "settings.json", {})
    store.update({"ui": {"theme": {"overrides": {"accent": "#123456", "text": "#654321"}}}})
    store.update({"ui": {"theme": {"overrides": {"accent": None}}}})
    assert store.s.ui.theme.overrides == {"text": "#654321"}


def test_reset_all_is_one_patch(tmp_path):
    store = store_with(tmp_path / "settings.json", {})
    store.update({"ui": {"theme": {"preset": "red", "overrides": {"accent": "#123456"}}}})
    store.update({"ui": {"theme": {"preset": "connor", "overrides": None}}})
    assert store.s.ui.theme.preset == "connor" and store.s.ui.theme.overrides == {}


def test_update_drops_a_bad_color_and_says_nothing_else_changed(tmp_path):
    store = store_with(tmp_path / "settings.json", {})
    seen = []
    store.on_change(lambda s, changed: seen.append(changed))
    store.update({"ui": {"theme": {"overrides": {"accent": "not a color"}}}})
    assert store.s.ui.theme.overrides == {} and seen == [set()]


def test_colors_are_no_advanced_row():
    """The box is in General; the Advanced tab draws what's marked in the schema."""
    for model in (config.Theme, config.UI):
        for f in model.model_fields.values():
            assert not (f.json_schema_extra or {}).get("advanced")


# --------------------------------------------------------------------------- render.py's colors
def test_the_default_palette_is_todays():
    assert theme.palette() == PIL_TODAY
    assert theme.palette({"preset": "connor", "overrides": {}}) == PIL_TODAY


def test_the_modules_hold_todays_colors_by_default():
    assert (render.BG, render.TEXT, render.ACCENT, render.TEXT_HI, render.TEXT_DIM, render.HI, render.LO) == tuple(
        PIL_TODAY[k] for k in ("BG", "TEXT", "ACCENT", "TEXT_HI", "TEXT_DIM", "HI", "LO"))
    assert render.LEVEL_COLORS == {"info": PIL_TODAY["ACCENT"], "warn": PIL_TODAY["WARN"], "error": PIL_TODAY["ERROR"],
                                   "alarm": PIL_TODAY["ALARM"]}
    assert (popup.DIM, popup.UP, popup.DOWN) == (PIL_TODAY["DIM"], PIL_TODAY["UP"], PIL_TODAY["DOWN"])
    assert popup.VERDICT == {"true": PIL_TODAY["UP"], "false": PIL_TODAY["DOWN"], "mixed": PIL_TODAY["WARN"],
                             "unverified": PIL_TODAY["DIM"]}
    assert (subtitles.PARTIAL, subtitles.RED, subtitles.GREEN) == (PIL_TODAY["PARTIAL"], PIL_TODAY["LIVE_OFF"],
                                                                   PIL_TODAY["LIVE_ON"])


@pytest.mark.parametrize("draw", [
    lambda: render.toast("Title", "some words", "warn"),
    lambda: render.transcript("some words", "final", "a reply"),
    lambda: popup.render_card("text", {"title": "Title", "body": "some words"}),
    lambda: render.caption_image(Image.new("RGB", (64, 48), "white"), "some words"),
    lambda: subtitles.layout("some words", "more words", True, "de", "en"),
])
def test_what_is_drawn_changes_with_the_theme_and_comes_back(draw):
    before = draw().tobytes()
    assert theme.activate(BLUE) is True
    themed = draw()
    assert themed.tobytes() != before
    assert theme.palette(BLUE)["LO"] in colors_in(themed)        # every one of these has a bevel
    assert theme.activate(None) is True
    assert draw().tobytes() == before


def test_a_pop_up_helper_default_is_the_current_text_color():
    theme.activate(BLUE)
    canvas = popup.Canvas()
    canvas.text("words")
    assert canvas.ops[0][-1] == theme.palette(BLUE)["TEXT"]


def test_an_override_reaches_the_drawn_pixels():
    chosen = {"overrides": {"accent": "#123456", "warn": "#654321"}}
    theme.activate(chosen)
    assert (0x12, 0x34, 0x56, 255) in colors_in(render.transcript("x", "final"))
    # VR's level colors have always been brighter than the CSS ones: they follow the choice, not copy it
    warn = theme.palette(chosen)["WARN"]
    assert warn != PIL_TODAY["WARN"] and warn in colors_in(render.toast("Title", "x", "warn"))


@pytest.mark.parametrize("bad", [
    {"preset": "neon"}, {"overrides": {"accent": "red", "text": "#12345", "panel": 7}}, {"overrides": "x"}, "x", None, 5,
])
def test_bad_values_fall_back_in_pil(bad):
    assert theme.palette(bad) == PIL_TODAY
    assert theme.activate(bad) is False           # nothing changed: nothing swaps
    assert render.toast("Title", "x").size[0] == 640


def test_a_good_color_beside_a_bad_one_stays():
    assert theme.palette({"overrides": {"accent": "red", "text": "#123456"}})["TEXT"] == (0x12, 0x34, 0x56, 255)


def test_activating_the_same_theme_swaps_nothing():
    calls = []
    fn = calls.append
    theme.subscribe(fn)
    try:
        assert len(calls) == 1
        theme.activate(BLUE)
        theme.activate(BLUE)
        assert len(calls) == 2
    finally:
        theme._subscribers.remove(fn)


def test_a_theme_change_draws_nothing(monkeypatch):
    """The VR rule: a swap of colors, no image and no frame."""
    monkeypatch.setattr(Image, "new", lambda *a, **k: pytest.fail("drew an image for a theme change"))
    theme.activate(BLUE)
    theme.activate(None)


def test_install_follows_the_settings(tmp_path):
    store = store_with(tmp_path / "settings.json", {"ui": {"theme": {"preset": "amber"}}})
    theme.install(store)
    assert render.ACCENT == theme.palette({"preset": "amber"})["ACCENT"]
    store.update({"ui": {"theme": {"preset": "grey"}}})
    assert render.ACCENT == theme.palette({"preset": "grey"})["ACCENT"]
    store.update({"general": {"user_name": "Robin"}})      # about something else: nothing moves
    assert render.ACCENT == theme.palette({"preset": "grey"})["ACCENT"]


def test_a_card_picture_is_kept_per_look(tmp_path):
    """The core keeps PNGs an hour, by content: other colors must not get yesterday's picture."""
    svc = CardImages(SimpleNamespace(hub=None), folder=tmp_path)
    card = ("text", {"title": "Title", "body": "words"})
    plain = svc._path_for(*card)
    theme.activate(BLUE)
    blue = svc._path_for(*card)
    theme.activate({"overrides": {"field": "#123456"}})         # nothing PIL draws with, and still another picture
    field = svc._path_for(*card)
    assert len({plain, blue, field}) == 3
    theme.activate(None)
    assert svc._path_for(*card) == plain


def test_the_default_keeps_the_names_pictures_already_have(tmp_path):
    raw = json.dumps({"k": "text", "d": {"title": "Title"}}, sort_keys=True, default=str, ensure_ascii=False)
    want = f"card-{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:20]}.png"
    assert CardImages(SimpleNamespace(hub=None), folder=tmp_path)._path_for("text", {"title": "Title"}).name == want


def test_install_takes_a_store_with_no_settings_yet():
    class Bare:
        pass
    theme.install(Bare())
    assert render.ACCENT == PIL_TODAY["ACCENT"]


# --------------------------------------------------------------------------- the color math
def test_shift_is_exact_when_nothing_moved():
    for name, color, element in theme_data()["tokens"]:
        assert theme.shift(color, theme.CONNOR[element], theme.CONNOR[element]) == color, name


def test_shift_gives_the_seed_its_new_color_exactly():
    assert theme.shift("#20271f", "#20271f", "#345678") == "#345678"


@pytest.mark.parametrize("to", ["#000000", "#ffffff", "#808080", "#ff0000", "#012345"])
def test_shift_survives_the_extremes(to):
    for name, color, element in theme_data()["tokens"]:
        assert re.fullmatch(r"#[0-9a-f]{6}", theme.shift(color, theme.CONNOR[element], to)), name


# --------------------------------------------------------------------------- the tables, against each other
def test_elements_and_presets_match_the_renderer():
    data = theme_data()
    assert [e["key"] for e in data["elements"]] == list(theme.ELEMENTS)
    assert {e["key"]: e["follows"] for e in data["elements"] if "follows" in e} == theme.FOLLOWS
    assert data["default_preset"] == theme.DEFAULT_PRESET
    assert {k: v["colors"] for k, v in data["presets"].items()} == theme.PRESETS


def test_every_preset_names_what_doesnt_follow():
    for preset, colors in theme.PRESETS.items():
        assert set(colors) == set(theme.ELEMENTS) - set(theme.FOLLOWS), preset


def test_css_root_is_the_table():
    """A theme and the plain CSS can't disagree: the default sets nothing on the page."""
    css = root_vars(THEME_CSS)
    tokens = {name: color for name, color, _ in theme_data()["tokens"]}
    assert {k: css.get(k) for k in tokens} == tokens
    assert {k: tokens[k] for k in CSS_TODAY} == CSS_TODAY


def test_the_panels_brighter_text_is_the_table():
    css = root_vars(PANEL_CSS)
    assert {name: color for name, color, _ in theme_data()["vr_tokens"]} == {"--text": css["--text"], "--text-dim": css["--text-dim"]}
    assert css["--text"] == "#c8e2bc" and css["--text-dim"] == "#8eaa83"


def test_every_used_variable_is_defined():
    defined = set(root_vars(THEME_CSS)) | set(root_vars(PANEL_CSS)) | {"--s", "--op", "--shot-w"}
    used = set()
    for path in (THEME_CSS, APP_CSS, PANEL_CSS, OVERLAY_CSS):
        used |= set(re.findall(r"var\((--[\w-]+)", path.read_text(encoding="utf-8")))
    assert used <= defined, sorted(used - defined)
    tokens = {name for name, _, _ in theme_data()["tokens"]}
    unused = {t for t in tokens - used}
    assert not unused, sorted(unused)


# What stays a literal outside the variables, each with its reason (docs/ui-design-system.md).
CSS_ALLOWED = {
    THEME_CSS: {"#fff"},                                  # a QR code must stay readable to a camera
    OVERLAY_CSS: {"#2c3a4a", "#2f3e4f"},                  # the dev screenshots' backdrop
    APP_CSS: set(),
    PANEL_CSS: set(),
}


@pytest.mark.parametrize("path", list(CSS_ALLOWED), ids=lambda p: p.name)
def test_no_stray_colors_in_css(path):
    src = path.read_text(encoding="utf-8")
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    src = re.sub(r":root\s*\{.*?\n\}", "", src, count=1, flags=re.S)
    found = set(re.findall(r"#[0-9a-fA-F]{3,8}\b", src)) | set(re.findall(r"%23[0-9a-fA-F]{3,8}", src))
    assert found <= CSS_ALLOWED[path], sorted(found - CSS_ALLOWED[path])


def test_no_stray_colors_in_the_scripts_that_draw():
    allowed = {"#c9ad5e", "#8a9f82", "#7fa9a0", "#d8ecce", "#b9c79a"}     # the weather icons' own palette
    found = set(re.findall(r"#[0-9a-fA-F]{6}\b", (RENDERER / "cards.js").read_text(encoding="utf-8")))
    assert found <= allowed, sorted(found - allowed)
    assert not re.findall(r"#[0-9a-fA-F]{6}\b", (RENDERER / "tabs" / "chat.js").read_text(encoding="utf-8"))


def test_every_preset_is_dark_and_readable():
    data = theme_data()
    text_hi = next((c, e) for n, c, e in data["tokens"] if n == "--text-hi")
    for preset in theme.PRESETS:
        now = theme.element_colors({"preset": preset})
        for label, fg, bg, least in data["contrast"]:
            front = theme.shift(text_hi[0], theme.CONNOR[text_hi[1]], now[text_hi[1]]) if fg == "--text-hi" else now[fg]
            assert contrast(front, now[bg]) >= least, f"{preset}: {label}"
        assert theme._hsl(now["panel"])[2] < 0.25 and theme._hsl(now["field"])[2] < 0.12, preset


def test_no_preset_is_neon():
    for preset, colors in theme.PRESETS.items():
        for key, color in colors.items():
            _, s, li = theme._hsl(color)
            assert not (s > 0.85 and 0.4 < li < 0.7), f"{preset}.{key} {color}"


# --------------------------------------------------------------------------- the same math in node
@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_javascript_agrees_with_python_and_the_css(tmp_path):
    """Run the real theme.js: the same colors from the same math, and the arrows theme.css holds."""
    (tmp_path / "theme.mjs").write_bytes(THEME_JS.read_bytes())
    themes = [None, {"preset": "amber"}, {"preset": "blue"}, {"preset": "red"}, {"preset": "purple"}, {"preset": "grey"},
              {"overrides": {"panel": "#ffffff"}}, {"overrides": {"text": "#000000"}},
              {"preset": "red", "overrides": {"accent": "#012345", "titlebar": "#808080", "warn": "#fedcba"}},
              {"preset": "neon", "overrides": {"accent": "red", "field": "#abc"}}]
    (tmp_path / "run.mjs").write_text(
        "import { themeVars, elementColors, normalizeHex, isDefaultTheme, contrastWarnings } from './theme.mjs';\n"
        f"const themes = {json.dumps(themes)};\n"
        "console.log(JSON.stringify({\n"
        "  vars: themes.map(t => themeVars(t, 'desktop')), vr: themes.map(t => themeVars(t, 'vr')),\n"
        "  elements: themes.map(t => elementColors(t)), warnings: themes.map(t => contrastWarnings(t).length),\n"
        "  defaults: themes.map(t => isDefaultTheme(t)),\n"
        "  hex: ['#ABC', 'abcdef', '#12345', 'red', 7, null, ' #123456 '].map(normalizeHex) }));\n",
        encoding="utf-8")
    run = subprocess.run(["node", str(tmp_path / "run.mjs")], capture_output=True, text=True, timeout=60,
                         creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout)

    data = theme_data()
    for i, t in enumerate(themes):
        now = theme.element_colors(t)
        assert got["elements"][i] == now, t
        want = {name: theme.shift(color, theme.CONNOR[el], now[el]) for name, color, el in data["tokens"]}
        assert {k: got["vars"][i][k] for k in want} == want, t
        bright = {name: theme.shift(color, theme.CONNOR[el], now[el]) for name, color, el in data["vr_tokens"]}
        assert {k: got["vr"][i][k] for k in bright} == bright, t
    assert got["hex"] == [theme.normalize_hex(v) for v in ("#ABC", "abcdef", "#12345", "red", 7, None, " #123456 ")]

    css = root_vars(THEME_CSS)
    svgs = {k: v for k, v in got["vars"][0].items() if k.startswith("--svg-")}
    assert len(svgs) == 6 and svgs == {k: css[k] for k in svgs}
    assert got["warnings"][:6] == [0] * 6                                   # no preset warns
    assert got["warnings"][7] > 0                                           # black text does
    assert got["defaults"][0] is True and got["defaults"][1] is False
