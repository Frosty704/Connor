"""UX chunk 3b-2: Detail moved from each friend's and group's row to the voice. The step `voices_detail`
(connor/modules/migrate.py) turns every saved row's Detail into the voice's own setting, settings.persona.voice_send.
Rows that agree give the voice that value; rows that disagree make it "full", and the log says so."""
from __future__ import annotations

import json
import logging

import pytest

from connor import paths
from connor.config import SettingsStore
from connor.modules import migrate
from connor.personas import store, voice

STEP = "voices_detail"
G1, G2 = "900000000000000011", "900000000000000012"


def load(tmp_path, raw: dict) -> tuple[SettingsStore, dict]:
    """A file from before: every other step done, this one still to run."""
    raw = {**raw, "modules": {**raw.get("modules", {}), "migrated": [s for s in migrate.ALL_STEPS if s != STEP]}}
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(raw), encoding="utf-8")
    st = SettingsStore(p)
    assert not p.with_suffix(".bad.json").exists()
    return st, json.loads(p.read_text(encoding="utf-8"))


def discord(friends=(), groups=(), surface=None, **more) -> dict:
    return {"modules": {"discord": {"friends": list(friends), "groups": list(groups),
                                    **({"surface": surface} if surface else {}), **more}}}


def messages(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records if r.name == migrate.log.name)


def test_the_step_is_registered_last_and_recorded(tmp_path):
    assert migrate.ALL_STEPS[-2:] == [STEP, "persona_example_links"]       # the example files' cleaning came after it
    st, saved = load(tmp_path, {})
    assert STEP in saved["modules"]["migrated"] and len(list(tmp_path.glob("settings.backup-*.json"))) == 1


def test_a_fresh_install_skips_it_and_has_no_sends(tmp_path):
    st = SettingsStore(tmp_path / "settings.json")
    assert STEP in st.s.modules.migrated and st.s.persona.voice_send == {} and st.s.persona.auto_compile is True


def test_rows_that_agree_give_the_voice_that_value(tmp_path):
    raw = discord(friends=[{"name": "a", "profile": "cook", "detail": "full"}, {"name": "b", "profile": "cook", "detail": "full"},
                           {"name": "c", "profile": "clerk", "detail": "card"}],
                  groups=[{"id": G1, "profile": "clerk", "detail": "card"}])
    st, saved = load(tmp_path, raw)
    assert st.s.persona.voice_send == {"cook": "full", "clerk": "card"} == saved["persona"]["voice_send"]
    disc = saved["modules"]["discord"]
    assert all("detail" not in r for r in disc["friends"] + disc["groups"])


def test_the_step_itself_takes_the_detail_out_of_every_row():
    """Loading would drop it anyway (the rows have no such field now), so this looks at the step's own result."""
    raw = discord(friends=[{"name": "a", "profile": "cook", "detail": "full"}, {"name": "b", "detail": "huge"}],
                  groups=[{"id": G1, "detail": "card"}])
    migrate.STEPS[STEP](raw)
    rows = raw["modules"]["discord"]["friends"] + raw["modules"]["discord"]["groups"]
    assert all("detail" not in r for r in rows) and raw["persona"]["voice_send"] == {"cook": "full", "me": "card"}


def test_rows_that_disagree_make_the_voice_full_and_the_log_says_so(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger=migrate.log.name)
    raw = discord(friends=[{"name": "a", "profile": "cook", "detail": "card"}, {"name": "b", "profile": "cook", "detail": "full"}],
                  groups=[{"id": G1, "profile": "cook", "detail": "card"}])
    st, saved = load(tmp_path, raw)
    assert st.s.persona.voice_send == {"cook": "full"}
    said = messages(caplog)
    assert "'cook'" in said and "card by friend 1, group 1" in said and "full by friend 2" in said


def test_rows_on_default_do_not_vote_but_the_log_names_them(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger=migrate.log.name)
    raw = discord(friends=[{"name": "a", "profile": "cook", "detail": "card"}, {"name": "b", "profile": "cook"},
                           {"name": "c", "profile": "cook", "detail": "default"}, {"name": "d", "profile": "cook", "detail": "huge"}])
    st, saved = load(tmp_path, raw)
    assert st.s.persona.voice_send == {"cook": "card"}
    said = messages(caplog)
    assert "friend 2, friend 3, friend 4 were on Default" in said


def test_a_voice_only_default_rows_use_gets_no_entry(tmp_path):
    st, saved = load(tmp_path, discord(friends=[{"name": "a", "profile": "cook"}, {"name": "b", "profile": "cook", "detail": "default"}]))
    assert st.s.persona.voice_send == {} and not saved.get("persona", {}).get("voice_send")


def test_a_row_with_no_profile_votes_for_the_discord_surfaces_voice(tmp_path):
    raw = discord(friends=[{"name": "a", "detail": "full"}, {"name": "b", "profile": "cook", "detail": "card"}],
                  surface={"profile": "clerk", "detail": "card", "examples": 0, "anchors": 0})
    st, _ = load(tmp_path, raw)
    assert st.s.persona.voice_send == {"clerk": "full", "cook": "card"}      # the surface's own Send takes no vote


def test_with_no_surface_saved_a_blank_row_belongs_to_the_owners_voice(tmp_path):
    st, _ = load(tmp_path, discord(friends=[{"name": "a", "detail": "card"}]))
    assert st.s.persona.voice_send == {"me": "card"}


def test_a_surface_takes_no_vote_and_keeps_every_setting_it_had(tmp_path):
    """The surfaces keep resolving with their own settings (the voice's Send is only for friends' and groups'
    conversations), so the step must leave them byte for byte as saved."""
    connor = {"profile": "cook", "detail": "full", "examples": 3, "anchors": 3, "strength": "light", "note": "keep it short",
              "name_mode": "adopt"}
    surface = {"profile": "clerk", "detail": "card", "examples": 0, "anchors": 0, "strength": "light", "note": "n", "name_mode": "keep"}
    st, saved = load(tmp_path, {"persona": {"connor": dict(connor)}, **discord(surface=dict(surface))})
    assert st.s.persona.voice_send == {}
    assert saved["persona"]["connor"] == connor and saved["modules"]["discord"]["surface"] == surface


def test_a_surface_on_a_voice_a_row_voted_for_still_sends_its_own_detail(tmp_path, data):
    """Friend 1 asked for the card of the voice the Connor surface uses at full. The voice's Send is "card" now, for
    friend 1; the Connor surface still sends the whole text, at its own counts."""
    pid = store.create("Harbor Cook")["id"]
    store.write_user(store.master_path(pid), "THE-MASTER")
    store.write_user(store.card_path(pid), "THE-CARD")
    raw = {"persona": {"connor": {"profile": pid, "detail": "full", "examples": 3, "anchors": 3, "name_mode": "adopt"}},
           **discord(friends=[{"name": "a", "profile": pid, "detail": "card"}])}
    st, _ = load(tmp_path, raw)
    assert st.s.persona.voice_send == {pid: "card"}
    on_connor = voice.resolve(st.s.persona.connor, settings=st.s)
    assert (on_connor.text, on_connor.detail, on_connor.examples, on_connor.anchors) == ("THE-MASTER", "full", 3, 3)
    friend = voice.resolve(st.s.modules.section("discord").surface, pid, st.s, "me", conversation=True)
    assert (friend.text, friend.detail, friend.examples) == ("THE-CARD", "card", 0)


@pytest.mark.parametrize("surface_detail", ["card", "full"])
@pytest.mark.parametrize("counts", [(0, 0), (2, 1), (11, 3)])
@pytest.mark.parametrize("send", ["card", "full"])
def test_a_voices_send_never_changes_what_a_surface_sends(tmp_path, data, surface_detail, counts, send):
    pid = store.create("Harbor Cook")["id"]
    store.write_user(store.master_path(pid), "THE-MASTER")
    store.write_user(store.card_path(pid), "THE-CARD")
    st, _ = load(tmp_path, {})
    surf = st.s.persona.connor.model_copy(update={"profile": pid, "detail": surface_detail, "examples": counts[0], "anchors": counts[1]})
    before = voice.resolve(surf, settings=st.s)
    st.update({"persona": {"voice_send": {pid: send}}})
    after = voice.resolve(surf, settings=st.s)
    assert after == before and after.chosen == "default"
    assert voice.resolve(surf, settings=st.s, conversation=True).chosen == send          # the same call, as a conversation


def test_a_surface_on_its_default_send_votes_for_nothing(tmp_path):
    raw = {"persona": {"connor": {"profile": "cook", "detail": "card"}},
           **discord(surface={"profile": "me", "detail": "full", "examples": 8, "anchors": 3})}
    st, _ = load(tmp_path, raw)
    assert st.s.persona.voice_send == {}


def test_a_card_surface_that_retrieves_lines_is_left_alone(tmp_path):
    """A voice's "card" never retrieves, so it couldn't say "the card, with example lines"."""
    raw = discord(surface={"profile": "clerk", "detail": "card", "examples": 8, "anchors": 3})
    st, saved = load(tmp_path, raw)
    assert st.s.persona.voice_send == {} and saved["modules"]["discord"]["surface"]["detail"] == "card"


def test_a_full_surface_that_retrieves_nothing_is_left_alone(tmp_path):
    """As the voice's "full" it would start retrieving lines, which that surface never did."""
    raw = {"persona": {"connor": {"profile": "cook", "detail": "full", "examples": 0, "anchors": 0}}}
    st, saved = load(tmp_path, raw)
    assert st.s.persona.voice_send == {} and saved["persona"]["connor"]["detail"] == "full"
    assert st.s.persona.connor.detail == "full"


def test_the_connor_profile_takes_no_vote(tmp_path):
    st, saved = load(tmp_path, {"persona": {"connor": {"profile": "connor", "detail": "full", "examples": 3}},
                                **discord(friends=[{"name": "a", "profile": "connor", "detail": "card"}])})
    assert st.s.persona.voice_send == {}


def test_a_row_on_the_connor_profile_says_it_changes_nothing(tmp_path, caplog):
    """Connor's own voice has no short version and no lines, so its Send can't do anything; the log says the row's choice went."""
    caplog.set_level(logging.INFO, logger=migrate.log.name)
    st, _ = load(tmp_path, discord(friends=[{"name": "a", "profile": "connor", "detail": "full"}]))
    assert st.s.persona.voice_send == {}
    said = messages(caplog)
    assert "voice 'connor'" in said and "friend 1" in said and "changes nothing" in said


def test_a_choice_already_in_the_new_place_wins(tmp_path):
    raw = {"persona": {"voice_send": {"cook": "card"}}, **discord(friends=[{"name": "a", "profile": "cook", "detail": "full"}])}
    st, _ = load(tmp_path, raw)
    assert st.s.persona.voice_send == {"cook": "card"}


@pytest.mark.parametrize("where,saved,want", [("connor", "keep", "adopt"), ("discord", "adopt", "keep")])
def test_the_name_choice_is_fixed_and_a_different_saved_one_is_said(tmp_path, caplog, where, saved, want):
    caplog.set_level(logging.INFO, logger=migrate.log.name)
    raw = {"persona": {"connor": {"name_mode": saved if where == "connor" else "adopt"}},
           **discord(surface={"name_mode": saved if where == "discord" else "keep"})}
    st, got = load(tmp_path, raw)
    assert st.s.persona.connor.name_mode == "adopt" and st.s.modules.section("discord").surface.name_mode == "keep"
    assert f"name_mode was {saved!r}" in messages(caplog) and f"{where.capitalize()} surface" in messages(caplog)


def test_the_name_choice_says_nothing_when_it_already_is_the_fixed_one(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger=migrate.log.name)
    load(tmp_path, {"persona": {"connor": {"name_mode": "adopt"}}, **discord(surface={"name_mode": "keep"})})
    assert "name_mode" not in messages(caplog)


def test_a_file_with_no_discord_at_all_loads(tmp_path):
    st, saved = load(tmp_path, {"general": {"user_name": "Sam"}})
    assert st.s.persona.voice_send == {} and not saved["persona"]["voice_send"]


def test_odd_rows_never_fail_the_file(tmp_path):
    raw = {"modules": {"discord": {"friends": ["x", None, {"name": "a", "profile": 7, "detail": ["full"]}], "groups": "no"}}}
    st, _ = load(tmp_path, raw)
    assert isinstance(st.s.persona.voice_send, dict)


# --------------------------------------------------------------------------- what a reply gets afterwards
@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "DATA", tmp_path / "data")


def test_a_friends_saved_card_still_sends_the_card_with_no_lines_after_the_move(tmp_path, data):
    """The same question put to resolve before (the row's detail) and after (the voice's setting)."""
    pid = store.create("Harbor Cook")["id"]
    store.write_user(store.master_path(pid), "THE-MASTER")
    store.write_user(store.card_path(pid), "THE-CARD")
    store.write_examples(pid, [{"context": "", "line": "sit down"}])
    raw = discord(friends=[{"name": "a", "profile": pid, "detail": "card"}],
                  surface={"profile": "me", "detail": "full", "examples": 8, "anchors": 3})
    st, _ = load(tmp_path, raw)
    surface = st.s.modules.section("discord").surface
    v = voice.resolve(surface, st.s.modules.section("discord").friends[0].profile, st.s, "me", conversation=True)
    assert (v.text, v.detail, v.examples, v.anchors) == ("THE-CARD", "card", 0, 0)
    assert st.s.persona.voice_send == {pid: "card"}


def test_the_owners_shape_keeps_what_it_sent(tmp_path, data, caplog):
    """Two friends and a group on the owner's own profile at full, others on default: the owner's profile is
    full for friends and groups, as every row asked, and a friend on Default follows it (which it did: the surface
    was full). The Connor surface's own Send is left as it was."""
    caplog.set_level(logging.INFO, logger=migrate.log.name)
    raw = {"persona": {"connor": {"profile": "cook", "detail": "full", "examples": 3, "anchors": 3, "name_mode": "adopt"}},
           **discord(friends=[{"name": "a", "profile": "me", "detail": "full"}, {"name": "b", "profile": "me", "detail": "full"},
                              {"name": "c", "profile": "", "detail": "default"}, {"name": "d", "profile": "me", "detail": "default"}],
                     groups=[{"id": G1, "profile": "me", "detail": "full", "mode": "everything"}],
                     surface={"profile": "me", "detail": "full", "examples": 8, "anchors": 3, "name_mode": "keep"})}
    st, saved = load(tmp_path, raw)
    assert st.s.persona.voice_send == {"me": "full"}
    assert saved["persona"]["connor"]["detail"] == "full" and "me is full now" in messages(caplog).replace("'", "")
