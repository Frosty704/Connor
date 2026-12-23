"""A friend's first run: the no-key message, which provider Smart follows, what a new install starts with, what
the release zip holds, and what setup.cmd says. Each piece is checked against the real file or function."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from connor import llm, paths
from connor.config import SettingsStore
from connor.modules import migrate
from connor.modules.hermes.settings import HermesSettings
from connor.modules.live_translation.module import MODULE as LIVE_TRANSLATION
from connor.modules.song_id.module import MODULE as SONG_ID

ROOT = paths.ROOT
RENDERER = ROOT / "app" / "renderer"
NODE = shutil.which("node")


# --------------------------------------------------------------------------- the no-key message
@pytest.mark.parametrize("provider", ["anthropic", "openrouter", "deepseek", "ollama"])
def test_no_key_message_points_to_keys_and_general_and_says_any_provider_works(provider):
    msg = llm.missing_key_message(llm.Model("some-model-id", provider))
    assert "Keys tab" in msg and "General tab" in msg
    assert "not only Anthropic" in msg
    assert llm.provider(llm.Model("x", provider)).label in msg          # still names the provider that lacks the key
    assert "some-model-id" not in msg                                     # it can be spoken: never a model id


def test_no_key_message_reads_right_for_every_provider():
    from connor import providers
    for pid in providers.TABLE:
        msg = llm.missing_key_message(llm.Model("x", pid))
        assert not re.search(r"\ba [AEIOU]", msg), msg                    # 'a Anthropic', 'a OpenRouter'


# --------------------------------------------------------------------------- new-install defaults
def test_song_id_and_live_translation_start_off_and_hermes_uses_the_default_profile():
    assert SONG_ID.default_enabled is False
    assert LIVE_TRANSLATION.default_enabled is False
    assert HermesSettings().profile == ""


def test_a_fresh_install_has_those_modules_off(tmp_path):
    s = SettingsStore(tmp_path / "settings.json").s
    assert s.modules.migrated == migrate.ALL_STEPS                       # a fresh install skips every step
    assert "song_id" not in s.modules.enabled and "live_translation" not in s.modules.enabled
    assert s.modules.section("hermes").profile == ""


def _store(tmp_path, raw: dict) -> SettingsStore:
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    return SettingsStore(p)


def _installed_before_the_change(**modules) -> dict:
    """An existing install: every earlier step done, nothing written down for Song ID or Live translation."""
    earlier = [s for s in migrate.ALL_STEPS if s != "module_defaults_for_new_installs"]
    return {"modules": {"migrated": earlier, "enabled": {"discord": True}, **modules}}


def test_an_existing_install_keeps_song_id_and_live_translation_on(tmp_path):
    store = _store(tmp_path, _installed_before_the_change())
    en = store.s.modules.enabled
    assert en["song_id"] is True and en["live_translation"] is True
    assert "module_defaults_for_new_installs" in store.s.modules.migrated
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert saved["modules"]["enabled"]["song_id"] is True                # written down, so a later default can't move it


def test_an_existing_choice_to_turn_them_off_is_kept(tmp_path):
    raw = _installed_before_the_change()
    raw["modules"]["enabled"].update(song_id=False, live_translation=False)
    en = _store(tmp_path, raw).s.modules.enabled
    assert en["song_id"] is False and en["live_translation"] is False


def test_an_existing_hermes_profile_is_kept(tmp_path):
    raw = _installed_before_the_change(hermes={"profile": "connor"})
    assert _store(tmp_path, raw).s.modules.section("hermes").profile == "connor"
    other = tmp_path / "other"
    other.mkdir()
    raw = _installed_before_the_change(hermes={"profile": ""})
    assert _store(other, raw).s.modules.section("hermes").profile == ""


# --------------------------------------------------------------------------- the release zip
def _release():
    spec = importlib.util.spec_from_file_location("release_script", ROOT / "scripts" / "dev" / "release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


needs_git = pytest.mark.skipif(not (ROOT / ".git").exists() or not shutil.which("git"), reason="needs the git checkout")


@needs_git
def test_the_release_holds_no_tests_and_no_dev_scripts_but_every_script_the_app_runs():
    release = _release()
    names = list(release.tar_files("0.0.0"))
    assert names and all(n.startswith("Connor-0.0.0/") for n in names)
    rel = [n.split("/", 1)[1] for n in names]
    assert not [n for n in rel if n.startswith("core/tests/") or n == "core/pytest.ini"]
    assert not [n for n in rel if n.startswith("scripts/dev/")]
    shipped = sorted(n.split("/", 1)[1] for n in rel if n.startswith("scripts/"))
    assert shipped == ["check_module.py", "connor_mcp.py", "core-dev.cmd", "devclient.py", "install-parakeet-gpu.ps1",
                       "install-parakeet.ps1", "install-webspeech-browser.ps1", "setup.cmd", "start-connor.cmd"]
    assert {"README.md", "core/connor/__init__.py", "core/requirements.txt", "app/package.json"} <= set(rel)


def test_nothing_the_app_or_core_names_at_run_time_is_left_out_of_the_zip():
    """A script named in quotes in run-time code (a path join, a command line) must ship."""
    release = _release()
    code = [*(ROOT / "core" / "connor").rglob("*.py"), *(ROOT / "app" / "main").rglob("*.js"),
            *RENDERER.rglob("*.js")]
    text = "\n".join(f.read_text(encoding="utf-8", errors="ignore") for f in code)
    left_out = []
    for f in (ROOT / "scripts").iterdir():
        if f.is_file() and f.name not in release.SHIP_SCRIPTS and re.search(r"[\"']" + re.escape(f.name) + r"[\"']", text):
            left_out.append(f.name)
    assert left_out == []
    for name in release.SHIP_SCRIPTS:
        assert (ROOT / "scripts" / name).is_file(), name


def test_core_tests_are_only_for_development():
    """Nothing under core/connor imports the tests package, and the module check runs pytest on the module's own
    tests folder (not core/tests)."""
    for f in (ROOT / "core" / "connor").rglob("*.py"):
        assert not re.search(r"^\s*(from|import)\s+tests\b", f.read_text(encoding="utf-8", errors="ignore"), re.M), f


# --------------------------------------------------------------------------- setup.cmd
SETUP = (ROOT / "scripts" / "setup.cmd").read_text(encoding="utf-8")


def test_setup_pauses_at_the_end_on_success_and_on_failure_and_does_not_trust_where_python():
    assert not [l for l in SETUP.splitlines() if l.lstrip().startswith("where python")]
    assert "python --version" in SETUP
    end = SETUP[re.search(r"^:end\s*$", SETUP, re.M).start():]
    assert re.search(r'^if /i not "%~1"=="nopause" pause\s*$', end, re.M) and end.rstrip().endswith("exit /b %RC%")
    # both the success path and :fail fall into :end
    assert re.search(r"set RC=0\s+goto :end", SETUP) and re.search(r":fail[\s\S]*set RC=1\s+:end", SETUP)


def _python_check_block() -> str:
    a = SETUP.index('set "PYVER="')
    b = SETUP.index("where node")
    return SETUP[a:b].replace("goto :fail", "goto :failed")


def _run_check(tmp_path: Path, shim: str) -> subprocess.CompletedProcess:
    """The Python check from setup.cmd, run with a stand-in python.cmd first on PATH. Nothing is installed."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python.cmd").write_text("@echo off\r\n" + shim + "\r\n", encoding="utf-8", newline="")
    check = tmp_path / "check.cmd"
    check.write_text("@echo off\r\nsetlocal\r\n" + _python_check_block().replace("\n", "\r\n")
                     + "\r\necho RESULT ok\r\nexit /b 0\r\n:failed\r\necho RESULT fail\r\nexit /b 1\r\n",
                     encoding="utf-8", newline="")
    env = {**os.environ, "PATH": f"{bin_dir};" + os.environ["PATH"]}
    return subprocess.run(["cmd.exe", "/c", str(check)], capture_output=True, text=True, env=env, timeout=60)


needs_windows = pytest.mark.skipif(sys.platform != "win32", reason="runs cmd.exe")


@needs_windows
@pytest.mark.parametrize("shim, ok, says", [
    ("echo Python 3.11.9", True, ""),
    ("echo Python 3.12.4", True, "tested on Python 3.11"),
    ("echo Python 3.14.1", True, "tested on Python 3.11"),
    ("echo Python 3.13.0rc1", True, "tested on Python 3.11"),
    ("echo Python 3.10.4", False, "too old"),
    ("echo Python 2.7.18", False, "too old"),
    # the Microsoft Store shortcut: a message on stderr, exit 9009, nothing on stdout
    ("echo Python was not found; run without arguments to install from the Microsoft Store 1>&2\r\nexit /b 9009",
     False, "Microsoft Store shortcut"),
])
def test_setup_python_check(tmp_path, shim, ok, says):
    r = _run_check(tmp_path, shim)
    assert ("RESULT ok" in r.stdout) is ok, r.stdout
    assert says in r.stdout, r.stdout


# --------------------------------------------------------------------------- the renderer, in node
def _node(tmp_path: Path, script: str):
    if not NODE:
        pytest.skip("needs node")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    for name in ("model_picker.js", "translate_engines.js", "dom.js"):
        shutil.copyfile(RENDERER / name, tmp_path / name)
    (tmp_path / "run.mjs").write_text(script, encoding="utf-8")
    run = subprocess.run([NODE, str(tmp_path / "run.mjs")], capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


PROVIDERS = """const P = [
  { id: 'anthropic', label: 'Anthropic', needs_key: true, key_set: false },
  { id: 'openrouter', label: 'OpenRouter', needs_key: true, key_set: true },
  { id: 'deepseek', label: 'DeepSeek', needs_key: true, key_set: true },
  { id: 'ollama', label: 'Ollama', needs_key: false, key_set: false, url_editable: true, tool_search: 'none' },
  { id: 'kimi', label: 'Kimi', needs_key: true, key_set: false, tool_search: 'none' },
];"""


def test_smart_follows_fast_only_when_its_own_provider_has_no_key(tmp_path):
    out = _node(tmp_path, "import { smartFollowsFast as f } from './model_picker.js';\n" + PROVIDERS + """
console.log(JSON.stringify({
  keyless: f(P, 'openrouter', 'vendor/small', 'anthropic'),
  has_key: f(P, 'openrouter', 'vendor/small', 'deepseek'),
  same: f(P, 'anthropic', 'claude-x', 'anthropic'),
  local_needs_no_key: f(P, 'openrouter', 'vendor/small', 'ollama'),
  unknown: f(P, 'openrouter', 'vendor/small', 'nothing'),
  no_provider: f(P, '', '', 'anthropic'),
  no_model_yet: f(P, 'openrouter', '', 'anthropic'),
  empty_list: f(null, 'openrouter', 'vendor/small', 'anthropic'),
}));""")
    assert out["keyless"] == {"provider": "openrouter", "model": "vendor/small", "from": "Anthropic"}
    for k in ("has_key", "same", "local_needs_no_key", "unknown", "no_provider", "no_model_yet", "empty_list"):
        assert out[k] is None, k


def test_smart_is_not_moved_to_a_provider_without_a_key(tmp_path):
    out = _node(tmp_path, "import { smartFollowsFast as f } from './model_picker.js';\n" + PROVIDERS + """
console.log(JSON.stringify([f(P, 'kimi', 'kimi-k3', 'anthropic'), f(P, 'ollama', 'local', 'anthropic')]));""")
    assert out[0] is None                                             # Fast's own saved, keyless provider
    assert out[1] == {"provider": "ollama", "model": "local", "from": "Anthropic"}     # a local one needs no key


def test_the_provider_list_offers_only_what_can_be_used(tmp_path):
    out = _node(tmp_path, "import { providerChoices as c } from './model_picker.js';\n" + PROVIDERS + """
console.log(JSON.stringify({
  keyed: c(P, 'openrouter'), keyless: c(P, 'anthropic'), none: c(P, ''), unknown: c(P, 'nothing'), empty: c(null, ''),
}));""")
    usable = [("openrouter", "OpenRouter", False), ("deepseek", "DeepSeek", False), ("ollama", "Ollama", False)]
    rows = lambda k: [(o["id"], o["label"], o["disabled"]) for o in out[k]]
    assert rows("keyed") == usable and rows("none") == usable          # Ollama needs no key, so it stays
    # the saved one without its key stays, in table order, marked and not choosable
    assert rows("keyless") == [("anthropic", "Anthropic (no key)", True), *usable]
    assert rows("unknown") == [*usable, ("nothing", "nothing", False)]
    assert rows("empty") == []


def test_the_line_under_the_picker_says_which_key_is_missing(tmp_path):
    out = _node(tmp_path, "import { keyNotice as n } from './model_picker.js';\n" + PROVIDERS + """
const bare = P.map(p => ({ ...p, key_set: false }));
console.log(JSON.stringify({
  missing: n(P, 'anthropic'), missing_and_no_keys: n(bare, 'anthropic'),
  no_keys_local: n(bare, 'ollama'), no_keys_default: n(bare, ''),
  fine: n(P, 'openrouter'), local: n(P, 'ollama'), default: n(P, ''), not_loaded: n([], 'anthropic'),
}));""")
    assert out["missing"] == "No key is set for Anthropic. Add it in the Keys tab, or pick another provider."
    assert out["missing_and_no_keys"] == "No key is set for Anthropic. Add a key in the Keys tab, or pick a provider that needs none."
    # no key anywhere, but the saved choice works (a local server, or the default): nothing to say
    assert out["no_keys_local"] == out["no_keys_default"] == ""
    assert [out[k] for k in ("fine", "local", "default", "not_loaded")] == ["", "", "", ""]


def test_pickers_share_one_fresh_read_per_announced_key(tmp_path):
    out = _node(tmp_path, "import { loadProviders, reloadProviders } from './model_picker.js';\n" + """
let n = 0;
const conn = { request: async () => ({ providers: [{ n: ++n }] }) };
const first = await loadProviders(conn);
const together = await Promise.all([reloadProviders(conn), reloadProviders(conn), reloadProviders(conn)]);   // one 'secrets' event, three pickers
const next = await reloadProviders(conn);                                                                     // the event after it
console.log(JSON.stringify({ first: first[0].n, together: together.map(r => r[0].n), next: next[0].n, later: (await loadProviders(conn))[0].n }));""")
    assert out == {"first": 1, "together": [2, 2, 2], "next": 3, "later": 3}


def test_the_saved_patch_moves_both_models_at_once_and_only_when_told_to(tmp_path):
    out = _node(tmp_path, "import { savePatch as s } from './model_picker.js';\n" + """
const paths = { providerPath: 'llm.fast_provider', modelPath: 'llm.fast_model',
  follow: { providerPath: 'llm.smart_provider', modelPath: 'llm.smart_model' } };
const moved = { provider: 'openrouter', model: 'vendor/small', from: 'Anthropic' };
const deep = { providerPath: 'modules.discord.reply_provider', modelPath: 'modules.discord.reply_model' };
console.log(JSON.stringify({
  both: s(paths, 'openrouter', 'vendor/small', moved),
  fast_only: s(paths, 'openrouter', 'vendor/small', null),
  no_follow_configured: s({ ...paths, follow: null }, 'openrouter', 'vendor/small', moved),
  nested: s(deep, 'deepseek', 'deepseek-flash', null),
}));""")
    assert out["both"] == {"llm": {"fast_provider": "openrouter", "fast_model": "vendor/small",
                                   "smart_provider": "openrouter", "smart_model": "vendor/small"}}
    assert out["fast_only"] == {"llm": {"fast_provider": "openrouter", "fast_model": "vendor/small"}}
    assert out["no_follow_configured"] == out["fast_only"]
    assert out["nested"] == {"modules": {"discord": {"reply_provider": "deepseek", "reply_model": "deepseek-flash"}}}


def test_general_wires_fast_to_smart_and_nothing_else_does():
    general = (RENDERER / "tabs" / "general.js").read_text(encoding="utf-8")
    m = re.search(r"providerPath: 'llm\.fast_provider'[^}]*follow: \{ providerPath: 'llm\.smart_provider', modelPath: 'llm\.smart_model' \}", general)
    assert m, "Fast in General has to carry the follow option"
    option = r"follow:\s*\{\s*providerPath"
    assert len(re.findall(option, general)) == 1                          # not on Smart
    for f in RENDERER.rglob("*.js"):
        if f.name not in ("general.js", "model_picker.js"):
            assert not re.search(option, f.read_text(encoding="utf-8")), f   # not on the Discord reply model either


def test_a_local_server_is_not_said_to_cost_more_and_a_paid_one_still_is(tmp_path):
    out = _node(tmp_path, "import { limitsOf } from './model_picker.js';\n" + PROVIDERS + """
const find = id => P.find(p => p.id === id);
console.log(JSON.stringify({
  local: limitsOf(find('ollama'), null, 'x').filter(t => t.includes('tool search')),
  paid: limitsOf(find('kimi'), null, 'x').filter(t => t.includes('tool search')),
  local_with_search: limitsOf(find('ollama'), { tool_search: true }, 'x').filter(t => t.includes('tool search')),
}));""")
    (local,) = out["local"]
    # Connor searches its own tools there (local tool search): a local server is told about context,
    # a paid one about tokens, and neither is told every tool goes with each message any more
    assert "cost" not in local and "context" in local and "round trip" in local
    (paid,) = out["paid"]
    assert "tokens" in paid and "round trip" in paid
    assert not any("every tool goes" in t for t in (local, paid))
    assert out["local_with_search"] == []


def test_the_translation_engine_is_not_called_claude(tmp_path):
    out = _node(tmp_path, "import { TRANSLATE_ENGINES as E } from './translate_engines.js';\n"
                "console.log(JSON.stringify(E.map(e => [e.id, e.label, e.says])));")
    by_id = {i: (label, says) for i, label, says in out}
    assert set(by_id) == {"azure", "gemma", "translategemma", "whisper_claude"}      # the saved id is unchanged
    label, says = by_id["whisper_claude"]
    assert "Claude" not in label and "Claude" not in says and "cloud" not in says.lower()
    assert "fast model" in label.lower()


def test_the_effort_note_does_not_assume_claude():
    text = (RENDERER / "tabs" / "general.js").read_text(encoding="utf-8")
    assert "Model default is medium on Haiku 5.5 and high on Sonnet 5.5" not in text
    assert "other models use their own" in text


def test_the_discord_terms_notice_sits_with_the_background_client_switch():
    text = (RENDERER / "modules" / "discord-persona-tab.js").read_text(encoding="utf-8")
    i = text.index("Start it with Connor")                               # the switch (it was Run the background Discord client)
    j = text.index("note: 'discord-terms'", i)
    assert 0 < j - i < 1200                                              # right under the switch and its first note
    assert "TERMS_NOTE" in text[j:text.index("\n", j)]                   # the one text, shared with the first-friend notice
    k = text.index("const TERMS_NOTE")
    line = text[k:text.index("\n", k)]
    assert "against Discord’s terms" in line and "limited or banned" in line
    assert not re.search(r"[\U0001F000-\U0001FFFF\u2600-\u27BF]", line)   # no emoji
    assert text.count("against Discord’s terms") == 1                    # said once in the source, shown in both places
