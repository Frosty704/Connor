"""Local DM-history search (FTS5) on synthetic messages."""
import datetime as dt

import pytest

from connor.modules.discord.persona import search as S
from connor.modules.discord.persona import store


def _ts(s):
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M").timestamp()


ROWS = [
    ("c1", "tomfox", "them", "you playing the raid tonight?", _ts("2021-03-01 20:00"), "1", "t"),
    ("c1", "tomfox", "me", "yeah after dinner", _ts("2021-03-01 20:01"), "2", "t"),
    ("c1", "tomfox", "them", "bring the good snacks", _ts("2021-03-01 20:02"), "3", "t"),
    ("c1", "tomfox", "me", "the raid was a disaster lmao", _ts("2023-07-04 23:10"), "4", "t"),
    ("c1", "tomfox", "them", "never again", _ts("2023-07-04 23:11"), "5", "t"),
    ("c2", "lulu", "them", "raid boss music slaps", _ts("2024-01-02 12:00"), "6", "t"),
]


@pytest.fixture
def filled():
    store.insert_messages(ROWS[:4])
    S.ensure_index(background=False)          # backfills rows inserted before the index
    store.insert_messages(ROWS[4:])           # these are indexed by the triggers
    return True


def test_index_backfill_and_triggers(filled):
    assert S.index_status()["state"] == "ready"
    r = S.search("never again")
    assert r["total"] == 1                     # trigger-indexed row is searchable


def test_search_filters_and_context(filled):
    r = S.search("raid", me_name="Sammy")
    assert r["total"] == 3
    assert r["by_year"] == {"2021": 1, "2023": 1, "2024": 1}
    assert r["hits"][0]["friend"] == "lulu"                 # newest first
    r = S.search("raid", friend="tomfox", author="me", me_name="Sammy", context=1)
    assert r["total"] == 1
    hit = r["hits"][0]
    assert hit["name"] == "Sammy" and "disaster" in hit["text"]
    assert hit["after"][0]["text"] == "never again"
    r = S.search("raid", since="2022", until="2024")
    assert r["total"] == 1


def test_phrase_prefix_or(filled):
    assert S.search('"good snacks"')["total"] == 1
    assert S.search("snack*")["total"] == 1
    assert S.search("dinner OR disaster")["total"] == 2
    with pytest.raises(ValueError):
        S.search("   ")


def test_around(filled):
    r = S.around("tomfox", "2021-03-01 20:01", count=4, direction="around")
    assert [m["text"] for m in r["messages"]][:2] == ["you playing the raid tonight?", "yeah after dinner"]
    r = S.around("tomfox", "2021-03-02", count=2, direction="before")
    assert r["messages"][-1]["text"] == "bring the good snacks"
    assert S.format_lines(r["messages"])[0].startswith("[2021-03-01 20:01]")
