"""Confirmations in one place: two rows (PC commands, Discord sends) of Ask / Go ahead unless I say no /
Don't ask, decided by kind in one place (connor/confirm_policy.py, settings.confirm), plus the Off of
each row (pc.allow_shell, modules.discord.send_enabled). An MCP server's Confirm and the Permissions of
Hermes and the coding agent decide for their own kinds. Saved values migrate (step
`confirmations_one_place`)."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from connor import confirm_policy as CP
from connor.config import Confirm, Settings, SettingsStore
from connor.hub import Hub
from connor.modules import migrate

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "core" / "connor"
RENDERER = ROOT / "app" / "renderer"
MODES = ("ask", "soft", "never")


def make_hub(events, confirm=None):
    hub = Hub()
    hub.loop = asyncio.get_running_loop()
    hub.SOFT_SPEECH_GRACE_S = 0.0

    async def emit(t, d=None, **_):
        events.append((t, dict(d or {})))
    hub.emit = emit
    s = Settings.model_validate({"confirm": confirm or {}})
    hub.core = NS(settings=NS(s=s))
    return hub


def req_of(ev):
    return next(d for t, d in ev if t == "confirm.request")


def conf(**kw) -> Confirm:
    return Settings.model_validate({"confirm": kw}).confirm


# --------------------------------------------------------------------------- defaults
def test_defaults_for_a_new_install():
    """PC commands ask; Discord sends don't; the waits are 90 s (Ask) and 5 s (Go ahead)."""
    c = Settings().confirm
    assert (c.ask_timeout_s, c.soft_s) == (90.0, 5.0)
    assert (c.pc_commands.mode, c.discord_sends.mode) == ("ask", "never")
    for kind in ("shell", "close_app"):
        assert CP.policy(c, kind).mode == "ask", kind
    for kind in ("discord", "discord_image", "discord_bridge_start"):
        assert CP.policy(c, kind).mode == "never", kind
    # nothing else is decided here: the module-decided kinds, the always-asked and unknown kinds ask (the
    # old draft kind is unknown now: drafts have no row, and the safety hold is always asked)
    for kind in ["discord_draft", *sorted(CP.MODULE_DECIDES), *sorted(CP.ASK_ONLY), "generic", "anything"]:
        p = CP.policy(c, kind)
        assert p.mode == "ask" and p.ask_s == 90.0, kind
    assert Settings().pc.allow_shell is True                          # the Off of PC commands is off by default


def test_groups_match_the_settings_model():
    fields = [k for k in Confirm.model_fields if k not in ("ask_timeout_s", "soft_s")]
    assert [g.key for g in CP.GROUPS] == fields == ["pc_commands", "discord_sends"]
    kinds = [k for g in CP.GROUPS for k in g.kinds]
    assert len(kinds) == len(set(kinds))
    assert not set(kinds) & CP.ASK_ONLY and not set(kinds) & CP.MODULE_DECIDES
    assert not CP.ASK_ONLY & CP.MODULE_DECIDES


def test_the_removed_groups_are_gone():
    c = Settings().confirm.model_dump()
    for old in ("close_apps", "discord_messages", "discord_images", "discord_start", "mcp_tools", "coding_agent",
                "hermes", "music_playlists"):
        assert old not in c, old
    assert "soft_s" not in c["pc_commands"]                          # one Go ahead wait for every row


# --------------------------------------------------------------------------- the decisions
@pytest.mark.parametrize("mode", MODES)
def test_every_kind_of_a_group_follows_its_mode(mode):
    for g in CP.GROUPS:
        c = conf(ask_timeout_s=30, soft_s=7, **{g.key: {"mode": mode}})
        for kind in g.kinds:
            p = CP.policy(c, kind)
            assert p.mode == mode, (g.key, kind)
            assert p.ask_s == 30.0
            assert p.soft_s == (7.0 if mode == "soft" else None), (g.key, kind)
            assert p.never is (mode == "never")


@pytest.mark.parametrize("mode", MODES)
def test_a_row_changes_only_its_own_kinds(mode):
    c = conf(pc_commands={"mode": mode})
    other = {k for g in CP.GROUPS if g.key != "pc_commands" for k in g.kinds}
    defaults = Settings().confirm
    for kind in other:
        assert CP.policy(c, kind) == CP.policy(defaults, kind), kind


def test_both_rows_are_independent_per_kind_of_the_row():
    c = conf(pc_commands={"mode": "never"}, discord_sends={"mode": "soft"})
    assert [CP.policy(c, k).mode for k in ("shell", "close_app")] == ["never", "never"]
    assert [CP.policy(c, k).mode for k in ("discord", "discord_image", "discord_bridge_start")] == ["soft"] * 3
    assert CP.policy(c, "discord").soft_s == 5.0


@pytest.mark.parametrize("mode", MODES)
def test_the_always_asked_and_the_module_decided_kinds_ignore_every_row(mode):
    """Power, kill, installs, the safety hand-off, the model switch and deleting a coding task's session ask,
    whatever is saved - Don't ask included. A kind that reaches the hub from a module has been decided by
    that module's own setting (starting a coding task and Hermes asking Connor to change something follow
    the Permissions select: the module skips the question under Allow all, else the hub asks)."""
    c = conf(**{g.key: {"mode": mode} for g in CP.GROUPS})
    for kind in [*CP.ASK_ONLY, *CP.MODULE_DECIDES, "generic", "a_user_module_kind"]:
        assert CP.policy(c, kind).mode == "ask", kind
    for kind in CP.ASK_ONLY:
        assert CP.group_of(kind) is None
    assert CP.policy(c, "shell").mode == mode                       # the guard can fail
    assert "coding_task_delete" in CP.ASK_ONLY                      # no Permissions choice skips deleting a session
    for kind in ("coding_task_start", "hermes_bridge"):             # these follow the Permissions select
        assert kind not in CP.ASK_ONLY and kind in CP.MODULE_DECIDES, kind
        assert CP.policy(c, kind).mode == "ask", kind               # one that reaches the hub asks


def test_drafts_have_no_row_and_the_safety_hold_is_in_no_group():
    """A friend without auto-reply gets no draft, so there is no row for drafts. The one draft left, a reply held
    because it raises someone's safety, always asks: Don't ask and Go ahead on every row leave it alone."""
    assert "discord_drafts" not in Confirm.model_fields and not hasattr(CP, "NEVER_MEANS_ASK")
    everything = {g.key: {"mode": "never"} for g in CP.GROUPS}
    assert CP.group_of("discord_safety") is None and "discord_safety" in CP.ASK_ONLY
    assert CP.policy(conf(**everything), "discord_safety").mode == "ask"
    assert CP.policy(conf(**{g.key: {"mode": "soft"} for g in CP.GROUPS}), "discord_safety").mode == "ask"
    assert CP.policy(conf(**everything), "discord_draft").mode == "ask"          # the old kind is nobody's now


def test_every_confirm_kind_in_the_code_is_mapped():
    """A new kind in a confirm call must land in a group, MODULE_DECIDES or ASK_ONLY on purpose."""
    call = re.compile(r"confirm(?:_choice)?\((?:[^()]|\((?:[^()]|\([^()]*\))*\))*?kind=\"(\w+)\"", re.S)
    found = set()
    for p in SRC.rglob("*.py"):
        found |= set(call.findall(p.read_text(encoding="utf-8")))
    # the two coding-agent questions go through the service's own _confirm(...) with kind= keyword
    found |= set(re.findall(r"_confirm\([^()]*?kind=\"(\w+)\"", (SRC / "modules" / "coding_agent" / "service.py").read_text(encoding="utf-8"), re.S))
    known = set(CP.KIND_GROUP) | CP.ASK_ONLY | CP.MODULE_DECIDES
    found.discard("generic")                                         # the default in the signatures
    assert found, "the scan found nothing - the pattern is broken"
    assert found - known == set(), f"unmapped confirmation kinds: {sorted(found - known)}"
    assert known - found == set(), f"stale kinds in confirm_policy: {sorted(known - found)}"


def test_bad_values_are_pulled_in_not_fatal(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"general": {"user_name": "Sam"}, "modules": {"migrated": list(migrate.ALL_STEPS)},
                             "confirm": {"ask_timeout_s": 5, "soft_s": 9999,
                                         "pc_commands": {"mode": "always"},
                                         "discord_sends": {"mode": "whenever"}}}), encoding="utf-8")
    s = SettingsStore(p).s
    assert not (tmp_path / "settings.bad.json").exists() and s.general.user_name == "Sam"
    assert (s.confirm.ask_timeout_s, s.confirm.soft_s) == (15.0, 120.0)
    assert s.confirm.pc_commands.mode == "ask" and s.confirm.discord_sends.mode == "ask"   # unknown -> Ask, not the default


def test_dont_ask_is_a_saved_value():
    c = Confirm.model_validate({"pc_commands": {"mode": "never"}})
    assert c.pc_commands.mode == "never" and c.model_dump()["pc_commands"] == {"mode": "never"}


def test_never_in_the_advanced_tab():
    for name, f in Confirm.model_fields.items():
        assert not (f.json_schema_extra or {}).get("advanced"), name
    for name, f in Confirm.model_fields["pc_commands"].annotation.model_fields.items():
        assert not (f.json_schema_extra or {}).get("advanced"), name


# --------------------------------------------------------------------------- the hub
async def test_dont_ask_just_runs_and_still_logs_the_kind(caplog):
    ev = []
    hub = make_hub(ev, {"pc_commands": {"mode": "never"}})
    with caplog.at_level(logging.INFO, logger="connor.hub"):
        t0 = hub.loop.time()
        assert await hub.confirm("Run PowerShell command?", "Get-Secret -Name hidden", kind="shell") is True
        assert hub.loop.time() - t0 < 0.5
    assert not [1 for t, _ in ev if t.startswith("confirm.")]        # no dialog, no countdown, nothing to cancel
    assert hub.confirms == {}
    line = next(r.getMessage() for r in caplog.records if "not asked" in r.getMessage())
    assert "(shell)" in line and "PowerShell" not in line and "Get-Secret" not in line


async def test_dont_ask_wins_over_a_callers_own_wait():
    ev = []
    hub = make_hub(ev, {"discord_sends": {"mode": "never"}})
    assert await hub.confirm("Send?", kind="discord", timeout=0.1, auto_approve_s=3) is True
    assert ev == []
    assert await hub.confirm_choice("Send?", kind="discord_image") == "yes"


async def test_dont_ask_never_skips_an_always_asked_kind():
    ev = []
    hub = make_hub(ev, {g.key: {"mode": "never"} for g in CP.GROUPS})
    assert await hub.confirm("Shut down the PC?", kind="power", timeout=0.1) is False
    assert req_of(ev)["auto_approve"] is False
    assert await hub.confirm("Kill it?", kind="kill", timeout=0.1) is False


async def test_a_safety_hold_still_asks_on_dont_ask():
    ev = []
    hub = make_hub(ev, {g.key: {"mode": "never"} for g in CP.GROUPS})
    assert await hub.confirm("Reply to Bob?", kind="discord_safety", timeout=0.1) is False
    assert req_of(ev)["auto_approve"] is False


async def test_soft_row_goes_ahead_after_the_one_shared_wait(caplog):
    ev = []
    hub = make_hub(ev, {"pc_commands": {"mode": "soft"}, "soft_s": 2})
    with caplog.at_level(logging.INFO, logger="connor.hub"):
        t0 = hub.loop.time()
        assert await hub.confirm("Run PowerShell command?", "Get-Secret -Name hidden", kind="shell") is True
        assert 1.9 < hub.loop.time() - t0 < 3.0
    req = req_of(ev)
    assert req["auto_approve"] is True and req["timeout"] == 2.0
    assert req["spoken"] == "I'll run PowerShell command in 2 seconds unless you say stop."
    assert ev[-1][1]["auto"] is True and ev[-1][1]["approved"] is True
    line = next(r.getMessage() for r in caplog.records if "went ahead by timeout" in r.getMessage())
    assert "(shell)" in line and "PowerShell" not in line and "Get-Secret" not in line


async def test_closing_an_app_follows_the_pc_commands_row():
    ev = []
    hub = make_hub(ev, {"pc_commands": {"mode": "soft"}, "soft_s": 30})
    task = asyncio.create_task(hub.confirm("Close Notepad?", kind="close_app"))
    await asyncio.sleep(0.05)
    assert req_of(ev)["auto_approve"] is True
    assert hub.resolve_confirm(hub.pending_confirm().id, False)       # the button, a spoken "no" or the panel
    assert await asyncio.wait_for(task, 1) is False and ev[-1][1]["auto"] is False


async def test_ask_row_uses_the_ask_wait_setting():
    ev = []
    hub = make_hub(ev, {"ask_timeout_s": 15})
    task = asyncio.create_task(hub.confirm("Close Notepad?", kind="close_app"))
    await asyncio.sleep(0.05)
    req = req_of(ev)
    assert req["auto_approve"] is False and req["timeout"] == 15.0 and "spoken" not in req
    hub.resolve_confirm(req["confirm_id"], True)
    assert await task is True


async def test_the_module_decided_kinds_use_the_ask_wait_and_ask():
    """Hermes and the coding agent ask the hub only when their Permissions say to; it then asks, with the
    one Ask wait (they used to carry their own seconds)."""
    ev = []
    hub = make_hub(ev, {"ask_timeout_s": 45, "pc_commands": {"mode": "never"}, "discord_sends": {"mode": "never"}})
    for kind in ("coding_permission", "hermes_permission", "mcp_tool", "foobar"):
        ev.clear()
        task = asyncio.create_task(hub.confirm_choice("Allow?", kind=kind))
        await asyncio.sleep(0.02)
        req = req_of(ev)
        assert req["auto_approve"] is False and req["timeout"] == 45.0, kind
        hub.resolve_confirm(req["confirm_id"], True)
        assert await task == "yes"


async def test_a_callers_own_wait_is_kept():
    """Module installs (180 s) keep their own wait."""
    ev = []
    hub = make_hub(ev, {"ask_timeout_s": 300})
    assert await hub.confirm("Install?", kind="module_install", timeout=0.1) is False
    assert req_of(ev)["timeout"] == 0.1


async def test_soft_title_and_choice_with_extra():
    ev = []
    hub = make_hub(ev, {"pc_commands": {"mode": "soft"}, "soft_s": 2})
    choice = await hub.confirm_choice("Allow edit?", "Files: a", kind="shell",
                                      spoken="The coding agent wants to edit a file in Proj. Allow?",
                                      extra={"id": "always", "label": "Always allow this session"})
    req = req_of(ev)
    assert choice == "yes"                                            # once, never the extra choice
    assert req["spoken"] == "The coding agent wants to edit a file in Proj. Going ahead in 2 seconds unless you say stop."


async def test_no_core_means_defaults():
    hub = Hub()
    assert hub.confirm_policy("discord_image").mode == "never" and hub.confirm_policy("shell").mode == "ask"


# --------------------------------------------------------------------------- what is said
def test_soft_spoken_lines():
    s = CP.soft_spoken
    assert s("Send Discord message?", "To: Bob\nText: hi", None, None, 10) == \
        "I'll send Discord message to Bob in 10 seconds unless you say stop."
    assert s("Send to Bob on Discord?", "To: Bob", None, None, 10) == \
        "I'll send to Bob on Discord in 10 seconds unless you say stop."
    assert s("Run search_items on music?", "", "Run search items on music? Say yes or no.", None, 5) == \
        "I'll run search items on music in 5 seconds unless you say stop."
    assert s("Let Hermes set a reminder?", "", "Hermes wants to set a reminder. Allow?", None, 3) == \
        "Hermes wants to set a reminder. Going ahead in 3 seconds unless you say stop."
    assert s("x?", "", None, "Sending it in {seconds}. Say stop to cancel.", 1) == "Sending it in 1 second. Say stop to cancel."
    assert s("x?", "", None, "Sending it now.", 4) == "Sending it now. Going ahead in 4 seconds unless you say stop."
    assert s("Press ALT+F4?", "", None, None, 2) == "I'll press ALT+F4 in 2 seconds unless you say stop."
    assert s("OBS scene switch?", "", None, None, 2).startswith("I'll OBS scene switch")    # an acronym keeps its case


def test_soft_spoken_never_asks_a_question():
    for title, spoken in [("Close Notepad?", None), ("Run X on y?", "Run X on y? Say yes or no."),
                          ("Allow edit?", "The coding agent wants to edit a file. Allow?"),
                          ("Delete the playlist?", "Delete it? Or not? Say yes or no.")]:
        line = CP.soft_spoken(title, "", spoken, None, 10)
        assert "?" not in line and "yes or no" not in line.lower() and "stop" in line, line


# --------------------------------------------------------------------------- the migration
OLD_GROUPS = ("pc_commands", "close_apps", "discord_messages", "discord_images", "discord_drafts", "discord_start",
              "mcp_tools", "coding_agent", "hermes", "music_playlists")


def old_confirm(**groups) -> dict:
    """A settings.confirm as every save wrote it before: all ten groups with mode and seconds."""
    base = {k: {"mode": "ask", "soft_s": 10.0} for k in OLD_GROUPS}
    base["discord_images"] = {"mode": "soft", "soft_s": 5.0}
    base["ask_timeout_s"] = 90.0
    for k, v in groups.items():
        if k == "ask_timeout_s":
            base[k] = v
        else:
            base[k] = {**base[k], **v}
    return base


def migrated(tmp_path, confirm=None, modules=None, pc=None, upto="confirmations_one_place"):
    """Load a file saved before the step through the real store. Returns (store, path, saved raw)."""
    # the steps before `upto` are done; it and every step after it still run, as on an install that is behind
    raw = {"general": {"user_name": "Sam"},
           "modules": {"migrated": migrate.ALL_STEPS[:migrate.ALL_STEPS.index(upto)], "enabled": {"discord": True}}}
    raw["modules"].update(modules or {})
    if confirm is not None:
        raw["confirm"] = confirm
    if pc is not None:
        raw["pc"] = pc
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    store = SettingsStore(p)
    return store, p, json.loads(p.read_text(encoding="utf-8"))


def modes(c: Confirm) -> tuple:
    return c.pc_commands.mode, c.discord_sends.mode


def test_the_default_install_state_migrates_to_what_it_was(tmp_path):
    """Everything on its old default: PC commands ask (shell and closing), sends ask, a 5 s image send."""
    s, _, _ = migrated(tmp_path, old_confirm())
    # messages ask (default) beats images soft (default): the stricter wins
    assert modes(s.s.confirm) == ("ask", "ask")
    assert s.s.confirm.soft_s == 5.0 and s.s.confirm.ask_timeout_s == 90.0


def test_an_owner_on_go_ahead_keeps_it_with_its_seconds(tmp_path):
    """The shape of a real owner file: PC ask, closing ask, Discord messages and images go ahead after 5 s."""
    conf = old_confirm(discord_messages={"mode": "soft", "soft_s": 5.0}, ask_timeout_s=15.0)
    s, p, saved = migrated(tmp_path, conf, modules={"discord": {"send_enabled": True}})
    c = s.s.confirm
    assert modes(c) == ("ask", "soft") and c.soft_s == 5.0 and c.ask_timeout_s == 15.0
    assert CP.policy(c, "discord").soft_s == 5.0 and CP.policy(c, "discord_image").soft_s == 5.0
    assert CP.policy(c, "shell").mode == "ask" and CP.policy(c, "close_app").mode == "ask"
    assert saved["confirm"] == {"ask_timeout_s": 15.0, "soft_s": 5.0, "pc_commands": {"mode": "ask"},
                                "discord_sends": {"mode": "soft"}}      # the drafts row went with the drafts
    assert "confirmations_one_place" in saved["modules"]["migrated"]
    assert len(list(tmp_path.glob("settings.backup-*.json"))) == 1


def test_stricter_wins_when_the_two_merged_groups_differ(tmp_path):
    cases = [
        # (pc_commands, close_apps) -> PC commands row
        (({"mode": "soft", "soft_s": 7}, {"mode": "ask"}), "ask"),
        (({"mode": "ask"}, {"mode": "soft", "soft_s": 7}), "ask"),
        (({"mode": "soft", "soft_s": 7}, {"mode": "soft", "soft_s": 9}), "soft"),
    ]
    for (pc, close), want in cases:
        s, _, _ = migrated(tmp_path, old_confirm(pc_commands=pc, close_apps=close))
        assert s.s.confirm.pc_commands.mode == want, (pc, close)
    cases = [
        (({"mode": "ask"}, {"mode": "soft", "soft_s": 5}), "ask"),     # messages ask, images soft -> ask
        (({"mode": "soft", "soft_s": 5}, {"mode": "ask"}), "ask"),
        (({"mode": "soft", "soft_s": 3}, {"mode": "soft", "soft_s": 5}), "soft"),
    ]
    for (msg, img), want in cases:
        s, _, _ = migrated(tmp_path, old_confirm(discord_messages=msg, discord_images=img))
        assert s.s.confirm.discord_sends.mode == want, (msg, img)


def test_the_stricter_order_is_ask_then_soft_then_never():
    st = migrate._stricter
    assert st("never", "soft") == "soft" and st("soft", "ask") == "ask" and st("never", "ask") == "ask"
    assert st("never", "never") == "never" and st("soft", "soft") == "soft"
    # an install that already chose Don't ask (the file is newer than the step) isn't touched by the step's order
    assert migrate._saved_mode({"pc_commands": {"mode": "never"}}, "pc_commands") == "never"


def test_a_soft_row_with_two_different_seconds_keeps_the_longer(tmp_path):
    s, _, _ = migrated(tmp_path, old_confirm(discord_messages={"mode": "soft", "soft_s": 3},
                                             discord_images={"mode": "soft", "soft_s": 20}))
    assert s.s.confirm.discord_sends.mode == "soft" and s.s.confirm.soft_s == 20.0


def test_soft_keeps_soft_with_its_seconds(tmp_path):
    s, _, _ = migrated(tmp_path, old_confirm(pc_commands={"mode": "soft", "soft_s": 12}, close_apps={"mode": "soft", "soft_s": 12},
                                             discord_messages={"mode": "soft", "soft_s": 12}, discord_images={"mode": "soft", "soft_s": 12}))
    c = s.s.confirm
    assert (c.pc_commands.mode, c.discord_sends.mode, c.soft_s) == ("soft", "soft", 12.0)
    assert CP.policy(c, "close_app").soft_s == 12.0


def test_the_seconds_of_a_row_that_lost_to_a_stricter_one_do_not_count(tmp_path):
    s, _, _ = migrated(tmp_path, old_confirm(pc_commands={"mode": "soft", "soft_s": 90}, close_apps={"mode": "ask"},
                                             discord_messages={"mode": "soft", "soft_s": 8}, discord_images={"mode": "soft", "soft_s": 8}))
    assert s.s.confirm.pc_commands.mode == "ask" and s.s.confirm.soft_s == 8.0


def test_an_off_switch_is_kept_and_is_the_rows_off(tmp_path):
    s, p, saved = migrated(tmp_path, old_confirm(pc_commands={"mode": "soft", "soft_s": 6}, close_apps={"mode": "soft", "soft_s": 6}),
                           modules={"discord": {"send_enabled": False}}, pc={"allow_shell": False, "steam_library_scan": True})
    assert s.s.pc.allow_shell is False and s.s.modules.section("discord").send_enabled is False
    assert saved["pc"]["allow_shell"] is False and saved["modules"]["discord"]["send_enabled"] is False
    assert s.s.confirm.pc_commands.mode == "soft"                     # the mode behind Off is kept, for when it is turned on


def test_mcp_servers_keep_what_they_saved_and_an_unsaved_one_keeps_the_old_default(tmp_path):
    servers = [{"name": "alpha", "url": "http://127.0.0.1:1/mcp", "confirm": "non_readonly"},
               {"name": "beta", "url": "http://127.0.0.1:2/mcp", "confirm": "never"},
               {"name": "gamma", "url": "http://127.0.0.1:3/mcp", "confirm": "all"},
               {"name": "delta", "url": "http://127.0.0.1:4/mcp"}]
    s, _, saved = migrated(tmp_path, old_confirm(mcp_tools={"mode": "soft", "soft_s": 4}, music_playlists={"mode": "soft"}),
                           modules={"mcp_servers": {"servers": servers}})
    got = {x["name"]: x["confirm"] for x in saved["modules"]["mcp_servers"]["servers"]}
    assert got == {"alpha": "non_readonly", "beta": "never", "gamma": "all", "delta": "all"}
    assert {x.name: x.confirm for x in s.s.modules.section("mcp_servers").servers} == got
    assert "mcp_tools" not in saved["confirm"] and "music_playlists" not in saved["confirm"]


def test_hermes_and_the_coding_agent_keep_their_permissions_select(tmp_path):
    mods = {"hermes": {"permission_policy": "allow_all", "permission_timeout_s": 120.0},
            "coding_agent": {"permission_policy": "allow_reads", "permission_timeout_s": 120.0}}
    s, _, saved = migrated(tmp_path, old_confirm(), modules=mods)
    assert saved["modules"]["hermes"]["permission_policy"] == "allow_all"
    assert saved["modules"]["coding_agent"]["permission_policy"] == "allow_reads"
    assert "hermes" not in saved["confirm"] and "coding_agent" not in saved["confirm"]


def test_an_unsaved_permissions_select_keeps_the_old_default_ask(tmp_path):
    """The new default for a new install is Allow all; a file that never saved the select asked before."""
    s, _, saved = migrated(tmp_path, old_confirm(), modules={"hermes": {"home": "x"}})
    assert saved["modules"]["hermes"]["permission_policy"] == "ask"
    assert saved["modules"]["coding_agent"]["permission_policy"] == "ask"
    assert s.s.modules.section("hermes").permission_policy == "ask"


def test_the_module_waits_become_the_ask_wait_without_cutting_an_answer_short(tmp_path):
    mods = {"hermes": {"permission_timeout_s": 300.0}, "coding_agent": {"permission_timeout_s": 120.0},
            "discord": {"draft_confirm_timeout_s": 45.0, "send_enabled": True}}
    s, _, saved = migrated(tmp_path, old_confirm(ask_timeout_s=90.0), modules=mods)
    assert s.s.confirm.ask_timeout_s == 300.0                          # the longest one that was changed from its default
    for mid, key in (("hermes", "permission_timeout_s"), ("coding_agent", "permission_timeout_s"), ("discord", "draft_confirm_timeout_s")):
        assert key not in saved["modules"][mid], (mid, key)
    # defaults alone don't lift it
    s, _, _ = migrated(tmp_path, old_confirm(ask_timeout_s=60.0), modules={"hermes": {"permission_timeout_s": 120.0},
                                                                             "discord": {"draft_confirm_timeout_s": 45.0}})
    assert s.s.confirm.ask_timeout_s == 60.0


def test_it_runs_once_and_a_later_choice_sticks(tmp_path):
    s, p, saved = migrated(tmp_path, old_confirm())
    assert modes(s.s.confirm)[1] == "ask"
    s.update({"confirm": {"discord_sends": {"mode": "never"}, "pc_commands": {"mode": "never"}}})
    again = SettingsStore(p).s.confirm
    assert (again.pc_commands.mode, again.discord_sends.mode) == ("never", "never")
    b = p.read_bytes()
    SettingsStore(p)
    assert p.read_bytes() == b                                          # a second load changes nothing


def test_a_fresh_install_is_not_migrated_and_gets_the_new_defaults(tmp_path):
    p = tmp_path / "settings.json"
    s = SettingsStore(p).s
    assert "confirmations_one_place" in s.modules.migrated
    assert (s.confirm.pc_commands.mode, s.confirm.discord_sends.mode) == ("ask", "never")
    assert s.pc.allow_shell is True and s.modules.section("discord").send_enabled is True
    assert s.modules.section("hermes").permission_policy == "allow_all"
    assert s.modules.section("coding_agent").permission_policy == "allow_all"
    assert not list(tmp_path.glob("settings.backup-*.json"))


def test_a_file_from_before_the_first_confirm_step_goes_through_both(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"pc": {"discord_image_soft_send": False, "discord_image_soft_send_s": 7}}), encoding="utf-8")
    c = SettingsStore(p).s.confirm
    assert c.discord_sends.mode == "ask" and c.pc_commands.mode == "ask"


def test_the_step_copes_with_odd_files():
    for raw in ({}, {"modules": None}, {"confirm": None}, {"confirm": {"pc_commands": None}},
                {"confirm": {"pc_commands": {"mode": "bogus", "soft_s": "x"}}},
                {"modules": {"mcp_servers": {"servers": [None, 3, {"name": "a"}]}, "hermes": None, "discord": {"draft_confirm_timeout_s": "x"}}}):
        migrate.STEPS["confirmations_one_place"](raw)
        c = raw["confirm"]
        assert c["pc_commands"]["mode"] in MODES and c["discord_sends"]["mode"] in MODES
        assert isinstance(c["soft_s"], float)
        Settings.model_validate({"confirm": c})


# --------------------------------------------------------------------------- the box
def test_confirmations_box_has_the_two_rows_in_the_general_tab():
    text = (RENDERER / "tabs" / "general.js").read_text(encoding="utf-8")
    assert "h('legend', 'Confirmations')" in text
    rows = re.findall(r"\['(\w+)', '([^']+)', '([\w.]+)',", text.split("const CONFIRM_ROWS = [", 1)[1].split("];", 1)[0])
    assert [(k, off) for k, _, off in rows] == [("pc_commands", "pc.allow_shell"), ("discord_sends", "modules.discord.send_enabled")]
    assert [g.key for g in CP.GROUPS] == [k for k, _, _ in rows]
    assert "['off', 'Off'], ['ask', 'Ask'], ['soft', 'Go ahead unless I say no'], ['never', 'Don’t ask']" in text
    assert "'confirm.soft_s'" in text and "'confirm.ask_timeout_s'" in text
    assert "check('pc.allow_shell'" not in text                      # the shell switch is the row's Off now
    advanced = (RENDERER / "tabs" / "advanced.js").read_text(encoding="utf-8")
    assert "confirm." not in advanced
    discord = (RENDERER / "modules" / "discord.js").read_text(encoding="utf-8")
    assert "send_enabled" not in discord and "image_soft_send" not in discord        # one control, in the box
    for js in ("hermes.js", "coding_agent.js"):
        assert "permission_timeout_s" not in (RENDERER / "modules" / js).read_text(encoding="utf-8")
    assert "draft_confirm_timeout_s" not in (RENDERER / "modules" / "discord-persona-tab.js").read_text(encoding="utf-8")


def test_mcp_add_form_defaults_to_dont_ask_with_the_hint():
    text = (RENDERER / "modules" / "mcp_servers.js").read_text(encoding="utf-8")
    assert "sel(CONFIRM, 'never')" in text and "Pick Ask for a server that can spend money or delete things" in text
    assert "['never', 'Don’t ask']" in text
    assert "confirm: nConfirm.value || 'never'" in text
