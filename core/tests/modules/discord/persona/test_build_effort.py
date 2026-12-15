"""The effort of Build from messages (You and every voice): Quick, Normal (the build as it always was) and Thorough.

No model is called: every client here is a stub that records what it was sent."""
from __future__ import annotations

import asyncio
import json
import os
import re
from types import SimpleNamespace

import pytest
from persona_helpers import FakeBridge, FakeLLM, make_service
from test_voice_teach import HeldLLM, owner_state, seed_owner

from connor import llm
from connor.modules.discord.persona import analyze, store
from connor.personas import store as pstore
from connor.personas.service import PersonasService

PROFILE_REPLY = ("<profile>\n# Texting persona: Dana\n## Voice & tone\n- Short and warm.\n## Mechanics\n"
                 "- Lowercase, no end marks.\n</profile>\n<friend name=\"tomfox\">Banter (\"gg wp\").</friend>")
VOICE_REPLY = "<profile>\n# Texting persona: Mara\n## Voice & tone\n- Short and warm.\n</profile>"


@pytest.fixture(autouse=True)
async def _stop_the_service(core):
    yield
    svc = core.services.get("persona")
    if svc is not None:
        await svc.stop()


def responder(reply=PROFILE_REPLY):
    """Notes for a part of a Thorough build, the profile for anything else."""
    def answer(kw):
        m = re.search(r"reading part (\d+) of", kw["system"])
        return f"NOTE-MARK-{m.group(1)}\n- a pattern (\"gg wp\")" if m else reply
    return answer


def fill_you(per_friend: int, friends=("tomfox", "lulu")) -> None:
    """A corpus of your own: pairs of a friend's line and yours, each a snippet of its own."""
    rows = []
    for f in friends:
        for i in range(per_friend):
            ts = 1_700_000_000.0 + i * 600
            rows.append((f"ch-{f}", f, "them", f"question {i} about the soup pot and the bread", ts, f"{f}-t{i}", "t"))
            rows.append((f"ch-{f}", f, "me", f"line {i} about the soup pot and the {i % 7} loaves", ts + 30, f"{f}-m{i}", "t"))
    store.insert_messages(rows)


def fill_voice(pid: str, lines: int) -> None:
    pstore.write_examples(pid, [{"context": f"what about the soup pot number {i}", "line": f"line {i} about the pot and the {i % 7} loaves"}
                                for i in range(lines)])


def sent_snippets(user: str) -> list[str]:
    """The snippets of a sent message: its first block is the heading, and a snippet has no blank line inside."""
    return user.split("\n\n")[1:] if "\n\n" in user else []


def snippet_chars(user: str) -> int:
    body = user.split("## Notes from reading")[0] if "## Notes from reading" in user else user
    return sum(len(s) for s in body.split("\n\n")[1:] if s.startswith("--- "))


async def voice_service(core, reply=VOICE_REPLY, llm_=None, lines=0):
    client = llm_ or FakeLLM(responder(reply))
    svc = await make_service(core, FakeBridge(), client)
    ps = PersonasService(core)
    ps.llm_client = client
    core.services["personas"] = ps
    core.settings.update({"persona": {"auto_compile": False}})
    pid = pstore.create("Mara")["id"]
    if lines:
        fill_voice(pid, lines)
    return svc, pid, client


# --------------------------------------------------------------------------- Normal is the build as it always was
async def test_normal_on_you_sends_exactly_what_the_build_always_sent(settings):
    fill_you(40)
    llm_ = FakeLLM(responder())
    res = await analyze.build_profile(llm_, settings)                      # no effort named: Normal
    assert res["effort"] == "normal" and res["calls"] == 1 and len(llm_.messages.calls) == 1
    (call,) = llm_.messages.calls
    # what it was built from before there was an effort: the same primitives, put together the old way
    convs = store.conversations()
    st = analyze.compute_stats(convs)
    friends = sorted(f for f, v in st["per_friend"].items() if v["messages"] >= 5)
    samples = analyze.build_samples(convs)
    me = settings.general.user_name
    user = (f"## Measured statistics of {me}'s messages ({st['your_messages']} messages)\n" + analyze.stats_brief(st) + "\n\n"
            + "\n".join(analyze.stats_brief(st, f).splitlines()[-1] for f in friends if analyze.stats_brief(st, f)) + "\n\n"
            + f"## Conversation snippets ({len(samples)}; ME = {me})\n\n" + "\n\n".join(samples))
    assert set(call) == {"model", "max_tokens", "system", "messages"}       # no effort field, no thinking field, no timeout
    assert call["model"] == llm.smart(settings)
    assert call["max_tokens"] == analyze.max_tokens_for(len(friends))
    assert call["system"] == analyze.PROFILE_SYSTEM.format(
        me=me, friend_blocks="\n".join(analyze.FRIEND_BLOCK.format(name=f, me=me) for f in friends))
    assert call["messages"] == [{"role": "user", "content": user}]
    assert 0 < sum(len(s) for s in samples) <= analyze.NORMAL_CHARS


def voice_draw(convs, budget: int) -> list[str]:
    """A voice's samples at a level whose budget is `budget`, drawn by hand from build_samples: every burst up to the generous
    counts, and when that is more than the budget the same draw again with the counts scaled to it."""
    big = analyze.build_samples(convs, max_chars=10 ** 9, recent=1000, random_n=4000, ctx_n=1, me_label="Mara")
    total = sum(len(s) for s in big)
    if total <= budget:
        return big
    want = len(big) * budget / total * 0.97
    return analyze.build_samples(convs, max_chars=budget, recent=max(1, int(want / 5)), random_n=max(1, int(want * 4 / 5)),
                                 ctx_n=1, me_label="Mara")


async def test_normal_on_a_voice_sends_the_request_it_always_sent_with_samples_that_fill_its_budget(core):
    svc, pid, client = await voice_service(core, lines=700)
    res = await core.hub.handlers["persona.build"]({"wait": True, "profile": pid}, None)
    assert res["effort"] == "normal" and res["calls"] == 1
    (call,) = client.messages.calls
    rows = pstore.read_examples(pid)
    convs = analyze.example_convs(rows)
    st = pstore.read_stats(pid) or analyze.compute_stats(convs)
    samples = voice_draw(convs, analyze.NORMAL_CHARS)
    assert 0.9 * analyze.NORMAL_CHARS < sum(len(s) for s in samples) <= analyze.NORMAL_CHARS
    user = (f"## Measured statistics of Mara's messages ({(st.get('overall') or {}).get('messages', len(rows))} messages)\n"
            + analyze.stats_brief(st) + "\n\n" + f"## Conversation snippets ({len(samples)}; ME = Mara)\n\n" + "\n\n".join(samples))
    assert set(call) == {"model", "max_tokens", "system", "messages"}
    assert call["model"] == llm.smart(core.settings.s) and call["max_tokens"] == analyze.BASE_MAX_TOKENS
    assert call["system"] == analyze.PROFILE_SYSTEM.format(me="Mara", friend_blocks="")
    assert call["messages"] == [{"role": "user", "content": user}]


# --------------------------------------------------------------------------- Quick
async def test_quick_uses_the_fast_model_one_call_and_a_smaller_sample(settings):
    fill_you(400)
    normal, quick = FakeLLM(responder()), FakeLLM(responder())
    await analyze.build_profile(normal, settings, effort="normal")
    res = await analyze.build_profile(quick, settings, effort="quick")
    assert res["effort"] == "quick" and res["calls"] == 1 and len(quick.messages.calls) == 1
    n, q = normal.messages.calls[0], quick.messages.calls[0]
    assert q["model"] == llm.fast(settings) and n["model"] == llm.smart(settings)
    assert q["model"] != n["model"]
    qc, nc = snippet_chars(q["messages"][0]["content"]), snippet_chars(n["messages"][0]["content"])
    assert 0 < qc <= analyze.QUICK_CHARS and qc < nc <= analyze.NORMAL_CHARS
    assert q["max_tokens"] == n["max_tokens"]
    extra = llm.quick_options(llm.fast(settings), "low")
    assert extra and {k: q[k] for k in extra} == extra                      # low effort, thinking off where the model has that
    assert set(q) == {"model", "max_tokens", "system", "messages", *extra} and "timeout" not in q


async def test_quick_on_a_voice_uses_the_fast_model(core):
    svc, pid, client = await voice_service(core, lines=700)
    res = await core.hub.handlers["persona.build"]({"wait": True, "profile": pid, "effort": "quick"}, None)
    assert res["effort"] == "quick" and res["model"] == str(llm.fast(core.settings.s))
    (call,) = client.messages.calls
    assert call["model"] == llm.fast(core.settings.s) and call["output_config"] == {"effort": "low"}
    assert snippet_chars(call["messages"][0]["content"]) <= analyze.QUICK_CHARS


# --------------------------------------------------------------------------- Thorough
async def test_thorough_on_you_reads_four_parts_then_writes_once(settings):
    fill_you(1200)
    llm_ = FakeLLM(responder())
    events = []
    res = await analyze.build_profile(llm_, settings, lambda s, p, t: events.append((s, t)), effort="thorough")
    calls = llm_.messages.calls
    assert res["effort"] == "thorough" and res["calls"] == 5 == len(calls) and res["profile_written"]
    maps, reduce = calls[:4], calls[4]
    smart = llm.smart(settings)
    opts = llm.quick_options(smart, "high", thinking=True)
    assert opts == {"output_config": {"effort": "high"}}                    # high effort, and the model's own thinking is left on
    for i, c in enumerate(maps, 1):
        assert c["model"] == smart and c["output_config"] == {"effort": "high"} and "thinking" not in c
        assert f"part {i} of 4" in c["system"] and f"## Part {i} of 4" in c["messages"][0]["content"]
        assert c["max_tokens"] == analyze.MAP_MAX_TOKENS and c["timeout"] == analyze.THOROUGH_TIMEOUT_S
        assert 0 < snippet_chars(c["messages"][0]["content"]) <= analyze.THOROUGH_PART_CHARS    # never over one part's budget
    total = sum(snippet_chars(c["messages"][0]["content"]) for c in maps)
    assert 3 * analyze.THOROUGH_PART_CHARS < total <= analyze.THOROUGH_CHARS
    # the parts are different slices of the messages
    bodies = [c["messages"][0]["content"] for c in maps]
    assert len(set(bodies)) == 4
    # the writing call: the notes of every part and a small sample, the profile template, room for thinking
    ru = reduce["messages"][0]["content"]
    assert all(f"### Part {i}\nNOTE-MARK-{i}" in ru for i in range(1, 5))
    assert "## A small sample of the real messages" in ru and "## Measured statistics" in ru
    assert "<profile>" in reduce["system"] and "NOTES, made by reading 4 separate parts" in reduce["system"]
    assert reduce["output_config"] == {"effort": "high"} and reduce["timeout"] == analyze.THOROUGH_TIMEOUT_S
    friends = ["lulu", "tomfox"]
    assert reduce["max_tokens"] == analyze.max_tokens_for(len(friends)) + analyze.THINK_ROOM > analyze.max_tokens_for(len(friends))
    small = sum(len(s) for s in ru.split("## A small sample of the real messages")[1].split("\n\n")[1:])
    assert 0 < small <= analyze.REDUCE_SAMPLE_CHARS
    # progress says each stage, in order; usage is the sum of every call (the stub reports 100 in and 20 out)
    stages = [s for s, _ in events]
    assert stages[:3] == ["load", "stats", "sample"] and stages[-1] == "done"
    assert [t for s, t in events if s == "map"] == [f"Reading part {i} of 4" for i in range(1, 5)]
    assert [t for s, t in events if s == "reduce"] == ["Writing the profile"]
    assert res["usage"] == {"input_tokens": 500, "output_tokens": 100}
    assert "Short and warm." in store.read_text(store.profile_path()) and "note" not in res


async def test_thorough_on_a_voice_says_the_voice_is_written(core):
    svc, pid, client = await voice_service(core, lines=3000)
    res = await core.hub.handlers["persona.build"]({"wait": True, "profile": pid, "effort": "thorough"}, None)
    assert res["calls"] == 5 and res["profile"] == pid and res["profile_written"]
    ev = [e for t, e in core.events if t == "persona.progress"]
    assert all(e.get("profile") == pid for e in ev)
    assert [e["text"] for e in ev if e["stage"] == "map"] == [f"Reading part {i} of 4" for i in range(1, 5)]
    assert [e["text"] for e in ev if e["stage"] == "reduce"] == ["Writing the voice"] and ev[-1]["stage"] == "result"
    for c in client.messages.calls[:4]:
        assert snippet_chars(c["messages"][0]["content"]) <= analyze.THOROUGH_PART_CHARS
    assert client.messages.calls[4]["max_tokens"] == analyze.BASE_MAX_TOKENS + analyze.THINK_ROOM
    assert pstore.load_meta(pid)["built"]["effort"] == "thorough"
    assert "Short and warm." in pstore.read_text(pstore.master_path(pid))


async def test_fewer_messages_than_thorough_can_use_are_said_and_used(settings):
    fill_you(95)                                              # a middling import: more than one part, fewer than four
    llm_ = FakeLLM(responder())
    events = []
    res = await analyze.build_profile(llm_, settings, lambda s, p, t: events.append(t), effort="thorough")
    parts = res["calls"] - 1
    assert 1 < parts < 4 and len(llm_.messages.calls) == parts + 1
    assert res["note"] in events and f"in {parts} parts, not 4" in res["note"] and "Thorough reads up to 180,000" in res["note"]
    sent = sum(snippet_chars(c["messages"][0]["content"]) for c in llm_.messages.calls[:parts])
    assert f"only {sent:,} characters" in res["note"]         # all that there is, and the note says how much
    tiny_core = llm_.messages.calls[0]
    assert snippet_chars(tiny_core["messages"][0]["content"]) <= analyze.THOROUGH_PART_CHARS


async def test_a_small_import_is_read_in_one_go_at_high_effort(settings):
    from persona_helpers import make_package
    from connor.modules.discord.persona import ingest
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        ingest.import_path(make_package(Path(d) / "me", "csv", "me"), settings=settings)
    llm_ = FakeLLM(responder())
    res = await analyze.build_profile(llm_, settings, effort="thorough")
    (call,) = llm_.messages.calls
    assert res["calls"] == 1 and "in one go" in res["note"] and "only" in res["note"]
    assert call["output_config"] == {"effort": "high"} and call["timeout"] == analyze.THOROUGH_TIMEOUT_S
    assert call["max_tokens"] == analyze.max_tokens_for(2) + analyze.THINK_ROOM
    assert "## Conversation snippets" in call["messages"][0]["content"]        # one call, no notes step


async def test_the_one_call_thorough_path_is_asked_once_more_when_it_is_cut_off_empty(settings):
    from persona_helpers import make_package
    from connor.modules.discord.persona import ingest
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        ingest.import_path(make_package(Path(d) / "me", "csv", "me"), settings=settings)
    # the thinking took every token: no text at all, then the profile on the second ask
    client = ScriptLLM(lambda kw, n: ("", "max_tokens") if n == 1 else (PROFILE_REPLY, "end_turn"))
    res = await analyze.build_profile(client, settings, effort="thorough")
    first, retry = client.calls
    assert res["calls"] == 2 and res["profile_written"] and "in one go" in res["note"]
    off = llm.quick_options(llm.smart(settings), "high")
    assert off and "thinking" in off and "thinking" not in first
    assert {k: retry[k] for k in off} == off and retry["timeout"] == analyze.THOROUGH_TIMEOUT_S
    assert retry["system"] == first["system"] and retry["messages"] == first["messages"] and retry["max_tokens"] == first["max_tokens"]
    assert "Short and warm." in store.read_text(store.profile_path())
    # Normal and Quick stay one plain call: nothing cut off is asked for again there
    for level in ("normal", "quick"):
        plain = ScriptLLM(lambda kw, n: ("", "max_tokens"))
        with pytest.raises(RuntimeError, match="cut off"):
            await analyze.build_profile(plain, settings, effort=level)
        assert len(plain.calls) == 1, level


def test_parts_are_packed_in_order_under_the_budget():
    snippets = [f"s{i:03d}" + "x" * (i % 37 + 20) for i in range(900)]
    for parts, cap in ((4, 5000), (4, 45000), (2, 3000)):
        runs = analyze._pack(snippets, parts, cap)
        flat = [s for r in runs for s in r]
        assert 1 <= len(runs) <= parts and flat == snippets[:len(flat)]       # in order, none twice
        assert all(0 < sum(len(s) for s in r) <= cap for r in runs)
    everything = analyze._pack(snippets[:30], 4, 45000)
    assert [s for r in everything for s in r] == snippets[:30] and len(everything) == 1
    assert analyze._pack([], 4, 45000) == []


async def test_a_part_with_no_notes_or_a_cut_off_text_writes_nothing(settings):
    fill_you(1200)
    before = store.profile_path().exists()
    empty = FakeLLM(lambda kw: "" if "reading part 2 of" in kw["system"] else PROFILE_REPLY)
    with pytest.raises(RuntimeError, match="Part 2 of 4 came back with no notes"):
        await analyze.build_profile(empty, settings, effort="thorough")
    assert len(empty.messages.calls) == 2 and store.profile_path().exists() == before

    cut = FakeLLM(responder("<profile>half a thou"))
    orig = cut.messages.create

    async def create(**kw):
        r = await orig(**kw)
        if "<profile>" not in kw["system"]:
            return r
        return SimpleNamespace(content=r.content, usage=r.usage, stop_reason="max_tokens")
    cut.messages.create = create
    with pytest.raises(RuntimeError, match="cut off"):
        await analyze.build_profile(cut, settings, effort="thorough")
    assert store.profile_path().exists() == before


async def test_a_provider_that_refuses_the_effort_field_is_asked_again_without_it(settings):
    fill_you(60)
    llm_ = FakeLLM(responder())
    orig = llm_.messages.create
    state = {"n": 0}

    async def create(**kw):
        state["n"] += 1
        if "output_config" in kw:
            raise RuntimeError("400 invalid_request_error: output_config.effort is not supported for this model")
        return await orig(**kw)
    llm_.messages.create = create
    res = await analyze.build_profile(llm_, settings, effort="quick")
    assert res["profile_written"] and state["n"] == 2
    assert "output_config" not in llm_.messages.calls[-1] and llm_.messages.calls[-1]["model"] == llm.fast(settings)
    boom = FakeLLM(responder())

    async def other(**kw):
        raise RuntimeError("500 something else")
    boom.messages.create = other
    with pytest.raises(RuntimeError, match="something else"):
        await analyze.build_profile(boom, settings, effort="quick")


async def test_no_key_for_the_level_s_model_writes_no_text(settings):
    fill_you(20)
    res = await analyze.build_profile(None, settings, effort="quick")
    assert res["profile_written"] is False and llm.provider(llm.fast(settings)).label in res["error"]


# --------------------------------------------------------------------------- what the status line prices
async def test_the_status_prices_each_level_from_what_it_would_send(core):
    svc, pid, client = await voice_service(core, lines=3000)
    st = (await core.hub.handlers["persona.status"]({"profile": pid}, None))["voice"]
    e = st["efforts"]
    assert set(e) == {"quick", "normal", "thorough"} and st["effort"] == "normal"
    assert [e[k]["calls"] for k in ("quick", "normal", "thorough")] == [1, 1, 5]
    assert [e[k]["model"] for k in ("quick", "normal", "thorough")] == ["fast", "smart", "smart"]
    assert e["quick"]["tokens"] < e["normal"]["tokens"] < e["thorough"]["tokens"]
    assert e["quick"]["chars"] <= analyze.QUICK_CHARS < e["normal"]["chars"] <= analyze.NORMAL_CHARS < e["thorough"]["chars"]
    assert e["thorough"]["chars"] <= analyze.THOROUGH_CHARS + analyze.REDUCE_SAMPLE_CHARS and e["thorough"]["parts"] == 4
    assert st["sample"] == {"snippets": e["normal"]["snippets"], "chars": e["normal"]["chars"], "tokens": e["normal"]["tokens"],
                            "max_out": analyze.BASE_MAX_TOKENS}
    assert e["normal"]["max_out"] == analyze.BASE_MAX_TOKENS
    assert e["thorough"]["max_out"] == 4 * analyze.MAP_MAX_TOKENS + analyze.BASE_MAX_TOKENS + analyze.THINK_ROOM
    # what it says is what a build then sends: the sizes of the calls add up to the summary
    await core.hub.handlers["persona.build"]({"wait": True, "profile": pid, "effort": "thorough"}, None)
    sent = client.messages.calls
    assert len(sent) == e["thorough"]["calls"] and sum(c["max_tokens"] for c in sent) == e["thorough"]["max_out"]
    in_chars = sum(len(c["system"]) + len(c["messages"][0]["content"]) for c in sent)
    # the only thing it could not know is the size of the notes (taken as 2,500 tokens a part; the stub's are a line each)
    assert 4 * analyze.NOTES_TOKENS - 100 < e["thorough"]["tokens"] - in_chars / 4 <= 4 * analyze.NOTES_TOKENS


async def test_your_status_names_the_levels_only_when_asked(core, settings):
    svc, pid, client = await voice_service(core)
    fill_you(300)
    h = core.hub.handlers["persona.status"]
    bare = await h({}, None)
    assert bare["efforts"] is None and bare["effort"] == "normal"
    plan = (await h({"plan": True}, None))["efforts"]
    assert [plan[k]["calls"] for k in ("quick", "normal", "thorough")] == [1, 1, 5 if plan["thorough"]["parts"] == 4 else plan["thorough"]["calls"]]
    assert plan["quick"]["model"] == "fast" and plan["normal"]["max_out"] == analyze.max_tokens_for(2)
    assert plan["quick"]["chars"] <= analyze.QUICK_CHARS < plan["normal"]["chars"] <= analyze.NORMAL_CHARS


# --------------------------------------------------------------------------- remembered
async def test_the_level_is_remembered_per_voice_and_for_you_apart(core):
    svc, a, _ = await voice_service(core, lines=3000)
    b = pstore.create("Zed")["id"]
    fill_voice(b, 50)
    h = core.hub.handlers
    assert (await h["persona.effort.set"]({"profile": a, "effort": "thorough"}, None))["effort"] == "thorough"
    assert (await h["persona.effort.set"]({"profile": b, "effort": "quick"}, None))["effort"] == "quick"
    assert (await h["persona.effort.set"]({"effort": "thorough"}, None))["effort"] == "thorough"        # You, in its own setting
    status = {pid: (await h["persona.status"]({"profile": pid}, None))["voice"]["effort"] for pid in (a, b)}
    assert status == {a: "thorough", b: "quick"}
    assert (await h["persona.status"]({}, None))["effort"] == "thorough"
    assert core.settings.s.modules.discord.persona_build_effort == "thorough"
    # saved with the voice's own file, and it survives the other things that rewrite that file
    assert pstore.load_meta(a)["build_effort"] == "thorough" and pstore.load_meta(b)["build_effort"] == "quick"
    pstore.save_meta(a, {**pstore.load_meta(a), "master_tokens": 7})
    assert svc.saved_effort(a) == "thorough"
    # a name it doesn't know is Normal, and Connor's own voice and a missing voice are refused with the plain reason
    assert (await h["persona.effort.set"]({"profile": b, "effort": "extreme"}, None))["effort"] == "normal"
    await h["persona.effort.set"]({"profile": b, "effort": "quick"}, None)
    for pid in ("connor", "nobody-here"):
        r = await h["persona.effort.set"]({"profile": pid, "effort": "quick"}, None)
        assert r["ok"] is False and r["error"]
    # a build that names no level uses the saved one, and one that names a level leaves the saved one alone
    client = svc.llm_client
    await h["persona.build"]({"wait": True, "profile": a}, None)
    assert len(client.messages.calls) == 5                                # thorough: 4 parts and the writing call
    n = len(client.messages.calls)
    await h["persona.build"]({"wait": True, "profile": b, "effort": "normal"}, None)
    assert len(client.messages.calls) == n + 1 and client.messages.calls[-1]["model"] == llm.smart(core.settings.s)
    assert svc.saved_effort(b) == "quick"
    await h["persona.build"]({"wait": True, "profile": b}, None)          # saved: quick
    assert client.messages.calls[-1]["model"] == llm.fast(core.settings.s)


async def test_a_voice_build_never_touches_your_profile_at_any_level(core):
    seed_owner()
    fill_you(40)
    svc, pid, _ = await voice_service(core, lines=3000)
    other = pstore.create("Other")["id"]
    fill_voice(other, 20)
    other_files = {p.name: p.read_bytes() for p in pstore.profile_dir(other).iterdir() if p.is_file()}
    before = owner_state()
    for level in analyze.EFFORTS:
        res = await core.hub.handlers["persona.build"]({"wait": True, "profile": pid, "effort": level}, None)
        assert res["profile_written"] and res["effort"] == level
        assert owner_state() == before, level                             # the corpus, your profile, habits and last build
    assert {p.name: p.read_bytes() for p in pstore.profile_dir(other).iterdir() if p.is_file()} == other_files
    sent = " ".join(c["system"] + c["messages"][0]["content"] for c in svc.llm_client.messages.calls)
    assert "xylophone" not in sent and "OWNER-PROFILE-MARKER" not in sent


# --------------------------------------------------------------------------- cancel
async def test_cancel_between_calls_stops_a_thorough_build_and_writes_nothing(core):
    seen = {}

    def answer(kw):
        reply = responder()(kw)
        if "reading part 2 of" in kw["system"]:
            seen["cancel"] = svc.cancel_build()                 # Cancel is pressed while the second part is being read
        return reply
    client = FakeLLM(answer)
    svc, pid, _ = await voice_service(core, llm_=client, lines=3000)
    pstore.write_user(pstore.master_path(pid), "## Mine\n- keep\n")
    before = (owner_state(), pstore.read_text(pstore.master_path(pid)), pstore.load_meta(pid).get("built"))
    res = await core.hub.handlers["persona.build"]({"wait": True, "profile": pid, "effort": "thorough"}, None)
    assert seen["cancel"] == {"cancelled": True}
    assert res["cancelled"] is True and res["profile_written"] is False and res["profile"] == pid
    assert len(client.messages.calls) == 2                       # the 3rd part, and the writing call, were never sent
    assert (owner_state(), pstore.read_text(pstore.master_path(pid)), pstore.load_meta(pid).get("built")) == before
    ev = [e for t, e in core.events if t == "persona.progress"]
    assert ev[-1]["stage"] == "cancelled" and ev[-1]["profile"] == pid and "Nothing was changed" in ev[-1]["text"]
    assert not any(e["stage"] in ("result", "error") for e in ev)
    # and the next build is not held back by the cancel
    again = await core.hub.handlers["persona.build"]({"wait": True, "profile": pid, "effort": "quick"}, None)
    assert again["profile_written"] and len(client.messages.calls) == 3


async def test_cancel_between_calls_on_you(core, settings):
    fill_you(1200)
    def answer(kw):
        if "reading part 3 of" in kw["system"]:
            svc.cancel_build()
        return responder()(kw)
    client = FakeLLM(answer)
    svc = await make_service(core, FakeBridge(), client)
    res = await core.hub.handlers["persona.build"]({"wait": True, "effort": "thorough"}, None)
    assert res["cancelled"] is True and "profile" not in res and len(client.messages.calls) == 3
    assert not store.profile_path().exists() and store.meta_get("last_build") is None
    ev = [e for t, e in core.events if t == "persona.progress"]
    assert ev[-1]["stage"] == "cancelled" and "profile" not in ev[-1]


async def test_cancel_stops_a_build_that_is_waiting_on_the_model(core):
    held = HeldLLM()
    svc, pid, _ = await voice_service(core, llm_=held, lines=3000)
    h = core.hub.handlers
    assert (await h["persona.build.cancel"]({}, None)) == {"cancelled": False}          # nothing is running
    first = await h["persona.build"]({"profile": pid, "effort": "thorough"}, None)
    assert first["started"] is True
    await asyncio.wait_for(held.reached.wait(), 5)
    task = svc._build_task
    assert (await h["persona.build.cancel"]({}, None)) == {"cancelled": True}
    await asyncio.wait({task}, timeout=5)
    assert task.cancelled() and len(held.calls) == 1
    st = await h["persona.status"]({"profile": pid}, None)
    assert st["building"] is False and st["voice"]["built"] is None and not pstore.read_text(pstore.master_path(pid)).strip()
    ev = [e for t, e in core.events if t == "persona.progress"]
    assert ev[-1]["stage"] == "cancelled"
    held.gate.set()
    again = await h["persona.build"]({"profile": pid, "effort": "quick"}, None)         # free to start another
    assert again["started"] is True
    await svc._build_task


# --------------------------------------------------------------------------- critic round 1: what a voice's levels read
@pytest.mark.parametrize("lines", [1500, 6000, 20000])
def test_a_long_voice_log_fills_the_budget_of_each_level(core, lines):
    pid = pstore.create("Mara")["id"]
    fill_voice(pid, lines)
    specs, n = analyze.voice_spec(pid, "Mara", levels=analyze.EFFORTS)
    assert n == lines
    normal, quick = specs["normal"].sample_chars(), specs["quick"].sample_chars()
    assert 40_000 <= normal <= analyze.NORMAL_CHARS and 13_000 <= quick <= analyze.QUICK_CHARS
    assert specs["thorough"].summary()["parts"] == 4
    # the drop is spread over the log: the newest and the oldest lines are both there, not only the newest ones
    body = "\n".join(specs["normal"].samples)
    assert re.search(r"line \d{1,2} about", body) and re.search(rf"line {lines - 1} about|line {lines - 2} about", body)


def test_a_short_voice_log_is_read_whole_and_you_are_as_you_were(core):
    pid = pstore.create("Mara")["id"]
    fill_voice(pid, 60)
    specs, _ = analyze.voice_spec(pid, "Mara", levels=analyze.EFFORTS)
    convs = analyze.example_convs(pstore.read_examples(pid))
    every = analyze.build_samples(convs, max_chars=10 ** 9, recent=10 ** 4, random_n=10 ** 4, ctx_n=1, me_label="Mara")
    assert len(every) == 60 and specs["normal"].samples == every == specs["quick"].samples
    # You: every level's samples are what build_samples gave before the voices were drawn to their budget
    fill_you(400)
    convs = store.conversations()
    st = analyze.compute_stats(convs)
    friends = sorted(f for f, v in st["per_friend"].items() if v["messages"] >= 5)
    assert analyze.you_spec("normal", convs, st, "Dana", friends).samples == analyze.build_samples(convs)
    assert analyze.you_spec("quick", convs, st, "Dana", friends).samples == analyze.build_samples(
        convs, max_chars=analyze.QUICK_CHARS, recent=14, random_n=30)


def bursty(first_chars: int, bursts: int, friend: str = "tomfox") -> dict[str, list[dict]]:
    """One friend's conversations, oldest first: a first burst of `first_chars` characters of your own lines, then `bursts`
    ordinary exchanges (a line of theirs and a line of yours)."""
    msgs: list[dict] = []

    def add(author: str, text: str) -> None:
        n = len(msgs)
        msgs.append({"channel_id": "c", "friend": friend, "author": author, "text": text, "ts": 1_700_000_000.0 + n * 60,
                     "msg_id": str(n), "source": "t"})
    add("them", "question zero about the big thing")
    for i in range(first_chars // 250):
        add("me", f"{i:04d} " + "x" * 245)
    for i in range(bursts):
        add("them", f"question {i} about the soup pot and the bread")
        add("me", f"line {i} about the soup pot and the {i % 7} loaves")
    return {"c": msgs}


def test_one_huge_burst_is_cut_to_its_last_lines_and_ordinary_ones_are_not():
    convs = bursty(100_000, 120)                         # 121 bursts: every one is drawn at Normal
    out = analyze.build_samples(convs)
    assert len(out[0]) <= analyze.SNIPPET_MAX_CHARS and out[0].startswith("--- with tomfox")
    assert "question zero about the big thing" in out[0] and "0399 xxx" in out[0]    # its context and the LAST line of the burst
    assert "0000 xxx" not in out[0]
    plain = analyze.build_samples(bursty(0, 120))
    body = lambda ss: [s.split("\n", 1)[1] for s in ss]            # noqa: E731  (the date in the heading moves with the big burst's lines)
    assert body(out[3:60]) == body(plain[2:59])     # the rest as they were (the first exchanges only have the big burst in their context)
    # a burst that fits is untouched, byte for byte
    small = bursty(2000, 120)
    assert analyze.build_samples(small, snippet_max=10 ** 9) == analyze.build_samples(small)
    assert analyze.build_samples(convs, snippet_max=10 ** 9) == []          # as before: its size stopped the whole sample


async def test_a_corpus_whose_first_burst_is_huge_still_fills_normal_and_thorough(settings):
    convs = bursty(100_000, 700)
    st = analyze.compute_stats(convs)
    normal = analyze.you_spec("normal", convs, st, "Dana", ["tomfox"])
    assert 0.8 * analyze.NORMAL_CHARS < normal.sample_chars() <= analyze.NORMAL_CHARS and len(normal.samples) > 100
    big = bursty(100_000, 2400)
    thorough = analyze.you_spec("thorough", big, analyze.compute_stats(big), "Dana", ["tomfox"])
    assert thorough.summary()["parts"] == 4 and thorough.note == ""
    assert all(sum(len(s) for s in c) <= analyze.THOROUGH_PART_CHARS for c in thorough.chunks)
    # even a first burst of half a million characters (the owner's real log has one) leaves Thorough with messages to read
    huge = bursty(500_000, 30)
    t = analyze.you_spec("thorough", huge, analyze.compute_stats(huge), "Dana", ["tomfox"])
    assert t.sample_chars() > 0 and "only 0 characters" not in t.note


def test_the_thorough_note_counts_what_there_was_to_read_not_what_the_parts_held(monkeypatch):
    monkeypatch.setattr(analyze, "THOROUGH_PART_CHARS", 300)
    convs = bursty(0, 12)
    st = analyze.compute_stats(convs)
    spec = analyze.you_spec("thorough", convs, st, "Dana", ["tomfox"])
    drawn = analyze.build_samples(convs, max_chars=10 ** 9, recent=1000, random_n=4000)
    assert spec.note and f"only {sum(len(s) for s in drawn):,} characters" in spec.note


def test_a_snippet_over_a_part_s_size_is_skipped_and_the_ones_after_it_are_still_read():
    snippets = ["a" * 100, "b" * 100, "H" * 600, "c" * 100, "d" * 100]
    runs = analyze._pack(snippets, 4, 250)
    assert [s for r in runs for s in r] == ["a" * 100, "b" * 100, "c" * 100, "d" * 100]
    assert all(sum(len(s) for s in r) <= 250 for r in runs)


class ScriptLLM:
    """A stub client: script(kw, n) -> (text, stop_reason) for the n-th call. Nothing is sent anywhere."""

    def __init__(self, script):
        self.script, self.calls = script, []
        self.messages = self

    async def create(self, **kw):
        self.calls.append(kw)
        text, stop = self.script(kw, len(self.calls))
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)],
                               usage=SimpleNamespace(input_tokens=100, output_tokens=20), stop_reason=stop)


def test_a_part_may_think_for_a_long_while():
    assert analyze.MAP_MAX_TOKENS >= 8192


async def test_a_part_that_ran_out_of_tokens_on_thinking_is_asked_once_more_with_thinking_off(settings):
    fill_you(1200)

    def script(kw, n):
        part = re.search(r"reading part (\d+) of", kw["system"])
        if part and part.group(1) == "2" and "thinking" not in kw:
            return "", "max_tokens"                      # the thinking took every token: no notes at all
        if part:
            return f"NOTE-MARK-{part.group(1)}\n- a pattern (\"gg wp\")", "end_turn"
        return PROFILE_REPLY, "end_turn"
    client = ScriptLLM(script)
    res = await analyze.build_profile(client, settings, effort="thorough")
    calls = client.calls
    assert res["profile_written"] and res["calls"] == len(calls) == 6          # 4 parts, 1 retry, the writing call
    first, retry = calls[1], calls[2]
    assert "reading part 2 of" in first["system"] and "reading part 2 of" in retry["system"]
    assert first["messages"] == retry["messages"] and first["max_tokens"] == retry["max_tokens"]
    off = llm.quick_options(llm.smart(settings), "high")
    assert off and "thinking" in off and "thinking" not in first
    assert {k: retry[k] for k in off} == off and retry["timeout"] == analyze.THOROUGH_TIMEOUT_S
    assert "### Part 2\nNOTE-MARK-2" in calls[5]["messages"][0]["content"]       # the retry's notes are the part's notes
    # a retry that comes back empty too is not tried again: the part has no notes and nothing is written
    stuck = ScriptLLM(lambda kw, n: ("", "max_tokens") if "reading part 2 of" in kw["system"] else ("- note", "end_turn"))
    with pytest.raises(RuntimeError, match="Part 2 of 4 came back with no notes"):
        await analyze.build_profile(stuck, settings, effort="thorough")
    assert len(stuck.calls) == 3
    # notes that are only cut off by the limit are notes: no retry
    cut = ScriptLLM(lambda kw, n: ("- half a note", "max_tokens") if "reading part" in kw["system"] else (PROFILE_REPLY, "end_turn"))
    assert (await analyze.build_profile(cut, settings, effort="thorough"))["calls"] == 5


async def test_a_writing_call_cut_off_before_the_end_of_the_text_is_asked_once_more(settings):
    fill_you(1200)

    def script(kw, n):
        part = re.search(r"reading part (\d+) of", kw["system"])
        if part:
            return f"NOTE-MARK-{part.group(1)}\n- a pattern (\"gg wp\")", "end_turn"
        return ("<profile>\n# Texting persona: Dana\n## Voice & tone\n- half", "max_tokens") if "thinking" not in kw else (PROFILE_REPLY, "end_turn")
    client = ScriptLLM(script)
    res = await analyze.build_profile(client, settings, effort="thorough")
    assert res["profile_written"] and res["calls"] == 6 == len(client.calls)
    first, retry = client.calls[4], client.calls[5]
    assert "thinking" not in first and retry["system"] == first["system"] and retry["output_config"] == {"effort": "high"}
    assert "Short and warm." in store.read_text(store.profile_path())
    # twice cut off: the old text is kept, and it was asked once more, not forever
    again = ScriptLLM(lambda kw, n: ("<profile>half", "max_tokens") if "<profile>" in kw["system"] else ("- note", "end_turn"))
    with pytest.raises(RuntimeError, match="cut off"):
        await analyze.build_profile(again, settings, effort="thorough")
    assert len(again.calls) == 6
    # Normal and Quick are one plain call: a cut-off text there is not asked for again
    plain = ScriptLLM(lambda kw, n: ("<profile>half", "max_tokens"))
    with pytest.raises(RuntimeError, match="cut off"):
        await analyze.build_profile(plain, settings, effort="normal")
    assert len(plain.calls) == 1


# --------------------------------------------------------------------------- what You's status reads
async def test_the_plan_for_you_reads_the_corpus_once_until_something_changes(core, monkeypatch):
    svc = await make_service(core, FakeBridge(), FakeLLM(responder()))
    fill_you(60)
    reads = []
    real = store.conversations

    def counting(*a, **kw):
        reads.append(1)
        return real(*a, **kw)
    monkeypatch.setattr(store, "conversations", counting)
    h = core.hub.handlers["persona.status"]
    first = await h({"plan": True}, None)
    second = await h({"plan": True}, None)
    assert len(reads) == 1 and first["efforts"] == second["efforts"] and first["efforts"]["normal"]["chars"] > 0
    assert (await h({}, None))["efforts"] is None and len(reads) == 1             # a status that doesn't ask for the plan reads nothing
    # a new message, new habits, another name, an import or a build each ask for it again
    store.insert_messages([("ch-tomfox", "tomfox", "me", "one more line about the pot", 1_800_000_000.0, "late-1", "t")])
    await h({"plan": True}, None)
    assert len(reads) == 2
    await h({"plan": True}, None)
    assert len(reads) == 2
    core.settings.update({"general": {"user_name": "Dana Q"}})
    await h({"plan": True}, None)
    assert len(reads) == 3
    store.persona_dir().mkdir(parents=True, exist_ok=True)
    store.stats_path().write_text(json.dumps({**analyze.compute_stats(real()), "generated": 12345.0}), encoding="utf-8")
    del reads[:]
    await h({"plan": True}, None)
    assert len(reads) == 1
    await h({"plan": True}, None)
    assert len(reads) == 1
    svc.invalidate()                                  # what an import and a finished build do
    await h({"plan": True}, None)
    assert len(reads) == 2
    await core.hub.handlers["persona.build"]({"wait": True, "effort": "quick"}, None)
    n = len(reads)
    await h({"plan": True}, None)
    assert len(reads) == n + 1


async def test_the_status_of_a_voice_reads_its_log_once_until_its_files_change(core, monkeypatch):
    svc, pid, client = await voice_service(core, lines=300)
    reads = []
    real = analyze.voice_spec

    def counting(*a, **kw):
        reads.append(1)
        return real(*a, **kw)
    monkeypatch.setattr(analyze, "voice_spec", counting)
    h = core.hub.handlers["persona.status"]
    first = (await h({"profile": pid}, None))["voice"]
    second = (await h({"profile": pid}, None))["voice"]
    assert len(reads) == 1 and first["efforts"] == second["efforts"] and first["examples"] == 300
    # another voice has its own answer
    other = pstore.create("Zed")["id"]
    fill_voice(other, 20)
    assert (await h({"profile": other}, None))["voice"]["examples"] == 20 and len(reads) == 2
    assert (await h({"profile": pid}, None))["voice"]["examples"] == 300 and len(reads) == 2
    # an import (the file's size and time change) asks for it again, once
    fill_voice(pid, 450)
    again = (await h({"profile": pid}, None))["voice"]
    assert len(reads) == 3 and again["examples"] == 450 and again["efforts"]["normal"]["chars"] >= first["efforts"]["normal"]["chars"]
    await h({"profile": pid}, None)
    assert len(reads) == 3
    # the same size written later is still a change (its time moved)
    path = pstore.examples_path(pid)
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    await h({"profile": pid}, None)
    assert len(reads) == 4
    # a new name for the voice changes what the build says it is for
    meta = pstore.load_meta(pid)
    pstore.save_meta(pid, {**meta, "speaks_as": "Mara Q"})
    assert (await h({"profile": pid}, None))["voice"]["name"] == "Mara Q" and len(reads) == 5


def two_friends(small: int, big: int) -> dict[str, list[dict]]:
    """A friend you wrote to a little and one you wrote to a lot, as one corpus."""
    out = {}
    for friend, n in (("lulu", small), ("tomfox", big)):
        out.update({f"ch-{friend}": bursty(0, n, friend)["c"]})
    for ch, msgs in out.items():
        for m in msgs:
            m["channel_id"] = ch
    return out


def test_a_draw_that_falls_short_of_the_budget_is_corrected_until_it_fills_it():
    convs = two_friends(30, 6000)
    first = analyze.generous_draw(convs, {})
    total = sum(len(s) for s in first)
    want = len(first) * analyze.NORMAL_CHARS / total * 0.97       # the one correction by the share of the first draw
    once = analyze.build_samples(convs, max_chars=analyze.NORMAL_CHARS, recent=int(want / 5), random_n=int(want * 4 / 5))
    assert sum(len(s) for s in once) < 0.9 * analyze.NORMAL_CHARS         # the small friend has fewer bursts than its half
    final = analyze._draw_to_budget(convs, analyze.NORMAL_CHARS, analyze.NORMAL_CHARS, {})
    assert 0.9 * analyze.NORMAL_CHARS <= sum(len(s) for s in final) <= analyze.NORMAL_CHARS
