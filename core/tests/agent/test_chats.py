"""Chats: deleting messages (and what the model is sent), New chat, Archived, Continue, Delete this chat,
and the one-time chat_id column (agent/chats.py). No model calls: the client is a scripted fake."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace as NS

import pytest

from connor import db as dbmod
from connor.agent import chats, history
from connor.agent import service as agent_mod
from test_agent import _tool, core, make_agent, text_block  # noqa: F401


def say(text, delay=0.0):
    return {"text": [text], "content": [text_block(text)], "stop_reason": "end_turn", "delay": delay}


async def talk(a, text):
    turn = await a.submit(text)
    await a._task
    return turn


def cmd(core, name, data=None):
    return core.hub.handlers[name](data or {}, None)


def rows(where="1=1"):
    return dbmod.db.query_sync(f"SELECT id, turn_id, role, text, chat_id, conv FROM chat_log WHERE {where} ORDER BY id")


def texts(messages):
    """Every text the model is sent in a request."""
    out = []
    for m in messages:
        c = m["content"]
        out += [c] if isinstance(c, str) else [b.get("text", "") for b in c if isinstance(b, dict)]
    return " ".join(out)


def current():
    return chats.current_id()


async def two_turns(core):
    a = await make_agent(core, [say("Canberra."), say("Nine."), say("Blue."), say("Green."), say("Red.")])
    t1 = await talk(a, "capital of Australia?")
    t2 = await talk(a, "how many planets?")
    return a, t1, t2


# --------------------------------------------------------------------------- the chat_id column
async def test_a_turn_joins_the_current_chat_and_there_is_one_current_chat(core):
    a = await make_agent(core, [say("Hi.")])
    await talk(a, "hello")
    cur = current()
    assert {r["chat_id"] for r in rows()} == {cur}
    assert dbmod.db.query_sync("SELECT COUNT(*) AS n FROM chats WHERE archived IS NULL")[0]["n"] == 1


async def test_the_migration_gives_old_rows_the_current_chat_changes_nothing_else_and_runs_once(core):
    dbmod.db.ensure_schema("CREATE TABLE chat_log(id INTEGER PRIMARY KEY AUTOINCREMENT, turn_id TEXT, role TEXT, "
                           "text TEXT, meta TEXT, ts REAL, conv TEXT DEFAULT 'general');")
    for i, (role, conv) in enumerate([("user", "general"), ("assistant", "general"), ("card", "discord:lulu")]):
        dbmod.db.execute_sync("INSERT INTO chat_log(turn_id, role, text, meta, ts, conv) VALUES(?,?,?,?,?,?)",
                              (f"t{i}", role, f"line {i}", json.dumps({"k": i}), 10.0 + i, conv))
    before = dbmod.db.query_sync("SELECT id, turn_id, role, text, meta, ts, conv FROM chat_log ORDER BY id")
    chats._ready_conn = None
    chats.ensure()
    cur = current()
    got = dbmod.db.query_sync("SELECT id, turn_id, role, text, meta, ts, conv, chat_id FROM chat_log ORDER BY id")
    assert [{k: v for k, v in r.items() if k != "chat_id"} for r in got] == before         # no other column moved
    assert [r["chat_id"] for r in got] == [cur, cur, None]                                  # Discord's row is no chat's
    again = dbmod.db.query_sync("SELECT * FROM chat_log ORDER BY id")
    chats._ready_conn = None
    chats.ensure()
    chats.migrate()
    assert dbmod.db.query_sync("SELECT * FROM chat_log ORDER BY id") == again
    assert dbmod.db.query_sync("SELECT COUNT(*) AS n FROM chats")[0]["n"] == 1 and current() == cur


async def test_history_shows_only_the_current_chat_and_a_row_with_no_chat_yet_counts_as_current(core):
    a = await make_agent(core, [say("Canberra.")])
    await talk(a, "capital of Australia?")
    dbmod.db.execute_sync("INSERT INTO chat_log(turn_id, role, text, meta, ts, conv) VALUES('x','user','written by something else','{}',?, 'general')",
                          (9e9,))
    r = await cmd(core, "history.get", {"conversation": "general"})
    assert [i["text"] for i in r["items"] if i["type"] in ("user", "assistant")] == ["capital of Australia?", "Canberra.", "written by something else"]
    assert all(i["id"] for i in r["items"])                                                 # items carry their row id


# --------------------------------------------------------------------------- deleting messages
async def test_deleting_a_turn_removes_its_rows_and_it_is_never_sent_to_the_model_again(core):
    a, t1, t2 = await two_turns(core)
    items = (await cmd(core, "history.get", {"conversation": "general"}))["items"]
    ids = [i["id"] for i in items if i["turn_id"] == t1]
    r = await cmd(core, "chat.delete", {"ids": ids})
    assert r["ok"] and sorted(r["ids"]) == sorted(ids)
    assert [x["text"] for x in rows("role IN ('user','assistant')")] == ["how many planets?", "Nine."]
    assert len(a.turns) == 1 and "capital" not in texts(a.turns[0])
    ev = [d for t, d in core.events if t == "chat.deleted"][-1]
    assert sorted(ev["ids"]) == sorted(ids) and ev["turns"] == [{"turn_id": t1, "user": True, "reply": True}] and ev["token"] == r["token"]
    await talk(a, "and the colour of the sky?")
    sent = texts(a._client.messages.calls[-1]["messages"])
    assert "capital of Australia" not in sent and "Canberra" not in sent and "how many planets" in sent


async def test_a_live_message_is_named_by_its_turn_and_a_part_of_it_by_part(core):
    a, t1, t2 = await two_turns(core)
    r = await cmd(core, "chat.delete", {"turn_id": t2, "part": "user"})
    assert r["ok"] and len(r["ids"]) == 1
    assert [x["text"] for x in rows("role IN ('user','assistant')")] == ["capital of Australia?", "Canberra.", "Nine."]
    assert len(a.turns) == 1 and "capital" in texts(a.turns[0])        # the exchange is one unit: both halves leave the context
    r = await cmd(core, "chat.delete", {"turn_id": t2, "part": "reply"})
    assert r["ok"] and [x["text"] for x in rows("role IN ('user','assistant')")] == ["capital of Australia?", "Canberra."]
    assert (await cmd(core, "chat.delete", {"turn_id": t2}))["ok"] is False                 # nothing left to delete
    assert (await cmd(core, "chat.delete", {}))["ok"] is False


async def test_undo_brings_the_rows_and_the_context_back_in_place_and_only_for_a_while(core):
    a, t1, t2 = await two_turns(core)
    first = [i["id"] for i in (await cmd(core, "history.get", {"conversation": "general"}))["items"] if i["turn_id"] == t1]
    before = rows()
    r = await cmd(core, "chat.delete", {"ids": first})
    assert len(a.turns) == 1
    u = await cmd(core, "chat.undo", {"token": r["token"]})
    assert u["ok"] and rows() == before                                                # the same rows, the same ids
    assert [texts(t) for t in a.turns][0].startswith("capital of Australia?") and len(a.turns) == 2   # and in order
    assert [d["ids"] for t, d in core.events if t == "chat.restored"][-1] == u["ids"]
    again = await cmd(core, "chat.undo", {"token": r["token"]})
    assert again["ok"] is False and "Too late" in again["error"]                        # a token works once
    r2 = await cmd(core, "chat.delete", {"ids": first})
    a.chats._stash.clear()                                                            # (what the 10 seconds do)
    assert (await cmd(core, "chat.undo", {"token": r2["token"]}))["ok"] is False
    assert [x["id"] for x in rows()] == [x["id"] for x in before if x["id"] not in first]


async def test_the_real_timer_ends_undo_nothing_is_cleared_by_hand(core, monkeypatch):
    monkeypatch.setattr(chats, "UNDO_S", 0.05)
    a, t1, t2 = await two_turns(core)
    first = [i["id"] for i in (await cmd(core, "history.get", {"conversation": "general"}))["items"] if i["turn_id"] == t1]
    r = await cmd(core, "chat.delete", {"ids": first})
    assert r["token"] in a.chats._stash
    async with asyncio.timeout(10):
        while r["token"] in a.chats._stash:                                            # the timer, not the test, empties it
            await asyncio.sleep(0.01)
    u = await cmd(core, "chat.undo", {"token": r["token"]})
    assert u["ok"] is False and "Too late" in u["error"]
    assert not any(x["id"] in first for x in rows()) and len(a.turns) == 1             # still gone, in the log and the context
    # and a token inside its time still works
    monkeypatch.setattr(chats, "UNDO_S", 5.0)
    r2 = await cmd(core, "chat.delete", {"turn_id": t2})
    assert (await cmd(core, "chat.undo", {"token": r2["token"]}))["ok"] is True


async def interrupted_turn(core, with_tool):
    """A turn stopped mid-reply: the model said some words (after a tool call, or not), then it was cancelled.
    No assistant row is logged for that, so its context turn has no reply_id."""
    scripts = []
    if with_tool:
        scripts.append({"text": [], "content": [NS(type="tool_use", id="tu1", name="echo_test", input={"x": "abc"})],
                        "stop_reason": "tool_use"})
    scripts += [{"text": ["The half answer ", "about quokkas never finished."], "content": [text_block("x")],
                 "stop_reason": "end_turn", "delay": 0.3}, say("Fine.")]
    a = await make_agent(core, scripts)
    turn = await a.submit("tell me about quokkas")
    async with asyncio.timeout(10):
        while not any(t == "chat.delta" for t, _ in core.events):
            await asyncio.sleep(0.005)
    # (the delay sits before each piece: wait for the first to be streamed, then stop the turn)
    core.events.clear()
    await a.cancel()
    return a, turn


@pytest.mark.parametrize("with_tool", [True, False])
async def test_deleting_an_interrupted_reply_takes_its_words_out_of_the_context_too(core, with_tool):
    a, turn = await interrupted_turn(core, with_tool)
    assert len(a.turns) == 1 and a.turns[0].reply_id is None and "half answer" in texts(a.turns[0])
    assert bool(rows("role='tool'")) is with_tool and rows("role='assistant'") == []
    r = await cmd(core, "chat.delete", {"turn_id": turn, "part": "reply"})
    assert r["ok"] is True and r["token"] and len(r["ids"]) == (1 if with_tool else 0)
    assert a.turns == []                                                 # the partial text left the context
    ev = [d for t, d in core.events if t == "chat.deleted"][-1]
    assert ev["turns"] == [{"turn_id": turn, "user": False, "reply": True}] and ev["token"] == r["token"]
    assert rows("role='tool'") == []                                     # the tool row went, as before
    await talk(a, "and now something else")
    sent = texts(a._client.messages.calls[-1]["messages"])
    assert "quokka" not in sent and "half answer" not in sent and "something else" in sent
    assert [x["text"] for x in rows("role='user'")] == ["tell me about quokkas", "and now something else"]   # your line stays


@pytest.mark.parametrize("with_tool", [True, False])
async def test_undo_brings_an_interrupted_reply_back_into_the_context(core, with_tool):
    a, turn = await interrupted_turn(core, with_tool)
    before = rows()
    r = await cmd(core, "chat.delete", {"turn_id": turn, "part": "reply"})
    assert a.turns == []
    u = await cmd(core, "chat.undo", {"token": r["token"]})
    assert u["ok"] and rows() == before
    assert len(a.turns) == 1 and "half answer" in texts(a.turns[0])
    assert (await cmd(core, "chat.delete", {"turn_id": turn, "part": "both"}))["ok"] is True       # and it can go again
    assert a.turns == []


async def test_deleting_by_row_ids_or_a_card_does_not_drop_an_exchange_it_does_not_name(core):
    a, t1, t2 = await two_turns(core)
    await history.log_row(t2, "card", "sources", {"card_id": "c9", "kind": "sources", "data": {}}, "general")
    r = await cmd(core, "chat.delete", {"card_id": "c9"})                # a card of the answer is not the answer
    assert r["ok"] and len(a.turns) == 2
    assert (await cmd(core, "chat.delete", {"turn_id": t2, "part": "user"}))["ok"] and len(a.turns) == 1
    assert [t.turn_id for t in a.turns] == [t1]


async def test_a_turn_rebuilt_by_continue_is_not_taken_for_a_live_one_with_the_same_id(core):
    a, t1, t2 = await two_turns(core)
    old = current()
    await cmd(core, "chat.new")
    await cmd(core, "chat.continue", {"chat_id": old})
    assert [t.live for t in a.turns] == [False, False]
    a.chats.session_start = time.time() + 1                                # a later core session: turn ids start over
    r = await cmd(core, "chat.delete", {"turn_id": t1, "part": "reply"})
    assert r["ok"] is False and len(a.turns) == 2                          # t1 now names nothing live
    assert len(rows("role='assistant'")) == 2


async def test_a_message_of_the_turn_being_answered_is_not_deleted(core):
    a = await make_agent(core, [say("Slow answer.", delay=0.3)])
    turn = await a.submit("a question")
    await asyncio.sleep(0.1)
    r = await cmd(core, "chat.delete", {"turn_id": turn})
    assert r["ok"] is False and "still answering" in r["error"] and len(rows("role='user'")) == 1
    await a._task


async def test_deleting_leaves_other_conversations_and_other_chats_alone(core):
    a, t1, t2 = await two_turns(core)
    await history.log_row(None, "card", "discord_draft", {"card_id": "c1", "kind": "discord_draft", "data": {}}, "discord:lulu")
    discord = rows("conv='discord:lulu'")[0]["id"]
    await cmd(core, "chat.new")
    old = [x["id"] for x in rows("role='user'")]
    # the archived chat's rows are not this chat's to delete, and a Discord row is no chat's
    assert (await cmd(core, "chat.delete", {"ids": old + [discord]}))["ok"] is False
    assert rows(f"id={discord}") and all(rows(f"id={i}") for i in old)


async def test_deleted_text_is_gone_from_the_database_file_too(core):
    a = await make_agent(core, [say("The zebra password is quincunx-4417.")])
    await talk(a, "remember quincunx-4417 for a moment")
    marker = b"quincunx-4417"
    dbmod.db.execute_sync("PRAGMA wal_checkpoint(TRUNCATE)")
    assert marker in dbmod.db.path.read_bytes()
    ids = [x["id"] for x in rows()]
    await cmd(core, "chat.delete", {"ids": ids})
    a.chats._stash.clear()                                                            # no copy held for Undo either
    dbmod.db.execute_sync("PRAGMA wal_checkpoint(TRUNCATE)")
    assert rows() == [] and marker not in dbmod.db.path.read_bytes()
    wal = dbmod.db.path.with_name(dbmod.db.path.name + "-wal")
    assert not wal.exists() or marker not in wal.read_bytes()


# --------------------------------------------------------------------------- New chat, Archived, Continue, Delete
async def test_new_chat_archives_the_current_one_with_a_title_and_starts_fresh(core):
    a, t1, t2 = await two_turns(core)
    old = current()
    r = await cmd(core, "chat.new")
    assert r["ok"] and r["archived"] == old and r["chat_id"] == current() != old
    assert a.turns == [] and a._carried == {}                                           # the model remembers none of it
    assert [t for t, d in core.events if t in ("chat.cleared", "chat.started")][-2:] == ["chat.cleared", "chat.started"]
    listing = await cmd(core, "chats.list")
    assert listing["current"] == {"id": current(), "messages": 0}
    [c] = listing["chats"]
    assert c["id"] == old and c["messages"] == 4 and c["title"].startswith("capital of Australia? · ")
    assert (await cmd(core, "history.get", {"conversation": "general"}))["items"] == []        # an empty view
    shown = await cmd(core, "history.get", {"conversation": "general", "chat_id": old})        # the archive reads, read only
    assert [i["text"] for i in shown["items"] if i["type"] in ("user", "assistant")] == ["capital of Australia?", "Canberra.", "how many planets?", "Nine."]
    await talk(a, "something new")
    assert {x["chat_id"] for x in rows("text='something new'")} == {current()}                  # new rows go to the new chat
    assert "capital" not in texts(a._client.messages.calls[-1]["messages"])


async def running_turn(core):
    """A turn still being answered: the model has said part of a reply about zebras and is slow with the rest."""
    a = await make_agent(core, [{"text": ["Zebras are striped ", "and fast."], "content": [text_block("x")],
                                 "stop_reason": "end_turn", "delay": 0.3}, say("Hello to you.")])
    turn = await a.submit("tell me about zebras")
    async with asyncio.timeout(10):
        while not any(t == "chat.delta" for t, _ in core.events):
            await asyncio.sleep(0.005)
    assert not a._task.done()
    return a, turn


async def test_new_chat_pressed_during_a_running_turn_stops_it_and_the_next_request_has_none_of_it(core):
    a, turn = await running_turn(core)
    old = current()
    r = await cmd(core, "chat.new")
    assert r["ok"] and a._task.done() and r["chat_id"] != old                          # cancelled and awaited
    assert any(t == "chat.done" and d.get("interrupted") for t, d in core.events)
    assert a.turns == [] and a._carried == {}
    assert {x["chat_id"] for x in rows("role='user'")} == {old}                         # what was said stays in the archive
    await talk(a, "hello")
    sent = texts(a._client.messages.calls[-1]["messages"])
    assert "zebra" not in sent.lower() and "striped" not in sent and "hello" in sent
    assert [x["text"] for x in rows(f"chat_id={current()} AND role='user'")] == ["hello"]


async def test_delete_this_chat_pressed_during_a_running_turn_stops_it_and_nothing_of_it_is_left(core):
    a, turn = await running_turn(core)
    r = await cmd(core, "chats.delete", {"chat_id": "current"})
    assert r["ok"] and r["current"] is True and a._task.done()                         # cancelled and awaited
    assert a.turns == [] and rows("conv='general'") == []                              # the log has none of it either
    await talk(a, "hello")
    sent = texts(a._client.messages.calls[-1]["messages"])
    assert "zebra" not in sent.lower() and "striped" not in sent and "hello" in sent
    assert [x["text"] for x in rows("role='user'")] == ["hello"]


async def test_new_chat_on_an_empty_chat_archives_nothing(core):
    a = await make_agent(core, [])
    first = current()
    r = await cmd(core, "chat.new")
    assert r["archived"] is None and r["chat_id"] == first
    assert (await cmd(core, "chats.list"))["chats"] == []


async def test_a_long_first_line_is_trimmed_and_the_title_has_the_date(core):
    a = await make_agent(core, [say("ok")])
    await talk(a, "   \n" + "word " * 40 + "\nsecond line")
    await cmd(core, "chat.new")
    title = (await cmd(core, "chats.list"))["chats"][0]["title"]
    head, date = title.rsplit(" · ", 1)
    assert head.endswith("…") and len(head) <= chats.TITLE_MAX and "second" not in head and head.startswith("word word")
    import datetime as dt
    assert date.split()[0] == str(dt.date.today().day) and date.split()[1] == dt.date.today().strftime("%b")


async def test_continue_makes_an_archived_chat_current_and_loads_its_context(core):
    a, t1, t2 = await two_turns(core)
    old = current()
    await cmd(core, "chat.new")
    await talk(a, "a different subject")
    mid = current()
    r = await cmd(core, "chat.continue", {"chat_id": old})
    assert r["ok"] and current() == old and r["archived"] == mid
    assert [c["id"] for c in (await cmd(core, "chats.list"))["chats"]] == [mid]               # the chat you had is kept
    assert [x["text"] for x in (await cmd(core, "history.get", {"conversation": "general"}))["items"] if x["type"] == "user"] \
        == ["capital of Australia?", "how many planets?"]
    assert len(a.turns) == 2 and "capital of Australia?" in texts(a.turns[0]) and "Canberra." in texts(a.turns[0])
    await talk(a, "and the sky?")
    sent = texts(a._client.messages.calls[-1]["messages"])
    assert "Canberra." in sent and "Nine." in sent and "different subject" not in sent
    assert {x["chat_id"] for x in rows("text='and the sky?'")} == {old}                       # it carries on in that chat
    # a message deleted after that still leaves the context
    uid = rows("text='how many planets?'")[0]["id"]
    await cmd(core, "chat.delete", {"ids": [uid]})
    assert len(a.turns) == 2 and all("how many planets?" not in texts(t) for t in a.turns)


async def test_continue_drops_the_chat_you_had_when_it_is_empty_and_refuses_a_missing_one(core):
    a, t1, t2 = await two_turns(core)
    old = current()
    await cmd(core, "chat.new")
    blank = current()
    assert (await cmd(core, "chat.continue", {"chat_id": old}))["ok"]
    assert dbmod.db.query_sync("SELECT id FROM chats WHERE id=?", (blank,)) == []             # no empty chat is left behind
    assert (await cmd(core, "chats.list"))["chats"] == []
    assert (await cmd(core, "chat.continue", {"chat_id": 999}))["ok"] is False
    assert (await cmd(core, "chat.continue", {"chat_id": old}))["ok"] is False                # the current chat isn't archived


async def test_deleting_an_archived_chat_erases_it_and_touches_nothing_else(core):
    from connor.tools.info import memory
    memory.ensure_schema()
    dbmod.db.execute_sync("INSERT INTO info_memories(fact, category, ts) VALUES('likes tea', 'pref', 1.0)")
    dbmod.db.execute_sync("INSERT INTO info_notes(title, text, ts) VALUES('a', 'a note', 1.0)")
    dbmod.db.execute_sync("INSERT INTO info_todos(text, ts) VALUES('a to-do', 1.0)")
    kept = [dbmod.db.query_sync(f"SELECT * FROM {t}") for t in ("info_memories", "info_notes", "info_todos")]
    a, t1, t2 = await two_turns(core)
    old = current()
    await cmd(core, "chat.new")
    await talk(a, "keep this one")
    r = await cmd(core, "chats.delete", {"chat_id": old})
    assert r["ok"] and r["current"] is False
    assert rows(f"chat_id={old}") == [] and dbmod.db.query_sync("SELECT id FROM chats WHERE id=?", (old,)) == []
    assert [x["text"] for x in rows("role='user'")] == ["keep this one"]
    assert (await cmd(core, "chats.list"))["chats"] == []
    assert [dbmod.db.query_sync(f"SELECT * FROM {t}") for t in ("info_memories", "info_notes", "info_todos")] == kept   # Memory is not touched
    await cmd(core, "chats.delete", {"chat_id": "current"})
    assert [dbmod.db.query_sync(f"SELECT * FROM {t}") for t in ("info_memories", "info_notes", "info_todos")] == kept
    assert (await cmd(core, "chats.delete", {"chat_id": old}))["ok"] is False


async def test_delete_this_chat_erases_the_current_one_and_it_is_not_archived(core):
    a, t1, t2 = await two_turns(core)
    await history.log_row(None, "card", "discord_draft", {"card_id": "c1", "kind": "discord_draft", "data": {}}, "discord:lulu")
    cur = current()
    r = await cmd(core, "chats.delete", {"chat_id": "current"})
    assert r["ok"] and r["current"] is True and current() == cur
    assert rows("conv='general'") == [] and len(rows("conv='discord:lulu'")) == 1            # only this chat's rows
    assert a.turns == [] and (await cmd(core, "chats.list"))["chats"] == []
    ev = [d for t, d in core.events if t == "chat.started"][-1]
    assert ev["deleted"] is True and ev["archived"] is None
    assert (await cmd(core, "history.get", {"conversation": "all"}))["items"] == []
    await talk(a, "fresh")
    assert [x["text"] for x in (await cmd(core, "history.get", {"limit": 50}))["turns"]] == ["fresh", "Blue."]


async def test_the_memory_tab_history_shows_the_current_chat_only(core):
    a, t1, t2 = await two_turns(core)
    await cmd(core, "chat.new")
    await talk(a, "only this")
    legacy = await cmd(core, "history.get", {"limit": 50})
    assert [t["text"] for t in legacy["turns"]] == ["only this", "Blue."]


async def test_chat_clear_is_unchanged_it_forgets_the_context_and_keeps_the_log(core):
    a, t1, t2 = await two_turns(core)
    await cmd(core, "chat.clear")
    assert a.turns == [] and len(rows("role='user'")) == 2 and len((await cmd(core, "chats.list"))["chats"]) == 0
