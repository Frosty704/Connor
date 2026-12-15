"""Links and media URLs never reach a voice's examples, the build samples or a reply.

In a .txt or .csv log an attachment is a link inside the text. The helper (connor/personas/links.py) turns each URL into
its kind, import stores that, reading cleans what is already stored (the owner's corpus is never rewritten), the
migration rewrites the voices' example files once, and a reply keeps a link only if the friend just sent it."""
from __future__ import annotations

import json
import time

import pytest
from persona_helpers import reply_json
from test_service import env  # noqa: F401  (a pytest fixture)

from connor.db import db
from connor.modules import migrate
from connor.modules.discord.persona import analyze, generate, ingest, store
from connor.personas import links, retrieve
from connor.personas import store as pstore
from connor.personas import voice as pvoice

CDN = "https://cdn.discordapp.com/attachments/111/222/photo.png?ex=65&is=66&hm=abcd"
VIDEO = "https://media.discordapp.net/attachments/111/222/clip.mp4"
PROXY = "https://images-ext-1.discordapp.net/external/AbC/https/pbs.example.net/media/x?format=jpg&name=large"
TENOR = "https://tenor.com/view/soup-dance-gif-1234"
YT = "https://www.youtube.com/watch?v=abc123"

LOG = (f"[2024-05-01 21:33] Dana: any soup left\n"
       f"[2024-05-01 21:34] Mara: {CDN}\n"
       f"[2024-05-01 21:35] Mara: look at this {TENOR} haha\n"
       f"[2024-05-01 21:36] Dana: ok\n"
       f"[2024-05-01 21:37] Mara: the recipe is on {YT} if you want it\n"
       f"[2024-05-01 21:38] Mara: {VIDEO}\n"
       f"[2024-05-01 21:39] Mara: come eat\n")


def log_file(tmp_path, text=LOG, name="log.txt"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


# --------------------------------------------------------------------------- the helper
@pytest.mark.parametrize("url,tag", [
    (CDN, "[image]"), (PROXY, "[image]"), ("https://cdn.discordapp.com/attachments/1/2/notes.pdf", "[image]"),
    (VIDEO, "[video]"), ("https://cdn.discordapp.com/attachments/1/2/a.MOV?x=1", "[video]"),
    ("https://example.com/a/b.webm", "[video]"), ("https://example.com/p/cat.jpeg", "[image]"),
    (TENOR, "[gif]"), ("https://media.tenor.com/x/y.mp4", "[gif]"), ("https://giphy.com/gifs/abc", "[gif]"),
    ("https://klipy.com/gifs/abc", "[gif]"),
    (YT, "[link]"), ("https://x.com/someone/status/1", "[link]"), ("https://bsky.app/profile/a/post/b", "[link]"),
    ("https://cdn.discordapp.com/something/else", "[link]"),
])
def test_each_url_becomes_its_kind(url, tag):
    assert links.classify(url) == tag
    assert links.scrub(url) == tag and links.media_only(url)


def test_scrub_keeps_the_words_and_the_sentence_end():
    assert links.scrub(f"look {CDN} and {TENOR}.") == "look [image] and [gif]."
    assert links.scrub(f"see ({YT}) ok") == "see ([link]) ok"
    assert links.scrub("<https://example.com/a> lol") == "[link] lol"
    assert links.scrub("cdn.discordapp.com/attachments/1/2/b.jpg") == "[image]"
    assert links.scrub("www.example.com/page now") == "[link] now"
    for plain in ("awww. ok", "no links here", "a.b and c.d", "4:30 pm", ""):
        assert links.scrub(plain) == plain


def test_other_schemes_and_bare_discord_invites_become_a_link():
    assert links.scrub("discord://discord.com/channels/1/2/3") == "[link]"
    assert links.scrub("steam://run/440 now") == "[link] now" and links.scrub("ftp://host/a.txt") == "[link]"
    assert links.scrub("join discord.gg/abc") == "join [link]"
    assert links.scrub("discord.com/invite/abc and discord.com/channels/1/2") == "[link] and [link]"
    assert links.urls_in("see discord.gg/abc.") == ["discord.gg/abc"]


@pytest.mark.parametrize("plain", ["note: 10:30", "ratio 3:1", "a:// is just text", "so :/ whatever", "the a:b://",
                                   "discord.gg is down", "join discord.com today", "see discord.com/support"])
def test_the_broader_scheme_never_eats_ordinary_text(plain):
    assert links.scrub(plain) == plain and not links.has_url(plain)


def test_strip_unheard_drops_other_schemes_and_bare_invites():
    out, n = links.strip_unheard(["discord://discord.com/channels/1/2/3", "join discord.gg/abc", "lol"], [])
    assert out == ["join", "lol"] and n == 2
    out, n = links.strip_unheard(["join discord.gg/abc", "steam://run/440"], ["come discord.gg/abc", "steam://run/440"])
    assert out == ["join discord.gg/abc", "steam://run/440"] and n == 0          # the friend's own stay


def test_a_line_that_is_only_tags_is_media_only():
    assert links.media_only(f"{CDN} {TENOR}") and links.media_only("[attachment]") and links.media_only("[image]")
    assert not links.media_only(f"look {CDN}") and not links.media_only("") and not links.media_only("ok")
    assert links.store_text(CDN) == "[attachment]" and links.store_text(f"x {CDN}") == "x [image]"
    assert links.store_text("plain  text ") == "plain  text "           # no URL: untouched
    assert links.clean_line(CDN) is None and links.clean_line(f"look {CDN}") == "look [image]"
    assert links.clean_line("   ") is None and links.clean_line("ok") == "ok"


# --------------------------------------------------------------------------- import
async def test_a_txt_log_taught_to_a_voice_keeps_no_link(env, tmp_path):
    core, svc, bridge, llm = env
    pid = pstore.create("Mara")["id"]
    res = await svc.import_path(log_file(tmp_path), None, None, "auto", pid)
    raw = pstore.examples_path(pid).read_text(encoding="utf-8")
    assert "http" not in raw and "discordapp" not in raw and "tenor" not in raw and "youtube" not in raw
    assert {r["line"] for r in pstore.read_examples(pid)} == {"look at this [gif] haha",
                                                              "the recipe is on [link] if you want it", "come eat"}
    assert res["media_only"] == 2                          # the picture and the video: counted, never examples
    assert any("line(s) had links" in n for n in res["notes"])
    habits = json.loads(pstore.stats_path(pid).read_text(encoding="utf-8"))
    assert habits["media"]["alone"] == 2 and habits["media"]["with_words"] == 2 and habits["media"]["lines"] == 5
    assert habits["your_messages"] == 3                    # only lines of the person's own words
    assert "link" not in str(habits["overall"]["openers"]) and "link" not in str(habits["overall"]["phrases"])
    assert "Sends a picture, gif, video or link on its own in 40%" in pstore.read_text(pstore.stats_md_path(pid))


def test_preview_and_the_owners_import_store_tags_not_urls(env, tmp_path):
    core, svc, bridge, llm = env
    path = log_file(tmp_path, LOG.replace("Mara", "Dana", 3).replace("Dana: any", "Mara: any").replace(
        "Dana: ok", "Mara: ok"), "mine.txt")
    pv = ingest.preview(path, me=["Dana"], settings=core.settings.s)
    assert all("http" not in s["text"] for s in pv["samples"])
    ingest.import_path(path, None, ["Dana"], "auto", core.settings.s)
    texts = [r["text"] for r in db.query_sync("SELECT text FROM persona_messages WHERE source NOT LIKE 'seed%'")]
    assert texts and not any("http" in t for t in texts)                    # what is stored, not just what is read
    assert "[attachment]" in texts and "look at this [gif] haha" in texts


# --------------------------------------------------------------------------- read time (already stored)
def seed_old_corpus():
    """What the owner's database holds from before: URLs inside the text, as the import left them."""
    t = 1_700_000_000.0
    rows = [("c", "tomfox", "them", "did you see it", t, "1", "txt"),
            ("c", "tomfox", "me", CDN, t + 10, "2", "txt"),
            ("c", "tomfox", "me", f"yeah the recipe is {YT} lol", t + 20, "3", "txt"),
            ("c", "tomfox", "them", f"look {TENOR}", t + 600, "4", "txt"),
            ("c", "tomfox", "me", TENOR, t + 610, "5", "txt"),
            ("c", "tomfox", "me", "ha that one is good", t + 620, "6", "txt")]
    store.insert_messages(rows)


async def test_the_owners_corpus_is_read_clean_and_never_rewritten(core):
    seed_old_corpus()
    stored = [r["text"] for r in store.db.query_sync("SELECT text FROM persona_messages ORDER BY id")]
    assert CDN in stored                                   # the database itself still holds what was imported
    for convs in (store.conversations(), store.conversations(max_per_channel=100)):
        texts = [m["text"] for m in convs["c"]]
        assert not any("http" in t for t in texts)
        assert texts[1] == "[attachment]" and texts[2] == "yeah the recipe is [link] lol" and texts[3] == "look [gif]"
        pairs = retrieve.build_pairs(convs)
        replies = [r for p in pairs for r in p.reply]
        assert replies == ["yeah the recipe is [link] lol", "ha that one is good"]      # nothing that is only a link
        assert not any("http" in c["text"] for p in pairs for c in p.context)
        samples = analyze.build_samples(convs)
        assert samples and not any("http" in s or "[attachment]" in s for s in samples)
        st = analyze.compute_stats(convs)
        assert st["your_messages"] == 2 and st["media"]["alone"] == 2 and "http" not in json.dumps(st)


def test_build_samples_and_stats_clean_raw_rows_too():
    """Rows that never went through the store (a caller's own) are cleaned where they are used."""
    conv = [{"channel_id": "c", "friend": "tomfox", "author": a, "text": t, "ts": 1_700_000_000.0 + i, "msg_id": str(i),
             "source": "t"} for i, (a, t) in enumerate([("them", f"look {CDN}"), ("me", TENOR), ("me", f"so {YT} ok"),
                                                        ("me", CDN)])]
    out = analyze.build_samples({"c": conv}, seed=1)
    joined = "\n".join(out)
    assert "http" not in joined and "ME: so [link] ok" in joined and "tomfox: look [image]" in joined
    assert "ME: [gif]" not in joined and "ME: [image]" not in joined         # a line of only a tag is skipped
    assert analyze.compute_stats({"c": conv})["your_messages"] == 1


def test_a_saved_examples_file_is_read_clean(env):
    pid = pstore.create("Mara")["id"]
    rows = [{"context": f"look {CDN}", "line": "nice one"}, {"context": "", "line": CDN},
            {"context": "", "line": f"watch {YT} later"}, {"context": "hi", "line": "plain line"}]
    pstore.examples_path(pid).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    got = pstore.read_examples(pid)
    assert got == [{"context": "look [image]", "line": "nice one"}, {"context": "", "line": "watch [link] later"},
                   {"context": "hi", "line": "plain line"}]
    idx = pvoice.example_index(pid)
    assert idx is not None
    found = idx.search("watch later nice", k=5, anchors=2)
    assert found and all("http" not in line for p in found for line in p.reply)
    assert "http" not in retrieve.format_examples(found)
    assert pstore.write_examples(pid, rows) == 3 and "http" not in pstore.examples_path(pid).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- the migration
EXAMPLES = [{"context": f"look {CDN}", "line": "nice one"}, {"context": "", "line": CDN},
            {"context": "", "line": f"{TENOR} {PROXY}"}, {"context": "a", "line": f"watch {YT} later"},
            {"context": "b", "line": "watch [link] later"},                 # the same as the one above, once cleaned
            {"context": "", "line": "plain line"}]


def write_voice_file(name="Mara", eol="\r\n", extra=()):
    pid = pstore.create(name)["id"]
    body = eol.join([*(json.dumps(r, ensure_ascii=False) for r in EXAMPLES), *extra]) + eol
    pstore.examples_path(pid).write_bytes(body.encode("utf-8"))
    return pid


def test_the_migration_cleans_every_voice_after_a_backup_and_is_idempotent():
    pid = write_voice_file(extra=("this is not json {",))
    other = write_voice_file("Other", eol="\n")
    path = pstore.examples_path(pid)
    before = path.read_bytes()
    meta_before = {p.name: p.read_bytes() for p in pstore.profile_dir(pid).iterdir() if p.name != "examples.jsonl"}
    me_file = pstore.persona_dir() / "examples.jsonl"                       # the owner's own: not a voice's, never touched
    me_file.parent.mkdir(parents=True, exist_ok=True)
    me_file.write_bytes(b'{"context": "", "line": "https://example.com/x"}\n')

    res = {r["file"]: r for r in migrate.rewrite_example_links()}
    r = res[str(path)]
    assert (r["rows"], r["url_lines"], r["tag_only_dropped"], r["duplicates_dropped"], r["rows_after"]) == (6, 3, 2, 1, 3)
    assert r["rewritten"]
    after = path.read_bytes()
    assert b"http" not in after and b"\r\n" in after and b"\n" not in after.replace(b"\r\n", b"")    # line endings kept
    kept = [json.loads(x) for x in after.decode().split("\r\n") if x.startswith("{")]
    assert [k["line"] for k in kept] == ["nice one", "watch [link] later", "plain line"] and kept[0]["context"] == "look [image]"
    assert b"this is not json {" in after                                   # a line that is not a row stays as it was
    backup = [p for p in path.parent.iterdir() if p.name.startswith("examples.backup-")]
    assert len(backup) == 1 and backup[0].read_bytes() == before            # the copy is the original, byte for byte
    assert {p.name: p.read_bytes() for p in path.parent.iterdir()
            if p.name != "examples.jsonl" and not p.name.startswith("examples.backup-")} == meta_before
    assert b"\r\n" not in pstore.examples_path(other).read_bytes() and b"http" not in pstore.examples_path(other).read_bytes()
    assert me_file.read_bytes() == b'{"context": "", "line": "https://example.com/x"}\n'

    again = migrate.rewrite_example_links()                                 # a second run: nothing changes, no new copy
    assert not any(x["rewritten"] for x in again) and path.read_bytes() == after
    assert len([p for p in path.parent.iterdir() if p.name.startswith("examples.backup-")]) == 1


def test_the_migration_is_a_step_that_runs_once_at_start(monkeypatch):
    assert "persona_example_links" in migrate.ALL_STEPS
    pid = write_voice_file()
    raw = {"modules": {"migrated": [s for s in migrate.ALL_STEPS if s != "persona_example_links"]}}
    path = pstore.examples_path(pid).parent.parent.parent / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw), encoding="utf-8")
    assert migrate.migrate_raw(raw, path) is True
    assert b"http" not in pstore.examples_path(pid).read_bytes()
    assert "persona_example_links" in raw["modules"]["migrated"]
    assert migrate.migrate_raw(raw, path) is False                          # recorded: it never runs again


# --------------------------------------------------------------------------- the reply guard
def reply_of(*msgs):
    return generate.Reply(list(msgs), 0.9, False, "")


def test_finish_reply_strips_a_link_the_friend_did_not_send(env):
    core, svc, bridge, llm = env
    out = svc._finish_reply(reply_of(f"here {CDN}", "lol", TENOR, f"{YT}"), [], {"unicode_rate": 0.0}, heard=[])
    assert out.messages == ["here", "lol"] and "links removed" in out.guards
    out = svc._finish_reply(reply_of(f"yeah {YT} is wild", f"also {CDN}"), [], {"unicode_rate": 0.0},
                            heard=[f"did you see {YT}."])
    assert out.messages == [f"yeah {YT} is wild", "also"]                   # the friend's own link stays, nothing else


async def test_a_generated_reply_never_carries_a_corpus_link(env):
    core, svc, bridge, llm = env
    f = svc.find_friend("tomfox")
    llm.messages.responder = lambda kw: reply_json([f"lol {CDN}", "that is fair", TENOR], 0.9)
    r = await svc.generate(f, [{"author": "them", "text": "yo", "ts": time.time() - 5},
                               {"author": "me", "text": f"my own pic {VIDEO}", "ts": time.time() - 4}],
                           {"text": "what do you think", "ts": time.time()})
    assert r.messages == ["lol", "that is fair"] and "links removed" in r.guards
    assert svc.heard_texts([{"author": "me", "text": VIDEO}], {"text": "x"}) == ["x"]       # the owner's own lines don't count
    llm.messages.responder = lambda kw: reply_json([f"same as yours {YT}"], 0.9)
    r = await svc.generate(f, [], {"text": f"have you seen {YT}", "ts": time.time()})
    assert r.messages == [f"same as yours {YT}"] and "links removed" not in r.guards      # the friend just sent it
