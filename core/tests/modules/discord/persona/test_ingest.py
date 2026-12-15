"""Ingestion: Discord data package (csv/json, zip/folder, user + friend merge), generic
JSON/JSONL/CSV shapes, TXT formats, `me` detection, preview, idempotency."""
from __future__ import annotations

import json

import pytest

from connor.db import db
from connor.modules.discord.persona import ingest, store

from persona_helpers import (CH_TOM, CH_TOM_OTHER, LU_CONV, TOM_CONV, make_package, zip_dir)


def rows(where="1=1", args=(), order="ts, id"):
    return db.query_sync(f"SELECT * FROM persona_messages WHERE {where} ORDER BY {order}", args)


# ============================================================ data package
@pytest.mark.parametrize("variant", ["csv", "json"])
async def test_package_user_then_friend_merges(tmp_path, settings, variant):
    mine = make_package(tmp_path / f"me_{variant}", variant, owner="me")
    res = ingest.import_path(mine, settings=settings)
    assert res["format"] == "discord_package"
    assert res["summary"]["owner"] == "me"
    n_me_tom = sum(1 for a, _ in TOM_CONV if a == "me")
    n_me_lu = sum(1 for a, _ in LU_CONV if a == "me")
    assert res["inserted"] == n_me_tom + n_me_lu          # stranger DM + guild channel skipped
    assert any("server/group" in n for n in res["notes"])
    assert any("aren't configured friends" in n for n in res["notes"])
    assert store.meta_get("self_id") == "111111111111111111"
    assert {r["friend"] for r in rows()} == {"tomfox", "lulu"}

    theirs = make_package(tmp_path / f"tom_{variant}", variant, owner="tomfox")
    res2 = ingest.import_path(theirs, settings=settings)
    assert res2["summary"]["owner"] == "them"
    assert res2["inserted"] == sum(1 for a, _ in TOM_CONV if a == "them")
    # the friend's DM with someone else is never imported
    assert not rows("channel_id=?", (CH_TOM_OTHER,))
    conv = rows("channel_id=?", (CH_TOM,))
    assert [(r["author"], r["text"]) for r in conv] == list(TOM_CONV)   # merged by timestamp

    # idempotent
    again = ingest.import_path(mine, settings=settings)
    assert again["inserted"] == 0 and again["duplicates"] == again["parsed"]


async def test_package_zip_and_friend_arg(tmp_path, settings):
    pkg = make_package(tmp_path / "pkg", "csv")
    z = zip_dir(pkg, tmp_path / "package.zip")
    pv = ingest.preview(z, settings=settings)
    assert pv["format"] == "discord_package" and pv["messages"] > 0
    assert not rows()                                            # preview never writes
    res = ingest.import_path(z, friend="lulu", settings=settings)
    assert res["friends"] == ["lulu", "tomfox"]               # configured friends matched by id
    assert res["mapping"]["message_files"] == ["csv"]


async def test_bare_channel_folder_needs_owner(tmp_path, settings):
    pkg = make_package(tmp_path / "pkg", "json")
    folder = pkg / "Messages" / CH_TOM
    with pytest.raises(ValueError, match="owner"):
        ingest.import_path(folder, settings=settings)
    res = ingest.import_path(folder, friend="tomfox", owner="me", settings=settings)
    assert res["inserted"] == sum(1 for a, _ in TOM_CONV if a == "me")


# ============================================================ generic JSON
async def test_json_list_of_strings_all_mine(tmp_path, settings):
    p = tmp_path / "mine.json"
    p.write_text(json.dumps(["lol ok", "nah", "bet see u"]))
    res = ingest.import_path(p, settings=settings)
    assert res["mine"] == 3 and res["theirs"] == 0
    assert res["me_method"].startswith("no authors")
    assert all(r["author"] == "me" and r["source"].endswith(":nots") for r in rows())


async def test_json_objects_heuristic_fields(tmp_path, settings):
    data = [{"sender": "tomfox", "body": "yo", "date": 1714600000000},
            {"sender": "Dana", "body": "sup", "date": 1714600030000},
            {"sender": "tomfox", "body": "ranked?", "date": 1714600060000},
            {"sender": "Dana", "body": "ye", "date": 1714600090000}]
    p = tmp_path / "log.json"
    p.write_text(json.dumps(data))
    pv = ingest.preview(p, settings=settings)
    assert pv["mapping"]["json_fields"] == {"text": "body", "author": "sender", "timestamp": "date"}
    assert pv["authors"] == {"tomfox": 2, "Dana": 2}
    assert pv["me"] == ["Dana"] and pv["me_guessed"] and pv["me_method"] == "known name"
    res = ingest.import_path(p, settings=settings)
    got = rows()
    assert [(r["author"], r["friend"], r["text"]) for r in got] == [
        ("them", "tomfox", "yo"), ("me", "tomfox", "sup"), ("them", "tomfox", "ranked?"),
        ("me", "tomfox", "ye")]
    assert abs(got[0]["ts"] - 1714600000) < 1                      # ms -> s
    assert res["inserted"] == 4


async def test_json_dce_nested(tmp_path, settings):
    dce = {"guild": {"id": "0", "name": "Direct Messages"},
           "channel": {"id": CH_TOM, "type": "DirectTextChat", "name": "tomfox"},
           "messages": [
               {"id": "700000000000000001", "timestamp": "2025-03-01T18:00:00+00:00", "content": "yo",
                "author": {"id": "222222222222222222", "name": "tomfox", "nickname": "Tommy"}, "attachments": []},
               {"id": "700000000000000002", "timestamp": "2025-03-01T18:01:00+00:00", "content": "",
                "author": {"id": "111111111111111111", "name": "dana", "nickname": "Dana"},
                "attachments": [{"url": "x.png"}]},
               {"id": "700000000000000003", "timestamp": "2025-03-01T18:02:00+00:00", "content": "lmao",
                "author": {"id": "111111111111111111", "name": "dana", "nickname": "Dana"}, "attachments": []}]}
    p = tmp_path / "dce.json"
    p.write_text(json.dumps(dce))
    res = ingest.import_path(p, settings=settings)
    assert res["format"] == "discordchatexporter_json"
    got = rows()
    assert [r["author"] for r in got] == ["them", "me", "me"]
    assert got[1]["text"] == ingest.ATTACHMENT_TEXT
    assert {r["channel_id"] for r in got} == {CH_TOM}           # snowflake channel kept -> merges w/ package
    assert {r["friend"] for r in got} == {"tomfox"}


async def test_json_map_and_jsonl_and_given_me(tmp_path, settings):
    p = tmp_path / "chats.json"
    p.write_text(json.dumps({"lulu": [{"from": "Lu", "text": "heyy"}, {"from": "dana_alt", "text": "hii"}],
                             "tomfox": [{"from": "tomfox", "text": "gg"}, {"from": "dana_alt", "text": "gg wp"}]}))
    pv = ingest.preview(p, settings=settings)
    assert pv["me"] == ["dana_alt"]                    # the only author who isn't a configured friend
    res = ingest.import_path(p, me="dana_alt", settings=settings)
    assert res["me_method"] == "given" and res["mine"] == 2
    assert {(r["friend"], r["author"]) for r in rows()} == {("lulu", "them"), ("lulu", "me"),
                                                            ("tomfox", "them"), ("tomfox", "me")}
    assert "dana_alt" in store.meta_get("me_names")    # remembered for later imports

    q = tmp_path / "x.jsonl"
    q.write_text('{"user": "tomfox", "message": "yo", "ts": 1714600000}\n'
                 '{"user": "dana_alt", "message": "sup", "ts": 1714600010}\n')
    res = ingest.import_path(q, settings=settings)
    assert res["format"] == "jsonl" and res["me"] == ["dana_alt"] and res["me_method"] == "known name"


async def test_reimport_with_fixed_me_updates_authors(tmp_path, settings):
    p = tmp_path / "log.txt"
    p.write_text("bob: hey\nzed: yo\nzed: whats up\nbob: nm\nzed: cool\n")
    first = ingest.import_path(p, settings=settings)
    assert first["me"] == ["zed"] and first["me_method"] == "most frequent author"
    fixed = ingest.import_path(p, me="bob", settings=settings)
    assert fixed["inserted"] == 0 and fixed["updated"] == 5
    assert [r["author"] for r in rows()] == ["me", "them", "them", "me", "them"]


async def test_csv_generic(tmp_path, settings):
    p = tmp_path / "export.csv"
    p.write_text("Author,Date,Content\ntomfox,2024-05-01 21:33,yo\nAce,2024-05-01 21:34,\"multi\nline\"\n",
                 encoding="utf-8")
    res = ingest.import_path(p, settings=settings)
    got = rows()
    assert res["mapping"]["json_fields"]["text"] == "content"
    assert [r["author"] for r in got] == ["them", "me"] and got[1]["text"] == "multi\nline"


# ============================================================ TXT
async def test_txt_bracketed_multiline(tmp_path, settings):
    p = tmp_path / "a.txt"
    p.write_text("[2024-05-01 21:33] tomfox: yo\n[2024-05-01 21:34] Dana: lmao\nsecond line\n"
                 "[2024-05-01 21:35] tomfox: ok\n")
    res = ingest.import_path(p, settings=settings)
    assert res["format"] == "txt_bracketed"
    got = rows()
    assert [(r["author"], r["text"]) for r in got] == [("them", "yo"), ("me", "lmao\nsecond line"), ("them", "ok")]


async def test_txt_dated_dash(tmp_path, settings):
    p = tmp_path / "b.txt"
    p.write_text("2024-05-01 21:33 - tomfox: hey\n2024-05-01 21:35 - Dana: yo\n05/02/2024 9:41 PM - tomfox: gn\n")
    res = ingest.import_path(p, settings=settings)
    assert res["format"] == "txt_dated" and res["mine"] == 1 and res["theirs"] == 2
    assert all(not r["source"].endswith(":nots") for r in rows())


async def test_txt_discord_copy_paste(tmp_path, settings):
    p = tmp_path / "c.txt"
    p.write_text("tomfox — Today at 9:41 PM\nyo you on\ndid u see that\n"
                 "Dana — Today at 9:43 PM\nnah (edited)\nwhats up\n"
                 "tomfox\n05/01/2024 9:50 PM\nranked?\n", encoding="utf-8")
    res = ingest.import_path(p, settings=settings)
    assert res["format"] == "txt_discord_copy"
    assert [(r["author"], r["text"]) for r in rows(order="id")] == [
        ("them", "yo you on"), ("them", "did u see that"), ("me", "nah"), ("me", "whats up"), ("them", "ranked?")]


async def test_txt_name_colon_and_friend_guess(tmp_path, settings):
    p = tmp_path / "d.txt"
    p.write_text("someone: hi\nxx_me: yo\nsomeone: what: is this\nxx_me: idk lol\n")
    pv = ingest.preview(p, friend="someone", settings=settings)
    assert pv["format"] == "txt_name_colon"
    assert pv["me"] == ["xx_me"] and pv["me_method"] == "the author who isn't the friend"
    assert pv["authors"] == {"someone": 2, "xx_me": 2}
    assert pv["samples"]


async def test_txt_plain_lines_all_mine(tmp_path, settings):
    p = tmp_path / "e.txt"
    p.write_text("lol ok\n\nnah im good\nbet see u: later\n")
    res = ingest.import_path(p, settings=settings)
    assert res["format"] == "txt_plain" and res["mine"] == 3 and res["theirs"] == 0


async def test_folder_of_generic_files(tmp_path, settings):
    d = tmp_path / "dump"
    d.mkdir()
    (d / "one.txt").write_text("[2024-05-01 21:33] tomfox: yo\n[2024-05-01 21:34] Dana: sup\n")
    (d / "two.json").write_text(json.dumps(["just me", "again me"]))
    res = ingest.import_path(d, settings=settings)
    assert res["format"] == "multiple" and res["mine"] == 3 and res["theirs"] == 1


def test_ts_parser_variants():
    p = ingest.TsParser(naive_utc=True)
    assert p.parse("2024-05-01T21:33:00Z") == 1714599180.0
    assert p.parse(1714599180000) == 1714599180.0
    assert p.parse("1714599180") == 1714599180.0
    assert p.parse("2024-05-01 21:33:00.123000+00:00") == pytest.approx(1714599180.123)
    assert p.parse("05/01/2024 9:33 PM") == 1714599180.0
    assert p.parse("9:35 PM") == 1714599300.0        # reuses last date
    assert p.parse("garbage") is None
    assert ingest.TsParser().parse("Today at 9:41 PM") is not None
