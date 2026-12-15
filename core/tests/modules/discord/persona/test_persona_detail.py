"""A voice's Send (settings.persona.voice_send, Advanced > Voices): how much of a profile a friend's or group's
conversation gets; the Connor and Discord surfaces keep their own settings and never read it. No setting is the old rule exactly, "card" the card with
no retrieved lines, "full" the whole master with its additions plus that profile's lines. It was each friend's
and group's own Detail: the migration step is tested in tests/modules/test_voices_detail.py. Fake bridge and
model; nothing reads the real data folder."""
from __future__ import annotations

import json
import time

import pytest
from persona_helpers import FakeBridge, FakeLLM, make_service, reply_json

from connor.config import SettingsStore
from connor.modules.discord.common import group_key
from connor.modules import migrate
from connor.modules.discord.persona import store
from connor.modules.discord.settings import DiscordFriend, DiscordGroup
from connor.personas import store as pstore
from connor.personas import voice
from connor.personas.service import PersonasService

CH = "1500000000000000001"
KEY = group_key(CH)
CARD = "WHO: Harbor Cook, a gruff cook\nSPEECH: short sentences\nLINES:\n- Sit down."
MASTER = "THE-WHOLE-MASTER about a cook who has fed a crew for thirty years."
ADDED = "ADDED-BY-HAND a line kept with the master."
LINE = "the kettle knows, mark me"
CONTEXT = "what about the kettle"
OWN_MASTER = "MY-OWN-MASTER lowercase and short."
OWN_CARD = "WHO: Dana\nSPEECH: lowercase"
OWN_LINE = "kettle stuff again lol"
DM_SECRET = "the kettle surgery is on tuesday"


def character(card=CARD, lines=True) -> str:
    pid = pstore.create("Harbor Cook")["id"]
    pstore.write_user(pstore.master_path(pid), MASTER)
    pstore.write_user(pstore.additions_path(pid), ADDED)
    if card:
        pstore.write_user(pstore.card_path(pid), card)
    if lines:
        pstore.write_examples(pid, [{"context": CONTEXT, "line": LINE},
                                    {"context": "", "line": "eat first, then we talk"}])
    return pid


def owner(card="") -> None:
    pstore.write_user(pstore.master_path("me"), OWN_MASTER)
    if card:
        pstore.write_user(pstore.card_path("me"), card)
    store.insert_messages([("c1", "lulu", "them", DM_SECRET, 1000.0, "1", "test"),
                           ("c1", "lulu", "me", OWN_LINE, 1010.0, "2", "test")])


def discord(core, **fields):
    core.settings.update({"modules": {"discord": fields}})


def send(core, pid, choice):
    """The voice's own Send setting."""
    core.settings.update({"persona": {"voice_send": {pid: choice}}})


async def prompt(core, friend="tomfox", text="what about the kettle") -> tuple[str, str, object]:
    llm = FakeLLM(lambda kw: reply_json(["ok"]))
    svc = await make_service(core, FakeBridge(), llm)
    await svc.generate(svc.find_friend(friend), [], {"text": text, "ts": 1.0})
    s = llm.messages.calls[-1]["system"]
    return s[0]["text"], s[1]["text"], svc


# --------------------------------------------------------------------------- a friend on a character
async def test_default_on_a_character_is_todays_card_with_no_lines(core):
    pid = character()
    discord(core, friends=[{"name": "tomfox", "profile": pid}])
    static, dynamic, _ = await prompt(core)
    assert CARD in static and "THE-WHOLE-MASTER" not in static and LINE not in dynamic


async def test_card_on_a_character_is_the_card_with_no_lines(core):
    pid = character()
    discord(core, friends=[{"name": "tomfox", "profile": pid}])
    send(core, pid, "card")
    static, dynamic, _ = await prompt(core)
    assert CARD in static and "THE-WHOLE-MASTER" not in static and LINE not in dynamic


async def test_full_on_a_character_is_the_master_additions_and_its_lines(core):
    pid = character()
    discord(core, friends=[{"name": "tomfox", "profile": pid}])
    send(core, pid, "full")
    static, dynamic, _ = await prompt(core)
    assert "THE-WHOLE-MASTER" in static and "ADDED-BY-HAND" in static and CARD not in static
    assert "## Real lines in this voice" in dynamic and LINE in dynamic


async def test_card_with_no_card_sends_the_master_and_still_no_lines(core):
    pid = character(card="")
    discord(core, friends=[{"name": "tomfox", "profile": pid}])
    send(core, pid, "card")
    static, dynamic, _ = await prompt(core)
    assert "THE-WHOLE-MASTER" in static and LINE not in dynamic
    v = voice.resolve(core.settings.s.modules.section("discord").surface, pid, core.settings.s, "me", conversation=True)
    assert (v.detail, v.wanted, v.examples, v.anchors) == ("full", "card", 0, 0)


# --------------------------------------------------------------------------- a friend on the owner's profile
async def test_default_on_the_owners_profile_is_todays_full_with_examples(core):
    owner(OWN_CARD)
    static, dynamic, _ = await prompt(core, "lulu")
    assert OWN_MASTER in static and OWN_CARD not in static and OWN_LINE in dynamic


async def test_card_on_the_owners_profile_sends_its_card_and_searches_no_dms(core, monkeypatch):
    owner(OWN_CARD)
    send(core, "me", "card")
    llm = FakeLLM(lambda kw: reply_json(["ok"]))
    svc = await make_service(core, FakeBridge(), llm)
    monkeypatch.setattr(svc, "_index_sync", lambda: pytest.fail("Short card searched the DMs"))
    r = await svc.generate(svc.find_friend("lulu"), [], {"text": "what about the kettle", "ts": 1.0})
    assert r.messages == ["ok"]
    s = llm.messages.calls[-1]["system"]
    assert OWN_CARD in s[0]["text"] and OWN_MASTER not in s[0]["text"] and OWN_LINE not in s[1]["text"]


async def test_card_on_the_owners_profile_with_no_card_falls_back_to_the_master(core):
    owner()
    send(core, "me", "card")
    static, dynamic, _ = await prompt(core, "lulu")
    assert OWN_MASTER in static and OWN_LINE not in dynamic


async def test_full_picks_the_owners_profile_on_a_character_surface(core):
    owner(OWN_CARD)
    pid = character()
    discord(core, surface={"profile": pid, "detail": "card", "examples": 0, "anchors": 0},
            friends=[{"name": "lulu", "profile": "me"}])
    send(core, "me", "full")
    static, dynamic, _ = await prompt(core, "lulu")
    assert OWN_MASTER in static and OWN_CARD not in static and OWN_LINE in dynamic and CARD not in static


# --------------------------------------------------------------------------- the voice the surface uses
async def test_the_voices_send_applies_to_a_friend_but_never_to_the_surface_itself(core):
    pid = character()
    discord(core, surface={"profile": pid, "detail": "full", "examples": 2, "anchors": 1},
            friends=[{"name": "tomfox", "profile": pid}, {"name": "lulu"}])
    static, dynamic, svc = await prompt(core)
    assert "THE-WHOLE-MASTER" in static and LINE in dynamic                 # no setting: the surface as it is
    send(core, pid, "card")
    llm = svc.llm_client
    for friend in ("tomfox", "lulu"):                                       # lulu has no profile of her own: the surface's
        await svc.generate(svc.find_friend(friend), [], {"text": "what about the kettle", "ts": 1.0})
        s = llm.messages.calls[-1]["system"]
        assert CARD in s[0]["text"] and "THE-WHOLE-MASTER" not in s[0]["text"] and LINE not in s[1]["text"]
    # the Discord surface itself (what the Voices tab previews, and any call that isn't a conversation) ignores it
    surface = core.settings.s.modules.section("discord").surface
    v = voice.resolve(surface, "", core.settings.s, "me")
    assert (v.text, v.detail, v.chosen, v.examples, v.anchors) == (MASTER + "\n\n" + ADDED + "\n", "full", "default", 2, 1)
    assert PersonasService(core)._cost("discord")["detail"] == "full"


async def test_full_on_the_voice_of_a_card_surface_retrieves_lines(core):
    pid = character()
    discord(core, surface={"profile": pid, "detail": "card", "examples": 0, "anchors": 0}, friends=[{"name": "tomfox"}])
    send(core, pid, "full")
    static, dynamic, _ = await prompt(core)
    assert "THE-WHOLE-MASTER" in static and LINE in dynamic


async def test_a_voices_setting_changes_nothing_for_another_voice(core):
    owner(OWN_CARD)
    pid = character()
    discord(core, friends=[{"name": "tomfox", "profile": pid}, {"name": "lulu"}])
    send(core, pid, "full")
    static, dynamic, svc = await prompt(core, "lulu")
    assert OWN_MASTER in static and OWN_LINE in dynamic and "THE-WHOLE-MASTER" not in static      # lulu: the owner's, as before


# --------------------------------------------------------------------------- the counts
def test_full_uses_the_surfaces_counts(core):
    pid = character()
    discord(core, surface={"profile": "me", "detail": "full", "examples": 2, "anchors": 1})
    send(core, pid, "full")
    v = voice.resolve(core.settings.s.modules.section("discord").surface, pid, core.settings.s, "me", conversation=True)
    assert (v.examples, v.anchors) == (2, 1) and v.chosen == "full"


def test_full_still_retrieves_when_the_surface_retrieves_nothing(core):
    """Otherwise the owner's profile on Full would get fewer lines than on Default (8 and 3)."""
    pid = character()
    discord(core, surface={"profile": pid, "detail": "card", "examples": 0, "anchors": 0})
    send(core, "me", "full")
    v = voice.resolve(core.settings.s.modules.section("discord").surface, "me", core.settings.s, "me", conversation=True)
    assert (v.examples, v.anchors) == (voice.FULL_EXAMPLES, voice.FULL_ANCHORS) == (8, 3)


def test_a_deleted_profile_is_answered_by_the_fallback_and_the_choice_made_for_it_goes_along(core):
    """As the row's own Detail did: the choice is about the conversation, not about who ends up answering."""
    owner(OWN_CARD)
    surface = core.settings.s.modules.section("discord").surface
    send(core, "gone", "full")
    send(core, "me", "card")                            # the fallback's own setting is for its own conversations
    v = voice.resolve(surface, "gone", core.settings.s, "me", conversation=True)
    assert v.pid == "me" and v.text == OWN_MASTER and v.chosen == "full" and (v.examples, v.anchors) == (8, 3)
    mine = voice.resolve(surface, "me", core.settings.s, "me", conversation=True)
    assert mine.text == OWN_CARD and (mine.examples, mine.anchors) == (0, 0)
    asked = voice.resolve(surface, "gone", core.settings.s, "me", "card")      # a question about a choice keeps the choice
    assert asked.pid == "me" and asked.text == OWN_CARD


def test_a_profile_with_nothing_written_is_answered_by_the_fallback_with_the_choice_made_for_it(core):
    owner(OWN_CARD)
    pid = pstore.create("Empty one")["id"]
    send(core, pid, "full")
    send(core, "me", "card")
    surface = core.settings.s.modules.section("discord").surface
    v = voice.resolve(surface, pid, core.settings.s, "me", conversation=True)
    assert v.pid == "me" and v.text == OWN_MASTER and v.chosen == "full"
    assert voice.resolve(surface, pid, core.settings.s, "me").pid == "me"                # not a conversation: its own settings


# --------------------------------------------------------------------------- groups
async def group_prompt(core, voice_send=None, **g) -> tuple[str, str]:
    discord(core, groups=[{"id": CH, "name": "book club", "mode": "everything", **g}])
    if voice_send:
        send(core, g.get("profile") or "me", voice_send)
    llm = FakeLLM(lambda kw: reply_json(["ok"]))
    svc = await make_service(core, FakeBridge(), llm)
    return await write_group(core, svc, llm)


async def write_group(core, svc, llm) -> tuple[str, str]:
    g = core.settings.s.modules.section("discord").groups[0]
    new = [{"author": "them", "name": "lulu", "text": "what about the kettle", "ts": time.time(), "id": "5"}]
    await svc.groups.write(KEY, g, list(new), new, [])
    s = llm.messages.calls[-1]["system"]
    return s[0]["text"], s[1]["text"]


async def test_a_groups_default_on_a_character_is_todays_card_with_no_lines(core):
    static, dynamic = await group_prompt(core, profile=character())
    assert CARD in static and "THE-WHOLE-MASTER" not in static and LINE not in dynamic
    assert "## Real lines" not in dynamic


async def test_a_groups_default_stays_without_lines_on_a_retrieving_surface(core):
    """A group has never retrieved anything, whatever the surface's counts say."""
    pid = character()
    discord(core, surface={"profile": pid, "detail": "full", "examples": 8, "anchors": 3})
    static, dynamic = await group_prompt(core)
    assert "THE-WHOLE-MASTER" in static and LINE not in dynamic


async def test_a_groups_card_on_a_character(core):
    static, dynamic = await group_prompt(core, "card", profile=character())
    assert CARD in static and "THE-WHOLE-MASTER" not in static and LINE not in dynamic


async def test_a_groups_full_on_a_character_sends_the_master_and_reply_lines_only(core):
    static, dynamic = await group_prompt(core, "full", profile=character())
    assert "THE-WHOLE-MASTER" in static and "ADDED-BY-HAND" in static and CARD not in static
    assert "## Real lines in this voice" in dynamic and f"ME: {LINE}" in dynamic
    assert CONTEXT not in dynamic                     # never who a line was said to, or what they said


async def test_a_groups_full_on_the_owners_profile_never_reaches_the_dms(core, monkeypatch):
    """The control: the same words do reach a DM to that friend, so this check can fail."""
    owner(OWN_CARD)
    discord(core, friends=[{"name": "lulu"}], groups=[{"id": CH, "name": "book club", "mode": "everything",
                                                       "profile": "me"}])
    send(core, "me", "full")
    llm = FakeLLM(lambda kw: reply_json(["ok"]))
    svc = await make_service(core, FakeBridge(), llm)
    await svc.generate(svc.find_friend("lulu"), [], {"text": "what about the kettle", "ts": 1.0})
    dm = llm.messages.calls[-1]["system"][1]["text"]
    assert OWN_LINE in dm and DM_SECRET in dm
    monkeypatch.setattr(svc, "_index_sync", lambda: pytest.fail("a group reply touched the owner's DM examples"))
    static, dynamic = await write_group(core, svc, llm)
    assert OWN_MASTER in static and OWN_CARD not in static
    assert OWN_LINE not in dynamic and DM_SECRET not in dynamic


async def test_a_groups_card_on_the_owners_profile(core):
    owner(OWN_CARD)
    static, dynamic = await group_prompt(core, "card", profile="me")
    assert OWN_CARD in static and OWN_MASTER not in static and OWN_LINE not in dynamic


# --------------------------------------------------------------------------- saved settings
def test_a_rows_old_detail_is_ignored_when_a_file_still_has_it():
    """The migration drops it, and a file that skipped the step (or a stale writer) must still load."""
    assert not hasattr(DiscordFriend(name="x", detail="full"), "detail")
    assert not hasattr(DiscordGroup(id=CH, detail="card"), "detail")


@pytest.mark.parametrize("bad", ["huge", "", None, 3, ["full"], "default"])
def test_an_unknown_voice_send_is_dropped_and_the_rest_kept(bad):
    from connor.config import Persona
    got = Persona(voice_send={"a": "full", "b": bad, "c": "card"}).voice_send
    assert got == {"a": "full", "c": "card"}
    assert Persona(voice_send=bad).voice_send == {}


def test_voice_sends_survive_a_reload_and_a_bad_one_keeps_the_file(tmp_path):
    path = tmp_path / "saved.json"
    path.write_text(json.dumps({"modules": {"migrated": migrate.ALL_STEPS},
                                "persona": {"voice_send": {"cook": "full", "clerk": "card", "odd": "huge"}}}), encoding="utf-8")
    st = SettingsStore(path)
    assert st.s.persona.voice_send == {"cook": "full", "clerk": "card"} and not path.with_suffix(".bad.json").exists()


def test_saying_default_for_a_voice_removes_its_entry(core):
    send(core, "cook", "full")
    assert core.settings.s.persona.voice_send == {"cook": "full"}
    send(core, "cook", "default")
    assert core.settings.s.persona.voice_send == {}


async def test_saying_default_out_loud_changes_no_prompt(core):
    """No setting against `default`, on a character and on the owner's profile."""
    owner(OWN_CARD)
    pid = character()
    discord(core, friends=[{"name": "tomfox", "profile": pid}, {"name": "lulu"}])
    a = await prompt(core), await prompt(core, "lulu")
    send(core, pid, "default")
    send(core, "me", "default")
    b = await prompt(core), await prompt(core, "lulu")
    assert [x[0] for x in a] == [x[0] for x in b]         # the anchors in the dynamic part are random


# --------------------------------------------------------------------------- what the table says
async def sends(core) -> dict:
    return await PersonasService(core).hub.handlers["personas.sends"]({}, None)


async def test_the_note_says_what_a_character_really_gets(core):
    pid = character()
    t = (await sends(core))["friend"][pid]
    surface = core.settings.s.modules.section("discord").surface
    assert t["default"]["detail"] == "card" and t["default"]["chars"] == len(CARD) and t["default"]["lines"] == 0
    assert t["card"]["chars"] == len(CARD) and t["card"]["lines"] == 0 and not t["card"]["fell_back"]
    full = voice.resolve(surface, pid, core.settings.s, "me", "full")      # what choosing full would send
    assert t["full"]["detail"] == "full" and t["full"]["chars"] == len(full.text) > len(MASTER)
    assert t["full"]["lines"] == 2 and t["full"]["line_tokens"] > 0   # only two saved, of the 11 asked for


async def test_the_note_says_a_card_was_missing(core):
    owner()
    pid = character(card="")
    t = await sends(core)
    assert t["friend"][pid]["card"]["fell_back"] and t["friend"][pid]["card"]["detail"] == "full"
    assert t["friend"][pid]["card"]["lines"] == 0
    assert t["friend"]["me"]["card"]["fell_back"] and t["friend"]["me"]["card"]["chars"] == len(OWN_MASTER)


async def test_the_note_covers_the_surfaces_own_profile_and_one_thats_gone(core):
    owner()
    discord(core, friends=[{"name": "tomfox", "profile": "gone"}])
    t = (await sends(core))["friend"]
    assert t[""]["default"]["profile"] == "me" and t[""]["default"]["lines"] == 11 and not t[""]["default"]["replaced"]
    assert t["gone"]["full"]["replaced"] and t["gone"]["full"]["profile"] == "me"


async def test_the_note_says_why_there_are_no_lines(core):
    owner()
    pid = character(lines=False)
    t = await sends(core)
    assert (t["friend"][pid]["full"]["lines"], t["friend"][pid]["full"]["why"]) == (0, "none_saved")
    assert (t["group"]["me"]["full"]["lines"], t["group"]["me"]["full"]["why"]) == (0, "dm_lines")
    assert (t["group"]["me"]["default"]["lines"], t["group"]["me"]["default"]["why"]) == (0, "")
    assert t["friend"]["me"]["full"]["lines"] == 11


async def test_the_note_on_a_group_counts_a_characters_lines_only_on_full(core):
    pid = character()
    discord(core, surface={"profile": pid, "detail": "full", "examples": 8, "anchors": 3})
    t = (await sends(core))["group"]
    assert t[pid]["default"]["lines"] == 0 and t[pid]["card"]["lines"] == 0 and t[pid]["full"]["lines"] == 2


async def test_the_note_never_calls_a_model(core):
    pid = character()
    svc = PersonasService(core)
    svc.llm_client = "must not be touched"
    assert svc.sends()["friend"][pid]["card"]["tokens"] > 0


async def test_the_note_follows_the_voices_own_setting_for_what_a_reply_gets(core):
    """sends() answers for every choice, and the reply gets the one the voice has: the same resolve."""
    pid = character()
    discord(core, friends=[{"name": "tomfox", "profile": pid}])
    t = (await sends(core))["friend"][pid]
    send(core, pid, "full")
    v = voice.resolve(core.settings.s.modules.section("discord").surface, pid, core.settings.s, "me", conversation=True)
    assert (v.detail, len(v.text), v.chosen) == (t["full"]["detail"], t["full"]["chars"], "full")
    assert (await sends(core))["friend"][pid]["full"] == t["full"]
