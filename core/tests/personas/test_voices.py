"""The Voices tab's core side: who uses a voice, its state, a voice's own Send setting, and the short version
made by itself after an edit (once, and not at all when the owner turned it off). Fake model; no paid call."""
from __future__ import annotations

import asyncio

import pytest
from profile_helpers import CARD, wait_compiled

from connor.personas import store, voice

LONG = "Harbor Cook grumbles about the weather and the crew. " * 80     # well over the short limit


async def new_voice(svc, master=LONG, **kw):
    res = await svc.save({"name": "Harbor Cook", "master": master, **kw})
    await wait_compiled(svc, res["id"])
    return res["id"]


def discord(core, **fields):
    core.settings.update({"modules": {"discord": fields}})


# --------------------------------------------------------------------------- used by
async def test_used_by_names_connor_discord_friends_and_groups(svc, core):
    pid = await new_voice(svc)
    discord(core, surface={"profile": pid}, friends=[{"name": "lulu", "profile": pid}, {"name": "tomfox"}],
            groups=[{"id": "900000000000000009", "name": "book club", "profile": pid}, {"id": "900000000000000008", "name": "other"}])
    core.settings.update({"persona": {"connor": {"profile": pid}}})
    assert store.used_by(pid, core.settings.s) == ["Connor", "Discord", "friend lulu", "group book club"]
    assert svc.list_all()["profiles"][-1]["used_by"] == ["Connor", "Discord", "friend lulu", "group book club"]


async def test_a_voice_a_group_uses_cannot_be_deleted(svc, core):
    pid = await new_voice(svc)
    discord(core, groups=[{"id": "900000000000000009", "name": "book club", "profile": pid}])
    with pytest.raises(ValueError, match="group book club"):
        store.delete(pid, core.settings.s)
    discord(core, groups=[])
    store.delete(pid, core.settings.s)
    assert not store.exists(pid)


# --------------------------------------------------------------------------- state
async def test_a_voice_with_no_text_needs_text_and_one_with_a_card_is_ready(svc):
    pid = (await svc.save({"name": "Empty one"}))["id"]
    assert svc._row(pid)["state"] == "needs_text"
    assert svc._row("connor")["state"] == "ready"
    pid2 = await new_voice(svc)
    assert svc._row(pid2)["state"] == "ready" and svc._row(pid2)["send"] == "default"


async def test_a_voice_being_updated_says_so_and_is_ready_again_before_the_done_event(svc, fake_llm, core):
    pid = await new_voice(svc)
    gate, started, states = asyncio.Event(), asyncio.Event(), []
    real = fake_llm.messages.create

    async def slow(**kw):
        started.set()
        await gate.wait()
        return await real(**kw)
    fake_llm.messages.create = slow
    core.hub.on_event(lambda t, d: states.append(svc._row(pid)["state"]) if (t, d.get("stage")) == ("personas.progress", "done") else None)
    await svc.save({"id": pid, "master": LONG + "Softer now."})
    await started.wait()
    assert svc._row(pid)["state"] == "updating" and svc.list_all()["profiles"][-1]["state"] == "updating"
    gate.set()
    await wait_compiled(svc, pid)
    assert svc._row(pid)["state"] == "ready" and states == ["ready"]        # the event a tab looks again on finds it ready


async def test_a_failed_update_is_out_of_date_not_updating_and_an_edited_card_is_ready(svc, fake_llm):
    pid = await new_voice(svc)
    fake_llm.messages.stop = "max_tokens"
    await svc.save({"id": pid, "master": LONG + "Changed."})
    await wait_compiled(svc, pid)
    assert svc._row(pid)["state"] == "out_of_date"
    store.write_user(store.card_path(pid), "WHO: mine")                      # a card you wrote is kept, not "out of date"
    assert svc._row(pid)["state"] == "ready" and svc._row(pid)["card_edited"]


async def test_an_explicit_update_also_shows_as_updating(svc, fake_llm):
    pid = await new_voice(svc)
    gate, started = asyncio.Event(), asyncio.Event()
    real = fake_llm.messages.create

    async def slow(**kw):
        started.set()
        await gate.wait()
        return await real(**kw)
    fake_llm.messages.create = slow
    task = asyncio.create_task(svc.compile(pid))
    await started.wait()
    assert svc._row(pid)["state"] == "updating"
    gate.set()
    res = await task
    assert res["row"]["state"] == "ready"


# --------------------------------------------------------------------------- the short version by itself
async def test_an_edit_makes_the_short_version_by_itself_once(svc, fake_llm, core):
    pid = await new_voice(svc)
    n = len(fake_llm.messages.calls)
    res = await svc.save({"id": pid, "master": LONG + "One more thing."})
    await wait_compiled(svc, pid)
    assert res["recompiling"] is True and len(fake_llm.messages.calls) == n + 1 and not store.stale(pid)


async def test_turned_off_an_edit_makes_no_call_and_the_voice_is_out_of_date(svc, fake_llm, core):
    pid = await new_voice(svc)
    core.settings.update({"persona": {"auto_compile": False}})
    n = len(fake_llm.messages.calls)
    res = await svc.save({"id": pid, "master": LONG + "One more thing."})
    assert res["recompiling"] is False and len(fake_llm.messages.calls) == n
    assert res["row"]["state"] == "out_of_date" and store.stale(pid)
    again = await svc.compile(pid)                                           # Update, by hand, still works
    assert again["ok"] and len(fake_llm.messages.calls) == n + 1 and not store.stale(pid)


async def test_a_save_that_says_compile_does_it_even_when_it_is_off(svc, fake_llm, core):
    core.settings.update({"persona": {"auto_compile": False}})
    pid = (await svc.save({"name": "Harbor Cook", "master": LONG, "compile": True}))["id"]
    await wait_compiled(svc, pid)
    assert len(fake_llm.messages.calls) == 1 and store.card_text(pid).strip() == CARD


async def test_the_voice_a_new_one_from_text_gets_a_card_once(svc, fake_llm):
    res = await svc.save({"name": "Harbor Cook", "master": LONG})
    await wait_compiled(svc, res["id"])
    assert res["recompiling"] is True and len(fake_llm.messages.calls) == 1


async def test_a_newer_save_replaces_a_compile_that_is_still_running(svc, fake_llm):
    pid = await new_voice(svc)
    gate, started = asyncio.Event(), asyncio.Event()
    real = fake_llm.messages.create

    async def slow(**kw):
        started.set()
        await gate.wait()
        return await real(**kw)
    fake_llm.messages.create = slow
    await svc.save({"id": pid, "master": LONG + "First draft."})
    first = svc._tasks[pid]
    await started.wait()
    await svc.save({"id": pid, "master": LONG + "Second draft."})
    second = svc._tasks[pid]
    gate.set()
    await wait_compiled(svc, pid)
    await asyncio.gather(first, return_exceptions=True)
    assert first.cancelled() and not second.cancelled() and second is not first
    assert not store.stale(pid) and store.load_meta(pid)["card"]["master_sha"] == store.sha(store.master_text(pid))
    assert "Second draft." in store.master_text(pid)


async def test_the_card_you_wrote_is_still_kept_by_an_automatic_update(svc, fake_llm):
    pid = await new_voice(svc)
    store.write_user(store.card_path(pid), "WHO: mine")
    n = len(fake_llm.messages.calls)
    res = await svc.save({"id": pid, "master": LONG + "New line."})
    assert res["card_kept"] is True and res["recompiling"] is False and len(fake_llm.messages.calls) == n


# --------------------------------------------------------------------------- deleting while it is being made
def slow_model(fake_llm):
    """The model call waits for `gate`; `started` says it has begun."""
    gate, started = asyncio.Event(), asyncio.Event()
    real = fake_llm.messages.create

    async def slow(**kw):
        started.set()
        await gate.wait()
        return await real(**kw)
    fake_llm.messages.create = slow
    return gate, started


async def delete(core, pid):
    return await core.hub.handlers["personas.delete"]({"id": pid}, None)


async def test_deleting_a_voice_whose_update_is_running_leaves_nothing_behind(svc, fake_llm, core):
    pid = await new_voice(svc)
    gate, started = slow_model(fake_llm)
    await svc.save({"id": pid, "master": LONG + "Edited."})              # starts the automatic update
    await started.wait()
    assert svc._row(pid)["state"] == "updating"
    task = svc._tasks[pid]
    assert (await delete(core, pid))["ok"]
    gate.set()
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0.05)
    assert task.cancelled() and not store.profile_dir(pid).exists() and pid not in store.list_ids()
    assert pid not in svc._tasks and pid not in svc._pending and pid not in svc._compiling


async def test_deleting_a_voice_whose_update_has_not_begun_makes_no_call(svc, fake_llm, core):
    pid = await new_voice(svc)
    n = len(fake_llm.messages.calls)
    await svc.save({"id": pid, "master": LONG + "Edited."})              # the update is waiting to begin
    assert svc._row(pid)["state"] == "updating" and pid in svc._pending
    assert (await delete(core, pid))["ok"]
    await asyncio.sleep(0.05)
    assert len(fake_llm.messages.calls) == n and not store.profile_dir(pid).exists() and pid not in store.list_ids()
    assert pid not in svc._tasks and pid not in svc._pending and pid not in svc._compiling


async def test_deleting_a_voice_whose_update_was_asked_for_by_hand_is_not_undone_either(svc, fake_llm, core):
    """Update in Details isn't a task the service holds, so only the check before writing can stop it."""
    pid = await new_voice(svc)
    gate, started = slow_model(fake_llm)
    update = asyncio.create_task(svc.compile(pid, True))
    await started.wait()
    assert (await delete(core, pid))["ok"]
    gate.set()
    res = await update
    assert res["ok"] is False and res["gone"] is True and "deleted" in res["error"]
    assert not store.profile_dir(pid).exists() and pid not in store.list_ids() and pid not in svc._compiling


async def test_deleting_a_voice_that_stays_keeps_its_update_going(svc, fake_llm, core):
    pid = await new_voice(svc)
    core.settings.update({"persona": {"connor": {"profile": pid}}})      # in use: the delete is refused
    gate, started = slow_model(fake_llm)
    await svc.save({"id": pid, "master": LONG + "Edited."})
    await started.wait()
    with pytest.raises(ValueError, match="In use by Connor"):
        await delete(core, pid)
    gate.set()
    await wait_compiled(svc, pid)
    assert store.exists(pid) and not store.stale(pid) and svc._row(pid)["state"] == "ready"


# --------------------------------------------------------------------------- the voice's own Send
async def test_deleting_a_voice_forgets_its_send_setting(svc, core):
    pid = await new_voice(svc)
    core.settings.update({"persona": {"voice_send": {pid: "full"}}})
    assert (await core.hub.handlers["personas.delete"]({"id": pid}, None))["ok"]
    assert core.settings.s.persona.voice_send == {}
    again = await new_voice(svc)
    assert again == pid and svc._row(again)["send"] == "default"             # a new voice under the same id starts clean


async def test_a_voices_send_is_in_its_row(svc, core):
    pid = await new_voice(svc)
    core.settings.update({"persona": {"voice_send": {pid: "card"}}})
    assert svc._row(pid)["send"] == "card" and svc._row("me")["send"] == "default"


def test_resolve_reads_the_voices_send_and_a_question_overrides_it(core):
    pid = store.create("Harbor Cook")["id"]
    store.write_user(store.master_path(pid), "THE-MASTER")
    store.write_user(store.card_path(pid), "THE-CARD")
    surface = core.settings.s.persona.connor.model_copy(update={"profile": pid, "detail": "full", "examples": 2})
    assert voice.resolve(surface, "", core.settings.s, conversation=True).text == "THE-MASTER"   # no setting: the surface's own Send
    core.settings.update({"persona": {"voice_send": {pid: "card"}}})
    v = voice.resolve(surface, "", core.settings.s, conversation=True)                       # a friend's or group's conversation
    assert (v.text, v.detail, v.chosen, v.examples) == ("THE-CARD", "card", "card", 0)
    on_the_surface = voice.resolve(surface, "", core.settings.s)                              # a surface: its own settings only
    assert (on_the_surface.text, on_the_surface.detail, on_the_surface.chosen, on_the_surface.examples) == ("THE-MASTER", "full", "default", 2)
    asked = voice.resolve(surface, "", core.settings.s, "connor", "full")
    assert (asked.text, asked.chosen) == ("THE-MASTER", "full")
    assert voice.resolve(surface, "", None, conversation=True).text == "THE-MASTER"           # no settings, no setting


# --------------------------------------------------------------------------- one text box for the master and its additions
async def test_the_one_box_shows_the_master_and_its_additions_and_saves_them_back_apart(svc):
    pid = (await svc.save({"name": "Harbor Cook", "master": "THE-MASTER line.", "additions": "ADDED by hand.", "compile": False}))["id"]
    got = svc.get(pid)
    assert got["text"] == store.with_additions("THE-MASTER line.", "ADDED by hand.") == "THE-MASTER line.\n\nADDED by hand.\n"
    await svc.save({"id": pid, "text": got["text"].replace("THE-MASTER", "A NEW master"), "compile": False})
    assert store.read_text(store.master_path(pid)).startswith("A NEW master line.")
    assert store.read_text(store.additions_path(pid)) == "ADDED by hand."


async def test_saving_the_box_untouched_rewrites_neither_file(svc):
    pid = (await svc.save({"name": "Harbor Cook", "master": "THE-MASTER line.\n", "additions": "ADDED by hand.", "compile": False}))["id"]
    before = (store.master_path(pid).read_bytes(), store.additions_path(pid).read_bytes())
    await svc.save({"id": pid, "text": svc.get(pid)["text"], "compile": False})
    assert (store.master_path(pid).read_bytes(), store.additions_path(pid).read_bytes()) == before


async def test_an_edit_in_the_additions_part_makes_the_whole_box_the_master(svc):
    pid = (await svc.save({"name": "Harbor Cook", "master": "THE-MASTER line.", "additions": "ADDED by hand.", "compile": False}))["id"]
    await svc.save({"id": pid, "text": "THE-MASTER line.\n\nADDED by hand, then changed.", "compile": False})
    assert "then changed" in store.read_text(store.master_path(pid)) and store.read_text(store.additions_path(pid)) == ""
    assert store.master_text(pid).count("ADDED") == 1                       # never sent twice


async def test_a_voice_with_no_additions_is_the_box_as_it_is(svc):
    pid = (await svc.save({"name": "Harbor Cook", "master": "One.", "compile": False}))["id"]
    await svc.save({"id": pid, "text": "Two.\n\nThree.", "compile": False})
    assert store.read_text(store.master_path(pid)).strip() == "Two.\n\nThree." and svc.get(pid)["text"].strip() == "Two.\n\nThree."


async def test_connors_own_voice_is_its_one_box_too(svc, core):
    assert svc.get("connor")["text"] == core.settings.s.general.persona
    await svc.save({"id": "connor", "text": "Plain and quick."})
    assert core.settings.s.general.persona == "Plain and quick." and svc.get("connor")["text"] == "Plain and quick."
