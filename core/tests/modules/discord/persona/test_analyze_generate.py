"""Style stats, profile build (fake Claude), example retrieval, reply generation + guards."""
from __future__ import annotations

import json

import pytest

from connor.modules.discord.persona import analyze, generate, ingest, retrieve, store

from persona_helpers import FakeLLM, make_package, reply_json


async def _import(tmp_path, settings):
    ingest.import_path(make_package(tmp_path / "me", "csv", "me"), settings=settings)
    ingest.import_path(make_package(tmp_path / "vf", "json", "tomfox"), settings=settings)


# ============================================================ stats
async def test_compute_stats(tmp_path, settings):
    await _import(tmp_path, settings)
    st = analyze.compute_stats(store.conversations())
    o = st["overall"]
    assert st["your_messages"] == o["messages"] == 24
    assert o["casing"]["all_lowercase"] > 0.8
    assert o["punctuation"]["no_end_punct"] > 0.7
    laughs = dict(o["laughter"]["top"])
    assert laughs.get("lmao", 0) + laughs.get("lol", 0) >= 4 and "😭" in laughs
    assert "fr" in dict(o["slang_top"]) and "ngl" in dict(o["slang_top"])
    assert st["bursts"]["bursts"] > 0 and st["bursts"]["two"] > 0.3        # replies come in pairs often
    assert set(st["per_friend"]) == {"tomfox", "lulu"}
    assert st["per_friend"]["tomfox"]["reply_latency_s"]["median"] == 40
    brief = analyze.stats_brief(st, "tomfox")
    assert "all-lowercase" in brief and "With tomfox" in brief and "bursts" in brief


async def test_samples_include_context_and_both_friends(tmp_path, settings):
    await _import(tmp_path, settings)
    samples = analyze.build_samples(store.conversations(), max_chars=100000)
    joined = "\n".join(samples)
    assert "with tomfox" in joined and "with lulu" in joined
    assert "tomfox: did u see the patch notes" in joined and "ME: nah whats new" in joined


PROFILE_OUT = """<profile>
# Texting persona: Dana
## Voice & tone
Casual, lowercase ("nah whats new").
</profile>
<friend name="tomfox">Gaming banter, short ("gg wp").</friend>
<friend name="lulu">Softer, more '!!' ("almost!!").</friend>"""


async def test_build_profile_writes_files_and_backs_up_edits(tmp_path, settings):
    await _import(tmp_path, settings)
    llm = FakeLLM([PROFILE_OUT, PROFILE_OUT.replace("Casual", "Very casual")])
    progress = []
    res = await analyze.build_profile(llm, settings, lambda s, p, t: progress.append(s))
    assert res["profile_written"] and sorted(res["friends"]) == ["lulu", "tomfox"]
    assert progress[0] == "load" and progress[-1] == "done"
    call = llm.messages.calls[0]
    assert call["model"] == settings.llm.smart_model
    assert "do NOT characterize" in call["system"] and '<friend name="lulu">' in call["system"]
    assert "ME: nah whats new" in call["messages"][0]["content"]
    assert "Casual, lowercase" in store.read_text(store.profile_path())
    assert "gg wp" in store.read_text(store.friend_notes_path("tomfox"))
    assert store.stats_path().exists()
    # user edits the profile -> next build backs it up before replacing
    store.write_user(store.profile_path(), "# my own edits\n")
    res2 = await analyze.build_profile(llm, settings)
    assert len(res2["backups"]) == 1
    backup = res2["backups"][0]
    assert open(backup, encoding="utf-8").read() == "# my own edits\n"
    assert "Very casual" in store.read_text(store.profile_path())


async def test_build_profile_without_messages_or_key(tmp_path, settings):
    with pytest.raises(ValueError):
        await analyze.build_profile(FakeLLM([]), settings)
    await _import(tmp_path, settings)
    res = await analyze.build_profile(None, settings)
    assert res["profile_written"] is False and res["error"] == "no Anthropic API key"


def test_parse_profile_output_fallback():
    p, f = analyze.parse_profile_output("just text")
    assert p == "just text" and f == {}


# ============================================================ retrieval
async def test_pairs_and_search(tmp_path, settings):
    await _import(tmp_path, settings)
    pairs = retrieve.build_pairs(store.conversations())
    assert any(p.reply == ["lmao not again 😭", "devs hate us fr"] and p.context[-1]["text"] ==
               "they nerfed the sniper again" for p in pairs)
    idx = retrieve.ExampleIndex(pairs)
    hits = idx.search("they nerfed the shotgun now", friend="tomfox", k=3, anchors=2)
    assert hits[0].reply[0] == "lmao not again 😭"
    assert len(hits) <= 5
    text = retrieve.format_examples(hits)
    assert "Example 1 (with tomfox)" in text and "ME: lmao not again" in text
    # empty index
    assert retrieve.ExampleIndex([]).search("x") == []


# ============================================================ generation + guards
def test_guards():
    assert "asked if bot" in generate.check_incoming("wait r u a bot??")
    assert "asked if bot" in generate.check_incoming("is this an auto reply")
    assert "asked if bot" in generate.check_incoming("am i talking to an AI rn")
    assert generate.check_incoming("this bot in my game is cracked") == []
    assert generate.check_incoming("lmao gg") == []
    assert "grief" in generate.check_incoming("my grandma passed away last night")
    assert "money" in generate.check_incoming("can u venmo me 20")
    assert "plans" in generate.check_incoming("wanna meet up saturday")
    assert "conflict" in generate.check_incoming("are you mad at me")
    assert generate.check_output(["as an AI I can't"]) == ["reply mentions AI/bot"]
    assert generate.check_output(["ok ill pay u back tmrw"]) == ["reply makes a commitment"]
    assert generate.check_output(["lmao fr", "gg"]) == []
    assert generate.check_output(["i promise"]) == ["reply makes a commitment"]


def test_parse_and_normalize():
    r = generate.normalize(generate.parse_reply_json('```json\n{"messages": ["a", " ", "b", "c", "d"], '
                                                     '"confidence": 3, "escalate": 0}\n```'))
    assert r.messages == ["a", "b", "c"] and r.confidence == 1.0 and r.escalate is False
    assert generate.normalize({"messages": "solo"}).messages == ["solo"]
    with pytest.raises(ValueError):
        generate.parse_reply_json("no json here")


async def test_generate_reply_bot_question_forces_escalation():
    llm = FakeLLM([reply_json(["nah lol"], 0.95)])
    r = await generate.generate_reply(llm, "m", [{"type": "text", "text": "s"}], "u", incoming_text="r u a bot")
    assert r.escalate and r.messages == [] and "asked if bot" in r.guards


async def test_generate_reply_unparseable_escalates():
    llm = FakeLLM(["sure thing!", "still not json"])
    r = await generate.generate_reply(llm, "m", [], "u", incoming_text="yo")
    assert r.escalate and r.messages == [] and r.confidence == 0.0     # retried once, then gave up


async def test_generate_reply_retries_bad_json():
    r = await generate.generate_reply(FakeLLM(["oops", reply_json(["ok"], 0.8)]), "m", [], "u", incoming_text="yo")
    assert r.messages == ["ok"] and not r.escalate


def test_system_prompt_contents():
    sys_blocks = generate.build_system("Dana", "tomfox", "PROFILE", "FNOTES", "gaming buddy", "STATS", "EXAMPLES")
    s = json.dumps(sys_blocks)
    for part in ("PROFILE", "FNOTES", "gaming buddy", "STATS", "EXAMPLES", "asked if bot", "Never agree"):
        assert part in s
    assert sys_blocks[0]["cache_control"] == {"type": "ephemeral"}
    u = generate.build_user_content("tomfox", [{"author": "them", "text": "yo", "ts": 1}], {"text": "yo"},
                                    "say im busy")
    assert "Newest message from tomfox: yo" in u and "say im busy" in u
