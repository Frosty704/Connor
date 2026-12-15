"""Teach it from messages, on a voice other than yours: its import goes to that voice (someone else's lines by
default, never yours unless you tick yourself), Build from messages reads only that voice's saved lines and writes only
that voice's text, and your own profile, corpus and habits stay exactly as they were."""
from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace

import persona_helpers
import pytest
from persona_helpers import ME_ID, FakeBridge, FakeLLM, make_package, make_service

from connor.modules.discord.persona import analyze, store
from connor.personas import store as pstore
from connor.personas.service import PersonasService

LOG = ("[2024-05-01 21:33] Dana: any soup left\n[2024-05-01 21:34] Mara: plenty, mark me\n"
       "[2024-05-01 21:35] Dana: nice, my own words here\n[2024-05-01 21:36] Mara: come eat\n"
       "[2024-05-01 21:37] Mara: bring bread\n[2024-05-01 21:40] Dana: on my way\n"
       "[2024-05-01 21:41] Mara: good and hot\n")
ONLY_DANA = "[2024-05-01 21:33] Dana: any soup left\n[2024-05-01 21:35] Dana: on my way\n"
PROFILE_REPLY = ("<profile>\n# Texting persona: Mara\n## Voice & tone\n- Short and warm.\n## Mechanics\n"
                 "- Lowercase, no end marks.\n</profile>")
OWNER_PROFILE = "# Texting persona: Dana\n## Voice & tone\nOWNER-PROFILE-MARKER\n"
OWNER_LINE = "owner corpus line with a rare marker xylophone"


@pytest.fixture(autouse=True)
async def _stop_the_service(core):
    """The service registers itself for the Voices tab while it runs; stopping it keeps that out of other tests."""
    yield
    svc = core.services.get("persona")
    if svc is not None:
        await svc.stop()


def voice(name="Mara") -> str:
    pid = pstore.create(name)["id"]
    return pid


def log_file(tmp_path, text=LOG, name="log.txt"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def owner_state() -> dict:
    """Everything of the owner's that a voice must never change: the corpus, its meta, and every file of the owner's
    own profile (anything in data/persona outside profiles/ and trash/)."""
    root = pstore.persona_dir()
    files = {}
    if root.exists():
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root).as_posix()
            if p.is_file() and not rel.startswith(("profiles/", "trash/")):
                files[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    msgs = [tuple(sorted(m.items())) for m in store.all_messages()]
    return {"files": files, "messages": msgs, "last_build": store.meta_get("last_build"),
            "me_names": store.meta_get("me_names"), "self_id": store.meta_get("self_id")}


def seed_owner():
    store.insert_messages([("c", "tomfox", "them", "hey", 1_700_000_000.0, "1", "t"),
                           ("c", "tomfox", "me", OWNER_LINE, 1_700_000_100.0, "2", "t")])
    pdir = pstore.persona_dir()
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "profile.md").write_text(OWNER_PROFILE, encoding="utf-8")
    (pdir / "style_stats.json").write_text(json.dumps({"overall": {"messages": 1}}), encoding="utf-8")


class HeldLLM:
    """A stub model whose answer waits until the test lets it go, so a build can be caught while it is running."""

    def __init__(self):
        self.gate = asyncio.Event()
        self.reached = asyncio.Event()
        self.calls: list[dict] = []
        self.messages = self

    async def create(self, **kw):
        self.calls.append(kw)
        self.reached.set()
        await self.gate.wait()
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=PROFILE_REPLY)],
                               usage=SimpleNamespace(input_tokens=1, output_tokens=1), stop_reason="end_turn")


async def setup(core, responder=None, llm=None):
    llm = llm or FakeLLM(responder or (lambda kw: PROFILE_REPLY))
    svc = await make_service(core, FakeBridge(), llm)
    ps = PersonasService(core)
    ps.llm_client = llm
    core.services["personas"] = ps
    core.settings.update({"persona": {"auto_compile": False}})
    return svc, ps, llm


# --------------------------------------------------------------------------- import
async def test_import_on_a_voice_defaults_to_someone_elses_lines(core, tmp_path):
    seed_owner()
    svc, _, _ = await setup(core)
    pid = voice()
    before = owner_state()
    res = await svc.import_path(log_file(tmp_path), None, None, "auto", pid)    # no `me` named: not Dana, who is you
    lines = {r["line"] for r in pstore.read_examples(pid)}
    assert lines == {"plenty, mark me", "come eat", "bring bread", "good and hot"}
    assert res["profile"] == pid and res["examples"] == 4 and res["added"] == 4
    assert owner_state() == before                       # your corpus, profile and habits: byte for byte


async def test_ticking_yourself_is_the_one_way_your_lines_go_to_a_voice(core, tmp_path):
    svc, _, _ = await setup(core)
    pid = voice("Echo")
    await svc.import_path(log_file(tmp_path), None, ["Dana"], "auto", pid)
    assert {r["line"] for r in pstore.read_examples(pid)} == {"any soup left", "nice, my own words here", "on my way"}


async def test_a_file_of_only_your_lines_adds_nothing_and_says_so(core, tmp_path):
    svc, _, _ = await setup(core)
    pid = voice()
    with pytest.raises(ValueError, match="looks like you"):
        await svc.import_path(log_file(tmp_path, ONLY_DANA), None, None, "auto", pid)
    assert pstore.read_examples(pid) == [] and not pstore.stats_path(pid).exists()
    assert not (pstore.load_meta(pid).get("imports"))


async def test_a_friend_named_is_the_one_taught(core, tmp_path):
    svc, _, _ = await setup(core)
    pid = voice("Bo")
    log = LOG + "[2024-05-01 21:50] Bo: ok\n[2024-05-01 21:51] Bo: see you\n"
    await svc.import_path(log_file(tmp_path, log), "Bo", None, "auto", pid)
    assert {r["line"] for r in pstore.read_examples(pid)} == {"ok", "see you"}


async def test_the_preview_on_a_voice_guesses_someone_else(core, tmp_path):
    svc, _, _ = await setup(core)
    pid = voice()
    h = core.hub.handlers
    pv = await h["persona.import.preview"]({"path": log_file(tmp_path), "profile": pid}, None)
    assert pv["me"] == ["Mara"] and pv["me_guessed"] and "isn't you" in pv["me_method"]
    assert pv["mine"] == 4 and pv["theirs"] == 3
    own = await h["persona.import.preview"]({"path": log_file(tmp_path)}, None)       # yours: as before
    assert own["me"] == ["Dana"]


async def test_a_friends_package_is_all_theirs_and_yours_is_refused(core, tmp_path):
    svc, _, _ = await setup(core)
    pid = voice("Tom")
    store.meta_set("self_id", ME_ID)             # Connor knows your account (from your own package, or the Discord tab)
    friend_pkg = make_package(tmp_path / "tf", "json", "tomfox")
    res = await svc.import_path(str(friend_pkg), None, None, "them", pid)
    assert res["examples"] > 0 and store.all_messages() == []
    lines = {r["line"] for r in pstore.read_examples(pid)}
    assert "they nerfed the sniper again" in lines and "private stuff with someone else" not in lines
    unknown = voice("Tomtwo")
    store.meta_set("self_id", "")                # an account Connor doesn't know: the plain reason, nothing written
    with pytest.raises(ValueError, match="Connor has to know your Discord account"):
        await svc.import_path(str(friend_pkg), None, None, "them", unknown)
    assert pstore.read_examples(unknown) == []
    store.meta_set("self_id", ME_ID)
    own_pkg = make_package(tmp_path / "own", "csv", "me")
    for owner in ("auto", "them"):
        with pytest.raises(ValueError, match="That package is yours"):
            await svc.import_path(str(own_pkg), None, None, owner, voice(f"Other {owner}"))
    assert store.all_messages() == []
    store.meta_set("self_id", "")                # saying it is yours is allowed, and still writes nothing of yours
    await svc.import_path(str(own_pkg), None, None, "me", voice("Clone"))
    assert store.all_messages() == [] and store.meta_get("self_id") == ""


async def test_the_voice_lists_what_was_imported_for_it(core, tmp_path):
    svc, _, _ = await setup(core)
    pid = voice()
    h = core.hub.handlers
    await svc.import_path(log_file(tmp_path), None, None, "auto", pid)
    st = await h["persona.status"]({"profile": pid}, None)
    v = st["voice"]
    assert v["id"] == pid and v["examples"] == 4 and v["messages"] == 4 and v["built"] is None
    assert [i["source"] for i in v["imports"]] == ["log.txt"] and v["imports"][0]["who"] == "Mara"
    assert v["sample"]["snippets"] > 0 and v["sample"]["tokens"] > 0 and v["sample"]["chars"] > 0
    assert (await h["persona.status"]({"profile": "connor"}, None))["ok"] is False


# --------------------------------------------------------------------------- build
async def test_build_for_a_voice_reads_only_its_rows_and_writes_only_its_text(core, tmp_path):
    seed_owner()
    svc, ps, llm = await setup(core)
    pid = voice()
    other = voice("Someone Else")
    await svc.import_path(log_file(tmp_path), None, None, "auto", pid)
    await svc.import_path(log_file(tmp_path, "[2024-05-01 21:34] Zed: other voice marker zebra\n", "z.txt"),
                          None, None, "auto", other)
    other_files = {p.name: p.read_bytes() for p in pstore.profile_dir(other).iterdir() if p.is_file()}
    before = owner_state()
    res = await core.hub.handlers["persona.build"]({"wait": True, "profile": pid}, None)
    assert res["profile_written"] and res["profile"] == pid and res["samples"] > 0
    sent = llm.messages.calls[-1]
    prompt = sent["system"] + sent["messages"][0]["content"]
    assert "plenty, mark me" in prompt and "Mara" in prompt
    assert OWNER_LINE not in prompt and "OWNER-PROFILE-MARKER" not in prompt and "zebra" not in prompt
    assert "Short and warm." in pstore.read_text(pstore.master_path(pid))
    assert owner_state() == before                                    # nothing of yours was read back or written
    assert {p.name: p.read_bytes() for p in pstore.profile_dir(other).iterdir() if p.is_file()} == other_files
    assert pstore.load_meta(pid)["built"]["samples"] == res["samples"]
    assert not pstore.master_path("me").read_text().startswith("# Texting persona: Mara")


async def test_a_voice_build_makes_its_short_version_like_any_edit(core, tmp_path):
    core_reply = "WHO: Mara, warm\nSPEECH: lowercase"
    big = "\n".join(f"- {i} point about how Mara writes and what she says at the table" for i in range(120))
    state = {"n": 0}

    def responder(kw):
        state["n"] += 1
        return (f"<profile>\n# Texting persona: Mara\n{big}\n</profile>" if "<profile>" in str(kw.get("system", ""))
                else core_reply)
    svc, ps, llm = await setup(core, responder)
    core.settings.update({"persona": {"auto_compile": True}})
    pid = voice()
    await svc.import_path(log_file(tmp_path), None, None, "auto", pid)
    await core.hub.handlers["persona.build"]({"wait": True, "profile": pid}, None)
    t = ps._tasks.get(pid)
    assert t is not None                                  # the short version is being made, as after a text edit
    await t
    assert "WHO: Mara" in pstore.card_text(pid) and not pstore.stale(pid)
    assert pstore.load_meta(pid)["master_tokens"] > 400


async def test_a_rebuild_keeps_a_hand_written_text_in_a_backup_and_its_own_sections(core, tmp_path):
    svc, ps, _ = await setup(core)
    pid = voice()
    pstore.write_user(pstore.master_path(pid), "## Things I added by hand\n- Never mention the trip.\n")
    await svc.import_path(log_file(tmp_path), None, None, "auto", pid)
    res = await core.hub.handlers["persona.build"]({"wait": True, "profile": pid}, None)
    assert res["additions"] == 1 and len(res["backups"]) == 1
    assert "Never mention the trip." in pstore.read_text(pstore.additions_path(pid))
    assert "Never mention the trip." in pstore.master_text(pid)
    assert "Never mention the trip." in open(res["backups"][0], encoding="utf-8").read()


async def test_build_refuses_connor_unknown_voices_and_a_voice_with_nothing_imported(core, tmp_path):
    seed_owner()
    svc, ps, llm = await setup(core)
    empty = voice("Empty One")
    before = owner_state()
    h = core.hub.handlers["persona.build"]
    for data, words in (({"profile": "connor"}, "Connor’s own voice can’t be taught from messages"), ({"profile": "nobody-here"}, "no voice"),
                        ({"profile": empty}, "Nothing is imported for Empty One yet")):
        for wait in (False, True):
            r = await h({**data, "wait": wait}, None)
            assert r["started"] is False and r["ok"] is False and words in r["error"], (data, wait, r)
    assert llm.messages.calls == [] and svc._build_task is None
    assert owner_state() == before
    assert pstore.read_text(pstore.master_path(empty)) == ""


async def test_your_own_build_is_unchanged_and_names_no_voice(core, tmp_path):
    svc, ps, llm = await setup(core, lambda kw: "<profile># Texting persona: Dana\nlowercase</profile>")
    store.insert_messages([("c", "tomfox", "me", "ye", 1_700_000_000.0, "1", "t"),
                           ("c", "tomfox", "them", "hi", 1_700_000_100.0, "2", "t")])
    res = await core.hub.handlers["persona.build"]({"wait": True}, None)
    assert res["profile_written"] and "profile" not in res
    assert "lowercase" in store.read_text(store.profile_path())
    assert [e for t, e in core.events if t == "persona.progress" and "profile" in e] == []
    assert (await core.hub.handlers["persona.status"]({}, None))["profile"]["exists"]


async def test_progress_events_of_a_voice_build_say_which_voice(core, tmp_path):
    svc, ps, _ = await setup(core)
    pid = voice()
    await svc.import_path(log_file(tmp_path), None, None, "auto", pid)
    await core.hub.handlers["persona.build"]({"wait": True, "profile": pid}, None)
    ev = [e for t, e in core.events if t == "persona.progress"]
    assert ev and all(e.get("profile") == pid for e in ev) and ev[-1]["stage"] == "result"


def test_the_sample_is_the_voices_lines_with_what_they_answered():
    rows = [{"context": "any soup left", "line": "plenty"}, {"context": "any soup left", "line": "mark me"},
            {"context": "", "line": "come eat"}, {"context": "", "line": "bring bread"},
            {"context": "on my way", "line": "good and hot"}, {"context": "any soup left", "line": "last one"}]
    convs = analyze.example_convs(rows)
    shape = [[(m["author"], m["text"]) for m in c] for c in convs.values()]
    assert shape == [[("them", "any soup left"), ("me", "plenty"), ("me", "mark me")],     # the same context: once, then its lines
                     [("me", "come eat")], [("me", "bring bread")],                     # none: a conversation each
                     [("them", "on my way"), ("me", "good and hot")],
                     [("them", "any soup left"), ("me", "last one")]]                    # not next to the first: its own
    assert len({m["msg_id"] for c in convs.values() for m in c}) == 6 + 3                 # and the order runs through all
    assert analyze.example_convs([]) == {}


def test_a_long_file_of_one_author_still_gives_the_build_its_snippets():
    """Rows with no context used to fuse into one burst that the 45,000 character cap then dropped whole."""
    rows = [{"context": "", "line": f"line {i} about the soup pot and the bread that is baking"} for i in range(1500)]
    assert sum(len(r["line"]) for r in rows) > 45_000
    convs = analyze.example_convs(rows)
    assert len(convs) == 1500
    samples = analyze.build_samples(convs, ctx_n=1, me_label="Mara")
    assert len(samples) > 20 and sum(len(s) for s in samples) <= 45_000


async def test_a_build_of_a_single_author_file_over_the_cap_sends_snippets(core, tmp_path):
    svc, _, llm = await setup(core)
    pid = voice()
    lines = [f"[2024-05-01 21:{i // 60 % 60:02d}:{i % 60:02d}] Mara: line {i} about the soup pot and the bread baking"
             for i in range(1500)]
    await svc.import_path(log_file(tmp_path, "\n".join(lines) + "\n"), None, None, "auto", pid)
    rows = pstore.read_examples(pid)
    assert len(rows) == 1500 and sum(len(r["line"]) for r in rows) > 45_000
    p = analyze.voice_prompt(pid, "Mara")
    assert p["samples"] and 0 < p["chars"] <= 45_000 and p["lines"] == 1500
    st = await core.hub.handlers["persona.status"]({"profile": pid}, None)
    assert st["voice"]["sample"]["snippets"] == len(p["samples"]) > 0
    res = await core.hub.handlers["persona.build"]({"wait": True, "profile": pid}, None)
    assert res["samples"] == len(p["samples"]) > 0
    sent = llm.messages.calls[-1]["messages"][0]["content"]
    assert f"## Conversation snippets ({len(p['samples'])}; ME = Mara)" in sent
    assert "Mara: line " in sent


async def test_a_line_answers_the_other_persons_line_never_the_persons_own(core, tmp_path, monkeypatch):
    svc, _, _ = await setup(core)
    pid = voice("Tom")
    store.meta_set("self_id", ME_ID)
    spaced = persona_helpers.conv_rows          # the lines are minutes apart, so each one is a reply of its own
    monkeypatch.setattr(persona_helpers, "conv_rows", lambda conv, start, gap_s=40: spaced(conv, start, 400))
    friend_pkg = make_package(tmp_path / "tf", "json", "tomfox")     # the friend's package holds only the friend's own lines
    await svc.import_path(str(friend_pkg), None, None, "them", pid)
    rows = pstore.read_examples(pid)
    own = {r["line"] for r in rows}
    assert len(rows) == 10 and "they nerfed the sniper again" in own
    assert [r for r in rows if r["context"] in own] == []             # not one is shown as answering the person's own line
    assert {r["context"] for r in rows} == {""}
    # a chat log has the other person's lines: those are what a line answers, and the person's own never are
    mara = voice("Mara")
    await svc.import_path(log_file(tmp_path), None, None, "auto", mara)
    got = {r["line"]: r["context"] for r in pstore.read_examples(mara)}
    mine = set(got)
    assert got["plenty, mark me"] == "any soup left" and got["good and hot"] == "on my way"
    assert got["come eat"] == "nice, my own words here"
    assert [c for c in got.values() if c in mine] == []


async def test_a_second_build_while_one_runs_is_refused_and_the_status_says_which_is_running(core, tmp_path):
    held = HeldLLM()
    svc, _, _ = await setup(core, llm=held)
    pid, other = voice("Mara"), voice("Zed")
    await svc.import_path(log_file(tmp_path), None, None, "auto", pid)
    await svc.import_path(log_file(tmp_path, "[2024-05-01 21:34] Zed: other voice marker zebra\n", "z.txt"), None, None, "auto", other)
    h = core.hub.handlers
    try:
        idle = await h["persona.status"]({"profile": pid}, None)
        assert idle["building"] is False and idle["building_profile"] == ""
        first = await h["persona.build"]({"profile": pid}, None)
        assert first["started"] is True
        await asyncio.wait_for(held.reached.wait(), 5)                       # the model was asked and is held
        for data in ({"profile": other}, {"profile": pid}, {}):               # another voice, the same voice, yours
            r = await h["persona.build"](data, None)
            assert r["started"] is False and r["running"] is True, (data, r)
        assert len(held.calls) == 1
        for ask in (pid, other):                                              # every voice says the one that runs
            st = await h["persona.status"]({"profile": ask}, None)
            assert st["building"] is True and st["building_profile"] == pid, (ask, st)
        mine = await h["persona.status"]({}, None)
        assert mine["building"] is True and mine["building_profile"] == pid
    finally:
        held.gate.set()
    await svc._build_task
    done = await h["persona.status"]({"profile": pid}, None)
    assert done["building"] is False and done["building_profile"] == "" and done["voice"]["built"]["samples"] > 0
    again = await h["persona.build"]({"profile": other}, None)               # and once it ended another may start
    assert again["started"] is True
    await svc._build_task
