"""persona_bench dataset: held out by time, only the owner's own typed replies count, Connor's own lines are out of the
truth, the pool and the chat, and a character profile holds out its own saved lines."""
from __future__ import annotations

import shutil
import sqlite3

import pytest
from pb_helpers import (ALEX, CONNOR_AUTO, CONNOR_GROUP, CONNOR_OLD, DAY, N_EX, NOW, SAM, SAME_WORDS_OTHER_FRIEND, SENSITIVE,
                        build_source, friend_of, me_text, tk, ts_of)

from persona_bench import dataset as D

CUTOFF = NOW - 30 * DAY


@pytest.fixture()
def conn(tmp_path):
    src = build_source(tmp_path)
    work = tmp_path / "copy.sqlite3"
    shutil.copy2(src / "connor.sqlite3", work)
    c = sqlite3.connect(work)
    yield c
    c.close()


def marked_ids(c) -> set[str]:
    return {r[0] for r in c.execute("SELECT msg_id FROM persona_messages WHERE by_connor = 1")}


def test_everything_connor_sent_is_marked_and_nothing_else(conn):
    n = D.mark_connor(conn)
    got = marked_ids(conn)
    assert f"m{2 * CONNOR_AUTO + 1}" in got                          # an auto_sent row
    assert f"m{2 * CONNOR_GROUP + 1}" in got                         # the words Connor sent to a group (log row and via marker)
    assert f"m{2 * CONNOR_OLD + 1}" in got                           # before the cut too
    assert f"m{2 * SAME_WORDS_OTHER_FRIEND + 1}" not in got          # the log says the OTHER friend got those words
    assert n == len(got) == 3
    assert D.mark_connor(conn) == 0                                  # idempotent
    # the owner's own lines and every friend line stay unmarked
    assert not any(r[0] for r in conn.execute("SELECT by_connor FROM persona_messages WHERE author = 'them'"))


def test_a_draft_that_was_sent_and_a_via_marker_count_too(conn):
    ts = ts_of(61) + 60
    conn.execute("INSERT INTO persona_log(ts, friend, action, incoming, messages) VALUES(?,?,?,?,?)",
                 (ts + 30, friend_of(61), "draft_sent", "x", '["' + me_text(61).replace('"', "") + '"]'))
    conn.commit()
    D.mark_connor(conn)
    assert "m123" in marked_ids(conn)                                # exchange 61's owner line, sent from a draft


def test_a_dm_prefix_is_removed_before_matching(conn):
    i = 62
    conn.execute("INSERT INTO persona_log(ts, friend, action, incoming, messages) VALUES(?,?,?,?,?)",
                 (ts_of(i) + 70, friend_of(i), "auto_sent", "x", '["[C] ' + me_text(i) + '"]'))
    conn.commit()
    assert D.mark_connor(conn, {D.norm_name(friend_of(i)): "[C]"}) == 3 + 1


def build(conn, **kw):
    D.mark_connor(conn)
    kw.setdefault("topic_check", lambda t: "hospital" in t)
    return D.build_dataset(conn, cutoff=CUTOFF, n=kw.pop("n", 60), seed=1, **kw)


def test_cases_are_held_out_by_time_and_are_the_owners_own(conn):
    ds = build(conn)
    assert ds.cases and all(c.ts >= CUTOFF for c in ds.cases)
    assert [c.ts for c in ds.cases] == sorted(c.ts for c in ds.cases)
    truths = " ".join(" ".join(c.reference) for c in ds.cases)
    for i in (CONNOR_AUTO, CONNOR_GROUP):
        assert tk(2 * i + 1) not in truths                           # Connor's lines are never the truth
    assert tk(2 * SAME_WORDS_OTHER_FRIEND + 1) in truths             # same words, other friend: the owner's own
    assert ds.skipped["sent by Connor"] == 2
    assert ds.skipped["private topic"] == 1
    assert tk(2 * SENSITIVE + 1) not in truths
    held = [i for i in range(N_EX) if ts_of(i) + 60 >= CUTOFF]
    assert len(ds.cases) == len(held) - 3
    # every case has the friend's message before it and nothing from the case on in its chat
    for c in ds.cases:
        assert c.incoming and c.incoming_ts < c.ts
        assert all(m["ts"] < c.ts for m in ds.chats.before(c.friend_key, c.ts, 40))
    assert {c.label for c in ds.cases} == {"F1", "F2"} and ds.friends == 2


def test_the_pool_comes_from_before_the_cut_and_has_none_of_connors(conn):
    ds = build(conn)
    pool = " ".join(" ".join(r) for r in ds.pool)
    assert tk(1) in pool and tk(2 * 59 + 1) in pool                  # earlier real replies
    for i in range(N_EX):
        if ts_of(i) + 60 >= CUTOFF:
            assert tk(2 * i + 1) not in pool                         # nothing held out
    assert tk(2 * CONNOR_OLD + 1) not in pool                        # and Connor's old line isn't there either


def test_stratified_n_and_reuse_by_id(conn):
    ds = build(conn, n=10)
    assert len(ds.cases) == 10
    assert abs(ds.per_friend["F1"] - ds.per_friend["F2"]) <= 1
    again = D.build_dataset(conn, cutoff=CUTOFF, n=60, seed=99, only_ids={c.id for c in ds.cases},
                            topic_check=lambda t: "hospital" in t)
    assert [c.id for c in again.cases] == [c.id for c in ds.cases]
    assert all(c.id == D.short_hash(c.friend_key, c.ts) for c in ds.cases)


def test_a_truth_line_quoted_in_the_profile_files_is_skipped(conn):
    long_line = me_text(70)
    assert len(long_line) >= D.QUOTE_MIN_CHARS
    ds = build(conn, quote_text=D.norm_text("profile says: " + long_line))
    assert ds.skipped["quoted in the profile files"] == 1
    assert long_line not in [" ".join(c.reference) for c in ds.cases]


def test_dataset_file_round_trip_and_no_friend_names(conn, tmp_path):
    ds = build(conn, n=8)
    p = tmp_path / "out" / "d.jsonl"
    D.write_dataset(p, ds)
    head, cases = D.read_dataset(p)
    assert head["cutoff"] == CUTOFF and len(cases) == 8
    text = p.read_text(encoding="utf-8")
    assert f'"{ALEX}"' not in text and f'"{SAM}"' not in text           # friends are F1, F2: no name is written
    assert '"friend": "F1"' in text or '"friend": "F2"' in text


def test_burst_logic():
    rows = [{"author": "them", "text": "q", "ts": 100.0, "by_connor": False},
            {"author": "me", "text": "a", "ts": 130.0, "by_connor": False},
            {"author": "me", "text": "b", "ts": 160.0, "by_connor": True},
            {"author": "me", "text": "late", "ts": 1000.0, "by_connor": False}]
    b = D.bursts(rows)
    assert len(b) == 2
    assert b[0]["texts"] == ["a", "b"] and b[0]["connor"] is True and b[0]["incoming"] == ["q"]
    assert b[1]["incoming"] == []                                    # nothing of the friend's before it


def test_character_dataset_holds_out_its_own_lines():
    rows = [{"context": f"ctx {i}", "line": f"saved line number {i}"} for i in range(20)] + [{"context": "dup", "line": "saved line number 3"}]
    cases, pool, kept = D.character_dataset(rows, n=50, seed=1, holdout=0.2)
    assert len(cases) == 4 and len(kept) == 16 and len(pool) == 16
    held = {c.reference[0] for c in cases}
    assert not held & {r["line"] for r in kept}
    assert all(c.incoming and c.incoming[0].startswith("ctx") for c in cases)
    assert D.character_dataset(rows, 50, 1)[0][0].id == cases[0].id          # same seed, same hold-out
    with pytest.raises(ValueError):
        D.character_dataset([{"context": "", "line": "only one"}], 5, 1)


# ---------------------------------------------------------------------------------------------- friend labels and the filter
def add_old_history(conn, friend: str, lines: int) -> None:
    """Owner lines to `friend` from long before the lookback window: they make that friend the biggest in the whole history
    without changing who is biggest inside the window."""
    for k in range(lines):
        conn.execute("INSERT INTO persona_messages(channel_id, friend, author, text, ts, msg_id, source) VALUES(?,?,?,?,?,?,?)",
                     (f"ch_{friend}", friend, "me", f"old line {k}", NOW - 400 * DAY + k, f"old{friend}{k}", "jsonl"))
    conn.commit()


def test_owner_counts_cover_the_whole_history_and_leave_connors_lines_out(conn):
    D.mark_connor(conn)
    counts = D.owner_counts(conn)
    assert set(counts) == {ALEX, SAM}
    marked_alex = conn.execute("SELECT COUNT(*) FROM persona_messages WHERE by_connor = 1 AND friend = ?", (ALEX,)).fetchone()[0]
    total_alex = conn.execute("SELECT COUNT(*) FROM persona_messages WHERE author = 'me' AND friend = ?", (ALEX,)).fetchone()[0]
    assert marked_alex > 0 and counts[ALEX] == total_alex - marked_alex
    add_old_history(conn, "@" + SAM.upper() + "#0420", 7)                 # the same friend under another spelling is one key
    assert D.owner_counts(conn)[SAM] == counts[SAM] + 7


def test_labels_come_from_the_whole_history_so_they_do_not_move_with_the_cut(conn):
    add_old_history(conn, SAM, 25)
    D.mark_connor(conn)
    counts = D.owner_counts(conn)
    assert counts[SAM] > counts[ALEX]
    for days in (30, 20, 60):
        ds = D.build_dataset(conn, cutoff=NOW - days * DAY, n=60, seed=1, friend_labels_from=counts)
        assert ds.labels[SAM] == "F1" and ds.labels[ALEX] == "F2"
        assert {c.label for c in ds.cases if c.friend_key == SAM} == {"F1"}


def test_only_labels_keeps_those_friends_and_nothing_else(conn):
    add_old_history(conn, SAM, 25)
    D.mark_connor(conn)
    kw = dict(cutoff=CUTOFF, n=60, seed=1, friend_labels_from=D.owner_counts(conn))
    both = D.build_dataset(conn, **kw)
    only = D.build_dataset(conn, only_labels={"F1"}, **kw)
    assert both.per_friend.keys() == {"F1", "F2"} and only.per_friend.keys() == {"F1"}
    assert {c.friend_key for c in only.cases} == {SAM} and len(only.cases) == both.per_friend["F1"]
    assert D.build_dataset(conn, only_labels={"F9"}, **kw).cases == []
    assert only.pool == both.pool                                         # the yardstick is still every friend's


def test_a_friend_with_too_few_cases_is_dropped(conn):
    D.mark_connor(conn)
    ds = D.build_dataset(conn, cutoff=CUTOFF, n=60, seed=1, min_per_friend=10_000)
    assert ds.cases == [] and ds.skipped["friend with too few cases"] > 0
