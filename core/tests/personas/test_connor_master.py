"""general.persona is the Connor profile's master. Its editor moved from the General tab to the
Personas tab; the text didn't move at all, so what the model is sent can't have changed. The old box
wrote the setting as typed, so the new path has to as well: none of a character's handling (quote
lists moved to Examples, {{char}} filled in) may touch it."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS

import pytest

import prompt_snapshot as snap
from connor.agent.prompts import build_system
from connor.config import SettingsStore
from connor.hub import Hub
from connor.personas import store
from connor.personas.service import PersonasService


# what a persona box may really hold: everything here would change on a character's save path
AWKWARD = ('  Dry, warm, "concise"; {{char}} talks to {{user}}.  \n'
           '\n'
           '- "First quoted line here"\n'
           '- "Second quoted line here"\n'
           '- "Third quoted line here"\n'
           '# Not a heading\n'
           '<voice>not a tag</voice>\n'
           'Ends with spaces and a line break.   \n')


def service(root) -> tuple[PersonasService, SettingsStore]:
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    settings = SettingsStore(root / "settings.json")
    core = NS(hub=hub, settings=settings, services={}, http=None, port=0, token="t")
    hub.core = core
    return PersonasService(core), settings


def set_persona(root, text: str) -> None:
    p = root / "settings.json"
    raw = json.loads(p.read_text(encoding="utf-8"))
    raw["general"]["persona"] = text
    p.write_text(json.dumps(raw), encoding="utf-8")


def golden() -> dict:
    return json.loads(snap.GOLDEN.read_text(encoding="utf-8"))


async def test_the_connor_profile_shows_the_saved_text_and_saving_it_changes_no_prompt(tmp_path):
    snap.write_install(tmp_path)
    before = await snap.snapshot(tmp_path)
    svc, settings = service(tmp_path)
    text = svc.get(store.CONNOR)["master"]
    assert text == snap.RAW_SETTINGS["general"]["persona"]
    await svc.save({"id": store.CONNOR, "master": text})
    assert settings.s.general.persona == text
    assert await snap.snapshot(tmp_path) == before == golden()


async def test_an_awkward_persona_survives_byte_for_byte(tmp_path):
    snap.write_install(tmp_path)
    set_persona(tmp_path, AWKWARD)
    svc, settings = service(tmp_path)
    prompt = build_system(settings.s, None, "Likes tea.", [])
    before = await snap.snapshot(tmp_path)
    got = svc.get(store.CONNOR)["master"]
    assert got == AWKWARD
    await svc.save({"id": store.CONNOR, "master": got})
    assert settings.s.general.persona == AWKWARD
    assert json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))["general"]["persona"] == AWKWARD
    assert build_system(settings.s, None, "Likes tea.", []) == prompt
    assert await snap.snapshot(tmp_path) == before
    assert store.list_ids() == ["connor", "me"]               # no profile of its own, no examples file


async def test_the_prompt_really_follows_the_profile(tmp_path):
    """So the tests above would notice: a different text gives a different prompt."""
    snap.write_install(tmp_path)
    before = await snap.snapshot(tmp_path)
    svc, _ = service(tmp_path)
    await svc.save({"id": store.CONNOR, "master": "Plain and quick."})
    after = await snap.snapshot(tmp_path)
    assert after != before
    assert "Plain and quick." in json.dumps(after["connor"])


async def test_an_empty_box_is_refused_and_the_text_stays(tmp_path):
    snap.write_install(tmp_path)
    svc, settings = service(tmp_path)
    with pytest.raises(ValueError):
        await svc.save({"id": store.CONNOR, "master": "   \n"})
    assert settings.s.general.persona == snap.RAW_SETTINGS["general"]["persona"]


async def test_the_names_are_not_part_of_the_profile(tmp_path):
    """They stay in General: the wake word and every label read them."""
    snap.write_install(tmp_path)
    svc, settings = service(tmp_path)
    await svc.save({"id": store.CONNOR, "master": "New."})
    assert (settings.s.general.user_name, settings.s.general.assistant_name) == ("Dana", "Connor")
