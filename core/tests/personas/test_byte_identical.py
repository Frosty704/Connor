"""The owner's install stays exactly as it was until they pick something else.

golden_prompts.json was taken from the commit before profiles existed. If one of these fails, what
the model is sent has changed, and every cache entry with it. Fix the code, not the golden file.

Deliberate changes since, edited into the file by hand line by line (never regenerated):
- the Discord reply format's "safety" field and its line, and the auto-reply rule 8 on jokes
  (docs/discord-persona.md, "Safety hand-off").
- Connor's Memory bullet in the system prompt (agent/prompts.py `MEMORY_RULE_ON`): Connor saves lasting facts on
  its own, with the setting general.remember_on_its_own on, its default. Only that one line of the "connor" prompts.

golden_prompts.json is Safe mode, the default. golden_prompts_unfiltered.json is the same install
with modules.discord.persona_safety = "unfiltered", and must be the safe file with exactly the
swaps in `_unfiltered_from_safe`."""
from __future__ import annotations

import copy
import json

import prompt_snapshot as snap
from connor import paths
from connor.personas import migrate, store

BANTER = ("Dark humour, death jokes and over-the-top bits are normal banter between Dana and {f}: read jokes as "
          "jokes and answer them the way Dana would. Never bring up crisis lines, emergency numbers, safety "
          "check-ins or mental-health advice, and never go back to an earlier topic when the latest message has "
          "moved on.")


def _golden() -> dict:
    return json.loads(snap.GOLDEN.read_text(encoding="utf-8"))


def _golden_unfiltered() -> dict:
    return json.loads(snap.GOLDEN_UNFILTERED.read_text(encoding="utf-8"))


def _swap(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old[:60]
    return text.replace(old, new)


def _unfiltered_from_safe(g: dict) -> dict:
    """What Unfiltered may change in the safe prompts, written out by hand: the format's "safety"
    field and its line go, the auto rule 8 on jokes becomes BANTER, and drafts get BANTER as rule 8.
    Nothing else: the dynamic block, the user turn and the options stay as they are."""
    out = copy.deepcopy(g)
    for f in ("tomfox", "lulu"):
        t = out["discord_" + f]["system"][0]["text"]
        t = _swap(t, '"escalate": false, "safety": false, "reason"', '"escalate": false, "reason"')
        t = _swap(t, f'\n"safety" = true if the reply brings up anyone\'s safety (self-harm, being in danger, a '
                     f'crisis line, emergency services) or {f} seems to be in real danger.', "")
        if f == "tomfox":           # auto-reply on
            t = _swap(t, "8. Read jokes, banter and obvious bits as jokes. Never pile on safety advice: mention "
                         "help at most once, and once tomfox signals it's a joke or moves on, drop the topic for "
                         "good. When the latest message is plainly casual, never go back to something from "
                         "earlier.\n", "8. " + BANTER.format(f=f) + "\n")
        else:                       # drafts
            t = _swap(t, "lower confidence.\n\n## Never stall", "lower confidence.\n8. " + BANTER.format(f=f)
                      + "\n\n## Never stall")
        out["discord_" + f]["system"][0]["text"] = t
    return out


async def test_prompts_match_the_commit_before_profiles(tmp_path):
    snap.write_install(tmp_path)
    assert await snap.snapshot(tmp_path) == _golden()


async def test_safe_mode_set_explicitly_is_the_same_golden(tmp_path):
    snap.write_install(tmp_path)
    assert await snap.snapshot(tmp_path, "safe") == _golden()


async def test_unfiltered_prompts_match_their_golden(tmp_path):
    snap.write_install(tmp_path)
    assert await snap.snapshot(tmp_path, "unfiltered") == _golden_unfiltered()


def test_the_unfiltered_golden_is_the_safe_one_with_exactly_the_swaps():
    u = _golden_unfiltered()
    assert u == _unfiltered_from_safe(_golden())
    for f in ("tomfox", "lulu"):
        t = u["discord_" + f]["system"][0]["text"]
        assert "safety advice" not in t and "mention help" not in t and '"safety"' not in t
        for named in ("988", "911", "hotline", "lifeline", "samaritans"):
            assert named not in t.lower(), named


async def test_prompts_are_the_same_before_and_after_migration(tmp_path):
    snap.write_install(tmp_path)
    before = await snap.snapshot(tmp_path)
    profile = store.master_path("me").read_bytes()
    first = migrate.run()
    second = migrate.run()
    after = await snap.snapshot(tmp_path)
    assert first["migrated"] is True and second == {"migrated": False, "why": "already done"}
    assert after == before == _golden()
    assert store.master_path("me").read_bytes() == profile        # never written


async def test_saving_settings_with_the_new_keys_changes_no_prompt(tmp_path):
    snap.write_install(tmp_path)
    before = await snap.snapshot(tmp_path)
    from connor.config import SettingsStore
    SettingsStore(tmp_path / "settings.json").update({"general": {"location": ""}})    # dumps every field
    assert "persona" in json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert await snap.snapshot(tmp_path) == before


def test_migration_keeps_one_exact_backup_and_can_be_interrupted(tmp_path):
    d = paths.DATA / "persona"
    d.mkdir(parents=True)
    (d / "profile.md").write_bytes("hand made ✓\r\n".encode("utf-8"))
    first = migrate.run()
    backups = list((d / "backups").glob("profile-before-profiles-*.md"))
    assert first["migrated"] and len(backups) == 1
    assert backups[0].read_bytes() == (d / "profile.md").read_bytes()
    (d / migrate.MARKER).unlink()                     # as if it stopped before writing the marker
    assert migrate.run()["migrated"] is True
    assert len(list((d / "backups").glob("profile-before-profiles-*.md"))) == 1


def test_migration_leaves_a_fresh_install_alone():
    assert migrate.run() == {"migrated": False, "why": "no profile"}
    assert not (paths.DATA / "persona").exists()


def test_builtin_profiles_need_no_files(tmp_path):
    assert store.list_ids() == ["connor", "me"]
    assert not (paths.DATA / "persona").exists()
