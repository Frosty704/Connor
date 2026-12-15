"""The desktop window's right-click menu: what app/main/context_menu.js offers, run under node, and
what must stay true around it. demo.js runChecks and main.js contextMenuChecks cover the real window.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MAIN = ROOT / "app" / "main"
RENDERER = ROOT / "app" / "renderer"
MENU_JS = MAIN / "context_menu.js"

needs_node = pytest.mark.skipif(not shutil.which("node"), reason="needs node")

ALL_FLAGS = {"canCut": True, "canCopy": True, "canPaste": True, "canSelectAll": True}
NO_FLAGS = {"canCut": False, "canCopy": False, "canPaste": False, "canSelectAll": False}
TEXT_BOX_TYPES = ["input-text", "input-search", "input-email", "input-url", "input-telephone", "input-number", "text-area"]


def params(**over) -> dict:
    return {"isEditable": False, "formControlType": "none", "selectionText": "", "linkURL": "", "mediaType": "none",
            "hasImageContents": False, "editFlags": NO_FLAGS, "x": 12, "y": 34, **over}


def node(script: str) -> dict:
    run = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def items(p: dict, has_text: bool = True) -> list:
    """The real menuItems(), under node. A separator comes back as "-"."""
    got = node(f"const m = require({json.dumps(str(MENU_JS))});"
               f"console.log(JSON.stringify(m.menuItems({json.dumps(p)}, {json.dumps(has_text)})))")
    return [("-" if i.get("separator") else (i["label"], i["enabled"])) for i in got]


def labels(p: dict, has_text: bool = True) -> list:
    return [i if i == "-" else i[0] for i in items(p, has_text)]


# ---------------------------------------------------------------------------------- what each spot offers
@needs_node
@pytest.mark.parametrize("kind", TEXT_BOX_TYPES)
def test_a_text_box_offers_every_edit(kind):
    assert items(params(isEditable=True, formControlType=kind, editFlags=ALL_FLAGS)) == [
        ("Cut", True), ("Copy", True), ("Paste", True), "-", ("Select all", True)]


@needs_node
def test_each_edit_is_enabled_only_when_it_can_do_something():
    box = params(isEditable=True, formControlType="text-area", editFlags=NO_FLAGS)
    assert items(box) == [("Cut", False), ("Copy", False), ("Paste", False), "-", ("Select all", False)]
    for flag, label in (("canCut", "Cut"), ("canCopy", "Copy"), ("canPaste", "Paste"), ("canSelectAll", "Select all")):
        on = [i[0] for i in items({**box, "editFlags": {**NO_FLAGS, flag: True}}) if i != "-" and i[1]]
        assert on == [label]


@needs_node
def test_paste_needs_text_on_the_clipboard():
    """Chromium says it can paste into any editable box, with nothing to paste or only a picture."""
    box = params(isEditable=True, formControlType="input-text", editFlags=ALL_FLAGS)
    assert ("Paste", False) in items(box, has_text=False)
    assert ("Paste", True) in items(box, has_text=True)


@needs_node
def test_selected_text_offers_copy():
    assert items(params(selectionText="some words", editFlags={**NO_FLAGS, "canCopy": True})) == [("Copy", True)]


@needs_node
def test_a_link_offers_copy_link_and_only_a_real_link():
    for url in ("https://example.com/a", "http://example.com/", "mailto:someone@example.com"):
        assert labels(params(linkURL=url)) == ["Copy link"], url
    for url in ("", "javascript:alert(1)", "file:///C:/x/index.html#", "data:text/html,x"):
        assert labels(params(linkURL=url)) == [], url


@needs_node
def test_an_image_offers_copy_image_once_it_has_loaded():
    assert labels(params(mediaType="image", hasImageContents=True)) == ["Copy image"]
    assert labels(params(mediaType="image", hasImageContents=False)) == []
    assert labels(params(mediaType="video", hasImageContents=True)) == []


@needs_node
def test_spots_add_up():
    assert labels(params(linkURL="https://example.com/", mediaType="image", hasImageContents=True,
                         selectionText="a", editFlags={**NO_FLAGS, "canCopy": True})) == ["Copy", "Copy link", "Copy image"]


@needs_node
def test_nothing_to_offer_means_no_menu():
    assert items(params()) == []
    assert items(params(selectionText="   \n ", editFlags={**NO_FLAGS, "canCopy": True})) == []     # only blanks
    assert items(params(formControlType="input-checkbox", editFlags=ALL_FLAGS)) == []
    assert items(params(formControlType="select-one", editFlags=ALL_FLAGS)) == []
    assert node(f"const m = require({json.dumps(str(MENU_JS))});"
                "console.log(JSON.stringify(m.menuItems(undefined, true)))") == []


# ---------------------------------------------------------------------------------- passwords
@needs_node
def test_a_password_field_offers_paste_and_nothing_else():
    """Even if Chromium were to say it could cut or copy, and with text selected in it."""
    field = params(isEditable=True, formControlType="input-password", editFlags=ALL_FLAGS, selectionText="abc")
    assert items(field) == [("Paste", True)]
    assert items(field, has_text=False) == [("Paste", False)]


@needs_node
def test_a_read_only_password_field_offers_nothing():
    assert items(params(formControlType="input-password", editFlags=ALL_FLAGS, selectionText="abc")) == []


@needs_node
def test_an_editable_field_of_a_type_not_known_as_a_text_box_gets_paste_only():
    """A failure here must leave Copy out, not let it in."""
    for kind in ("none", "input-new-kind", None):
        assert labels(params(isEditable=True, formControlType=kind, editFlags=ALL_FLAGS)) == ["Paste"], kind
    p = params(isEditable=True, editFlags=ALL_FLAGS)
    del p["formControlType"]
    assert labels(p) == ["Paste"]


@needs_node
def test_a_selection_chromium_will_not_copy_is_not_offered():
    """A selection left in a password field while the pointer is somewhere else."""
    assert items(params(selectionText="abc", editFlags=NO_FLAGS)) == []


# ---------------------------------------------------------------------------------- what the items do
@needs_node
def test_the_template_runs_the_right_command():
    """Each click reaches its own call on webContents, and a link goes to writeText as it is."""
    script = f"""
      const m = require({json.dumps(str(MENU_JS))});
      const calls = [];
      const wc = {{}};
      for (const n of ['cut', 'copy', 'paste', 'selectAll', 'copyImageAt']) wc[n] = (...a) => calls.push([n, ...a]);
      const click = (p, label) => {{
        const it = m.menuTemplate(p, true, wc, url => calls.push(['writeText', url])).find(i => i.label === label);
        it.click();
      }};
      const box = {json.dumps(params(isEditable=True, formControlType="text-area", editFlags=ALL_FLAGS))};
      for (const l of ['Cut', 'Copy', 'Paste', 'Select all']) click(box, l);
      click({json.dumps(params(linkURL="https://example.com/a"))}, 'Copy link');
      click({json.dumps(params(mediaType="image", hasImageContents=True))}, 'Copy image');
      const tpl = m.menuTemplate(box, true, wc, () => {{}});
      console.log(JSON.stringify({{ calls, kinds: tpl.map(i => i.type || i.label), accel: tpl.map(i => i.registerAccelerator) }}));
    """
    got = node(script)
    assert got["calls"] == [["cut"], ["copy"], ["paste"], ["selectAll"], ["writeText", "https://example.com/a"], ["copyImageAt", 12, 34]]
    assert got["kinds"] == ["Cut", "Copy", "Paste", "separator", "Select all"]
    assert got["accel"][:3] == [False, False, False]       # a hint in the menu: the keys stay with Chromium


# ---------------------------------------------------------------------------------- what stays true around it
def source(*parts: str) -> str:
    return ROOT.joinpath("app", *parts).read_text(encoding="utf-8")


def test_only_the_desktop_window_has_the_menu():
    main = source("main", "main.js")
    assert main.count(".on('context-menu'") == 1 and main.count("attachContextMenu(mainWin)") == 1
    harden = main[main.index("function hardenContents"):main.index("// ---", main.index("function hardenContents"))]
    assert "context-menu" not in harden                     # hardenContents also runs on the VR panel and the overlay
    create = main[main.index("function createMainWindow"):main.index("function showMain")]
    assert "attachContextMenu(mainWin)" in create
    for name in ("vrpanel.js", "overlay.js", "cardshot.js"):
        assert "context-menu" not in source("main", name), name


def test_the_page_gets_no_new_powers():
    preload = source("main", "preload.js")
    assert "clipboard" not in preload.lower() and "context" not in preload.replace("contextBridge", "").replace("contextIsolation", "").lower()
    main = source("main", "main.js")
    create = main[main.index("function createMainWindow"):main.index("function showMain")]
    assert "contextIsolation: true" in create and "sandbox: true" in create and "nodeIntegration: false" in create
    assert not re.search(r"ipcMain\.\w+\('connor:[^']*(menu|clipboard)", main)


def test_inspect_element_is_not_on_the_menu():
    assert "inspect" not in source("main", "context_menu.js").lower()
    assert "inspectElement" not in source("main", "main.js")


def test_a_screenshot_run_puts_no_menu_on_the_desktop():
    main = source("main", "main.js")
    handler = main[main.index("function attachContextMenu"):main.index("function createMainWindow")]
    assert handler.index("ARGS.screenshot") < handler.index(".popup(")


def test_message_text_can_be_selected():
    """No user-select rule lands on what people read in the chat, or on anything holding it."""
    held = {"html", "body", "*", ".window", ".sheet", ".tabpanel", ".page", ".transcript", ".post", ".content", ".text",
            ".author", ".card", ".card-body", ".well", ".dmmain", ".convviews", ".bubble", ".dthread"}
    for name in ("theme.css", "app.css"):
        css = re.sub(r"/\*.*?\*/", "", (RENDERER / name).read_text(encoding="utf-8"), flags=re.S)
        for selectors in re.findall(r"([^{}]+)\{[^{}]*user-select:\s*none", css):
            for selector in selectors.split(","):
                last = selector.split()[-1]
                assert not any(re.search(re.escape(h) + r"(?![\w-])", last) for h in held), f"{name}: {selector.strip()}"
