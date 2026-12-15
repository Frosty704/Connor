"""Pure helpers: foo_ai result parsing, query plans, hit interpretation, fuzzy library index."""
from __future__ import annotations

import pytest

from connor.modules.mcp_servers.integrations.foobar2000 import library as L
from connor.modules.mcp_servers.integrations.foobar2000 import tools as M

from .conftest import DEFAULT_LIBRARY, T, compile_query


# --------------------------------------------------------------------------- parsing (real foo_ai texts)
def test_parse_tracks_real_format():
    text = ('Total tracks: 6350, Returned tracks: 2, tracks: [{"path":"file://E:\\\\songs\\\\a.aiff","artist":"Skylar Spence",'
            '"title":"Alive 2020"},{"path":"file://E:\\\\songs\\\\Future Funk Nonstop Mix 4.mp4"}]')
    total, tracks = L.parse_tracks(text)
    assert total == 6350 and len(tracks) == 2 and tracks[0]["artist"] == "Skylar Spence"
    assert L.parse_tracks("Total tracks: 0, Returned tracks: 0, tracks: []") == (0, [])


def test_parse_playlist_info_and_current_and_misc():
    text = ("Name: Connor, Playing?: Yes, Active? No, Current focused track: file://E:\\m\\x (live).mp3 (index 3), "
            "Total tracks: 9, Returned tracks: 1, tracks: [{\"path\":\"p\"}]")
    info = L.parse_playlist_info(text)
    assert info == {"name": "Connor", "playing": True, "active": False, "focus_index": 3,
                    "focus_path": "file://E:\\m\\x (live).mp3", "total": 9}
    assert L.parse_tracks(text) == (9, [{"path": "p"}])
    assert L.parse_current("No track is currently selected") is None
    cur = L.parse_current('current track: {"title":"T","is_playing":true,"position_seconds":3.5}')
    assert cur["title"] == "T" and cur["is_playing"] is True
    assert L.parse_guid("Created new playlist with name 'Connor' and guid {a745097b-4892-4764-9c73-4a63ca079673}") \
        == "A745097B-4892-4764-9C73-4A63CA079673"
    assert L.parse_added("Added 3 tracks to the active playlist (1 failed) starting at index 7") == (3, 1)
    assert L.parse_insert_index("Added 3 tracks to the active playlist (0 failed) starting at index 7") == 7
    assert L.parse_json('{"uri":"volume://.","volume_db":-16.4,"is_muted":false}')["volume_db"] == -16.4


def test_track_info_names_untagged_files():
    i = L.track_info({"path": "file://E:\\songs\\EDM\\Daft Punk - One More Time (Official Video).wav"})
    assert (i["artist"], i["title"], i["tagged"]) == ("Daft Punk", "One More Time", False)
    i = L.track_info({"path": "file://E:\\songs\\Future Funk Nonstop Mix 4.mp4"})
    assert i["title"] == "Future Funk Nonstop Mix 4" and i["artist"] == ""
    i = L.track_info({"path": "p", "artist": "Queen", "title": "Bohemian Rhapsody", "album": "Opera"})
    assert L.spoken(i) == "Bohemian Rhapsody by Queen" and L.line(i) == "Queen – Bohemian Rhapsody (Opera)"
    assert L.base_title("One More Time (Radio Edit) [HQ]") == "One More Time"


@pytest.mark.parametrize("q,expect", [
    ("some Daft Punk", ("Daft Punk", None)),
    ("some songs by Daft Punk", ("Daft Punk", "artist")),
    ("the album Discovery", ("Discovery", "album")),
    ("the song Hello", ("Hello", "track")),
    ("Queen songs", ("Queen", "artist_or_genre")),
    ("Bohemian Rhapsody", ("Bohemian Rhapsody", None)),
    ("play something by Tycho please", ("Tycho", "artist")),
])
def test_clean_query(q, expect):
    assert L.clean_query(q) == expect


def test_plan_quotes_values_and_orders_tiers():
    tiers = L.plan("Bohemian Rhapsody by Queen")
    qs = [t.query for t in tiers]
    assert qs[0].startswith('(%artist% IS "Bohemian Rhapsody by Queen" OR %album artist% IS ')
    assert '%title% IS "Bohemian Rhapsody" AND (%artist% HAS "Queen" OR %album artist% HAS "Queen")' in qs
    assert '* HAS "Bohemian Rhapsody by Queen"' in qs
    assert qs[-1] == '* HAS "bohemian" AND * HAS "rhapsody" AND * HAS "by" AND * HAS "queen"'
    assert all(compile_query(q) for q in qs)                   # the fake evaluator accepts all of them
    assert L.qv('say "hi"  there') == '"say hi there"'
    genre = L.plan("house", "genre")
    assert [t.level for t in genre] == ["exact", "tag"] and "%genre% HAS" in genre[-1].query


def test_interpret_phrase_hits():
    infos = [L.track_info(t) for t in [
        T("file://E:\\m\\Daft Punk - One More Time (mystyk re-spice).wav"),
        T("file://E:\\m\\DAFT PUNK - ONE MORE TIME (WINK EDIT).mp3", "wink", "DAFT PUNK - ONE MORE TIME (WINK EDIT) v2"),
        T("file://E:\\m\\TECHNOLOGIC (NVADRZ REMIX) - DAFT PUNK.wav"),
    ]]
    kind, sel = L.interpret(L.Tier("auto", "", "phrase", "daft punk"), infos, "daft punk")
    assert kind == "artist" and len(sel) == 3                    # not the remix titled 'DAFT PUNK'
    kind, sel = L.interpret(L.Tier("auto", "", "phrase", "one more time"), infos, "one more time")
    assert kind == "track" and L.best_track(sel, "one more time")["artist"] == "Daft Punk"


def test_best_track_prefers_original_over_remix():
    infos = [L.track_info(T("a", "Daft Punk", "One More Time (Remix)")), L.track_info(T("b", "Daft Punk", "One More Time"))]
    assert L.best_track(infos, "one more time")["path"] == "b"
    assert L.best_track(infos, "one more time remix")["path"] == "a"


def test_ambiguous_titles_only_for_different_artists():
    infos = [L.track_info(t) for t in DEFAULT_LIBRARY]
    hello = [i for i in infos if i["title"] == "Hello"]
    assert sorted(L.ambiguous_titles(hello, "hello")) == ["Hello by Adele", "Hello by Lionel Richie"]
    assert L.ambiguous_titles(hello, "hello", artist="Adele") == []


def test_library_index_fuzzy_and_artist_words():
    lib = DEFAULT_LIBRARY + [T(f"file://E:\\x\\{i}.mp3", "Various Artists", f"Track {i}") for i in range(5)] + \
        [T("file://E:\\x\\jp.mp3", "猫 シ Corp.", "Ocean"), T("file://E:\\x\\mix.mp3", "VHS Japan III (Vaporwave Mix)", "Mix")]
    idx = L.LibraryIndex(lib)
    ch, opts, score = idx.fuzzy("daft punks")
    assert ch is not None and ch.kind == "artist" and ch.name == "Daft Punk" and score < 1
    ch, opts, _ = idx.fuzzy("lionel ritchie")
    assert ch is not None and ch.name == "Lionel Richie"
    ch, opts, _ = idx.fuzzy("bohemian rapsody")
    assert ch is not None and ch.kind == "track" and ch.name == "Bohemian Rhapsody"
    ch, opts, _ = idx.fuzzy("zzqx blorp")
    assert ch is None and opts == []
    words = idx.artist_words(30)
    assert words[0] == "Queen" and "Daft Punk" in words
    assert "Various Artists" not in words and not any("(" in w or "猫" in w for w in words)
    assert len(idx.artist_words(2)) == 2


@pytest.mark.parametrize("level,cur,expect", [
    ("up", -10.0, -7.0), ("down", -10.0, -13.0), ("up", -1.0, 0.0), ("max", -20.0, 0.0),
    ("-12 dB", 0.0, -12.0), ("-6", 0.0, -6.0), ("+3 dB", -10.0, -7.0), ("100%", -30.0, 0.0),
])
def test_parse_level(level, cur, expect):
    assert M.parse_level(level, cur) == pytest.approx(expect)


def test_percent_db_roundtrip():
    assert M.pct_to_db(50) == pytest.approx(-12.04, abs=0.01)
    assert M.db_to_pct(M.pct_to_db(37)) == 37
    assert M.pct_to_db(0) == -100.0 and M.db_to_pct(-100) == 0
    assert M.parse_level("loud-ish", 0) is None
