import pytest

from connor.hub import hub
from connor.tools.info import memory

from .conftest import call, text_of

pytestmark = pytest.mark.asyncio


async def test_memories_roundtrip(core):
    assert await memory.memory_prompt_snippet() == ""
    assert text_of(await call(core, "remember", fact="User's dog is named Biscuit", category="Person")) == "Remembered (#1)."
    assert "Already" in text_of(await call(core, "remember", fact="user's dog is named biscuit"))
    await call(core, "remember", fact="Prefers oat milk in coffee", category="preference")
    await call(core, "remember", fact="Works night shifts at the hospital")
    r = await call(core, "recall", query="what's my dog called")
    assert text_of(r).splitlines()[0] == "#1 User's dog is named Biscuit (person)"
    assert core.hub.cards[-1][0] == "list"
    r = await call(core, "recall")
    assert len(text_of(r).splitlines()) == 3
    snip = await memory.memory_prompt_snippet()
    assert snip.splitlines()[0] == "- #3 Works night shifts at the hospital" and "- #2 Prefers oat milk in coffee [preference]" in snip
    r = await call(core, "forget", query="coffee milk")
    assert "Deleted memory #2" in text_of(r)
    r = await call(core, "forget", id=99)
    assert r.is_error
    r = await call(core, "forget", query="zebra")
    assert r.is_error


async def test_forget_ambiguous(core):
    await call(core, "remember", fact="Sister Anna lives in Berlin")
    await call(core, "remember", fact="Brother Tom lives in Berlin")
    r = await call(core, "forget", query="Berlin")
    assert r.is_error and "#1" in text_of(r) and "#2" in text_of(r)
    r = await call(core, "forget", query="Berlin", all=True)
    assert "#1" in text_of(r) and "#2" in text_of(r)
    assert await memory.memory_prompt_snippet() == ""


async def test_notes(core):
    await call(core, "add_note", text="Parked on level 3, spot C12", title="Parking")
    await call(core, "add_note", text="Gift idea: lego set for Sam")
    r = await call(core, "list_notes", query="parking")
    assert "Parking: Parked on level 3" in text_of(r) and "lego" not in text_of(r)
    r = await call(core, "delete_note", query="lego gift")
    assert "Deleted note #2" in text_of(r)
    assert "#1" in text_of(await call(core, "list_notes"))


async def test_todos(core):
    await call(core, "add_todo", text="Buy batteries for the controllers", due="Friday")
    await call(core, "add_todo", text="Call the dentist")
    r = await call(core, "list_todos")
    assert "#1 [ ] Buy batteries for the controllers (due Friday)" in text_of(r)
    r = await call(core, "complete_todo", query="dentist")
    assert "Done: #2" in text_of(r) and "1 open" in text_of(r)
    assert "dentist" not in text_of(await call(core, "list_todos"))
    assert "[x] Call the dentist" in text_of(await call(core, "list_todos", include_done=True))
    r = await call(core, "complete_todo", id=1, remove=True)
    assert "Deleted to-do #1" in text_of(r)


async def test_hub_commands(core):
    await call(core, "remember", fact="Likes jazz")
    await call(core, "add_note", text="n1")
    await call(core, "add_todo", text="t1")
    res = await hub.handlers["memory.list"]({}, None)
    assert {i["kind"] for i in res["items"]} == {"memory", "note", "todo"}
    res = await hub.handlers["memory.list"]({"kind": "todo"}, None)
    assert res["items"][0]["done"] is False and res["items"][0]["text"] == "t1"
    assert (await hub.handlers["memory.delete"]({"id": 1, "kind": "note"}, None)) == {"ok": True}
    assert (await hub.handlers["memory.delete"]({"id": 1}, None)) == {"ok": True}
    assert len((await hub.handlers["memory.list"]({}, None))["items"]) == 1


# ---------------------------------------------------------------- remember things on its own (the in-turn half)
async def test_the_remember_tool_and_prompt_say_to_save_on_its_own():
    from connor.agent import prompts
    from connor.config import Settings
    from connor.tools import registry
    desc = registry.tools["remember"].description
    for phrase in ("without being asked", "preferences and dislikes", "people and pets", "ongoing projects",
                   "routines and plans with dates", "corrections", "password", "one-off", "replaces", "third-person",
                   "only if saving on its own is on", "see the Memory rule"):
        assert phrase in desc, phrase
    assert "asked" in registry.tools["remember"].params["properties"] and "replaces" in registry.tools["remember"].params["properties"]
    on = Settings()
    assert on.general.remember_on_its_own is True                       # the default
    text = prompts.build_system(on, None, "")[0]["text"]
    for phrase in ("without being asked", "preferences and dislikes", "people and pets", "corrections", "replaces=id",
                   "password, key or token", "other people said in private", "third-person",
                   "Already remembered", "do nothing", "Changed: replace it"):
        assert phrase in text, phrase
    off = Settings()
    off.general.remember_on_its_own = False
    text = prompts.build_system(off, None, "")[0]["text"]
    assert "without being asked" not in text and "Do not save anything else on your own" in text


async def test_remember_replaces_a_fact_instead_of_adding_a_second(core):
    await call(core, "remember", fact="The user's dog is named Biscuit", asked=True)
    r = await call(core, "remember", fact="The user's dog Biscuit is now a year old", replaces=1)
    assert text_of(r) == "Updated (#1)."
    rows = (await hub.handlers["memory.list"]({"kind": "memory"}, None))["items"]
    assert [(i["id"], i["text"]) for i in rows] == [(1, "The user's dog Biscuit is now a year old")]
    r = await call(core, "remember", fact="Anything", replaces=99)
    assert r.is_error and "No memory #99" in text_of(r)


async def test_a_near_duplicate_is_not_added_and_points_at_replaces(core):
    await call(core, "remember", fact="Prefers oat milk in coffee")
    for again in ("prefers OAT milk in coffee!", "Prefers oat milk"):
        r = await call(core, "remember", fact=again)
        assert "Already remembered (#1" in text_of(r)
    assert "replaces=1" in text_of(await call(core, "remember", fact="Prefers oat milk"))
    await call(core, "remember", fact="Sister Anna lives in Berlin")
    await call(core, "remember", fact="Brother Tom lives in Berlin")          # shares words, still a different fact
    assert len((await hub.handlers["memory.list"]({}, None))["items"]) == 3


async def test_secret_shaped_facts_are_not_kept(core):
    for fact in ("The user's wifi password is hunter2horse", "The API key is sk-ant-api03-abcdefghijklmnop12345",
                 "The card number is 4111 1111 1111 1111", "token: ghp_abcdefghijklmnopqrstuvwxyz0123456789",
                 "-----BEGIN RSA PRIVATE KEY----- MIIE", "The user's PIN is 4821"):
        r = await call(core, "remember", fact=fact)
        assert r.is_error and "not kept" in text_of(r), fact
    assert (await hub.handlers["memory.list"]({}, None))["items"] == []
    r = await call(core, "remember", fact="The user dislikes changing passwords every month")
    assert not r.is_error                                  # the word alone is a preference, not a secret


async def test_who_saved_it_is_kept_and_listed(core):
    await call(core, "remember", fact="Likes jazz in the evening", asked=True)
    await call(core, "remember", fact="Dislikes loud notification sounds")
    items = {i["id"]: i for i in (await hub.handlers["memory.list"]({"kind": "memory"}, None))["items"]}
    assert (items[1]["source"], items[2]["source"]) == ("asked", "auto")
    saved = core.hub.emitted("memory.saved")              # only what Connor decided itself is announced
    assert [(d["id"], d["source"], d["updated"]) for d in saved] == [(2, "auto", False)]
    assert saved[0]["fact"] == "Dislikes loud notification sounds"


async def test_undo_deletes_an_added_fact_and_restores_a_changed_one(core):
    await call(core, "remember", fact="Likes jazz in the evening", asked=True)
    await call(core, "remember", fact="Dislikes loud notification sounds")             # #2, saved by Connor
    assert (await hub.handlers["memory.undo"]({"id": 2}, None))["ok"] is True
    ids = [i["id"] for i in (await hub.handlers["memory.list"]({"kind": "memory"}, None))["items"]]
    assert ids == [1]
    again = await hub.handlers["memory.undo"]({"id": 2}, None)
    assert again["ok"] is False and "Too late" in again["error"]                      # once only
    await call(core, "remember", fact="Likes jazz and blues in the evening", replaces=1)
    assert (await hub.handlers["memory.undo"]({"id": 1}, None)) == {"ok": True, "restored": True}
    item = (await hub.handlers["memory.list"]({"kind": "memory"}, None))["items"][0]
    assert (item["text"], item["source"]) == ("Likes jazz in the evening", "asked")   # words and who saved it, as they were


async def test_with_saving_on_its_own_off_remember_saves_only_what_was_asked(core):
    core.settings.s.general.remember_on_its_own = False
    for kw in ({}, {"replaces": 1}):
        r = await call(core, "remember", fact="Dislikes loud notification sounds", **kw)
        assert r.is_error and "Saving on its own is off" in text_of(r) and "asked=true" in text_of(r)
    assert (await hub.handlers["memory.list"]({"kind": "memory"}, None))["items"] == []     # no row
    assert core.hub.emitted("memory.saved") == []                                          # no toast
    r = await call(core, "remember", fact="Likes jazz in the evening", asked=True)
    assert not r.is_error and text_of(r) == "Remembered (#1)."
    rows = (await hub.handlers["memory.list"]({"kind": "memory"}, None))["items"]
    assert [(i["text"], i["source"]) for i in rows] == [("Likes jazz in the evening", "asked")]
    assert core.hub.emitted("memory.saved") == []                                          # asked: never announced
    r = await call(core, "remember", fact="Likes jazz and blues in the evening", replaces=1)      # on its own: refused
    assert r.is_error
    assert (await hub.handlers["memory.list"]({"kind": "memory"}, None))["items"][0]["text"] == "Likes jazz in the evening"
    core.settings.s.general.remember_on_its_own = True
    assert not (await call(core, "remember", fact="Dislikes loud notification sounds")).is_error
    assert len(core.hub.emitted("memory.saved")) == 1


async def test_a_database_from_before_the_source_column_gets_it(core):
    from connor.db import db
    db.execute_sync("CREATE TABLE info_memories(id INTEGER PRIMARY KEY, fact TEXT NOT NULL, category TEXT, ts REAL NOT NULL)")
    db.execute_sync("INSERT INTO info_memories(fact, ts) VALUES('Has an old fact', 1.0)")
    memory._schema_for = None
    items = (await hub.handlers["memory.list"]({"kind": "memory"}, None))["items"]
    assert [(i["text"], i["source"]) for i in items] == [("Has an old fact", None)]
    assert text_of(await call(core, "remember", fact="Has a new fact too")) == "Remembered (#2)."


async def test_near_duplicate_rules():
    nd = memory.near_duplicate
    assert nd("The user's dog is named Biscuit", "user's dog is named biscuit.")
    assert nd("Prefers oat milk in coffee", "Prefers oat milk")
    assert not nd("The user's dog is named Biscuit", "The user's cat is named Biscuit")
    assert not nd("Sister Anna lives in Berlin", "Brother Tom lives in Berlin")
    assert not nd("Likes jazz", "Likes jazz and blues and funk")
