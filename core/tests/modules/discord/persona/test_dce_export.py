"""DiscordChatExporter files: its PlainText export is read as what it is (two people, not 'Originally sent'), a cut-off
.json keeps every complete message and says so, a line like 'Originally sent: <date>' is never an author in any text
format, and importing the same file into a voice again replaces what it added before. Synthetic files only."""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime

import pytest
from persona_helpers import FakeBridge, FakeLLM, make_service

from connor.modules.discord.persona import ingest, store
from connor.personas import store as pstore
from connor.personas.service import PersonasService

CDN = "https://cdn.discordapp.com/attachments/111/222"
BANNER = ("==============================================================\n"
          "Guild: Direct Messages\nChannel: Direct Messages - Pat\n"
          "==============================================================\n\n")
DCE = BANNER + f"""[11/15/2024 5:50 AM] Pat
any soup left

[11/15/2024 5:51 AM] Quinn
plenty, mark me
and some bread too

[11/15/2024 5:52 AM] Pat
{{Attachments}}
{CDN}/pic.png?ex=abc&hm=def

[11/15/2024 5:53 AM] Quinn
come eat, look at this
{{Attachments}}
{CDN}/clip.mp4?ex=1

{{Embed}}
A page title
https://example.org/page
A description

with a second paragraph

[11/15/2024 5:54 AM] Pat (pinned)
on my way
{{Reactions}}
:thumbsup: (1)

[11/15/2024 5:55 AM] Quinn
{{Stickers}}
https://media.discordapp.net/stickers/9.png

[11/15/2024 5:56 AM] Pat
{{Forwarded Message}}
Originally sent: 11/10/2024 5:52 AM
words some third person wrote
{{Attachments}}
{CDN}/third.png

[11/15/2024 5:57 AM] Quinn
good and hot
{{Forwarded Message}}
Originally sent: 11/11/2024 6:00 AM
more words of the third person

==============================================================
Exported 8 message(s)
==============================================================
"""


def parse(text: str, name: str = "export.txt") -> ingest.Parsed:
    return ingest.parse_file_bytes(name, text.encode("utf-8"))


def authors(p: ingest.Parsed) -> Counter:
    return Counter(r.author for r in p.records)


# ============================================================ A: the PlainText export
def test_dce_plain_text_is_two_people_with_their_own_counts():
    p = parse(DCE)
    assert p.format == "txt_dce"
    assert authors(p) == {"Pat": 3, "Quinn": 3}               # a pinned header is still Pat; a sticker-only and a forward-only message are dropped
    texts = [r.text for r in p.records]
    assert "any soup left" in texts and "plenty, mark me\nand some bread too" in texts
    blob = "\n".join(texts)
    for gone in ("third person", "Originally sent", "A page title", "second paragraph", "thumbsup", "stickers"):
        assert gone not in blob


def test_dce_forwarded_messages_are_left_out_and_counted():
    p = parse(DCE)
    assert any(n.startswith("2 forwarded messages left out") for n in p.notes)
    assert "good and hot" in [r.text for r in p.records]      # its own words stay; only what was forwarded goes
    assert not any(r.author == "Pat" and "third" in r.text for r in p.records)


def test_dce_stamps_read_month_first_with_am_pm_and_day_first_on_a_24_hour_clock():
    us = parse(BANNER + "[11/15/2024 5:50 PM] Pat\nhi\n")
    assert datetime.fromtimestamp(us.records[0].ts) == datetime(2024, 11, 15, 17, 50)
    uk = parse(BANNER + "[15/11/2024 17:50] Pat\nhi\n\n[03/04/2024 09:00] Quinn\nyo\n")
    assert datetime.fromtimestamp(uk.records[0].ts) == datetime(2024, 11, 15, 17, 50)
    assert datetime.fromtimestamp(uk.records[1].ts) == datetime(2024, 4, 3, 9, 0)       # settled by the 15 elsewhere
    assert uk.mapping["dce_date_order"] == "dmy"


def test_dce_an_older_author_form_is_listed_as_it_is_not_guessed_into_another_person():
    p = parse(BANNER + "[11/15/2024 5:50 AM] Pat\nhi\n\n[11/15/2024 5:51 AM] Sam#1234\nhello\n\n[11/15/2024 5:52 AM] Quinn\nyo\n")
    assert p.format == "txt_dce" and set(authors(p)) == {"Pat", "Sam#1234", "Quinn"}


def test_dce_preview_shows_the_two_real_people_and_tags_the_attachments(settings, tmp_path):
    f = tmp_path / "Direct Messages - Pat.txt"
    f.write_text(DCE, encoding="utf-8")
    pv = ingest.preview(f, settings=settings, samples=50)
    assert pv["format"] == "txt_dce" and pv["authors"] == {"Pat": 3, "Quinn": 3}
    assert "Originally sent" not in pv["authors"]
    sample = [s["text"] for s in pv["samples"]]
    assert "[attachment]" in sample                            # a message that was only a picture
    assert "come eat, look at this\n[video]" in sample         # a link inside words is the kind of thing it was
    assert not any("cdn.discordapp.com" in t for t in sample)


async def test_dce_into_a_voice_teaches_only_the_ticked_person(core, tmp_path, _stop):
    svc, pid = await _svc_and_voice(core)
    f = tmp_path / "Direct Messages - Pat.txt"
    f.write_text(DCE, encoding="utf-8")
    res = await svc.import_path(str(f), None, ["Quinn"], "auto", pid)
    lines = {r["line"] for r in pstore.read_examples(pid)}
    assert res["format"] == "txt_dce" and res["replaced"] == 0
    assert "plenty, mark me and some bread too" in lines and "good and hot" in lines
    assert not any("soup" in line or "my way" in line or "third" in line for line in lines)   # Pat's and the forward


# ============================================================ B: a label is never an author
FORWARD_LINE = "Originally sent: 11/15/2024 5:52 AM"
LABELLED = {
    "bracketed": f"[2024-05-01 21:33] Dana: hi\n[2024-05-01 21:34] Mara: yo\n{FORWARD_LINE}\n{FORWARD_LINE}\n",
    "discord_copy": ("Dana — 05/01/2024 9:33 PM\nhi\n" + FORWARD_LINE + "\nwords a third person wrote\nMara — 05/01/2024 9:34 PM\nyo\n"
                     + FORWARD_LINE + "\nmore words\nDana — 05/01/2024 9:35 PM\nok\n"),
    "name_colon": f"Dana: hi\nMara: yo\n{FORWARD_LINE}\nDana: ok\n{FORWARD_LINE}\nMara: sure\n{FORWARD_LINE}\n",
    "two_line": "Dana\n05/01/2024 9:33 PM\nhi\nOriginally sent\n11/15/2024 5:52 AM\nwords a third person wrote\nMara\n05/01/2024 9:34 PM\nyo\n",
    "dce": BANNER + f"[11/15/2024 5:50 AM] Pat\nhi\n\n[11/15/2024 5:51 AM] Quinn\n{FORWARD_LINE}\nyo\n",
}


@pytest.mark.parametrize("kind", sorted(LABELLED))
def test_originally_sent_is_never_an_author_in_any_text_parser(kind):
    p = parse(LABELLED[kind])
    names = {(r.author or "") for r in p.records}
    assert not [a for a in names if a.lower().startswith("originally sent") or a.endswith(":")], (p.format, names)
    assert len(names - {""}) >= 2                              # the two real people are still found


def test_a_name_that_ends_in_a_colon_is_a_label_not_a_person():
    assert not ingest._is_label("Originally sent:") and not ingest._is_label("Note:")
    assert not ingest._is_label("originally   sent") and ingest._is_label("Mara")


# ============================================================ C: a cut-off .json
def _dce_json(n: int = 5) -> str:
    msgs = [{"id": str(1000 + i), "type": "Default", "timestamp": f"2024-11-{10 + i:02d}T10:00:00.000+00:00",
             "content": f"line number {i}", "author": {"id": str(1 + i % 2), "name": "Pat" if i % 2 == 0 else "Quinn"},
             "attachments": [], "reactions": []} for i in range(n)]
    doc = {"guild": {"id": "0", "name": "Direct Messages"}, "channel": {"id": "55", "type": "DirectTextChat", "name": "Pat"},
           "dateRange": {"after": None, "before": None}, "exportedAt": "2025-01-26T00:00:00+00:00", "messages": msgs,
           "messageCount": n}
    return json.dumps(doc, indent=2)


def test_a_cut_off_dce_json_keeps_every_complete_message_and_says_so():
    full = _dce_json(5)
    assert ingest.parse_file_bytes("x.json", full.encode()).notes == []         # whole, nothing to say
    cut = full[:full.index('"line number 4"') + 7]                                # the fifth message stops half way
    p = ingest.parse_file_bytes("x.json", cut.encode())
    assert p.format == "discordchatexporter_json" and len(p.records) == 4
    assert p.notes == ["This export is cut off after 4 messages (last 2024-11-13). Export it again to get the rest."]
    assert authors(p) == {"Pat": 2, "Quinn": 2}


def test_a_cut_off_dce_json_reaches_the_preview_notes(settings, tmp_path):
    f = tmp_path / "dm.json"
    f.write_text(_dce_json(6)[:-300], encoding="utf-8")
    pv = ingest.preview(f, settings=settings)
    assert pv["messages"] >= 3 and any("This export is cut off after" in n and "Export it again" in n for n in pv["notes"])


def test_a_json_with_no_complete_message_says_cut_off_or_damaged_not_just_invalid():
    cut = _dce_json(2)
    for text in (cut[:cut.index('"messages"') + 40], "{ this is not json at all", '[{"content": "x"'):
        p = ingest.parse_file_bytes("x.json", text.encode())
        assert p.records == [] and any("cut off or damaged" in n for n in p.notes), (text[:30], p.notes)


# ============================================================ D: importing again replaces
async def _svc_and_voice(core):
    """The persona service on a stub bridge and model, and a new voice. The service registers itself for the Voices tab
    while it runs, so a test that uses this stops it again (the `_stop` fixture)."""
    svc = await make_service(core, FakeBridge(), FakeLLM(lambda kw: "x"))
    ps = PersonasService(core)
    core.services["personas"] = ps
    core.settings.update({"persona": {"auto_compile": False}})
    return svc, pstore.create("Quinn")["id"]


@pytest.fixture
async def _stop(core):
    yield
    svc = core.services.get("persona")
    if svc is not None:
        await svc.stop()


def _log(tmp_path, name, lines):
    p = tmp_path / name
    p.write_text("".join(f"[2024-05-01 21:{30 + i}] {who}: {text}\n" for i, (who, text) in enumerate(lines)), encoding="utf-8")
    return str(p)


FILE_A = [("Dana", "any soup left"), ("Mara", "plenty, mark me"), ("Dana", "nice one"), ("Mara", "come eat")]
FILE_B = [("Dana", "bread?"), ("Mara", "fresh from the oven")]


async def test_importing_a_file_again_replaces_what_it_added_and_says_so(core, tmp_path, _stop):
    svc, pid = await _svc_and_voice(core)
    a, b = _log(tmp_path, "a.txt", FILE_A), _log(tmp_path, "b.txt", FILE_B)
    first = await svc.import_path(a, None, ["Mara"], "auto", pid)
    await svc.import_path(b, None, ["Mara"], "auto", pid)
    assert first["replaced"] == 0
    before = {r["line"] for r in pstore.read_examples(pid)}
    assert before == {"plenty, mark me", "come eat", "fresh from the oven"}
    # the same file again, now with the other person ticked: its old lines go, the other file's stay
    again = await svc.import_path(a, None, ["Dana"], "auto", pid)
    assert again["replaced"] == 2 and again["notes"][0] == "Replaced 2 earlier messages from this file."
    assert {r["line"] for r in pstore.read_examples(pid)} == {"any soup left", "nice one", "fresh from the oven"}
    assert again["examples"] == 3 and again["added"] == 2
    twice = await svc.import_path(a, None, ["Dana"], "auto", pid)
    assert twice["replaced"] == 2 and twice["examples"] == 3                      # never doubles


async def test_lines_an_older_version_saved_cannot_be_told_apart_and_the_import_says_to_clear_first(core, tmp_path, _stop):
    svc, pid = await _svc_and_voice(core)
    a = _log(tmp_path, "a.txt", FILE_A)
    pstore.write_examples(pid, [{"context": "", "line": "old line from both sides"}])      # no `src`: an older import
    meta = pstore.load_meta(pid)
    meta["imports"] = [{"ts": 1.0, "source": "a.txt", "format": "txt_discord_copy", "who": "x", "messages": 1, "added": 1}]
    pstore.save_meta(pid, meta)
    res = await svc.import_path(a, None, ["Mara"], "auto", pid)
    assert res["replaced"] == 0 and "Clear this voice’s imported messages" in res["notes"][0]
    assert "old line from both sides" in {r["line"] for r in pstore.read_examples(pid)}


async def test_clear_takes_the_imported_lines_and_habits_off_one_voice_and_keeps_a_copy(core, tmp_path, _stop):
    svc, pid = await _svc_and_voice(core)
    other = pstore.create("Other")["id"]
    await svc.import_path(_log(tmp_path, "a.txt", FILE_A), None, ["Mara"], "auto", pid)
    await svc.import_path(_log(tmp_path, "a.txt", FILE_A), None, ["Mara"], "auto", other)
    store.insert_messages([("c", "tomfox", "me", "owner line", 1_700_000_100.0, "9", "t")])
    owner = store.all_messages()
    res = await core.hub.handlers["persona.import.clear"]({"profile": pid}, None)
    assert res["cleared"] == 2 and res["backup"].startswith("examples.backup-")
    assert pstore.read_examples(pid) == [] and not pstore.stats_path(pid).exists()
    assert pstore.load_meta(pid)["imports"] == [] and pstore.load_meta(pid)["examples"] == 0
    assert (pstore.examples_path(pid).parent / res["backup"]).read_text(encoding="utf-8").count("\n") == 2
    assert len(pstore.read_examples(other)) == 2 and store.all_messages() == owner       # nothing else touched
    assert (await core.hub.handlers["persona.import.clear"]({"profile": "me"}, None))["ok"] is False


# ============================================================ E: DCE detection never takes over a chat log
def test_a_bracketed_log_with_three_system_lines_is_still_a_bracketed_log():
    chat = [f"[2024-05-01 21:{10 + i}] {'Dana' if i % 2 else 'Mara'}: line {i}" for i in range(8)]
    system = [f"[2024-05-01 21:{30 + i}] Dana joined the call" for i in range(3)]
    text = "\n".join(chat[:4] + system + chat[4:]) + "\n"
    assert not ingest._looks_like_dce(text.splitlines())       # detection itself, not just what the fallback rescues
    p = parse(text)
    assert p.format == "txt_bracketed"
    assert len([r for r in p.records if r.author in ("Dana", "Mara")]) == 8
    # long messages push the share of `[time] name: text` lines under a third; the colon-less headers are still a minority
    body = "".join(f"more words {k}\n" for k in range(9))
    longer = "".join(f"{h}\n{body}" for h in chat[:4] + system)
    assert not ingest._looks_like_dce(longer.splitlines())
    assert parse(longer).format != "txt_dce"


def test_a_bracketed_log_with_no_space_after_the_colon_is_not_dce():
    text = "".join(f"[2024-05-01 21:{10 + i}] a:b {i}\n" for i in range(10))
    assert not ingest._looks_like_dce(text.splitlines())
    p = parse(text)
    assert p.format != "txt_dce" and p.format == "txt_bracketed" and len(p.records) == 10


def test_a_whatsapp_style_log_with_three_system_lines_is_not_dce_and_keeps_its_records():
    chat = [f"[15/11/2024, 17:{10 + i}:00] {'Pat' if i % 2 else 'Quinn'}: hello {i}" for i in range(8)]
    system = [f"[15/11/2024, 17:{30 + i}:00] Messages and calls are end-to-end encrypted" for i in range(3)]
    text = "\n".join(system[:1] + chat + system[1:]) + "\n"
    assert not ingest._looks_like_dce(text.splitlines())
    p = parse(text)
    assert p.format != "txt_dce" and len(p.records) > 0
    assert {r.author for r in p.records} >= {"Pat", "Quinn"}


def test_a_dce_read_that_gives_no_records_falls_back_to_the_other_text_parsers():
    chat = "Dana: hi\nMara: yo\nDana: ok\nMara: sure\nDana: soup\nMara: bread\n"
    headers = "".join(f"[11/15/2024 5:5{i} AM] Pat\n" for i in range(3))        # three plain headers, nothing under them
    assert ingest._looks_like_dce((chat + headers).splitlines())               # read as DCE ...
    p = parse(chat + headers)
    assert p.format == "txt_name_colon" and len(p.records) == 6                # ... nothing came out, so the others tried
    assert {r.author for r in p.records} == {"Dana", "Mara"}
    # a banner and a header with nothing under it stay an empty DCE file, not one message per banner line
    empty = parse(BANNER + "[11/15/2024 5:50 AM] Pat\n")
    assert empty.format == "txt_dce" and empty.records == []
